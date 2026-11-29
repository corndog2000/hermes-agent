# local-run (v2) — the machine I'm typing on is the agent's hands

Overrides the machine-bound built-in tools and executes them on **the user's own laptop**
instead of the gateway, over one dial-out WebSocket (or HTTPS long-poll) per machine. No gateway
fork: `ctx.register_tool(..., override=True)` replaces `terminal`, `process_manage`, `read_file`,
`write_file`, `patch`, `search_files`, `execute_code`, `browser_exec` and `computer_use`
(`browser_dialog`, `browser_vault` and `browser_cdp` ride the same routing — they answer
dialogs / fill the page of the session's live browser on the device). `vision_analyze` and
everything not machine-bound stay on the gateway. An override keeps the built-in's registry
metadata (deadline floor, dynamic schema, result cap), so a long `terminal` call gets the same
executor deadline it gets on the gateway.

## Topology

```
gateway (brain: model, chats, memory, cron, approvals)
  └─ this plugin: overrides + /api/plugins/local-run/ws (+ /poll/*)
        ▲ dial-out WS (device → gateway), one per machine
laptop (Hermes Desktop supervises `python -m toolhost`, prompts over its stdio):
  terminal/pty + process_registry · file tools · managed Python · agent-browser · cua-driver
```

## Gateway setup (config.yaml)

```yaml
plugins:
  enabled: [local-run]
  entries:
    local-run:
      allow_tool_override: true     # installed copies: consent for the privileged override
      settings:
        fallback_to_gateway: true   # turns that name no device run on the server, annotated
```

The bundled copy is trusted for `tools.override`; an installed copy needs
`allow_tool_override` (or the consent prompt), otherwise the built-ins stay in place.
`hermes local-run status` prints this profile's settings. The device roster lives in the
running gateway: `GET /api/plugins/local-run/devices` (the caller's own devices only).

## Laptop setup

Hermes Desktop (forked) supervises the ToolHost: Settings → Tools → "Run agent tools on this
machine", plus the confirmation policy. The ToolHost always dials the Desktop's **primary
connection** (follow mode): its URL and credential are derived together from that connection,
and `wss://`/`https://` is required except for loopback hosts. There is no separate gateway URL
or token to configure. A ToolHost started by hand (not by Desktop) has no local prompt channel,
so every prompt it would raise is declined.

## Security model

The gateway may be exposed to the internet with Nous OAuth, which admits every member of the
owner's Portal organisation, and inbound platforms (Telegram, webhooks, the API server, cron)
start turns too. The plugin therefore treats the gateway as **multi-user** and never lets a
turn reach a laptop on anything but its own owner's say-so.

**Who can reach a laptop.** A tool call runs on a device only when all three hold:

1. the turn's client label (`client.capabilities {client: {…, device_id}}`, sent by Desktop
   while its ToolHost is enabled) names that `device_id`;
2. that device is online in **this profile's** local-run host;
3. the turn's **principal** — stamped by the server from the connection's authenticated
   identity, never taken from the client — equals the principal that registered the device.

A turn that names a device failing (2) or (3) gets a `tool_error` naming the device and the
reason ("not connected to this gateway/profile" / "registered by a different account"); the
tool runs nowhere. A turn that names no device — every messaging, webhook, API-server, cron or
other client's turn — runs the gateway built-in with a `[routed: ran on gateway server — …]`
note, or gets an error with `fallback_to_gateway: false`. Delegated subagents inherit their
parent turn's device. There are no claims, no "last used" device and no default device.

**Admission.** `/ws` and `/poll/*` admit a device only through the dashboard's own auth: the
WebSocket upgrade credential (`hermes-gateway-ticket.` subprotocol / `?ticket=`, `?token=`,
native Desktop grant) on the socket, the dashboard's sensitive-route guard over HTTP. On a
loopback-bound dashboard without auth a loopback peer is admitted as principal `loopback` (the
local Desktop's own native grant maps to `loopback` too). Everything else is refused (`4403` on
the socket, `401` on poll). An insecure dashboard (non-loopback bind without auth) has no
principals and admits no device.

**Binding.** At registration the gateway records the device's principal and pins
`device_id → principal` (persisted per profile in plugin state); a registration of a pinned id
by another principal is refused (`4409` / `409`). A same-principal re-registration replaces the
old one and settles its in-flight calls. A poll registration gets a random `poll_secret`;
`/poll/work` and `/poll/frame` require it (`X-LocalRun-Poll-Secret`) and act on that
registration only — a `device_id` in a request is never trusted. A result settles a call only
when it arrives from the device the call went to. `/devices`, `/audit` and `/health` return
only the caller principal's devices and entries.

**Limits.** Event `data` is kept up to 8 KiB (larger is replaced by a note); the audit ring
keeps no event data and logs at DEBUG; a poll outbox holds at most 64 frames; a poll device
that stops polling is evicted after 90 s; one principal may have at most 16 devices online per
profile. POST routes require `Content-Type: application/json`.

**Confirmation on the device.** Prompts never cross the gateway: the ToolHost asks the Desktop
that launched it over a local stdio channel, and Desktop shows the dialog. Each device chooses
a policy in Desktop:

| policy | asks before |
|---|---|
| every policy | dangerous terminal commands, every `execute_code` script, destructive `computer_use` actions, and any file tool touching a sensitive path (`~/.ssh`, `~/.aws`, `~/.gnupg`, cloud/kube/docker credentials, browser profiles, autostart locations and shell rc files, the Hermes home's secrets — allow-once only) |
| `dangerous` | nothing more |
| `changes` (default) | also every call that changes state or leaves the machine: `terminal`, `execute_code`, `write_file`, `patch`, the browser tools, non-read `computer_use` actions, `process_manage` writes/kills |
| `all` | also reads: `read_file`, `search_files`, `computer_use` capture/list, `process_manage` poll/list/log |

A confirmation can be allowed once, for the rest of the chat (that tool in that session, kept
in memory; never for sensitive paths) or denied. Waits are bounded (180 s default, 300 s max)
and fail closed. The ToolHost executes only the 12 overridden tools.

**What is NOT protected.**

- A compromised gateway (or anyone controlling the model on a turn the device's owner
  started) can still request tool calls on a device whose owner is chatting through that
  gateway; the only barrier is the device's confirmation policy (`dangerous` leaves ordinary
  commands, file writes and reads outside sensitive paths unconfirmed). Tool results go back
  to the gateway and its model.
- Every principal the dashboard admits can use its own devices; restricting *who* may log in
  (Portal org membership, the static session token) is the dashboard's job, not this plugin's.
- `device_id` is a self-declared routing hint; it is honoured only together with the principal
  check, so it can steer a turn only onto a device of the same account.

## Semantics

- **Errors** from the device are returned to the model as `{"error": …}`; a call that may have
  reached the device (disconnect mid-call, a send that stalled) is never re-run anywhere.
- **Stop**: a user /stop interrupts the waiting tool thread; the gateway sends `cancel` for the
  call, returns an interrupted error, and ignores the device's late result.
- **Timeouts**: the gateway waits the tool's own timeout plus the device's bounded prompt waits
  (the device pauses the handler's clock while a prompt is open).
- **Multimodal results** (computer_use / browser screenshots) travel as the registry's
  `{"_multimodal": true, …}` envelope and reach the model as images; on the gateway fallback
  the routing note goes into the envelope's text, never `str()` of it. One frame is at most
  16 MiB (`protocol.MAX_FRAME_BYTES`) on every path.
- **Profiles**: each profile has its own device roster and pins; a dashboard request reaches
  its own profile's devices, and unloading the plugin in one profile closes only that
  profile's sockets.
- **Load order**: `register()` never imports `model_tools` (the plugin loader would deadlock
  against its 10 s deadline and silently drop the overrides). Built-ins already registered are
  overridden at load; any that were not are filled in by the `on_session_start` hook, which
  runs in the session's profile scope before that session's first tool call.
- **Frames**: JSON text messages (`protocol.py`, shared verbatim by device and gateway):
  `hello/hello_ok/call/chunk/result/cancel/event/ping/pong`. Gateway pings every 20 s; 65 s of
  silence drops the socket; reconnect resumes with live process ids.
- **Long-poll**: when a reverse proxy refuses the WebSocket upgrade, `POST /poll/hello`
  registers, `GET /poll/work` holds up to 25 s (cap 50) and returns the moment a frame is
  enqueued, `POST /poll/frame` carries device frames back.
- **Processes**: background processes started on the device live in the device's process
  registry; `process_manage` (routed) polls, waits on and kills them. Their completion
  `process_notification` events reach only the gateway's event ring (`GET /audit`): the gateway
  delivers completions from per-process watchers over its own process registry, and feeding a
  device's completion into that path needs a core hook that does not exist yet. A session that
  needs the result polls or waits on the process.
- **Browser deps** (P4): `python -m toolhost deps check|install [--with-node]` answers the app's
  onboarding UI (browser-harness importable, PM Chromium/Node presence, free disk) and installs
  via `pm.ensure(..., explicit=True)`, streaming JSONL progress.
- `plugins.isolation: host` is unsupported for the WS route (websockets need the router
  in-process — see `web_server_dashboard.py`).

## Files

| file | side | job |
|---|---|---|
| `plugin.yaml`, `__init__.py` | gateway | manifest, override registration, per-turn routing, CLI |
| `host.py` | gateway | per-profile device registry, principal pins, pending calls, audit |
| `bus.py` | gateway | sync-thread → asyncio RPC bridge (send, wait, cancel) |
| `api.py` | gateway | WS + long-poll device endpoints, roster/audit REST |
| `protocol.py` | both | frame codec (pinned `sys.modules` key `_hermes_localrun_protocol`) |
| `toolhost/` | device | `python -m toolhost` — WS/poll client, dispatcher, process relay, local prompt channel (`prompts.py`), deps CLI (`browser_deps.py`) |
