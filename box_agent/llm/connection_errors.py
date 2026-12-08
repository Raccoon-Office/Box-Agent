"""Bounded, allowlisted diagnostics for provider connection exception chains."""

from __future__ import annotations

import builtins
import errno
import socket
import ssl
from typing import NamedTuple

import httpcore
import httpx


_MAX_DEPTH = 16
_MAX_NODES = 32
try:
    _GROUP_TYPE = builtins.BaseExceptionGroup
except AttributeError:  # Python 3.10: AnyIO uses the installed exceptiongroup backport.
    try:
        from exceptiongroup import BaseExceptionGroup as _GROUP_TYPE
    except ImportError:
        _GROUP_TYPE = ()
_DNS_CODES: dict[int, str] = {}
for _dns_name in ("EAI_NONAME", "EAI_AGAIN", "EAI_FAIL", "EAI_NODATA"):
    if hasattr(socket, _dns_name):
        # Windows aliases EAI_NODATA to EAI_NONAME; keep the canonical name.
        _DNS_CODES.setdefault(getattr(socket, _dns_name), _dns_name)
_TLS_CODES = frozenset({"CERTIFICATE_VERIFY_FAILED", "WRONG_VERSION_NUMBER"})


class _Evidence(NamedTuple):
    reason: str
    cause_type: str | None = None
    code: str | None = None


_UNKNOWN = _Evidence("unknown")


def _attr(exc: BaseException, name: str) -> object:
    try:
        return getattr(exc, name, None)
    except Exception:
        return None


def _evidence(exc: BaseException) -> _Evidence | None:
    # Use known classes and constants, never provider text or a custom class name.
    if isinstance(exc, (httpx.ProxyError, httpcore.ProxyError)):
        return _Evidence("proxy", "ProxyError")
    if isinstance(exc, ssl.SSLCertVerificationError):
        return _Evidence("tls", "SSLCertVerificationError", "CERTIFICATE_VERIFY_FAILED")
    if isinstance(exc, ssl.SSLError):
        reason = _attr(exc, "reason")
        code = reason if type(reason) is str and len(reason) <= 64 and reason in _TLS_CODES else None
        return _Evidence("tls", "SSLError", code)
    if isinstance(exc, socket.gaierror):
        error_number = _attr(exc, "errno")
        code = _DNS_CODES.get(error_number) if type(error_number) is int else None
        return _Evidence("dns", "gaierror", code)
    if isinstance(exc, ConnectionRefusedError):
        return _Evidence("connection_refused", "ConnectionRefusedError", "ECONNREFUSED")
    if isinstance(exc, OSError):
        error_number, windows_error = _attr(exc, "errno"), _attr(exc, "winerror")
        if ((type(error_number) is int and error_number == errno.ECONNREFUSED)
                or (type(windows_error) is int and windows_error == 10061)):
            return _Evidence("connection_refused", "OSError", "ECONNREFUSED")
    return None


def _children(exc: BaseException) -> tuple[BaseException, ...]:
    for field in ("last_exception", "__cause__"):
        inner = _attr(exc, field)
        if isinstance(inner, BaseException):
            return (inner,)
    # httpcore maps socket/TLS exceptions with ConnectError(exc), but its pool
    # re-raises from None. This documented wrapper argument survives that reset;
    # arbitrary exception args and suppressed Python contexts are not evidence.
    if isinstance(exc, httpcore.ConnectError):
        args = _attr(exc, "args")
        if type(args) is tuple and len(args) == 1 and isinstance(args[0], BaseException):
            return (args[0],)
    if isinstance(exc, _GROUP_TYPE):
        children = _attr(exc, "exceptions")
        if type(children) is tuple:
            return children
    if _attr(exc, "__suppress_context__") is False:
        inner = _attr(exc, "__context__")
        if isinstance(inner, BaseException):
            return (inner,)
    return ()


def connection_error_details(exc: BaseException) -> dict[str, str]:
    """Describe a connection failure without retaining exception strings or objects.

    ExceptionGroup branches must agree. Explicit proxy errors describe their
    whole causal branch, including an underlying DNS or TLS failure. Truncated,
    cyclic, malformed, and conflicting chains degrade to an unknown diagnosis.
    """
    try:
        evidence = _collect_evidence(exc)
    except Exception:
        evidence = _UNKNOWN
    return {
        "connectionReason": evidence.reason,
        **({"causeType": evidence.cause_type} if evidence.cause_type else {}),
        **({"causeCode": evidence.code} if evidence.code else {}),
    }


def _collect_evidence(exc: BaseException) -> _Evidence:
    pending = [(exc, ())]
    leaves: list[_Evidence] = []
    visited = 0
    while pending:
        current, ancestors = pending.pop()
        if visited >= _MAX_NODES or len(ancestors) >= _MAX_DEPTH or id(current) in ancestors:
            return _UNKNOWN
        visited += 1
        evidence = _evidence(current)
        if evidence is not None:
            leaves.append(evidence)
            continue
        children = _children(current)
        if len(children) > _MAX_NODES - visited - len(pending):
            return _UNKNOWN
        if children:
            path = (*ancestors, id(current))
            pending.extend((child, path) for child in children)
        else:
            leaves.append(_UNKNOWN)
    if not leaves or len({leaf.reason for leaf in leaves}) != 1:
        return _UNKNOWN
    first = leaves[0]
    return _Evidence(
        first.reason,
        first.cause_type if all(leaf.cause_type == first.cause_type for leaf in leaves) else None,
        first.code if all(leaf.code == first.code for leaf in leaves) else None,
    )
