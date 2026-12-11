import logging
import os

import httpx
import pytest

from agent.portal.keeper import (
    INTERVAL,
    WRONG_PASSWORD_RETRY,
    Keeper,
    shared_id_warning,
)
from agent.portal.probe import Verdict
from agent.portal.settings import Settings, load_settings, write_settings
from tests.portal_pages import PFSENSE_URL, Hostel, ScriptedCut, resolve_for_tests

PASSWORD = "s3cret!"


class Clock:
    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock():
    return Clock()


def keeper_for(hostel, tmp_path, clock, *, password=PASSWORD, url=PFSENSE_URL, username="roll42"):
    env = tmp_path / "portal.env"
    write_settings(env, Settings(url, username, password))
    client = httpx.Client(transport=httpx.MockTransport(hostel))
    return Keeper(
        load_settings=lambda: load_settings(env),
        probe_client=client,
        portal_client=client,
        state_path=tmp_path / "state.json",
        record_path=tmp_path / "last-portal.txt",
        clock=clock,
        resolver=resolve_for_tests,
    )


def test_online_means_nothing_is_sent(tmp_path, clock):
    hostel = Hostel()
    hostel.pf_in = True
    assert keeper_for(hostel, tmp_path, clock).step() is Verdict.ONLINE
    assert hostel.logins == []


def test_a_cut_is_logged_back_in_within_one_check(tmp_path, clock):
    hostel = Hostel()
    keeper = keeper_for(hostel, tmp_path, clock)

    assert keeper.step() is Verdict.ONLINE
    assert hostel.pf_in
    assert [portal for portal, _ in hostel.logins] == ["pfsense"]
    assert keeper.state.last_recipe == "pfsense"
    assert keeper.state.last_login_at == clock.now


def test_a_wrong_password_slows_down_after_three_and_never_hammers(tmp_path, clock):
    hostel = Hostel(password="the-right-one")
    keeper = keeper_for(hostel, tmp_path, clock)

    for _ in range(3):
        assert keeper.step() is Verdict.BLOCKED
        clock.now += INTERVAL
    assert len(hostel.logins) == 3
    assert "rejected the password 3 times" in keeper.state.problem

    for _ in range(10):  # the next few minutes send nothing
        keeper.step()
        clock.now += INTERVAL
    assert len(hostel.logins) == 3

    clock.now += WRONG_PASSWORD_RETRY
    keeper.step()
    assert len(hostel.logins) == 4


def test_fixing_the_password_takes_effect_at_the_next_check(tmp_path, clock):
    hostel = Hostel()
    keeper = keeper_for(hostel, tmp_path, clock, password="typo")
    for _ in range(3):
        keeper.step()
    assert keeper.state.backoff_until > clock.now

    env = tmp_path / "portal.env"
    write_settings(env, Settings(PFSENSE_URL, "roll42", PASSWORD))
    os.utime(env, (clock.now + 5, clock.now + 5))

    assert keeper.step() is Verdict.ONLINE


def test_a_restart_does_not_forget_the_back_off(tmp_path, clock):
    hostel = Hostel(password="the-right-one")
    keeper = keeper_for(hostel, tmp_path, clock)
    for _ in range(3):
        keeper.step()

    again = keeper_for(hostel, tmp_path, clock)  # same files, new process
    os.utime(tmp_path / "portal.env", (keeper.state.settings_stamp,) * 2)
    again.step()
    assert len(hostel.logins) == 3


def test_no_network_at_all_sends_nothing_and_says_so_once(tmp_path, clock, caplog):
    hostel = Hostel()
    hostel.link = False
    keeper = keeper_for(hostel, tmp_path, clock)
    with caplog.at_level(logging.INFO, logger="portal"):
        for _ in range(5):
            assert keeper.step() is Verdict.DOWN
    assert hostel.logins == []
    assert caplog.text.count("no network at all") == 1


def test_blocked_with_no_login_saved_says_how_to_fix_it(tmp_path, clock):
    hostel = Hostel()
    keeper = keeper_for(hostel, tmp_path, clock, username="", password="")
    assert keeper.step() is Verdict.BLOCKED
    assert hostel.logins == []
    assert "printvendo-portal setup" in keeper.state.problem


def test_a_page_nobody_recognises_is_recorded_and_retried_slowly(tmp_path, clock):
    def odd_portal(request):
        if request.url.host == "192.168.0.1":
            return httpx.Response(200, text="<html>Click to accept <a href=/ok>OK</a></html>")
        return httpx.Response(302, headers={"location": "http://192.168.0.1/"})

    keeper = keeper_for(odd_portal, tmp_path, clock, url="")
    keeper.step()
    record = (tmp_path / "last-portal.txt").read_text()
    assert "portal:  http://192.168.0.1/" in record
    assert "recipe:  none matched" in record
    # The page itself, not only its forms: a page with none said nothing.
    assert "Click to accept" in record
    assert keeper.state.backoff_until == clock.now + 60


