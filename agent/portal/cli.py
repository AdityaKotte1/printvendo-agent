"""`printvendo-portal`: set up, check and run the portal keeper.

    sudo printvendo-portal setup     choose the portal, enter the login, start the service
    printvendo-portal status         what it is doing, in sentences
    printvendo-portal test           look at the network and say what it would do
    printvendo-portal run            what the service runs

The same `setup` at every kiosk, whatever the hostel: it offers the portal
addresses this machine has seen, or takes one typed in, or leaves it to be
found at the next cut.
"""

import argparse
import getpass
import logging
import os
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

import httpx

from agent.portal import discover
from agent.portal.keeper import Keeper, shared_id_warning
from agent.portal.probe import Verdict, probe
from agent.portal.recipes import choose
from agent.portal.safety import Resolver, host_of, may_receive_login, resolve
from agent.portal.settings import ENV_PATH, Settings, load_settings, write_settings
from agent.portal.state import RECORD_PATH, STATE_PATH, State, load_state, stamp

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) printvendo-portal"

UNIT = """[Unit]
Description=Printvendo portal keeper - logs this kiosk back in to the hostel's captive portal
After=network-online.target
Wants=network-online.target

[Service]
ExecStart={exe} run
Restart=always
RestartSec=5
User=root

[Install]
WantedBy=multi-user.target
"""

FIRST_CHECK = {
    Verdict.ONLINE: "The internet is working.",
    Verdict.BLOCKED: "Still blocked by the login page. See: printvendo-portal status",
    Verdict.DOWN: (
        "No network at all right now (cable, switch or uplink). "
        "The service logs in as soon as it is back."
    ),
}


@dataclass(frozen=True)
class Paths:
    env: Path = ENV_PATH
    state: Path = STATE_PATH
    record: Path = RECORD_PATH
    unit: Path = Path("/etc/systemd/system/printvendo-portal.service")
    # The hand-written pfSense keeper from KIOSK-UBUNTU.md, which this replaces.
    old_unit: Path = Path("/etc/systemd/system/portal-keeper.service")
    # The venv's bin is not on PATH; this puts the bare command name on it.
    command: Path = Path("/usr/local/bin/printvendo-portal")


def is_root() -> bool:
    return os.name != "posix" or os.geteuid() == 0


def clients() -> tuple[httpx.Client, httpx.Client]:
    headers = {"User-Agent": USER_AGENT}
    # The probes go to public checks and keep certificate checking. The portal
    # client does not: hostel portals use self-signed certificates, and the
    # login only ever goes to an address `safety` has passed.
    return httpx.Client(headers=headers), httpx.Client(headers=headers, verify=False)


def make_keeper(paths: Paths) -> Keeper:
    probe_client, portal_client = clients()
    return Keeper(
        load_settings=lambda: load_settings(paths.env),
        probe_client=probe_client,
        portal_client=portal_client,
        state_path=paths.state,
        record_path=paths.record,
    )


# -- setup -----------------------------------------------------------------------


def _gather() -> list[discover.Candidate]:
    probe_client, portal_client = clients()
    seen = probe(probe_client, portal_client)
    history = [url for path in discover.history_files() for url in discover.read_history(path)]
    return discover.candidates(seen, history, discover.route_hosts(discover.trace()))


def _systemctl(*command: str) -> None:
    subprocess.run(["systemctl", *command], check=True)


def choose_url(
    saved: str,
    found: list[discover.Candidate],
    *,
    ask: Callable[[str], str],
    say: Callable[[str], None],
) -> str:
    options = list(found)
    if saved and all(option.url != saved for option in options):
        options.insert(0, discover.Candidate(saved, "", "saved before"))
    say(
        "Portal login page."
        + (" Found these on this machine:" if options else " Nothing found on this machine.")
    )
    for number, option in enumerate(options, 1):
        say(f"  {number}) {option.url}   ({option.recipe or 'unknown kind'}, {option.where})")
    typed, detect = len(options) + 1, len(options) + 2
    say(f"  {typed}) type a different address")
    say(f"  {detect}) don't know - detect it at the next cut")
    default = next(
        (number for number, option in enumerate(options, 1) if option.url == saved),
        1 if options else detect,
    )
    while True:
        answer = ask(f"Choose [{default}]: ").strip() or str(default)
        if answer.isdigit() and 1 <= int(answer) <= detect:
            picked = int(answer)
            break
        say(f"Type a number from 1 to {detect}.")
    if picked == detect:
        return ""
    if picked == typed:
        while True:
            url = ask("Address of the login page: ").strip()
            if url and "://" not in url:
                url = "http://" + url
            if host_of(url):
                return url
            say(
                "That is not an address. Example: http://172.20.28.1:8002/index.php?zone=hostelzone"
            )
    return options[picked - 1].url


