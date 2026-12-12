# Deploying Event Finder

Event Finder runs as one Streamlit container. The SQLite demo DB is created and seeded on first start, the
assistant is a deterministic mock (no API keys), and MLflow tracing is **off** unless `MLFLOW_TRACKING_URI` is set.

| File | Purpose |
|------|---------|
| `Dockerfile` | App image: `python:3.12-slim`, non-root `appuser`, runtime deps only, health check on `/_stcore/health` |
| `requirements-app.txt` | Image dependencies: same pins as `requirements.txt`, but `mlflow-skinny` instead of `mlflow` (see below) |
| `.dockerignore` | Keeps `.venv/`, `runs/`, `mlruns/`, DBs, logs, secrets, tests and docs out of the build context |
| `docker-compose.yml` | Local app (port 8503) + MLflow server (port 5058) with named volumes |
| `render.yaml` | Render Blueprint: one free Docker web service |

## Environment

| Variable | Default in the image | Meaning |
|----------|----------------------|---------|
| `PORT` | `8501` | Port Streamlit listens on (Render sets it, normally 10000) |
| `MLFLOW_TRACKING_URI` | unset | Empty = offline, no MLflow calls. Set to an MLflow server URL (`http://...`) to trace |
| `EVENT_FINDER_RUNS_DIR` | `/app/runs` | Logs (`logs/app.log`) and scenario results |
| `EVENT_FINDER_DB` | `/app/runs/event_finder.db` | SQLite demo database |
| `EVENT_FINDER_LOG_LEVEL` / `EVENT_FINDER_LOG_CONSOLE` | `INFO` / `WARNING` | File and console log levels |

`/app/runs` is owned by the non-root user, so the app can write there. Use an `http(s)://` server for tracing in the
container: `mlflow-skinny` has no SQLAlchemy, so `sqlite:///...` tracking URIs only work in the full dev install.

### The agent in the image

`requirements-app.txt` includes `langgraph==1.2.25` and `langchain-core==1.9.1`, so the **Agent** page works in the
container in mock mode with no keys (Codex mode needs the Codex CLI and a ChatGPT sign-in, which the image does not
have). Conversation memory is LangGraph's in-process `MemorySaver`: it grows with each open conversation and is lost on
every restart, which on Render free also means after each spin-down. The figures under "Verified build" were
re-measured **with the agent and LangGraph** on 2026-12-12: 742 MB image, 57 MiB idle, 148 MiB after loading all 8
pages including Agent, so the app still fits Render's 512 MB plan with room to spare.

## 1. Plain Docker

```bash
docker build -t event-finder .
docker run --rm -p 8503:8501 --name event-finder event-finder           # http://localhost:8503
curl -s localhost:8503/_stcore/health                                      # -> ok

# Trace to an MLflow server on your machine (e.g. scripts/dev.sh up -> port 5056):
docker run --rm -p 8503:8501 -e MLFLOW_TRACKING_URI=http://host.docker.internal:5056 event-finder

# Keep the demo DB between runs:
docker run --rm -p 8503:8501 -v event-finder-runs:/app/runs event-finder
```

Ports 8503 (app) and 5058 (MLflow) are used for containers so they do not clash with the local dev setup
(`scripts/dev.sh`: app 8502, MLflow 5056). A local MLflow 3.x server rejects unknown `Host` headers; if
`host.docker.internal` is refused, start it with `--allowed-hosts "localhost:5056,host.docker.internal:5056"`.

Run the scripted scenarios or the eval inside the container (both are stdlib + app code):

```bash
docker exec -it event-finder python -m scenarios.runner
docker exec -it event-finder python -m evals.run_eval
```

### Verified build (Docker 29.10.1, Docker Desktop on macOS arm64, 2026-12-12)

| Check | Result |
|-------|--------|
| `docker build -t event-finder .` | builds cleanly; `event-finder:latest` is **742 MB** on disk with LangGraph (693 MB before the agent) |
| What makes it big | site-packages 543 MB: `pyarrow` 155 MB (a hard Streamlit dependency), `pandas` 84 MB, `mlflow-skinny` 41 MB, `streamlit` 40 MB, `numpy` 40 MB, `pydeck` 27 MB |
| `/_stcore/health` and `/` | `ok` within 4 s of start; `/` returns 200; Docker health status `healthy` |
| Pages | all 8 pages (Discover, Agent, Favorites, Assistant, People, Meetups, Profile, Observability) load in headless Chrome; no errors or tracebacks in `docker logs` |
| Memory (`docker stats --no-stream`) | **57 MiB idle** after start; **148 MiB** after 8 browser page loads including an Agent session (before the agent: 59 idle, 120-133 MiB) |
| Time zone | `ZoneInfo("America/New_York")` works inside (`tzdata` wheel) |
| `python -m scenarios.runner` | 17/17 passed |
| `python -m evals.run_eval` | gate PASSED |
| `python -m scenarios.agent_runner` | 18/18 agent scenarios, 0 HITL violations |
| `python -m evals.run_agent_eval` | all gates met (intent, tools, HITL, citations, fallback, guard) |
| Logs | no errors or tracebacks in `docker logs` or `/app/runs/logs/app.log`; runs as `appuser` (uid 10001) |

