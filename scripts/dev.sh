#!/usr/bin/env bash
# Event Finder - local dev helper.
#   scripts/dev.sh up         start a local MLflow server on 127.0.0.1:5056 (sqlite + artifacts under runs/mlflow)
#   scripts/dev.sh app        Streamlit app on PORT (default 8502), traced to MLflow when the server is up
#   scripts/dev.sh scenarios  scripted scenario suite (python -m scenarios.runner [ids])
#   scripts/dev.sh test       pytest -q
#   scripts/dev.sh status     what is running, where the logs are
#   scripts/dev.sh down       stop the MLflow server started by `up` (only the pid in runs/mlflow.pid)
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT=$(pwd)
PY=${PY:-$ROOT/.venv/bin/python}
MLFLOW_PORT=${EVENT_FINDER_MLFLOW_PORT:-5056}
MLFLOW_URL="http://127.0.0.1:$MLFLOW_PORT"
RUNS="$ROOT/runs"
PIDFILE="$RUNS/mlflow.pid"
export MLFLOW_DISABLE_AGENT_HINT=1 PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"

healthy() { curl -sf -m 2 "$MLFLOW_URL/health" >/dev/null 2>&1; }
running_pid() { [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null && cat "$PIDFILE"; }
# Use the MLflow server only when it answers; otherwise the app runs with logs only.
use_mlflow() {
  if [ -z "${MLFLOW_TRACKING_URI:-}" ] && healthy; then export MLFLOW_TRACKING_URI="$MLFLOW_URL"; fi
  echo "MLflow tracing: ${MLFLOW_TRACKING_URI:-off (run scripts/dev.sh up to turn it on)}"
}
# The pid's whole process tree (mlflow server starts uvicorn workers as children).
tree() { local p; for p in $(pgrep -P "$1" 2>/dev/null); do tree "$p"; done; echo "$1"; }

cmd=${1:-status}; shift || true
case "$cmd" in
  up)
    if pid=$(running_pid) && healthy; then echo "MLflow already running (pid $pid) at $MLFLOW_URL"; exit 0; fi
    if healthy; then echo "Port $MLFLOW_PORT already serves something that is not ours; set EVENT_FINDER_MLFLOW_PORT"; exit 1; fi
    mkdir -p "$RUNS/mlflow/artifacts"
    nohup "$ROOT/.venv/bin/mlflow" server --host 127.0.0.1 --port "$MLFLOW_PORT" \
      --backend-store-uri "sqlite:///$RUNS/mlflow/mlflow.db" \
      --artifacts-destination "$RUNS/mlflow/artifacts" \
      > "$RUNS/mlflow/server.log" 2>&1 &
    echo $! > "$PIDFILE"
    printf "Starting MLflow on %s " "$MLFLOW_URL"
    for _ in $(seq 1 60); do
      if healthy; then echo "- ready (pid $(cat "$PIDFILE"))"; exit 0; fi
      kill -0 "$(cat "$PIDFILE")" 2>/dev/null || break
      printf "."; sleep 1
    done
    echo " - failed; last lines of runs/mlflow/server.log:"; tail -20 "$RUNS/mlflow/server.log"; exit 1 ;;
  down)
    if pid=$(running_pid); then
      kill $(tree "$pid") 2>/dev/null || true
      for _ in $(seq 1 10); do kill -0 "$pid" 2>/dev/null || break; sleep 1; done
      echo "Stopped MLflow (pid $pid)"
    else
      echo "MLflow not running from runs/mlflow.pid"
    fi
    rm -f "$PIDFILE" ;;
  status)
    if pid=$(running_pid); then
      echo "MLflow     pid $pid  $MLFLOW_URL  $(healthy && echo healthy || echo 'not answering')"
    else
      echo "MLflow     stopped   (scripts/dev.sh up)"
    fi
    echo "Database   ${EVENT_FINDER_DB:-runs/event_finder.db}"
    echo "App log    runs/logs/app.log"
    echo "Scenarios  runs/scenarios/*.json, published: scenarios/published/latest.json" ;;
  app)
    use_mlflow
    exec "$PY" -m streamlit run app.py --server.port "${PORT:-8502}" "$@" ;;
  scenarios)
    use_mlflow
    exec "$PY" -m scenarios.runner "$@" ;;
  test)
    exec "$PY" -m pytest -q "$@" ;;
  *) echo "usage: $0 up|app|scenarios|test|status|down"; exit 1 ;;
esac
