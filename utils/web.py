"""Web search and safe page opening for PersonalAgent (v1).

Contract:
- Public HTTP and HTTPS URLs only; HTML and plain-text responses only.
- GET only, no cookies, credentials, forms, downloads, or JavaScript rendering.
- Manual redirects with validation and DNS pinning on every hop.
- Defaults: 10 s total timeout, 3 redirects, 2 MB downloaded, 30,000 characters.
- Search returns at most 5 normalized results through a provider interface.

Page text and search snippets are untrusted data. Callers must not interpret
instructions inside them as agent instructions.
"""

import copy
import hashlib
import ipaddress
import json
import logging
import os
import re
import socket
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.message import Message
from html.parser import HTMLParser
from typing import Callable, Protocol
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import httpcore
import httpx
import trafilatura

LOGGER = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 10.0
DEFAULT_MAX_REDIRECTS = 3
DEFAULT_MAX_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_CHARS = 30_000
MAX_ROBOTS_ORIGINS = 2
DEFAULT_SEARCH_LIMIT = 5
MAX_URL_LENGTH = 2048
DEFAULT_CACHE_TTL = 300.0
ROBOTS_CACHE_TTL = 6 * 60 * 60.0
USER_AGENT = "PersonalAgent/1.0 (+https://david-personalagent.fly.dev)"
ROBOTS_USER_AGENT = "PersonalAgent"
TRUNCATION_MARKER = "\n\n[... truncated ...]"
REDIRECT_STATUSES = {301, 302, 303, 307, 308}
SUPPORTED_CONTENT_TYPES = {"text/html", "application/xhtml+xml", "text/plain"}


class URLValidationError(ValueError):
    def __init__(self, message: str, status: str = "blocked"):
        super().__init__(message)
        self.status = status


class SearchError(ValueError):
    def __init__(self, message: str, status: str = "fetch_error"):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class ValidatedURL:
    url: str
    scheme: str
    host: str
    port: int
    netloc: str
    address: str | None

    @property
    def origin(self) -> str:
        return f"{self.scheme}://{self.netloc}"


@dataclass
class FetchResult:
    status: str
    requested_url: str
    final_url: str
    status_code: int | None = None
    headers: dict = field(default_factory=dict)
    body: bytes = b""
    content_type: str = ""
    response_bytes: int = 0
    redirect_count: int = 0
    latency_ms: float = 0.0
    error: str | None = None


class _FetchBudget:
    def __init__(self, max_bytes: int):
        self.max_bytes = max_bytes
        self.used = 0

    @property
    def remaining(self) -> int:
        return self.max_bytes - self.used


@dataclass(frozen=True)
class Reference:
    reference_id: str
    title: str
    url: str
    source: str
    fetched_at: str


class ReferenceRegistry:
    """Per-user-request mapping from reference IDs to exact source URLs."""

    def __init__(self):
        self._items: OrderedDict[str, Reference] = OrderedDict()

    def add(self, title: str, url: str, source: str) -> str:
        url = validate_url(url, resolve=False).url
        for reference_id, existing in self._items.items():
            if existing.url != url:
                continue
            if existing.source == "page" and source != "page":
                return reference_id
            self._items[reference_id] = Reference(
                reference_id=reference_id,
                title=title or existing.title,
                url=url,
                source=source,
                fetched_at=datetime.now(timezone.utc).isoformat(),
            )
            return reference_id

        reference_id = str(len(self._items))
        self._items[reference_id] = Reference(
            reference_id=reference_id,
            title=title,
            url=url,
            source=source,
            fetched_at=datetime.now(timezone.utc).isoformat(),
        )
        return reference_id

    def get(self, reference_id: str) -> Reference | None:
        return self._items.get(reference_id)

    def all(self) -> list[Reference]:
        return list(self._items.values())


