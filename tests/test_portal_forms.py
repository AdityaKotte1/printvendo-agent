from agent.portal.forms import find_forms, login_form, page_redirect, refresh_seconds
from tests.portal_pages import (
    FORTIGATE_INTERCEPT,
    FORTIGATE_KEEPALIVE,
    GENERIC,
    HOSTEL_FORTIGATE_URL,
    MIKROTIK_CHAP,
    PFSENSE,
)


def test_the_pfsense_page_has_one_login_form():
    form = login_form(PFSENSE)
    assert form is not None
    assert form.method == "post"
    assert form.action == "http://172.20.28.1:8002/index.php?zone=hostelzone"
    assert {"auth_user", "auth_pass", "redirurl", "zone", "accept"} <= form.names()


def test_defaults_are_what_a_browser_sends_before_anybody_types():
    defaults = login_form(PFSENSE).defaults()
    assert defaults == {
        "auth_user": "",
        "redirurl": "http://connectivitycheck.gstatic.com/generate_204",
        "zone": "hostelzone",
        "accept": "Login",
    }


def test_the_username_box_is_found_by_its_name():
    assert login_form(PFSENSE).username_field().name == "auth_user"
    assert login_form(GENERIC).username_field().name == "studentid"


def test_a_button_counts_as_the_submit_and_a_checkbox_is_ticked():
    defaults = login_form(GENERIC).defaults()
    assert defaults["go"] == "1"
    assert defaults["terms"] == "agree"
    assert defaults["token"] == "abc123"
    assert "pin" not in defaults


def test_only_the_first_submit_button_is_sent():
    page = (
        '<form><input name="u"><input type="password" name="p">'
        '<input type="submit" name="login" value="Login">'
        '<input type="submit" name="guest" value="Guest"></form>'
    )
    defaults = login_form(page).defaults()
    assert defaults["login"] == "Login"
    assert "guest" not in defaults


def test_an_unchecked_radio_is_not_sent_and_a_checked_one_is():
    page = (
        '<form><input type="password" name="p">'
        '<input type="radio" name="plan" value="a">'
        '<input type="radio" name="plan" value="b" checked></form>'
    )
    assert login_form(page).defaults()["plan"] == "b"


def test_two_forms_with_password_boxes_means_no_single_login_form():
    page = (
        '<form><input type="password" name="a"></form><form><input type="password" name="b"></form>'
    )
    assert len(find_forms(page)) == 2
    assert login_form(page) is None


def test_a_form_with_only_hidden_fields_is_not_the_login_form():
    # MikroTik's `sendin` form has a hidden "password"; the login form is the other.
    form = login_form(MIKROTIK_CHAP)
    assert form.name == "login"
    assert {f.name for f in find_forms(MIKROTIK_CHAP)} == {"sendin", "login"}


def test_a_page_without_forms_has_none():
    assert find_forms("<html><body>Welcome</body></html>") == []
    assert login_form("") is None


def test_refresh_interval_is_read_in_either_attribute_order():
    assert refresh_seconds(FORTIGATE_KEEPALIVE) == 300
    assert refresh_seconds('<meta content="120; url=/x" http-equiv="Refresh">') == 120
    assert refresh_seconds("<html></html>") is None


def test_a_script_or_meta_redirect_is_read_off_the_page():
    assert page_redirect(FORTIGATE_INTERCEPT) == HOSTEL_FORTIGATE_URL
    assert page_redirect("<script>window.location.href = 'http://10.0.0.1/login';</script>") == (
        "http://10.0.0.1/login"
    )
    assert page_redirect('<script>top.location.replace("/portal?x=1")</script>') == "/portal?x=1"
    assert page_redirect("<script>document.location='http://10.0.0.1/a'</script>") == (
        "http://10.0.0.1/a"
    )
    meta = '<meta http-equiv="refresh" content="0; URL=\'http://10.0.0.1/login\'">'
    assert page_redirect(meta) == "http://10.0.0.1/login"
    reversed_meta = '<meta content="1;url=http://10.0.0.1/b" http-equiv="Refresh">'
    assert page_redirect(reversed_meta) == "http://10.0.0.1/b"


def test_a_page_that_only_reloads_itself_is_not_a_redirect():
    assert page_redirect(FORTIGATE_KEEPALIVE) is None
    assert page_redirect(PFSENSE) is None
    assert page_redirect("") is None
