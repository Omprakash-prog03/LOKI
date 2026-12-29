"""Commands that talk to the LOKI engine: start, stop, restart, status.

Every command here works with **or** without the desktop window open: the
engine is a separate process, the CLI is a thin client over the protected
loopback API.  Nothing is duplicated from the engine — the CLI renders what
the engine reports and nothing else.
"""

from __future__ import annotations

import json
import os
import sys
import time
from typing import Any, Dict, List, Optional

from ..client import EngineRequestError, EngineUnavailable, EngineClient
from ..daemon import EngineError, engine_status, restart_engine, start_engine, stop_engine
from ..logging_setup import configure_logging
from ..paths import LokiPaths, loki_paths
from ..utils import human_bytes, human_duration
from ..version import CODENAME, __version__

# Exit codes are part of the CLI contract (documented in docs/CLI.md).
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_NOT_RUNNING = 3
EXIT_NO_QT = 4
EXIT_NOT_READY = 5


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def paths_for(args: Any) -> LokiPaths:
    return loki_paths(getattr(args, "home", None))


def configure(args: Any) -> LokiPaths:
    paths = paths_for(args)
    configure_logging(paths, getattr(args, "log_level", None) or "WARNING")
    return paths


def connect(paths: LokiPaths, autostart: bool = False, wait: float = 90.0) -> Optional[EngineClient]:
    """Return a client for a live engine, starting one if asked to."""
    if autostart:
        try:
            start_engine(paths, wait=True)
        except EngineError as exc:
            print(f"Could not start the LOKI engine: {exc}", file=sys.stderr)
            hint = getattr(exc, "hint", "")
            if hint:
                print(hint, file=sys.stderr)
            return None
    try:
        return EngineClient.connect(paths=paths, timeout=wait)
    except (EngineUnavailable, EngineError, OSError):
        return None


def _status_payload(client: EngineClient) -> Dict[str, Any]:
    try:
        return {"engine": client.engine_info(), "status": client.status()}
    except (EngineRequestError, EngineUnavailable):
        return {}


def print_engine_summary(payload: Dict[str, Any], engine: Optional[Dict[str, Any]] = None) -> None:
    status = payload.get("status") or {}
    engine = engine or payload.get("engine") or {}
    app = status.get("app") or {}
    runtime = status.get("runtime") or {}
    active = runtime.get("active") or {}
    resources = status.get("resources") or {}

    print(f"LOKI {__version__} ({CODENAME}) — engine running")
    print(f"  pid            {engine.get('pid') or app.get('pid') or '—'}")
    print(f"  address        {engine.get('host', '127.0.0.1')}:{engine.get('port', '—')}  (loopback only)")
    print(f"  home           {engine.get('home') or app.get('home') or '—'}")
    print(f"  mode           {engine.get('mode', 'app')}")
    print(f"  uptime         {human_duration(float(app.get('uptime_seconds') or 0))}")
    print(f"  system status  {status.get('system_status') or engine.get('system_status') or 'INITIALIZING'}")
    print(f"  profile        {(status.get('settings') or {}).get('operating_profile') or app.get('operating_profile') or '—'}")
    if active:
        print(f"  active model   {active.get('provider')}::{active.get('model')}")
        lifecycle = runtime.get("lifecycle") or {}
        if lifecycle.get("state"):
            print(f"  lifecycle      {lifecycle.get('state')}")
    else:
        print("  active model   none (no AI model is loaded)")
    if resources:
        ram_used = resources.get("ram_used_bytes")
        ram_total = resources.get("ram_total_bytes")
        if ram_total:
            print(f"  memory         {human_bytes(ram_used or 0)} / {human_bytes(ram_total)} · pressure {resources.get('pressure')}")
        if resources.get("vram_total_bytes"):
            print(f"  vram           {human_bytes(resources.get('vram_used_bytes') or 0)} / {human_bytes(resources.get('vram_total_bytes'))}")
    services = status.get("services") or {}
    if services:
        print(f"  services       {services.get('ready', 0)}/{services.get('total', 0)} ready")
    guardian = status.get("guardian") or {}
    if guardian:
        print(
            f"  guardian       {'active' if guardian.get('active') else 'inactive'} · "
            f"mode {guardian.get('mode')} · cloud {'allowed' if guardian.get('cloud_allowed') else 'blocked'}"
        )
    if not runtime.get("ready"):
        last = runtime.get("last_outcome") or {}
        reason = last.get("reason")
        if reason:
            print(f"\n  ! {reason}")
        hint = last.get("hint")
        if hint:
            print(f"    {hint}")
        print("    Run `loki models download --list` to install a model LOKI can run here.")


