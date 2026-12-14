"""Shared HTTP transport for the core.

Owns header building, error mapping, and the one-shot 401 refresh (mirrors the
hand-written ``kitefrost`` SDK ``_transport`` + ``http.ts``). A single instance
is shared across every per-pack resource client so they pool one auth provider.
"""

from __future__ import annotations

from typing import Any

import httpx

from .auth import AuthProvider
from .exceptions import (
    AuthError,
    KiteFrostError,
    NotFoundError,
    OutputUnusable,
    RateLimited,
    ServerError,
    ValidationError,
)
from .version import CORE_VERSION

DEFAULT_BASE_URL = "https://api.kitefrost.ai"

#: Environment override for the API origin. FND-20260923-CC7: the default host does
#: not serve every environment (alpha testers run against a staging API), and the
#: SDK offered no way to repoint it short of editing code. Precedence: an explicit
#: `base_url=` argument, then this variable, then DEFAULT_BASE_URL.
BASE_URL_ENV = "KITEFROST_BASE_URL"


def resolve_base_url(base_url: str | None) -> str:
    """Explicit argument > KITEFROST_BASE_URL > DEFAULT_BASE_URL, then checked.

    Whatever host this names receives the bearer credential on every call, so the
    value is checked before use (FND-20261012 base-URL tampering, see
    tests/test_base_url_tampering.py): unsafe schemes and embedded credentials are
    refused, and a host outside kitefrost.ai is announced once with its REAL
    parsed name (a lookalike such as ``https://api.kitefrost.ai@evil.example``
    goes to ``evil.example``). Warn, not block: proxies and local servers are
    legitimate.
    """
    import os

    if base_url:
        resolved, source = base_url, "base_url="
    else:
        env = os.environ.get(BASE_URL_ENV)
        resolved, source = (env, BASE_URL_ENV) if env else (DEFAULT_BASE_URL, "default")
    check_base_url(resolved, source)
    return resolved


_warned_hosts: set[str] = set()


def _is_loopback(host: str) -> bool:
    """True only for ``localhost`` or a literal loopback IP.

    Parsed as an address, never matched as a string: ``127.evil.example`` is a DNS
    name that can resolve anywhere, so a prefix check would let plain http (and the
    bearer key) go to an arbitrary server. Legacy IPv4 spellings (``2130706433``,
    ``0x7f.1``) are not addresses here and are simply not loopback.
    """
    if host == "localhost":
        return True
    import ipaddress

    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    return (mapped or ip).is_loopback


def check_base_url(url: str, source: str = "base_url") -> None:
    """Refuse a base URL that would leak the credential; warn on a foreign host.

    * scheme must be ``https``; plain ``http`` only to a loopback dev server
      (anything else sends the key in cleartext)
    * no ``user:pass@`` part - it has no legitimate use here and is the classic
      lookalike trick
    * a host that is neither ``kitefrost.ai``/``*.kitefrost.ai`` nor loopback gets
      one ``UserWarning`` per process naming the real host and where it came from
    """
    try:
        parsed = httpx.URL(url)
    except Exception as exc:
        raise ValueError(f"{source}: not a valid URL: {url!r}") from exc
    host = (parsed.host or "").lower().rstrip(".")
    if not host:
        raise ValueError(f"{source}: URL has no host: {url!r}")
    if parsed.userinfo:
        raise ValueError(
            f"{source}: credentials in the URL are not allowed (the request would go to {host!r})"
        )
    if parsed.scheme != "https" and not (parsed.scheme == "http" and _is_loopback(host)):
        raise ValueError(
            f"{source}: scheme {parsed.scheme!r} not allowed - use https "
            "(plain http is accepted only for localhost dev servers)"
        )
    if host == "kitefrost.ai" or host.endswith(".kitefrost.ai") or _is_loopback(host):
        return
    if host not in _warned_hosts:
        import warnings

        warnings.warn(
            f"KiteFrost API requests and your API key will be sent to {host!r} "
            f"(from {source}), which is not a kitefrost.ai host. Unset it unless you "
            "trust that server.",
            UserWarning,
            stacklevel=4,
        )
        # Remember only once the warning went out: with warnings-as-errors the call
        # above raises, and a retry must raise again rather than pass silently.
        _warned_hosts.add(host)


