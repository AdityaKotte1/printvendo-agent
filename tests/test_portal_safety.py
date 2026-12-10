"""The hostel password goes to the hostel's own network and nowhere else.

A login page asking for it from a public address is a hijacked DNS answer or a
look-alike site. These tests are the guarantee; deleting the check in
`safety.py` must fail them (mutation-tested in the plan).
"""

import pytest

from agent.portal.safety import is_private, may_receive_login
from tests.portal_pages import resolve_for_tests


def allowed(url: str, **kwargs) -> bool:
    return may_receive_login(url, resolver=resolve_for_tests, **kwargs)


@pytest.mark.parametrize(
    "url",
    [
        "http://172.20.28.1:8002/index.php?zone=hostelzone",
        "https://10.255.255.1:1003/",
        "http://192.168.1.1/login",
        "http://100.64.0.1/",
        "http://172.31.255.254/",
        "http://portal.hostel.lan/login",
    ],
)
def test_the_hostels_own_network_may_receive_the_login(url):
    assert allowed(url)


@pytest.mark.parametrize(
    "url",
    [
        "http://117.250.237.98/login",  # the BSNL hop just past the portal
        "http://8.8.8.8/",
        "http://172.32.0.1/",  # one past 172.16.0.0/12
        "https://login.example.com/",
        "http://mixed.example/login",  # one public answer among private ones
        "not a url",
        "",
    ],
)
def test_anything_else_is_refused(url):
    assert not allowed(url)


def test_a_name_that_will_not_resolve_is_refused():
    def broken(_host):
        raise OSError("no such name")

    assert not may_receive_login("http://portal.hostel.lan/", resolver=broken)


def test_a_host_named_on_purpose_is_allowed_whatever_its_address():
    assert allowed("https://login.example.com/x", allowed_hosts=["Login.Example.com "])
    assert not allowed("https://other.example.com/x", allowed_hosts=["login.example.com"])


def test_only_ipv4_private_ranges_count():
    assert is_private("10.0.0.1")
    assert not is_private("fd00::1")
    assert not is_private("hostname")