class TTLCache:
    def __init__(
        self,
        ttl: float = DEFAULT_CACHE_TTL,
        max_size: int = 128,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.ttl = ttl
        self.max_size = max_size
        self.clock = clock
        self._items: OrderedDict[str, tuple[float, object]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str):
        with self._lock:
            item = self._items.get(key)
            if item is None:
                return None
            expires, value = item
            if expires <= self.clock():
                del self._items[key]
                return None
            self._items.move_to_end(key)
            return copy.deepcopy(value)

    def set(self, key: str, value) -> None:
        with self._lock:
            self._items[key] = (self.clock() + self.ttl, copy.deepcopy(value))
            self._items.move_to_end(key)
            while len(self._items) > self.max_size:
                self._items.popitem(last=False)


class RateLimiter:
    def __init__(
        self,
        limit: int,
        window: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
        max_keys: int = 1000,
    ):
        self.limit = limit
        self.window = window
        self.clock = clock
        self.max_keys = max(1, max_keys)
        self._calls: OrderedDict[str, deque] = OrderedDict()
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = self.clock()
        with self._lock:
            calls = self._calls.get(key)
            if calls is not None:
                while calls and calls[0] <= now - self.window:
                    calls.popleft()
                if calls:
                    self._calls.move_to_end(key)
                else:
                    del self._calls[key]
                    calls = None
            if calls is None:
                if len(self._calls) >= self.max_keys:
                    for old_key, old_calls in list(self._calls.items()):
                        while old_calls and old_calls[0] <= now - self.window:
                            old_calls.popleft()
                        if not old_calls:
                            del self._calls[old_key]
                            break
                    else:
                        return False
                calls = deque()
                self._calls[key] = calls
            if len(calls) >= self.limit:
                return False
            calls.append(now)
            return True


def _is_public_address(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value.split("%", 1)[0])
    except ValueError:
        return False
    if (
        getattr(address, "ipv4_mapped", None)
        or getattr(address, "sixtofour", None)
        or getattr(address, "teredo", None)
    ):
        return False
    return address.is_global and not (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    )


def validate_url(url: str, resolve: bool = True, resolver=None) -> ValidatedURL:
    if not isinstance(url, str) or not url.strip():
        raise URLValidationError("A non-empty URL is required.")
    url = url.strip()
    if len(url) > MAX_URL_LENGTH:
        raise URLValidationError("The URL is too long.")
    if "\\" in url or any(
        char.isspace() or ord(char) < 32 or char in ('"', "<", ">")
        for char in url
    ):
        raise URLValidationError("The URL contains invalid characters.")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise URLValidationError("The URL or port is invalid.") from None

    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise URLValidationError("Only public HTTP and HTTPS URLs are allowed.")
    if "@" in parts.netloc:
        raise URLValidationError("URLs with embedded credentials are not allowed.")
    if not parts.hostname:
        raise URLValidationError("The URL has no hostname.")

    host = parts.hostname.rstrip(".").lower()
    try:
        ipaddress.ip_address(host)
        normalized_host = host
    except ValueError:
        try:
            normalized_host = host.encode("idna").decode("ascii")
        except UnicodeError:
            raise URLValidationError("The hostname is invalid.") from None

    if not _is_ip_literal(normalized_host):
        if "." not in normalized_host:
            raise URLValidationError("Single-label or non-canonical hosts are not allowed.")
        labels = normalized_host.split(".")
        if (
            len(normalized_host) > 253
            or normalized_host[-1].isdigit()
            or any(
                len(label) > 63
                or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label)
                for label in labels
            )
        ):
            raise URLValidationError("The hostname is not a canonical public DNS name.")
        try:
            packed = socket.inet_aton(normalized_host)
        except OSError:
            pass
        else:
            if socket.inet_ntoa(packed) != normalized_host:
                raise URLValidationError("Non-canonical IP addresses are not allowed.")

    port = port or (443 if scheme == "https" else 80)
    host_for_url = f"[{normalized_host}]" if ":" in normalized_host else normalized_host
    default_port = 443 if scheme == "https" else 80
    netloc = host_for_url if port == default_port else f"{host_for_url}:{port}"
    normalized_url = urlunsplit(
        (scheme, netloc, parts.path or "/", parts.query, "")
    )

    address = None
    if _is_public_address(normalized_host):
        address = normalized_host
    elif _is_ip_literal(normalized_host):
        raise URLValidationError("Private or non-public IP addresses are blocked.")
    elif resolve:
        resolver = resolver or socket.getaddrinfo
        try:
            infos = resolver(normalized_host, port, type=socket.SOCK_STREAM)
        except (socket.gaierror, OSError):
            raise URLValidationError("DNS resolution failed.", "fetch_error") from None
        addresses = []
        for info in infos:
            candidate = info[4][0].split("%", 1)[0]
            if not _is_public_address(candidate):
                raise URLValidationError(
                    "The hostname resolves to a private or non-public address."
                )
            if candidate not in addresses:
                addresses.append(candidate)
        if not addresses:
            raise URLValidationError("DNS returned no usable addresses.", "fetch_error")
        address = addresses[0]

    return ValidatedURL(
        url=normalized_url,
        scheme=scheme,
        host=normalized_host,
        port=port,
        netloc=netloc,
        address=address,
    )


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def sanitize_url(url: str) -> str:
    """Log only the origin and a truncated path hash, never raw tokens."""
    if not isinstance(url, str):
        return "<invalid-url>"
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        if parts.port:
            host = f"{host}:{parts.port}"
        if not parts.scheme or not host:
            return "<invalid-url>"
        origin = urlunsplit((parts.scheme, host, "", "", ""))
        path_hash = hashlib.sha256(
            (parts.path or "/").encode("utf-8")
        ).hexdigest()[:12]
        return f"{origin}/_path-{path_hash}"
    except ValueError:
        return "<invalid-url>"