# --------------------------------------------------------------------------- #
# start / stop / restart / status
# --------------------------------------------------------------------------- #
def cmd_start(args: Any) -> int:
    paths = configure(args)
    if getattr(args, "ui", False):
        from ..desktop.main import main as desktop_main

        return int(desktop_main([]))
    already = engine_status(paths)
    try:
        endpoint = start_engine(paths, port=int(getattr(args, "port", 0) or 0), timeout=float(args.wait))
    except EngineError as exc:
        print(f"LOKI engine failed to start: {exc}", file=sys.stderr)
        hint = getattr(exc, "hint", "")
        if hint:
            print(hint, file=sys.stderr)
        return EXIT_ERROR
    if already.running:
        print(f"LOKI engine already running (pid {already.payload.get('pid') if already.payload else '?'})")
    else:
        print(f"LOKI engine started on 127.0.0.1:{endpoint.port} (pid {endpoint.pid})")

    client = connect(paths, autostart=False, wait=float(args.wait))
    if client is None:
        print("The engine is starting but did not answer yet. Check `loki status` in a moment.", file=sys.stderr)
        return EXIT_ERROR
    if getattr(args, "json", False):
        print(json.dumps({"endpoint": endpoint.to_dict() if hasattr(endpoint, "to_dict") else {"port": endpoint.port}}, indent=2))
        return EXIT_OK

    deadline = time.monotonic() + float(args.wait)
    boot: Dict[str, Any] = {}
    while time.monotonic() < deadline:
        try:
            boot = client.boot()
        except (EngineRequestError, EngineUnavailable):
            boot = {}
        if boot.get("ready"):
            break
        time.sleep(0.4)
    payload = _status_payload(client)
    print_engine_summary(payload)
    if not boot.get("ready"):
        print("\nInitialization is still running. Follow it with `loki status`.", file=sys.stderr)
        return EXIT_NOT_READY
    status = payload.get("status") or {}
    if not (status.get("runtime") or {}).get("ready"):
        print("\nThe engine is up, but no AI model is active yet (nothing usable was found).", file=sys.stderr)
        return EXIT_OK
    return EXIT_OK


def cmd_stop(args: Any) -> int:
    paths = configure(args)
    result = stop_engine(paths)
    if result.get("stopped"):
        print(f"LOKI engine stopped ({result.get('reason')})")
        return EXIT_OK
    reason = result.get("reason") or "unknown"
    if reason == "no engine is running":
        print("LOKI engine is not running.")
        return EXIT_OK
    print(f"Could not stop the engine: {reason}", file=sys.stderr)
    if result.get("hint"):
        print(result["hint"], file=sys.stderr)
    return EXIT_ERROR


def cmd_restart(args: Any) -> int:
    paths = configure(args)
    try:
        endpoint = restart_engine(paths, timeout=float(getattr(args, "wait", 90.0)))
    except EngineError as exc:
        print(f"Restart failed: {exc}", file=sys.stderr)
        if getattr(exc, "hint", ""):
            print(exc.hint, file=sys.stderr)
        return EXIT_ERROR
    print(f"LOKI engine restarted on 127.0.0.1:{endpoint.port} (pid {endpoint.pid})")
    return EXIT_OK


def cmd_status(args: Any) -> int:
    paths = configure(args)
    state = engine_status(paths)
    if not state.running:
        if getattr(args, "json", False):
            print(json.dumps({"running": False, "hint": state.hint}, indent=2))
        else:
            print("LOKI engine is not running.")
            if state.hint:
                print(f"  {state.hint}")
            print("  Start it with `loki start` (or open the LOKI desktop app).")
        return EXIT_NOT_RUNNING
    client = connect(paths)
    if client is None:
        print("The engine is registered but not answering. Try `loki restart`.", file=sys.stderr)
        return EXIT_NOT_RUNNING
    payload = _status_payload(client)
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, default=str))
        return EXIT_OK
    print_engine_summary(payload)
    return EXIT_OK


# --------------------------------------------------------------------------- #
# engine (foreground, used by the supervisor and by power users)
# --------------------------------------------------------------------------- #
def cmd_engine(args: Any) -> int:
    from ..daemon import EngineDaemon

    paths = configure(args)
    token = getattr(args, "token", None) or os.environ.get("LOKI_ENGINE_TOKEN") or None
    daemon = EngineDaemon(
        paths=paths,
        host=args.host,
        port=int(args.port or 0),
        token=token,
        log_level=getattr(args, "log_level", None) or "INFO",
        initialize=True,
        exit_process_on_shutdown=True,
    )
    try:
        daemon.start(initialize_now=not getattr(args, "no_init", False))
    except EngineError as exc:
        print(f"{exc}", file=sys.stderr)
        if getattr(exc, "hint", ""):
            print(exc.hint, file=sys.stderr)
        # 3 == "another engine is already running"; the spawner treats it as benign.
        return int(getattr(exc, "code", 1) or 1)
    return daemon.run_forever(initialize_now=False)


