import hashlib

import httpx
import pytest

from agent.portal.recipes import Context, Creds, Kind, choose, refused
from tests.portal_pages import (
    FORTIGATE,
    FORTIGATE_KEEPALIVE,
    FORTIGATE_URL,
    GENERIC,
    GENERIC_URL,
    MIKROTIK_CHAP,
    MIKROTIK_URL,
    PFSENSE,
    PFSENSE_CUSTOM,
    PFSENSE_REDIRECT,
    PFSENSE_URL,
    SOPHOS_OK,
    SOPHOS_REFUSED,
    SOPHOS_URL,
    form_of,
    resolve_for_tests,
)

PASSWORD = "s3cret!"


class Portal:
    """Answers every request with `answer` and remembers what it was sent."""

    def __init__(self, answer=None):
        self.requests: list[httpx.Request] = []
        self.answer = answer or (lambda request: httpx.Response(200, text="ok"))

    def __call__(self, request):
        self.requests.append(request)
        return self.answer(request)


def ctx_for(portal, *, allowed=()):
    client = httpx.Client(transport=httpx.MockTransport(portal))
    return Context(
        client,
        Creds("roll42", PASSWORD),
        tuple(allowed),
        resolver=resolve_for_tests,
        now_ms=lambda: 1_700_000_000_000,
    )


def login(url, page, portal, **kwargs):
    recipe, url = choose(url, page)
    assert recipe is not None
    return recipe.name, recipe.login(ctx_for(portal, **kwargs), url, page)


# -- which recipe ------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "page", "name"),
    [
        (PFSENSE_REDIRECT, "", "pfsense"),
        ("http://172.20.28.1:8002/", PFSENSE, "pfsense"),
        (FORTIGATE_URL, "", "fortigate"),
        ("https://10.255.255.1:1003/", "", "fortigate"),
        ("http://172.20.28.1/x", FORTIGATE, "fortigate"),
        (SOPHOS_URL, "", "sophos"),
        (MIKROTIK_URL, MIKROTIK_CHAP, "mikrotik"),
        (GENERIC_URL, GENERIC, "generic"),
    ],
)
def test_the_page_picks_the_recipe(url, page, name):
    recipe, _ = choose(url, page)
    assert recipe.name == name


def test_a_page_with_no_login_form_has_no_recipe():
    recipe, _ = choose("http://192.168.1.1/", "<html>hello</html>")
    assert recipe is None


def test_the_saved_address_picks_the_recipe_and_the_target_when_the_page_says_nothing():
    recipe, url = choose("http://connectivitycheck.gstatic.com/x", "", hint=PFSENSE_URL)
    assert recipe.name == "pfsense"
    assert url == PFSENSE_URL


# -- pfSense -------------------------------------------------------------------


def test_pfsense_posts_the_fields_it_expects_to_the_forms_action():
    portal = Portal()
    name, attempt = login("http://172.20.28.1:8002/", PFSENSE_CUSTOM, portal)
    sent = portal.requests[0]
    assert sent.method == "POST"
    assert str(sent.url) == PFSENSE_URL
    assert form_of(sent) == {
        "auth_user": "roll42",
        "auth_pass": PASSWORD,
        "redirurl": "http://connectivitycheck.gstatic.com/generate_204",
        "hostel_block": "B",
        "zone": "hostelzone",
        "accept": "Login",
    }
    assert attempt.kind is Kind.SUBMITTED


def test_pfsense_without_its_page_posts_blind_with_the_zone_from_the_address():
    portal = Portal()
    login(PFSENSE_URL, "", portal)
    sent = form_of(portal.requests[0])
    assert sent["zone"] == "hostelzone"
    assert sent["auth_pass"] == PASSWORD
    assert sent["accept"] == "Continue"


def test_pfsense_showing_its_error_again_is_a_refusal():
    page = PFSENSE.replace("<!--error-->", "Invalid credentials specified.")
    _, attempt = login(PFSENSE_URL, PFSENSE, Portal(lambda r: httpx.Response(200, text=page)))
    assert attempt.kind is Kind.REFUSED


def test_a_redirect_off_the_portal_is_not_followed():
    portal = Portal(lambda r: httpx.Response(302, headers={"location": "http://neverssl.com/"}))
    _, attempt = login(PFSENSE_URL, PFSENSE, portal)
    assert [r.url.host for r in portal.requests] == ["172.20.28.1"]
    assert attempt.kind is Kind.SUBMITTED
    assert attempt.landed == "http://neverssl.com/"


# -- FortiGate -----------------------------------------------------------------


def fortigate_answer(request):
    if request.method == "POST":
        return httpx.Response(
            303, headers={"location": "https://10.255.255.1:1003/keepalive?0a0b0c"}
        )
    return httpx.Response(200, text=FORTIGATE_KEEPALIVE)


def test_fortigate_posts_magic_and_redirect_and_remembers_the_keepalive():
    portal = Portal(fortigate_answer)
    _, attempt = login(FORTIGATE_URL, FORTIGATE, portal)
    post = portal.requests[0]
    assert str(post.url) == "https://10.255.255.1:1003/"
    assert form_of(post) == {
        "4Tredir": "http://connectivitycheck.gstatic.com/generate_204",
        "magic": "53ed86e9beef6628",
        "username": "roll42",
        "password": PASSWORD,
    }
    assert attempt.keepalive_url == "https://10.255.255.1:1003/keepalive?0a0b0c"
    assert attempt.keepalive_every == 240  # a minute before the page's own 300


