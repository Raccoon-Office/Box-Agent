"""Shared request-auth helpers for hosted Box-Agent integrations."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import time
import weakref
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote_to_bytes, urlparse, urlsplit
from uuid import uuid4

import httpx

from box_agent.network_tls import async_http_client
from box_agent.user_paths import configured_box_agent_home, state_path

AUTH_TOKEN_ENV_VARS = (
    "BOX_AGENT_AUTH_TOKEN",
    "OFFICEV3_AUTH_TOKEN",
    "RACCOON_ACCESS_TOKEN",
    "RACCOON_TOKEN",
)

AUTH_TOKEN_FILE_KEYS = ("token", "access_token", "auth_token")
AUTH_HEADER_HOST_SUFFIXES = ("xiaohuanxiong.com", "10.158.136.99")
AUTH_REFRESH_WINDOW_SECONDS = 300
AUTH_REFRESH_TIMEOUT_SECONDS = 15.0

# None is outside an ACP billing scope; "" selects personal billing.
_REQUEST_ORG: ContextVar[str | None] = ContextVar("box_agent_request_org", default=None)


def normalize_request_org(value: Any) -> str:
    """Validate an explicit wire org without silently falling back to personal."""
    if value is None:
        return ""
    if (not isinstance(value, str) or not value.strip() or not value.isascii()
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError("org must be null or a non-empty ASCII organization code without control characters")
    return value.strip()


@contextmanager
def scoped_request_org(org: str | None) -> Generator[None, None, None]:
    """Bind one request's billing identity, inherited by its child tasks."""
    token = _REQUEST_ORG.set(org)
    try:
        yield
    finally:
        _REQUEST_ORG.reset(token)


def current_request_org() -> str | None:
    """Return the org, empty for personal, or None outside a billing scope."""
    return _REQUEST_ORG.get()


def resolve_request_org(fallback: str) -> str:
    """Keep the caller's fallback only outside a request billing scope."""
    org = current_request_org()
    return fallback if org is None else org


def is_private_service_url(url: str) -> bool:
    """Match only the private Office service explicitly supplied by the host."""
    if os.environ.get("RACCOON_PRIVATE_DEPLOYMENT") != "true":
        return False
    try:
        base = urlsplit(os.environ.get("RACCOON_PRIVATE_OFFICE_URL", "").strip())
        target = urlsplit(url)
        origins = []
        for parsed in (base, target):
            if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                    or parsed.username is not None or parsed.password is not None
                    or parsed.fragment):
                return False
            port = parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)
            origins.append((parsed.scheme, parsed.hostname, port))
        if base.query or origins[0] != origins[1]:
            return False
        paths = []
        for raw_path in (base.path.rstrip("/"), target.path):
            # 先按真实斜杠分段；%2F 只能属于段内容，不能解码后变成新的服务边界。
            parts = tuple(unquote_to_bytes(part) for part in raw_path.split("/"))
            if any(
                b"\\" in part or any(item in {b".", b".."} for item in part.split(b"/"))
                for part in parts
            ):
                return False
            paths.append(parts)
        base_path, target_path = paths
        return target_path[:len(base_path)] == base_path
    except ValueError:
        return False


class HostedAuthRefreshError(RuntimeError):
    """Raised when an expired hosted login cannot be refreshed."""


class HostedAuthRequiredError(HostedAuthRefreshError):
    """Hosted authentication requires user login rather than an automatic retry."""


_refresh_locks: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[str, asyncio.Lock]
] = weakref.WeakKeyDictionary()


def _coerce_token(raw: Any) -> str:
    if isinstance(raw, str):
        return raw.strip()
    return ""


def _read_auth_state(auth_file: str | Path | None) -> tuple[Path | None, dict[str, Any]]:
    if not auth_file:
        return None, {}

    path = state_path("config/auth.json", auth_file)
    if not path.exists():
        return path, {}

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return path, {}
    return path, data if isinstance(data, dict) else {}


def _auth_token_from_state(data: Mapping[str, Any]) -> str:
    for key in AUTH_TOKEN_FILE_KEYS:
        token = _coerce_token(data.get(key))
        if token:
            return token
    return ""


def _jwt_expiry(token: str) -> int | None:
    parts = token.split(".")
    if len(parts) < 2 or not parts[1]:
        return None
    try:
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        decoded = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")))
    except (ValueError, UnicodeError, json.JSONDecodeError):
        return None
    expiry = decoded.get("exp") if isinstance(decoded, dict) else None
    return int(expiry) if isinstance(expiry, (int, float)) else None


