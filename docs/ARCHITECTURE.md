# LOKI architecture

LOKI is **two processes**: a headless *engine* (`python -m loki engine`) that owns
all business logic, and a *client* — the native desktop window (`LOKI.exe`) or
the terminal client (`loki.exe`) — that talks to it over a protected loopback
API. The engine and the CLI are standard library only; the desktop window adds
PySide6.

```text
        ┌────────────────────────┐        ┌───────────────────────────────┐
        │  Desktop (PySide6)     │        │  CLI (loki.exe / python -m)   │
        │  LOKI.exe              │        │  start/stop/status/models/…   │
        │  views ← bridge ← ctl  │        │                               │
        └───────────┬────────────┘        └───────────────┬───────────────┘
                    │  HTTP + bearer token (127.0.0.1)    │
                    └───────────────┬─────────────────────┘
                                    ▼
                   ┌──────────────────────────────────────┐
                   │  Engine  (python -m loki engine)     │
                   │  LokiApplication + Web API + services│
                   │  providers · discovery · selection   │
                   │  runtime · downloads · Guardian      │
                   └──────────────────────────────────────┘
```

There is exactly **one engine per LOKI home**: a lock file (`run/engine.lock`)
refuses a second instance (exit code `3`), and the endpoint file
(`run/endpoint.json`, mode `0600`) publishes `{host, port, token, pid}`.
The token is per-run (`secrets.token_urlsafe(32)`), passed to the engine through
the environment — never on a command line — and required by every route except
`/api/health` and `/api/boot`. Foreign `Origin` headers get `403`; a
non-loopback `Host` header gets `400`; a missing/incorrect token gets `401`.

```text
loki/
├── core/
│   ├── app.py          LokiApplication: owns config, hardware, providers,
│   │                   discovery, runtime manager, supervisor, container, server
│   ├── startup.py      StartupOrchestrator: 9-step pipeline + ProgressTracker
│   ├── assistant.py    conversation pipeline (memory → model → tools → persist)
│   └── events.py       EventBus (pub/sub with a bounded recent buffer)
├── providers/          one adapter per inference backend
│   ├── base.py         ModelInfo, ProviderStatus, ProviderAdapter interface,
│   │                   dedupe_models(), canonical_model_name()
│   ├── openai_compat.py  shared OpenAI-compatible implementation
│   ├── ollama.py       /api/tags, /api/ps, /api/show, /api/chat, /api/embed
│   ├── lmstudio.py     /api/v0/models (native), /v1 fallback, `lms` CLI
│   ├── llamacpp.py     GGUF scan on disk + supervised `llama-server`
│   ├── others.py       LocalAI, KoboldCpp, Jan
│   ├── cloud.py        OpenAI / Groq / Together / OpenRouter (opt-in)
│   ├── custom.py       user-defined endpoints from config
│   └── registry.py     ProviderRegistry: construction, discovery orchestration
├── discovery/
│   ├── engine.py       DiscoveryEngine → DiscoveryReport (statuses + registry)
│   ├── registry.py     ModelRegistry: dedupe, compatibility annotation, filters
│   ├── processes.py    process inspection, PID identity, listening ports
│   └── modelfiles.py   Ollama manifest parsing, GGUF header scanning
├── selection/
│   ├── compatibility.py  memory requirement + one-sided fit scoring
│   └── selector.py       PROFILE_RULES, rank_models, select_model
├── runtime/
│   ├── manager.py      RuntimeManager: initialize/switch/unload/monitor/recover
│   ├── lifecycle.py    ModelLifecycle state machine + allowed transitions
│   ├── supervisor.py   ProcessSupervisor: spawn/reuse/health/stop, state file
│   ├── os_adapters.py  ProcessLauncher (detached children, no shell)
│   └── resources.py    ResourceMonitor: live RAM, reserve, pressure
├── services/
│   ├── container.py    ServiceContainer: dependency-ordered start, isolation
│   ├── database.py     SQLite + WAL + FTS5, schema v2 migrations
│   ├── audit.py        append-only hash-chained audit log (+ file mirror)
│   ├── guardian.py     policy engine: sandbox, approvals, cloud consent
│   ├── memory.py       FTS5 + optional embeddings, keyed slots, pruning
│   ├── conversations.py message store + bounded context builder
│   ├── tools.py        tool registry, Guardian-gated execution, audit
│   ├── rea.py          Reasoning & Execution Agent (plan → tools → summary)
│   ├── notifications.py, background.py, websocket.py, phone.py, diagnostics.py
├── web/
│   ├── server.py       threaded HTTP server, SSE, RFC6455 WebSocket, static SPA
│   ├── api.py          LokiAPI (~60 routes) + EarlyLokiAPI (boot phase)
│   └── static/         index.html, styles.css, app.js (no build step, no CDN)
├── instance.py         endpoint registry, engine lock, tokens, pid identity
├── daemon.py           EngineDaemon + start/stop/restart helpers (detached spawn)
├── client.py           EngineClient: the whole API surface, one method per route
├── core/resources.py   live RAM/VRAM/process sampling (no invented numbers)
├── download/           catalogue + consent-gated download jobs (catalog/manager)
├── assets/             loki.ico, loki-512.png (window, tray, installer icon)
├── desktop/
│   ├── state.py        Qt-free state: StatusSnapshot, BootSnapshot, ChatLine
│   ├── controller.py   Qt-free behaviour: connect/refresh/chat/tray/window policy
│   ├── main.py         entry point, Qt detection, friendly "no Qt" message
│   └── qt/             presentation only
│       ├── app.py      create_application + DesktopShell (window + tray)
│       ├── mainwindow.py  nav, header, status bar, boot overlay, close-to-tray
│       ├── tray.py     Open LOKI · Status · Restart AI · Diagnostics · Exit
│       ├── bridge.py   controller listener events → Qt signals (thread-safe)
│       ├── theme.py    palette + stylesheet, status colours
│       ├── icons.py    app icon (bundled .ico, painted fallback)
│       ├── widgets.py  Card, Pill, StatTile, KeyValueList, StepList, BootPanel
│       └── views/      chat, ai_system, memory, diagnostics, activity, settings
└── cli/
    ├── main.py         argument parser + in-process commands
    ├── engine_commands.py  start/stop/restart/status/providers/models/download
    ├── fallback.py     local probe used when no engine is running
    ├── pathenv.py      PATH inspection/edit, launcher shims, refresh text
    └── uninstall.py    uninstall plan/run (keeps user data by default)
```

