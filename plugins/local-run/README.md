# local-run (v2) — the machine I'm typing on is the agent's hands

Overrides the machine-bound built-in tools and executes them on a **paired laptop** instead of
the gateway, over one dial-out WebSocket (or HTTPS long-poll) per machine. No gateway fork:
`ctx.register_tool(..., override=True)` replaces `terminal`, `process_manage`, `read_file`,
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
laptop (Hermes Desktop app supervises `python -m toolhost`):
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
        token: "long-random-string" # ToolHost bearer (see Auth)
        default_device: ""          # routing target for unclaimed sessions
        fallback_to_gateway: true   # unclaimed + no online device → run on server, annotated
```

The bundled copy is trusted for `tools.override`; an installed copy needs
`allow_tool_override` (or the consent prompt), otherwise the built-ins stay in place.
`hermes local-run pair` prints the ToolHost environment; `hermes local-run status` prints this
profile's settings. The device roster and claims live in the running gateway:
`GET /api/plugins/local-run/devices`, `GET|POST /api/plugins/local-run/devices/claim`.

## Laptop setup

Hermes Desktop (forked) supervises the ToolHost: Settings → Tools → "Run agent tools on this
machine" + gateway URL + token. Manually (any machine with the Hermes runtime):

```powershell
$env:LOCALRUN_WS_URL   = "wss://hg.example.com/api/plugins/local-run/ws"
$env:LOCALRUN_TOKEN    = "long-random-string"
$env:PYTHONPATH        = "<repo>/plugins/local-run;<repo>"   # toolhost + tool code
python -m toolhost    # from plugins/local-run/
```

## Semantics

- **Routing** (§4 of the fork plan): a session **claimed** to a device runs on that device or
  not at all — if it is offline (or drops before the call is delivered) the model gets a
  `tool_error` naming the device and the tool did not run anywhere. An **unclaimed** session
  goes to the last-used online device, then `default_device`, then the gateway's own built-in
  with a `[routed: ran on gateway server — …]` note (`fallback_to_gateway: false` turns that
  into an error). Claims persist in plugin state across restarts.
- **Errors** from the device are returned to the model as `{"error": …}`; a call that may have
  reached the device (disconnect mid-call, a send that stalled) is never re-run anywhere.
- **Stop**: a user /stop interrupts the waiting tool thread; the gateway sends `cancel` for the
  call, returns an interrupted error, and ignores the device's late result.
- **Multimodal results** (computer_use / browser screenshots) travel as the registry's
  `{"_multimodal": true, …}` envelope and reach the model as images; on the gateway fallback
  the routing note goes into the envelope's text, never `str()` of it. One frame is at most
  16 MiB (`protocol.MAX_FRAME_BYTES`) on every path.
- **Profiles**: each profile has its own device roster, claims, token and last-used device;
  a dashboard request reaches its own profile's devices, and unloading the plugin in one
  profile closes only that profile's sockets.
- **Load order**: `register()` never imports `model_tools` (the plugin loader would deadlock
  against its 10 s deadline and silently drop the overrides). Built-ins already registered are
  overridden at load; any that were not are filled in by the `on_session_start` hook, which
  runs in the session's profile scope before that session's first tool call.
- **Frames**: JSON text messages (`protocol.py`, shared verbatim by device and gateway):
  `hello/hello_ok/call/chunk/result/cancel/event/prompt_answer/ping/pong`. Gateway pings every
  20 s; 65 s of silence drops the socket; reconnect resumes with live process ids. A
  re-registration with the same device id settles the old registration's in-flight calls and
  prompts; a poll device that stops polling has its calls settled at the next liveness check.
- **Prompts** (P4): a parked `browser_vault`/payment-consent/2FA wait, or a dangerous-command
  / computer-use approval, on the device sends an `event` frame (`kind: prompt_request`, kinds
  `secret|text|save_login|consent`); the gateway holds it (`GET /prompts`) until the Desktop
  pane answers (`POST /prompts/answer` → `prompt_answer` frame). The server's `prompt_id`,
  `device_id`, `kind` and `age_secs` override the device's data. Waits are bounded and fail
  closed; disconnects settle them.
- **Processes**: background processes started on the device live in the device's process
  registry; `process_manage` (routed) polls, waits on and kills them. Their completion
  `process_notification` events reach only the gateway's event ring (`GET /audit`): the gateway
  delivers completions from per-process watchers over its own process registry, and feeding a
  device's completion into that path needs a core hook that does not exist yet. A session that
  needs the result polls or waits on the process.
- **Browser deps** (P4): `python -m toolhost deps check|install [--with-node]` answers the app's
  onboarding UI (browser-harness importable, PM Chromium/Node presence, free disk) and installs
  via `pm.ensure(..., explicit=True)`, streaming JSONL progress.

## Auth

`/ws` and `/poll/*` admit a device when it presents the plugin `token`
(`X-Local-Run-Token`, or `Authorization: Bearer`), or the dashboard's own credential (the
socket's `?token=`/`?ticket=`/native Desktop grant; the session token or gated session over
HTTP). With no `token` configured, only a loopback device on a loopback-bound dashboard is
admitted besides those. Everything else is refused (`4403` on the socket, `401` on poll).
`plugins.isolation: host` is unsupported for the WS route (websockets need the router
in-process — see `web_server_dashboard.py`).

## Files

| file | side | job |
|---|---|---|
| `plugin.yaml`, `__init__.py` | gateway | manifest, override registration, routing handlers, CLI |
| `host.py` | gateway | per-profile device registry, claims, pending calls, prompts, audit |
| `bus.py` | gateway | sync-thread → asyncio RPC bridge (send, wait, cancel) |
| `api.py` | gateway | WS + long-poll device endpoints, roster/claims/prompts REST |
| `protocol.py` | both | frame codec (pinned `sys.modules` key `_hermes_localrun_protocol`) |
| `toolhost/` | device | `python -m toolhost` — WS client, dispatcher, process relay, prompt bridge (`prompts.py`), deps CLI (`browser_deps.py`) |
