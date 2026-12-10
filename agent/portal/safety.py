"""May the hostel login be sent to this address?

A captive portal lives on the hostel's own network. A login page asking for the
password from a public address is not the hostel's -- a hijacked DNS answer, or
a redirect to a look-alike -- and sending it there hands somebody's student ID
to a stranger. So the password goes only to private addresses, or to a host
somebody named on purpose in the credentials file.

Every address a name resolves to must be private: one public answer among
private ones is exactly what a rebinding trick looks like.
"""

import ipaddress
import socket
from collections.abc import Callable, Iterable
from urllib.parse import urlsplit

PRIVATE_NETWORKS = tuple(
    ipaddress.ip_network(net)
    for net in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "100.64.0.0/10",  # carrier-grade NAT, which some campus networks use inside
        "169.254.0.0/16",
    )
)

Resolver = Callable[[str], list[str]]


def resolve(host: str) -> list[str]:
    """Every IPv4 address `host` resolves to. An address resolves to itself."""
    infos = socket.getaddrinfo(host, None, family=socket.AF_INET, proto=socket.IPPROTO_TCP)
    return sorted({info[4][0] for info in infos})


def is_private(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return ip.version == 4 and any(ip in net for net in PRIVATE_NETWORKS)


def host_of(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def may_receive_login(
    url: str, *, allowed_hosts: Iterable[str] = (), resolver: Resolver = resolve
) -> bool:
    """True when the username and password may be sent to `url`."""
    host = host_of(url)
    if not host:
        return False
    if host in {name.strip().lower() for name in allowed_hosts if name.strip()}:
        return True
    try:
        addresses = resolver(host)
    except OSError:
        return False
    return bool(addresses) and all(is_private(address) for address in addresses)
