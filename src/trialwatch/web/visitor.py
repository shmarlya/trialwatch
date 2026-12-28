"""Which network address a visitor sends from, for the limits on sign-in and on reports of incorrect data.

The site is behind Coolify's proxy, and Cloudflare is in front of that. X-Forwarded-For may start with whatever the
visitor wrote into it, and uvicorn takes that first entry. Its last entry is written by our own proxy: whoever
connected to it. When that is Cloudflare, Cloudflare names its visitor in CF-Connecting-IP; from anyone else that
header is made up. Not told apart: somebody's own Cloudflare Worker that finds our server's address and calls it
directly. The limit for the whole site stays for that."""

import ipaddress

from fastapi import Request

from trialwatch import config

# https://www.cloudflare.com/ips (last changed 2023-09-28). With one missing, its visitors share one limit.
CLOUDFLARE = tuple(
    ipaddress.ip_network(network)
    for network in (
        "103.21.244.0/22",
        "103.22.200.0/22",
        "103.31.4.0/22",
        "104.16.0.0/13",
        "104.24.0.0/14",
        "108.162.192.0/18",
        "131.0.72.0/22",
        "141.101.64.0/18",
        "162.158.0.0/15",
        "172.64.0.0/13",
        "173.245.48.0/20",
        "188.114.96.0/20",
        "190.93.240.0/20",
        "197.234.240.0/22",
        "198.41.128.0/17",
        "2400:cb00::/32",
        "2606:4700::/32",
        "2803:f800::/32",
        "2405:b500::/32",
        "2405:8100::/32",
        "2a06:98c0::/29",
        "2c0f:f248::/32",
    )
)


def _parsed(text: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        address = ipaddress.ip_address(text.strip())
    except ValueError:
        return None
    if address.version == 6 and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def _is_cloudflare(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    for network in CLOUDFLARE:
        if address in network:
            return True
    return False


def network_address(request: Request) -> str:
    """The address to count tries by. For IPv6 the network's first half: one connection has all addresses in it."""
    connected = "unknown"
    if request.client is not None:
        connected = request.client.host
    if config.behind_proxy():
        forwarded = ",".join(request.headers.getlist("x-forwarded-for"))
        if forwarded:
            connected = forwarded.rsplit(",", 1)[-1].strip()
    address = _parsed(connected)
    if address is None:
        return connected[:100]
    if config.behind_proxy() and _is_cloudflare(address):
        visitor = _parsed(request.headers.get("cf-connecting-ip", ""))
        if visitor is not None:
            address = visitor
    if address.version == 6:
        return str(ipaddress.ip_network((address, 64), strict=False))
    return str(address)