## The desktop/engine split

* **No duplicated logic.** The window renders `StatusSnapshot`/`BootSnapshot`
  values derived from engine payloads; every action (start, stop, load a model,
  run diagnostics, download) is an API call made by `DesktopController`.
* **Nothing runs on the UI thread.** `EngineBridge` re-emits controller listener
  callbacks as Qt signals, so worker threads never touch widgets.
* **Real progress only.** The boot overlay polls `/api/boot` and displays the
  engine's own steps, weights and statuses (`done`/`failed`/`skipped`) including
  the engine's error text. There is no animation and no synthetic percentage.
* **Close means tray, by default.** `app.setQuitOnLastWindowClosed(False)` and
  `controller.request_close()` decide between hiding to the tray and quitting;
  the choice is persisted in `config/desktop.json`.
* **Degradation is visible.** With no model the header reads "No AI model
  active", AI SYSTEM explains why, and Chat still answers from the assistant's
  degraded path (memory, tools, diagnostics keep working).

## Startup pipeline

`StartupOrchestrator.run()` executes nine weighted steps and publishes progress
events after each one (`startup.step`, `startup.progress`), which is what the
first-launch screen renders. There is no scripted animation: the fractions come
from the real step weights and completion state.

1. **hardware** — `detect_hardware()` (cached 30 s), tier, inference budget.
2. **discovery** — `DiscoveryEngine.run(deep=first_run)` across providers.
3. **models** — normalised registry (`ModelRegistry.rebuild`).
4. **compatibility** — `rank_models` / `select_model` under the active profile.
5. **runtime** — health check, or `start_runtime()` when installed but stopped.
6. **model** — provider-specific load (`/api/chat` warm-up, `lms load`,
   `llama-server --model`, or just-in-time where the provider has no load step).
7. **inference** — a real completion (`Reply with exactly one word: LOKI`).
   Failing candidates are abandoned with their real error and the next ranked
   candidate is tried (maximum 4).
8. **services** — `ServiceContainer.start()` in dependency order.
9. **diagnostics** — 15 checks → `startup_report` (`OPERATIONAL` / `DEGRADED` /
   `OFFLINE`), persisted for fast subsequent startups.

Failure semantics are deliberately explicit:

* no engine installed → `status="no_model"`, reason explains it, guidance lists
  the exact install/pull commands;
* engine installed but stopped → runtime is started (only if LOKI can identify
  the binary), then the model is loaded;
* engine running with no models → guidance to pull a model;
* models exist but none fit → reason names the closest rejected candidate and
  the bytes required vs available;
* inference fails → `status="failed"` with the last concrete error; LOKI boots
  degraded and keeps memory/tools/diagnostics/UI usable.

## Model lifecycle

`loki/runtime/lifecycle.py` defines the only legal transitions:

```
DISCOVERING → DISCOVERED → VALIDATING → RUNTIME_STARTING → RUNTIME_READY
            → MODEL_LOADING → MODEL_READY → INFERENCE_TESTING → ACTIVE
ACTIVE → STOPPING → UNAVAILABLE
(error reachable from any state; UNAVAILABLE/ERROR can be retried)
```

