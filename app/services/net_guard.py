"""
Outbound connections to an address somebody typed into the panel.

A few of the server's connections go wherever the panel points them: the
proxy list import, a proxy itself, the Telegram relay and proxy, the SMTP
host. Each accepts public addresses only — every address a name resolves
to, not just the first, since a name can answer with one public and one
internal address. Loopback, private, link-local (the cloud metadata address
among them), shared carrier-grade NAT, reserved, multicast and unspecified
addresses are refused, and so is an IPv6 address that only wraps one of them.

fetch_text() connects to the address it checked, not to the name again, so
a name that answers differently a moment later changes nothing, and follows
redirects by hand, checking every hop the same way. pin_https() does the same
for the Telegram relay, and finds its address even when the server's own
resolver will not (see there).

The cluster's own egress policy says the same thing one layer down; this
stands on its own without it.
"""
import asyncio
import ipaddress
import socket
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple
from urllib.parse import SplitResult, urljoin, urlsplit

import httpx

RESOLVE_TIMEOUT = 5.0
MAX_REDIRECTS = 3

REFUSED = "نشانی‌های داخلی و خصوصی پذیرفته نمی‌شوند؛ فقط نشانی عمومی اینترنت"


class BlockedAddress(ValueError):
    """Not a public address, or not a URL this may fetch. The message is
    Persian, for the panel."""


def is_ip(host: str) -> bool:
    """A literal address rather than a name."""
    try:
        ipaddress.ip_address((host or "").strip().strip("[]").split("%", 1)[0])
        return True
    except ValueError:
        return False


def is_public(ip: str) -> bool:
    """A globally routable unicast address. is_global alone is not enough:
    it calls 224.0.0.1 and ff02::1 global, and on the image's Python 3.10
    2002:7f00:1:: too — which is 127.0.0.1, wrapped."""
    try:
        addr = ipaddress.ip_address(ip.split("%", 1)[0])      # an IPv6 zone is not the address
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address):
        # ::ffff:a.b.c.d and 2002:aabb:ccdd:: are the IPv4 address they carry
        addr = addr.ipv4_mapped or addr.sixtofour or addr
    return addr.is_global and not (addr.is_multicast or addr.is_reserved or addr.is_unspecified)


async def resolve_public(host: str, port: int) -> List[str]:
    """Every address `host` has, or BlockedAddress when any is not public
    (or it has none)."""
    host = (host or "").strip().strip("[]")
    if not host:
        raise BlockedAddress("نشانی خالی است")
    try:
        addrs = [str(ipaddress.ip_address(host))]
    except ValueError:
        try:
            infos = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(
                host, port, type=socket.SOCK_STREAM), timeout=RESOLVE_TIMEOUT)
        except (OSError, asyncio.TimeoutError, UnicodeError):
            raise BlockedAddress(f"نام «{host[:80]}» پیدا نشد") from None
        addrs = list(dict.fromkeys(str(info[4][0]) for info in infos))
    if not addrs or not all(is_public(a) for a in addrs):
        raise BlockedAddress(REFUSED)
    return addrs


def _split(url: str, schemes) -> Tuple[SplitResult, int]:
    try:
        parts = urlsplit((url or "").strip())
        port = parts.port
    except ValueError:
        raise BlockedAddress("نشانی شکل درستی ندارد") from None
    if parts.scheme.lower() not in schemes:
        raise BlockedAddress("فقط نشانی " + " یا ".join(schemes) + " پذیرفته می‌شود")
    if not parts.hostname:
        raise BlockedAddress("نشانی شکل درستی ندارد")
    return parts, port or (443 if parts.scheme.lower() == "https" else 80)


async def check_url(url: str, schemes=("http", "https")) -> List[str]:
    """A URL the server may fetch: one of `schemes`, no user:password@ part,
    and a host that is public all the way down. Returns its addresses."""
    parts, port = _split(url, schemes)
    if parts.username is not None or parts.password is not None:
        raise BlockedAddress("نشانی نباید نام کاربری یا رمز داشته باشد")
    return await resolve_public(parts.hostname or "", port)


async def check_proxy(url: str) -> List[str]:
    """A proxy URL — scheme://[user:pass@]host:port — whose host is public."""
    parts, port = _split(url, ("http", "https", "socks5", "socks5h", "socks4"))
    return await resolve_public(parts.hostname or "", port)


