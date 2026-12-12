"""Observability: session activity, MLflow run link, and the tail of the app log."""
import pandas as pd
import streamlit as st

from event_finder import tracking
from ui import common as c

c.header("Observability", "Every user action runs through tracking.Activity: logged to runs/logs/app.log and, when enabled, traced in MLflow.")
act = c.activity()
uri = tracking.uri()
web = (c.mlflow_ui_url() or "") if uri else ""  # browser address (EVENT_FINDER_MLFLOW_PUBLIC_URL wins)


def experiment_link(path=""):
    """MLflow 3.x UI routes (hash router): /#/experiments/<id>/traces, /#/experiments/<id>/runs/<run id>."""
    return f"{web}/#/experiments/{act.experiment_id}{path}"


def trace_link(trace_id):
    # The experiment's Traces tab opens the trace drawer for ?selectedEvaluationId=<trace id> (MLflow 3.18 UI).
    return experiment_link(f"/traces?selectedEvaluationId={trace_id}") if trace_id and web and act.experiment_id else None


m1, m2, m3 = st.columns(3)
m1.metric("Actions this session", act.step)
m2.metric("Rule warnings / errors", sum(e["status"] != "ok" for e in act.events))
m3.metric("MLflow tracing", "on" if uri else "off")
if uri:
    if act.run_id:
        where = (f"[{act.name}]({experiment_link('/traces')})" if web else f"`{act.name}`")
        run = f"[`{act.run_id}`]({experiment_link(f'/runs/{act.run_id}')})" if web else f"`{act.run_id}`"
        st.markdown(f"Experiment {where} (id `{act.experiment_id}`) on `{uri}` · this session's run {run}")
        if web and web != uri.rstrip("/"):
            st.caption(f"Traces go to `{uri}`; links open the MLflow UI at {web} (EVENT_FINDER_MLFLOW_PUBLIC_URL).")
        st.caption("Each action below is one trace in that experiment, linked to the run.")
        if not web:
            st.caption("The tracking URI is not an HTTP server, so there are no links: set "
                       "EVENT_FINDER_MLFLOW_PUBLIC_URL to an MLflow UI address, or run `mlflow ui` "
                       f"against `{uri}` and open experiment `{act.name}`.")
    else:
        st.caption(f"Tracing to `{uri}`, experiment `{act.name}`. The MLflow run starts on the first action "
                   "(or the server was unreachable - see the log).")
else:
    st.caption("Offline mode: actions are only logged to runs/logs/app.log, so there are no trace IDs or MLflow links. "
               "Set MLFLOW_TRACKING_URI (for example `http://127.0.0.1:5056`, see `scripts/dev.sh up`) before "
               "starting Streamlit to record each action as an MLflow trace.")
st.markdown(f"**Session activity ID:** `{act.id}`")
a1, a2 = st.columns(2)
with a1:
    st.caption("MLflow: paste into the experiment's Traces search to see only this session's traces"
               + ("" if uri else " (once tracing is on)"))
    st.code(f"tags.activity_id = '{act.id}'", language="sql")
with a2:
    st.caption("Log: every line of this session")
    st.code(f"grep 'activity={act.id}' runs/logs/app.log", language="bash")

st.subheader("Session activity")
events = list(act.events)
if events:
    table = pd.DataFrame(events)[["step", "operation", "status", "latency_ms", "trace_id"]].iloc[::-1]
    columns = {"latency_ms": st.column_config.NumberColumn("latency (ms)", format="%.1f")}
    if web and act.experiment_id:
        table["trace"] = table["trace_id"].map(trace_link)
        table = table.drop(columns="trace_id")
        columns["trace"] = st.column_config.LinkColumn("trace (opens MLflow)", display_text=r"selectedEvaluationId=(.*)")
    st.dataframe(table, hide_index=True, width="stretch", column_config=columns)
else:
    st.info("No actions yet. Save a listing, connect, or ask the assistant.")

st.subheader("App log (tail)")
log = tracking.RUNS / "logs" / "app.log"
lines = st.slider("Lines", 10, 200, 40, step=10)
if log.exists():
    st.code("".join(log.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)[-lines:]) or "(empty)",
            language="log")
else:
    st.caption(f"{log} has not been written yet.")
