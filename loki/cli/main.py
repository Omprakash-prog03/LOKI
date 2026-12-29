"""LOKI command line interface.

Commands are deliberately simple: a normal user only needs ``loki`` (or the
desktop shortcut).  The other commands exist for diagnostics and automation.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..config import Config
from ..discovery.engine import DiscoveryEngine
from ..hardware.detect import detect_hardware
from ..logging_setup import configure_logging
from ..paths import loki_paths
from ..providers.registry import build_registry
from ..runtime.supervisor import ProcessSupervisor
from ..selection.selector import selection_preview
from ..utils import human_bytes
from ..version import CODENAME, __version__
from .engine_commands import (
    cmd_engine,
    cmd_models_active,
    cmd_models_download,
    cmd_models_installed,
    cmd_models_list,
    cmd_models_select,
    cmd_providers,
    cmd_restart,
    cmd_start,
    cmd_status,
    cmd_stop,
)


def _load_paths(args: argparse.Namespace):
    return loki_paths(getattr(args, "home", None))


def _configure(args: argparse.Namespace):
    paths = _load_paths(args)
    configure_logging(paths, getattr(args, "log_level", None))
    config = Config(paths)
    return paths, config


def _print_header() -> None:
    print(f"LOKI {__version__} · {CODENAME}")


# --------------------------------------------------------------------------- #
# run
# --------------------------------------------------------------------------- #
def cmd_run(args: argparse.Namespace) -> int:
    from ..core.app import LokiApplication

    paths, config = _configure(args)
    _print_header()
    print(f"  home      {paths.root}")
    print(f"  config    {paths.config_file}")
    print(f"  database  {paths.database_file}")

    open_browser = None if not args.no_browser else False
    app = LokiApplication(
        paths=paths,
        config=config,
        host=args.host,
        port=args.port,
        open_browser=open_browser,
    )
    started_early = False
    if not args.no_interface:
        started_early = app.start_early_interface()
        if started_early and app.server is not None:
            print(f"  interface http://{app.server.host}:{app.server.port}")
            if app.open_browser and not args.no_browser:
                try:
                    webbrowser.open(app.server.url("127.0.0.1"))
                except Exception:  # pragma: no cover - headless
                    pass
    else:
        app.enable_interface = False

    print("\nInitialising… (Ctrl+C to stop)\n")
    try:
        result = app.initialize(
            first_run=True if args.first_run else (False if args.no_first_run else None),
            deep=True if args.deep else (False if args.no_deep else None),
            live_inference=not args.skip_inference,
        )
    except Exception as exc:  # noqa: BLE001 - report and exit cleanly
        print(f"Startup failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        app.shutdown()
        return 1

    report = result.get("diagnostics") or {}
    print(report.get("text") or "")
    print(f"\nInterface: http://{app.host}:{app.port}")
    if app.server is not None:
        try:
            if app.open_browser and not args.no_browser:
                webbrowser.open(app.server.url("127.0.0.1"))
        except Exception:  # pragma: no cover
            pass

    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\nStopping LOKI…")
    finally:
        summary = app.shutdown()
        print(f"Stopped. Runtime: {json.dumps(summary.get('runtime', {}))[:200]}")
    return 0 if report.get("system_status") != "OFFLINE" else 2


# --------------------------------------------------------------------------- #
# discovery / models
# --------------------------------------------------------------------------- #
def cmd_discover(args: argparse.Namespace) -> int:
    paths, config = _configure(args)
    configure_logging(paths, "WARNING")
    hardware = detect_hardware(force=True)
    supervisor = ProcessSupervisor(paths)
    providers = build_registry(config, paths, hardware, supervisor)
    engine = DiscoveryEngine(providers, hardware, config)
    report = engine.run(deep=True, use_cache=False)

    if args.json:
        print(json.dumps(report.to_dict(), indent=2, default=str))
        return 0
    _print_header()
    print(
        f"\nHardware: {hardware.os_name} · {hardware.cpu_threads} threads · "
        f"{human_bytes(hardware.total_ram_bytes)} RAM · tier {hardware.tier()}"
    )
    print(f"Acceleration: {', '.join(hardware.acceleration)}")
    print(f"Budget: {human_bytes(hardware.inference_budget_bytes())}\n")
    print(f"{'PROVIDER':<14}{'STATE':<12}{'VERSION':<12}{'MODELS':<8}ENDPOINT")
    print("-" * 84)
    for status in report.statuses:
        if status.metadata.get("disabled"):
            state = "disabled"
        else:
            state = "running" if status.reachable else ("stopped" if status.installed else "missing")
        print(
            f"{status.provider:<14}{state:<12}{(status.version or '-'):<12}"
            f"{len(status.models):<8}{status.endpoint or '-'}"
        )
        if status.error:
            print(f"  ! {status.error}")
        elif status.metadata.get("hint"):
            print(f"  · {status.metadata['hint']}")
    print(f"\n{len(report.registry.models)} model(s) discovered.")
    print(f"Discovery took {report.duration_ms:.0f} ms")
    return 0


def cmd_models(args: argparse.Namespace) -> int:
    paths, config = _configure(args)
    configure_logging(paths, "WARNING")
    hardware = detect_hardware(force=True)
    supervisor = ProcessSupervisor(paths)
    providers = build_registry(config, paths, hardware, supervisor)
    report = DiscoveryEngine(providers, hardware, config).run(deep=True, use_cache=False)
    preview = selection_preview(report.registry, hardware, config, report.statuses)
    if args.json:
        print(json.dumps({"models": [m.to_dict() for m in report.registry.models], "selection": preview}, indent=2, default=str))
        return 0
    _print_header()
    print(f"\nProfile: {config.operating_profile}   models: {len(report.registry.models)}\n")
    print(f"{'PROVIDER':<12}{'MODEL':<38}{'PARAMS':<9}{'QUANT':<10}{'MEMORY':<10}STATE")
    print("-" * 96)
    for model in report.registry.models:
        print(
            f"{model.provider:<12}{(model.name[:36]):<38}{(model.parameter_size or '-'):<9}"
            f"{(model.quantization or '-'):<10}{(human_bytes(model.memory_required_bytes) if model.memory_required_bytes else '-'):<10}"
            f"{model.state}{' (loaded)' if model.loaded else ''}"
        )
    print("\nSelection preview:")
    for profile, data in preview.items():
        marker = "*" if profile == config.operating_profile else " "
        print(f" {marker} {profile:<12} {data['selected'] or '— none —'}")
        if data.get("reason"):
            print(f"   {data['reason']}")
    return 0


# --------------------------------------------------------------------------- #
# select / chat / diagnostics
# --------------------------------------------------------------------------- #
def cmd_select(args: argparse.Namespace) -> int:
    from ..core.app import LokiApplication

    paths, config = _configure(args)
    hardware = detect_hardware(force=True)
    app = LokiApplication(paths=paths, config=config)
    app.enable_interface = False
    supervisor = ProcessSupervisor(paths)
    providers = build_registry(config, paths, hardware, supervisor)
    engine = DiscoveryEngine(providers, hardware, config)
    report = engine.run(deep=True, use_cache=False)
    key = args.key
    match = next((m for m in report.registry.models if m.key == key or m.id == key), None)
    if match is None:
        print(f"Model not found: {key}", file=sys.stderr)
        print("Available models:")
        for model in report.registry.models:
            print(f"  {model.key}")
        return 1
    outcome = app.runtime.initialize(
        discovery=report, preferred=(match.provider, match.id), deep=False
    )
    print(json.dumps(outcome.to_dict(), indent=2, default=str))
    app.shutdown()
    return 0 if outcome.ok else 2


def cmd_chat(args: argparse.Namespace) -> int:
    from ..core.app import LokiApplication

    paths, config = _configure(args)
    app = LokiApplication(paths=paths, config=config)
    app.enable_interface = False
    result = app.initialize(first_run=False, deep=False, live_inference=True)
    if not result.get("model_ready"):
        print(result.get("initialization", {}).get("reason", "No model available."))
        print("Start an inference engine or run `loki discover` to see what LOKI found.")
        app.shutdown()
        return 2
    active = app.runtime.active
    print(f"LOKI chat · {active.model} via {active.provider} · type /exit to quit")
    conversation_id = None
    try:
        while True:
            try:
                message = input("\nyou > ").strip()
            except (EOFError, KeyboardInterrupt):
                break
            except (OSError, RuntimeError):
                # No usable stdin (piped/closed terminal): say so and stop.
                print("\nLOKI chat needs an interactive terminal. Use the web interface instead.")
                break
            if not message:
                continue
            if message in {"/exit", "/quit", "exit", "quit"}:
                break
            if message == "/status":
                print(json.dumps(app.runtime.status().get("active"), indent=2, default=str))
                continue
            response = app.chat(message, conversation_id=conversation_id)
            conversation_id = response["conversation_id"]
            print(f"\nloki > {response['reply']}")
    except KeyboardInterrupt:
        print()
    finally:
        app.shutdown()
    return 0


def cmd_diagnostics(args: argparse.Namespace) -> int:
    from ..core.app import LokiApplication

    paths, config = _configure(args)
    app = LokiApplication(paths=paths, config=config)
    app.enable_interface = False
    result = app.initialize(live_inference=not args.skip_inference)
    diagnostics = result.get("diagnostics") or {}
    if args.json:
        # Machine readable output must be pure JSON on stdout.
        print(json.dumps(diagnostics, indent=2, default=str))
    else:
        print(diagnostics.get("text", ""))
    app.shutdown()
    status = (result.get("diagnostics") or {}).get("system_status")
    return 0 if status in {"OPERATIONAL", "DEGRADED"} else 2


# --------------------------------------------------------------------------- #
# doctor (no services, fast)
# --------------------------------------------------------------------------- #
def cmd_doctor(args: argparse.Namespace) -> int:
    from ..services.database import Database

    paths, config = _configure(args)
    configure_logging(paths, "WARNING")
    print(f"LOKI DOCTOR · {__version__}\n")
    print(f"python          {sys.version.split()[0]}")
    print(f"home            {paths.root}")
    print(f"config          {paths.config_file} ({'present' if paths.config_file.exists() else 'created'})")
    print(f"database        {paths.database_file}")
    print(f"schema version  {config.get('schema_version')}")

    problems: List[str] = []

    hardware = detect_hardware(force=True)
    print(f"\nOS              {hardware.os_name} ({hardware.arch})")
    print(f"CPU             {hardware.cpu_model} · {hardware.cpu_threads} threads")
    print(f"RAM             {human_bytes(hardware.total_ram_bytes)} total · {human_bytes(hardware.available_ram_bytes)} available")
    print(f"GPU             {', '.join(g.name for g in hardware.gpus) or 'none detected'}")
    print(f"Acceleration    {', '.join(hardware.acceleration)}")
    print(f"Inference budget {human_bytes(hardware.inference_budget_bytes())} · tier {hardware.tier()}")

    try:
        database = Database(paths)
        integrity = database.integrity_check()
        print(f"\nDatabase        {integrity.get('integrity')} · FTS5 {'on' if integrity.get('fts5') else 'off'}")
        if not integrity.get("ok"):
            problems.append("database integrity check failed")
        database.close()
    except Exception as exc:  # noqa: BLE001
        print(f"\nDatabase        ERROR {exc}")
        problems.append(f"database: {exc}")

    supervisor = ProcessSupervisor(paths)
    providers = build_registry(config, paths, hardware, supervisor)
    report = DiscoveryEngine(providers, hardware, config).run(deep=True, use_cache=False)
    print("\nProviders")
    for status in report.statuses:
        if status.metadata.get("disabled"):
            state = "disabled"
        else:
            state = "running" if status.reachable else ("stopped" if status.installed else "missing")
        print(f"  {status.provider:<12}{state:<10}{len(status.models)} model(s)   {status.endpoint or ''}")
        if status.error:
            print(f"    ! {status.error}")
    print(f"\nModels          {len(report.registry.models)} discovered, {len(report.registry.usable())} usable")
    advisories: List[str] = []
    if not report.registry.models:
        advisories.append(
            "no models discovered yet — install one (for example `ollama pull llama3.2:3b`)"
        )
    preview = selection_preview(report.registry, hardware, config, report.statuses)
    for profile, data in preview.items():
        print(f"  {profile:<12}{data['selected'] or '— none —'}")

    print("\nResult")
    for advisory in advisories:
        print(f"  ~ {advisory}")
    if problems:
        for problem in problems:
            print(f"  ! {problem}")
        return 1
    print("  All core checks passed.")
    return 0


# --------------------------------------------------------------------------- #
# config / version
# --------------------------------------------------------------------------- #
def cmd_config(args: argparse.Namespace) -> int:
    paths, config = _configure(args)
    if args.set:
        for item in args.set:
            if "=" not in item:
                print(f"Invalid assignment: {item}", file=sys.stderr)
                return 2
            key, value = item.split("=", 1)
            try:
                parsed = json.loads(value)
            except json.JSONDecodeError:
                parsed = value
            config.set(key.strip(), parsed)
            print(f"set {key.strip()} = {parsed!r}")
        return 0
    print(json.dumps(config.snapshot(), indent=2))
    return 0


def cmd_version(_args: argparse.Namespace) -> int:
    import platform

    print(f"LOKI {__version__} ({CODENAME})")
    print(f"python {platform.python_version()} on {platform.platform()}")
    return 0


# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="loki",
        description=(
            "LOKI — local AI discovery, model initialization and self-startup.\n"
            "Run `loki` on its own to open the desktop application."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "exit codes: 0 ok · 1 error · 2 usage · 3 engine not running · "
            "4 desktop needs Qt (install PySide6) · 5 not ready yet"
        ),
    )
    parser.add_argument("--version", action="version", version=f"LOKI {__version__} ({CODENAME})")
    subparsers = parser.add_subparsers(dest="command")

    def add_common(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--home", help="Override the LOKI data directory (default: OS specific)")
        sub.add_argument("--log-level", default=os.environ.get("LOKI_LOG_LEVEL", "INFO"))

    # -- lifecycle ----------------------------------------------------- #
    engine = subparsers.add_parser("engine", help="Run the engine in the foreground (internal)")
    add_common(engine)
    engine.add_argument("--host", default="127.0.0.1")
    engine.add_argument("--port", type=int, default=0)
    engine.add_argument("--no-init", action="store_true", help="Bind the API without initializing a model")
    engine.add_argument("--token", default=None, help="Access token (otherwise LOKI_ENGINE_TOKEN / a fresh one)")
    engine.set_defaults(func=cmd_engine)

    start = subparsers.add_parser("start", help="Start the engine in the background")
    add_common(start)
    start.add_argument("--port", type=int, default=0)
    start.add_argument("--wait", type=float, default=90.0, help="Seconds to wait for readiness")
    start.add_argument("--ui", action="store_true", help="Open the desktop window instead of a background engine")
    start.add_argument("--json", action="store_true")
    start.set_defaults(func=cmd_start)

    stop = subparsers.add_parser("stop", help="Stop the engine")
    add_common(stop)
    stop.set_defaults(func=cmd_stop)

    restart = subparsers.add_parser("restart", help="Restart the engine")
    add_common(restart)
    restart.add_argument("--wait", type=float, default=90.0)
    restart.set_defaults(func=cmd_restart)

    status = subparsers.add_parser("status", help="Show engine status")
    add_common(status)
    status.add_argument("--json", action="store_true")
    status.set_defaults(func=cmd_status)

    desktop = subparsers.add_parser("desktop", help="Open the desktop application")
    add_common(desktop)
    desktop.set_defaults(func=cmd_desktop)

    # -- discovery ----------------------------------------------------- #
    discover = subparsers.add_parser("discover", help="Discover AI runtimes and models")
    add_common(discover)
    discover.add_argument("--json", action="store_true")
    discover.set_defaults(func=cmd_discover)

    models = subparsers.add_parser("models", help="List models, show the active one, download one")
    add_common(models)
    models.add_argument("--json", action="store_true")
    models.set_defaults(func=cmd_models_list, models_command="list")
    model_subs = models.add_subparsers(dest="models_command")

    def add_models_sub(name: str, func, help_text: str) -> argparse.ArgumentParser:
        sub = model_subs.add_parser(name, help=help_text)
        add_common(sub)
        sub.add_argument("--json", action="store_true")
        sub.set_defaults(func=func, models_command=name)
        return sub

    add_models_sub("installed", cmd_models_installed, "Models present on this computer")
    add_models_sub("active", cmd_models_active, "The model LOKI is currently using")
    select_sub = add_models_sub("select", cmd_models_select, "Load a specific model (provider::model)")
    select_sub.add_argument("key")
    download_sub = add_models_sub("download", cmd_models_download, "Download a model after confirmation")
    download_sub.add_argument("model_id", nargs="?", help="Model id from `loki models download --list`")
    download_sub.add_argument("--list", action="store_true", help="Show models that fit this machine")
    download_sub.add_argument("--yes", action="store_true", help="Allow the download without prompting")
    download_sub.add_argument("--no-activate", action="store_true", help="Do not activate after verifying")
    download_sub.add_argument("--timeout", type=float, default=7200.0)

    select = subparsers.add_parser("select", help="Alias for `loki models select`")
    add_common(select)
    select.add_argument("key", help="Model key, e.g. ollama::llama3.2:3b")
    select.set_defaults(func=cmd_select)

    providers = subparsers.add_parser("providers", help="List AI providers and their state")
    add_common(providers)
    providers.add_argument("--json", action="store_true")
    providers.set_defaults(func=cmd_providers)

    # -- diagnostics --------------------------------------------------- #
    chat = subparsers.add_parser("chat", help="Talk to LOKI in the terminal")
    add_common(chat)
    chat.set_defaults(func=cmd_chat)

    diag = subparsers.add_parser("diagnostics", help="Run the startup diagnostics")
    add_common(diag)
    diag.add_argument("--json", action="store_true")
    diag.add_argument("--skip-inference", action="store_true")
    diag.set_defaults(func=cmd_diagnostics)

    doctor = subparsers.add_parser("doctor", help="Check the installation without starting LOKI")
    add_common(doctor)
    doctor.set_defaults(func=cmd_doctor)

    # -- configuration / maintenance ------------------------------------ #
    config_cmd = subparsers.add_parser("config", help="Show or change configuration values")
    add_common(config_cmd)
    config_cmd.add_argument("--set", action="append", metavar="KEY=VALUE")
    config_cmd.set_defaults(func=cmd_config)

    path_cmd = subparsers.add_parser("path", help="Show or add the CLI directory to PATH")
    add_common(path_cmd)
    path_cmd.add_argument("--add", action="store_true", help="Add the launcher directory to the user PATH")
    path_cmd.add_argument("--yes", action="store_true", help="Confirm the PATH change (no prompt)")
    path_cmd.set_defaults(func=cmd_path)

    uninstall = subparsers.add_parser("uninstall", help="Remove LOKI (keeps your data by default)")
    add_common(uninstall)
    uninstall.add_argument("--yes", action="store_true", help="Confirm the uninstall")
    uninstall.add_argument("--remove-data", action="store_true", help="Also delete conversations, settings and models")
    uninstall.add_argument("--dry-run", action="store_true", help="Show what would be removed")
    uninstall.set_defaults(func=cmd_uninstall)

    # -- legacy / browser interface ------------------------------------- #
    run = subparsers.add_parser("run", help="Start the engine in this terminal with the browser interface")
    add_common(run)
    run.add_argument("--host", default=None, help="Bind address (default 127.0.0.1)")
    run.add_argument("--port", type=int, default=None, help="Port (default 8765)")
    run.add_argument("--no-browser", action="store_true", help="Do not open a browser window")
    run.add_argument("--no-interface", action="store_true", help="Run headless (no web interface)")
    run.add_argument("--first-run", action="store_true", help="Force the full first-launch sequence")
    run.add_argument("--no-first-run", action="store_true", help="Skip the full discovery scan")
    run.add_argument("--deep", action="store_true", help="Force deep discovery")
    run.add_argument("--no-deep", action="store_true", help="Skip deep discovery (fast startup)")
    run.add_argument("--skip-inference", action="store_true", help="Do not run the live inference test")
    run.set_defaults(func=cmd_run)

    version = subparsers.add_parser("version", help="Print the LOKI version")
    add_common(version)
    version.set_defaults(func=cmd_version)
    return parser


BARE_LOKI_HELP = """\
LOKI is a desktop application. Run `loki` with no arguments to open it.

  loki start            start the engine in the background
  loki status           show what the engine is doing
  loki models           list models
  loki doctor           check this installation
  loki run              start the engine with the browser interface