def _is_local_development_gateway(url: str) -> bool:
    """Only an explicitly configured loopback origin may receive local fixture auth."""
    configured = os.environ.get("BOX_AGENT_LOCAL_GATEWAY_ORIGIN", "")
    if not configured:
        return False
    try:
        expected, actual = urlparse(configured), urlparse(url)
        return (
            expected.scheme == actual.scheme == "http"
            and expected.hostname in {"localhost", "127.0.0.1", "::1"}
            and actual.hostname == expected.hostname
            and actual.port == expected.port
            and not actual.username
            and not actual.password
            and not expected.username
            and not expected.password
        )
    except ValueError:
        return False


def _xiaohuanxiong_refresh_url(api_base: str) -> str:
    # Private login/refresh belongs to the host; its auth service may use another port.
    if os.environ.get("RACCOON_PRIVATE_DEPLOYMENT") == "true":
        return ""
    try:
        parsed = urlparse(api_base)
    except ValueError:
        return ""
    hostname = (parsed.hostname or "").lower().rstrip(".")
    if not (
        hostname == "xiaohuanxiong.com"
        or hostname.endswith(".xiaohuanxiong.com")
        or _is_local_development_gateway(api_base)
    ):
        return ""
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return ""
    return f"{parsed.scheme}://{parsed.netloc}/api/web/auth/v1/refresh"


def _refresh_lock(auth_file: Path) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    locks = _refresh_locks.setdefault(loop, {})
    return locks.setdefault(str(auth_file.resolve()), asyncio.Lock())


def _write_auth_state(path: Path, data: Mapping[str, Any], *, previous_auth: HostedAuthSnapshot) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        temp_path.write_text(
            f"{json.dumps(dict(data), ensure_ascii=False, indent=2)}\n",
            encoding="utf-8",
        )
        os.chmod(temp_path, 0o600)
        # The desktop can switch accounts while a refresh response is in flight.
        previous_auth.require_unchanged(read_hosted_auth_snapshot(path))
        os.replace(temp_path, path)
    finally:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass


def read_auth_token_file(auth_file: str | Path | None) -> str:
    """Read a bearer token from auth.json.

    The file is intentionally separate from config.yaml because login tokens
    rotate independently from model/provider settings. Supported shapes:
    ``{"access_token": "..."}``, ``{"token": "..."}``, or
    ``{"auth_token": "..."}``.
    """
    _, data = _read_auth_state(auth_file)
    return _auth_token_from_state(data)


@dataclass(frozen=True)
class HostedAuthSnapshot:
    """Office identity and credentials available for the same request."""

    token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    office_identity: str
    fallback_token: str = field(default="", repr=False)

    @property
    def request_token(self) -> str:
        return self.token or self.fallback_token

    @property
    def org_code(self) -> str:
        identity = self.office_identity
        if (
            not identity
            or identity == "personal"
            or not identity.isascii()
            or any(ord(char) < 32 or ord(char) == 127 for char in identity)
        ):
            return ""
        return identity

    def require_unchanged(self, current: HostedAuthSnapshot) -> None:
        if self != current:
            raise HostedAuthRequiredError("登录账号或组织已变更，请重新发起操作")


@dataclass
class HostedAuthBinding:
    """An active authorization that follows a verified refresh of its credentials."""

    snapshot: HostedAuthSnapshot

    def require_unchanged(self, current: HostedAuthSnapshot) -> None:
        self.snapshot.require_unchanged(current)


_hosted_auth_bindings: weakref.WeakValueDictionary[
    tuple[asyncio.AbstractEventLoop, Path], HostedAuthBinding
] = weakref.WeakValueDictionary()


def _hosted_auth_snapshot(data: Mapping[str, Any]) -> HostedAuthSnapshot:
    token = _auth_token_from_state(data)
    return HostedAuthSnapshot(
        token,
        _coerce_token(data.get("refresh_token")),
        _coerce_token(data.get("office_identity")),
        fallback_token="" if token else _environment_auth_token(),
    )


def read_hosted_auth_snapshot(auth_file: str | Path | None) -> HostedAuthSnapshot:
    """Read the token, refresh credential, and organization together."""
    _, data = _read_auth_state(auth_file)
    return _hosted_auth_snapshot(data)