DEFAULT_TIMEOUT = 30.0


def _raise_for_response(response: httpx.Response) -> None:
    """Map an error response to a typed core exception."""
    if response.is_success:
        return

    status = response.status_code
    body: dict[str, Any] = {}
    try:
        parsed = response.json()
        if isinstance(parsed, dict):
            body = parsed
        detail = body.get("detail") or body.get("error") or body.get("message") or response.text
    except Exception:
        detail = response.text

    feedback_id = body.get("feedback_id") if isinstance(body, dict) else None

    if status in (401, 403):
        raise AuthError(detail, status_code=status, feedback_id=feedback_id)
    if status == 404:
        raise NotFoundError(detail, status_code=404, feedback_id=feedback_id)
    if status == 422:
        raise ValidationError(detail, status_code=422, feedback_id=feedback_id)
    if status == 429:
        retry_after: int | None = None
        raw = response.headers.get("Retry-After")
        if raw is not None:
            try:
                retry_after = int(raw)
            except ValueError:
                pass
        raise RateLimited(detail, retry_after=retry_after, feedback_id=feedback_id)
    if status >= 500:
        if status == 502 and _detail_code(body) == OutputUnusable.code:
            raise OutputUnusable(body["detail"], status_code=502, feedback_id=feedback_id)
        raise ServerError(detail, status_code=status, feedback_id=feedback_id)
    raise KiteFrostError(detail, status_code=status, feedback_id=feedback_id)


def _detail_code(body: dict[str, Any]) -> str | None:
    """The fixed code under ``detail`` (the error envelope's top-level ``code`` is the generic one)."""
    detail = body.get("detail")
    code = detail.get("code") if isinstance(detail, dict) else None
    return code if isinstance(code, str) else None


class Transport:
    """Synchronous HTTP transport with one-shot 401 refresh."""

    def __init__(
        self,
        auth: AuthProvider,
        base_url: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        client: httpx.Client | None = None,
        user_agent: str | None = None,
    ) -> None:
        self._auth = auth
        self._user_agent = user_agent or f"kitefrost-core/{CORE_VERSION}"
        # A single httpx.Client = one connection pool shared by all resources.
        if client is not None:
            # An injected client carries its own base URL, and every request sends the
            # bearer to it - so it gets the same R-BUT check (doc-test 2026-10-12: this
            # path skipped it). base_url= alongside client= would be silently ignored,
            # so refuse the ambiguity instead.
            if base_url:
                raise ValueError("pass base_url= or client=, not both (the client's base URL wins)")
            check_base_url(str(client.base_url), "client.base_url")
            self._client = client
        else:
            self._client = httpx.Client(
                base_url=resolve_base_url(base_url).rstrip("/"), timeout=timeout
            )

    def _headers(self, auth_header: str) -> dict[str, str]:
        return {
            "Authorization": auth_header,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": self._user_agent,
        }

    def request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        response = self._client.request(
            method,
            path,
            json=json,
            params=params,
            headers=self._headers(self._auth.auth_header()),
        )

        if response.status_code == 401:
            refreshed = self._auth.refresh()
            if refreshed:
                response = self._client.request(
                    method,
                    path,
                    json=json,
                    params=params,
                    headers=self._headers(refreshed),
                )

        _raise_for_response(response)

        if response.status_code == 204 or not response.content:
            return None
        media_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if media_type and media_type != "application/json" and not media_type.endswith("+json"):
            return response.text
        return response.json()

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return self.request("GET", path, params=params)

    def post(self, path: str, json: dict[str, Any] | None = None, params: dict[str, Any] | None = None) -> Any:
        return self.request("POST", path, json=json or {}, params=params)

    def patch(self, path: str, json: dict[str, Any]) -> Any:
        return self.request("PATCH", path, json=json)

    def put(self, path: str, json: dict[str, Any]) -> Any:
        return self.request("PUT", path, json=json)

    def delete(self, path: str) -> Any:
        return self.request("DELETE", path)

    def close(self) -> None:
        self._client.close()