def test_a_page_that_redirects_by_script_is_followed_past_a_dead_saved_address(tmp_path, clock):
    # srihari-HP-t530, 2026-12-11: the checks answered 200 with FortiGate's
    # script redirect, and the keeper retried the saved pfSense address --
    # which timed out -- from half past four until somebody walked over.
    cut = ScriptedCut()
    keeper = keeper_for(cut, tmp_path, clock, url=PFSENSE_URL)

    assert keeper.step() is Verdict.ONLINE
    assert [portal for portal, _ in cut.logins] == ["fortigate"]
    assert keeper.state.last_recipe == "fortigate"
    assert keeper.state.keepalive_url == "https://172.20.28.1:1003/keepalive?0a0b0c"


def test_every_cut_uses_the_fresh_fortigate_code_never_a_remembered_one(tmp_path, clock):
    cut = ScriptedCut()
    keeper = keeper_for(cut, tmp_path, clock, url=PFSENSE_URL)

    sent = []
    for _ in range(3):
        assert keeper.step() is Verdict.ONLINE
        sent.append(cut.logins[-1][1]["magic"])
        cut.kick()
        clock.now += INTERVAL

    assert len(set(sent)) == 3  # a new code each cut, each one accepted
    assert [portal for portal, _ in cut.logins] == ["fortigate"] * 3


def test_the_internet_coming_back_by_itself_is_not_called_a_login(tmp_path, clock, caplog):
    # The same morning: somebody logged in by hand while the keeper's own
    # attempt was timing out, and status then claimed the login as its own.
    signed_in = []

    def network(request):
        if request.url.port == 8002:
            signed_in.append(True)  # the person at the kiosk, meanwhile
            raise httpx.ConnectTimeout("timed out", request=request)
        if not signed_in:
            return httpx.Response(200, text="<html><body>Please sign in.</body></html>")
        return httpx.Response(204)

    keeper = keeper_for(network, tmp_path, clock, url=PFSENSE_URL)
    with caplog.at_level(logging.INFO, logger="portal"):
        assert keeper.step() is Verdict.ONLINE
    assert keeper.state.last_login_at == 0.0
    assert keeper.state.last_recipe == ""
    assert "came back without" in caplog.text
    assert "logged in to the" not in caplog.text


def test_two_portals_in_a_row_are_both_logged_into_and_kept_alive(tmp_path, clock):
    hostel = Hostel(fortigate=True)
    keeper = keeper_for(hostel, tmp_path, clock)

    assert keeper.step() is Verdict.ONLINE
    assert [portal for portal, _ in hostel.logins] == ["pfsense", "fortigate"]
    assert keeper.state.keepalive_url == "https://10.255.255.1:1003/keepalive?0a0b0c"
    assert hostel.keepalives == 1  # landing on it after the login

    clock.now += INTERVAL
    keeper.step()
    assert hostel.keepalives == 1  # not due yet

    clock.now += keeper.state.keepalive_every
    keeper.step()
    assert hostel.keepalives == 2


def test_an_id_shared_with_a_phone_is_noticed(tmp_path, clock, caplog):
    hostel = Hostel()
    keeper = keeper_for(hostel, tmp_path, clock)
    with caplog.at_level(logging.WARNING, logger="portal"):
        for _ in range(3):
            keeper.step()
            hostel.kick()
            clock.now += 5 * 60
    assert "another device seems to be using this ID" in caplog.text


def test_shared_id_warning_counts_only_the_last_half_hour():
    now = 10_000.0
    assert shared_id_warning([now - 60, now - 120], now) == ""
    assert shared_id_warning([now - 60, now - 120, now - 1700], now) != ""
    assert shared_id_warning([now - 60, now - 120, now - 1900], now) == ""


def test_the_password_is_never_written_anywhere(tmp_path, clock, caplog):
    hostel = Hostel(password="the-right-one")
    keeper = keeper_for(hostel, tmp_path, clock)
    with caplog.at_level(logging.DEBUG):
        for _ in range(3):
            keeper.step()
        write_settings(tmp_path / "portal.env", Settings(PFSENSE_URL, "roll42", "the-right-one"))
        os.utime(tmp_path / "portal.env", (clock.now + 9,) * 2)
        keeper.step()
    for secret in (PASSWORD, "the-right-one"):
        assert secret not in caplog.text
        assert secret not in (tmp_path / "state.json").read_text()
        assert secret not in (tmp_path / "last-portal.txt").read_text()


def test_one_failing_check_does_not_end_the_service(tmp_path, clock):
    hostel = Hostel()
    keeper = keeper_for(hostel, tmp_path, clock)
    calls = []

    def explode():
        calls.append(1)
        raise RuntimeError("boom")

    keeper.step = explode
    keeper.run(sleep=lambda _s: None, cycles=3)
    assert len(calls) == 3
