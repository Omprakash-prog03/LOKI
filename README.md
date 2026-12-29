# LOKI

**A native Windows desktop AI application.** LOKI finds the AI runtimes and
models already on your computer, checks what your hardware can actually run,
loads the best model, verifies it with a real inference request, starts its
internal services and hands you a working local assistant — in its own window,
from the terminal, or (optionally) in a browser.

The desktop window is a **native Qt application talking to a separate LOKI
engine over a protected loopback IPC channel**. It is not a WebView around the
web interface: the web UI still exists, but it is an optional second interface,
not the application.

```text
┌──────────────────────────────────────────────────────────────────────┐
│  hardware → discovery → models → selection → runtime → model load    │
│           → real inference test → services → diagnostics → UI        │
└──────────────────────────────────────────────────────────────────────┘
```

---

## Quick start

### Windows (installed)

1. Run `LOKI-Setup.exe` (per-user install, no administrator prompt).
2. Start **LOKI** from the Start Menu (or pin it to the taskbar).
3. Open a **new** terminal and use `loki status`, `loki models`, `loki chat`, …

See [docs/WINDOWS.md](docs/WINDOWS.md) for the installer options, the PATH
refresh command for terminals that were already open, the data locations and
the uninstall behaviour.

### From a checkout (any OS)

```bash
pip install -e ".[desktop]"     # PySide6 for the native window (optional)
./bin/loki                      # opens the LOKI desktop window
./bin/loki start                # or: engine only, in the background
./bin/loki run                  # or: engine + browser interface at 127.0.0.1:8765
```

Windows: `bin\loki.cmd`, or `python -m loki desktop`.

On first launch the window shows **real initialization progress** streamed from
the engine — hardware probe, provider discovery, model evaluation, runtime
start, model load, live inference test. If nothing usable is installed, LOKI
says so, keeps memory/diagnostics/tools working, and offers a download whose
size, source and storage are shown *before* anything is fetched.

### Requirements

| | |
|---|---|
| Python (source install) | 3.9+ — the engine and CLI are standard library only |
| Desktop window | PySide6 (`pip install "loki-ai[desktop]"`); the Windows installer bundles it |
| OS | Windows 10/11, Linux, macOS |
| AI runtime (optional) | Ollama, LM Studio, llama.cpp, LocalAI, KoboldCpp, Jan, or any OpenAI-compatible endpoint |
| Cloud (optional, off by default) | OpenAI / Groq / Together / OpenRouter with explicit consent |

Model weights are never bundled. LOKI only downloads a model after you confirm
the download in the app (size, source, destination, storage) or with
`loki models download <id> --yes`.

---

## What it does

* **Universal provider abstraction** — one adapter interface (`discover`,
  `health`, `load`, `generate`, `stream`, `embed`, `start/stop`) implemented for
  Ollama, LM Studio (native + OpenAI APIs), llama.cpp (`llama-server` + GGUF
  files on disk), LocalAI, KoboldCpp, Jan, generic OpenAI-compatible endpoints
  and opt-in hosted APIs.
* **Real discovery** — PATH lookups, known install/data directories, running
  processes, listening ports, HTTP APIs and environment variables
  (`OLLAMA_HOST`, `LMSTUDIO_HOME`, `LOKI_*`). Evidence is recorded per provider.
* **Normalised model registry** — one entry per set of weights, merged across
  providers, enriched with family, parameter count, quantisation, context
  window, tool/vision/embedding support and estimated memory.
* **Hardware-aware selection** — CPU/RAM/GPU detection, an inference budget with
  a safety margin, fit/speed/quality scoring and three profiles
  (`lightweight`, `balanced` *(default)*, `performance`).
* **Supervised runtime management** — bounded retries, no duplicate processes,
  PID-reuse protection (never kills a process it did not start), persistent
  `run/processes.json`, graceful shutdown of everything it started.
* **Model lifecycle state machine** — `DISCOVERING → VALIDATING → RUNTIME_STARTING
  → RUNTIME_READY → MODEL_LOADING → MODEL_READY → INFERENCE_TESTING → ACTIVE`,
  plus `ERROR`/`UNAVAILABLE`/`STOPPING`. Every transition is logged and streamed
  to the UI.
* **Verified inference** — a model is only reported `ACTIVE` after a real
  completion returns text. Failures fall through to the next candidate and are
  reported with the actual error.