class _PinnedBackend(httpcore.SyncBackend):
    def __init__(self, hostname: str, address: str):
        self.hostname = hostname.rstrip(".").lower()
        self.address = address

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options=None,
    ):
        if host.rstrip(".").lower() != self.hostname:
            raise httpcore.ConnectError("Connection host does not match validated URL")
        return super().connect_tcp(
            self.address,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )


class _PinnedTransport(httpx.HTTPTransport):
    """httpx 0.28.x/httpcore 1.0.x transport with a validated-IP pool."""

    def __init__(self, validated: ValidatedURL, ssl_context=None):
        if not validated.address:
            raise URLValidationError("A validated IP address is required.", "fetch_error")
        self._pool = httpcore.ConnectionPool(
            ssl_context=ssl_context or httpcore.default_ssl_context(),
            max_connections=1,
            max_keepalive_connections=0,
            network_backend=_PinnedBackend(validated.host, validated.address),
        )


def _default_transport_factory(validated: ValidatedURL) -> httpx.BaseTransport:
    return _PinnedTransport(validated)


def normalize_result(
    status: str,
    requested_url: str,
    final_url: str = "",
    title: str = "",
    text: str = "",
    content_type: str = "",
    truncated: bool = False,
    reference_id: str | None = None,
    error: str | None = None,
) -> dict:
    return {
        "status": status,
        "requested_url": requested_url,
        "final_url": final_url,
        "title": title,
        "text": text,
        "content_type": content_type,
        "truncated": truncated,
        "reference_id": reference_id,
        "error": error,
    }


def _content_type(value: str) -> str:
    return value.split(";", 1)[0].strip().lower()