def test_fortigate_keepalive_named_in_a_script_is_found_too():
    page = '<script>window.location="https://10.255.255.1:1003/keepalive?77aa";</script>'
    _, attempt = login(FORTIGATE_URL, FORTIGATE, Portal(lambda r: httpx.Response(200, text=page)))
    assert attempt.keepalive_url == "https://10.255.255.1:1003/keepalive?77aa"


def test_fortigate_without_its_magic_is_not_understood_and_sends_nothing():
    portal = Portal()
    recipe, url = choose(FORTIGATE_URL, "<html>please wait</html>")
    attempt = recipe.login(ctx_for(portal), url, "<html>please wait</html>")
    assert attempt.kind is Kind.NOT_UNDERSTOOD
    assert portal.requests == []


# -- Sophos ----------------------------------------------------------------------


def test_sophos_posts_login_xml_and_builds_its_keepalive():
    portal = Portal(lambda r: httpx.Response(200, text=SOPHOS_OK))
    _, attempt = login(SOPHOS_URL, "", portal)
    post = portal.requests[0]
    assert str(post.url) == "http://172.16.1.1:8090/login.xml"
    assert form_of(post) == {
        "mode": "191",
        "username": "roll42",
        "password": PASSWORD,
        "a": "1700000000000",
        "producttype": "0",
    }
    assert attempt.kind is Kind.SUBMITTED
    assert attempt.keepalive_url == (
        "http://172.16.1.1:8090/live?mode=192&username=roll42&a=1700000000000&producttype=0"
    )
    assert attempt.keepalive_every == 180


def test_sophos_refusal_inside_cdata_is_read():
    _, attempt = login(SOPHOS_URL, "", Portal(lambda r: httpx.Response(200, text=SOPHOS_REFUSED)))
    assert attempt.kind is Kind.REFUSED


# -- MikroTik ------------------------------------------------------------------


def test_mikrotik_chap_sends_the_hash_the_pages_script_would():
    portal = Portal()
    login(MIKROTIK_URL, MIKROTIK_CHAP, portal)
    sent = form_of(portal.requests[0])
    expected = hashlib.md5(b"\x09" + PASSWORD.encode() + b"\x53\x25\xb7").hexdigest()
    assert sent["password"] == expected
    assert sent["username"] == "roll42"
    assert sent["popup"] == "true"
    assert str(portal.requests[0].url) == "http://10.5.50.1/login"


# -- generic ---------------------------------------------------------------------


def test_generic_fills_the_boxes_it_recognises_and_keeps_the_rest():
    portal = Portal()
    login(GENERIC_URL, GENERIC, portal)
    post = portal.requests[0]
    assert str(post.url) == "http://192.168.10.1/auth"
    assert form_of(post) == {
        "studentid": "roll42",
        "pin": PASSWORD,
        "token": "abc123",
        "terms": "agree",
        "go": "1",
    }


def test_generic_get_form_sends_a_query_string():
    page = GENERIC.replace('method="post"', 'method="get"')
    portal = Portal()
    login(GENERIC_URL, page, portal)
    assert portal.requests[0].method == "GET"
    assert form_of(portal.requests[0])["pin"] == PASSWORD


# -- safety ----------------------------------------------------------------------


def test_a_form_posting_to_a_public_address_gets_nothing():
    page = GENERIC.replace('action="/auth"', 'action="https://login.example.com/auth"')
    portal = Portal()
    _, attempt = login(GENERIC_URL, page, portal)
    assert attempt.kind is Kind.UNSAFE
    assert portal.requests == []
    assert "login.example.com" in attempt.detail


def test_a_host_allowed_on_purpose_does_get_the_login():
    page = GENERIC.replace('action="/auth"', 'action="https://login.example.com/auth"')
    portal = Portal()
    _, attempt = login(GENERIC_URL, page, portal, allowed=["login.example.com"])
    assert attempt.kind is Kind.SUBMITTED
    assert portal.requests[0].url.host == "login.example.com"


def test_redirects_after_the_post_never_carry_the_password():
    hops = iter(
        [
            httpx.Response(302, headers={"location": "http://172.20.28.1:8002/welcome"}),
            httpx.Response(200, text="<html>Welcome</html>"),
        ]
    )
    portal = Portal(lambda r: next(hops))
    _, attempt = login(PFSENSE_URL, PFSENSE, portal)
    assert [r.method for r in portal.requests] == ["POST", "GET"]
    assert PASSWORD not in str(portal.requests[1].url)
    assert portal.requests[1].content == b""
    assert attempt.landed == "http://172.20.28.1:8002/welcome"


def test_a_portal_that_does_not_answer_is_unreachable():
    def down(request):
        raise httpx.ConnectTimeout("timed out", request=request)

    _, attempt = login(PFSENSE_URL, PFSENSE, Portal(down))
    assert attempt.kind is Kind.UNREACHABLE


# -- refusal ---------------------------------------------------------------------


def test_refusal_words_in_a_script_do_not_count():
    assert not refused("<html><script>if (failed) {}</script>Welcome</html>")
    assert refused("<p>Incorrect password</p>")
    assert not refused("")
