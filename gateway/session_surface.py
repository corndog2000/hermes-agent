"""Per-turn client surface (floating HUD, live voice) carried through canonical admission.

A surface is a fact about ONE turn, never about the session: the same session alternates
between the app window, the HUD and a spoken delegation. It is committed with the admission
row and reaches the model as a note on the user message (api_content sidecar), so the
persisted user row stays the words the user typed and the frozen system prefix is untouched.

``client`` is the label the submitting connection announced (``client.capabilities``), stamped by
the owner, never sent on ``prompt.submit``. No note or permission reads it, so a client-only commit
reaches the model exactly as no surface does. When the label names a ``device_id``, the owner also
stamps ``principal``: :func:`gateway.session_client.principal_of` of the connection's server-verified
upgrade identity, never a client field. The pair is a routing hint (``turn_device``): a plugin runs the
turn's tools on that device only when the device was registered by that same principal.
"""
from contextlib import contextmanager
from contextvars import ContextVar

from gateway.session_client import client_problem, normalized_client, principal_of, principal_problem
from persistence.core.errors import AuthorityRefusal

SURFACES = frozenset({'hud', 'voice-live'})
_VOICE_CONTEXT_LIMIT = 6000
_SUBMIT_FIELDS = ('surface', 'voice_context', 'interrupted', 'voice_turn')
_surface_turn = ContextVar('surface_turn', default=None)


def submit_surface_fields(params):
    """The raw per-turn surface fields of a ``prompt.submit`` request, forwarded to admission."""
    return {key: params[key] for key in _SUBMIT_FIELDS if key in params}


def owner_stamp(client, auth_identity):
    """The owner-stamped admission fields for a connection's valid announced *client* label (``{}``
    when it announced none): ``client``, plus ``principal`` when the label names a device and the
    connection's server-verified *auth_identity* names a principal."""
    if client is None:
        return {}
    stamp = {'client': client}
    if 'device_id' in client and (principal := principal_of(auth_identity)) is not None:
        stamp['principal'] = principal
    return stamp


def transport_surface(transport):
    """The committed ``surface_v1`` a turn submitted on *transport* without a session authority (the
    direct ``prompt.submit`` path) runs under: :func:`owner_stamp` of its announced label, ``None`` when
    it announced none."""
    client = getattr(transport, 'client_identity', None)
    if client is None or client_problem(client) is not None:
        return None
    return owner_stamp(client, getattr(transport, 'auth_identity', None))


def admit_surface(params):
    """Wire ``surface`` / ``voice_context`` / ``interrupted`` / ``voice_turn`` and the owner-stamped
    ``client`` / ``principal`` -> committed ``surface_v1`` (``{}`` when absent). ``voice_turn`` marks a
    spoken voice-mode turn: it runs on ``auxiliary.voice_chat``. ``principal`` only accompanies a client
    label that names a device."""
    surface, context, interrupted, voice_turn = (params.get(key) for key in _SUBMIT_FIELDS)
    client, principal = params.get('client'), params.get('principal')
    if surface is not None and surface not in SURFACES:
        raise AuthorityRefusal('invalid_params')
    # The spoken transcript only makes sense for a live-voice delegation; anywhere else it is
    # a client smuggling model input past the persisted row.
    if context is not None and (surface != 'voice-live' or not isinstance(context, str)):
        raise AuthorityRefusal('invalid_params')
    if any(flag is not None and type(flag) is not bool for flag in (interrupted, voice_turn)):
        raise AuthorityRefusal('invalid_params')
    if client is not None and client_problem(client) is not None:
        raise AuthorityRefusal('invalid_params')
    if principal is not None and (principal_problem(principal) is not None or 'device_id' not in (client or {})):
        raise AuthorityRefusal('invalid_params')
    committed = {}
    if surface:
        committed['surface'] = surface
    if context:
        committed['voice_context'] = context[:_VOICE_CONTEXT_LIMIT]
    if interrupted:
        committed['interrupted'] = True
    if voice_turn:
        committed['voice_turn'] = True
    if client is not None:
        committed['client'] = normalized_client(client)
    if principal is not None:
        committed['principal'] = principal
    return {'surface_v1': committed} if committed else {}


def restore_surface(committed):
    """A committed ``surface_v1`` arriving across a process boundary (managed worker), re-checked by
    the admission validator: only an object admission itself could have committed is accepted."""
    if (not isinstance(committed, dict) or not committed or set(committed) - {*_SUBMIT_FIELDS, 'client', 'principal'}
            or admit_surface(committed).get('surface_v1', {}) != committed):
        raise AuthorityRefusal('invalid_params')
    return committed


def _hud_note(committed, valid_tool_names):
    from agent.prompt_builder import hud_surface_note
    return hud_surface_note(valid_tool_names)


def _voice_live_note(committed, valid_tool_names):
    from tools.voice_live import voice_live_turn_note
    return voice_live_turn_note(committed.get('voice_context') or '')


_SURFACE_NOTES = {'hud': _hud_note, 'voice-live': _voice_live_note}


def surface_note(committed, valid_tool_names=None):
    """The model-bound note for a committed surface (``""`` for the plain app window): barge-in
    first, then the HUD read-the-window-below prior or the spoken-delegation contract."""
    notes = []
    if committed.get('interrupted'):
        from tools.tts_streaming import SPEECH_INTERRUPTED_NOTE
        notes.append(SPEECH_INTERRUPTED_NOTE)
    render = _SURFACE_NOTES.get(committed.get('surface'))
    if render is not None:
        notes.append(render(committed, valid_tool_names))
    return '\n\n'.join(note for note in notes if note)


@contextmanager
def surface_turn_scope(committed):
    token = _surface_turn.set(committed)
    try:
        yield
    finally:
        _surface_turn.reset(token)


def surface_voice_turn():
    """Whether the executing admission is a spoken voice turn (``auxiliary.voice_chat`` route)."""
    return bool((_surface_turn.get() or {}).get('voice_turn'))


def surface_turn_client():
    """A copy of the client label the executing admission was stamped with, or ``None``."""
    client = (_surface_turn.get() or {}).get('client')
    return dict(client) if client is not None else None


def surface_turn_device():
    """``(device_id, principal)`` the executing admission's label names (``principal`` ``None`` when none
    was stamped), or ``None`` when its label names no device."""
    committed = _surface_turn.get() or {}
    device_id = (committed.get('client') or {}).get('device_id')
    return (device_id, committed.get('principal')) if device_id is not None else None


def surface_turn_note(agent):
    """The executing admission's surface note, gated on the tools this agent actually has."""
    committed = _surface_turn.get()
    if not committed:
        return ''
    return surface_note(committed, getattr(agent, 'valid_tool_names', None))


def arm_surface_turn(agent, notes=(), voice_turn=False):
    """Project the executing admission's surface onto the agent's one-turn inputs, the same way in
    process and in a managed worker: the ``auxiliary.voice_chat`` marker and the must-deliver notes
    that ride the current user message (never the system prompt). Assigned unconditionally so a
    reused agent never replays a stale note or route."""
    agent._voice_turn_pending = bool(voice_turn) or surface_voice_turn()
    agent._gateway_turn_context_notes = '\n\n'.join(
        note for note in (*notes, surface_turn_note(agent)) if note)
