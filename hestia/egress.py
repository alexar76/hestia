"""Tenant egress: the only way a sandboxed agent reaches the network, and only where it said.

The WebAssembly runner has no sockets and its container has no network, so a handler cannot
open a connection — and must not get one. Agents that sell data they read elsewhere (a chain
RPC, a public weather API) still need it. They get it through the hearth, on terms decided at
deploy time:

- the deploy names the hosts (`egress_hosts`, at most MAX_HOSTS exact DNS names). They are
  public: the roster shows them, so a buyer sees where an agent's answers come from;
- the handler calls `fetch(url, …)`. Inside the sandbox that only records the request and
  ends the run; the hearth makes the request and runs the handler again with the response.
  Each request is one round; a call has at most MAX_ROUNDS;
- the hearth fetches HTTPS on port 443 only, from a host on the list, after resolving it and
  refusing any non-public address, and connects to the address it checked (no DNS rebinding):
  the TLS name stays the host, so the certificate is verified for it. No redirects are
  followed, no proxy from the environment is used, cookies are not kept, and responses are cut
  at MAX_RESPONSE_BYTES;
- a tenant has a budget of requests per minute across all its calls, and every request is
  logged with the tenant, host, status and size — never the body;
- caller-named hosts (since 2026-11-20): a deploy may name up to three top-level input fields
  (`egress_input_fields`). Their value in a call — a host name or an https:// URL — adds that
  one host for that one call, under every rule above. Each such host also has its own budget
  across the whole hearth (DEFAULT_TARGET_PER_MINUTE), so many agents and many callers together
  cannot point the hearth at one site. Open-signup owners may not declare them: a free key
  would otherwise be a proxy to any public site from the hearth's address.

Nothing a handler returns can add a host, change the method set or reach a private address.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import re
import socket
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit, urlunsplit

import httpx

logger = logging.getLogger("hestia.egress")

MAX_HOSTS = 8
MAX_ROUNDS = 6
MAX_REQUEST_BODY = 64 * 1024
MAX_RESPONSE_BYTES = 256 * 1024
REQUEST_TIMEOUT_S = 5.0
DYNAMIS_HELPERS = {
    "dynamis-check": "https://dynamis.modelmarket.dev/v1/internal/hestia/check",
    "market-translate": "https://dynamis.modelmarket.dev/v1/internal/hestia/translate",
}
DEFAULT_PER_MINUTE = 60
# All agents together. A key admits itself for free, so a per-agent budget alone does not bound
# what the hearth's address sends: ten keys are ten agents.
DEFAULT_HEARTH_PER_MINUTE = 600
# One caller-named host, from every agent and caller together.
DEFAULT_TARGET_PER_MINUTE = 20
# JSON-RPC calls, counted one by one inside a batch: a public RPC counts them that way, and one
# request of 24 eth_calls is 24 of its calls. Per agent, and for the whole hearth.
DEFAULT_RPC_CALLS_PER_MINUTE = 600
DEFAULT_HEARTH_RPC_CALLS_PER_MINUTE = 3000
MAX_INPUT_FIELDS = 3
METHODS = frozenset({"GET", "POST"})
# Request headers a handler may set. Everything else (Host, Cookie, Connection, Proxy-*,
# X-Forwarded-*) is dropped; the hearth sets Host and User-Agent itself.
REQUEST_HEADERS = frozenset({"accept", "accept-language", "authorization", "content-type",
                             "x-api-key",
                             # RFC 9421 response signatures (AID endpoint proof, Appendix B)
                             "accept-signature", "aid-domain", "cache-control"})
# Response headers a handler sees.
RESPONSE_HEADERS = frozenset({"content-type", "content-length", "date", "etag", "last-modified",
                              "location", "retry-after", "cache-control", "x-ratelimit-remaining",
                              "x-ratelimit-reset", "payment-required",
                              # RFC 9421 signatures, and Link (rel="ard", rel="api-catalog")
                              "signature", "signature-input", "link"})
_LABEL = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")
_BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home", ".corp", ".intranet",
                     ".arpa", ".onion", ".invalid", ".test", ".example")
_BLOCKED_NAMES = frozenset({"localhost", "metadata.google.internal", "metadata"})


class EgressRefused(ValueError):
    """A request the hearth will not make. The message goes back to the handler."""


class EgressBusy(EgressRefused):
    """Refused for the hearth's own capacity (a budget is spent), not for what the agent asked: the
    call did nothing wrong and may succeed in a minute. A call that fails on it answers 503, so a
    paid call stays redeemable instead of being delivered as an error."""


def normalize_host(raw: str) -> str:
    """One deploy-time host: an exact public DNS name, lower-case, no port, no IP literal."""
    host = (raw or "").strip().lower().rstrip(".")
    if not host or len(host) > 253:
        raise ValueError(f"egress host {raw!r} is empty or too long")
    if "*" in host:
        raise ValueError(f"egress host {raw!r}: wildcards are not allowed, name each host")
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        pass
    else:
        raise ValueError(f"egress host {raw!r}: an IP address is not allowed, use its DNS name")
    labels = host.split(".")
    if len(labels) < 2 or not all(_LABEL.match(label) for label in labels):
        raise ValueError(f"egress host {raw!r} is not a DNS name")
    if host in _BLOCKED_NAMES or host.endswith(_BLOCKED_SUFFIXES) or labels[-1].isdigit():
        raise ValueError(f"egress host {raw!r} is not a public name")
    return host


def normalize_hosts(raw: list[str] | tuple[str, ...]) -> list[str]:
    hosts: list[str] = []
    for item in raw or ():
        host = normalize_host(item)
        if host not in hosts:
            hosts.append(host)
    if len(hosts) > MAX_HOSTS:
        raise ValueError(f"at most {MAX_HOSTS} egress hosts")
    return hosts


def host_from_input(value: Any) -> str | None:
    """The host a caller named in an input field: a bare host name or an https:// URL. None for
    anything that is not one public DNS name (an IP, a port, credentials, another scheme)."""
    if not isinstance(value, str) or len(value) > 2048:
        return None
    text = value.strip()
    if "://" in text:
        parts = urlsplit(text)
        if parts.scheme != "https" or parts.username or parts.password:
            return None
        try:
            if parts.port not in (None, 443):
                return None
        except ValueError:
            return None
        text = parts.hostname or ""
    try:
        return normalize_host(text)
    except ValueError:
        return None


def caller_hosts(fields: list[str] | tuple[str, ...], payload: Any) -> list[str]:
    """The hosts a call's input names through the agent's declared input fields."""
    hosts: list[str] = []
    if not isinstance(payload, dict):
        return hosts
    for name in list(fields)[:MAX_INPUT_FIELDS]:
        host = host_from_input(payload.get(name))
        if host and host not in hosts:
            hosts.append(host)
    return hosts


_NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")  # RFC 8215 local-use NAT64


def _public(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Global unicast, judged by the IPv4 address an IPv6 one carries (IPv4-mapped, 6to4, NAT64
    64:ff9b::/96 — which Python calls global — via hestia.domains, the check the 2026-10-25
    audit settled on), and never the local-use NAT64 prefix."""
    from hestia.domains import _public as public_unicast

    if isinstance(addr, ipaddress.IPv6Address) and addr in _NAT64_LOCAL:
        return False
    return public_unicast(addr)


