"""What the keeper did last, on disk, for `status` and for a person over SSH.

Two files under /var/lib/printvendo-portal: `state.json`, which the keeper
reads back after a restart (so a restart does not forget a wrong-password
back-off), and `last-portal.txt`, which describes the last login page it met.
At an unknown hostel, the first cut tells us what to build. Neither ever holds
the password: `redact` runs over everything written.
"""

import json
import os
import re
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, quote_plus

from agent.portal.forms import find_forms
from agent.portal.recipes import Attempt

STATE_DIR = Path("/var/lib/printvendo-portal")
STATE_PATH = STATE_DIR / "state.json"
RECORD_PATH = STATE_DIR / "last-portal.txt"


@dataclass
class State:
    verdict: str = ""
    portal_url: str = ""
    last_login_at: float = 0.0
    last_recipe: str = ""
    wrong_passwords: int = 0
    backoff_until: float = 0.0
    settings_stamp: float = 0.0
    logins: list[float] = field(default_factory=list)
    keepalive_url: str = ""
    keepalive_every: int = 0
    keepalive_due: float = 0.0
    down_since: float = 0.0
    problem: str = ""


def load_state(path: Path) -> State:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        known = {f.name for f in fields(State)}
        return State(**{key: value for key, value in raw.items() if key in known})
    except (OSError, ValueError, TypeError, AttributeError):
        return State()


def save_state(state: State, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    scratch = path.with_name(f".{path.name}.tmp")
    scratch.write_text(json.dumps(asdict(state), indent=2), encoding="utf-8")
    os.replace(scratch, path)


def redact(text: str, secret: str) -> str:
    if not secret:
        return text
    for form in {secret, quote(secret, safe=""), quote_plus(secret)}:
        text = text.replace(form, "***")
    return text


def stamp(moment: float) -> str:
    return datetime.fromtimestamp(moment).isoformat(sep=" ", timespec="seconds")


def describe_forms(page: str) -> list[str]:
    lines: list[str] = []
    for form in find_forms(page):
        named = f" name={form.name}" if form.name else ""
        lines.append(f"form {form.method.upper()} {form.action or '(same address)'}{named}")
        for f in form.fields:
            shown = f" = {f.value!r}" if f.type == "hidden" and "pass" not in f.name.lower() else ""
            lines.append(f"  {f.name} ({f.type or 'text'}){shown}")
    return lines or ["(no forms on the page)"]


_INPUT = re.compile(r"<input\b[^>]*>", re.I)
_VALUE = re.compile(r"""\bvalue\s*=\s*("[^"]*"|'[^']*'|[^\s>]+)""", re.I)


def _masked(page: str) -> str:
    """The page with the value of any password-named input blanked, as above."""

    def mask(tag: re.Match[str]) -> str:
        text = tag.group(0)
        name = re.search(r"""\bname\s*=\s*["']?([^"'\s>]+)""", text, re.I)
        if name and "pass" in name.group(1).lower():
            return _VALUE.sub('value="***"', text)
        return text

    return _INPUT.sub(mask, page)


def write_record(
    path: Path,
    *,
    now: float,
    url: str,
    recipe: str,
    page: str,
    secret: str,
    attempt: Attempt | None = None,
) -> None:
    lines = [
        f"time:    {stamp(now)}",
        f"portal:  {url}",
        f"recipe:  {recipe or 'none matched'}",
        "",
        *describe_forms(page),
    ]
    if attempt is not None:
        lines += ["", f"result:  {attempt.kind} - {attempt.detail}"]
        if attempt.answer:
            lines += ["answer (first 2 KB):", attempt.answer]
    if page:
        # The page itself: one with no form (a script redirect, a notice)
        # otherwise leaves this file saying nothing at all.
        lines += ["", "page (first 2 KB):", _masked(page)[:2048]]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(redact("\n".join(lines) + "\n", secret), encoding="utf-8")