* **Internal services** — SQLite (WAL + FTS5) → audit (hash-chained) → Guardian →
  notifications → memory → conversations → tools → REA → assistant → WebSocket →
  phone bridge → HTTP interface, started in dependency order with failure
  isolation.
* **Self-diagnostics** — 15 real checks (app, hardware, providers, runtime,
  model, inference, database, memory, Guardian, audit, REA, background,
  communication, UI) producing `OPERATIONAL` / `DEGRADED` / `OFFLINE`.
* **AI SYSTEM settings UI** — providers, models, active model, runtime and model
  status, hardware, resources, manual model selection, model switching, refresh,
  cloud consent.
* **Guardian security** — sandboxed filesystem policy, approval tickets for
  side-effecting tools, cloud blocked unless explicitly enabled.
* **Native desktop shell** — PySide6 window with Chat, AI System, Memory,
  Diagnostics, Activity and Settings panels, a tray menu (Open LOKI, Status,
  Restart AI, Diagnostics, Exit), geometry persistence, configurable
  minimize-to-tray, and a startup screen fed by the engine's real boot steps.
* **Separate engine process** — `python -m loki engine` owns providers, models
  and services; the window and the CLI are thin clients. One engine per user,
  enforced with a lock, an endpoint file (0600) and a per-run bearer token.
* **Consent-gated model downloads** — plan → explicit confirmation → real byte
  progress → SHA-256 verification → registration → load → live inference →
  ACTIVE, with cancellation, retry and cleanup; untrusted hosts are refused.
* **Terminal integration** — `loki start/stop/restart/status/models/providers/
  diagnostics/doctor/chat/config/version/uninstall`, installed on PATH with
  permission, with an explicit refresh instruction for open shells.

---

## Using it

### The desktop window

Launch **LOKI** from the Start Menu (Windows), the desktop shortcut, or run
`loki` / `loki desktop`. The window talks to the engine over the protected
loopback API — it contains no business logic of its own.

| Panel | What's there |
|---|---|
| **Chat** | Streaming conversation with the active model, tool use, approvals |
| **AI SYSTEM** | Providers & models, active model + lifecycle, hardware, live resources, start/stop/discover, model switch, profile, cloud consent, model downloads |
| **Memory** | Long-term memory (search, add, forget, stats) |
| **Diagnostics** | Live initialization report, re-run checks, step-by-step startup trace |
| **Activity** | Audit trail, notifications, REA runs, processes, events |
| **Settings** | Minimize-to-tray, operating profile, cloud consent, engine restart/stop, data folder |

Tray menu: **Open LOKI · Status · Restart AI · Diagnostics · Exit**. Closing the
window keeps LOKI in the tray unless you turn that off in Settings.

### The browser interface (optional)

`loki run` also serves the original web UI at <http://127.0.0.1:8765>. It is a
second front end over the same engine; nothing in the desktop app depends on it.

| View | What's there |

### Command line

The CLI works with or without the desktop window open — both talk to the same
engine.

```bash
loki                          # open the desktop application
loki start                    # start the engine in the background
loki status                   # engine, model, resources, services, guardian
loki stop | loki restart      # graceful shutdown / restart
loki discover [--json]        # probe providers and models
loki models                   # list models
loki models installed         # what is on this machine
loki models active            # what LOKI is actually using
loki models select ollama::llama3.2:3b
loki models download --list   # models that fit this computer
loki models download llama3.2-1b --yes
loki providers [--json]       # provider state and endpoints
loki diagnostics [--json] [--skip-inference]
loki doctor                   # installation check (no services started)
loki chat                     # terminal chat with the active model
loki config [--set key=value]
loki path [--add]             # show / add the CLI directory to PATH
loki version
loki uninstall [--remove-data]  # keeps your data unless you ask
```

Exit codes: `0` ok · `1` error · `2` usage/refused · `3` engine not running ·
`4` desktop needs Qt · `5` not ready yet. Full reference:
[docs/CLI.md](docs/CLI.md).

---

## Where things live

| Path | Contents |
|---|---|
| `$LOKI_HOME/config/loki.json` | configuration (migrated automatically) |
| `$LOKI_HOME/data/loki.db` | conversations, memory, audit, notifications, runtime events |
| `$LOKI_HOME/logs/loki.log`, `logs/audit.log`, `logs/runtimes/*.log` | logs |
| `$LOKI_HOME/run/processes.json` | supervised runtime processes (0600) |

