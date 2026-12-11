"""Captive portals as the keeper meets them, for the portal tests.

Pages are shaped like the real vendors' defaults. `Hostel` is a whole network:
a pfSense portal in front of the internet, optionally a FortiGate behind it,
answering exactly as the kiosk at srihari-HP-t530 saw it. Nothing here touches
the real network.
"""

from urllib.parse import parse_qs

import httpx

PFSENSE_URL = "http://172.20.28.1:8002/index.php?zone=hostelzone"
PFSENSE_REDIRECT = (
    PFSENSE_URL + "&redirurl=http%3A%2F%2Fconnectivitycheck.gstatic.com%2Fgenerate_204"
)

PFSENSE = """<!DOCTYPE html>
<html><head><title>Captive Portal Login</title></head><body>
<p class="error"><!--error--></p>
<form method="post" action="http://172.20.28.1:8002/index.php?zone=hostelzone">
  <input name="auth_user" type="text" placeholder="Username">
  <input name="auth_pass" type="password" placeholder="Password">
  <input name="redirurl" type="hidden" value="http://connectivitycheck.gstatic.com/generate_204">
  <input name="zone" type="hidden" value="hostelzone">
  <input name="accept" type="submit" value="Login">
</form></body></html>"""

# A hostel that customised its page and added a field of its own.
PFSENSE_CUSTOM = PFSENSE.replace(
    '<input name="zone"', '<input name="hostel_block" type="hidden" value="B"><input name="zone"'
)

FORTIGATE_URL = "https://10.255.255.1:1003/fgtauth?53ed86e9beef6628"
FORTIGATE = """<html><body>
<form action="/" method="post">
<input type="hidden" name="4Tredir" value="http://connectivitycheck.gstatic.com/generate_204">
<input type="hidden" name="magic" value="53ed86e9beef6628">
<input type="text" name="username"><input type="password" name="password">
<input type="submit" value="Continue">
</form></body></html>"""

FORTIGATE_KEEPALIVE = """<html><head><meta http-equiv="refresh" content="300"></head>
<body>Authentication Keepalive.
<a href="https://10.255.255.1:1003/logout?0a0b0c">logout</a></body></html>"""

# How a FortiGate intercepts plain HTTP: a 200 whose script sends the browser
# to the login page. No Location header, no form.
HOSTEL_FORTIGATE_URL = "https://172.20.28.1:1003/fgtauth?53ed86e9beef6628"
FORTIGATE_INTERCEPT = (
    '<html><body><script language="JavaScript">'
    f'window.location="{HOSTEL_FORTIGATE_URL}";'
    "</script></body></html>"
)

MIKROTIK_URL = "http://10.5.50.1/login?dst=http%3A%2F%2Fneverssl.com%2F"
MIKROTIK_CHAP = r"""<html><head><script src="/md5.js"></script>
<script>
function doLogin() {
  document.sendin.username.value = document.login.username.value;
  document.sendin.password.value = hexMD5('\011' + document.login.password.value + '\123\045\267');
  document.sendin.submit();
  return false;
}
</script></head><body>
<form name="sendin" action="http://10.5.50.1/login" method="post">
<input type="hidden" name="username"><input type="hidden" name="password">
<input type="hidden" name="dst" value=""><input type="hidden" name="popup" value="true">
</form>
<form name="login" action="http://10.5.50.1/login" method="post" onSubmit="return doLogin()">
<input name="username" type="text"><input name="password" type="password">
<input type="submit" value="OK">
</form></body></html>"""

GENERIC_URL = "http://192.168.10.1/portal"
GENERIC = """<html><body><form action="/auth" method="post">
<input type="text" name="studentid"><input type="password" name="pin">
<input type="hidden" name="token" value="abc123">
<input type="checkbox" name="terms" value="agree">
<button type="submit" name="go" value="1">Sign in</button>
</form></body></html>"""

SOPHOS_URL = "http://172.16.1.1:8090/httpclient.html"
SOPHOS_OK = (
    "<?xml version='1.0' ?><requestresponse><status><![CDATA[LIVE]]></status>"
    "<message><![CDATA[You are signed in as {username}]]></message></requestresponse>"
)
SOPHOS_REFUSED = (
    "<?xml version='1.0' ?><requestresponse><status><![CDATA[LOGIN]]></status>"
    "<message><![CDATA[Login failed. Invalid user name/password. "
    "Please contact the administrator.]]></message></requestresponse>"
)


def resolve_for_tests(host: str) -> list[str]:
    """An address resolves to itself; a few names are pinned; the rest is public."""
    if host[:1].isdigit():
        return [host]
    return {
        "portal.hostel.lan": ["172.20.28.1"],
        "mixed.example": ["172.20.28.1", "142.250.1.1"],
    }.get(host, ["142.250.1.1"])


def form_of(request: httpx.Request) -> dict[str, str]:
    """The fields of a request, whether posted or in the query string."""
    raw = request.content.decode() if request.method == "POST" else request.url.query.decode()
    return {key: values[0] for key, values in parse_qs(raw, keep_blank_values=True).items()}


