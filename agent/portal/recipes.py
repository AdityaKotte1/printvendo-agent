"""How to log in to each kind of captive portal.

A recipe is two functions: `matches(url, page)` says whether this is its kind
of portal, and `login(ctx, url, page)` sends the credentials. They are tried in
order and the first match is used -- the named vendors first, because a generic
guess at a FortiGate page would miss its `magic` token, and the generic form
last.

A recipe never decides whether the login *worked*: only the internet answering
afterwards says that (`keeper.py`). What it does report is a refusal, so a
wrong password can be told apart from everything else and slowed down before
the hostel locks the ID.

Every request carrying the credentials goes through `Context.submit`, which
asks `safety` first. There is no other way to send them.
"""

import hashlib
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import parse_qs, quote, urljoin, urlsplit

import httpx

from agent.portal.forms import find_forms, login_form, page_redirect, refresh_seconds
from agent.portal.safety import Resolver, host_of, may_receive_login, resolve

ANSWER_KEPT = 2048


class Kind(StrEnum):
    SUBMITTED = "submitted"  # the portal took the form; whether it worked is the probe's call
    REFUSED = "refused"  # the portal said no: almost always a wrong password
    NOT_UNDERSTOOD = "not_understood"  # the page is not the shape this recipe needs
    UNSAFE = "unsafe"  # the login would have gone to a public address
    UNREACHABLE = "unreachable"  # the portal did not answer


@dataclass(frozen=True)
class Creds:
    username: str
    password: str

    def __repr__(self) -> str:  # a password must never reach a log line by accident
        return f"Creds(username={self.username!r}, password='***')"


@dataclass
class Attempt:
    kind: Kind
    recipe: str
    detail: str = ""
    answer: str = ""
    landed: str = ""
    keepalive_url: str = ""
    keepalive_every: int = 0


def _now_ms() -> int:
    return int(time.time() * 1000)


@dataclass
class Context:
    portal: httpx.Client
    creds: Creds
    allowed_hosts: tuple[str, ...] = ()
    resolver: Resolver = resolve
    now_ms: Callable[[], int] = _now_ms

    def safe(self, url: str) -> bool:
        return may_receive_login(url, allowed_hosts=self.allowed_hosts, resolver=self.resolver)

    def page(self, url: str) -> tuple[str, str]:
        """Fetch a portal page. It carries no credentials, so redirects are followed."""
        response = self.portal.get(url, follow_redirects=True, timeout=15)
        return str(response.url), response.text

    def follow(self, url: str, page: str, *, hops: int = 3) -> tuple[str, str]:
        """Go where a formless page's script or meta refresh points. Sends nothing.

        FortiGate answers plain HTTP with a 200 whose script moves the browser
        to its login page; without this the page reads as "no login form".
        """
        for _ in range(hops):
            if login_form(page) is not None:
                break
            target = page_redirect(page)
            if not target:
                break
            url, page = self.page(urljoin(url, target))
        return url, page

    def submit(
        self, recipe: str, url: str, data: dict[str, str], *, method: str = "post"
    ) -> Attempt:
        if not self.safe(url):
            return Attempt(
                Kind.UNSAFE,
                recipe,
                f"refused to send the login to {host_of(url) or url}, "
                "which is not a private address",
            )
        try:
            if method == "get":
                response = self.portal.get(url, params=data, follow_redirects=False, timeout=20)
            else:
                response = self.portal.post(url, data=data, follow_redirects=False, timeout=20)
            landed = url
            for _ in range(5):
                location = response.headers.get("location")
                if not (response.is_redirect and location):
                    break
                landed = urljoin(landed, location)
                # Off the portal means the portal let us go: not ours to visit.
                # Redirects are followed with GET, so the form is never re-sent.
                if not self.safe(landed):
                    break
                response = self.portal.get(landed, follow_redirects=False, timeout=20)
        except httpx.HTTPError as exc:
            return Attempt(Kind.UNREACHABLE, recipe, f"{type(exc).__name__}: {exc}")

        text = "" if response.is_redirect else response.text
        return Attempt(
            Kind.REFUSED if refused(text) else Kind.SUBMITTED,
            recipe,
            f"the portal answered {response.status_code}",
            answer=text[:ANSWER_KEPT],
            landed=landed,
        )


