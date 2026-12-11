import argparse
import io

import httpx

from agent.portal import cli
from agent.portal.cli import Paths, dry_run_text, status_text
from agent.portal.discover import Candidate
from agent.portal.probe import Verdict
from agent.portal.settings import Settings, load_settings, write_settings
from agent.portal.state import State
from tests.portal_pages import PFSENSE_URL, Hostel, resolve_for_tests

FOUND = [
    Candidate(PFSENSE_URL, "pfsense", "browser history, on the route"),
    Candidate("https://10.255.255.1:1003/", "fortigate", "browser history"),
]


def args(url=None, username=None, password_stdin=False):
    return argparse.Namespace(url=url, username=username, password_stdin=password_stdin)


def replies(*values):
    queue = list(values)
    return lambda _prompt="": queue.pop(0)


def paths(tmp_path):
    return Paths(
        env=tmp_path / "etc" / "portal.env",
        state=tmp_path / "state.json",
        record=tmp_path / "last-portal.txt",
        unit=tmp_path / "printvendo-portal.service",
        old_unit=tmp_path / "portal-keeper.service",
        command=tmp_path / "bin" / "printvendo-portal",
    )


def run_setup(tmp_path, a, *, ask=(), secrets=(), stdin="", found=FOUND):
    said: list[str] = []
    calls: list[tuple[str, ...]] = []
    code = cli.setup(
        a,
        paths(tmp_path),
        ask=replies(*ask),
        ask_secret=replies(*secrets),
        stdin=io.StringIO(stdin),
        say=said.append,
        gather=lambda: list(found),
        systemctl=lambda *c: calls.append(c),
        root=True,
        first_check=lambda: Verdict.ONLINE,
    )
    return code, "\n".join(said), calls


def test_flags_and_a_piped_password_set_it_up_without_questions(tmp_path):
    code, said, calls = run_setup(
        tmp_path, args(url=PFSENSE_URL, username="roll42", password_stdin=True), stdin="s3cret!\n"
    )
    assert code == 0
    saved = load_settings(paths(tmp_path).env)
    assert (saved.url, saved.username, saved.password) == (PFSENSE_URL, "roll42", "s3cret!")
    assert calls == [
        ("daemon-reload",),
        ("enable", "printvendo-portal"),
        ("restart", "printvendo-portal"),
    ]
    unit = paths(tmp_path).unit.read_text()
    assert "ExecStart=" in unit and unit.split("ExecStart=")[1].split("\n")[0].endswith(" run")
    assert "s3cret!" not in said


def test_setup_puts_the_command_on_the_path(tmp_path):
    # The venv's bin is not on PATH, so the "check it with printvendo-portal
    # status" setup ends with was "command not found" on the first real kiosk.
    run_setup(tmp_path, args(url=PFSENSE_URL, username="roll42", password_stdin=True), stdin="pw\n")
    wrapper = paths(tmp_path).command.read_text()
    exe = cli.Path(cli.sys.executable).with_name("printvendo-portal")
    assert wrapper.startswith("#!/bin/sh\n")
    assert f'exec "{exe}" "$@"' in wrapper


def test_the_operator_picks_from_what_was_found(tmp_path):
    code, said, _ = run_setup(
        tmp_path, args(), ask=["2", "roll42"], secrets=["abc", "abd", "s3cret!", "s3cret!"]
    )
    assert code == 0
    assert "1) http://172.20.28.1:8002/index.php?zone=hostelzone   (pfsense" in said
    assert "did not match" in said
    saved = load_settings(paths(tmp_path).env)
    assert saved.url == "https://10.255.255.1:1003/"
    assert saved.password == "s3cret!"


def test_enter_keeps_everything_already_saved(tmp_path):
    write_settings(paths(tmp_path).env, Settings(PFSENSE_URL, "roll42", "s3cret!"))
    code, _, _ = run_setup(tmp_path, args(), ask=["", ""], secrets=[""])
    assert code == 0
    saved = load_settings(paths(tmp_path).env)
    assert (saved.url, saved.username, saved.password) == (PFSENSE_URL, "roll42", "s3cret!")