def _at(parts: SplitResult, ip: str) -> str:
    """The URL with its host replaced by the address that was checked."""
    host = f"[{ip}]" if ":" in ip else ip
    return parts._replace(netloc=f"{host}:{parts.port}" if parts.port else host).geturl()


async def fetch_text(url: str, *, max_bytes: int = 1_000_000, timeout: float = 30.0) -> str:
    """GET a public URL and return its body as text, at most `max_bytes` of
    it, within `timeout` seconds overall — redirects included, each one
    checked as the first was."""
    async def go():
        nonlocal url
        for _ in range(MAX_REDIRECTS + 1):
            addrs = await check_url(url)
            parts = urlsplit(url)
            # Connect to the address just checked; the name travels in the
            # Host header, and in TLS as SNI and the certificate's name.
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False) as client:
                async with client.stream("GET", _at(parts, addrs[0]), headers={"Host": parts.netloc},
                                         extensions={"sni_hostname": parts.hostname}) as r:
                    if r.is_redirect:
                        url = urljoin(url, r.headers["location"])
                        continue
                    r.raise_for_status()
                    body = bytearray()
                    async for chunk in r.aiter_bytes():
                        body += chunk
                        if len(body) >= max_bytes:
                            break
                    return bytes(body[:max_bytes]).decode(r.encoding or "utf-8", errors="replace")
        raise BlockedAddress("تغییر مسیر بیش از حد")
    return await asyncio.wait_for(go(), timeout)


# ── a relay set on the panel, found even when the server's DNS will not ─────
# The Telegram relay is a Cloudflare Worker on a name of our own. The
# server's resolver is asked first, with time to answer and one retry. On an
# Iranian network it can still say nothing, say it too late, or answer a
# filtered name with the filter's internal address — and the relay used to be
# refused as «not found» while it was up the whole time (issue #46). Then the
# name goes to a DNS-over-HTTPS resolver reached at its own address, fixed
# below: nothing on the panel or in a request picks where that question goes.
# Root can also name the relay's address outright (a Cloudflare address that
# works from the server).
#
# Whichever way the address came, it must be public, and the connection goes
# to that address with the relay's name as Host and SNI — so TLS still checks
# the relay's own certificate, and an address that is not the relay fails
# closed before the bot token is sent.

SYSTEM_RESOLVE_BUDGET = 10.0     # seconds for the server's resolver, its retry included
DOH_TIMEOUT = 5.0                # per DNS-over-HTTPS resolver
# By address, so asking them needs no DNS; each one's certificate names it.
DOH_RESOLVERS: Tuple[str, ...] = ("https://1.1.1.1/dns-query", "https://8.8.8.8/resolve")
PIN_TTL = 300.0                  # how long a found address is reused

# How the address was found — for «تست همهٔ راه‌ها».
VIA_FA = {"dns": "DNS سرور", "doh": "DNS-over-HTTPS", "fixed": "نشانی IP ثابت", "literal": "نشانی IP خود آدرس"}

FIX_IT = "اگر آدرس رله درست است، در کارت بکاپ «نشانی IP ثابت رله» را وارد کنید (فقط root)"
RELAY_NOT_FOUND = "DNS سرور نام رله «{host}» را پیدا نکرد و DNS-over-HTTPS هم از سرور جواب نداد. " + FIX_IT
RELAY_FILTERED = ("DNS سرور برای نام رله «{host}» نشانی داخلی داد (معمولاً پاسخ فیلترینگ) و "
                  "DNS-over-HTTPS هم از سرور جواب نداد. " + FIX_IT)
RELAY_NO_SUCH_NAME = "نام رله «{host}» در DNS عمومی هم پیدا نشد؛ آدرس رله را در کارت بکاپ بررسی کنید"
RELAY_DOH_INTERNAL = "نام رله «{host}» در DNS عمومی هم به نشانی داخلی می‌رسد؛ رله باید نشانی عمومی اینترنت داشته باشد"
FIXED_REFUSED = "نشانی IP ثابت رله باید یک نشانی عمومی اینترنت باشد؛ نشانی داخلی و خصوصی پذیرفته نمی‌شود"


@dataclass(frozen=True)
class Pinned:
    """Where a request to `host` goes: `ip`, with `host` still named in the
    Host header and in TLS."""
    host: str
    netloc: str
    ip: str
    via: str        # dns | doh | fixed | literal

    def url(self, url: str) -> str:
        return _at(urlsplit(url), self.ip)

    @property
    def headers(self) -> Dict[str, str]:
        return {"Host": self.netloc}

    @property
    def extensions(self) -> Dict[str, str]:
        return {"sni_hostname": self.host}