def _system_resolve(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    return [item[4][0] for item in infos]


@dataclass(frozen=True)
class EgressRequest:
    """A request a handler asked for, checked against the tenant's hosts."""

    method: str
    url: str
    host: str
    headers: dict[str, str]
    body: str | None

    @classmethod
    def parse(cls, raw: Any, allowed: list[str]) -> "EgressRequest":
        if not isinstance(raw, dict):
            raise EgressRefused("fetch request must be an object")
        method = str(raw.get("method") or "GET").upper()
        if method not in METHODS:
            raise EgressRefused(f"fetch method {method} is not allowed (GET or POST)")
        url = raw.get("url")
        if not isinstance(url, str) or len(url) > 2048:
            raise EgressRefused("fetch url must be a string of at most 2048 characters")
        parts = urlsplit(url)
        if parts.scheme != "https":
            raise EgressRefused("fetch url must be https")
        if parts.username or parts.password:
            raise EgressRefused("fetch url must not carry credentials")
        if parts.port not in (None, 443):
            raise EgressRefused("fetch url must use port 443")
        host = (parts.hostname or "").lower().rstrip(".")
        if host not in allowed:
            raise EgressRefused(f"{host or 'that host'} is not in this agent's egress hosts")
        headers_raw = raw.get("headers") or {}
        if not isinstance(headers_raw, dict):
            raise EgressRefused("fetch headers must be an object")
        headers = {}
        for name, value in headers_raw.items():
            key = str(name).lower()
            if key in REQUEST_HEADERS and isinstance(value, str) and len(value) <= 4096 \
                    and "\r" not in value and "\n" not in value:
                headers[key] = value
        body = raw.get("body")
        if body is not None:
            if not isinstance(body, str):
                raise EgressRefused("fetch body must be a string")
            if len(body.encode("utf-8")) > MAX_REQUEST_BODY:
                raise EgressRefused(f"fetch body is larger than {MAX_REQUEST_BODY} bytes")
            if method == "GET":
                raise EgressRefused("GET carries no body")
        clean = urlunsplit(("https", host, parts.path or "/", parts.query, ""))
        return cls(method=method, url=clean, host=host, headers=headers, body=body)

def _rpc_calls(body: str | None) -> int:
    """JSON-RPC calls in a request body, each call of a batch counted; 0 if it is not JSON-RPC."""
    from hestia.rpc_pool import RpcPool

    return RpcPool.calls(body)


def request_key(raw: dict[str, Any]) -> str:
    """The key the guest stores a response under: the request exactly as the handler asked
    for it. Must match hestia.sandbox GUEST `_key` byte for byte."""
    import json

    headers = raw.get("headers") or {}
    pairs = sorted((str(k).lower(), str(v)) for k, v in headers.items()) if isinstance(headers, dict) else []
    return json.dumps([str(raw.get("method") or "GET").upper(), raw.get("url"), pairs,
                       raw.get("body")], ensure_ascii=False, separators=(",", ":"))


class RateLimit:
    """Requests per minute per tenant, across all its calls. Thread-safe, no event loop."""

    def __init__(self, per_minute: int) -> None:
        self.per_minute = max(1, int(per_minute))
        self._lock = threading.Lock()
        self._seen: dict[str, deque[float]] = {}

    def take(self, slug: str, now: float | None = None, n: int = 1) -> bool:
        now = time.monotonic() if now is None else now
        with self._lock:
            window = self._seen.setdefault(slug, deque())
            while window and window[0] <= now - 60.0:
                window.popleft()
            if len(window) + n > self.per_minute:
                return False
            window.extend([now] * n)
            return True


Fetcher = Callable[[EgressRequest, str], Awaitable[dict[str, Any]]]


class Egress:
    """Makes the requests handlers ask for. One per hearth."""

    def __init__(self, *, per_minute: int = DEFAULT_PER_MINUTE,
                 hearth_per_minute: int = DEFAULT_HEARTH_PER_MINUTE,
                 target_per_minute: int = DEFAULT_TARGET_PER_MINUTE,
                 rpc_calls_per_minute: int = DEFAULT_RPC_CALLS_PER_MINUTE,
                 hearth_rpc_calls_per_minute: int = DEFAULT_HEARTH_RPC_CALLS_PER_MINUTE,
                 rpc_pool: Any = None,
                 resolve: Callable[[str], list[str]] | None = None,
                 transport: httpx.AsyncBaseTransport | None = None,
                 user_agent: str = "hestia-egress/1") -> None:
        self.limit = RateLimit(per_minute)
        self.hearth_limit = RateLimit(hearth_per_minute)
        self.target_limit = RateLimit(target_per_minute)
        self.rpc_limit = RateLimit(rpc_calls_per_minute)
        self.hearth_rpc_limit = RateLimit(hearth_rpc_calls_per_minute)
        #: hestia.rpc_pool.RpcPool: names an agent declares that the hearth answers from its pool
        #: of free RPC endpoints instead of resolving them.
        self.rpc_pool = rpc_pool
        self._resolve = resolve or _system_resolve
        self._transport = transport
        self.user_agent = user_agent
        token_path = os.environ.get("HESTIA_DYNAMIS_TOKEN_FILE")
        self._dynamis_token = Path(token_path).read_text(encoding="ascii").strip() if token_path else ""
        if token_path and not re.fullmatch(r"[a-f0-9]{64}", self._dynamis_token):
            raise ValueError("HESTIA_DYNAMIS_TOKEN_FILE must contain a 64-digit hex token")

    async def _address(self, host: str) -> str:
        try:
            raw = await asyncio.to_thread(self._resolve, host)
        except OSError as exc:
            raise EgressRefused(f"{host} does not resolve") from exc
        addresses = []
        for item in raw:
            try:
                addresses.append(ipaddress.ip_address(item.split("%", 1)[0]))
            except ValueError:
                continue
        if not addresses:
            raise EgressRefused(f"{host} does not resolve")
        # Every address must be public: a name that resolves to one public and one private
        # address is the rebinding pattern, and is refused whole.
        if not all(_public(a) for a in addresses):
            raise EgressRefused(f"{host} resolves to a non-public address")
        return str(addresses[0])

    async def fetch(self, slug: str, request: EgressRequest, *,
                    caller_named: bool = False) -> dict[str, Any]:
        """The response a handler sees: {status, headers, text} or {error}."""
        pooled = self.rpc_pool is not None and request.host in self.rpc_pool.hosts
        # A request to the RPC pool is answered by the hearth (a cache, then free endpoints each
        # within its own calls per second): its calls are counted below, not as requests.
        if not pooled and not self.limit.take(slug):
            raise EgressBusy(f"this agent's egress budget ({self.limit.per_minute}/min) is spent; "
                             "retry in a minute")
        if caller_named and not self.target_limit.take(request.host):
            raise EgressBusy(f"{request.host} has had its share of this hearth "
                             f"({self.target_limit.per_minute}/min); retry in a minute")
        if not pooled and not self.hearth_limit.take("*"):
            raise EgressBusy("this hearth's egress budget is spent; retry in a minute")
        calls = _rpc_calls(request.body) if request.method == "POST" else 0
        if calls:
            if not self.rpc_limit.take(slug, n=calls):
                raise EgressBusy(f"this agent's RPC budget ({self.rpc_limit.per_minute} calls/min) "
                                 "is spent; retry in a minute")
            if not self.hearth_rpc_limit.take("*", n=calls):
                raise EgressBusy("this hearth's RPC budget is spent; retry in a minute")
        if pooled:
            async def upstream(host: str, url: str, body: str) -> dict[str, Any]:
                return await self._send(slug, EgressRequest(
                    method="POST", url=url, host=host,
                    headers={"content-type": "application/json", "accept": "application/json"},
                    body=body))

            reply = await self.rpc_pool.handle(request.host, request.method, request.body, upstream)
            if len(reply["text"].encode("utf-8")) > MAX_RESPONSE_BYTES:
                raise EgressRefused(f"response is larger than {MAX_RESPONSE_BYTES} bytes")
            return reply
        return await self._send(slug, request)

    async def _send(self, slug: str, request: EgressRequest) -> dict[str, Any]:
        """The request itself: HTTPS to the checked public address, cut at the cap."""
        address = await self._address(request.host)
        parts = urlsplit(request.url)
        literal = f"[{address}]" if ":" in address else address
        target = urlunsplit(("https", literal, parts.path, parts.query, ""))
        headers = {**request.headers, "host": request.host, "user-agent": self.user_agent,
                   "accept-encoding": "identity"}
        timeout = REQUEST_TIMEOUT_S
        if (self._dynamis_token and request.method == "POST"
                and request.url == DYNAMIS_HELPERS.get(slug)):
            # Only these two operator tenants get the bounded inference allowance.
            headers["x-dynamis-hestia-token"] = self._dynamis_token
            timeout = 15.0
        started = time.perf_counter()
        status, size = 0, 0
        try:
            async with httpx.AsyncClient(transport=self._transport, timeout=timeout,
                                         follow_redirects=False, trust_env=False) as client:
                async with client.stream(
                    request.method, target, headers=headers,
                    content=request.body.encode("utf-8") if request.body is not None else None,
                    # TLS to the checked address, with the certificate verified for the host.
                    extensions={"sni_hostname": request.host},
                ) as response:
                    status = response.status_code
                    chunks: list[bytes] = []
                    # A transport may hand back a response it already read (in-process ones do);
                    # a network one streams, and is cut as soon as it passes the cap.
                    stream = ([response.content] if response.is_stream_consumed
                              else response.aiter_raw())
                    if isinstance(stream, list):
                        for chunk in stream:
                            size += len(chunk)
                            chunks.append(chunk)
                    else:
                        async for chunk in stream:
                            size += len(chunk)
                            if size > MAX_RESPONSE_BYTES:
                                break
                            chunks.append(chunk)
                    if size > MAX_RESPONSE_BYTES:
                        raise EgressRefused(f"response is larger than {MAX_RESPONSE_BYTES} bytes")
                    kept = {k.lower(): v for k, v in response.headers.items()
                            if k.lower() in RESPONSE_HEADERS}
        except httpx.HTTPError as exc:
            logger.info("egress %s %s %s failed: %s", slug, request.method, request.host,
                        type(exc).__name__)
            return {"status": 0, "headers": {}, "text": "",
                    "error": f"{type(exc).__name__}: could not reach {request.host}"}
        finally:
            logger.info("egress %s %s %s status=%s bytes=%s ms=%d", slug, request.method,
                        request.host, status, size, int((time.perf_counter() - started) * 1000))
        return {"status": status, "headers": kept,
                "text": b"".join(chunks).decode("utf-8", errors="replace")}