def test_dont_know_saves_an_empty_address_for_detection_at_the_cut(tmp_path):
    code, _, _ = run_setup(tmp_path, args(), ask=["4", "roll42"], secrets=["pw", "pw"])
    assert code == 0
    assert load_settings(paths(tmp_path).env).url == ""


def test_a_typed_address_without_a_scheme_gets_http(tmp_path):
    code, _, _ = run_setup(
        tmp_path, args(), ask=["1", "192.168.5.1/login", "roll42"], secrets=["pw", "pw"], found=[]
    )
    assert code == 0
    assert load_settings(paths(tmp_path).env).url == "http://192.168.5.1/login"


def test_a_public_address_needs_a_yes_and_is_then_allowed(tmp_path):
    code, said, _ = run_setup(tmp_path, args(), ask=["1", "http://8.8.8.8/login", "n"], found=[])
    assert code == 1
    assert "public address" in said
    assert not paths(tmp_path).env.exists()

    code, _, _ = run_setup(
        tmp_path,
        args(),
        ask=["1", "http://8.8.8.8/login", "y", "roll42"],
        secrets=["pw", "pw"],
        found=[],
    )
    assert code == 0
    assert load_settings(paths(tmp_path).env).allowed_hosts == ("8.8.8.8",)


def test_a_public_address_in_a_flag_is_refused(tmp_path):
    code, _, _ = run_setup(
        tmp_path, args(url="http://8.8.8.8/", username="x", password_stdin=True), stdin="pw\n"
    )
    assert code == 1
    assert not paths(tmp_path).env.exists()


def test_the_old_hand_written_keeper_is_switched_off(tmp_path):
    paths(tmp_path).old_unit.write_text("[Unit]\n")
    _, said, calls = run_setup(
        tmp_path, args(url=PFSENSE_URL, username="roll42", password_stdin=True), stdin="pw\n"
    )
    assert ("disable", "--now", "portal-keeper") in calls
    assert "replaces it" in said


def test_setup_without_root_changes_nothing(tmp_path):
    said: list[str] = []
    code = cli.setup(args(), paths(tmp_path), say=said.append, root=False)
    assert code == 1
    assert "sudo" in said[0]
    assert not paths(tmp_path).env.exists()


def test_status_is_sentences_and_never_shows_the_password(tmp_path):
    now = 1_800_000_000.0
    state = State(
        verdict="blocked",
        last_login_at=now - 600,
        last_recipe="pfsense",
        logins=[now - 900, now - 600, now - 300],
        backoff_until=now + 60,
        problem="the pfsense portal rejected the password (1 of 3)",
    )
    text = status_text(Settings(PFSENSE_URL, "roll42", "s3cret!"), state, tmp_path / "x.txt", now)
    assert "Portal:     http://172.20.28.1:8002/index.php?zone=hostelzone" in text
    assert "Login:      roll42 (password saved)" in text
    assert "Internet:   blocked by the login page" in text
    assert "(pfsense portal)" in text
    assert "Next try:" in text
    assert "rejected the password (1 of 3)" in text
    assert "another device seems to be using this ID" in text
    assert "s3cret!" not in text


def test_status_before_setup_says_what_to_run(tmp_path):
    text = status_text(Settings(), State(), tmp_path / "x.txt", 0.0)
    assert "not set. Run: sudo printvendo-portal setup" in text
    assert "not checked yet" in text


def test_the_test_command_looks_but_sends_nothing():
    hostel = Hostel()
    client = httpx.Client(transport=httpx.MockTransport(hostel))
    text = dry_run_text(
        Settings(PFSENSE_URL, "roll42", "s3cret!"), client, client, resolve_for_tests
    )
    assert "Blocked by a pfsense login page" in text
    assert hostel.logins == []
