# LOKI CLI reference

The `loki` command is a thin client over the LOKI engine. It works from any
terminal (PowerShell, CMD, Windows Terminal, bash, zsh) and it works whether or
not the desktop window is open — both talk to the same engine through the
protected loopback API.

```
loki [command] [options]
```

Running `loki` with no arguments opens the desktop application.

---

## Exit codes

| Code | Meaning |
|---|---|
| `0` | Success |
| `1` | Error (see the message on stderr) |
| `2` | Usage error, or a destructive action refused without confirmation |
| `3` | The engine is not running |
| `4` | The desktop needs Qt (install `PySide6`) |
| `5` | The engine is up but not ready yet (still initializing) |
| `130` | Interrupted (Ctrl+C) |

---

## Lifecycle

### `loki start`

Starts the engine as a detached background process and waits for it to answer.
Idempotent: if an engine is already running it is reused and reported.

| Option | Meaning |
|---|---|
| `--port N` | Bind a specific port (default: a free port is chosen) |
| `--wait S` | Seconds to wait for readiness (default 90) |
| `--ui` | Open the desktop window instead of starting a background engine |
| `--json` | Print the endpoint as JSON |

```powershell
loki start
loki status
```

### `loki stop`

Asks the engine to shut down gracefully (HTTP shutdown, then a targeted
`SIGTERM` to the engine's own pid if it does not exit). Never touches a process
LOKI did not start. Stopping an engine that is not running is not an error.

### `loki restart`

`stop` + `start`, waiting for the new engine. Used by the installer before files
are replaced and by *Settings → Restart engine*.

### `loki status`

Prints pid, address (always loopback), home, mode, uptime, system status,
operating profile, active model, lifecycle state, memory/VRAM, service count and
Guardian state. Exits `3` when the engine is not running.

```powershell
loki status
loki status --json      # the raw engine payload {engine, status}
```

### `loki engine`

Runs the engine in the foreground (used by the desktop app's supervisor and by
`loki start`). Exits `3` when another engine already holds the lock — that is how
duplicate engines are prevented.

---

## Discovery and models

### `loki discover [--json]`

Probes providers and models in-process (no engine required) and prints what was
found, with the reason for every provider that could not be used.

### `loki models`

Lists every known model with provider, parameters, quantisation, estimated
memory and state. With no engine running it falls back to a local probe and says
so.

| Sub-command | Meaning |
|---|---|
| `loki models` | All models + selection preview |
| `loki models installed` | Only weights present on this computer |
| `loki models active` | The model LOKI is actually using, plus its verification result |
| `loki models select KEY` | Load `provider::model` and wait for the inference test |
| `loki models download --list` | Models that fit this machine's inference budget |
| `loki models download ID --yes` | Download, verify, register and activate |

`models select` never silently switches: if the requested model fails, the
previously active model is left untouched and the reason is printed.

### `loki models download`

```powershell
loki models download --list
loki models download llama3.2-1b            # asks for confirmation
loki models download llama3.2-1b --yes      # non-interactive
loki models download llama3.2-1b --yes --no-activate
```

The command prints the plan **first** (provider, source, size, destination,
licence, warnings). Without `--yes` it asks; if stdin is not a terminal it
refuses (exit `2`) instead of downloading anything. Progress is real byte
counts. On completion the file is verified (SHA-256 or the provider's own
digest), then LOKI re-discovers the model, loads it and runs the inference test
before reporting it active.

### `loki providers [--json]`

Provider state (`running` / `stopped` / `missing` / `disabled`), model counts and
endpoints, with the reason for anything unavailable.

---

## Diagnostics

### `loki diagnostics [--json] [--skip-inference]`

Runs the 15-check initialization report in-process and prints
`OPERATIONAL` / `DEGRADED` / `OFFLINE`.

### `loki doctor`

Checks the installation without starting any service: Python, paths, database
integrity, FTS5, providers, models, selection preview. Exit `0` when the core
checks pass (advisories such as "no models yet" do not fail the command).

### `loki chat`

Interactive streaming chat with the active model. `/status` prints the active
model, `/exit` leaves. Piped stdin exits with a message instead of hanging.

---

## Configuration and maintenance

### `loki config [--set KEY=VALUE ...]`

Prints the configuration as JSON, or writes values (JSON-typed where possible).

```powershell
loki config --set operating_profile=performance
loki config --set downloads.enabled=false
```

### `loki path [--add] [--yes]`

Shows where the CLI lives, whether that directory is on PATH for this shell and
for new shells, and what `loki` resolves to. `--add` appends it to the **user**
PATH (HKCU on Windows — never machine-wide) after confirmation and prints the
refresh command for open terminals.

### `loki uninstall [--yes] [--remove-data] [--dry-run]`

Stops the engine, removes the PATH entry, launcher files and Start Menu
shortcuts. **User data is kept by default**; `--remove-data` deletes
conversations, memories, settings, logs and downloaded models, and it asks first
unless `--yes` is given.

### `loki version`

Prints the version, codename and interpreter.

---

## Legacy / browser interface

### `loki run`

Runs the engine in the foreground **with the browser interface** at
`http://127.0.0.1:8765`, opening a browser unless `--no-browser` is given.
`--no-interface` runs headless. This is the pre-desktop way of using LOKI and is
still fully supported; the desktop app does not depend on it.

```powershell
loki run --no-browser
loki run --no-interface --port 9000
```

---

## Examples

```powershell
# first run on a fresh Windows machine
loki start
loki status
loki models download --list
loki models download llama3.2-1b --yes
loki chat

# scripted health check (exit code is the result)
loki doctor

# CI / automation: JSON everywhere
loki status --json | ConvertFrom-Json
loki models --json
loki providers --json

# clean removal, keeping data
loki stop
loki uninstall --yes
```