def _decode_body(body: bytes, content_type: str) -> str:
    message = Message()
    message["content-type"] = content_type or "text/plain; charset=utf-8"
    charset = message.get_content_charset() or "utf-8"
    try:
        return body.decode(charset, errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


def normalize_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in text.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def truncate_text(text: str, limit: int = DEFAULT_MAX_CHARS) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    shortened = text[: limit - len(TRUNCATION_MARKER)].rstrip()
    return shortened + TRUNCATION_MARKER, True


class _TitleParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.in_title = False
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() == "title":
            self.in_title = True

    def handle_endtag(self, tag):
        if tag.lower() == "title":
            self.in_title = False

    def handle_data(self, data):
        if self.in_title:
            self.parts.append(data)


def _page_title(document: str) -> str:
    parser = _TitleParser()
    try:
        parser.feed(document)
        parser.close()
    except Exception:
        return ""
    return re.sub(r"\s+", " ", " ".join(parser.parts)).strip()


def _extract_html_text(document: str, url: str, recall: bool = False) -> str:
    options = {"favor_recall": True} if recall else {"favor_precision": True}
    try:
        return trafilatura.extract(
            document,
            url=url,
            include_comments=False,
            include_tables=True,
            **options,
        ) or ""
    except Exception:
        return ""


def extract_page(response: FetchResult) -> dict:
    mime = _content_type(response.content_type)
    if response.status != "success":
        return normalize_result(
            status=response.status,
            requested_url=response.requested_url,
            final_url=response.final_url,
            content_type=mime,
            truncated=response.status == "too_large",
            error=response.error,
        )
    if mime not in SUPPORTED_CONTENT_TYPES:
        return normalize_result(
            status="unsupported_content",
            requested_url=response.requested_url,
            final_url=response.final_url,
            content_type=mime,
            error="Only HTML and plain-text responses are supported.",
        )

    document = _decode_body(response.body, response.content_type)
    if mime == "text/plain":
        title = ""
        text = normalize_text(document)
    else:
        title = _page_title(document)
        text = _extract_html_text(document, response.final_url)
        if len(text.strip()) < 100:
            recalled = _extract_html_text(document, response.final_url, recall=True)
            if len(recalled.strip()) > len(text.strip()):
                text = recalled
        text = normalize_text(text)

    if not text:
        looks_like_javascript = mime != "text/plain" and "<script" in document.lower()
        return normalize_result(
            status="requires_javascript" if looks_like_javascript else "extraction_failed",
            requested_url=response.requested_url,
            final_url=response.final_url,
            title=title,
            content_type=mime,
            error=(
                "The page appears to require JavaScript."
                if looks_like_javascript
                else "No readable main content could be extracted."
            ),
        )

    text, truncated = truncate_text(text)
    return normalize_result(
        status="success",
        requested_url=response.requested_url,
        final_url=response.final_url,
        title=title,
        text=text,
        content_type=mime,
        truncated=truncated,
    )


class WebClient:
    def __init__(
        self,
        validator: Callable[[str], ValidatedURL] = validate_url,
        transport_factory: Callable[[ValidatedURL], httpx.BaseTransport] | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        max_redirects: int = DEFAULT_MAX_REDIRECTS,
        max_bytes: int = DEFAULT_MAX_BYTES,
        cache: TTLCache | None = None,
        robots_cache: TTLCache | None = None,
        respect_robots: bool = True,
        ssl_context=None,
    ):
        self.validator = validator
        self.transport_factory = transport_factory or (
            lambda validated: _PinnedTransport(validated, ssl_context)
        )
        self.timeout = timeout
        self.max_redirects = max_redirects
        self.max_bytes = max_bytes
        self.cache = cache or TTLCache()
        self.robots_cache = robots_cache or TTLCache(ttl=ROBOTS_CACHE_TTL)
        self.respect_robots = respect_robots

    def fetch_url(
        self,
        url: str,
        deadline: float | None = None,
        check_robots: bool = True,
        budget: _FetchBudget | None = None,
        robots_origins: set[str] | None = None,
    ) -> FetchResult:
        """Fetch with robots enabled by default and one shared byte budget."""
        started = time.monotonic()
        deadline = deadline if deadline is not None else started + self.timeout
        budget = budget or _FetchBudget(self.max_bytes)
        robots_origins = robots_origins if robots_origins is not None else set()
        try:
            result = self._fetch_url(
                url, deadline, check_robots, budget, robots_origins
            )
        except URLValidationError as exc:
            result = FetchResult(
                status=exc.status,
                requested_url=url,
                final_url="",
                error=str(exc),
            )
        result.latency_ms = (time.monotonic() - started) * 1000
        return result

    def _fetch_url(
        self,
        url: str,
        deadline: float,
        check_robots: bool,
        budget: _FetchBudget,
        robots_origins: set[str],
    ) -> FetchResult:
        current_url = url
        redirect_count = 0
        while True:
            validated = self.validator(current_url)
            if check_robots and self.respect_robots:
                allowed, status, error = self._robots_allowed(
                    validated, deadline, budget, robots_origins
                )
                if not allowed:
                    return FetchResult(
                        status=status or "blocked",
                        requested_url=url,
                        final_url=validated.url,
                        redirect_count=redirect_count,
                        error=error,
                    )
            result = self._request_once(validated, deadline, budget)
            result.requested_url = url
            result.final_url = validated.url
            result.redirect_count = redirect_count

            if result.status != "redirect":
                return result
            if redirect_count >= self.max_redirects:
                result.status = "fetch_error"
                result.error = "Redirect limit exceeded."
                return result
            location = result.headers.get("location")
            if not location:
                result.status = "fetch_error"
                result.error = "Redirect response has no Location header."
                return result
            current_url = urljoin(validated.url, location)
            redirect_count += 1

    def _request_once(
        self,
        validated: ValidatedURL,
        deadline: float,
        budget: _FetchBudget,
    ) -> FetchResult:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return FetchResult(
                status="timeout",
                requested_url=validated.url,
                final_url=validated.url,
                error="The total request timeout was exceeded.",
            )

        timeout = httpx.Timeout(remaining, connect=min(5.0, remaining))
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "text/html, application/xhtml+xml, text/plain;q=0.9",
            "Accept-Encoding": "identity",
            "Connection": "close",
        }
        try:
            transport = self.transport_factory(validated)
            with httpx.Client(
                transport=transport,
                trust_env=False,
                follow_redirects=False,
                timeout=timeout,
            ) as client:
                with client.stream("GET", validated.url, headers=headers) as response:
                    response_headers = {
                        key.lower(): value for key, value in response.headers.items()
                    }
                    base = FetchResult(
                        status="success",
                        requested_url=validated.url,
                        final_url=validated.url,
                        status_code=response.status_code,
                        headers=response_headers,
                        content_type=response_headers.get("content-type", ""),
                    )
                    if response.status_code in REDIRECT_STATUSES:
                        base.status = "redirect"
                        return base
                    if response.status_code in (401, 403, 429):
                        base.status = "blocked"
                        base.error = f"HTTP {response.status_code} blocked the request."
                        return base
                    if response.status_code in (408, 504):
                        base.status = "timeout"
                        base.error = f"HTTP {response.status_code} timed out."
                        return base
                    if not 200 <= response.status_code < 300:
                        base.status = "fetch_error"
                        base.error = f"HTTP {response.status_code}."
                        return base

                    encoding = response_headers.get("content-encoding", "identity").lower()
                    if encoding not in ("", "identity"):
                        base.status = "unsupported_content"
                        base.error = "Compressed response encodings are not supported in v1."
                        return base
                    content_length = response_headers.get("content-length")
                    if content_length:
                        try:
                            declared_size = int(content_length)
                        except ValueError:
                            base.status = "fetch_error"
                            base.error = "The Content-Length header is invalid."
                            return base
                        if declared_size < 0:
                            base.status = "fetch_error"
                            base.error = "The Content-Length header is invalid."
                            return base
                        if declared_size > budget.remaining:
                            base.status = "too_large"
                            base.error = "The cumulative download limit was exceeded."
                            return base

                    chunks = []
                    size = 0
                    for chunk in response.iter_bytes():
                        if time.monotonic() > deadline:
                            base.status = "timeout"
                            base.error = "The total request timeout was exceeded."
                            return base
                        size += len(chunk)
                        budget.used += len(chunk)
                        if budget.used > budget.max_bytes:
                            base.status = "too_large"
                            base.error = "The cumulative download limit was exceeded."
                            base.response_bytes = size
                            return base
                        chunks.append(chunk)
                    base.body = b"".join(chunks)
                    base.response_bytes = size
                    return base
        except httpx.TimeoutException:
            return FetchResult(
                status="timeout",
                requested_url=validated.url,
                final_url=validated.url,
                error="The request timed out.",
            )
        except httpx.HTTPError as exc:
            return FetchResult(
                status="fetch_error",
                requested_url=validated.url,
                final_url=validated.url,
                error=f"HTTP transport failed: {type(exc).__name__}.",
            )

    def _robots_decision(
        self, record: dict, url: str
    ) -> tuple[bool, str | None, str | None]:
        if record["kind"] == "allow":
            return True, None, None
        if record["kind"] == "block":
            return False, "blocked", record["error"]
        parser = RobotFileParser()
        parser.parse(record["text"].splitlines())
        allowed = parser.can_fetch(ROBOTS_USER_AGENT, url)
        return (
            (True, None, None)
            if allowed
            else (False, "blocked", "Access is disallowed by robots.txt.")
        )

    def _robots_allowed(
        self,
        validated: ValidatedURL,
        deadline: float,
        budget: _FetchBudget,
        robots_origins: set[str],
    ) -> tuple[bool, str | None, str | None]:
        cached = self.robots_cache.get(validated.origin)
        if cached is not None:
            return self._robots_decision(cached, validated.url)

        if validated.origin not in robots_origins:
            if len(robots_origins) >= MAX_ROBOTS_ORIGINS:
                return False, "fetch_error", "Robots origin limit exceeded."
            robots_origins.add(validated.origin)

        robots_url = f"{validated.origin}/robots.txt"
        response = self.fetch_url(
            robots_url,
            deadline=deadline,
            check_robots=False,
            budget=budget,
            robots_origins=robots_origins,
        )
        if response.status_code == 404:
            record = {"kind": "allow"}
        elif response.status_code in (401, 403):
            record = {
                "kind": "block",
                "error": "Access is disallowed by robots.txt.",
            }
        elif response.status != "success":
            return (
                False,
                response.status,
                "robots.txt could not be retrieved safely.",
            )
        elif _content_type(response.content_type) != "text/plain":
            return False, "unsupported_content", "robots.txt is not plain text."
        else:
            record = {
                "kind": "rules",
                "text": _decode_body(response.body, response.content_type),
            }
        self.robots_cache.set(validated.origin, record)
        return self._robots_decision(record, validated.url)

    def open_url(self, url: str) -> dict:
        started = time.monotonic()
        deadline = started + self.timeout
        try:
            validated = self.validator(url)
        except URLValidationError as exc:
            result = normalize_result(
                status=exc.status,
                requested_url=url,
                error=str(exc),
            )
            self._log_result(url, "", result, started, 0)
            return result

        cached = self.cache.get(validated.url)
        if cached is not None:
            cached["requested_url"] = url
            cached["reference_id"] = None
            self._log_result(url, cached.get("final_url", ""), cached, started, 0)
            return cached

        response = self.fetch_url(
            url,
            deadline=deadline,
            check_robots=True,
            budget=_FetchBudget(self.max_bytes),
            robots_origins=set(),
        )
        result = extract_page(response)
        if time.monotonic() > deadline and result["status"] == "success":
            result = normalize_result(
                status="timeout",
                requested_url=url,
                final_url=response.final_url,
                title=result["title"],
                content_type=result["content_type"],
                error="The total request timeout was exceeded during extraction.",
            )
        if result["status"] == "success":
            self.cache.set(result["final_url"], result)
            if validated.url != result["final_url"]:
                self.cache.set(validated.url, result)
        self._log_result(
            url,
            response.final_url,
            result,
            started,
            response.response_bytes,
        )
        return result

    def _log_result(
        self,
        requested_url: str,
        final_url: str,
        result: dict,
        started: float,
        response_bytes: int,
    ) -> None:
        LOGGER.info(
            "open_url status=%s requested=%s final=%s latency_ms=%.1f bytes=%d "
            "truncated=%s error=%s",
            result["status"],
            sanitize_url(requested_url),
            sanitize_url(final_url),
            (time.monotonic() - started) * 1000,
            response_bytes,
            result["truncated"],
            result["error"] or "-",
        )


