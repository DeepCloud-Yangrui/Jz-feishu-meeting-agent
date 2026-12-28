"""Pure stage transitions. The poller persists changes and owns model execution."""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any


ACTIONS = {
    "ACTIVE": {"close", "rename", "context"},
    "CLOSED": {"review", "reopen", "rename", "context"},
    "REVIEWED": {"next", "reopen", "rename", "context", "send"},
}
MODEL_ACTIONS = {"review", "summary", "questions"}
MAX_CARRYOVER_CHARS = 6000


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_stage(index, title="", background=""):
    return {
        "stage_id": uuid.uuid4().hex, "stage_index": index,
        "title": title or f"阶段 {index}", "status": "ACTIVE",
        "started_at": now_iso(), "ended_at": None, "closed_at": None,
        "transcript": [], "working_context": [], "context_summary": "",
        "carryover_context": background, "review_status": "PENDING",
        "review": None, "review_error": None, "compression_count": 0,
    }


def get_current_stage(state: dict[str, Any]) -> dict[str, Any]:
    current = state["stages"][-1]
    if current["stage_id"] != state["current_stage_id"]:
        raise ValueError("会议阶段索引不一致，请核对状态文件")
    return current


def sync_legacy_context_fields(state):
    stage = get_current_stage(state)
    for key in ("context_summary", "compression_count"):
        state[key] = stage[key]
    state["meeting_context"] = stage["working_context"]


def initialize_stage_state(state):
    if not state.get("stages"):
        first = new_stage(1)
        first["started_at"] = state.get("created_at") or first["started_at"]
        first["context_summary"] = state.get("context_summary") or ""
        first["compression_count"] = state.get("compression_count", 0)
        state["stages"] = [first]
        state["current_stage_id"] = first["stage_id"]
        append_stage_texts(state, list(state.get("meeting_context") or []))
    state.setdefault("revision", 0)
    state.setdefault("pending_stage_texts", [])
    state.setdefault("meeting_context_info", "")
    state.setdefault("last_control_result", None)
    sync_legacy_context_fields(state)
    return state


def timestamp(value):
    """Accept ISO times and epoch seconds, ms, µs or ns."""
    if value is None:
        return None
    try:
        t = float(value)
        for _ in range(3):
            if t < 1e11:
                break
            t /= 1000
        return t if 1e9 <= t < 1e11 else None
    except (ValueError, TypeError, OverflowError):
        try:
            t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            return t.timestamp() if t.tzinfo else None
        except (ValueError, OSError, OverflowError):
            return None


def append_stage_texts(state, texts, source_event_id=None, observed_at=None,
                       event_time=None, speaker=None, message_type=None):
    stage = get_current_stage(state)
    at = timestamp(event_time)
    previous_end = timestamp(state["stages"][-2].get("ended_at")) if len(state["stages"]) > 1 else None
    for text in texts:
        if not isinstance(text, str) or not text.strip():
            continue
        row = {"segment_id": uuid.uuid4().hex, "source_event_id": source_event_id,
               "text": text, "observed_at": observed_at or now_iso(),
               "event_time": event_time, "speaker": speaker, "message_type": message_type}
        boundary = timestamp(stage.get("ended_at")) or previous_end
        if at and boundary and at <= boundary:
            # A late event for a frozen stage must never leak into the next.
            state.setdefault("late_segments", []).append(row)
        elif stage["status"] == "ACTIVE":
            stage["transcript"].append(row)
            stage["working_context"].append(text)
        else:
            state.setdefault("pending_stage_texts", []).append(row)
    sync_legacy_context_fields(state)


