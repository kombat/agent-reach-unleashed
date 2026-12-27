# -*- coding: utf-8 -*-
"""Run yt-dlp so that it can only connect to public addresses.

Used for links from any site (`web transcribe` / `web watch`). Checking the link
itself is not enough there: a public page can redirect to, embed, or resolve to
an address on the user's own computer or network. Run as a module with yt-dlp's
own arguments. When the user has set a proxy, the proxy looks names up and connects,
so this guard then covers only what bypasses it (localhost, 127.0.0.1 and ::1).
"""

import ipaddress
import os
import socket
import urllib.request
from urllib.parse import urlsplit

BLOCKED = "blocked a connection to a private network address"
EXTERNAL = "this stream needs a separate download program, which is not used for links from any site"
#: Local proxy apps answer DNS with placeholder addresses from this range; it is never a home network.
_PROXY_PLACEHOLDERS = ipaddress.ip_network("198.18.0.0/15")


#: IPv6 ranges whose last 32 bits are the IPv4 address they lead to (NAT64, IPv4-compatible, IPv4-translated).
_CARRIES_IPV4 = [ipaddress.ip_network(n) for n in ("64:ff9b::/96", "::/96", "::ffff:0:0:0/96")]


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address):
        # An IPv6 address can carry an IPv4 one; judge the address it really leads to.
        inner = ip.ipv4_mapped or ip.sixtofour or (
            ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF) if any(ip in net for net in _CARRIES_IPV4) else None)
        if inner is None and ip.is_site_local:
            return False
        ip = inner or ip
    return (ip.is_global and not ip.is_multicast) or (ip.version == 4 and ip in _PROXY_PLACEHOLDERS)


def _proxies() -> set:
    """(host, port) of the user's own proxy: it often runs on this computer and must stay reachable."""
    found = set()
    for kind, value in urllib.request.getproxies().items():
        if kind == "no":
            continue
        try:
            parts = urlsplit(value if "://" in value else f"http://{value}")
            port = parts.port or {"http": 80, "https": 443}.get(parts.scheme, 1080)
        except ValueError:
            continue
        if parts.hostname:
            found.add((parts.hostname.lower(), port))
    return found


def guard() -> None:
    """Make every name lookup in this process fail when it leads to a non-public address."""
    lookup, proxies = socket.getaddrinfo, _proxies()

    def public_only(host, port, *args, **kwargs):
        found = lookup(host, port, *args, **kwargs)
        name = host.decode("ascii", "replace") if isinstance(host, bytes) else str(host or "")
        if (name.lower(), port) not in proxies and not all(_is_public(str(entry[4][0])) for entry in found):
            raise socket.gaierror(socket.EAI_NONAME, BLOCKED)
        return found

    socket.getaddrinfo = public_only


def no_outside_downloaders() -> None:
    """yt-dlp hands some streams to ffmpeg or rtmpdump, which connect on their own, past guard()."""
    from yt_dlp.downloader.external import ExternalFD
    from yt_dlp.downloader.rtmp import RtmpFD

    def refuse(self, filename, info_dict):
        self.report_error(EXTERNAL, tb=False)
        return False

    for downloader in (ExternalFD, RtmpFD):
        downloader.real_download = refuse


def limit_file_size() -> None:
    """yt-dlp's own limit misses files that do not announce their size, and streams sent in pieces."""
    try:
        import resource
    except ImportError:  # Windows: the size is checked after the download instead
        return
    from agent_reach.watch import MAX_VIDEO_BYTES

    limits = [n for n in (MAX_VIDEO_BYTES, *resource.getrlimit(resource.RLIMIT_FSIZE)) if n != resource.RLIM_INFINITY]
    resource.setrlimit(resource.RLIMIT_FSIZE, (min(limits), min(limits)))


if __name__ == "__main__":
    os.environ["YTDLP_NO_PLUGINS"] = "1"  # the user's yt-dlp add-ons may carry logins
    guard()
    limit_file_size()
    import yt_dlp

    no_outside_downloaders()
    yt_dlp.main()