## 2. Docker Compose (app + MLflow)

```bash
docker compose up --build              # app http://localhost:8503, MLflow UI http://localhost:5058
docker compose logs -f app
docker compose down                    # keeps volumes app-runs and mlflow-data
docker compose down -v                 # also deletes the demo DB and all runs/traces
```

The app sends traces to MLflow inside the compose network as `http://mlflow:5000` (`MLFLOW_TRACKING_URI`), an address
your browser cannot open. Compose therefore also sets `EVENT_FINDER_MLFLOW_PUBLIC_URL=http://localhost:5058`, and the
sidebar and Observability page (experiment, run and trace links) use that public address. Override it if you publish
MLflow elsewhere, e.g. `EVENT_FINDER_MLFLOW_PUBLIC_URL=http://myhost:5058 docker compose up`. To run the app with
tracing off:
`EVENT_FINDER_MLFLOW_URI= docker compose up --build --no-deps app`.

The MLflow image is built inline in `docker-compose.yml` (full `mlflow==3.18.0`, SQLite backend + artifacts on the
`mlflow-data` volume). `--allowed-hosts` lists `mlflow:5000` (the app) and `localhost:5058` (your browser).

## 3. Render (free web service)

1. Push the project to GitHub with `Dockerfile`, `render.yaml` and `requirements-app.txt` at the repository root.
   If Event Finder sits in a subfolder of a larger repo, add `rootDir: <that/folder>` to the service in `render.yaml`
   (the Dockerfile paths are relative to it).
2. Render dashboard: **New -> Blueprint**, pick the repo, accept the `event-finder` service.
3. `MLFLOW_TRACKING_URI` is prompted for (`sync: false`): leave it empty for tracing off, or give the public
   `https://` URL of an MLflow server you run elsewhere. Free web services cannot receive private-network traffic.
4. Wait for the deploy; Render polls `/_stcore/health`. The app is served at `https://event-finder-XXXX.onrender.com/`
   (Streamlit's default page is `/`).

### What the free plan means for this app

- **Memory: 512 MB, 0.1 CPU.** The image installs `mlflow-skinny`, not full `mlflow`. The app only uses the MLflow
  client API (`start_span`, `MlflowClient`, `update_current_trace`, `log_feedback`, `MlflowExperimentLocation`,
  `AssessmentSource`), and `mlflow-skinny==3.18.0` provides all of it: `event_finder.tracking.Activity` was run with
  skinny against an MLflow 3.18.0 server, and the trace, its tags and its feedback assessment arrived. Full `mlflow`
  adds the server, UI, SQLAlchemy/Alembic, Flask, scikit-learn and scipy, which the app never imports; the image's
  site-packages total 543 MB, most of it `pyarrow`/`pandas`/`numpy` that Streamlit needs anyway. MLflow is imported only when tracing
  is on.
- Measured in the container (`docker stats`, see "Verified build" above): about **59 MiB idle** and **120-133 MiB**
  after browser visits to all seven pages plus a scenario and eval run, well inside 512 MB. (Outside Docker on macOS
  the same server measured about 70 MB idle and 150 MB after one session.) Each extra
  concurrent session adds Streamlit session state and a pandas/pydeck render; a few classroom users are fine, a large
  class should use a paid instance.
- **The SQLite DB is ephemeral.** Render free has no persistent disk: `/app/runs` (demo DB, logs, scenario results)
  is wiped on every deploy, restart and the spin-down after 15 minutes idle. The app re-seeds the demo data on the
  next start, so favourites, meetups and profile edits made by visitors disappear. Everyone shares the same DB while
  the instance is up ("Reset demo data" resets it for all).
- **Cold starts:** after 15 minutes without traffic the service sleeps; the next visit takes about a minute.
- Do not deploy an MLflow server on the free plan for anything you want to keep: its SQLite store resets the same way.
