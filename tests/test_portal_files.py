import os

import pytest

from agent.portal.recipes import Attempt, Kind
from agent.portal.settings import Settings, load_settings, parse, write_settings
from agent.portal.state import State, load_state, redact, save_state, write_record
from tests.portal_pages import PFSENSE


def test_values_run_to_the_end_of_the_line():
    values = parse(
        "# a comment\n"
        "PORTAL_URL=http://172.20.28.1:8002/index.php?zone=hostelzone\n"
        "PORTAL_USER = roll42\n"
        "PORTAL_PASS=p#ss=word with space\n"
        "\n"
        "junk line\n"
    )
    assert values == {
        "PORTAL_URL": "http://172.20.28.1:8002/index.php?zone=hostelzone",
        "PORTAL_USER": "roll42",
        "PORTAL_PASS": "p#ss=word with space",
    }


def test_shell_quotes_from_the_old_runbook_are_dropped():
    assert parse("PORTAL_PASS='abc'\nPORTAL_USER=\"x\"\n") == {
        "PORTAL_PASS": "abc",
        "PORTAL_USER": "x",
    }


def test_the_old_runbooks_file_still_loads(tmp_path):
    env = tmp_path / "portal.env"
    env.write_text(
        "PORTAL_URL=http://172.20.28.1:8002/index.php\n"
        "PORTAL_ZONE=hostelzone\nPORTAL_USER=roll42\nPORTAL_PASS=s3cret!\n"
    )
    settings = load_settings(env)
    assert settings.url == "http://172.20.28.1:8002/index.php?zone=hostelzone"
    assert settings.complete


def test_a_missing_file_is_empty_settings(tmp_path):
    settings = load_settings(tmp_path / "nope.env")
    assert settings == Settings()
    assert not settings.complete


def test_written_settings_read_back_and_only_root_can_read_them(tmp_path):
    env = tmp_path / "printvendo" / "portal.env"
    write_settings(env, Settings("http://10.0.0.1/", "roll42", "p#ss word", ("login.example.com",)))
    back = load_settings(env)
    assert (back.url, back.username, back.password) == ("http://10.0.0.1/", "roll42", "p#ss word")
    assert back.allowed_hosts == ("login.example.com",)
    assert back.stamp == env.stat().st_mtime
    if os.name == "posix":
        assert env.stat().st_mode & 0o777 == 0o600


def test_settings_never_print_the_password():
    assert "s3cret" not in repr(Settings("u", "roll42", "s3cret!"))


def test_state_survives_a_restart(tmp_path):
    path = tmp_path / "state.json"
    save_state(State(verdict="online", logins=[1.0, 2.0], wrong_passwords=2), path)
    back = load_state(path)
    assert back.verdict == "online"
    assert back.logins == [1.0, 2.0]
    assert back.wrong_passwords == 2


@pytest.mark.parametrize("content", ["", "not json", '{"verdict": 1, "unknown": 2}', "[]"])
def test_a_damaged_state_file_starts_fresh_rather_than_crashing(tmp_path, content):
    path = tmp_path / "state.json"
    path.write_text(content)
    state = load_state(path)
    assert isinstance(state, State)


def test_redaction_catches_the_password_however_it_was_encoded():
    secret = "p@ss word!"
    text = f"plain {secret} / quoted p%40ss%20word%21 / form p%40ss+word%21"
    assert secret not in redact(text, secret)
    assert "p%40ss" not in redact(text, secret)


def test_the_record_describes_the_form_and_never_holds_the_password(tmp_path):
    path = tmp_path / "last-portal.txt"
    attempt = Attempt(Kind.REFUSED, "pfsense", "the portal answered 200", answer="echo s3cret!")
    write_record(
        path,
        now=1_800_000_000,
        url="http://172.20.28.1:8002/",
        recipe="pfsense",
        page=PFSENSE.replace(
            'name="zone" type="hidden" value="hostelzone"',
            'name="zone" type="hidden" value="hostelzone">'
            '<input name="old_pass" type="hidden" value="leak"',
        ),
        secret="s3cret!",
        attempt=attempt,
    )
    text = path.read_text()
    assert "auth_user (text)" in text
    assert "zone (hidden) = 'hostelzone'" in text
    assert "result:  refused" in text
    assert "s3cret!" not in text
    assert "leak" not in text
