"""Pure stage transitions. The poller persists changes and owns model execution."""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any


ACTIONS = {
    "ACTIVE": {"close", "rename", "context"},
    "CLOSED": {"review", "reopen", "rename", "context"},
    "REVIEWED": {"next", "reopen", "rename", "context", "summary", "questions", "send"},
}
MODEL_ACTIONS = {"review", "summary", "questions"}
MAX_CARRYOVER_CHARS = 6000
MAX_REPLY_CHARS = 180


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
        "send_history": [], "send_id": None, "send_error": None,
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
    state.setdefault("mode", "observe")
    state.setdefault("meeting_no", None)
    state.setdefault("revision", 0)
    state.setdefault("pending_stage_texts", [])
    state.setdefault("late_segments", [])
    state.setdefault("meeting_context_info", "")
    for key in ("pending_command", "review_job", "send_job", "last_control_result", "last_poll_at"):
        state.setdefault(key, None)
    if not state.get("stages"):
        first = new_stage(1)
        first["started_at"] = state.get("created_at") or first["started_at"]
        first["context_summary"] = state.get("context_summary") or ""
        first["compression_count"] = state.get("compression_count", 0)
        state["stages"] = [first]
        state["current_stage_id"] = first["stage_id"]
        append_stage_texts(state, state.get("meeting_context", state.get("recent_texts")) or [])
    state.setdefault("current_stage_id", state["stages"][-1]["stage_id"])
    current = get_current_stage(state)
    last = state.get("last_control_result") or {}
    for stage in state["stages"]:
        if "send_history" not in stage:
            stage["send_history"] = []
            review = stage.get("review") or {}
            if review.get("sent_message"):
                # A legacy automatic send may have used a different message format.
                stage["send_history"].append({
                    **_delivery_result(review.get("send_result")),
                    "text": send_preview(stage), "sent_message": review["sent_message"],
                })
            elif (stage is current and stage.get("status") == "REVIEWED"
                  and last.get("action") == "send" and last.get("ok")
                  and last.get("stage_id", stage["stage_id"]) == stage["stage_id"]):
                # The first control page saved only the most recent send receipt.
                stage["send_history"].append({
                    **_delivery_result(last.get("result")), "text": send_preview(stage),
                    "command_id": last.get("command_id"), "completed_at": last.get("completed_at"),
                })
            _sync_send_fields(stage)
    current.setdefault("context_summary", state.get("context_summary") or "")
    current.setdefault("compression_count", state.get("compression_count", 0))
    current.setdefault("working_context", state.get("meeting_context") or [])
    current.setdefault("transcript", [])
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


def send_preview(stage):
    """Return the exact text that the sender will pass to Feishu."""
    review = stage.get("review") or {}
    overview = str(review.get("overview") or "").strip()
    if not overview:
        return ""
    lines = ["阶段总结：" + overview]
    for item in review.get("questions") or []:
        question = item.get("question") if isinstance(item, dict) else item
        if isinstance(question, str) and question.strip():
            lines.append("待确认：" + question.strip())
    text = "\n".join(lines)
    return text if len(text) <= MAX_REPLY_CHARS else text[:MAX_REPLY_CHARS - 1] + "…"


def _latest_send(stage):
    # A regenerated review can return to a previously sent version.
    text = send_preview(stage)
    return next((row for row in reversed(stage.get("send_history", []))
                 if row["text"] == text), {})


def send_status(stage):
    return _latest_send(stage).get("status")


def _sync_send_fields(stage):
    latest = _latest_send(stage)
    stage.update(send_id=latest.get("send_id"), send_error=latest.get("error"))


def _response_id(result, nested=False):
    if isinstance(result, dict):
        keys = ("message_id", "action_id", "id") if nested else ("message_id", "action_id")
        for key in keys:
            value = result.get(key)
            if type(value) in (str, int) and value and str(value).strip():
                return str(value).strip()
        for key in ("data", "message", "action"):
            value = _response_id(result.get(key), nested=key in ("message", "action"))
            if value:
                return value
    return None