"""


def cmd_desktop(args: argparse.Namespace) -> int:
    from ..desktop.main import main as desktop_main

    return int(desktop_main([]))


def cmd_path(args: argparse.Namespace) -> int:
    from .engine_commands import EXIT_OK
    from .pathenv import add_to_path, default_launcher_dir, path_state, refresh_instruction

    directory = default_launcher_dir()
    state = path_state(directory)
    print(f"CLI directory   {directory} ({'exists' if state['exists'] else 'missing'})")
    print(f"on this PATH    {'yes' if state['on_current_path'] else 'no'}")
    print(f"persisted       {state['persisted'] if state['persisted'] is not None else 'unknown'}")
    print(f"loki resolves   {state['file_on_path'] or 'not found'}")
    if not args.add:
        if state["hint"]:
            print(f"\n{state['hint']}")
        return EXIT_OK
    confirm = bool(args.yes)
    if not confirm:
        if not sys.stdin.isatty():
            print("\nRefusing to change PATH without confirmation. Re-run with `--yes`.", file=sys.stderr)
            return 2
        answer = input(f"\nAdd {directory} to your user PATH? [y/N] ").strip().lower()
        confirm = answer in {"y", "yes"}
    if not confirm:
        print("Nothing changed.")
        return EXIT_OK
    result = add_to_path(directory, confirm=True)
    if result.get("already_present"):
        print(f"{directory} is already on the user PATH.")
        return EXIT_OK
    print(f"Added {directory} to the user PATH.")
    print(refresh_instruction(directory))
    return EXIT_OK


def cmd_uninstall(args: argparse.Namespace) -> int:
    from . import uninstall as uninstall_module
    from .engine_commands import EXIT_OK, EXIT_USAGE

    paths = _load_paths(args)
    remove_data = bool(args.remove_data)
    if args.dry_run:
        uninstall_module.run(paths, confirm=False, remove_data=remove_data, dry_run=True)
        return EXIT_OK
    if not args.yes:
        if not sys.stdin.isatty():
            print("Refusing to uninstall without confirmation. Re-run with `--yes`.", file=sys.stderr)
            return EXIT_USAGE
        warning = (
            "This removes LOKI from this computer.\n"
            "Your conversations, settings and models are KEPT unless you also pass --remove-data."
        )
        if remove_data:
            warning = "This removes LOKI AND deletes all LOKI data (conversations, memories, settings, models)."
        print(warning)
        answer = input("Continue? [y/N] ").strip().lower()
        if answer not in {"y", "yes"}:
            print("Cancelled — nothing was removed.")
            return EXIT_OK
    result = uninstall_module.run(paths, confirm=True, remove_data=remove_data)
    if result.get("data_preserved"):
        print(f"\nYour data is still in {paths.root}. Delete it later with: loki uninstall --remove-data")
    return EXIT_OK


def _launch_desktop(argv: Optional[List[str]]) -> int:
    from ..desktop.main import main as desktop_main

    return int(desktop_main(list(argv or [])))


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        # `loki` on its own opens the desktop application.  If Qt is missing we
        # explain the alternatives instead of printing a traceback.
        from ..desktop.main import QT_MISSING_HELP, _qt_available

        ok, _detail = _qt_available()
        if ok:
            return _launch_desktop(argv)
        print(BARE_LOKI_HELP, file=sys.stderr)
        print(QT_MISSING_HELP, file=sys.stderr)
        return 4
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:  # pragma: no cover
        print("\nInterrupted")
        return 130
    except Exception as exc:  # noqa: BLE001 - top level guard
        print(f"LOKI error: {type(exc).__name__}: {exc}", file=sys.stderr)
        if os.environ.get("LOKI_DEBUG"):
            raise
        return 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