_pins: Dict[str, Tuple[float, Pinned]] = {}
_clock = time.monotonic          # the cache's clock, on its own so a test can move it


def forget(pin: Optional[Pinned]) -> None:
    """Drop a found address that did not work, so the next call looks again."""
    if pin is not None and pin.via in ("dns", "doh"):
        _pins.pop(pin.netloc.lower(), None)


async def _system_lookup(host: str, port: int) -> List[str]:
    """The server's own resolver: its addresses, or [] when it gives none in
    time. «Try again» is tried again, once, inside the same budget."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + SYSTEM_RESOLVE_BUDGET
    for attempt in range(2):
        left = deadline - loop.time()
        if left <= 0:
            break
        try:
            infos = await asyncio.wait_for(loop.getaddrinfo(host, port, type=socket.SOCK_STREAM), timeout=left)
            return list(dict.fromkeys(str(info[4][0]) for info in infos))
        except socket.gaierror as e:
            if e.errno != socket.EAI_AGAIN:
                return []
            if attempt == 0:
                await asyncio.sleep(min(0.2, max(0.0, deadline - loop.time())))
        except (OSError, asyncio.TimeoutError, UnicodeError):
            return []
    return []


async def _doh_lookup(host: str) -> Optional[List[str]]:
    """The name's IPv4 addresses as a DNS-over-HTTPS resolver has them — []
    when the name has none — or None when no resolver could be asked."""
    for url in DOH_RESOLVERS:
        try:
            async with httpx.AsyncClient(timeout=DOH_TIMEOUT, trust_env=False, follow_redirects=False) as client:
                r = await client.get(url, params={"name": host, "type": "A"},
                                     headers={"accept": "application/dns-json"})
            body = r.json() if r.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            continue
        # 0 is an answer, 3 is «no such name»; anything else, ask the next one
        if not isinstance(body, dict) or body.get("Status") not in (0, 3):
            continue
        answers = [a for a in body.get("Answer") or [] if isinstance(a, dict) and a.get("type") == 1]
        return list(dict.fromkeys(str(a.get("data", "")).strip() for a in answers))
    return None


async def pin_https(url: str, *, fixed_ip: str = "", fresh: bool = False) -> Pinned:
    """Where to connect for an https:// base the panel set: `fixed_ip` when
    root named one; else the server's resolver; else DNS-over-HTTPS. Every
    address must be public. A found address is reused for PIN_TTL seconds
    unless `fresh`. Raises BlockedAddress, saying what to do."""
    parts, port = _split(url, ("https",))
    if parts.username is not None or parts.password is not None:
        raise BlockedAddress("نشانی نباید نام کاربری یا رمز داشته باشد")
    host = parts.hostname or ""
    netloc = parts.netloc
    if (fixed_ip or "").strip():
        ip = fixed_ip.strip().strip("[]")
        if not is_ip(ip) or not is_public(ip):
            raise BlockedAddress(FIXED_REFUSED)
        return Pinned(host, netloc, str(ipaddress.ip_address(ip)), "fixed")
    if is_ip(host):
        if not is_public(host):
            raise BlockedAddress(REFUSED)
        return Pinned(host, netloc, host, "literal")

    key = netloc.lower()
    hit = _pins.get(key)
    if hit and not fresh and hit[0] > _clock():
        return hit[1]

    said = await _system_lookup(host, port)
    if said and all(is_public(a) for a in said):
        # IPv4 first: a pod without an IPv6 route would wait out the AAAA one
        pinned = Pinned(host, netloc, sorted(said, key=lambda a: ":" in a)[0], "dns")
    else:
        found = await _doh_lookup(host)
        if found is None:
            raise BlockedAddress((RELAY_FILTERED if said else RELAY_NOT_FOUND).format(host=host[:80]))
        if not found:
            raise BlockedAddress(RELAY_NO_SUCH_NAME.format(host=host[:80]))
        if not all(is_public(a) for a in found):
            raise BlockedAddress(RELAY_DOH_INTERNAL.format(host=host[:80]))
        pinned = Pinned(host, netloc, found[0], "doh")
    _pins[key] = (_clock() + PIN_TTL, pinned)
    return pinned
