import httpx

from agent.portal.probe import Verdict, probe
from tests.portal_pages import PFSENSE, PFSENSE_REDIRECT, PFSENSE_URL, Hostel


def clients(handler):
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return client, client


def test_204_means_online():
    hostel = Hostel()
    hostel.pf_in = True
    assert probe(*clients(hostel)).verdict is Verdict.ONLINE


def test_a_redirect_means_blocked_and_names_the_portal():
    seen = probe(*clients(Hostel()))
    assert seen.verdict is Verdict.BLOCKED
    assert seen.url == PFSENSE_REDIRECT
    assert seen.page == ""


def test_a_relative_redirect_is_made_absolute():
    seen = probe(*clients(lambda r: httpx.Response(302, headers={"location": "/login"})))
    assert seen.url == "http://connectivitycheck.gstatic.com/login"


def test_a_page_instead_of_204_means_blocked_with_that_page():
    seen = probe(*clients(lambda r: httpx.Response(200, text=PFSENSE)))
    assert seen.verdict is Verdict.BLOCKED
    assert seen.page == PFSENSE


def test_one_check_failing_falls_through_to_the_other():
    def handler(request):
        if request.url.host == "connectivitycheck.gstatic.com":
            raise httpx.ConnectTimeout("slow", request=request)
        return httpx.Response(200, text="success\n")

    assert probe(*clients(handler)).verdict is Verdict.ONLINE


def test_no_answer_at_all_is_down():
    hostel = Hostel()
    hostel.link = False
    assert probe(*clients(hostel), fallbacks=[PFSENSE_URL]).verdict is Verdict.DOWN


def test_a_portal_that_blocks_dns_is_found_through_the_saved_address():
    def handler(request):
        if request.url.host == "172.20.28.1":
            return httpx.Response(200, text=PFSENSE)
        raise httpx.ConnectError("name resolution failed", request=request)

    seen = probe(*clients(handler), fallbacks=["", PFSENSE_URL])
    assert seen.verdict is Verdict.BLOCKED
    assert seen.url == PFSENSE_URL
    assert seen.page == PFSENSE


def test_errors_from_both_checks_say_nothing_and_are_down():
    assert probe(*clients(lambda r: httpx.Response(503))).verdict is Verdict.DOWN