def bind_hosted_auth(auth_file: str | Path | None) -> HostedAuthBinding:
    """Share proved credential rotations while hosted invocations are still active."""
    path, data = _read_auth_state(auth_file)
    snapshot = _hosted_auth_snapshot(data)
    if path is None:
        return HostedAuthBinding(snapshot)
    key = (asyncio.get_running_loop(), path.resolve())
    binding = _hosted_auth_bindings.get(key)
    if binding is None or binding.snapshot != snapshot:
        binding = HostedAuthBinding(snapshot)
        _hosted_auth_bindings[key] = binding
    return binding


def read_auth_org_code(auth_file: str | Path | None) -> str:
    """Read the current desktop team identity; personal sessions have no org."""
    return read_hosted_auth_snapshot(auth_file).org_code


async def ensure_hosted_auth_ready(
    api_base: str,
    auth_file: str | Path | None,
    *,
    explicit_token: str = "",
    now: int | None = None,
    http_client: httpx.AsyncClient | None = None,
    expected_auth: HostedAuthSnapshot | HostedAuthBinding | None = None,
) -> str:
    """Fail fast when a hosted xiaohuanxiong request has nothing to authenticate with.

    Non-xiaohuanxiong bases are left unchanged. An explicit in-memory token is
    accepted as-is. When auth.json has neither a readable access token nor a
    refresh_token, preserve the profile-aware environment fallback or raise
    ``HostedAuthRequiredError`` so callers never send a bare upstream request.
    An expected snapshot keeps a previously approved operation tied to its login.
    Otherwise delegate to
    ``refresh_hosted_auth_token_if_needed`` (including refresh-401「登录态已过期…」).
    """
    token = _coerce_token(explicit_token)
    if token:
        return token

    current = read_hosted_auth_snapshot(auth_file)
    if expected_auth is not None:
        expected_auth.require_unchanged(current)

    if is_private_service_url(api_base):
        token = current.request_token
        if not token:
            raise HostedAuthRequiredError("未登录，请通过客户端登录后再试")
        return token

    if not _xiaohuanxiong_refresh_url(api_base):
        return current.token if expected_auth is None else current.request_token

    if not current.token and not current.refresh_token:
        if current.request_token:
            return current.request_token
        raise HostedAuthRequiredError("未登录，请通过客户端登录后再试")

    return await refresh_hosted_auth_token_if_needed(
        api_base,
        auth_file,
        now=now,
        http_client=http_client,
        expected_auth=expected_auth,
    )