def ask_password(
    ask_secret: Callable[[str], str], say: Callable[[str], None], *, keep: str = ""
) -> str:
    for _ in range(3):
        first = ask_secret(
            "Password (hidden" + (", Enter keeps the saved one" if keep else "") + "): "
        )
        if not first and keep:
            return keep
        if not first:
            say("The password cannot be empty.")
            continue
        if ask_secret("Same password again: ") == first:
            return first
        say("The two did not match. Try again.")
    return ""


def install_service(
    paths: Paths, systemctl: Callable[..., None], say: Callable[[str], None]
) -> None:
    exe = Path(sys.executable).with_name("printvendo-portal")
    paths.unit.write_text(UNIT.format(exe=exe), encoding="utf-8")
    # A wrapper rather than a symlink: it survives the venv being rebuilt and
    # needs no privilege the tests' machine may lack.
    paths.command.parent.mkdir(parents=True, exist_ok=True)
    paths.command.write_text(f'#!/bin/sh\nexec "{exe}" "$@"\n', encoding="utf-8")
    paths.command.chmod(0o755)
    systemctl("daemon-reload")
    if paths.old_unit.exists():
        systemctl("disable", "--now", "portal-keeper")
        say("Stopped the old portal-keeper script; this service replaces it.")
    systemctl("enable", "printvendo-portal")
    # Restart, not `enable --now`: a copy already running holds the old login.
    systemctl("restart", "printvendo-portal")
    say("Service printvendo-portal is running and starts on every boot.")


def setup(
    args: argparse.Namespace,
    paths: Paths,
    *,
    ask: Callable[[str], str] = input,
    ask_secret: Callable[[str], str] = getpass.getpass,
    stdin: TextIO = sys.stdin,
    say: Callable[[str], None] = print,
    gather: Callable[[], list[discover.Candidate]] | None = None,
    systemctl: Callable[..., None] | None = None,
    root: bool | None = None,
    first_check: Callable[[], Verdict] | None = None,
) -> int:
    if not (is_root() if root is None else root):
        say(
            "Run this with sudo: it saves the login where only root can read it "
            "and starts a service."
        )
        return 1
    current = load_settings(paths.env)

    if args.url is not None:
        url = args.url.strip()
    else:
        say("Looking for the portal (up to half a minute)...")
        url = choose_url(current.url, (gather or _gather)(), ask=ask, say=say)

    allowed = list(current.allowed_hosts)
    if url and not may_receive_login(url, allowed_hosts=allowed):
        where = host_of(url) or url
        if args.url is not None:
            say(
                f"{where} is not a private address, so the hostel login will not be sent "
                "there. Run setup without --url to confirm it by hand."
            )
            return 1
        say(f"{where} is a public address, not the hostel's own network.")
        answer = ask("Send the hostel login there anyway? [y/N]: ")
        if answer.strip().lower() not in ("y", "yes"):
            say("Nothing saved.")
            return 1
        allowed.append(where)

    if args.username:
        username = args.username.strip()
    else:
        shown = f" [{current.username}]" if current.username else ""
        username = ask(f"Username{shown}: ").strip() or current.username

    if args.password_stdin:
        password = stdin.readline().rstrip("\r\n")
    else:
        password = ask_password(ask_secret, say, keep=current.password)

    if not username or not password:
        say("A username and a password are both needed. Nothing saved.")
        return 1

    write_settings(paths.env, Settings(url, username, password, tuple(allowed)))
    say(f"Saved to {paths.env} (only root can read it).")

    # Logged in now, while somebody is watching, so a wrong password shows here.
    verdict = (first_check or (lambda: make_keeper(paths).step()))()
    say(FIRST_CHECK[verdict])

    install_service(paths, systemctl or _systemctl, say)
    say("Done. Check it any time with: printvendo-portal status")
    return 0


