"""The hostel login, in a file only root can read.

`/etc/printvendo/portal.env`, the same file and key names the hand-written
keeper in KIOSK-UBUNTU.md used, so a kiosk set up that way carries over:

    PORTAL_URL=http://172.20.28.1:8002/index.php?zone=hostelzone
    PORTAL_USER=...
    PORTAL_PASS=...
    PORTAL_ALLOWED_HOSTS=

Values are taken literally to the end of the line, so a password may hold `#`,
`=` or spaces. Surrounding quotes are dropped, because that runbook's file was
read by a shell and may have them.
"""

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

ENV_PATH = Path("/etc/printvendo/portal.env")


@dataclass(frozen=True)
class Settings:
    url: str = ""
    username: str = ""
    password: str = ""
    allowed_hosts: tuple[str, ...] = ()
    # The file's modification time. A change clears the wrong-password back-off,
    # so fixing the password over SSH takes effect at the next check.
    stamp: float = 0.0

    @property
    def complete(self) -> bool:
        return bool(self.username and self.password)

    def __repr__(self) -> str:
        return f"Settings(url={self.url!r}, username={self.username!r}, password='***')"


def parse(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def load_settings(path: Path = ENV_PATH) -> Settings:
    try:
        text = path.read_text(encoding="utf-8")
        stamp = path.stat().st_mtime
    except OSError:
        return Settings()
    values = parse(text)
    url = values.get("PORTAL_URL", "")
    zone = values.get("PORTAL_ZONE", "")
    if url and zone and "zone=" not in urlsplit(url).query:
        url += ("&" if "?" in url else "?") + f"zone={zone}"
    allowed = tuple(
        host.strip() for host in values.get("PORTAL_ALLOWED_HOSTS", "").split(",") if host.strip()
    )
    return Settings(
        url, values.get("PORTAL_USER", ""), values.get("PORTAL_PASS", ""), allowed, stamp
    )


def write_settings(path: Path, settings: Settings) -> None:
    lines = [
        "# Printvendo portal keeper. Written by `printvendo-portal setup`; only root can read it.",
        "# Empty PORTAL_URL means: find the portal at each cut.",
        f"PORTAL_URL={settings.url}",
        f"PORTAL_USER={settings.username}",
        f"PORTAL_PASS={settings.password}",
        f"PORTAL_ALLOWED_HOSTS={','.join(settings.allowed_hosts)}",
    ]
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    scratch = path.with_name(f".{path.name}.tmp")
    scratch.unlink(missing_ok=True)
    # Created 0600 rather than chmod-ed afterwards: there is no moment at which
    # the password sits in a file anybody else may read.
    fd = os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
    os.replace(scratch, path)
