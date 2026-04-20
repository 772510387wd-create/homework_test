from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

ROOT_DIR = Path(__file__).resolve().parent.parent
LOG_DIR = Path(os.getenv("AGENT_LOG_DIR") or (ROOT_DIR / "logs"))
CANCEL_SUFFIX = os.getenv("AGENT_CANCEL_SUFFIX", ".cancel")
SESSION_ID_PATTERN = re.compile(r"^[a-zA-Z0-9-]{8,}$")

TERMINAL_EVENT_STATUS = {
    "final_decision": "completed",
    "turn_error": "failed",
    "turn_cancelled": "cancelled",
}

EVENT_PROGRESS_STAGE = {
    "turn_start": 5,
    "model_request": 20,
    "model_response": 35,
    "tool_call": 50,
    "tool_result": 60,
    "guard_tool_result": 70,
    "loop_warning": 75,
    "loop_hard_stop": 85,
    "tool_error_hard_stop": 85,
    "final_decision": 100,
    "turn_error": 100,
    "turn_cancelled": 100,
}

app = FastAPI(title="IT Agent Trace Dashboard")


class CancelRequest(BaseModel):
    reason: str = "cancelled_from_dashboard"


def _parse_iso8601(ts: str | None) -> datetime:
    if not ts:
        return datetime.fromtimestamp(0, tz=timezone.utc)
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return datetime.fromtimestamp(0, tz=timezone.utc)


def _validate_session_id(session_id: str) -> None:
    if not SESSION_ID_PATTERN.match(session_id):
        raise HTTPException(status_code=400, detail="invalid_session_id")


def _session_log_path(session_id: str) -> Path:
    _validate_session_id(session_id)
    return LOG_DIR / f"{session_id}.jsonl"


def _session_cancel_path(session_id: str) -> Path:
    _validate_session_id(session_id)
    return LOG_DIR / f"{session_id}{CANCEL_SUFFIX}"


def _event_summary(event: str, payload: dict[str, Any]) -> str:
    if event == "turn_start":
        return f"user_message={payload.get('user_message', '')}"
    if event == "model_request":
        return f"model={payload.get('model', '')}, input_count={payload.get('input_count', 0)}"
    if event == "model_response":
        return f"function_calls={payload.get('function_call_count', 0)}"
    if event == "tool_call":
        return f"{payload.get('tool_name', '')} call"
    if event == "tool_result":
        marker = "error" if payload.get("is_error") else "ok"
        return f"{payload.get('tool_name', '')} result ({marker})"
    if event == "guard_tool_result":
        return f"{payload.get('tool_name', '')} guard result"
    if event == "final_decision":
        return (
            f"status={payload.get('status', '')}, confidence={payload.get('confidence', '')}"
        )
    if event == "turn_error":
        return f"{payload.get('error_type', '')}: {payload.get('message', '')}"
    if event == "turn_cancelled":
        return f"stage={payload.get('stage', '')}, reason={payload.get('reason', '')}"
    return ""


def _read_records(log_path: Path) -> list[dict[str, Any]]:
    if not log_path.exists():
        return []
    records: list[dict[str, Any]] = []
    with log_path.open("r", encoding="utf-8") as f:
        for idx, raw_line in enumerate(f):
            line = raw_line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                records.append(
                    {
                        "index": idx,
                        "timestamp": None,
                        "event": "parse_error",
                        "payload": {"raw": line[:500]},
                        "summary": "parse_error",
                    }
                )
                continue
            event = str(record.get("event") or "unknown")
            payload = record.get("payload")
            if not isinstance(payload, dict):
                payload = {}
            ts = record.get("timestamp")
            records.append(
                {
                    "index": idx,
                    "timestamp": ts,
                    "event": event,
                    "payload": payload,
                    "summary": _event_summary(event, payload),
                }
            )
    return records


def _compute_progress(event_counts: dict[str, int], last_event: str) -> int:
    if last_event in TERMINAL_EVENT_STATUS:
        return 100

    weighted = 5
    weighted += min(20, event_counts.get("model_request", 0) * 10)
    weighted += min(20, event_counts.get("model_response", 0) * 10)
    weighted += min(25, event_counts.get("tool_call", 0) * 6)
    weighted += min(25, event_counts.get("tool_result", 0) * 6)
    weighted += min(10, event_counts.get("guard_tool_result", 0) * 5)
    stage_based = EVENT_PROGRESS_STAGE.get(last_event, 10)
    return max(min(weighted, 99), stage_based)


