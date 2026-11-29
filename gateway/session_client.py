"""The label a client declares itself with: on ``session.create`` (``client``, the session's creator) and in
the per-connection hello (``client.capabilities`` ``client``, stamped on each turn that connection submits).

A third-party client names itself (``{"name": "my-client", "version": "1.2.0", "kind": "desktop"}``) so
a viewer or a plugin can tell which client created the session. ``kind`` says what sort of client it is;
one outside ``CLIENT_KINDS`` is not an error (a newer client may name a sort this owner does not know):
the label is kept and read without it. It is a self-declared label, never an authentication: no policy,
permission, toolset, approval, prompt or telemetry path reads it.

``device_id`` names the machine the client runs on (the Desktop's local tool host). It is a routing hint
only: a plugin that runs a turn's tools on that device honours it only when the turn's server-stamped
principal (:func:`principal_of` of the submitting connection's upgrade credential, never anything the
client sends) is the principal that registered the device.

It rides the frozen creation request (``LocalSessionPolicy.request_json``) as sent, so it needs no new
column, receipt key or policy field: an older owner restores the session unchanged, and it is part of
the exact-retry identity (a retry naming another client is a different request).
"""
from __future__ import annotations

import json
import re
import sys

_NAME = re.compile(r'[a-z0-9][a-z0-9._-]{0,63}')
_VERSION = re.compile(r'[!-~]{1,64}')  # printable ASCII, no whitespace
_DEVICE_ID = re.compile(r'[A-Za-z0-9._-]{1,128}')
CLIENT_KINDS = frozenset({'desktop', 'webapp', 'tui', 'mobile'})
_FIELDS = frozenset({'name', 'version', 'kind', 'device_id'})
#: The principal of every caller of a dashboard that runs without sign-in (loopback-bound, session-token
#: only) and of a native grant (the machine's own OS user): the one person at this machine.
LOOPBACK_PRINCIPAL = 'loopback'
_PRINCIPAL_MAX = 512


def client_problem(value) -> str | None:
    """Why *value* is not a client label (``None`` when it is one)."""
    if not isinstance(value, dict) or 'name' not in value or not set(value) <= _FIELDS:
        return 'must be an object with a name and an optional version, kind and device_id'
    if not isinstance(value['name'], str) or not _NAME.fullmatch(value['name']):
        return 'name must be 1-64 characters of a-z, 0-9, ".", "_" or "-", starting with a letter or digit'
    if 'version' in value and (not isinstance(value['version'], str) or not _VERSION.fullmatch(value['version'])):
        return 'version must be 1-64 printable ASCII characters without spaces'
    if 'kind' in value and (not isinstance(value['kind'], str) or not 1 <= len(value['kind']) <= 32):
        return 'kind must be a string of 1-32 characters'
    if 'device_id' in value and (not isinstance(value['device_id'], str)
                                 or not _DEVICE_ID.fullmatch(value['device_id'])):
        return 'device_id must be 1-128 characters of A-Z, a-z, 0-9, ".", "_" or "-"'
    return None


def client_kind(value) -> str | None:
    """The kind *value* (a valid label) names when this owner knows it, else ``None``."""
    kind = value.get('kind')
    return kind if kind in CLIENT_KINDS else None


def normalized_client(value) -> dict:
    """A copy of the valid label *value* without a kind this owner does not know."""
    return {key: item for key, item in value.items() if key != 'kind' or item in CLIENT_KINDS}


def policy_client(policy) -> dict | None:
    """A copy of the client label *policy*'s creation request carries, or ``None`` (none was sent,
    no local policy, or a stored value that is not a valid label)."""
    if policy is None:
        return None
    try:
        value = json.loads(policy.request_json).get('client')
    except (AttributeError, TypeError, ValueError):
        return None
    return normalized_client(value) if client_problem(value) is None else None


def principal_problem(value) -> str | None:
    """Why *value* is not a stamped principal (``None`` when it is one)."""
    if not isinstance(value, str) or not 1 <= len(value) <= _PRINCIPAL_MAX:
        return f'principal must be a string of 1-{_PRINCIPAL_MAX} characters'
    return None


def _loopback_dashboard() -> bool:
    """Whether this process admits callers without sign-in: no dashboard is loaded (a gated listener
    always loads it before serving, ``gateway.run_api``) or the loaded one runs in loopback mode."""
    web = sys.modules.get('hermes_cli.web_server')
    if getattr(web, 'app', None) is None:
        return True
    from hermes_cli.web_server_chat import _ws_auth_mode
    return _ws_auth_mode() == 'loopback'


def principal_of(identity) -> str | None:
    """The stable principal an admitted caller's server-verified *identity* (``{user_id, provider,
    issuer?}``, as stamped at WS-upgrade or HTTP auth) names: ``"<provider>:<issuer or ''>:<user_id>"``.
    :data:`LOOPBACK_PRINCIPAL` for every caller of a dashboard without sign-in and for a native grant
    (provider ``local``, the machine's own OS user); ``None`` for an identity naming nobody on a gated one."""
    if _loopback_dashboard():
        return LOOPBACK_PRINCIPAL
    if not isinstance(identity, dict) or not identity.get('user_id'):
        return None
    provider = str(identity.get('provider') or '')
    if provider == 'local':
        return LOOPBACK_PRINCIPAL
    principal = f"{provider}:{identity.get('issuer') or ''}:{identity['user_id']}"
    return principal if principal_problem(principal) is None else None