_REFUSAL = re.compile(
    r"\b(invalid|incorrect|wrong|denied|failed|failure|not authori[sz]ed)\b", re.I
)


def visible_text(page: str) -> str:
    """What a person would read: CDATA unwrapped, scripts and tags removed."""
    page = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", page, flags=re.S)
    page = re.sub(r"<(script|style)\b.*?</\1\s*>", " ", page, flags=re.S | re.I)
    return re.sub(r"<[^>]+>", " ", page)


def refused(page: str) -> bool:
    """The portal's answer says no: an error message, or the login form again."""
    if not page:
        return False
    return bool(_REFUSAL.search(visible_text(page))) or login_form(page) is not None


@dataclass(frozen=True)
class Recipe:
    name: str
    matches: Callable[[str, str], bool]
    login: Callable[[Context, str, str], Attempt]


# -- pfSense -------------------------------------------------------------------


def _zone(url: str) -> str:
    return parse_qs(urlsplit(url).query).get("zone", [""])[0]


def _pfsense_matches(url: str, page: str) -> bool:
    if _zone(url) and urlsplit(url).path.endswith("index.php"):
        return True
    form = login_form(page)
    return form is not None and {"auth_user", "auth_pass"} <= form.names()


def _pfsense_login(ctx: Context, url: str, page: str) -> Attempt:
    """`auth_user`, `auth_pass`, `zone`, `redirurl`, `accept`, back to the page.

    With no page -- a portal that would not show it -- the same POST goes
    blind, which is what the hand-written keeper in KIOSK-UBUNTU.md did.
    """
    form = login_form(page)
    data = form.defaults() if form else {}
    action = urljoin(url, form.action) if form and form.action else url
    data["auth_user"] = ctx.creds.username
    data["auth_pass"] = ctx.creds.password
    if _zone(url):
        data.setdefault("zone", _zone(url))
    data.setdefault("redirurl", "http://neverssl.com/")
    data.setdefault("accept", "Continue")
    return ctx.submit("pfsense", action, data)


# -- FortiGate -----------------------------------------------------------------

_KEEPALIVE = re.compile(r"https?://[^\s\"'<>]+/keepalive\?[0-9A-Za-z]+")
FORTIGATE_PORTS = (1000, 1003)
FORTIGATE_REFRESH_DEFAULT = 300


def _fortigate_matches(url: str, page: str) -> bool:
    parts = urlsplit(url)
    if parts.path.startswith("/fgtauth") or parts.port in FORTIGATE_PORTS:
        return True
    form = login_form(page)
    return form is not None and {"magic", "username", "password"} <= form.names()


def _fortigate_login(ctx: Context, url: str, page: str) -> Attempt:
    """POST the page's hidden `magic` and `4Tredir` with the login.

    The magic is single-use and comes in the redirect, so a saved address is no
    use here: the page has to be the one the portal just served.
    """
    form = login_form(page)
    if form is None or "magic" not in form.names():
        return Attempt(
            Kind.NOT_UNDERSTOOD,
            "fortigate",
            "the page has no login form with a magic token",
            answer=page[:ANSWER_KEPT],
        )
    data = form.defaults()
    data["username"] = ctx.creds.username
    data["password"] = ctx.creds.password
    attempt = ctx.submit("fortigate", urljoin(url, form.action or "/"), data)
    if "/keepalive" in urlsplit(attempt.landed).path:
        attempt.keepalive_url = attempt.landed
    elif match := _KEEPALIVE.search(attempt.answer):
        attempt.keepalive_url = match.group(0)
    if attempt.keepalive_url:
        # A minute early: a missed reload is a cut.
        every = refresh_seconds(attempt.answer) or FORTIGATE_REFRESH_DEFAULT
        attempt.keepalive_every = max(60, every - 60)
    return attempt


# -- Sophos / Cyberoam ---------------------------------------------------------

SOPHOS_PORT = 8090
SOPHOS_KEEPALIVE_SECONDS = 180


def _sophos_matches(url: str, page: str) -> bool:
    parts = urlsplit(url)
    return parts.port == SOPHOS_PORT or "httpclient.html" in parts.path


