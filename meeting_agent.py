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
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_DIR = Path(__file__).resolve().parent
STATE_FILE = PROJECT_DIR / "runtime" / "state.json"
EVENT_LOG_FILE = PROJECT_DIR / "runtime" / "events.ndjson"
DEFAULT_POLL_INTERVAL = 10
DEFAULT_COOLDOWN = 0
DEFAULT_PERIODIC_TRIGGER_SECONDS = 600
DEFAULT_MODEL_CONTEXT_TOKENS = 32768
DEFAULT_CONTEXT_TRIGGER_RATIO = 0.75
DEFAULT_CONTEXT_RESERVED_TOKENS = 2048
DEFAULT_CONTEXT_SAFETY_TOKENS = 4096
MAX_REPLY_CHARS = 180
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


def append_event_log(event: dict[str, Any]) -> None:
    EVENT_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with EVENT_LOG_FILE.open("a", encoding="utf-8") as file:
        file.write(json.dumps(event, ensure_ascii=False) + "\n")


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


def render_context(state: dict[str, Any]) -> str:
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
    if existing.get("meeting_id") == meeting_id:
        if "meeting_context" not in existing:
            existing["meeting_context"] = existing.pop("recent_texts", [])
        existing.setdefault("context_summary", "")
        existing.setdefault("compression_count", 0)
        existing.setdefault("last_model_trigger_at", time.time())
        existing.setdefault("last_reply_at", 0.0)
        return existing
    now = time.time()
    return {
        "meeting_id": meeting_id,
        "seen_event_ids": [],
        "meeting_context": [],
        "context_summary": "",
        "compression_count": 0,
        "created_at": now_iso(),
        "last_model_trigger_at": now,
        "last_reply_at": 0.0,
    }


def process_once(
    meeting_id: str,
    mode: str,
    cooldown: int,
    periodic_seconds: int,
    bot_names: list[str],
) -> int:
    state = initialize_state(load_state(), meeting_id)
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
        human_texts.extend(texts)
    if human_texts:
        state.setdefault("meeting_context", []).extend(human_texts)

    # Compress as soon as the context approaches the configured budget, even
    # when no model reply trigger is active in this polling round.
    if mode == "llm":
        compress_context(state)

    mention_trigger = any(item.get("mention_trigger") for item in new_summaries)
    name_trigger = any(item.get("name_trigger") for item in new_summaries)
    has_context = bool(render_context(state))
    periodic_trigger = (
        has_context
        and time.time() - float(state.get("last_model_trigger_at", 0.0)) >= periodic_seconds
    )

    if mode == "llm" and (periodic_trigger or mention_trigger or name_trigger):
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
        f"periodic={args.periodic_seconds}s, cooldown={args.cooldown}s. Ctrl+C to stop."
    )
    while True:
        try:
            process_once(
                args.meeting_id,
                args.mode,
                args.cooldown,
                args.periodic_seconds,
                names,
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
    return parser


if __name__ == "__main__":
    load_dotenv_file(PROJECT_DIR / ".env")
    arguments = build_parser().parse_args()
    arguments.function(arguments)
