"""Stateless request/response helpers shared by the route handlers."""

from __future__ import annotations

import json


def json_bytes(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, indent=2, default=str).encode("utf-8")


# Upper bound on raw turns the client may send; the conversation-memory token
# budget (agent.memory) does the real windowing/compaction from here.
ASK_HISTORY_TURNS = 16
VISUAL_TEXT_PREVIEW_CHARS = 1500
VISUAL_FIELD_CHARS = 200


def sanitize_ask_history(raw: object) -> list[dict[str, str]]:
    """Keep the last few turns and only their question, intent, and a trimmed
    answer digest — the context the follow-up resolver and conversation memory
    need, not the whole transcript or card data.
    """
    if not isinstance(raw, list):
        return []
    turns: list[dict[str, str]] = []
    for item in raw[-ASK_HISTORY_TURNS:]:
        if not isinstance(item, dict):
            continue
        turns.append(
            {
                "question": str(item.get("question") or "")[:300],
                "intent": str(item.get("intent") or ""),
                "answer": str(item.get("answer") or "")[:600],
            }
        )
    return turns


def sanitize_visual_context(raw: object) -> dict[str, object] | None:
    """Accept only the small, structured OCR summary the current chat turn needs.

    The image payload itself is handled by /api/email/visual-upload. /api/ask
    should never receive or retain raw image data, filesystem paths, or data URLs.
    """
    if not isinstance(raw, dict):
        return None

    def text_field(name: str, limit: int = VISUAL_FIELD_CHARS) -> str:
        value = str(raw.get(name) or "").strip()
        if value.startswith("data:"):
            return ""
        return value[:limit]

    def bool_field(name: str) -> bool:
        return raw.get(name) is True

    try:
        confidence = float(raw.get("confidence") or 0)
    except (TypeError, ValueError):
        confidence = 0.0
    confidence = max(0.0, min(1.0, confidence))

    text_preview = str(raw.get("text_preview") or "").strip()
    if text_preview.startswith("data:"):
        text_preview = ""

    slot_validation = raw.get("slot_validation")
    safe_slot: dict[str, object] = {}
    if isinstance(slot_validation, dict):
        safe_slot = {
            "status": str(slot_validation.get("status") or "")[:60],
            "missing_fields": [
                str(item)[:80]
                for item in list(slot_validation.get("missing_fields") or [])[:6]
            ]
            if isinstance(slot_validation.get("missing_fields"), list)
            else [],
            "question": str(slot_validation.get("question") or "")[:300],
        }

    cleaned = {
        "message_id": text_field("message_id"),
        "source_id": text_field("source_id"),
        "filename": text_field("filename"),
        "content_type": text_field("content_type"),
        "modality": text_field("modality"),
        "parser": text_field("parser"),
        "visual_label": text_field("visual_label", 40),
        "visual_index": int(raw.get("visual_index") or 0) if str(raw.get("visual_index") or "").isdigit() else 0,
        "confidence": confidence,
        "needs_verification": bool_field("needs_verification"),
        "create_tasks": bool_field("create_tasks"),
        "text_preview": text_preview[:VISUAL_TEXT_PREVIEW_CHARS],
        "slot_validation": safe_slot,
    }
    if not cleaned["text_preview"] and not cleaned["message_id"]:
        return None
    return cleaned


def sanitize_visual_contexts(raw: object) -> list[dict[str, object]]:
    if not isinstance(raw, list):
        return []
    contexts: list[dict[str, object]] = []
    seen: set[str] = set()
    for item in raw[-10:]:
        cleaned = sanitize_visual_context(item)
        if not cleaned:
            continue
        key = str(cleaned.get("message_id") or cleaned.get("source_id") or len(contexts))
        if key in seen:
            continue
        seen.add(key)
        contexts.append(cleaned)
    return contexts


def query_int(query: dict[str, list[str]], name: str, default: int) -> int:
    try:
        return max(0, int(query.get(name, [str(default)])[0]))
    except (TypeError, ValueError):
        return default


def body_int(body: dict[str, object], name: str, default: int) -> int:
    try:
        return max(0, int(body.get(name, default)))
    except (TypeError, ValueError):
        return default


def truthy(value: object) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).lower() in {"1", "true", "yes", "y", "on"}