Illegal transitions raise (they are bugs, not user conditions). Every event is
forwarded to the event bus (`model.lifecycle`) and therefore to the UI and
`/api/events`.

## Process supervision

`ProcessSupervisor` owns every runtime LOKI starts:

* children are spawned with `shell=False`, in their own session/process group,
  with output redirected to `logs/runtimes/<name>.log`;
* records are persisted to `run/processes.json` (mode 0600) so a restart can
  adopt or clean up;
* the PID-reuse guard (`owns_process(pid, token)`) refuses to signal a process
  whose command line no longer matches — LOKI never kills unrelated processes;
* `spawn()` reuses a healthy existing process and refuses to start a duplicate
  when something else already listens on the health URL;
* `shutdown()` sends SIGTERM, waits, escalates to SIGKILL, and reaps children
  (polling, so zombies cannot masquerade as "still running").

## Selection

`compatibility.evaluate_fit` estimates resident memory from measured weights
(on-disk size) or parameters × quantisation bits, plus a KV-cache allowance for
the context window. Machines with a GPU get VRAM-aware scoring.

`selector.rank_models` scores each candidate on fit, quality, speed, context,
capability and liveness, with profile-specific weights (`lightweight` 0.24/0.16/
0.22…, `balanced` (default), `performance`) and applies explicit user preference
as a bonus that can never override a hard exclusion (memory, cloud consent,
unavailable). The fit term is intentionally asymmetric: exceeding the profile's
target utilisation decays quickly, undershooting decays slowly.

## Security model

* **Guardian** fails closed. Tools declare `risk` and `side_effects`; anything
  side-effecting produces an approval ticket (visible in the UI) unless the user
  disabled confirmations. Filesystem paths are resolved and must stay inside
  `security.sandbox_roots` (defaults to `$LOKI_HOME`).
* **Cloud is opt-in and explicit.** `config.cloud_enabled` is false by default;
  cloud adapters make *no network calls* during discovery and raise
  `CapabilityNotSupported` without consent. Disabling consent revokes it.
* **Audit** is a SHA-256 hash chain with a file mirror; `verify_chain()` detects
  tampering. Tool executions, approvals, cloud decisions and assistant turns are
  recorded.
* **Interface** binds loopback by default, sets `nosniff`/`Referrer-Policy`/CSP
  headers, blocks path traversal in static serving, and never exposes API keys
  in status payloads.
* **Local IPC is protected.** A per-run token is required on every route except
  `/api/health` and `/api/boot`; cross-origin requests are rejected (`403`);
  only loopback `Host` headers are accepted; the endpoint file is `0600`; the
  token is inherited through the environment and never logged (only a 12-hex
  `token_hint`).
* **Downloads are validated and consent-gated.** HTTPS only, host allow-list, no
  cross-host redirects, a hard byte cap, `.part` files plus SHA-256 verification
  before the file is moved into place, and no download without an explicit
  confirmation. Unverified sources are refused rather than trusted.
* **Nothing unrelated is ever killed.** Stopping an engine requires pid identity
  (endpoint + process check); runtime children are tracked in
  `run/processes.json` with command-line identity checks. A zombie is treated as
  dead, a reused PID is never signalled.

## Data model

SQLite schema v2: `conversations`, `messages`, `memory_items` (+ FTS5),
`audit_log`, `settings`, `models_seen`, `runtime_events`, `notifications`,
`phone_messages`, `rea_runs`, `devices`. Migrations are additive and applied on
open (`Database.migrate()`); WAL keeps readers from blocking the writer.

## Why (almost) no dependencies

The engine, the CLI and the web interface rely only on `http.server`, `urllib`,
`sqlite3`, `subprocess`, `threading` and `hashlib`. That keeps installation
trivial, removes supply-chain surface, and means the whole engine test suite runs
offline. The single optional dependency is **PySide6**, used only by the desktop
window; without it, `loki` explains how to install it and `loki start`,
`loki chat`, `loki status` and `loki run` keep working.

## Windows packaging

`packaging/windows/` contains the whole build:

* `loki.spec` — PyInstaller, **one folder**, two executables (`LOKI.exe`
  windowed, `loki.exe` console) sharing one copy of the package. One-folder is
  required because the engine is re-launched as a separate process from the same
  tree.
* `loki.iss` — Inno Setup: per-user install (`PrivilegesRequired=lowest`), Start
  Menu shortcut, optional desktop shortcut, optional HKCU PATH entry, graceful
  engine stop on uninstall, and a data-removal question whose default is *keep*.
* `build.ps1` — venv → tests → PyInstaller → frozen smoke test → installer.
* `.github/workflows/windows.yml` — runs the suite on Windows, builds the
  installer, performs a silent install, exercises the installed `loki` from a
  fresh PATH, uninstalls silently and asserts the user data survived.
