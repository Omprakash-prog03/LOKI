# LOKI on Windows

LOKI is a native Windows desktop application: a PySide6 window (`LOKI.exe`)
talking to a separate LOKI engine process over a protected loopback channel, plus
a terminal client (`loki.exe`) that works in PowerShell, CMD and Windows
Terminal. The browser interface still exists but is optional.

> **Verification status.** The Linux development environment that produced this
> build could not execute any Windows-only step. The Windows artefacts are
> covered by `.github/workflows/windows.yml`, which builds and then *actually
> installs* `LOKI-Setup.exe` on `windows-latest`: silent install, PATH smoke test
> through the installed `loki` command, silent uninstall, and a check that user
> data survived. Until that workflow has run, treat the Windows-specific items in
> [What is verified where](#what-is-verified-where) as *implemented but not yet
> exercised in this build*.

---

## Install

1. Download `LOKI-Setup.exe` (built from this repository, see
   [Building](#building-the-installer)).
2. Run it. It is a **per-user** install — no administrator prompt, no
   machine-wide changes.
3. The wizard lets you choose:
   * **Add the LOKI commands to my PATH** (checked by default). This adds
     `%LOCALAPPDATA%\Programs\LOKI` to **your** PATH (`HKCU\Environment`), not the
     system PATH.
   * **Create a desktop shortcut** (unchecked by default).
4. Finish, then start **LOKI** from the Start Menu.

### What gets installed

| Path | Contents |
|---|---|
| `%LOCALAPPDATA%\Programs\LOKI\LOKI.exe` | native desktop window (no console) |
| `%LOCALAPPDATA%\Programs\LOKI\loki.exe` | terminal client (this is what PATH points at) |
| `%LOCALAPPDATA%\Programs\LOKI\_internal\` | bundled Python, Qt, LOKI package |
| `%LOCALAPPDATA%\Programs\LOKI\docs\` | `CLI.md`, `WINDOWS.md` (offline reference) |
| `%APPDATA%\Microsoft\Windows\Start Menu\Programs\LOKI\` | Start Menu shortcuts |
| `%LOCALAPPDATA%\LOKI\` | **your data** (created on first run) |

No model weights are installed by the installer. LOKI downloads a model only
after you confirm the size and the source in the app.

### PATH and terminals that were already open

The installer broadcasts the environment change, so **new** terminals see `loki`
immediately. A terminal that was already open keeps its old PATH. Refresh it
once:

```powershell
# PowerShell
$env:Path = [Environment]::GetEnvironmentVariable("Path","User") + ";" + `
            [Environment]::GetEnvironmentVariable("Path","Machine")
```

```bat
:: CMD
set PATH=%LOCALAPPDATA%\Programs\LOKI;%PATH%
```

The same instruction is printed on the installer's finish page and by
`loki path`.

---

## The application

* **Window** — resizable, remembers its size/position, minimum size enforced,
  dark theme, LOKI icon in the title bar and taskbar.
* **Panels** — Chat, AI System, Memory, Diagnostics, Activity, Settings.
* **Startup screen** — shows the engine's *real* initialization steps
  (hardware → discovery → models → compatibility → runtime → model → inference →
  services → diagnostics) with the engine's own statuses. There is no animation
  and no invented progress; a failed step is shown as failed with the engine's
  error text.
* **Tray** — closing the window keeps LOKI running in the notification area
  (configurable in Settings). The tray menu offers **Open LOKI · Status ·
  Restart AI · Diagnostics · Exit**. *Exit* (or `loki stop`) shuts the engine
  down.
* **No model?** AI SYSTEM says so plainly, lists models that fit this machine
  (with size, source and provider) and starts a download only after you confirm.

The window never runs inference itself and holds no business logic: everything
goes through the engine's API, exactly like the CLI.

These are screenshots of the real window, rendered by the test harness on a
machine with no AI model installed (Qt `offscreen` platform, so the native title
bar and tray icon are not part of the capture):

| | |
|---|---|
| ![Chat panel](screenshots/chat.png) | ![AI System panel](screenshots/ai-system.png) |
| Chat, with an honest "no model" state | AI System: providers, models, hardware, live resources, downloads |
| ![Startup screen](screenshots/startup.png) | ![Diagnostics](screenshots/diagnostics.png) |
| Real initialization steps from the engine | The engine's diagnostics report |

---

## Terminal workflow

```powershell
loki                    # desktop app
loki start              # engine only, background
loki status             # what is running, what model, memory, services
loki models download --list
loki models download llama3.2-1b --yes
loki chat
loki stop
```

Full reference: [CLI.md](CLI.md).

---

## Data, logs and privacy

| Path | Contents |
|---|---|
| `%LOCALAPPDATA%\LOKI\config\loki.json` | configuration |
| `%LOCALAPPDATA%\LOKI\config\desktop.json` | window geometry, tray preference |
| `%LOCALAPPDATA%\LOKI\data\loki.db` | conversations, memory, audit chain, notifications |
| `%LOCALAPPDATA%\LOKI\data\models\` | weights LOKI downloaded |
| `%LOCALAPPDATA%\LOKI\logs\` | `loki.log`, `engine.log`, `audit.log`, runtime logs |
| `%LOCALAPPDATA%\LOKI\run\endpoint.json` | loopback port + per-run token (0600 / ACL-restricted) |

* The engine binds `127.0.0.1` only; it is never exposed on the LAN.
* Every API call needs the per-run token from `endpoint.json`; foreign origins are
  rejected (401/403), and only `/api/health` and `/api/boot` are public.
* The token is passed to the engine through the environment, never on the command
  line, so it does not appear in Task Manager or the process list.
* API keys are never written to logs.

---

## Uninstall

*Settings → Apps → LOKI → Uninstall* (or `%LOCALAPPDATA%\Programs\LOKI\unins000.exe`).

The uninstaller:

1. stops a running engine (`loki stop`, graceful);
2. removes the PATH entry it added (HKCU only) and notifies Explorer;
3. removes the Start Menu (and desktop) shortcuts and the program files;
4. asks whether to keep your data — **Yes is the default**. Choosing *No* asks a
   second time before deleting `%LOCALAPPDATA%\LOKI`.

`loki uninstall --yes` keeps data; `loki uninstall --yes --remove-data` deletes
it.

---

## Building the installer

Prerequisites on Windows:

* Python 3.9+ (3.11 recommended) with `pip`
* [Inno Setup 6](https://jrsoftware.org/isdl.php) (`winget install JRSoftware.InnoSetup`)
* optional: `pwsh` for the build script

```powershell
pwsh -File packaging\windows\build.ps1
```

The script:

1. creates `.venv-build` and installs `PySide6-Essentials` + `PyInstaller`;
2. runs the **whole** test suite and refuses to package a broken tree;
3. builds `dist\LOKI\LOKI.exe` and `dist\LOKI\loki.exe` from
   `packaging\windows\loki.spec` (one-folder: the engine re-launches itself from
   the same tree);
4. smoke-tests the frozen executables (`version`, `doctor`, `start`, `status`,
   `stop`) in a throw-away `LOKI_HOME`;
5. compiles `dist\installer\LOKI-Setup.exe` with Inno Setup.

Options: `-SkipTests`, `-NoInstaller`, `-Python <interpreter>`.

### Verifying an installer by hand

```powershell
# silent install (per-user, adds PATH)
dist\installer\LOKI-Setup.exe /VERYSILENT /SUPPRESSMSGBOXES /NORESTART /TASKS=modifypath

# new terminal
loki version
loki doctor
loki start ; loki status ; loki stop

# silent uninstall
& "$env:LOCALAPPDATA\Programs\LOKI\unins000.exe" /VERYSILENT /SUPPRESSMSGBOXES /NORESTART
# %LOCALAPPDATA%\LOKI must still exist afterwards (data kept by default)
```

---

## Troubleshooting

| Symptom | What to do |
|---|---|
| `loki` is not recognised in an old terminal | the PATH refresh command above, or open a new terminal |
| Window does not open, no error | run `loki.exe status`; check `%LOCALAPPDATA%\LOKI\logs\loki.log` |
| "LOKI already running" | `loki status`, then `loki restart`; never start a second engine |
| `desktop needs Qt` (exit 4) | you are running a source checkout without PySide6: `pip install "loki-ai[desktop]"`, or use the installed build |
| Model download refused | the host is not on the allow-list, the file had no published checksum, or `downloads.enabled` is false |
| No model becomes active | `loki diagnostics`; the engine names the real reason (nothing installed, too large for RAM/VRAM, runtime missing) |
| Antivirus blocks the installer | unsigned PyInstaller builds are sometimes flagged; the source is in this repository and the workflow builds from it |

---

## What is verified where

| Area | Executed in this build's environment (Linux) | Executed on Windows |
|---|---|---|
| Engine, IPC, tokens, origins, downloads, controller logic | yes (real engine process, real HTTP) | via CI (`windows.yml`) |
| Qt window construction and all six panels | yes (`QT_QPA_PLATFORM=offscreen`) | via CI |
| Native title bar, taskbar, tray icon, Start Menu, DPI | **no** | manual + CI shortcut check |
| `LOKI-Setup.exe` compile + silent install/uninstall | **no** (Inno Setup is Windows-only) | CI |
| Registry PATH add/remove | **no** | CI |
| Frozen `LOKI.exe` / `loki.exe` | **no** (PyInstaller Windows output) | CI |
