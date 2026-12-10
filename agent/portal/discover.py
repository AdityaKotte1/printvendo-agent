"""Where this kiosk's portal probably is, for `printvendo-portal setup` to offer.

Two sources, best first: the redirect the kiosk gets right now if it is
blocked; then portal pages in the browser history of this machine's users --
somebody logged in by hand at least once, or there would be no working kiosk.
The route to the internet puts the history entries that sit on it first.

Ports are not scanned. A pfSense portal does not answer a client that is
logged in, so a scan finds nothing on exactly the kiosks that are working.
Only addresses are offered here; nothing sends a password anywhere.
"""

import glob
import re
import shutil
import sqlite3
import subprocess
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from agent.portal.probe import Probe, Verdict
from agent.portal.recipes import choose
from agent.portal.safety import host_of, is_private

HISTORY_GLOBS = (
    "/home/*/snap/firefox/common/.mozilla/firefox/*/places.sqlite",
    "/home/*/.mozilla/firefox/*/places.sqlite",
    "/root/snap/firefox/common/.mozilla/firefox/*/places.sqlite",
    "/root/.mozilla/firefox/*/places.sqlite",
    "/home/*/.config/*/Default/History",
    "/home/*/snap/chromium/common/chromium/Default/History",
    "/root/.config/*/Default/History",
)
QUERIES = (
    "select url from moz_places order by last_visit_date desc limit 500",
    "select url from urls order by last_visit_time desc limit 500",
)


@dataclass(frozen=True)
class Candidate:
    url: str
    recipe: str  # "" when no recipe recognises the address alone
    where: str


def history_files() -> list[Path]:
    return [Path(found) for pattern in HISTORY_GLOBS for found in glob.glob(pattern)]


def read_history(path: Path) -> list[str]:
    """URLs from one browser history file, newest first.

    A copy is read: a running browser holds a lock on the original.
    """
    with tempfile.TemporaryDirectory() as scratch:
        copy = Path(scratch) / "history.sqlite"
        try:
            shutil.copyfile(path, copy)
        except OSError:
            return []
        db = sqlite3.connect(copy)
        try:
            for query in QUERIES:
                try:
                    return [row[0] for row in db.execute(query)]
                except sqlite3.DatabaseError:
                    continue
            return []
        finally:
            db.close()


def portal_address(url: str) -> str | None:
    """The part of a history URL worth saving, or None when it is not a portal.

    Portals live on private addresses. One-time parts are dropped: FortiGate's
    `fgtauth?<magic>` is dead by the next cut, so its host is what is kept. A
    pfSense `zone=` is kept, because the login needs it.
    """
    try:
        parts = urlsplit(url)
        hostname = parts.hostname or ""
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not is_private(hostname):
        return None
    base = f"{parts.scheme}://{parts.netloc}"
    if parts.path.startswith(("/fgtauth", "/keepalive", "/logout")):
        return base + "/"
    zone = parse_qs(parts.query).get("zone", [""])[0]
    if zone:
        return f"{base}{parts.path}?zone={zone}"
    return base + (parts.path or "/")


_HOP = re.compile(r"^\s*\d+\??:\s+(\d{1,3}(?:\.\d{1,3}){3})\b", re.M)


def route_hosts(tracepath_output: str) -> list[str]:
    hosts: list[str] = []
    for address in _HOP.findall(tracepath_output):
        if is_private(address) and address not in hosts:
            hosts.append(address)
    return hosts


def trace() -> str:
    try:
        return subprocess.run(
            ["tracepath", "-n", "-m", "6", "1.1.1.1"],
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def candidates(
    blocked: Probe | None, history: Iterable[str], route: Iterable[str]
) -> list[Candidate]:
    found: list[Candidate] = []

    def add(url: str, where: str) -> None:
        if url and all(existing.url != url for existing in found):
            recipe, _ = choose(url, "")
            found.append(Candidate(url, recipe.name if recipe else "", where))

    if blocked is not None and blocked.verdict is Verdict.BLOCKED:
        add(portal_address(blocked.url) or blocked.url, "blocking this kiosk right now")

    on_route = set(route)
    addresses = [address for address in map(portal_address, history) if address]
    for address in addresses:
        if host_of(address) in on_route:
            add(address, "browser history, on the route")
    for address in addresses:
        add(address, "browser history")
    return found