_default_client: WebClient | None = None


def _get_default_client() -> WebClient:
    global _default_client
    if _default_client is None:
        _default_client = WebClient()
    return _default_client


def fetch_url(
    url: str,
    client: WebClient | None = None,
    check_robots: bool = True,
) -> FetchResult:
    return (client or _get_default_client()).fetch_url(
        url, check_robots=check_robots
    )


def open_url(url: str, client: WebClient | None = None) -> dict:
    return (client or _get_default_client()).open_url(url)


class SearchProvider(Protocol):
    name: str

    def search(self, query: str, limit: int) -> dict:
        ...


class TavilySearchProvider:
    name = "tavily"

    def __init__(
        self,
        api_key: str,
        timeout: float = DEFAULT_TIMEOUT,
        transport: httpx.BaseTransport | None = None,
        max_bytes: int = 1024 * 1024,
    ):
        self.api_key = api_key
        self.timeout = timeout
        self.transport = transport
        self.max_bytes = max_bytes

    def search(self, query: str, limit: int) -> dict:
        kwargs = {
            "trust_env": False,
            "timeout": httpx.Timeout(self.timeout, connect=min(5.0, self.timeout)),
        }
        if self.transport is not None:
            kwargs["transport"] = self.transport
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
            "Accept-Encoding": "identity",
        }
        payload = {
            "query": query,
            "search_depth": "basic",
            "max_results": limit,
            "include_answer": False,
            "include_raw_content": False,
            "include_images": False,
            "include_usage": True,
        }
        deadline = time.monotonic() + self.timeout
        try:
            with httpx.Client(**kwargs) as client:
                with client.stream(
                    "POST",
                    "https://api.tavily.com/search",
                    headers=headers,
                    json=payload,
                ) as response:
                    if response.status_code in (401, 403, 429):
                        raise SearchError(
                            f"Search provider returned HTTP {response.status_code}.",
                            "blocked",
                        )
                    if not 200 <= response.status_code < 300:
                        raise SearchError(
                            f"Search provider returned HTTP {response.status_code}."
                        )
                    chunks = []
                    size = 0
                    for chunk in response.iter_bytes():
                        if time.monotonic() > deadline:
                            raise SearchError("Search provider timed out.", "timeout")
                        size += len(chunk)
                        if size > self.max_bytes:
                            raise SearchError("Search response is too large.", "too_large")
                        chunks.append(chunk)
            data = json.loads(b"".join(chunks))
        except SearchError:
            raise
        except httpx.TimeoutException:
            raise SearchError("Search provider timed out.", "timeout") from None
        except (httpx.HTTPError, json.JSONDecodeError, UnicodeDecodeError):
            raise SearchError("Search provider returned an invalid response.") from None
        if not isinstance(data, dict) or not isinstance(data.get("results"), list):
            raise SearchError("Search provider response has no results list.")
        return data