# -- status and test -------------------------------------------------------------

VERDICT_WORDS = {
    "online": "working",
    "blocked": "blocked by the login page",
    "down": "no network at all (cable, switch or uplink)",
}


def status_text(settings: Settings, state: State, record_path: Path, now: float) -> str:
    lines = [f"Portal:     {settings.url or 'found at each cut'}"]
    if settings.username:
        saved = "password saved" if settings.password else "no password saved"
        lines.append(f"Login:      {settings.username} ({saved})")
    else:
        lines.append("Login:      not set. Run: sudo printvendo-portal setup")
    lines.append(f"Internet:   {VERDICT_WORDS.get(state.verdict, 'not checked yet')}")
    if state.last_login_at:
        lines.append(f"Last login: {stamp(state.last_login_at)} ({state.last_recipe} portal)")
    else:
        lines.append("Last login: none by this service yet")
    if state.backoff_until > now:
        lines.append(f"Next try:   {stamp(state.backoff_until)}")
    if state.problem:
        lines.append(f"Problem:    {state.problem}")
    warning = shared_id_warning(state.logins, now)
    if warning:
        lines.append(f"Warning:    {warning}. A login used only by this kiosk stops this.")
    if record_path.exists():
        lines.append(f"Last login page seen: {record_path}")
    return "\n".join(lines)


def dry_run_text(
    settings: Settings,
    probe_client: httpx.Client,
    portal_client: httpx.Client,
    resolver: Resolver = resolve,
) -> str:
    seen = probe(probe_client, portal_client, fallbacks=[settings.url])
    if seen.verdict is Verdict.ONLINE:
        return "The internet is working. Nothing to do."
    if seen.verdict is Verdict.DOWN:
        return (
            "No network at all: the cable, the switch or the hostel's uplink. "
            "Logging in cannot fix that."
        )
    url, page = seen.url, seen.page
    if not page:
        try:
            response = portal_client.get(url, follow_redirects=True, timeout=15)
            url, page = str(response.url), response.text
        except httpx.HTTPError:
            pass
    recipe, url = choose(url, page, settings.url)
    if recipe is None:
        return (
            f"Blocked by a login page at {url}, and no recipe recognises it. "
            f"After the service has met it once, read {RECORD_PATH}."
        )
    saved = host_of(settings.url)
    allowed = settings.allowed_hosts + ((saved,) if saved else ())
    if not may_receive_login(url, allowed_hosts=allowed, resolver=resolver):
        return (
            f"Blocked by a {recipe.name} login page at {url}, but that is a public "
            "address: the login would NOT be sent there."
        )
    return (
        f"Blocked by a {recipe.name} login page at {url}. "
        "The keeper would log in there (nothing was sent now)."
    )


# -- entry point -----------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="printvendo-portal",
        description="Keep this kiosk logged in to the hostel's captive portal.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    setup_command = commands.add_parser(
        "setup", help="choose the portal, enter the login, start the service"
    )
    setup_command.add_argument(
        "--url", help='the login page\'s address; "" means find it at each cut'
    )
    setup_command.add_argument("--username")
    setup_command.add_argument(
        "--password-stdin",
        action="store_true",
        help="read the password from standard input (there is no --password: "
        "it would stay in shell history)",
    )
    commands.add_parser("status", help="what the keeper is doing")
    commands.add_parser("test", help="say what would happen, without logging in")
    commands.add_parser("run", help="run the keeper (what the service runs)")
    args = parser.parse_args(argv)
    paths = Paths()

    if args.command == "run":
        logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
        make_keeper(paths).run()
        return 0
    if args.command == "status":
        if not is_root():
            print("(Run with sudo to see the saved login.)")
        print(
            status_text(
                load_settings(paths.env), load_state(paths.state), paths.record, time.time()
            )
        )
        return 0
    if args.command == "test":
        probe_client, portal_client = clients()
        print(dry_run_text(load_settings(paths.env), probe_client, portal_client))
        return 0
    return setup(args, paths)


if __name__ == "__main__":
    sys.exit(main())
