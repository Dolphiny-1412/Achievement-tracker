"""Optional Layer 3 read-only platform and emulator adapters.

Every adapter is disabled by default behind a plugin manifest (see
:mod:`achievement_tracker.plugins`) and is strictly **read-only**: the tracker
never attempts to award official platform or emulator achievements.
"""

from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlsplit


class AdapterError(RuntimeError):
    """An optional Layer 3 adapter failed to fetch or parse external data."""


class PrivacyBlockedError(AdapterError):
    """The remote platform blocked reading achievements due to privacy settings."""


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body: bytes


class HttpFetcher(Protocol):
    def get(self, url: str, *, timeout: float = 15.0) -> HttpResponse: ...


class UrllibFetcher:
    """Default stdlib HTTPS GET fetcher (strictly GET, HTTPS-only, host-checked)."""

    def __init__(
        self,
        allowed_hosts: frozenset[str] = frozenset(),
        *,
        allowed_suffixes: tuple[str, ...] = (),
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self._allowed = allowed_hosts
        self._suffixes = allowed_suffixes
        self._extra_headers = dict(extra_headers or {})

    def _host_ok(self, host: str | None) -> bool:
        if not host:
            return False
        low = host.lower()
        if low in self._allowed:
            return True
        return any(low.endswith(s) for s in self._suffixes)

    def get(self, url: str, *, timeout: float = 15.0) -> HttpResponse:
        parts = urlsplit(url)
        if parts.scheme != "https" or not self._host_ok(parts.hostname):
            raise AdapterError(f"refusing request to disallowed URL host: {parts.hostname!r}")
        headers = {"User-Agent": "AchievementTracker/0.1 (read-only)"}
        headers.update(self._extra_headers)
        req = urllib.request.Request(
            url,
            method="GET",
            headers=headers,
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return HttpResponse(status=int(resp.status), body=resp.read(4 * 1024 * 1024))
        except urllib.error.HTTPError as exc:
            body = exc.read(256 * 1024) if exc.fp else b""
            return HttpResponse(status=int(exc.code), body=body)
        except urllib.error.URLError as exc:
            raise AdapterError(f"network request failed: {exc.reason}") from exc
        except (TimeoutError, http.client.HTTPException, OSError) as exc:
            raise AdapterError(f"network request failed: {exc}") from exc


def parse_json_body(resp: HttpResponse) -> dict:
    try:
        data = json.loads(resp.body.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        raise AdapterError(f"unexpected non-JSON response (HTTP {resp.status})") from exc
    if not isinstance(data, dict):
        raise AdapterError(f"expected JSON object (HTTP {resp.status})")
    return data