# --------------------------------------------------------------------------- #
# providers / models
# --------------------------------------------------------------------------- #
def cmd_providers(args: Any) -> int:
    paths = configure(args)
    client = connect(paths)
    if client is None:
        from .fallback import local_discovery

        report = local_discovery(paths)
        if getattr(args, "json", False):
            print(json.dumps(report.get("providers", []), indent=2, default=str))
            return EXIT_OK
        _print_providers_table(report.get("providers", []), note="engine not running — local probe")
        return EXIT_OK
    try:
        payload = client.providers()
    except (EngineRequestError, EngineUnavailable) as exc:
        print(f"Could not read providers: {exc}", file=sys.stderr)
        return EXIT_ERROR
    providers = payload.get("providers") or []
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, default=str))
        return EXIT_OK
    _print_providers_table(providers, note=f"engine {client.endpoint.host}:{client.endpoint.port}")
    return EXIT_OK


def _provider_state(item: Dict[str, Any]) -> str:
    metadata = item.get("metadata") or {}
    if metadata.get("disabled"):
        return "disabled"
    if item.get("running") or item.get("reachable"):
        return "running"
    if item.get("installed"):
        return "stopped"
    return "missing"


def _print_providers_table(providers: List[Dict[str, Any]], note: str = "") -> None:
    print(f"LOKI {__version__} — providers ({note})" if note else f"LOKI {__version__} — providers")
    if not providers:
        print("  (none discovered)")
        return
    print(f"\n{'PROVIDER':<14}{'NAME':<18}{'STATE':<10}{'MODELS':<8}ENDPOINT")
    print("-" * 96)
    for item in providers:
        name = str(item.get("display_name") or item.get("name") or item.get("provider") or "")
        print(
            f"{str(item.get('provider') or ''):<14}{name[:16]:<18}{_provider_state(item):<10}"
            f"{int(item.get('model_count') or 0):<8}{item.get('endpoint') or '—'}"
        )
        if item.get("error"):
            print(f"  ! {item['error']}")
    running = sum(1 for p in providers if _provider_state(p) == "running")
    print(f"\n{running} running · {len(providers)} total")


def _model_rows(models: List[Dict[str, Any]]) -> List[List[str]]:
    rows: List[List[str]] = []
    for model in models:
        rows.append(
            [
                str(model.get("provider") or ""),
                str(model.get("name") or model.get("id") or ""),
                str(model.get("parameter_size") or model.get("parameter_count_human") or "—"),
                str(model.get("quantization") or "—"),
                human_bytes(model.get("memory_required_bytes")) if model.get("memory_required_bytes") else "—",
                str(model.get("state") or ("loaded" if model.get("loaded") else "available")),
            ]
        )
    return rows


def _print_models(models: List[Dict[str, Any]], title: str, empty: str) -> None:
    print(f"LOKI {__version__} — {title}\n")
    if not models:
        print(f"  {empty}")
        return
    headers = ["PROVIDER", "MODEL", "PARAMS", "QUANT", "MEMORY", "STATE"]
    rows = _model_rows(models)
    widths = [max(len(h), *(len(r[i]) for r in rows)) for i, h in enumerate(headers)]
    print("  " + "".join(h.ljust(widths[i] + 2) for i, h in enumerate(headers)))
    print("  " + "-" * (sum(widths) + 2 * len(widths)))
    for row in rows:
        print("  " + "".join(cell.ljust(widths[i] + 2) for i, cell in enumerate(row)))


def cmd_models_list(args: Any) -> int:
    paths = configure(args)
    client = connect(paths)
    if client is None:
        from .fallback import local_discovery

        report = local_discovery(paths)
        models = report.get("models") or []
        if getattr(args, "json", False):
            print(
                json.dumps(
                    {"models": models, "selection": report.get("selection") or {}},
                    indent=2,
                    default=str,
                )
            )
            return EXIT_OK
        _print_models(models, "models (engine not running — local probe)", "No models were found on this computer.")
        return EXIT_OK
    try:
        payload = client.models()
    except (EngineRequestError, EngineUnavailable) as exc:
        print(f"Could not read models: {exc}", file=sys.stderr)
        return EXIT_ERROR
    models = payload.get("items") or []
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, default=str))
        return EXIT_OK
    _print_models(models, "models", "No models were found. Try `loki models download --list`.")
    selection = payload.get("selection") or {}
    if selection.get("reason"):
        print(f"\n  selection: {selection['reason']}")
    return EXIT_OK