class Hostel:
    """pfSense in front of the internet, and optionally a FortiGate behind it."""

    def __init__(self, *, password: str = "s3cret!", fortigate: bool = False) -> None:
        self.password = password
        self.link = True
        self.pf_in = False
        self.fg_in = not fortigate
        self.logins: list[tuple[str, dict[str, str]]] = []
        self.keepalives = 0
        self.hosts: list[str] = []

    def kick(self) -> None:
        """Somebody's phone signed in with the same ID and took the session."""
        self.pf_in = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        self.hosts.append(host)
        if not self.link:
            raise httpx.ConnectError("network is unreachable", request=request)
        if host == "172.20.28.1":
            return self._pfsense(request)
        if host == "10.255.255.1":
            return self._fortigate(request)
        if not self.pf_in:
            return httpx.Response(302, headers={"location": PFSENSE_REDIRECT})
        if not self.fg_in:
            return httpx.Response(303, headers={"location": FORTIGATE_URL})
        if host == "connectivitycheck.gstatic.com":
            return httpx.Response(204)
        if host == "detectportal.firefox.com":
            return httpx.Response(200, text="success\n")
        return httpx.Response(200, text="<html>the internet</html>")

    def _pfsense(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            form = form_of(request)
            self.logins.append(("pfsense", form))
            if form.get("auth_pass") == self.password:
                self.pf_in = True
                return httpx.Response(302, headers={"location": form.get("redirurl", "")})
            return httpx.Response(
                200, text=PFSENSE.replace("<!--error-->", "Invalid credentials specified.")
            )
        return httpx.Response(200, text=PFSENSE)

    def _fortigate(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            form = form_of(request)
            self.logins.append(("fortigate", form))
            if form.get("password") == self.password and form.get("magic") == "53ed86e9beef6628":
                self.fg_in = True
                return httpx.Response(
                    303, headers={"location": "https://10.255.255.1:1003/keepalive?0a0b0c"}
                )
            return httpx.Response(
                200, text=FORTIGATE.replace("<body>", "<body>Authentication failed")
            )
        if request.url.path == "/keepalive":
            self.keepalives += 1
            return httpx.Response(200, text=FORTIGATE_KEEPALIVE)
        return httpx.Response(200, text=FORTIGATE)


class ScriptedCut:
    """The cut at srihari-HP-t530 on 2026-12-11, as its journal showed it.

    The internet checks answered 200 with FortiGate's script redirect, the
    pfSense address saved at setup (port 8002) timed out, and the real login
    was a FortiGate on the same host at port 1003.

    Like a real FortiGate, every blocked request is sent to a fresh
    `fgtauth?<magic>`, and only the newest magic is accepted, once.
    """

    def __init__(self, *, password: str = "s3cret!") -> None:
        self.password = password
        self.signed_in = False
        self.logins: list[tuple[str, dict[str, str]]] = []
        self.issued = 0
        self.magic = ""

    def kick(self) -> None:
        self.signed_in = False

    def _new_magic(self) -> str:
        self.issued += 1
        self.magic = f"{0x53ED86E9BEEF0000 + self.issued:016x}"
        return self.magic

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if url.host == "172.20.28.1" and url.port == 8002:
            raise httpx.ConnectTimeout("timed out", request=request)
        if url.host == "172.20.28.1" and url.port == 1003:
            return self._fortigate(request)
        if not self.signed_in:
            fresh = f"https://172.20.28.1:1003/fgtauth?{self._new_magic()}"
            return httpx.Response(
                200, text=FORTIGATE_INTERCEPT.replace(HOSTEL_FORTIGATE_URL, fresh)
            )
        if url.host == "connectivitycheck.gstatic.com":
            return httpx.Response(204)
        if url.host == "detectportal.firefox.com":
            return httpx.Response(200, text="success\n")
        return httpx.Response(200, text="<html>the internet</html>")

    def _fortigate(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            form = form_of(request)
            self.logins.append(("fortigate", form))
            fresh = self.magic and form.get("magic") == self.magic
            if form.get("password") == self.password and fresh:
                self.signed_in = True
                self.magic = ""  # single use
                return httpx.Response(
                    303, headers={"location": "https://172.20.28.1:1003/keepalive?0a0b0c"}
                )
            return httpx.Response(
                200, text=FORTIGATE.replace("<body>", "<body>Authentication failed")
            )
        if request.url.path == "/keepalive":
            return httpx.Response(200, text=FORTIGATE_KEEPALIVE)
        asked = request.url.query.decode()
        if request.url.path == "/fgtauth" and asked == self.magic:
            return httpx.Response(200, text=FORTIGATE.replace("53ed86e9beef6628", asked))
        # A stale or missing code: FortiGate shows no login form for it.
        return httpx.Response(200, text="<html><body>Session expired.</body></html>")