| `$LOKI_HOME/run/endpoint.json` | loopback port + per-run access token (0600) |
| `$LOKI_HOME/config/desktop.json` | window geometry, tray preference (0600) |
| `$LOKI_HOME/data/models/` | weights LOKI downloaded itself |

Default `LOKI_HOME`:

* Windows: `%LOCALAPPDATA%\LOKI`
* Linux: `~/.local/share/loki` (respects `XDG_DATA_HOME`)
* macOS: `~/Library/Application Support/LOKI`
* Override with `LOKI_HOME=/path` or `loki --home /path ...`

---

## Install / uninstall

### Windows installer (`LOKI-Setup.exe`)

Built with PyInstaller + Inno Setup; per-user, no admin prompt:

* installs `LOKI.exe` (window) and `loki.exe` (CLI) into
  `%LOCALAPPDATA%\Programs\LOKI`
* adds a Start Menu shortcut (desktop shortcut optional)
* adds the CLI directory to **your** PATH — optional, announced on the finish
  page, with a refresh command for terminals that were already open
* registers an uninstaller that stops the engine, removes the PATH entry and
  **keeps your data** unless you explicitly say otherwise
* never ships model weights

Build it with `pwsh -File packaging\windows\build.ps1` (see
[docs/WINDOWS.md](docs/WINDOWS.md)).

### Script installers (Linux / macOS / source checkouts)

```bash
./installer/install.sh          # Linux & macOS
powershell -File installer\install.ps1   # Windows (source checkout)
```

The installer verifies Python, installs LOKI (or wires up a launcher for this
checkout when pip is unavailable), runs `loki doctor` and prints the launch
command. It never downloads models or touches your existing AI runtimes.

```bash
./installer/uninstall.sh            # removes LOKI, keeps your data
./installer/uninstall.sh --purge-data   # removes LOKI and your data (explicit)
```

See [docs/INSTALL.md](docs/INSTALL.md) for details.

---

## Tests

```bash
python3 -m unittest discover -s tests -t .     # 305 tests, ~55 s, no network
```

The suite runs the real code against faithful fake provider APIs (Ollama, LM
Studio/OpenAI, llama.cpp), spawns a **real engine process** and talks to it over
real HTTP with the real token/origin rules, speaks real WebSocket/SSE, downloads
real bytes over sockets (checksum, size cap, cancellation), drives the Qt window
on the `offscreen` platform, and asserts honest failure behaviour. Nothing is
mocked at the Python level outside of test-only fake servers and the download
tests' TLS stand-in (documented in `tests/test_downloads.py`).

See [docs/TESTING.md](docs/TESTING.md).

---

## Documentation

* [Architecture](docs/ARCHITECTURE.md) — layers, startup pipeline, lifecycle, the engine/desktop split, security model
* [Windows](docs/WINDOWS.md) — installer, desktop app, PATH integration, uninstall, troubleshooting
* [CLI reference](docs/CLI.md) — every command, exit code and example
* [Installation](docs/INSTALL.md) — installers, package builds, uninstall
* [Providers](docs/PROVIDERS.md) — capabilities and exact per-provider behaviour
* [Testing](docs/TESTING.md) — how the suite works and how to extend it

## Limitations (honest list)

* Discovery, compatibility and throughput numbers are **engineering estimates**
  from measured hardware + model metadata, not benchmarks.
* Starting an inference runtime requires that runtime to be **already installed**;
  LOKI never installs runtime binaries. Model *weights* are only fetched from the
  built-in catalogue, over HTTPS, from an allow-listed host, after an explicit
  confirmation — and the `ollama-pull` strategy still needs the Ollama binary.
* `llama-server` is managed as a single supervised process: switching models
  restarts the server (that is how llama.cpp works).
* LM Studio server control needs the `lms` CLI; without it LOKI can only use an
  already-running server.
* Hosted providers implement the OpenAI-compatible wire format only; Anthropic's
  native Messages API is not supported by this build and is reported as such.
* The phone/WebSocket bridge exposes a pairing-code flow on the loopback
  interface; it is not a hardened internet-facing service.
* Windows behaviours (process-tree termination, GPU probes, tray, Start Menu
  shortcuts, registry PATH, `LOKI-Setup.exe`) are implemented and covered by the
  Windows CI workflow (`.github/workflows/windows.yml`), which performs a silent
  install, a PATH smoke test and a silent uninstall on `windows-latest`. The
  development environment for this build was Linux: the Windows artefacts were
  **not** executed there. See [docs/WINDOWS.md](docs/WINDOWS.md).