def _delivery_result(result, error=None, unknown=False):
    """A local request identifier is not a Feishu delivery receipt."""
    send_id = _response_id(result)
    rejected = error is not None
    if isinstance(result, dict):
        for part in (result, result.get("data")):
            if isinstance(part, dict) and (part.get("ok") is False or part.get("success") is False
                                           or part.get("code") not in (None, 0, "0")):
                rejected = True
    if unknown or (not rejected and not send_id):
        return dict(status="UNKNOWN", send_id=None, error="无法确认是否送达，请查看会议聊天记录。")
    if rejected:
        return dict(status="FAILED", send_id=send_id, error="发送失败，请检查飞书连接和权限后重试。")
    return dict(status="SENT", send_id=send_id, error=None)


def validate_command(state, command):
    stage = get_current_stage(state)
    if not command.get("meeting_id") or command["meeting_id"] != state["meeting_id"]:
        raise ValueError("会议不匹配")
    if (command.get("stage_id") != stage["stage_id"]
            or type(command.get("revision")) is not int or command["revision"] != state["revision"]):
        raise ValueError("阶段已变化，请刷新后重试")
    if state.get("review_job") or state.get("send_job"):
        raise ValueError("当前操作尚未完成，请稍后重试")
    action = command.get("action")
    if not isinstance(action, str) or action not in ACTIONS.get(stage["status"], set()):
        raise ValueError("当前阶段不支持该操作")
    payload = command.get("payload", {})
    if not isinstance(payload, dict):
        raise ValueError("操作参数格式无效")
    if (action in MODEL_ACTIONS or action == "send") and state.get("mode") != "llm":
        raise ValueError("观察模式不调用模型或发送消息，请切换至 llm 模式")
    if action == "send":
        preview = send_preview(stage)
        if not preview or payload.get("text") != preview:
            raise ValueError("请根据最新复盘内容重新确认发送")
        if send_status(stage) in ("SENT", "UNKNOWN", "SENDING"):
            raise ValueError("此内容已提交，请核实会议记录，避免重复发送")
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
    """Return True if a review or send job must run after persisting state."""
    validate_command(state, command)
    if not command.get("command_id"):
        raise ValueError("缺少操作编号")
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
    elif action == "send":
        stage["send_history"].append({
            "command_id": command["command_id"], "status": "SENDING",
            "text": payload["text"], "started_at": now_iso(),
        })
        _sync_send_fields(stage)
        state["send_job"] = command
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
            _sync_send_fields(stage)
        pending = state["pending_stage_texts"]
        stage["transcript"].extend(pending)
        stage["working_context"].extend(row["text"] for row in pending)
        state["pending_stage_texts"] = []
    record_result(state, command)
    return False


def finish_review(state, result=None, error=None):
    command = state["review_job"]
    if not command:
        raise ValueError("当前没有复盘任务")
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
        _sync_send_fields(stage)
    state["review_job"] = None
    record_result(state, command, message)


def finish_send(state, result=None, error=None, unknown=False):
    command = state["send_job"]
    stage = get_current_stage(state)
    attempt = _latest_send(stage)
    if not command or attempt.get("command_id") != command["command_id"]:
        raise ValueError("发送任务已变化，请检查会议记录")
    attempt.update(_delivery_result(result, error, unknown), completed_at=now_iso())
    _sync_send_fields(stage)
    state["send_job"] = None
    record_result(state, command, attempt["error"])
    state["last_control_result"]["send_id"] = stage["send_id"]


def recover_jobs(state):
    """Called by the new poller owner only. Never replay interrupted side effects."""
    stage = get_current_stage(state)
    if state.get("send_job"):
        finish_send(state, unknown=True)
        return True
    if state.get("review_job") or stage.get("status") == "REVIEWING":
        if not state.get("review_job"):
            state["review_job"] = {"command_id": uuid.uuid4().hex, "action": "review"}
        finish_review(state, error=RuntimeError("上次复盘已中断，请重新生成。"))
        return True
    return False

