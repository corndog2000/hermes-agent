# local-run (v2) — the machine I'm typing on is the agent's hands

Overrides the machine-bound built-in tools and executes them on a **paired laptop** instead of
the gateway, over one dial-out WebSocket per machine. No gateway fork: `ctx.register_tool(...,
override=True)` replaces `terminal`, `process_manage`, `read_file`, `write_file`, `patch`,
`search_files`, `execute_code`, `browser_exec`, `computer_use` when the session's claimed
device is online (`browser_dialog`, `browser_vault` and `browser_cdp` ride the same routing —
they answer dialogs / fill the page of the session's live browser on the device), plus
`computer_use`. `vision_analyze` and everything not machine-bound stay on the gateway.

## Topology

```
gateway (brain: model, chats, memory, cron, approvals)
  └─ this plugin: overrides + /api/plugins/local-run/ws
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
      allow_tool_override: true     # required: overrides a privileged built-in
      settings:
        token: "long-random-string" # ToolHost bearer; empty = open LAN mode (home only)
        default_device: ""          # fallback routing target when nothing is claimed
        fallback_to_gateway: true   # no online device → run on server, annotated
```

Enable **both** keys; without `allow_tool_override` registration raises
`PluginToolOverrideError`. Then `hermes local-run pair` prints the ToolHost environment.

## Laptop setup

Hermes Desktop (forked) supervises the ToolHost: Settings → Tools → "Run agent tools on this
machine" + gateway URL + token. Manually (any machine with the Hermes runtime):

```powershell
$env:LOCALRUN_WS_URL   = "wss://hg.example.com/api/plugins/local-run/ws"
$env:LOCALRUN_TOKEN    = "long-random-string"
$env:PYTHONPATH        = "<repo>/plugins/local-run;<repo>"   # toolhost + tool code
python -m toolhost    # from plugins/local-run/
```

`hermes local-run devices` / `status` / `claim <session> <device>` on the gateway;
`GET /api/plugins/local-run/devices` for the roster.

## Semantics

- **Routing** (§4 of the fork plan): explicit claim → last-used online device → `default_device`
  → gateway fallback (`[routed: ran on gateway server — …]` annotation). Claims persist in
  plugin state across restarts.
- **Errors** are returned to the model as `{"error": …}` (no silent fallback — the model decides).
  Disconnect *before/at send* falls back when `fallback_to_gateway`.
- **Auth** today is the shared bearer (v1-compatible); Ed25519 device keys + approval dialogs
  land in P7. `plugins.isolation: host` is unsupported for the WS route (websockets need the
  router in-process — see `web_server_dashboard.py`).
- **Load order**: `register()` never imports `model_tools` (the plugin loader would deadlock
  against its 10 s deadline and silently drop the overrides). Built-ins already imported →
  overrides install synchronously; otherwise a bootstrap thread installs them ~2 s later.
  The first agent turn imports `model_tools` anyway, so live traffic always routes.
- **Frames**: JSON text messages (`protocol.py`, shared verbatim by device and gateway):
  `hello/hello_ok/call/chunk/result/cancel/event/prompt_answer/ping/pong`. Gateway pings every
  20 s; 65 s of silence drops the socket; reconnect resumes with live process ids.
- **Vault prompts** (P4): a parked `browser_vault`/payment-consent/2FA wait on the device sends
  an `event` frame (`kind: prompt_request`, kinds `secret|text|save_login|consent`); the gateway
  holds it (`GET /prompts`) until the Desktop pane answers (`POST /prompts/answer` →
  `prompt_answer` frame). Waits are bounded and fail closed; disconnects settle them.
- **Browser deps** (P4): `python -m toolhost deps check|install [--with-node]` answers the app's
  onboarding UI (browser-harness importable, PM Chromium/Node presence, free disk) and installs
  via `pm.ensure(..., explicit=True)`, streaming JSONL progress.

## Files

| file | side | job |
|---|---|---|
| `plugin.yaml`, `__init__.py` | gateway | manifest, override registration, routing handlers, CLI |
| `host.py` | gateway | device registry, claims, pending calls, audit |
| `bus.py` | gateway | sync-thread → asyncio RPC bridge |
| `api.py` | gateway | WS endpoint + roster/claims/prompts REST |
| `protocol.py` | both | frame codec (pinned `sys.modules` key `_hermes_localrun_protocol`) |
| `toolhost/` | device | `python -m toolhost` — WS client, dispatcher, process relay, prompt bridge (`prompts.py`), deps CLI (`browser_deps.py`) |
