import sqlite3

from agent.portal.discover import (
    candidates,
    portal_address,
    read_history,
    route_hosts,
)
from agent.portal.probe import Probe, Verdict
from tests.portal_pages import PFSENSE_REDIRECT, PFSENSE_URL

# The first kiosk's real history, newest first (abridged).
HISTORY = [
    "https://10.255.255.1:1003/keepalive?030a0601060e0f6c",
    "https://10.255.255.1:1003/fgtauth?53ed86e9beef6628",
    "http://firefox-portal-detection.com/generate_204",
    "https://172.20.28.1:1003/fgtauth?57ee859a852216a0",
    "http://172.20.28.1:8002/index.php?zone=hostelzone&redirurl=http%3A%2F%2Ffirefox-port",
    "https://www.google.com/search?q=login",
]

TRACEPATH = """ 1?: [LOCALHOST]                      pmtu 1500
 1:  172.21.40.1                                           1.677ms
 1:  172.21.40.1                                           8.609ms
 2:  172.20.16.1                                          11.775ms
 3:  172.20.28.1                                           1.199ms
 4:  117.250.237.98                                        3.888ms
 5:  no reply
"""


def firefox_db(path, urls):
    db = sqlite3.connect(path)
    db.execute("create table moz_places (url text, last_visit_date integer)")
    db.executemany(
        "insert into moz_places values (?, ?)", [(u, len(urls) - i) for i, u in enumerate(urls)]
    )
    db.commit()
    db.close()


def chromium_db(path, urls):
    db = sqlite3.connect(path)
    db.execute("create table urls (url text, last_visit_time integer)")
    db.executemany(
        "insert into urls values (?, ?)", [(u, len(urls) - i) for i, u in enumerate(urls)]
    )
    db.commit()
    db.close()


def test_firefox_and_chromium_history_are_both_read_newest_first(tmp_path):
    firefox_db(tmp_path / "places.sqlite", ["http://a/", "http://b/"])
    chromium_db(tmp_path / "History", ["http://c/"])
    assert read_history(tmp_path / "places.sqlite") == ["http://a/", "http://b/"]
    assert read_history(tmp_path / "History") == ["http://c/"]


def test_an_unreadable_history_is_empty(tmp_path):
    (tmp_path / "junk").write_text("not sqlite")
    assert read_history(tmp_path / "junk") == []
    assert read_history(tmp_path / "missing") == []


def test_only_private_addresses_are_portals_and_one_time_codes_are_dropped():
    assert portal_address(HISTORY[1]) == "https://10.255.255.1:1003/"
    assert portal_address(HISTORY[0]) == "https://10.255.255.1:1003/"
    assert portal_address(HISTORY[4]) == PFSENSE_URL
    assert portal_address(HISTORY[2]) is None
    assert portal_address(HISTORY[5]) is None


def test_the_route_gives_its_private_hops_once_each():
    assert route_hosts(TRACEPATH) == ["172.21.40.1", "172.20.16.1", "172.20.28.1"]


def test_portals_on_the_route_come_before_other_history():
    found = candidates(None, HISTORY, route_hosts(TRACEPATH))
    # Newest first within each group, as the history has them.
    assert [(c.url, c.recipe) for c in found] == [
        ("https://172.20.28.1:1003/", "fortigate"),
        (PFSENSE_URL, "pfsense"),
        ("https://10.255.255.1:1003/", "fortigate"),
    ]
    assert found[0].where == "browser history, on the route"
    assert found[2].where == "browser history"


def test_the_portal_blocking_the_kiosk_right_now_comes_first():
    blocked = Probe(Verdict.BLOCKED, PFSENSE_REDIRECT)
    found = candidates(blocked, ["https://10.255.255.1:1003/fgtauth?x"], [])
    assert found[0].url == PFSENSE_URL
    assert found[0].where == "blocking this kiosk right now"
    assert [c.url for c in found] == [PFSENSE_URL, "https://10.255.255.1:1003/"]