def _sophos_login(ctx: Context, url: str, page: str) -> Attempt:
    parts = urlsplit(url)
    base = f"{parts.scheme}://{parts.netloc}"
    stamp = ctx.now_ms()
    data = {
        "mode": "191",
        "username": ctx.creds.username,
        "password": ctx.creds.password,
        "a": str(stamp),
        "producttype": "0",
    }
    attempt = ctx.submit("sophos", f"{base}/login.xml", data)
    if attempt.kind is Kind.SUBMITTED:
        # Sophos logs a client out unless it checks in every few minutes.
        attempt.keepalive_url = (
            f"{base}/live?mode=192&username={quote(ctx.creds.username)}&a={stamp}&producttype=0"
        )
        attempt.keepalive_every = SOPHOS_KEEPALIVE_SECONDS
    return attempt


# -- MikroTik hotspot ----------------------------------------------------------

_CHAP = re.compile(
    r"hexMD5\(\s*'((?:\\[0-7]{3})*)'\s*\+\s*document\.\w+\.password\.value"
    r"\s*\+\s*'((?:\\[0-7]{3})*)'\s*\)"
)


def _octal(escaped: str) -> bytes:
    return bytes(int(code, 8) for code in re.findall(r"\\([0-7]{3})", escaped))


def chap_password(chap_id: bytes, password: str, challenge: bytes) -> str:
    """What MikroTik's login page computes in JavaScript before submitting."""
    return hashlib.md5(chap_id + password.encode() + challenge, usedforsecurity=False).hexdigest()


def _mikrotik_matches(url: str, page: str) -> bool:
    if _CHAP.search(page or ""):
        return True
    form = login_form(page)
    return (
        form is not None
        and "dst" in form.names()
        and urlsplit(urljoin(url, form.action)).path.endswith("/login")
    )


def _mikrotik_login(ctx: Context, url: str, page: str) -> Attempt:
    chap = _CHAP.search(page or "")
    form = None
    if chap:
        # Two forms: `login`, which a person types into, and `sendin`, which the
        # page's script fills with the hashed password and submits.
        form = next((f for f in find_forms(page) if f.name == "sendin"), None)
    form = form or login_form(page)
    if form is None:
        return Attempt(
            Kind.NOT_UNDERSTOOD, "mikrotik", "no login form on the page", answer=page[:ANSWER_KEPT]
        )
    data = form.defaults()
    data["username"] = ctx.creds.username
    data["password"] = (
        chap_password(_octal(chap.group(1)), ctx.creds.password, _octal(chap.group(2)))
        if chap
        else ctx.creds.password
    )
    method = "get" if form.method == "get" else "post"
    return ctx.submit("mikrotik", urljoin(url, form.action or url), data, method=method)


# -- anything else with a login form -----------------------------------------------


def _generic_matches(url: str, page: str) -> bool:
    return login_form(page) is not None


def _generic_login(ctx: Context, url: str, page: str) -> Attempt:
    form = login_form(page)
    user_field = form.username_field() if form else None
    password_field = form.password_field() if form else None
    if form is None or user_field is None or password_field is None:
        return Attempt(
            Kind.NOT_UNDERSTOOD,
            "generic",
            "could not tell which box is the username",
            answer=page[:ANSWER_KEPT],
        )
    data = form.defaults()
    data[user_field.name] = ctx.creds.username
    data[password_field.name] = ctx.creds.password
    method = "get" if form.method == "get" else "post"
    return ctx.submit("generic", urljoin(url, form.action or url), data, method=method)


PFSENSE = Recipe("pfsense", _pfsense_matches, _pfsense_login)
FORTIGATE = Recipe("fortigate", _fortigate_matches, _fortigate_login)
SOPHOS = Recipe("sophos", _sophos_matches, _sophos_login)
MIKROTIK = Recipe("mikrotik", _mikrotik_matches, _mikrotik_login)
GENERIC = Recipe("generic", _generic_matches, _generic_login)
RECIPES = (PFSENSE, FORTIGATE, SOPHOS, MIKROTIK, GENERIC)


def choose(url: str, page: str, hint: str = "") -> tuple[Recipe | None, str]:
    """The recipe for this portal, and the address to log in at.

    The page decides first. `hint` -- the portal address saved at setup -- is
    used only when the page says nothing, and then it is also where the login
    goes, since `url` is whatever the probe happened to reach.
    """
    for recipe in RECIPES:
        if recipe.matches(url, page):
            return recipe, url
    if hint:
        for recipe in RECIPES[:-1]:  # the generic recipe needs a page to read
            if recipe.matches(hint, ""):
                return recipe, hint
    return None, url