def _group_turns(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    turns: list[dict[str, Any]] = []
    current_turn: dict[str, Any] | None = None
    turn_index = 0

    for record in records:
        event = record["event"]
        payload = record["payload"]
        timestamp = record["timestamp"]

        if event == "turn_start":
            if current_turn and current_turn["status"] == "running":
                current_turn["status"] = "interrupted"
                current_turn["ended_at"] = timestamp
                current_turn["progress"] = 95
            turn_index += 1
            current_turn = {
                "turn_index": turn_index,
                "user_message": str(payload.get("user_message", "")),
                "started_at": timestamp,
                "ended_at": None,
                "status": "running",
                "final_status": None,
                "confidence": None,
                "progress": EVENT_PROGRESS_STAGE["turn_start"],
                "event_counts": {},
                "events": [],
            }
            turns.append(current_turn)

        if current_turn is None:
            continue

        event_counts = current_turn["event_counts"]
        event_counts[event] = event_counts.get(event, 0) + 1

        current_turn["events"].append(
            {
                "index": record["index"],
                "timestamp": timestamp,
                "event": event,
                "summary": record["summary"],
                "payload": payload,
            }
        )

        current_turn["progress"] = _compute_progress(event_counts, event)

        if event == "final_decision":
            current_turn["status"] = TERMINAL_EVENT_STATUS[event]
            current_turn["final_status"] = payload.get("status")
            current_turn["confidence"] = payload.get("confidence")
            current_turn["ended_at"] = timestamp
            current_turn["progress"] = 100
        elif event in {"turn_error", "turn_cancelled"}:
            current_turn["status"] = TERMINAL_EVENT_STATUS[event]
            current_turn["ended_at"] = timestamp
            current_turn["progress"] = 100

    return turns


def _session_status(turns: list[dict[str, Any]], has_cancel_flag: bool) -> str:
    if not turns:
        return "idle"
    if any(turn["status"] == "running" for turn in turns):
        return "cancel_requested" if has_cancel_flag else "running"
    latest = turns[-1]["status"]
    if latest == "completed":
        return str(turns[-1].get("final_status") or "completed")
    return latest


def _session_progress(turns: list[dict[str, Any]]) -> int:
    if not turns:
        return 0
    for turn in reversed(turns):
        if turn["status"] == "running":
            return int(turn["progress"])
    return int(turns[-1]["progress"])


def _build_session_payload(session_id: str) -> dict[str, Any]:
    log_path = _session_log_path(session_id)
    records = _read_records(log_path)
    turns = _group_turns(records)
    has_cancel_flag = _session_cancel_path(session_id).exists()

    session_started = next((r for r in records if r["event"] == "session_started"), None)
    started_payload = session_started["payload"] if session_started else {}
    started_at = session_started["timestamp"] if session_started else None
    updated_at = records[-1]["timestamp"] if records else None

    return {
        "session_id": session_id,
        "user_id": started_payload.get("user_id"),
        "model": started_payload.get("model"),
        "log_path": str(log_path),
        "started_at": started_at,
        "updated_at": updated_at,
        "status": _session_status(turns, has_cancel_flag),
        "progress": _session_progress(turns),
        "turn_count": len(turns),
        "turns_running": sum(1 for t in turns if t["status"] == "running"),
        "has_cancel_flag": has_cancel_flag,
        "turns": turns,
        "events": records,
    }


def _list_session_ids() -> list[str]:
    if not LOG_DIR.exists():
        return []
    return [path.stem for path in LOG_DIR.glob("*.jsonl")]


@app.get("/", response_class=HTMLResponse)
def dashboard_page() -> str:
    return DASHBOARD_HTML


@app.get("/api/sessions")
def list_sessions() -> dict[str, Any]:
    sessions = [_build_session_payload(session_id) for session_id in _list_session_ids()]
    sessions.sort(
        key=lambda s: _parse_iso8601(s["updated_at"]),
        reverse=True,
    )
    compact = [
        {
            "session_id": s["session_id"],
            "user_id": s["user_id"],
            "model": s["model"],
            "started_at": s["started_at"],
            "updated_at": s["updated_at"],
            "status": s["status"],
            "progress": s["progress"],
            "turn_count": s["turn_count"],
            "turns_running": s["turns_running"],
            "has_cancel_flag": s["has_cancel_flag"],
        }
        for s in sessions
    ]
    return {"sessions": compact}


@app.get("/api/sessions/{session_id}")
def get_session_detail(session_id: str) -> dict[str, Any]:
    log_path = _session_log_path(session_id)
    if not log_path.exists():
        raise HTTPException(status_code=404, detail="session_not_found")
    payload = _build_session_payload(session_id)
    return payload


@app.post("/api/sessions/{session_id}/cancel")
def request_cancel(session_id: str, req: CancelRequest) -> dict[str, Any]:
    log_path = _session_log_path(session_id)
    if not log_path.exists():
        raise HTTPException(status_code=404, detail="session_not_found")
    cancel_path = _session_cancel_path(session_id)
    cancel_path.parent.mkdir(parents=True, exist_ok=True)
    cancel_payload = {
        "session_id": session_id,
        "reason": req.reason,
        "requested_at": datetime.now(timezone.utc).isoformat(),
    }
    cancel_path.write_text(json.dumps(cancel_payload, ensure_ascii=False), encoding="utf-8")
    return {"ok": True, "cancel_path": str(cancel_path), "payload": cancel_payload}


@app.delete("/api/sessions/{session_id}/cancel")
def clear_cancel(session_id: str) -> dict[str, Any]:
    cancel_path = _session_cancel_path(session_id)
    if cancel_path.exists():
        cancel_path.unlink()
        return {"ok": True, "cleared": True}
    return {"ok": True, "cleared": False}


DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>IT Agent Trace Dashboard</title>
  <style>
    :root {
      --bg: #f4f7fb;
      --surface: #ffffff;
      --surface-2: #eef3f9;
      --ink: #122236;
      --muted: #5f7189;
      --line: #d4deea;
      --ok: #1f9d66;
      --warn: #d88b17;
      --bad: #c53f3f;
      --run: #1a73c9;
      --cancel: #64748b;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: "Segoe UI", "SF Pro Text", "Noto Sans", sans-serif;
      color: var(--ink);
      background:
        radial-gradient(circle at 10% 10%, #d9ecff 0%, rgba(217,236,255,0) 35%),
        radial-gradient(circle at 90% 0%, #ffe9cf 0%, rgba(255,233,207,0) 28%),
        var(--bg);
      min-height: 100vh;
    }
    .layout {
      display: grid;
      grid-template-columns: 340px 1fr;
      min-height: 100vh;
      gap: 14px;
      padding: 14px;
    }
    .panel {
      background: var(--surface);
      border: 1px solid var(--line);
      border-radius: 16px;
      box-shadow: 0 8px 22px rgba(18, 34, 54, 0.06);
      overflow: hidden;
    }
    .left-header,
    .right-header {
      padding: 14px 16px;
      border-bottom: 1px solid var(--line);
      background: linear-gradient(180deg, #ffffff 0%, #f7fafd 100%);
    }
    .left-header h2,
    .right-header h2 {
      margin: 0;
      font-size: 15px;
      letter-spacing: 0.4px;
      text-transform: uppercase;
    }
    .left-header p,
    .right-header p {
      margin: 6px 0 0;
      color: var(--muted);
      font-size: 12px;
    }
    .session-list {
      max-height: calc(100vh - 92px);
      overflow: auto;
      padding: 10px;
    }
    .session-item {
      border: 1px solid var(--line);
      border-radius: 12px;
      padding: 10px;
      margin-bottom: 10px;
      cursor: pointer;
      background: #fcfdff;
      transition: transform 0.12s ease, box-shadow 0.12s ease;
    }
    .session-item:hover {
      transform: translateY(-1px);
      box-shadow: 0 6px 16px rgba(18, 34, 54, 0.08);
    }
    .session-item.active {
      border-color: #97bce4;
      background: #f2f8ff;
    }
    .session-top {
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 7px;
      gap: 10px;
    }
    .sid {
      font-family: Consolas, "Courier New", monospace;
      font-size: 12px;
      color: #2a405b;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .meta {
      color: var(--muted);
      font-size: 12px;
      margin-top: 3px;
    }
    .badge {
      display: inline-block;
      padding: 2px 9px;
      border-radius: 999px;
      font-size: 11px;
      color: #fff;
      white-space: nowrap;
    }
    .status-running { background: var(--run); }
    .status-cancel_requested { background: var(--cancel); }
    .status-resolved, .status-completed { background: var(--ok); }
    .status-escalated, .status-failed, .status-failed { background: var(--bad); }
    .status-ongoing, .status-idle, .status-interrupted { background: var(--warn); }
    .status-cancelled { background: var(--cancel); }
    .bar-wrap {
      margin-top: 8px;
      width: 100%;
      height: 8px;
      border-radius: 999px;
      background: var(--surface-2);
      overflow: hidden;
    }
    .bar-fill {
      height: 100%;
      background: linear-gradient(90deg, #2c8be6 0%, #2cc1a0 100%);
    }
    .right {
      display: flex;
      flex-direction: column;
      min-width: 0;
    }
    .toolbar {
      padding: 12px 16px;
      border-bottom: 1px solid var(--line);
      display: flex;
      align-items: center;
      gap: 10px;
      flex-wrap: wrap;
      background: #fbfdff;
    }
    .toolbar input {
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 7px 10px;
      min-width: 220px;
      font-size: 13px;
    }
    .toolbar button {
      border: 0;
      border-radius: 9px;
      padding: 8px 12px;
      font-size: 13px;
      cursor: pointer;
    }
    .btn-cancel { background: #d65252; color: #fff; }
    .btn-clear { background: #5f7189; color: #fff; }
    .btn-refresh { background: #1a73c9; color: #fff; }
    .hint { color: var(--muted); font-size: 12px; }
    .content {
      overflow: auto;
      max-height: calc(100vh - 154px);
      padding: 12px 16px 18px;
    }
    .session-summary {
      background: #fcfdff;
      border: 1px solid var(--line);
      border-radius: 12px;
      padding: 12px;
      margin-bottom: 12px;
    }
    .summary-grid {
      display: grid;
      grid-template-columns: repeat(5, minmax(120px, 1fr));
      gap: 10px;
      margin-top: 8px;
    }
    .metric {
      background: #f5f8fc;
      border: 1px solid var(--line);
      border-radius: 10px;
      padding: 8px 10px;
    }
    .metric .k { font-size: 11px; color: var(--muted); }
    .metric .v { font-size: 15px; font-weight: 600; margin-top: 3px; }
    .turn {
      border: 1px solid var(--line);
      border-radius: 12px;
      background: #fff;
      margin-bottom: 12px;
      overflow: hidden;
    }
    .turn-head {
      padding: 10px 12px;
      border-bottom: 1px solid var(--line);
      background: #f8fbff;
      display: flex;
      justify-content: space-between;
      gap: 12px;
      align-items: center;
    }
    .turn-title {
      font-weight: 600;
      font-size: 14px;
    }
    .turn-msg {
      margin-top: 6px;
      color: var(--muted);
      font-size: 12px;
      white-space: pre-wrap;
      word-break: break-word;
    }
    .turn-body {
      padding: 8px 12px 10px;
    }
    .timeline {
      width: 100%;
      border-collapse: collapse;
      font-size: 12px;
    }
    .timeline th,
    .timeline td {
      border-bottom: 1px solid #ecf1f7;
      text-align: left;
      vertical-align: top;
      padding: 7px 6px;
    }
    .timeline th {
      color: var(--muted);
      font-weight: 600;
      background: #fbfdff;
    }
    .event-name {
      font-family: Consolas, "Courier New", monospace;
      color: #233954;
    }
    details.payload {
      cursor: pointer;
    }
    details.payload summary {
      color: #2b6cb0;
      user-select: none;
    }
    .payload-pre {
      margin: 6px 0 0;
      max-height: 260px;
      overflow: auto;
      background: #f6f9fd;
      border: 1px solid #dde6f2;
      border-radius: 8px;
      padding: 8px;
      font-family: Consolas, "Courier New", monospace;
      font-size: 11px;
      line-height: 1.4;
      white-space: pre-wrap;
      word-break: break-word;
    }
    .final-reply {
      margin-top: 8px;
      padding: 8px 10px;
      border: 1px solid #dbe6f3;
      border-radius: 8px;
      background: #f7fbff;
      color: #26405f;
      font-size: 12px;
      white-space: pre-wrap;
      word-break: break-word;
    }
    .empty {
      padding: 24px;
      border: 1px dashed var(--line);
      border-radius: 12px;
      color: var(--muted);
      text-align: center;
    }
    @media (max-width: 1100px) {
      .layout { grid-template-columns: 1fr; }
      .session-list { max-height: 280px; }
      .summary-grid { grid-template-columns: repeat(2, minmax(120px, 1fr)); }
      .content { max-height: none; }
    }
  </style>
</head>
<body>
  <div class="layout">
    <section class="panel">
      <div class="left-header">
        <h2>Sessions</h2>
        <p>Auto refresh every 3 seconds (smart diff rendering)</p>
      </div>
      <div id="sessionList" class="session-list"></div>
    </section>

    <section class="panel right">
      <div class="right-header">
        <h2>Execution Trace</h2>
        <p>Track flow, status, progress, and cancel running work</p>
      </div>
      <div class="toolbar">
        <input id="cancelReason" value="cancelled_from_dashboard" />
        <button class="btn-cancel" id="cancelBtn">Cancel Execution</button>
        <button class="btn-clear" id="clearBtn">Clear Cancel Flag</button>
        <button class="btn-refresh" id="refreshBtn">Refresh Now</button>
        <span id="toolbarHint" class="hint"></span>
      </div>
      <div class="content" id="content"></div>
    </section>
  </div>

  <script>
    const POLL_INTERVAL_MS = 3000;

    const state = {
      selectedSessionId: null,
      sessions: [],
      timer: null,
      sessionsSignature: "",
      detailSignature: "",
      isPolling: false,
    };

    function esc(str) {
      return String(str ?? "")
        .replaceAll("&", "&amp;")
        .replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;");
    }

    function fmt(ts) {
      if (!ts) return "-";
      const d = new Date(ts);
      if (Number.isNaN(d.getTime())) return ts;
      return d.toLocaleString();
    }

    function statusClass(status) {
      return "status-" + String(status || "idle").toLowerCase();
    }

    function prettyPayload(payload) {
      try {
        return JSON.stringify(payload ?? {}, null, 2);
      } catch {
        return String(payload ?? "");
      }
    }

    function buildSessionsSignature(sessions) {
      return JSON.stringify((sessions || []).map((s) => [
        s.session_id,
        s.updated_at,
        s.status,
        s.progress,
        s.turn_count,
        s.turns_running,
        s.has_cancel_flag,
      ]));
    }

    function buildDetailSignature(data) {
      const events = Array.isArray(data?.events) ? data.events : [];
      const turns = Array.isArray(data?.turns) ? data.turns : [];
      const lastEvent = events.length ? events[events.length - 1] : null;
      return JSON.stringify({
        session_id: data?.session_id || "",
        updated_at: data?.updated_at || "",
        status: data?.status || "",
        progress: data?.progress || 0,
        turn_count: data?.turn_count || 0,
        has_cancel_flag: !!data?.has_cancel_flag,
        event_count: events.length,
        last_event: lastEvent
          ? [lastEvent.index, lastEvent.timestamp, lastEvent.event]
          : null,
        turn_marks: turns.slice(-4).map((turn) => [
          turn.turn_index,
          turn.status,
          turn.progress,
          turn.ended_at,
          Array.isArray(turn.events) ? turn.events.length : 0,
        ]),
      });
    }

    function preserveScroll(containerId, renderFn) {
      const node = document.getElementById(containerId);
      const previousTop = node ? node.scrollTop : 0;
      renderFn();
      const refreshed = document.getElementById(containerId);
      if (refreshed) {
        refreshed.scrollTop = previousTop;
      }
    }

    async function fetchJson(url, options = {}) {
      const res = await fetch(url, options);
      if (!res.ok) {
        const txt = await res.text();
        throw new Error(`HTTP ${res.status}: ${txt}`);
      }
      return await res.json();
    }

    function renderSessionList() {
      const root = document.getElementById("sessionList");
      if (!state.sessions.length) {
        root.innerHTML = '<div class="empty">No session logs found in logs/*.jsonl</div>';
        return;
      }
      root.innerHTML = state.sessions.map((s) => {
        const active = s.session_id === state.selectedSessionId ? "active" : "";
        return `
          <div class="session-item ${active}" data-session-id="${esc(s.session_id)}">
            <div class="session-top">
              <div class="sid">${esc(s.session_id)}</div>
              <span class="badge ${statusClass(s.status)}">${esc(s.status)}</span>
            </div>
            <div class="meta">user: ${esc(s.user_id || "-")} | model: ${esc(s.model || "-")}</div>
            <div class="meta">updated: ${esc(fmt(s.updated_at))}</div>
            <div class="meta">turns: ${esc(s.turn_count)} | running: ${esc(s.turns_running)}</div>
            <div class="bar-wrap"><div class="bar-fill" style="width:${Math.max(0, Math.min(100, s.progress || 0))}%"></div></div>
          </div>
        `;
      }).join("");

      root.querySelectorAll(".session-item").forEach((node) => {
        node.addEventListener("click", () => {
          state.selectedSessionId = node.dataset.sessionId;
          state.detailSignature = "";
          preserveScroll("sessionList", () => renderSessionList());
          refreshDetail();
        });
      });
    }

    function renderDetail(data) {
      const root = document.getElementById("content");
      const hint = document.getElementById("toolbarHint");
      hint.textContent = `selected: ${data.session_id} | status: ${data.status} | progress: ${data.progress}%`;

      const summaryHtml = `
        <div class="session-summary">
          <div><strong>Session</strong> <span class="badge ${statusClass(data.status)}">${esc(data.status)}</span></div>
          <div class="meta">id: ${esc(data.session_id)}</div>
          <div class="meta">log: ${esc(data.log_path)}</div>
          <div class="summary-grid">
            <div class="metric"><div class="k">User</div><div class="v">${esc(data.user_id || "-")}</div></div>
            <div class="metric"><div class="k">Model</div><div class="v">${esc(data.model || "-")}</div></div>
            <div class="metric"><div class="k">Turns</div><div class="v">${esc(data.turn_count)}</div></div>
            <div class="metric"><div class="k">Updated</div><div class="v">${esc(fmt(data.updated_at))}</div></div>
            <div class="metric"><div class="k">Cancel Flag</div><div class="v">${data.has_cancel_flag ? "yes" : "no"}</div></div>
          </div>
          <div class="bar-wrap" style="margin-top:10px;"><div class="bar-fill" style="width:${Math.max(0, Math.min(100, data.progress || 0))}%"></div></div>
        </div>
      `;

      if (!data.turns.length) {
        root.innerHTML = summaryHtml + '<div class="empty">No turn events found yet.</div>';
        return;
      }

      const turnsHtml = data.turns.map((turn) => {
        const badge = `<span class="badge ${statusClass(turn.status)}">${esc(turn.status)}</span>`;
        const finalEvent = (turn.events || []).find((ev) => ev.event === "final_decision");
        const finalReply = finalEvent?.payload?.reply ? String(finalEvent.payload.reply) : "";
        const rows = turn.events.map((ev) => `
          <tr>
            <td>${esc(fmt(ev.timestamp))}</td>
            <td class="event-name">${esc(ev.event)}</td>
            <td>${esc(ev.summary || "")}</td>
            <td>
              <details class="payload">
                <summary>view</summary>
                <pre class="payload-pre">${esc(prettyPayload(ev.payload))}</pre>
              </details>
            </td>
          </tr>
        `).join("");
        const finalState = turn.final_status ? ` | final=${esc(turn.final_status)}` : "";
        const conf = turn.confidence === null || turn.confidence === undefined ? "" : ` | confidence=${esc(turn.confidence)}`;
        return `
          <article class="turn">
            <div class="turn-head">
              <div>
                <div class="turn-title">Turn #${esc(turn.turn_index)} ${badge}</div>
                <div class="turn-msg">${esc(turn.user_message || "")}</div>
              </div>
              <div class="meta">
                start: ${esc(fmt(turn.started_at))}<br/>
                end: ${esc(fmt(turn.ended_at))}<br/>
                progress: ${esc(turn.progress)}%${finalState}${conf}
              </div>
            </div>
            ${finalReply ? `<div class="final-reply"><strong>Final Reply:</strong><br/>${esc(finalReply)}</div>` : ""}
            <div class="turn-body">
              <div class="bar-wrap"><div class="bar-fill" style="width:${Math.max(0, Math.min(100, turn.progress || 0))}%"></div></div>
              <table class="timeline">
                <thead><tr><th>Time</th><th>Event</th><th>Summary</th><th>Payload</th></tr></thead>
                <tbody>${rows}</tbody>
              </table>
            </div>
          </article>
        `;
      }).join("");

      root.innerHTML = summaryHtml + turnsHtml;
    }

    async function refreshSessions() {
      try {
        const data = await fetchJson("/api/sessions");
        const nextSessions = data.sessions || [];
        const nextSignature = buildSessionsSignature(nextSessions);
        const selectedBefore = state.selectedSessionId;

        state.sessions = nextSessions;
        if (!state.selectedSessionId && state.sessions.length) {
          state.selectedSessionId = state.sessions[0].session_id;
        }
        if (state.selectedSessionId && !state.sessions.some((s) => s.session_id === state.selectedSessionId)) {
          state.selectedSessionId = state.sessions.length ? state.sessions[0].session_id : null;
        }

        const selectedChanged = selectedBefore !== state.selectedSessionId;
        if (selectedChanged) {
          state.detailSignature = "";
        }

        if (nextSignature !== state.sessionsSignature || selectedChanged) {
          preserveScroll("sessionList", () => renderSessionList());
          state.sessionsSignature = nextSignature;
        }
      } catch (err) {
        document.getElementById("toolbarHint").textContent = `list error: ${err.message}`;
      }
    }

    async function refreshDetail() {
      if (!state.selectedSessionId) {
        if (state.detailSignature !== "__empty__") {
          document.getElementById("content").innerHTML = '<div class="empty">Select a session to inspect details.</div>';
          state.detailSignature = "__empty__";
        }
        return;
      }
      try {
        const data = await fetchJson(`/api/sessions/${state.selectedSessionId}`);
        const nextSignature = buildDetailSignature(data);
        if (nextSignature === state.detailSignature) {
          const hint = document.getElementById("toolbarHint");
          hint.textContent = `selected: ${data.session_id} | status: ${data.status} | progress: ${data.progress}%`;
          return;
        }
        preserveScroll("content", () => renderDetail(data));
        state.detailSignature = nextSignature;
      } catch (err) {
        state.detailSignature = "";
        document.getElementById("content").innerHTML = `<div class="empty">${esc(err.message)}</div>`;
      }
    }

    async function doCancel() {
      if (!state.selectedSessionId) return;
      const reason = document.getElementById("cancelReason").value || "cancelled_from_dashboard";
      await fetchJson(`/api/sessions/${state.selectedSessionId}/cancel`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ reason }),
      });
      state.sessionsSignature = "";
      state.detailSignature = "";
      await refreshSessions();
      await refreshDetail();
    }

    async function clearCancel() {
      if (!state.selectedSessionId) return;
      await fetchJson(`/api/sessions/${state.selectedSessionId}/cancel`, { method: "DELETE" });
      state.sessionsSignature = "";
      state.detailSignature = "";
      await refreshSessions();
      await refreshDetail();
    }

    document.getElementById("cancelBtn").addEventListener("click", async () => {
      try {
        await doCancel();
      } catch (err) {
        document.getElementById("toolbarHint").textContent = `cancel error: ${err.message}`;
      }
    });

    document.getElementById("clearBtn").addEventListener("click", async () => {
      try {
        await clearCancel();
      } catch (err) {
        document.getElementById("toolbarHint").textContent = `clear error: ${err.message}`;
      }
    });

    document.getElementById("refreshBtn").addEventListener("click", async () => {
      state.sessionsSignature = "";
      state.detailSignature = "";
      await refreshSessions();
      await refreshDetail();
    });

    async function pollOnce() {
      if (state.isPolling || document.hidden) {
        return;
      }
      state.isPolling = true;
      try {
        await refreshSessions();
        await refreshDetail();
      } finally {
        state.isPolling = false;
      }
    }

    async function boot() {
      await pollOnce();
      document.addEventListener("visibilitychange", () => {
        if (!document.hidden) {
          pollOnce();
        }
      });
      state.timer = setInterval(pollOnce, POLL_INTERVAL_MS);
    }

    boot();
  </script>
</body>
</html>
"""