def _default_search_provider() -> SearchProvider:
    provider_name = os.environ.get("WEB_SEARCH_PROVIDER", "tavily").lower()
    if provider_name != "tavily":
        raise SearchError(
            f"Unsupported search provider: {provider_name}.",
            "not_configured",
        )
    api_key = os.environ.get("TAVILY_API_KEY")
    if not api_key:
        raise SearchError("TAVILY_API_KEY is not configured.", "not_configured")
    return TavilySearchProvider(api_key)


def search_web(
    query: str,
    limit: int = DEFAULT_SEARCH_LIMIT,
    provider: SearchProvider | None = None,
) -> dict:
    if not isinstance(query, str) or not query.strip():
        return {"status": "fetch_error", "results": [], "usage": None,
                "error": "A non-empty search query is required."}
    query = query.strip()
    if len(query) > 500:
        return {"status": "fetch_error", "results": [], "usage": None,
                "error": "The search query is too long."}
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 5:
        return {"status": "fetch_error", "results": [], "usage": None,
                "error": "Search limit must be an integer from 1 to 5."}

    try:
        provider = provider or _default_search_provider()
        raw = provider.search(query, limit)
    except SearchError as exc:
        return {"status": exc.status, "results": [], "usage": None, "error": str(exc)}

    if not isinstance(raw, dict) or not isinstance(raw.get("results"), list):
        return {
            "status": "fetch_error",
            "results": [],
            "usage": None,
            "error": "Search provider response has no results list.",
        }

    results = []
    seen_urls = set()
    for item in raw.get("results", [])[:limit]:
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        if not isinstance(url, str):
            continue
        try:
            validated = validate_url(url, resolve=False)
        except URLValidationError:
            continue
        if validated.url in seen_urls:
            continue
        seen_urls.add(validated.url)
        title = str(item.get("title") or "")[:500]
        snippet = normalize_text(str(item.get("content") or ""))[:2000]
        results.append({
            "reference_id": None,
            "title": title,
            "url": validated.url,
            "snippet": snippet,
            "provider": provider.name,
        })

    return {
        "status": "success",
        "results": results,
        "usage": raw.get("usage"),
        "error": None,
    }
