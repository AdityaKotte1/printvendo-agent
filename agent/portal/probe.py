"""Is the internet there, blocked by a login page, or gone?

Two public checks that answer a known way when the internet is open: Google's
`generate_204` and Firefox's `success.txt`. Redirects are not followed, so a
portal's redirect is seen as what it is and its address kept. Two checks, so
one CDN having a bad minute is not read as "offline".

When neither answers, the portal may be blocking DNS until you log in. The saved
portal address and the last portal seen are tried before concluding DOWN.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import urljoin

import httpx

# (address, status an open internet answers, body it answers or "" for any)
CHECKS = (
    ("http://connectivitycheck.gstatic.com/generate_204", 204, ""),
    ("http://detectportal.firefox.com/success.txt", 200, "success"),
)
TIMEOUT = 8.0


class Verdict(StrEnum):
    ONLINE = "online"
    BLOCKED = "blocked"
    DOWN = "down"


@dataclass(frozen=True)
class Probe:
    verdict: Verdict
    url: str = ""
    page: str = ""


def probe(client: httpx.Client, portal: httpx.Client, *, fallbacks: Iterable[str] = ()) -> Probe:
    """`client` checks the public internet; `portal` may reach self-signed portals."""
    for url, status, body in CHECKS:
        try:
            response = client.get(url, follow_redirects=False, timeout=TIMEOUT)
        except httpx.HTTPError:
            continue
        if response.status_code == status and (not body or response.text.strip() == body):
            return Probe(Verdict.ONLINE)
        location = response.headers.get("location")
        if response.is_redirect and location:
            return Probe(Verdict.BLOCKED, urljoin(url, location))
        if 200 <= response.status_code < 300:
            return Probe(Verdict.BLOCKED, url, response.text)
        # An error from the check itself says nothing either way; try the next.

    for url in fallbacks:
        if not url:
            continue
        try:
            response = portal.get(url, follow_redirects=True, timeout=TIMEOUT)
        except httpx.HTTPError:
            continue
        return Probe(Verdict.BLOCKED, str(response.url), response.text)
    return Probe(Verdict.DOWN)
