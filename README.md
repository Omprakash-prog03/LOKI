# LOKI

**Universal AI discovery, automatic model initialization, runtime management and
startup architecture — in one local, dependency-free Python application.**

LOKI finds the AI runtimes and models already on your computer, checks what your
hardware can actually run, loads the best model, verifies it with a real
inference request, starts its internal services and hands you a working local
assistant in a browser. No model weights are downloaded, no cloud call is made,
and nothing is installed behind your back.

```text
┌──────────────────────────────────────────────────────────────────────┐
│  hardware → discovery → models → selection → runtime → model load    │
│           → real inference test → services → diagnostics → UI        │
└──────────────────────────────────────────────────────────────────────┘
```

---

## Quick start

```bash
# from a checkout (nothing to install, standard library only)
./bin/loki                 # starts LOKI and opens http://127.0.0.1:8765

# or with Python directly
python3 -m loki run
```

Windows: `bin\loki.cmd`, or `python -m loki run`.

First launch shows a live progress screen while LOKI scans providers, evaluates
compatibility against your CPU/RAM/GPU and loads a model. If you have no engine
installed, LOKI still boots (degraded), keeps memory/diagnostics/tools working
and shows exactly what to install — it never pretends a model is running.

### Requirements

| | |
|---|---|
| Python | 3.9+ (standard library only — no pip packages required) |
| OS | Linux, macOS, Windows |
| AI runtime (optional) | Ollama, LM Studio, llama.cpp, LocalAI, KoboldCpp, Jan, or any OpenAI-compatible endpoint |
| Cloud (optional, off by default) | OpenAI / Groq / Together / OpenRouter with explicit consent |

LOKI never bundles, downloads or silently installs model weights or runtimes.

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

---

## Using it

Open the URL printed in the terminal (default <http://127.0.0.1:8765>).

| View | What's there |
|---|---|
| **Chat** | Streaming conversation with the active model, tool use, approvals |
| **AI SYSTEM** | Providers & models, active model + lifecycle, hardware, memory budget, start/stop/discover, model switch, profile, cloud consent |
| **Memory** | Long-term memory (search, add, forget, stats) |
| **Diagnostics** | Live initialization report, re-run checks, step-by-step startup trace |
| **Activity** | Audit trail, notifications, REA runs, processes, events |

### Command line

```bash
loki                      # start (same as `loki run`)
loki run --no-browser     # start without opening a browser
loki run --no-interface   # headless: services + model only
loki run --port 9000 --host 0.0.0.0
loki discover [--json]    # probe providers and models
loki models [--json]      # list models + selection preview per profile
loki select ollama::llama3.2:3b
loki chat                 # terminal chat with the active model
loki diagnostics [--json] [--skip-inference]
loki doctor               # installation check (no services started)
loki config [--set key=value]
loki version
```

---

## Where things live

| Path | Contents |
|---|---|
| `$LOKI_HOME/config/loki.json` | configuration (migrated automatically) |
| `$LOKI_HOME/data/loki.db` | conversations, memory, audit, notifications, runtime events |
| `$LOKI_HOME/logs/loki.log`, `logs/audit.log`, `logs/runtimes/*.log` | logs |
| `$LOKI_HOME/run/processes.json` | supervised runtime processes (0600) |

Default `LOKI_HOME`:

* Linux/macOS: `~/.loki` (respects `XDG_DATA_HOME`)
* Windows: `%LOCALAPPDATA%\LOKI`
* Override with `LOKI_HOME=/path` or `loki --home /path ...`

---

## Install / uninstall

```bash
./installer/install.sh          # Linux & macOS
powershell -File installer\install.ps1   # Windows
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
python3 -m unittest discover -s tests -t .     # 178 tests, ~35 s, no network
```

The suite runs the real code against faithful fake provider APIs (Ollama, LM
Studio/OpenAI, llama.cpp), spawns real supervised processes, speaks real
WebSocket/SSE, and asserts honest failure behaviour. Nothing is mocked at the
Python level outside of test-only fake servers.

See [docs/TESTING.md](docs/TESTING.md).

---

## Documentation

* [Architecture](docs/ARCHITECTURE.md) — layers, startup pipeline, lifecycle, security model
* [Installation](docs/INSTALL.md) — installers, package builds, uninstall
* [Providers](docs/PROVIDERS.md) — capabilities and exact per-provider behaviour
* [Testing](docs/TESTING.md) — how the suite works and how to extend it

## Limitations (honest list)

* Discovery, compatibility and throughput numbers are **engineering estimates**
  from measured hardware + model metadata, not benchmarks.
* Starting an inference runtime requires that runtime to be **already installed**;
  LOKI never installs binaries or downloads weights.
* `llama-server` is managed as a single supervised process: switching models
  restarts the server (that is how llama.cpp works).
* LM Studio server control needs the `lms` CLI; without it LOKI can only use an
  already-running server.
* Hosted providers implement the OpenAI-compatible wire format only; Anthropic's
  native Messages API is not supported by this build and is reported as such.
* The phone/WebSocket bridge exposes a pairing-code flow on the loopback
  interface; it is not a hardened internet-facing service.
* Windows behaviours (process-tree termination, GPU probes) are implemented via
  documented commands but this build was validated end-to-end on Linux.