def cmd_models_installed(args: Any) -> int:
    paths = configure(args)
    client = connect(paths)
    if client is None:
        from .fallback import local_discovery

        models = [m for m in (local_discovery(paths).get("models") or []) if m.get("installed", True)]
        if getattr(args, "json", False):
            print(json.dumps(models, indent=2, default=str))
            return EXIT_OK
        _print_models(models, "installed models", "No models are installed on this computer.")
        return EXIT_OK
    try:
        models = client.models().get("items") or []
    except (EngineRequestError, EngineUnavailable) as exc:
        print(f"Could not read models: {exc}", file=sys.stderr)
        return EXIT_ERROR
    installed = [m for m in models if m.get("installed", True)]
    if getattr(args, "json", False):
        print(json.dumps(installed, indent=2, default=str))
        return EXIT_OK
    _print_models(installed, "installed models", "No models are installed on this computer.")
    return EXIT_OK


def cmd_models_active(args: Any) -> int:
    paths = configure(args)
    client = connect(paths)
    if client is None:
        print("LOKI engine is not running — there is no active model.", file=sys.stderr)
        return EXIT_NOT_RUNNING
    try:
        status = client.status()
    except (EngineRequestError, EngineUnavailable) as exc:
        print(f"Could not read status: {exc}", file=sys.stderr)
        return EXIT_ERROR
    runtime = status.get("runtime") or {}
    active = runtime.get("active")
    if getattr(args, "json", False):
        print(json.dumps({"active": active, "ready": runtime.get("ready")}, indent=2, default=str))
        return EXIT_OK
    if not active:
        print("No AI model is active.")
        last = runtime.get("last_outcome") or {}
        if last.get("reason"):
            print(f"  {last['reason']}")
        if last.get("hint"):
            print(f"  {last['hint']}")
        return EXIT_OK
    print(f"Active model   {active.get('provider')}::{active.get('model')}")
    print(f"  key          {active.get('key')}")
    print(f"  endpoint     {active.get('endpoint') or '—'}")
    print(f"  ready        {'yes' if runtime.get('ready') else 'no'}")
    inference = (runtime.get("last_outcome") or {}).get("inference") or {}
    if inference:
        print(f"  verified     {'yes' if inference.get('ok') else 'no'} · {inference.get('detail') or inference.get('reason') or ''}".rstrip(" ·"))
    return EXIT_OK


def cmd_models_select(args: Any) -> int:
    paths = configure(args)
    client = connect(paths)
    if client is None:
        print("LOKI engine is not running. Start it with `loki start`.", file=sys.stderr)
        return EXIT_NOT_RUNNING
    key = args.key
    try:
        result = client.select_model(key)
    except (EngineRequestError, EngineUnavailable) as exc:
        print(f"Could not select the model: {exc}", file=sys.stderr)
        return EXIT_ERROR
    outcome = result.get("outcome") or {}
    ok = bool(result.get("ok"))
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2, default=str))
        return EXIT_OK if ok else EXIT_ERROR
    if ok:
        print(f"Model active: {outcome.get('provider')}::{outcome.get('model')}")
        return EXIT_OK
    print(f"Could not activate '{key}': {outcome.get('reason') or result.get('error') or 'unknown error'}", file=sys.stderr)
    if outcome.get("hint"):
        print(outcome["hint"], file=sys.stderr)
    print("The previously active model (if any) was left untouched.", file=sys.stderr)
    return EXIT_ERROR