async def refresh_hosted_auth_token_if_needed(
    api_base: str,
    auth_file: str | Path | None,
    *,
    now: int | None = None,
    http_client: httpx.AsyncClient | None = None,
    force: bool = False,
    rejected_token: str | None = None,
    expected_auth: HostedAuthSnapshot | HostedAuthBinding | None = None,
) -> str:
    """Refresh a near-expiry xiaohuanxiong.com login token and return it.

    Opaque tokens remain backward-compatible: only a missing token or a JWT with
    an ``exp`` inside the five-minute refresh window activates the refresh flow.
    Pass ``force=True`` to refresh even when the local JWT has not expired yet
    (e.g. after the provider rejected the token with 401 / 200003).
    An expected snapshot is checked before and after waiting for the lock.
    Before writing new credentials, verify the login used for the refresh is
    still current. Active bindings follow that verified refresh, including
    one started by another caller.
    """
    refresh_url = _xiaohuanxiong_refresh_url(api_base)
    path, state = _read_auth_state(auth_file)
    if expected_auth is not None:
        expected_auth.require_unchanged(_hosted_auth_snapshot(state))
    current_token = _auth_token_from_state(state)
    if not refresh_url or path is None:
        return current_token

    current_time = int(time.time()) if now is None else int(now)
    expiry = _jwt_expiry(current_token)
    if (
        not force
        and current_token
        and (expiry is None or current_time + AUTH_REFRESH_WINDOW_SECONDS < expiry)
    ):
        return current_token

    rejected_token = current_token if rejected_token is None else rejected_token
    async with _refresh_lock(path):
        # Another request may have refreshed the shared auth file while waiting.
        _, state = _read_auth_state(path)
        previous_auth = _hosted_auth_snapshot(state)
        if expected_auth is not None:
            expected_auth.require_unchanged(previous_auth)
        current_token = previous_auth.token
        if force and current_token and current_token != rejected_token:
            return current_token
        expiry = _jwt_expiry(current_token)
        current_time = int(time.time()) if now is None else int(now)
        if (
            not force
            and current_token
            and (expiry is None or current_time + AUTH_REFRESH_WINDOW_SECONDS < expiry)
        ):
            return current_token

        refresh_token = previous_auth.refresh_token
        if not refresh_token:
            if force:
                raise HostedAuthRequiredError("登录态已过期，请重新登录")
            return current_token

        binding_key = (asyncio.get_running_loop(), path.resolve())
        owns_client = http_client is None
        client = http_client or async_http_client(timeout=AUTH_REFRESH_TIMEOUT_SECONDS)
        try:
            response = await client.post(
                refresh_url,
                headers={"Content-Type": "application/json"},
                json={"refresh_token": refresh_token},
            )
        except httpx.HTTPError as exc:
            if not force and expiry is not None and current_time < expiry:
                return current_token
            raise HostedAuthRefreshError(f"登录态刷新失败：{exc}") from exc
        finally:
            if owns_client:
                await client.aclose()

        if response.status_code == 401:
            raise HostedAuthRequiredError("登录态已过期，请重新登录")
        if not response.is_success:
            if not force and expiry is not None and current_time < expiry:
                return current_token
            raise HostedAuthRefreshError(
                f"登录态刷新失败（HTTP {response.status_code}）"
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise HostedAuthRefreshError("登录态刷新失败：服务器响应不是有效 JSON") from exc
        result = payload.get("data") if isinstance(payload, dict) else None
        next_access_token = _coerce_token(
            result.get("access_token") if isinstance(result, dict) else None
        )
        next_refresh_token = _coerce_token(
            result.get("refresh_token") if isinstance(result, dict) else None
        )
        next_expiry = _jwt_expiry(next_access_token)
        if (
            not next_access_token
            or (next_expiry is None and not force)
            or (next_expiry is not None and current_time + AUTH_REFRESH_WINDOW_SECONDS >= next_expiry)
        ):
            raise HostedAuthRefreshError("登录态刷新失败：服务器返回的 token 不可用")

        next_state = dict(state)
        next_state.pop("token", None)
        next_state.pop("auth_token", None)
        next_state["access_token"] = next_access_token
        if next_refresh_token:
            next_state["refresh_token"] = next_refresh_token
        _write_auth_state(path, next_state, previous_auth=previous_auth)
        active_binding = _hosted_auth_bindings.get(binding_key)
        refreshed_auth = _hosted_auth_snapshot(next_state)
        # Carry forward only authorizations that match the login this refresh used.
        for binding in (active_binding, expected_auth):
            if isinstance(binding, HostedAuthBinding) and binding.snapshot == previous_auth:
                binding.snapshot = refreshed_auth
        return next_access_token


def resolve_auth_token(
    explicit: str | None = None,
    auth_file: str | Path | None = None,
) -> str:
    """Return an explicit, auth-file, or environment login token."""
    if explicit is not None and explicit.strip():
        return explicit.strip()

    return read_auth_token_file(auth_file) or _environment_auth_token()


def _environment_auth_token() -> str:
    if configured_box_agent_home() is not None:
        return ""  # An isolated profile must not inherit the desktop user's login token.

    for name in AUTH_TOKEN_ENV_VARS:
        token = os.environ.get(name, "").strip()
        if token:
            return token
    return ""


def bearer_auth_headers(
    token: str | None,
    existing: Mapping[str, str | bytes] | None = None,
    url: str | None = None,
) -> dict[str, str | bytes]:
    """Return headers with ``Authorization: Bearer <token>`` when safe.

    Existing Authorization headers are preserved so user-configured provider
    or MCP credentials are not overwritten by the officev3 login token.
    """
    headers = dict(existing or {})
    if not token:
        return headers

    if url and not should_attach_auth_header(url):
        return headers

    for key in headers:
        if key.lower() == "authorization":
            return headers

    headers["Authorization"] = f"Bearer {token}"
    return headers


def should_attach_auth_header(url: str) -> bool:
    """True for hosted officev3 gateway URLs that expect the login token."""
    if os.environ.get("RACCOON_PRIVATE_DEPLOYMENT") == "true":
        return is_private_service_url(url)
    try:
        hostname = urlparse(url).hostname or ""
    except ValueError:
        return False

    hostname = hostname.lower().rstrip(".")
    return _is_local_development_gateway(url) or any(
        hostname == suffix or hostname.endswith(f".{suffix}")
        for suffix in AUTH_HEADER_HOST_SUFFIXES
    )


def request_auth_headers(
    auth_file: str | Path | None = None,
    explicit_token: str | None = None,
    existing: Mapping[str, str | bytes] | None = None,
    url: str | None = None,
) -> dict[str, str | bytes]:
    """Return request headers after reading the current auth token."""
    return bearer_auth_headers(resolve_auth_token(explicit_token, auth_file), existing, url=url)
