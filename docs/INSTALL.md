# Installing LOKI

LOKI is a desktop application with a headless engine. The engine and CLI are a
single Python package with no third-party dependencies; the native window needs
PySide6 (bundled by the Windows installer). Every install method leaves your
existing AI runtimes and models exactly where they are.

| You want | Use |
|---|---|
| The Windows desktop app | [section 0](#0-windows-installer-loki-setupexe) — `LOKI-Setup.exe` |
| To try it without installing | [section 1](#1-run-from-a-checkout-no-installation) |
| A normal Linux/macOS install | [section 2](#2-installer-script-recommended-for-end-users) |
| A wheel / package | [section 3](#3-build-a-package--wheel-for-distribution) |

---

## 0. Windows installer (`LOKI-Setup.exe`)

```powershell
LOKI-Setup.exe
```

Per-user install into `%LOCALAPPDATA%\Programs\LOKI`, Start Menu shortcut,
optional desktop shortcut, optional PATH entry for the CLI, uninstaller that
keeps your data by default. Build it yourself with
`pwsh -File packaging\windows\build.ps1`.

Full details, including how to refresh PATH in an already-open terminal:
[docs/WINDOWS.md](WINDOWS.md).

---

## 1. Run from a checkout (no installation)

```bash
./bin/loki            # Linux/macOS — opens the desktop window
bin\loki.cmd          # Windows
```

The launcher finds a Python 3.9+ interpreter, adds the checkout to
`PYTHONPATH` and runs `python -m loki`. Nothing is written outside
`$LOKI_HOME`. Use this if you just want to try LOKI or you are developing it.

The window needs Qt:

```bash
pip install -e ".[desktop]"    # PySide6
```

Without it, `loki` prints the install command and the alternatives
(`loki start`, `loki chat`, `loki status`, `loki run`) keep working.

---

## 2. Installer script (recommended for end users)

### Linux / macOS

```bash
./installer/install.sh
```

What it does:

1. verifies a Python 3.9+ interpreter exists (`python3`, `python`, `py`);
2. creates a virtual environment at `~/.local/share/loki/venv` and installs the
   package there with pip (`pip install .`), or — when pip is unavailable —
   installs a small launcher that runs the checkout directly;
3. creates `~/.local/bin/loki` (and adds it to `PATH` guidance if needed);
4. runs `loki doctor` so problems are visible immediately;
5. prints how to launch LOKI.

Options:

| Flag | Meaning |
|---|---|
| `--prefix DIR` | install under `DIR` instead of `~/.local` |
| `--no-venv` | install into the current interpreter with `--user` |
| `--no-doctor` | skip the post-install check |
| `--no-path` | do not modify shell profiles (prints the PATH line instead) |

### Windows

```powershell
powershell -ExecutionPolicy Bypass -File installer\install.ps1
```

Creates `%LOCALAPPDATA%\LOKI\venv`, a `loki.cmd` shim in
`%LOCALAPPDATA%\LOKI\bin`, adds that directory to your user `PATH`, and runs
`loki doctor`. Options mirror the shell installer (`-NoVenv`, `-NoDoctor`,
`-NoPath`, `-Prefix`).

Both installers are safe to re-run: they upgrade in place and never delete
`$LOKI_HOME`.

---

## 3. Build a package / wheel (for distribution)

```bash
python3 -m pip install --upgrade build
python3 -m build                       # dist/loki_ai-2.0.0-py3-none-any.whl + sdist
python3 -m pip install dist/loki_ai-2.0.0-py3-none-any.whl
loki run
```

Without `build`, the equivalent setuptools path works too:

```bash
python3 -m pip install .
python3 -m pip wheel . -w dist --no-deps
```

The wheel contains the code, the launcher entry point (`loki`) and the web
assets (`loki/web/static/*`). It contains **no** models, binaries or user data.

A self-contained folder distribution can be produced with:

```bash
python3 -m zipapp loki -m "loki.__main__:main" -p "/usr/bin/env python3" -o loki.pyz
python3 loki.pyz run --no-browser      # runs anywhere Python 3.9+ exists
```

(For `zipapp`, run it from a directory that contains the `loki` package, and
keep the `loki/web/static` assets — they are read from the archive's location
only when extracted, so prefer the wheel/sdist for real deployments.)

---

## First run

1. Start LOKI (`loki`, `./bin/loki`, or the Start-menu/desktop shortcut the
   installer offers).
2. The browser opens at <http://127.0.0.1:8765>. The boot screen streams real
   progress: hardware → discovery → models → compatibility → runtime → model →
   inference → services → diagnostics.
3. If no inference engine is found you get a degraded but fully usable app with
   precise guidance, e.g.:

   ```
   No AI inference engine is running or installed on this computer.
   • Install Ollama: https://ollama.com/download
   • Then pull a model that fits ~2.2 GB: ollama pull llama3.2:1b
   ```

4. Open **AI SYSTEM** to see providers, models, hardware and resources, change
   the operating profile, start/stop a runtime, or switch models manually.

Nothing is downloaded automatically: pulling models is always your explicit
action.

---

## Uninstalling

```bash
./installer/uninstall.sh              # Linux/macOS — keeps your data
./installer/uninstall.sh --purge-data # also deletes $LOKI_HOME (asks first)
```

```powershell
powershell -ExecutionPolicy Bypass -File installer\uninstall.ps1
powershell -ExecutionPolicy Bypass -File installer\uninstall.ps1 -PurgeData
```

By default **your data is kept** (conversations, memory, audit log, config) so a
reinstall picks up where you left off. Deleting data requires the explicit
`--purge-data`/`-PurgeData` flag and a typed confirmation. LOKI never deletes
models or runtimes it did not create; if LOKI started a runtime it is shut down
before removal.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| `LOKI needs Python 3.9 or newer` | install Python from python.org (or your package manager) |
| Browser does not open | open the printed URL manually; use `--no-browser` and copy the address |
| Port already in use | `loki run --port 8800` (LOKI reports the port it actually bound) |
| "no models discovered" | install a runtime and pull a model that fits your RAM (see below) |
| Model rejected for memory | choose `lightweight`, pick a smaller quantisation, or close other apps |
| Cloud providers greyed out | AI SYSTEM → Cloud inference → allow (requires an API key for the provider) |
| Diagnostics says DEGRADED | open **Diagnostics**; each failing check names the cause |

Size guidance (rough, CPU inference):

| RAM | Comfortable model sizes |
|---|---|
| 4 GB | 0.5B–1.5B (Q4) |
| 8 GB | 1B–4B (Q4) |
| 16 GB | 3B–8B (Q4), 14B (Q4) with patience |
| 32 GB+ | 7B–14B (Q4/Q5), GPU strongly recommended above this |

`loki models` prints the actual selection preview for your machine and each
profile.
