# Event Finder - Streamlit app image (local Docker, docker compose, or a Render free web service).
# Runtime only: requirements-app.txt (mlflow-skinny client, no dev/test deps). See DEPLOY.md.
# Tracing is OFF unless MLFLOW_TRACKING_URI is set at run time (e.g. http://mlflow:5000 in docker-compose.yml).
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    MLFLOW_DISABLE_AGENT_HINT=1 \
    STREAMLIT_BROWSER_GATHER_USAGE_STATS=false \
    EVENT_FINDER_RUNS_DIR=/app/runs \
    EVENT_FINDER_DB=/app/runs/event_finder.db \
    PORT=8501

RUN useradd --create-home --uid 10001 appuser
WORKDIR /app

COPY requirements-app.txt .
RUN pip install -r requirements-app.txt

COPY --chown=appuser app.py ./
COPY --chown=appuser .streamlit ./.streamlit
COPY --chown=appuser event_finder ./event_finder
COPY --chown=appuser ui ./ui
COPY --chown=appuser data ./data
# The committed scenario/eval results, so `python -m scenarios.runner` / evals can be inspected in the container.
COPY --chown=appuser scenarios ./scenarios
COPY --chown=appuser evals ./evals

# The SQLite demo DB and logs live in a writable directory owned by the app user (ephemeral unless mounted).
RUN mkdir -p /app/runs/logs && chown -R appuser:appuser /app/runs
USER appuser

# Render injects $PORT (10000 by default); plain `docker run` uses 8501.
EXPOSE 8501
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
  CMD python -c "import os,urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\",\"8501\")}/_stcore/health', timeout=4)"
CMD ["sh", "-c", "exec streamlit run app.py --server.port \"${PORT:-8501}\" --server.address 0.0.0.0 --server.headless true"]
