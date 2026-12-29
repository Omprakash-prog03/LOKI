# LOKI uninstaller for Linux and macOS.
#
#   ./installer/uninstall.sh [--prefix DIR] [--purge-data] [--yes]
#
# By default your data ($LOKI_HOME: conversations, memory, audit log, config) is
# KEPT so a reinstall continues where you left off.  Deleting it requires the
# explicit --purge-data flag and a typed confirmation (or --yes).
# Models and AI runtimes are never touched.
set -euo pipefail

PREFIX="${HOME}/.local"
PURGE=0
ASSUME_YES=0

while [ $# -gt 0 ]; do
  case "$1" in
    --prefix) PREFIX="${2:?--prefix needs a directory}"; shift 2 ;;
    --purge-data) PURGE=1; shift ;;
    --yes|-y) ASSUME_YES=1; shift ;;
    -h|--help) sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

say()  { printf '%s\n' "$*"; }
LOKI_HOME="${LOKI_HOME:-${XDG_DATA_HOME:-$HOME/.local/share}/loki}"

# Stop a running LOKI (only if it is ours: identified by the pid file).
PID_FILE="${LOKI_HOME}/run/loki.pid"
if [ -f "$PID_FILE" ]; then
  PID="$(cat "$PID_FILE" 2>/dev/null || true)"
  if [ -n "${PID}" ] && kill -0 "$PID" 2>/dev/null; then
    say "Stopping LOKI (pid ${PID})…"
    kill "$PID" 2>/dev/null || true
    for _ in $(seq 1 20); do kill -0 "$PID" 2>/dev/null || break; sleep 0.25; done
  fi
fi

# Python package / virtual environment.
if [ -x "${PREFIX}/share/loki/venv/bin/python" ]; then
  say "Removing virtual environment ${PREFIX}/share/loki/venv"
  "${PREFIX}/share/loki/venv/bin/python" -m pip uninstall -y loki-ai >/dev/null 2>&1 || true
  rm -rf "${PREFIX}/share/loki"
fi
for candidate in python3 python; do
  if command -v "$candidate" >/dev/null 2>&1; then
    "$candidate" -m pip uninstall -y loki-ai >/dev/null 2>&1 || true
    break
  fi
done

rm -f "${PREFIX}/bin/loki"
rm -f "${HOME}/.local/share/applications/loki.desktop"
say "Removed the LOKI launcher and package."

# Data.
if [ "$PURGE" = "1" ]; then
  if [ ! -d "$LOKI_HOME" ]; then
    say "No data directory at ${LOKI_HOME}"
    exit 0
  fi
  if [ "$ASSUME_YES" != "1" ]; then
    say ""
    say "This permanently deletes ${LOKI_HOME}:"
    say "  - conversations and messages"
    say "  - long-term memory"
    say "  - audit log and configuration"
    say "Models and AI runtimes are NOT touched."
    printf 'Type "delete my data" to continue: '
    read -r answer
    [ "$answer" = "delete my data" ] || { say "Aborted. Your data was kept."; exit 1; }
  fi
  rm -rf "$LOKI_HOME"
  say "Deleted ${LOKI_HOME}."
else
  say ""
  say "Your data was kept in ${LOKI_HOME}."
  say "Run again with --purge-data (or delete that folder yourself) to remove it."
fi
