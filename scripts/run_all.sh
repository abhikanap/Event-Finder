#!/usr/bin/env bash
# Event Finder - everything, end to end, with one command.
#
#   scripts/run_all.sh              venv → install → tests → MLflow → scenarios → evals → agent scenarios + eval → agent doc → UI check → app
#   (LangWatch simulated users are not run here: they need Codex and take ~5 min; run: python -m scenarios.agent_runner --simulate)
#   scripts/run_all.sh --no-mlflow  skip the MLflow server (logs only; scenarios still run and publish results)
#   scripts/run_all.sh --no-app     stop after the scenarios (CI style)
#   scripts/run_all.sh --down       stop the app and the MLflow server started by these scripts, then exit
#   options: --port 8502
#
# Every step is timed; its output goes to runs/run_all/NN-step.log and the summary to runs/run_all/summary.txt.
set -uo pipefail
cd "$(dirname "$0")/.."
ROOT=$(pwd)

MLFLOW=1 APP=1 DOWN=0 PORT=${PORT:-8502}
while [ $# -gt 0 ]; do
  case "$1" in
    --no-mlflow) MLFLOW=0 ;; --no-app) APP=0 ;; --down) DOWN=1 ;; --port) PORT=$2; shift ;;
    -h|--help) awk 'NR>1 && /^#/ {sub(/^# ?/, ""); print; next} NR>1 {exit}' "$0"; exit 0 ;;
    *) echo "unknown option $1 (see --help)"; exit 2 ;;
  esac; shift
done

PY="$ROOT/.venv/bin/python"
MLFLOW_URL="http://127.0.0.1:${EVENT_FINDER_MLFLOW_PORT:-5056}"
export MLFLOW_DISABLE_AGENT_HINT=1 PYTHONPATH="$ROOT"
LOGS="$ROOT/runs/run_all"; mkdir -p "$LOGS"
SUMMARY="$LOGS/summary.txt"
APP_PID="$ROOT/runs/app.pid"

stop_app() {
  if [ -f "$APP_PID" ] && kill -0 "$(cat "$APP_PID")" 2>/dev/null; then kill "$(cat "$APP_PID")"; echo "Stopped app (pid $(cat "$APP_PID"))"; fi
  rm -f "$APP_PID"
}
if [ $DOWN = 1 ]; then stop_app; scripts/dev.sh down; exit 0; fi

: > "$SUMMARY"
note() { printf "%s\n" "$*" | tee -a "$SUMMARY"; }
# step "<name>" <command...>: run, log to runs/run_all/NN-name.log, record pass/fail and seconds.
STEPN=0 FAILED=0
step() {
  local name=$1; shift; STEPN=$((STEPN + 1))
  local log; log="$LOGS/$(printf %02d $STEPN)-$(echo "$name" | tr ' /' '__' | tr -cd '[:alnum:]_-').log"
  printf "> %-42s" "$name"
  local t0=$SECONDS
  if "$@" > "$log" 2>&1; then
    printf "ok   %4ss  %s\n" $((SECONDS - t0)) "$(tail -1 "$log" | cut -c1-80)"
    echo "ok   $name ($((SECONDS - t0))s)" >> "$SUMMARY"
  else
    printf "FAIL %4ss  see %s\n" $((SECONDS - t0)) "${log#$ROOT/}"
    echo "FAIL $name ($((SECONDS - t0))s) - ${log#$ROOT/}" >> "$SUMMARY"; tail -15 "$log" | sed 's/^/     /'
    FAILED=$((FAILED + 1)); return 1
  fi
}
skip() { printf "> %-42sskip       %s\n" "$1" "$2"; echo "skip $1 - $2" >> "$SUMMARY"; }

echo "Event Finder - end-to-end run  $(date '+%Y-%m-%d %H:%M')  (logs: runs/run_all/)"

setup_env() {
  if command -v uv >/dev/null; then
    [ -x "$PY" ] || uv venv --python 3.12 .venv
    uv pip install --python "$PY" -q -r requirements-dev.txt
  else
    [ -x "$PY" ] || python3 -m venv .venv
    "$PY" -m pip install -q -r requirements-dev.txt
  fi
  "$PY" -c "import sys, streamlit, mlflow; print('python', sys.version.split()[0], '| streamlit', streamlit.__version__, '| mlflow', mlflow.__version__)"
}
step "Python env + packages (.venv)" setup_env || { echo "Cannot continue without the environment."; exit 1; }

step "Tests (pytest -q)" "$PY" -m pytest -q

if [ $MLFLOW = 1 ]; then
  step "MLflow server ($MLFLOW_URL)" scripts/dev.sh up && export MLFLOW_TRACKING_URI="$MLFLOW_URL"
else
  skip "MLflow server" "--no-mlflow: logs only"
fi

step "Scenario suite (scenarios.runner)" "$PY" -m scenarios.runner
step "Assistant eval (evals.run_eval --strict)" "$PY" -m evals.run_eval --strict
step "Agent scenarios (scenarios.agent_runner)" "$PY" -m scenarios.agent_runner
step "Agent eval (evals.run_agent_eval)" "$PY" -m evals.run_agent_eval
step "Agent workflow doc (docs/build_agent_doc.py)" "$PY" docs/build_agent_doc.py

if "$PY" scripts/ui_check.py --has-chrome >/dev/null 2>&1; then
  step "UI check (headless Chrome)" "$PY" scripts/ui_check.py
else
  skip "UI check" "Chrome/Chromium not found (set CHROME=...)"
fi

start_app() {
  stop_app
  nohup "$PY" -m streamlit run app.py --server.port "$PORT" --server.headless true > "$ROOT/runs/app.log" 2>&1 &
  echo $! > "$APP_PID"
  for _ in $(seq 1 60); do curl -sf "http://127.0.0.1:$PORT/_stcore/health" >/dev/null && { echo "healthy on :$PORT"; return 0; }; sleep 1; done
  tail -20 "$ROOT/runs/app.log"; return 1
}
if [ $APP = 1 ]; then step "App (streamlit run app.py)" start_app; else skip "App" "--no-app"; fi

echo
note "------------------------------------------------------------"
[ -f scenarios/published/latest.json ] && note "Scenarios    scenarios/published/latest.json  (raw runs: runs/scenarios/)"
[ -f scenarios/published/agent-latest.json ] && note "Agent        scenarios/published/agent-latest.json, evals/published/agent-latest.json"
[ $APP = 1 ] && note "App          http://localhost:$PORT"
[ -n "${MLFLOW_TRACKING_URI:-}" ] && note "MLflow       $MLFLOW_URL  (experiments: event-finder, event-finder-scenarios, event-finder-evals)"
note "Logs         runs/logs/app.log, runs/run_all/"
note "Stop         scripts/run_all.sh --down"
[ $FAILED = 0 ] && note "All steps passed." || note "$FAILED step(s) failed - see the logs above."
exit $FAILED
