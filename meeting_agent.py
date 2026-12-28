#!/usr/bin/env python3
"""Minimal Feishu meeting agent built on lark-cli polling.

The agent polls meeting events, keeps a complete raw event log, maintains a
meeting-level text context, compresses that context before it approaches the
configured model budget, and supports three model triggers:

1. periodic trigger, every ten minutes by default
2. an @mention of the bot in meeting chat
3. the bot name appearing in a meeting text event

The default mode is observe. Automatic model replies require --mode llm.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import contextlib
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from stages import initialize_stage_state as initialize_modern_stage_state, transition as modern_transition, finish_review as modern_finish_review
from stage_review import generate_review

PROJECT_DIR = Path(__file__).resolve().parent
STATE_FILE = PROJECT_DIR / "runtime" / "state.json"
EVENT_LOG_FILE = PROJECT_DIR / "runtime" / "events.ndjson"
COMMAND_LOG_FILE = PROJECT_DIR / "runtime" / "commands.ndjson"
STATE_LOCK_FILE = PROJECT_DIR / "runtime" / "state.lock"
DEFAULT_POLL_INTERVAL = 10
DEFAULT_COOLDOWN = 0
DEFAULT_PERIODIC_TRIGGER_SECONDS = 600
DEFAULT_MODEL_CONTEXT_TOKENS = 32768
DEFAULT_CONTEXT_TRIGGER_RATIO = 0.75
DEFAULT_CONTEXT_RESERVED_TOKENS = 2048
DEFAULT_CONTEXT_SAFETY_TOKENS = 4096
MAX_REPLY_CHARS = 180
MAX_CARRYOVER_CHARS = 6000
MAX_PROCESSED_COMMAND_IDS = 200
TEXT_KEYS = {
    "text",
    "content",
    "transcript",
    "speech_text",
    "sentence",
    "message_text",
    "chat_text",
}


def load_dotenv_file(path: Path) -> None:
    """Load simple KEY=VALUE pairs without adding a dependency."""
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def run_lark_cli(arguments: list[str]) -> dict[str, Any]:
    command = ["lark-cli", *arguments]
    completed = subprocess.run(command, text=True, capture_output=True)
    stdout = completed.stdout.strip()
    stderr = completed.stderr.strip()
    if completed.returncode != 0:
        detail = stderr or stdout or f"exit code {completed.returncode}"
        raise RuntimeError(f"lark-cli failed: {detail}")
    try:
        result = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"lark-cli returned non-JSON output: {stdout[:500]}") from exc
    if result.get("ok") is False:
        raise RuntimeError(json.dumps(result, ensure_ascii=False))
    return result


def load_state() -> dict[str, Any]:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    if not STATE_FILE.exists():
        return {}
    return json.loads(STATE_FILE.read_text(encoding="utf-8"))


def save_state(state: dict[str, Any]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary = STATE_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(STATE_FILE)

@contextlib.contextmanager
def state_lock():
    """Serialize short state transactions across poller and control clients."""
    STATE_LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with STATE_LOCK_FILE.open("a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def append_event_log(event: dict[str, Any]) -> None:
    EVENT_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with EVENT_LOG_FILE.open("a", encoding="utf-8") as file:
        file.write(json.dumps(event, ensure_ascii=False) + "\n")


def append_control_command(meeting_id: str, action: str, payload: dict[str, Any] | None = None) -> str:
    """Append a control request for the polling process to consume.

    The control page and the CLI can run in a separate process from the
    polling loop. A small append-only queue avoids both processes writing the
    state file at the same time.
    """
    command_id = uuid.uuid4().hex
    COMMAND_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    command = {
        "command_id": command_id,
        "meeting_id": meeting_id,
        "action": action,
        "payload": payload or {},
        "created_at": now_iso(),
    }
    # Keep optimistic-concurrency fields at command level for the state machine.
    if payload:
        for key in ("stage_id", "revision"):
            if key in payload:
                command[key] = payload[key]
    with COMMAND_LOG_FILE.open("a", encoding="utf-8") as file:
        file.write(json.dumps(command, ensure_ascii=False) + "\n")
    return command_id


def load_control_commands() -> list[dict[str, Any]]:
    if not COMMAND_LOG_FILE.exists():
        return []
    commands: list[dict[str, Any]] = []
    for raw_line in COMMAND_LOG_FILE.read_text(encoding="utf-8").splitlines():
        if not raw_line.strip():
            continue
        try:
            value = json.loads(raw_line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            commands.append(value)
    return commands


def scalar_text(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, (int, float)):
        return str(value)
    return None


def extract_texts(value: Any) -> list[str]:
    """Extract every transcript/chat text value from a varying payload shape.

    Meeting activity payloads can contain more than one text item in a single
    event. Keeping all of them prevents the model context from silently losing
    subtitles or chat messages.
    """
    extracted: list[str] = []

    def add(text: str | None) -> None:
        if text and text not in extracted:
            extracted.append(text)

    def walk(current: Any) -> None:
        if isinstance(current, dict):
            for key, child in current.items():
                normalized = key.lower().replace("-", "_")
                is_text_key = normalized in TEXT_KEYS or any(
                    token in normalized for token in ("transcript", "speech_text", "message_text")
                )
                if is_text_key:
                    text = scalar_text(child)
                    if text:
                        add(text)
                    else:
                        walk(child)
                elif isinstance(child, (dict, list)):
                    walk(child)
        elif isinstance(current, list):
            for child in current:
                walk(child)

    walk(value)
    return extracted


def extract_text(value: Any) -> str | None:
    """Return the first extracted text for backwards-compatible callers."""
    texts = extract_texts(value)
    return texts[0] if texts else None


def summarize_event(event: dict[str, Any]) -> dict[str, Any]:
    payload = event.get("payload") or {}
    event_type = event.get("event_type") or payload.get("activity_event_type") or "unknown"
    texts = extract_texts(payload) or extract_texts(event)
    return {
        "event_id": event.get("event_id"),
        "event_type": event_type,
        "event_time": event.get("event_time"),
        "text": texts[0] if texts else None,
        "texts": texts,
    }


def poll_events(meeting_id: str) -> tuple[list[dict[str, Any]], str | None, str | None]:
    result = run_lark_cli(
        [
            "vc",
            "+meeting-events",
            "--as",
            "bot",
            "--meeting-id",
            meeting_id,
            "--page-all",
            "--format",
            "json",
        ]
    )
    data = result.get("data", {}) or {}
    identity = data.get("identity", {}) or {}
    return data.get("events", []) or [], identity.get("id"), identity.get("name")


def contains_identity(value: Any, identity_id: str | None) -> bool:
    """Detect events generated by the current bot to prevent reply loops."""
    if not identity_id:
        return False
    if isinstance(value, dict):
        if str(value.get("id", "")) == str(identity_id):
            participant_type = str(value.get("participant_type", "")).lower()
            user_type = str(value.get("user_type", ""))
            if participant_type == "bot" or user_type == "10":
                return True
        return any(contains_identity(child, identity_id) for child in value.values())
    if isinstance(value, list):
        return any(contains_identity(child, identity_id) for child in value)
    return False


def contains_id_or_name(value: Any, identity_id: str | None, names: list[str]) -> bool:
    if isinstance(value, dict):
        value_id = str(value.get("id", ""))
        value_name = str(value.get("name", ""))
        if identity_id and value_id == str(identity_id):
            return True
        if value_name and any(name.lower() == value_name.lower() for name in names):
            return True
        return any(contains_id_or_name(child, identity_id, names) for child in value.values())
    if isinstance(value, list):
        return any(contains_id_or_name(child, identity_id, names) for child in value)
    return False


def contains_bot_mention(event: dict[str, Any], identity_id: str | None, names: list[str]) -> bool:
    """Detect a bot mention in payloads whose exact schema may vary."""
    def scan(value: Any) -> bool:
        if isinstance(value, dict):
            for key, child in value.items():
                normalized = key.lower().replace("-", "_")
                if "mention" in normalized or normalized.startswith("at_") or normalized == "at":
                    if contains_id_or_name(child, identity_id, names):
                        return True
                if scan(child):
                    return True
        elif isinstance(value, list):
            return any(scan(child) for child in value)
        return False

    return scan(event)


def text_calls_bot_name(text: str | None, names: list[str]) -> bool:
    if not text:
        return False
    lowered = text.lower()
    return any(name and name.lower() in lowered for name in names)


def is_textual_trigger(summary: dict[str, Any]) -> bool:
    event_type = str(summary.get("event_type", "")).lower()
    return any(token in event_type for token in ("speech", "transcript", "chat", "message"))



def join_meeting(meeting_number: str) -> dict[str, Any]:
    normalized = re.sub(r"\D", "", meeting_number)
    if len(normalized) != 9:
        raise ValueError("meeting number must contain exactly 9 digits")
    return run_lark_cli(
        [
            "vc",
            "+meeting-join",
            "--as",
            "bot",
            "--meeting-number",
            normalized,
            "--format",
            "json",
        ]
    )


def leave_meeting(meeting_id: str) -> dict[str, Any]:
    return run_lark_cli(
        [
            "vc",
            "+meeting-leave",
            "--as",
            "bot",
            "--meeting-id",
            meeting_id,
            "--format",
            "json",
        ]
    )


def send_meeting_message(meeting_id: str, text: str) -> dict[str, Any]:
    if not text.strip():
        raise ValueError("message text cannot be empty")
    return run_lark_cli(
        [
            "vc",
            "+meeting-message-send",
            "--as",
            "bot",
            "--meeting-id",
            meeting_id,
            "--text",
            text[:MAX_REPLY_CHARS],
            "--format",
            "json",
        ]
    )


def call_chat_model(system_prompt: str, user_prompt: str) -> str:
    api_key = os.getenv("DEEPSEEK_API_KEY")
    if not api_key:
        raise RuntimeError("DEEPSEEK_API_KEY is required when --mode llm is used")
    base_url = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/")
    endpoint = os.getenv("DEEPSEEK_CHAT_URL", f"{base_url}/v1/chat/completions")
    model = os.getenv("DEEPSEEK_MODEL", "deepseek-chat")
    body = {
        "model": model,
        "temperature": 0.2,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    request = urllib.request.Request(
        endpoint,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"DeepSeek API error {exc.code}: {detail[:500]}") from exc
    choices = result.get("choices") or []
    if not choices:
        return ""
    return str(choices[0].get("message", {}).get("content", "")).strip()


def new_stage(stage_index: int, title: str | None = None, carryover_context: str = "") -> dict[str, Any]:
    timestamp = now_iso()
    return {
        "stage_id": uuid.uuid4().hex,
        "stage_index": stage_index,
        "title": title or f"阶段 {stage_index}",
        "status": "ACTIVE",
        "started_at": timestamp,
        "ended_at": None,
        "closed_at": None,
        "transcript": [],
        "working_context": [],
        "context_summary": "",
        "carryover_context": carryover_context,
        "review_status": "PENDING",
        "review": None,
        "review_error": None,
        "compression_count": 0,
    }


def get_current_stage(state: dict[str, Any]) -> dict[str, Any] | None:
    stages = state.get("stages") or []
    current_id = state.get("current_stage_id")
    for stage in stages:
        if stage.get("stage_id") == current_id:
            return stage
    return stages[-1] if stages else None


def stage_transcript_text(stage: dict[str, Any]) -> str:
    texts: list[str] = []
    for item in stage.get("transcript", []) or []:
        if isinstance(item, dict):
            text = scalar_text(item.get("text"))
        else:
            text = scalar_text(item)
        if text:
            texts.append(text)
    return "\n".join(texts)


def sync_legacy_context_fields(state: dict[str, Any]) -> None:
    """Keep the pre-stage state fields available to older callers."""
    stage = get_current_stage(state)
    if not stage:
        return
    state["meeting_context"] = list(stage.get("working_context", []) or [])
    state["context_summary"] = str(stage.get("context_summary", ""))


def initialize_stage_state(existing: dict[str, Any], meeting_id: str) -> dict[str, Any]:
    """Create or migrate stage state without losing the old meeting context."""
    state = existing if existing.get("meeting_id") == meeting_id else {}
    if not state:
        state = {
            "meeting_id": meeting_id,
            "seen_event_ids": [],
            "meeting_context": [],
            "context_summary": "",
            "compression_count": 0,
            "created_at": now_iso(),
            "last_model_trigger_at": time.time(),
            "last_reply_at": 0.0,
        }
    if not state.get("stages"):
        legacy_texts = list(state.get("meeting_context", []) or [])
        stage = new_stage(1, "阶段 1")
        stage["transcript"] = [
            {"segment_id": uuid.uuid4().hex, "text": text, "observed_at": now_iso()}
            for text in legacy_texts
        ]
        stage["working_context"] = legacy_texts
        stage["context_summary"] = str(state.get("context_summary", ""))
        stage["compression_count"] = int(state.get("compression_count", 0))
        state["stages"] = [stage]
        state["current_stage_id"] = stage["stage_id"]
    state.setdefault("pending_stage_texts", [])
    state.setdefault("processed_command_ids", [])
    state.setdefault("last_control_result", None)
    state.setdefault("seen_event_ids", [])
    state.setdefault("last_model_trigger_at", time.time())
    state.setdefault("last_reply_at", 0.0)
    sync_legacy_context_fields(state)
    return state


def append_stage_texts(
    state: dict[str, Any],
    texts: list[str],
    source_event_id: str | None = None,
    observed_at: str | None = None,
) -> None:
    stage = get_current_stage(state)
    if not stage or not texts:
        return
    for text in texts:
        if not text:
            continue
        segment = {
            "segment_id": uuid.uuid4().hex,
            "source_event_id": source_event_id,
            "text": text,
            "observed_at": observed_at or now_iso(),
        }
        if stage.get("status") == "ACTIVE":
            stage.setdefault("transcript", []).append(segment)
            stage.setdefault("working_context", []).append(text)
        else:
            state.setdefault("pending_stage_texts", []).append(segment)
    sync_legacy_context_fields(state)


def build_carryover_context(state: dict[str, Any]) -> str:
    parts: list[str] = []
    for stage in state.get("stages", []) or []:
        review = stage.get("review") or {}
        if not review:
            continue
        summary = str(review.get("overview", "")).strip()
        decisions = review.get("decisions") or []
        unresolved = review.get("unresolved_items") or []
        actions = review.get("action_items") or []
        part = [f"【{stage.get('title', '未命名阶段')}】"]
        if summary:
            part.append(f"概述：{summary}")
        if decisions:
            part.append("结论：" + "；".join(str(item) for item in decisions))
        if unresolved:
            part.append("未解决：" + "；".join(str(item) for item in unresolved))
        if actions:
            part.append("任务：" + "；".join(
                item.get("task", str(item)) if isinstance(item, dict) else str(item)
                for item in actions
            ))
        parts.append("\n".join(part))
    return "\n\n".join(parts)[-MAX_CARRYOVER_CHARS:]


def parse_review_output(raw_output: str) -> dict[str, Any]:
    """Parse a JSON review while tolerating a fenced or explanatory response."""
    candidate = raw_output.strip()
    try:
        value = json.loads(candidate)
    except json.JSONDecodeError:
        start = candidate.find("{")
        value = None
        if start >= 0:
            try:
                value, _ = json.JSONDecoder().raw_decode(candidate[start:])
            except json.JSONDecodeError:
                value = None
        if not isinstance(value, dict):
            value = {"overview": candidate}
    if not isinstance(value, dict):
        value = {"overview": str(value)}
    list_fields = ["key_points", "decisions", "unresolved_items", "questions", "action_items", "risks"]
    for field in list_fields:
        if not isinstance(value.get(field), list):
            value[field] = []
    value["overview"] = str(value.get("overview", "")).strip()
    return value


def generate_stage_review(stage: dict[str, Any]) -> dict[str, Any]:
    transcript = stage_transcript_text(stage)
    if not transcript.strip():
        return {
            "overview": "本阶段没有可供复盘的会议内容。",
            "key_points": [],
            "decisions": [],
            "unresolved_items": [],
            "questions": [],
            "action_items": [],
            "risks": [],
            "raw_output": "",
        }
    system_prompt = (
        "你是会议记录助手。只根据提供的会议内容生成结构化复盘，不得补充原文没有的事实。"
        "必须输出合法 JSON，不要使用 Markdown。字段包括 overview、key_points、decisions、"
        "unresolved_items、questions、action_items、risks。questions 是需要会中确认的问题，"
        "action_items 中每项使用 task、owner、deadline 字段。无法确认的字段填空字符串。"
    )
    carryover = stage.get("carryover_context", "").strip()
    prompt_parts = [f"当前阶段：{stage.get('title', '未命名阶段')}"]
    if carryover:
        prompt_parts.append("历史阶段结构化摘要（只能作为背景，不能把其中内容冒充当前阶段结论）：\n" + carryover)
    prompt_parts.append("当前阶段完整会议内容：\n" + transcript)
    raw_output = call_chat_model(system_prompt, "\n\n".join(prompt_parts))
    result = parse_review_output(raw_output)
    result["raw_output"] = raw_output
    result["generated_at"] = now_iso()
    return result


def format_stage_review_message(review: dict[str, Any]) -> str:
    overview = str(review.get("overview", "")).strip()
    questions = review.get("questions") or []
    question_text = ""
    if questions:
        first = questions[0]
        question_text = first.get("question", str(first)) if isinstance(first, dict) else str(first)
    parts = []
    if overview:
        parts.append("阶段总结：" + overview)
    if question_text:
        parts.append("待确认：" + question_text)
    return "；".join(parts)[:MAX_REPLY_CHARS]


def render_context(state: dict[str, Any]) -> str:
    if state.get("stages"):
        stage = get_current_stage(state)
        if not stage:
            return ""
        parts: list[str] = []
        carryover = str(stage.get("carryover_context", "")).strip()
        if carryover:
            parts.append("【历史阶段结构化摘要】\n" + carryover)
        summary = str(stage.get("context_summary", "")).strip()
        if summary:
            parts.append("【当前阶段已压缩摘要】\n" + summary)
        texts = stage.get("working_context", []) or []
        if texts:
            parts.append("【当前阶段新增会议原文】\n" + "\n".join(texts))
        return "\n\n".join(parts)
    parts: list[str] = []
    summary = str(state.get("context_summary", "")).strip()
    if summary:
        parts.append("【已压缩的会议摘要】\n" + summary)
    texts = state.get("meeting_context", []) or []
    if texts:
        parts.append("【压缩后新增的会议原文】\n" + "\n".join(texts))
    return "\n\n".join(parts)


def estimate_tokens(text: str) -> int:
    """Conservative rough estimate for mixed Chinese and English text."""
    return max(1, (len(text) + 1) // 2)


def context_compression_threshold() -> int:
    model_tokens = int(os.getenv("MODEL_CONTEXT_TOKENS", str(DEFAULT_MODEL_CONTEXT_TOKENS)))
    ratio = float(os.getenv("CONTEXT_TRIGGER_RATIO", str(DEFAULT_CONTEXT_TRIGGER_RATIO)))
    reserved = int(os.getenv("CONTEXT_RESERVED_TOKENS", str(DEFAULT_CONTEXT_RESERVED_TOKENS)))
    safety = int(os.getenv("CONTEXT_SAFETY_TOKENS", str(DEFAULT_CONTEXT_SAFETY_TOKENS)))
    usable = max(1000, model_tokens - reserved - safety)
    return max(1000, int(usable * ratio))


def compress_context(state: dict[str, Any]) -> None:
    if state.get("stages"):
        stage = get_current_stage(state)
        if not stage or stage.get("status") != "ACTIVE":
            return
        current = render_context(state)
        if not current or estimate_tokens(current) < context_compression_threshold():
            return
        system_prompt = (
            "你负责压缩飞书会议当前阶段的上下文。输出结构化中文摘要，必须保留：已确认事实、"
            "数字及其修订、讨论中的提案、已解决问题、未解决问题、风险、依赖、已承诺行动及负责人、"
            "决策和时间点。不要添加原文没有的内容。保留数字单位和事实不确定性。只输出摘要。"
        )
        summary = call_chat_model(system_prompt, current)
        if not summary:
            raise RuntimeError("context compression returned an empty summary")
        stage["context_summary"] = summary
        stage["working_context"] = []
        stage["compression_count"] = int(stage.get("compression_count", 0)) + 1
        stage["last_compressed_at"] = now_iso()
        sync_legacy_context_fields(state)
        print(json.dumps({
            "context_compressed": True,
            "stage_id": stage["stage_id"],
            "compression_count": stage["compression_count"],
            "estimated_tokens_before": estimate_tokens(current),
        }, ensure_ascii=False))
        return
    current = render_context(state)
    if not current or estimate_tokens(current) < context_compression_threshold():
        return
    system_prompt = (
        "你负责压缩飞书会议上下文。输出结构化中文摘要，必须保留：已确认事实、数字及其修订、"
        "讨论中的提案、已解决问题、未解决问题、风险、依赖、已承诺行动及负责人、决策和时间点。"
        "不要添加原文没有的内容。保留数字单位和事实不确定性。只输出摘要，不要解释压缩过程。"
    )
    summary = call_chat_model(system_prompt, current)
    if not summary:
        raise RuntimeError("context compression returned an empty summary")
    state["context_summary"] = summary
    state["meeting_context"] = []
    state["compression_count"] = int(state.get("compression_count", 0)) + 1
    state["last_compressed_at"] = now_iso()
    print(json.dumps({
        "context_compressed": True,
        "compression_count": state["compression_count"],
        "estimated_tokens_before": estimate_tokens(current),
    }, ensure_ascii=False))


def call_meeting_advisor(state: dict[str, Any], trigger_reason: str) -> str | None:
    context = render_context(state)
    if not context:
        return None
    system_prompt = (
        "你是飞书会议中的中立管理顾问。只根据会议上下文判断。"
        "只有发现会改变当前决策的事实冲突、关键缺口或明显风险时才发言。"
        "如果没有必要发言，只输出 NO_REPLY。否则输出一条60到120字的单段中文建议，"
        "格式为事实、影响、办法、一个问题。不要声称已经完成任何外部操作。"
    )
    user_prompt = f"本次模型触发原因：{trigger_reason}\n\n完整会议上下文：\n{context}"
    content = call_chat_model(system_prompt, user_prompt)
    if not content or content.upper() == "NO_REPLY":
        return None
    return content[:MAX_REPLY_CHARS]


def initialize_state(existing: dict[str, Any], meeting_id: str) -> dict[str, Any]:
    if existing.get("meeting_id") == meeting_id and "meeting_context" not in existing:
        existing["meeting_context"] = existing.pop("recent_texts", [])
    return initialize_stage_state(existing, meeting_id)


def apply_stage_command(
    state: dict[str, Any],
    command: dict[str, Any],
    send_message: bool = True,
) -> None:
    """Apply one user-controlled stage operation to a loaded meeting state."""
    action = str(command.get("action", "")).lower()
    stage = get_current_stage(state)
    if not stage:
        raise RuntimeError("no current meeting stage")

    if action == "close":
        if stage.get("status") == "ACTIVE":
            stage["status"] = "CLOSED"
            stage["ended_at"] = now_iso()
            stage["closed_at"] = now_iso()
            stage["review_status"] = "PENDING"
        elif stage.get("status") not in {"CLOSED", "REVIEWING", "REVIEWED"}:
            raise RuntimeError(f"cannot close stage in status {stage.get('status')}")
        result = {"ok": True, "action": action, "stage_id": stage["stage_id"], "status": stage["status"]}

    elif action == "reopen":
        if stage.get("status") == "ACTIVE":
            result = {"ok": True, "action": action, "stage_id": stage["stage_id"], "status": "ACTIVE"}
        elif stage.get("status") in {"CLOSED", "REVIEWED"}:
            stage["status"] = "ACTIVE"
            stage["ended_at"] = None
            stage["closed_at"] = None
            stage["review_status"] = "PENDING"
            result = {"ok": True, "action": action, "stage_id": stage["stage_id"], "status": "ACTIVE"}
        else:
            raise RuntimeError(f"cannot reopen stage in status {stage.get('status')}")

    elif action == "review":
        if stage.get("status") == "ACTIVE":
            raise RuntimeError("close the current stage before reviewing it")
        if stage.get("status") not in {"CLOSED", "REVIEWED"}:
            raise RuntimeError(f"cannot review stage in status {stage.get('status')}")
        stage["status"] = "REVIEWING"
        stage["review_status"] = "RUNNING"
        stage["review_error"] = None
        try:
            review = generate_stage_review(stage)
            stage["review"] = review
            stage["review_status"] = "COMPLETED"
            stage["status"] = "REVIEWED"
            result = {
                "ok": True,
                "action": action,
                "stage_id": stage["stage_id"],
                "status": stage["status"],
                "review": review,
            }
            if send_message:
                message = format_stage_review_message(review)
                if message:
                    try:
                        send_result = send_meeting_message(state["meeting_id"], message)
                        review["sent_message"] = message
                        review["send_result"] = send_result
                    except Exception as exc:
                        review["send_error"] = str(exc)
                        result["send_error"] = str(exc)
        except Exception as exc:
            stage["status"] = "CLOSED"
            stage["review_status"] = "FAILED"
            stage["review_error"] = str(exc)
            raise

    elif action == "next":
        if stage.get("status") != "REVIEWED":
            raise RuntimeError("complete the current stage review before starting the next stage")
        payload = command.get("payload") or {}
        title = str(payload.get("title", "")).strip() or None
        stage["status"] = "NEXT_STARTED"
        carryover = build_carryover_context(state)
        next_stage = new_stage(len(state.get("stages", [])) + 1, title, carryover)
        pending = state.get("pending_stage_texts", []) or []
        state.setdefault("stages", []).append(next_stage)
        state["current_stage_id"] = next_stage["stage_id"]
        if pending:
            next_stage["transcript"] = pending
            next_stage["working_context"] = [
                item.get("text", "") if isinstance(item, dict) else str(item)
                for item in pending
            ]
            state["pending_stage_texts"] = []
        result = {
            "ok": True,
            "action": action,
            "stage_id": next_stage["stage_id"],
            "stage_index": next_stage["stage_index"],
            "title": next_stage["title"],
        }

    else:
        raise ValueError(f"unknown stage action: {action}")

    sync_legacy_context_fields(state)
    state["last_control_result"] = {
        "command_id": command.get("command_id"),
        "completed_at": now_iso(),
        **result,
    }


def process_pending_commands(state: dict[str, Any], meeting_id: str) -> int:
    processed = list(state.get("processed_command_ids", []) or [])
    processed_set = set(processed)
    count = 0
    for command in load_control_commands():
        command_id = str(command.get("command_id", ""))
        if not command_id or command_id in processed_set:
            continue
        if str(command.get("meeting_id", "")) != str(meeting_id):
            continue
        try:
            # New commands carry a stage fingerprint and use the shared state machine.
            if "stage_id" in command or "revision" in command:
                initialize_modern_stage_state(state)
                if command.get("action") == "send":
                    text = str((command.get("payload") or {}).get("text", "")).strip()
                    if not text or len(text) > 4000:
                        raise ValueError("发送内容不能为空且不得超过 4000 字")
                    result = send_meeting_message(meeting_id, text)
                    state["last_control_result"] = {"command_id": command_id, "action": "send", "ok": True,
                                                     "result": result, "completed_at": now_iso()}
                    state["revision"] = int(state.get("revision", 0)) + 1
                    needs_review = False
                else:
                    needs_review = modern_transition(state, command)
                if needs_review:
                    try:
                        stage = state["stages"][-1]
                        result = generate_review(stage, call_chat_model,
                                                int(os.getenv("MODEL_CONTEXT_TOKENS", DEFAULT_MODEL_CONTEXT_TOKENS)),
                                                state.get("meeting_context_info", ""),
                                                command.get("action", "review"))
                        modern_finish_review(state, result=result)
                    except Exception as exc:
                        modern_finish_review(state, error=exc)
            else:
                apply_stage_command(state, command)
        except Exception as exc:
            state["last_control_result"] = {
                "command_id": command_id,
                "completed_at": now_iso(),
                "ok": False,
                "action": command.get("action"),
                "error": str(exc),
            }
            print(json.dumps(state["last_control_result"], ensure_ascii=False))
        processed.append(command_id)
        processed_set.add(command_id)
        count += 1
    state["processed_command_ids"] = processed[-MAX_PROCESSED_COMMAND_IDS:]
    return count


def process_once(
    meeting_id: str,
    mode: str,
    cooldown: int,
    periodic_seconds: int,
    bot_names: list[str],
    automatic_replies: bool = False,
) -> int:
    state = initialize_state(load_state(), meeting_id)
    process_pending_commands(state, meeting_id)
    seen = set(state.get("seen_event_ids", []))
    new_summaries: list[dict[str, Any]] = []
    events, bot_identity_id, bot_identity_name = poll_events(meeting_id)
    effective_names = [name for name in bot_names if name]
    if bot_identity_name and bot_identity_name not in effective_names:
        effective_names.append(bot_identity_name)

    for event in events:
        event_id = event.get("event_id")
        if not event_id or event_id in seen:
            continue
        seen.add(event_id)
        summary = summarize_event(event)
        summary["is_self"] = contains_identity(event, bot_identity_id)
        summary["observed_at"] = now_iso()
        summary["mention_trigger"] = (
            not summary["is_self"]
            and contains_bot_mention(event, bot_identity_id, effective_names)
        )
        summary["name_trigger"] = (
            not summary["is_self"]
            and is_textual_trigger(summary)
            and text_calls_bot_name(" ".join(summary.get("texts", [])), effective_names)
        )
        append_event_log({"raw_event": event, "summary": summary})
        new_summaries.append(summary)
        print(json.dumps(summary, ensure_ascii=False))

    state["seen_event_ids"] = list(seen)
    human_texts: list[str] = []
    for item in new_summaries:
        if item.get("is_self"):
            continue
        texts = item.get("texts") or ([item["text"]] if item.get("text") else [])
        if texts:
            append_stage_texts(
                state,
                texts,
                source_event_id=item.get("event_id"),
                observed_at=item.get("observed_at"),
            )
            human_texts.extend(texts)

    # Compress as soon as the context approaches the configured budget, even
    # when no model reply trigger is active in this polling round.
    if mode == "llm":
        compress_context(state)

    mention_trigger = any(item.get("mention_trigger") for item in new_summaries)
    name_trigger = any(item.get("name_trigger") for item in new_summaries)
    current_stage = get_current_stage(state)
    has_context = bool(render_context(state)) and bool(current_stage and current_stage.get("status") == "ACTIVE")
    periodic_trigger = (
        has_context
        and time.time() - float(state.get("last_model_trigger_at", 0.0)) >= periodic_seconds
    )

    if automatic_replies and mode == "llm" and (periodic_trigger or mention_trigger or name_trigger):
        reasons: list[str] = []
        if periodic_trigger:
            reasons.append("定时触发")
        if mention_trigger:
            reasons.append("会中@机器人")
        if name_trigger:
            reasons.append("呼叫机器人名字")
        reason = "、".join(reasons)
        try:
            now = time.time()
            if cooldown > 0 and now - float(state.get("last_reply_at", 0.0)) < cooldown:
                state["last_model_trigger_at"] = now
                print(json.dumps({"reply_suppressed": True, "reason": "cooldown", "trigger": reason}, ensure_ascii=False))
            else:
                compress_context(state)
                reply = call_meeting_advisor(state, reason)
                state["last_model_trigger_at"] = time.time()
                if reply:
                    result = send_meeting_message(meeting_id, reply)
                    state["last_reply_at"] = time.time()
                    print(json.dumps({"trigger": reason, "sent": reply, "result": result}, ensure_ascii=False))
        except Exception:
            state["last_model_trigger_at"] = time.time()
            raise

    save_state(state)
    return len(new_summaries)


def command_poll(args: argparse.Namespace) -> None:
    names = [item.strip() for item in args.bot_names.split(",") if item.strip()]
    print(
        f"Polling meeting {args.meeting_id} in {args.mode} mode. "
        f"periodic={args.periodic_seconds}s, cooldown={args.cooldown}s, "
        f"automatic_replies={getattr(args, 'automatic_replies', False)}. Ctrl+C to stop."
    )
    while True:
        try:
            process_once(
                args.meeting_id,
                args.mode,
                args.cooldown,
                args.periodic_seconds,
                names,
                getattr(args, "automatic_replies", False),
            )
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            print(f"[poll-error] {exc}", file=sys.stderr)
        time.sleep(args.interval)


def command_start(args: argparse.Namespace) -> None:
    result = join_meeting(args.meeting_number)
    meeting = (result.get("data", {}) or {}).get("meeting", {}) or {}
    meeting_id = str(meeting.get("id", ""))
    if not meeting_id:
        raise RuntimeError("meeting join succeeded but no meeting_id was returned")
    print(json.dumps({"joined": True, "meeting_id": meeting_id, "meeting_no": meeting.get("meeting_no")}, ensure_ascii=False))
    poll_args = argparse.Namespace(
        meeting_id=meeting_id,
        interval=args.interval,
        cooldown=args.cooldown,
        periodic_seconds=args.periodic_seconds,
        bot_names=args.bot_names,
        mode=args.mode,
        automatic_replies=getattr(args, "automatic_replies", False),
    )
    try:
        command_poll(poll_args)
    except KeyboardInterrupt:
        print("Stopping polling and leaving the meeting...")
        try:
            print(json.dumps(leave_meeting(meeting_id), ensure_ascii=False))
        except Exception as exc:
            print(f"[leave-error] {exc}", file=sys.stderr)


def command_leave(args: argparse.Namespace) -> None:
    print(json.dumps(leave_meeting(args.meeting_id), ensure_ascii=False, indent=2))


def stage_status_payload(state: dict[str, Any]) -> dict[str, Any]:
    current = get_current_stage(state)
    return {
        "meeting_id": state.get("meeting_id"),
        "current_stage_id": state.get("current_stage_id"),
        "current_stage": current,
        "stages": state.get("stages", []),
        "pending_stage_texts": len(state.get("pending_stage_texts", []) or []),
        "last_control_result": state.get("last_control_result"),
    }


def command_stage(args: argparse.Namespace) -> None:
    if args.stage_action == "status":
        state = initialize_state(load_state(), args.meeting_id)
        save_state(state)
        print(json.dumps(stage_status_payload(state), ensure_ascii=False, indent=2))
        return
    payload: dict[str, Any] = {}
    if args.stage_action == "next":
        payload["title"] = args.title
    command_id = append_control_command(args.meeting_id, args.stage_action, payload)
    print(json.dumps({
        "queued": True,
        "command_id": command_id,
        "action": args.stage_action,
        "message": "控制请求已写入队列，下一轮会议轮询会处理。",
    }, ensure_ascii=False, indent=2))


CONTROL_PAGE = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>飞书 AI 会议助理</title>
  <style>
    body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; max-width: 900px; margin: 32px auto; padding: 0 16px; color: #1f2329; }
    button { margin: 4px; padding: 9px 14px; border: 1px solid #c9cdd4; border-radius: 6px; background: #fff; cursor: pointer; }
    button.primary { background: #3370ff; border-color: #3370ff; color: #fff; }
    button:disabled { cursor: not-allowed; opacity: .45; }
    .card { border: 1px solid #e5e6eb; border-radius: 8px; padding: 16px; margin: 14px 0; }
    .muted { color: #646a73; }
    pre { white-space: pre-wrap; background: #f5f6f7; padding: 12px; border-radius: 6px; }
    .review { background: #f7f8fa; padding: 12px; border-radius: 6px; }
  </style>
</head>
<body>
  <h1>飞书 AI 会议助理</h1>
  <p class="muted">会议号：<span id="meeting"></span></p>
  <div class="card">
    <h2 id="stage-title">加载中</h2>
    <p>状态：<strong id="stage-status"></strong></p>
    <p>阶段转写：<span id="stage-count"></span> 条</p>
    <button id="close" class="primary" onclick="act('close')">结束本阶段</button>
    <button id="review-button" class="primary" onclick="act('review')">阶段复盘</button>
    <button id="next" class="primary" onclick="nextStage()">进入下一阶段</button>
    <button id="reopen" onclick="act('reopen')">恢复本阶段</button>
    <button onclick="refresh()">刷新</button>
  </div>
  <div class="card">
    <h2>阶段复盘结果</h2>
    <div id="review-content" class="review">暂无结果</div>
  </div>
  <div class="card">
    <h2>操作状态</h2>
    <pre id="result">等待操作</pre>
  </div>
  <script>
    function esc(value) { return String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
    function reviewText(review) {
      if (!review) return '暂无结果';
      const questions = (review.questions || []).map(q => typeof q === 'object' ? q.question : q).filter(Boolean);
      return '<b>总结</b><p>' + esc(review.overview || '') + '</p>' +
        '<b>待确认问题</b><ul>' + questions.map(q => '<li>' + esc(q) + '</li>').join('') + '</ul>';
    }
    async function refresh() {
      const response = await fetch('/api/status');
      const data = await response.json();
      const stage = data.current_stage || {};
      document.getElementById('meeting').textContent = data.meeting_id || '';
      document.getElementById('stage-title').textContent = stage.title || '暂无阶段';
      document.getElementById('stage-status').textContent = stage.status || '';
      document.getElementById('stage-count').textContent = (stage.transcript || []).length;
      document.getElementById('review-content').innerHTML = reviewText(stage.review);
      document.getElementById('close').disabled = stage.status !== 'ACTIVE';
      document.getElementById('review-button').disabled = !['CLOSED', 'REVIEWED'].includes(stage.status);
      document.getElementById('next').disabled = stage.status !== 'REVIEWED';
      document.getElementById('reopen').disabled = !['CLOSED', 'REVIEWED'].includes(stage.status);
      document.getElementById('result').textContent = JSON.stringify(data.last_control_result || '等待操作', null, 2);
    }
    async function act(action, payload) {
      const response = await fetch('/api/stage/' + action, { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify(payload || {}) });
      document.getElementById('result').textContent = JSON.stringify(await response.json(), null, 2);
      setTimeout(refresh, 1000);
    }
    function nextStage() {
      const title = window.prompt('请输入下一阶段名称', '');
      if (title === null) return;
      act('next', {title});
    }
    refresh();
    setInterval(refresh, 5000);
  </script>
</body>
</html>"""