def cmd_models_download(args: Any) -> int:
    paths = configure(args)
    client = connect(paths, autostart=True)
    if client is None:
        print("Could not reach the LOKI engine, so nothing can be downloaded.", file=sys.stderr)
        return EXIT_ERROR
    try:
        recommendations = client.download_recommendations()
    except (EngineRequestError, EngineUnavailable) as exc:
        print(f"Could not read recommendations: {exc}", file=sys.stderr)
        return EXIT_ERROR

    entries = recommendations.get("recommendations") or recommendations.get("items") or []
    budget = recommendations.get("budget_bytes")
    if not args.model_id or getattr(args, "list", False):
        print("Models that fit this computer:")
        if budget:
            print(f"  inference budget {human_bytes(budget)}\n")
        if not entries:
            print("  No recommendations are available (no download source is configured).")
            return EXIT_OK
        for entry in entries:
            size = human_bytes(entry.get("size_bytes") or 0)
            fits = "fits" if entry.get("fits", True) else "too large"
            print(f"  {entry.get('id'):<32}{size:<10}{entry.get('provider') or '':<10}{fits}")
            if entry.get("notes"):
                print(f"    {entry['notes']}")
        print("\nDownload one with:  loki models download <id>")
        return EXIT_OK

    model_id = args.model_id
    try:
        plan = client.download_plan(model_id)
    except (EngineRequestError, EngineUnavailable) as exc:
        print(f"Could not plan the download: {exc}", file=sys.stderr)
        return EXIT_ERROR
    plan_body = plan.get("plan") or plan
    if not plan_body.get("ok", True):
        print(f"Cannot download {model_id}: {plan_body.get('reason') or 'unknown reason'}", file=sys.stderr)
        return EXIT_ERROR

    print(f"Download plan for {model_id}")
    print(f"  provider     {plan_body.get('provider')}")
    print(f"  source       {plan_body.get('source') or plan_body.get('url') or '—'}")
    if plan_body.get("size_bytes"):
        print(f"  size         {human_bytes(plan_body['size_bytes'])}")
    if plan_body.get("storage_path"):
        print(f"  destination  {plan_body['storage_path']}")
    if plan_body.get("license"):
        print(f"  license      {plan_body['license']}")
    for warning in plan_body.get("warnings") or []:
        print(f"  ! {warning}")

    if not getattr(args, "yes", False):
        if not sys.stdin.isatty():
            print("\nRefusing to download without confirmation. Re-run with --yes to allow it.", file=sys.stderr)
            return EXIT_USAGE
        answer = input("\nDownload this model now? [y/N] ").strip().lower()
        if answer not in {"y", "yes"}:
            print("Cancelled — nothing was downloaded.")
            return EXIT_OK

    try:
        started = client.start_download(model_id, consent=True)
    except (EngineRequestError, EngineUnavailable) as exc:
        print(f"Could not start the download: {exc}", file=sys.stderr)
        return EXIT_ERROR
    job = started.get("download") or started
    job_id = job.get("id")
    if not job_id:
        print(f"Unexpected response: {json.dumps(started)[:400]}", file=sys.stderr)
        return EXIT_ERROR
    print(f"\nDownloading… (job {job_id})")
    last_line = ""
    deadline = time.monotonic() + float(getattr(args, "timeout", 7200))
    while time.monotonic() < deadline:
        try:
            current = client.download_status(job_id).get("download") or {}
        except (EngineRequestError, EngineUnavailable):
            time.sleep(1.0)
            continue
        state = current.get("state") or current.get("status")
        percent = current.get("progress") or 0.0
        line = f"  {state:<12}{percent:5.1f}%  {human_bytes(current.get('bytes_done') or 0)}"
        if current.get("bytes_total"):
            line += f" / {human_bytes(current['bytes_total'])}"
        if line != last_line:
            print(line, flush=True)
            last_line = line
        if state in {"done", "complete", "completed", "finished", "failed", "cancelled", "error"}:
            break
        time.sleep(1.0)
    else:
        print("Timed out waiting for the download; it continues in the engine.", file=sys.stderr)
        return EXIT_ERROR

    if state in {"failed", "error"}:
        print(f"Download failed: {current.get('error') or 'unknown error'}", file=sys.stderr)
        return EXIT_ERROR
    if state in {"cancelled"}:
        print("Download cancelled.")
        return EXIT_ERROR
    print("Download verified.")
    if not getattr(args, "no_activate", False):
        selected = client.select_model(model_id)
        if selected.get("ok"):
            print(f"Model active: {model_id}")
            return EXIT_OK
        print(
            f"The model was installed but could not be activated: "
            f"{(selected.get('outcome') or {}).get('reason') or 'unknown reason'}",
            file=sys.stderr,
        )
        return EXIT_ERROR
    return EXIT_OK


__all__ = [
    "EXIT_OK",
    "EXIT_ERROR",
    "EXIT_USAGE",
    "EXIT_NOT_RUNNING",
    "EXIT_NO_QT",
    "EXIT_NOT_READY",
    "paths_for",
    "configure",
    "connect",
    "print_engine_summary",
    "cmd_start",
    "cmd_stop",
    "cmd_restart",
    "cmd_status",
    "cmd_engine",
    "cmd_providers",
    "cmd_models_list",
    "cmd_models_installed",
    "cmd_models_active",
    "cmd_models_select",
    "cmd_models_download",
]