def build_carryover_context(state):
    """Prefer recent structured facts. Never splice the raw response or transcript."""
    lines = []
    remaining = MAX_CARRYOVER_CHARS
    for stage in reversed(state["stages"]):
        review = stage.get("review") or {}
        if not review:
            continue
        entries = [("结论", review.get("decisions")), ("待解决", review.get("unresolved_items")),
                   ("任务", review.get("action_items")), ("风险", review.get("risks")),
                   ("概述", [review.get("overview")])]
        section = []
        for label, items in entries:
            for item in items or []:
                if not item:
                    continue
                value = json.dumps(item, ensure_ascii=False) if isinstance(item, dict) else str(item)
                line = f"{stage['title']} · {label} {value[:600]}"
                if len(line) + 1 <= remaining:
                    section.append(line)
                    remaining -= len(line) + 1
        lines[0:0] = section
        if remaining < 30:
            break
    return "\n".join(lines)


def validate_command(state, command):
    stage = get_current_stage(state)
    if command.get("meeting_id", state["meeting_id"]) != state["meeting_id"]:
        raise ValueError("会议不匹配")
    if (command.get("stage_id", stage["stage_id"]) != stage["stage_id"]
            or command.get("revision", state["revision"]) != state["revision"]):
        raise ValueError("阶段已变化，请刷新后重试")
    action = command["action"]
    if action not in ACTIONS.get(stage["status"], set()):
        raise ValueError("当前阶段不支持该操作")
    payload = command.get("payload") or {}
    if action in MODEL_ACTIONS and state.get("mode") == "observe":
        raise ValueError("观察模式不调用模型，请切换至 llm 模式")
    if action in ("next", "rename"):
        title = payload.get("title", "")
        if not isinstance(title, str) or len(title.strip()) > 80 or (action == "rename" and not title.strip()):
            raise ValueError("阶段名称应为 1 至 80 个字符")
    if action == "context":
        info = payload.get("info")
        if not isinstance(info, str) or len(info) > 1200:
            raise ValueError("会议信息最多 1200 字")


def record_result(state, command, error=None):
    state["revision"] += 1
    state["last_control_result"] = {
        "command_id": command["command_id"], "action": command["action"],
        "ok": not error, "error": error, "completed_at": now_iso(),
        "stage_id": state["current_stage_id"],
    }
    sync_legacy_context_fields(state)


def transition(state, command):
    """Apply a validated operation. Return True when a model job must follow."""
    validate_command(state, command)
    stage = get_current_stage(state)
    action = command["action"]
    payload = command.get("payload") or {}
    if action == "close":
        stage.update(status="CLOSED", ended_at=command.get("created_at") or now_iso(),
                     closed_at=now_iso(), review_status="PENDING")
    elif action in MODEL_ACTIONS:
        stage.update(status="REVIEWING", review_status="RUNNING", review_error=None)
        state["review_job"] = command
        state["revision"] += 1
        return True
    elif action == "rename":
        stage["title"] = payload["title"].strip()
    elif action == "context":
        state["meeting_context_info"] = payload["info"].strip()
    elif action in ("next", "reopen"):
        if action == "next":
            stage["status"] = "NEXT_STARTED"
            stage = new_stage(len(state["stages"]) + 1, payload.get("title", "").strip(),
                              build_carryover_context(state))
            state["stages"].append(stage)
            state["current_stage_id"] = stage["stage_id"]
        else:
            stage.update(status="ACTIVE", ended_at=None, closed_at=None, review=None,
                         review_error=None, review_status="PENDING")
            stage.pop("failed_output", None)
        pending = state["pending_stage_texts"]
        stage["transcript"].extend(pending)
        stage["working_context"].extend(row["text"] for row in pending)
        state["pending_stage_texts"] = []
    record_result(state, command)
    return False


def finish_review(state, result=None, error=None):
    command = state.pop("review_job")
    stage = get_current_stage(state)
    if error is not None:
        message = str(error) or "复盘失败，请重试"
        stage.update(status="REVIEWED" if stage.get("review") else "CLOSED",
                     review_status="FAILED", review_error=message,
                     failed_output=getattr(error, "raw_output", ""))
    else:
        message = None
        stage.update(status="REVIEWED", review_status="COMPLETED", review=result, review_error=None)
        stage.pop("failed_output", None)
    record_result(state, command, message)