class ControlRequestHandler(BaseHTTPRequestHandler):
    def _json(self, payload: dict[str, Any], status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @property
    def meeting_id(self) -> str:
        return str(getattr(self.server, "meeting_id", ""))

    def do_GET(self) -> None:  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/status":
            state = initialize_state(load_state(), self.meeting_id)
            self._json(stage_status_payload(state))
            return
        if path in {"/", "/index.html"}:
            body = CONTROL_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self._json({"ok": False, "error": "not found"}, 404)

    def do_POST(self) -> None:  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        match = re.fullmatch(r"/api/stage/(close|review|next|reopen)", path)
        if not match:
            self._json({"ok": False, "error": "not found"}, 404)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length else b"{}"
            payload = json.loads(raw.decode("utf-8")) if raw else {}
            if not isinstance(payload, dict):
                raise ValueError("request body must be a JSON object")
        except (ValueError, json.JSONDecodeError) as exc:
            self._json({"ok": False, "error": str(exc)}, 400)
            return
        command_id = append_control_command(self.meeting_id, match.group(1), payload)
        self._json({
            "ok": True,
            "queued": True,
            "command_id": command_id,
            "action": match.group(1),
        }, 202)

    def log_message(self, format: str, *args: Any) -> None:
        return


def command_control(args: argparse.Namespace) -> None:
    from stage_control import serve
    def read_status():
        with state_lock():
            state = initialize_state(load_state(), args.meeting_id)
            save_state(state)
            from stage_control import status_payload
            return status_payload(state)
    def submit(action, payload):
        with state_lock():
            state = initialize_state(load_state(), args.meeting_id)
            command = {"meeting_id": args.meeting_id, "action": action,
                       "stage_id": payload.get("stage_id"), "revision": payload.get("revision"),
                       "payload": payload, "command_id": uuid.uuid4().hex}
            from stages import validate_command
            validate_command(state, command)
        return append_control_command(args.meeting_id, action, payload)
    serve(args.port, read_status, submit)


def add_poll_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--interval", type=int, default=DEFAULT_POLL_INTERVAL)
    parser.add_argument("--cooldown", type=int, default=DEFAULT_COOLDOWN)
    parser.add_argument("--periodic-seconds", type=int, default=DEFAULT_PERIODIC_TRIGGER_SECONDS)
    parser.add_argument(
        "--bot-names",
        default=os.getenv("BOT_TRIGGER_NAMES", "AI会议助理,AI会议助理-测试"),
        help="comma-separated names that trigger the model",
    )
    parser.add_argument("--mode", choices=["observe", "llm"], default="observe")
    parser.add_argument(
        "--automatic-replies",
        action="store_true",
        help="enable legacy periodic/@mention/name automatic replies; default is stage-controlled replies",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Minimal Feishu meeting agent")
    subparsers = parser.add_subparsers(dest="command", required=True)

    poll = subparsers.add_parser("poll", help="poll meeting events")
    poll.add_argument("--meeting-id", required=True)
    add_poll_options(poll)
    poll.set_defaults(function=command_poll)

    start = subparsers.add_parser("start", help="join a meeting and start polling")
    start.add_argument("--meeting-number", required=True, help="9-digit meeting number")
    add_poll_options(start)
    start.set_defaults(function=command_start)

    leave = subparsers.add_parser("leave", help="leave a meeting")
    leave.add_argument("--meeting-id", required=True)
    leave.set_defaults(function=command_leave)

    send = subparsers.add_parser("send", help="send one in-meeting message")
    send.add_argument("--meeting-id", required=True)
    send.add_argument("--text", required=True)
    send.set_defaults(
        function=lambda args: print(
            json.dumps(
                send_meeting_message(args.meeting_id, args.text),
                ensure_ascii=False,
                indent=2,
            )
        )
    )

    stage = subparsers.add_parser("stage", help="control meeting stages")
    stage_subparsers = stage.add_subparsers(dest="stage_action", required=True)
    for action in ("close", "review", "reopen"):
        action_parser = stage_subparsers.add_parser(action)
        action_parser.add_argument("--meeting-id", required=True)
        action_parser.set_defaults(function=command_stage)
    next_stage = stage_subparsers.add_parser("next")
    next_stage.add_argument("--meeting-id", required=True)
    next_stage.add_argument("--title", default="", help="title for the next stage")
    next_stage.set_defaults(function=command_stage)
    status = stage_subparsers.add_parser("status")
    status.add_argument("--meeting-id", required=True)
    status.set_defaults(function=command_stage)

    control = subparsers.add_parser("control", help="start the local stage control page")
    control.add_argument("--meeting-id", required=True)
    control.add_argument("--host", default="127.0.0.1")
    control.add_argument("--port", type=int, default=8765)
    control.set_defaults(function=command_control)
    return parser


if __name__ == "__main__":
    load_dotenv_file(PROJECT_DIR / ".env")
    arguments = build_parser().parse_args()
    arguments.function(arguments)
