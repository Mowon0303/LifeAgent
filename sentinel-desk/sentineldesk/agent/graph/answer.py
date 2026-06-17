"""The intent dispatcher: route a question to the right tool-first answer path.

The per-intent answer logic lives in the sibling modules (facts, general, portal,
runs, policy); this file only classifies intent and delegates.
"""

from __future__ import annotations

from typing import Any

from sentineldesk.email.extract import extract_email_facts, find_messages
from sentineldesk.email.models import EmailMessage

from ..conflict import detect_fact_conflict
from ..router import classify_intent
from ..schemas import AgentAnswer, Citation, Intent
from ..tools import ToolRegistry, default_tool_registry
from .calendar_action import _calendar_action_answer
from .facts import _latest_global_answer, _task_overview_answer
from .general import _general_answer
from .policy import _answer_policy_question
from .portal import _portal_trigger_citations, _should_verify_portal, _verify_deadline_from_portal
from .runs import _answer_from_latest_evidence


def answer_question(
    question: str,
    *,
    messages: list[EmailMessage] | None = None,
    registry: ToolRegistry | None = None,
    previous_intent: str | None = None,
    intent_override: Intent | None = None,
    general_mode: str | None = None,
    calendar: list[dict] | None = None,
    chat_client: object | None = None,
    visual_context: dict[str, Any] | None = None,
    visual_contexts: list[dict[str, Any]] | None = None,
) -> AgentAnswer:
    active_registry = registry or default_tool_registry()
    # intent_override carries the workflow's LLM-resolved intent; without it we
    # use the deterministic keyword router (the path direct/test callers take).
    intent = intent_override or classify_intent(question, previous_intent=previous_intent)
    visual_instruction_answer = _future_visual_instruction_answer(question)
    if visual_instruction_answer is not None:
        return visual_instruction_answer
    visual_group_answer = _visual_contexts_answer(question, visual_contexts or [])
    if visual_group_answer is not None:
        return visual_group_answer
    visual_answer = _current_visual_answer(question, visual_context, intent=intent)
    if visual_answer is not None:
        return visual_answer

    if intent in {Intent.LATEST_DEADLINE, Intent.LATEST_AMOUNT}:
        active_registry.assert_can_call("search_latest_email")
        tool_calls = ["search_latest_email"]
        wanted = "deadline" if intent == Intent.LATEST_DEADLINE else "amount"
        keyword_matches = [
            fact
            for message in find_messages(messages or [], question, limit=10)
            for fact in extract_email_facts(message)
            if fact.kind == wanted
        ]
        # A narrow, specific query ("when is my rent due") keyword-matches a few
        # emails about the same obligation — keep the conflict-aware path there.
        # A broad query ("latest deadline"), a cross-language one, or a keyword
        # miss instead needs every deadline on file: scan all messages and answer
        # with the single nearest/latest, never a false "conflict" across
        # unrelated items or a guessed portal.
        narrow = bool(keyword_matches) and len({fact.source_id for fact in keyword_matches}) <= 3
        if not narrow:
            global_matches = [
                fact
                for message in messages or []
                for fact in extract_email_facts(message)
                if fact.kind == wanted
            ]
            if global_matches:
                return _latest_global_answer(
                    global_matches, wanted=wanted, intent=intent, tool_calls=tool_calls
                )
            if wanted == "deadline" and _should_verify_portal(messages or []):
                portal_answer = _verify_deadline_from_portal(
                    active_registry,
                    tool_calls=tool_calls,
                    trigger_citations=_portal_trigger_citations(messages or []),
                )
                if portal_answer is not None:
                    return portal_answer
            return AgentAnswer(
                intent=intent,
                answer="I cannot verify the latest fact from available email evidence.",
                confidence="uncertain",
                tool_calls=tuple(tool_calls),
                uncertain=True,
            )
        matches = keyword_matches
        conflict = detect_fact_conflict(matches, wanted)
        if conflict.has_conflict:
            citations = tuple(
                Citation(
                    source_id=fact.source_id,
                    source_type=fact.source_type,
                    evidence=fact.evidence,
                    captured_at=fact.received_at,
                )
                for fact in conflict.facts
            )
            safest = f" Safest earlier candidate: {conflict.safest_value}." if conflict.safest_value else ""
            return AgentAnswer(
                intent=intent,
                answer=f"Conflicting {wanted} evidence found: {', '.join(conflict.values)}.{safest} Verify before acting.",
                confidence="uncertain",
                citations=citations,
                tool_calls=tuple(tool_calls),
                uncertain=True,
                metadata={"conflict_kind": wanted},
            )
        best = sorted(matches, key=lambda fact: (fact.confidence, fact.received_at), reverse=True)[0]
        return AgentAnswer(
            intent=intent,
            answer=f"Verified {wanted}: {best.value}",
            confidence="high" if best.confidence >= 0.75 else "medium",
            citations=(
                Citation(
                    source_id=best.source_id,
                    source_type=best.source_type,
                    evidence=best.evidence,
                    captured_at=best.received_at,
                ),
            ),
            tool_calls=tuple(tool_calls),
        )

    if intent == Intent.TASK_OVERVIEW:
        active_registry.assert_can_call("search_latest_email")
        return _task_overview_answer(calendar or [])

    if intent == Intent.CALENDAR_ACTION:
        active_registry.assert_can_call("draft_calendar_event")
        from sentineldesk.extract import utc_now

        return _calendar_action_answer(
            question, client=chat_client, today=utc_now()[:10], events=calendar or [],
            registry=active_registry, messages=messages or [],
        )

    if intent == Intent.PAGE_CHANGE:
        spec = active_registry.assert_can_call("capture_latest_portal")
        if spec.handler is not None:
            try:
                result = active_registry.call("capture_latest_portal")
            except Exception as error:
                return AgentAnswer(
                    intent=intent,
                    answer=f"I could not verify the portal state: {type(error).__name__}: {error}",
                    confidence="uncertain",
                    tool_calls=("capture_latest_portal",),
                    uncertain=True,
                )
            runs = list(result.get("runs") or []) if isinstance(result, dict) else []
            if not runs:
                return AgentAnswer(
                    intent=intent,
                    answer="I could not verify the portal state because no configured target ran.",
                    confidence="uncertain",
                    tool_calls=("capture_latest_portal",),
                    uncertain=True,
                )
            latest = runs[0]
            alert = latest.get("alert", {})
            status = latest.get("status", {})
            evidence = latest.get("evidence", {})
            alert_level = str(alert.get("level") or "unknown")
            status_value = str(status.get("value") or "unknown")
            return AgentAnswer(
                intent=intent,
                answer=f"Verified portal capture {latest.get('run_id')}: alert={alert_level}, status={status_value}.",
                confidence="uncertain" if alert_level == "uncertain" else "medium",
                citations=(
                    Citation(
                        source_id=str(latest.get("run_id") or ""),
                        source_type="portal_run",
                        evidence=str(evidence.get("path") or ""),
                        captured_at=str(latest.get("captured_at") or ""),
                    ),
                ),
                tool_calls=("capture_latest_portal",),
                uncertain=alert_level == "uncertain",
                metadata={
                    "run_id": str(latest.get("run_id") or ""),
                    "alert_level": alert_level,
                    "status": status_value,
                    "evidence_path": str(evidence.get("path") or ""),
                },
            )
        return AgentAnswer(
            intent=intent,
            answer="Page-change questions should run the deterministic monitor core, not RAG.",
            confidence="medium",
            tool_calls=("capture_latest_portal",),
        )

    if intent in {Intent.ALERT_EXPLANATION, Intent.STATUS_MEANING, Intent.NEXT_STEP_RECOMMENDATION}:
        return _answer_from_latest_evidence(active_registry, intent)

    if intent == Intent.POLICY_QUESTION:
        return _answer_policy_question(active_registry, question)

    return _general_answer(question, active_registry, general_mode=general_mode)


_VISUAL_EXPLICIT_TERMS = (
    "图",
    "图片",
    "截图",
    "照片",
    "上面",
    "里面",
    "粘贴",
    "上传",
    "image",
    "screenshot",
    "picture",
    "photo",
)
_FUTURE_VISUAL_TERMS = (
    "等下",
    "等会",
    "待会",
    "接下来",
    "之后",
    "后面",
    "以后",
    "later",
    "next",
    "following",
    "future",
)
_FUTURE_VISUAL_CLEAR_TERMS = (
    "取消",
    "停止",
    "不用",
    "不要",
    "别",
    "清掉",
    "忘掉",
    "stop",
    "cancel",
    "clear",
    "forget",
)
_VISUAL_DEICTIC_TERMS = ("这张", "这个", "刚才", "刚刚", "this", "it")
_VISUAL_GROUP_TERMS = ("这些", "这几张", "几张", "全部图", "所有图", "all images", "all pictures", "these images")
_VISUAL_ASK_TERMS = (
    "说",
    "内容",
    "是什么",
    "什么意思",
    "有没有",
    "有吗",
    "读",
    "识别",
    "总结",
    "看",
    "extract",
    "read",
    "mean",
    "say",
    "contain",
    "show",
)
_CALENDAR_WRITE_TERMS = (
    "加入",
    "加到",
    "写入",
    "写到",
    "创建",
    "生成",
    "安排",
    "提醒我",
    "记一下",
    "记录一下",
    "记录",
    "变成",
    "schedule",
    "add",
    "create",
    "remind",
)
_CALENDAR_OBJECT_TERMS = ("日历", "日程", "事件", "提醒", "任务", "待办", "calendar", "event", "reminder", "todo")


def _future_visual_instruction_answer(question: str) -> AgentAnswer | None:
    if _clears_future_visual_instruction(question):
        return AgentAnswer(
            intent=Intent.GENERAL,
            answer="已取消本次会话里的后续图片日历指令。之后图片会先作为视觉上下文，不会自动生成日历候选。",
            confidence="medium",
            tool_calls=("clear_session_visual_instruction",),
            metadata={"clear_pending_visual_instruction": True, "_planned_tools_override": ["clear_session_visual_instruction"]},
        )
    if not _sets_future_visual_calendar_instruction(question):
        return None
    return AgentAnswer(
        intent=Intent.GENERAL,
        answer=(
            "已记为本次会话指令：接下来你发送的图片，我会尝试从 OCR 里提取事件/截止日并生成本地日历候选。"
            "如果缺日期、标题或动作，我会先问你补充；确认前不会写入外部日历。"
        ),
        confidence="medium",
        tool_calls=("set_session_visual_instruction",),
        metadata={
            "pending_visual_instruction": {
                "scope": "session",
                "mode": "calendar_event_from_next_images",
                "create_tasks": True,
                "requires_confirmation": True,
            },
            "_planned_tools_override": ["set_session_visual_instruction"],
        },
    )


def _sets_future_visual_calendar_instruction(question: str) -> bool:
    lowered = question.casefold()
    has_future = any(term.casefold() in lowered for term in _FUTURE_VISUAL_TERMS)
    has_visual = any(term.casefold() in lowered for term in _VISUAL_EXPLICIT_TERMS)
    has_write = any(term.casefold() in lowered for term in _CALENDAR_WRITE_TERMS)
    has_calendar = any(term.casefold() in lowered for term in _CALENDAR_OBJECT_TERMS)
    return has_future and has_visual and has_write and has_calendar


def _clears_future_visual_instruction(question: str) -> bool:
    lowered = question.casefold()
    has_clear = any(term.casefold() in lowered for term in _FUTURE_VISUAL_CLEAR_TERMS)
    has_future = any(term.casefold() in lowered for term in _FUTURE_VISUAL_TERMS) or any(
        term in lowered for term in ("指令", "规则", "刚才")
    )
    has_visual = any(term.casefold() in lowered for term in _VISUAL_EXPLICIT_TERMS)
    has_calendar = any(term.casefold() in lowered for term in _CALENDAR_OBJECT_TERMS)
    return has_clear and has_future and has_visual and has_calendar


def _current_visual_answer(
    question: str,
    visual_context: dict[str, Any] | None,
    *,
    intent: Intent,
) -> AgentAnswer | None:
    if not visual_context or not _question_refers_to_current_visual(question):
        return None

    text = str(visual_context.get("text_preview") or "").strip()
    confidence = _visual_confidence(visual_context)
    source_id = _visual_source_id(visual_context)
    filename = str(visual_context.get("filename") or "uploaded image")
    label = _visual_label(visual_context)
    metadata = {
        "current_visual_context": True,
        "visual_context_message_id": str(visual_context.get("message_id") or ""),
        "filename": filename,
        "visual_label": label,
        "ocr_confidence": confidence,
        "needs_verification": bool(visual_context.get("needs_verification")),
        "_planned_tools_override": ["read_current_visual_context"],
    }
    if _asks_visual_write_status(question):
        status_answer = _visual_write_status_answer(visual_context)
        return AgentAnswer(
            intent=Intent.GENERAL,
            answer=status_answer,
            confidence="medium",
            citations=_visual_citations(source_id, text),
            tool_calls=("read_current_visual_context",),
            uncertain=True,
            metadata=metadata,
        )
    if (
        intent == Intent.CALENDAR_ACTION
        and _looks_like_calendar_write_request(question)
        and not _looks_like_visual_read_only_request(question)
    ):
        return None

    if not text:
        return AgentAnswer(
            intent=Intent.GENERAL,
            answer="我没有从当前图片里识别出可读文字；这类视觉证据需要你重新上传更清晰的图片，或手动补充关键信息。",
            confidence="uncertain",
            tool_calls=("read_current_visual_context",),
            uncertain=True,
            metadata=metadata,
        )

    confidence_note = "需要人工核对"
    if confidence:
        confidence_note += f"，OCR 置信度 {confidence:.2f}"
    answer = (
        f"基于{label}的本地 OCR（{confidence_note}），我读到：\n"
        f"{text[:900]}"
    )
    return AgentAnswer(
        intent=Intent.GENERAL,
        answer=answer,
        confidence="medium" if confidence >= 0.75 else "uncertain",
        citations=_visual_citations(source_id, text),
        tool_calls=("read_current_visual_context",),
        uncertain=confidence < 0.75,
        metadata=metadata,
    )


def _visual_contexts_answer(question: str, visual_contexts: list[dict[str, Any]]) -> AgentAnswer | None:
    if len(visual_contexts) < 2 or not _question_refers_to_visual_group(question):
        return None
    if _looks_like_calendar_write_request(question) and not _looks_like_visual_read_only_request(question):
        return None
    lines: list[str] = ["这些图片的本地 OCR 摘要如下（都需要人工核对）："]
    citations: list[Citation] = []
    for context in visual_contexts[-10:]:
        label = _visual_label(context)
        text = str(context.get("text_preview") or "").strip()
        confidence = _visual_confidence(context)
        if text:
            lines.append(f"{label}：OCR {confidence:.2f}，{text[:260]}")
            citations.extend(_visual_citations(_visual_source_id(context), text))
        else:
            lines.append(f"{label}：没有识别出可读文字。")
    return AgentAnswer(
        intent=Intent.GENERAL,
        answer="\n".join(lines),
        confidence="medium",
        citations=tuple(citations[:10]),
        tool_calls=("read_visual_context_queue",),
        uncertain=True,
        metadata={
            "visual_context_queue": True,
            "visual_context_count": len(visual_contexts),
            "_planned_tools_override": ["read_visual_context_queue"],
        },
    )


def _question_refers_to_current_visual(question: str) -> bool:
    lowered = question.casefold()
    if any(term.casefold() in lowered for term in _VISUAL_EXPLICIT_TERMS):
        return True
    has_deictic = any(term.casefold() in lowered for term in _VISUAL_DEICTIC_TERMS)
    asks_about_content = any(term.casefold() in lowered for term in _VISUAL_ASK_TERMS)
    return has_deictic and asks_about_content


def _question_refers_to_visual_group(question: str) -> bool:
    lowered = question.casefold()
    has_group = any(term.casefold() in lowered for term in _VISUAL_GROUP_TERMS)
    has_visual = any(term.casefold() in lowered for term in _VISUAL_EXPLICIT_TERMS)
    asks_about_content = any(term.casefold() in lowered for term in _VISUAL_ASK_TERMS)
    return has_group and (has_visual or asks_about_content)


def _looks_like_calendar_write_request(question: str) -> bool:
    lowered = question.casefold()
    return (
        any(term.casefold() in lowered for term in _CALENDAR_WRITE_TERMS)
        and any(term.casefold() in lowered for term in _CALENDAR_OBJECT_TERMS)
    )


def _looks_like_visual_read_only_request(question: str) -> bool:
    lowered = question.casefold()
    negative_terms = ("不要", "别", "无需", "不用", "不需要", "先别", "don't", "do not", "no need")
    read_terms = ("只看", "只读", "内容", "说了什么", "读", "识别", "总结", "read", "summarize", "what")
    return any(term in lowered for term in negative_terms) or any(term in lowered for term in read_terms)


def _asks_visual_write_status(question: str) -> bool:
    lowered = question.casefold()
    status_terms = ("有没有", "是否", "已经", "成功", "写入了吗", "创建了吗", "added", "created", "did it")
    write_terms = _CALENDAR_WRITE_TERMS + _CALENDAR_OBJECT_TERMS + ("写入", "创建")
    return any(term.casefold() in lowered for term in status_terms) and any(
        term.casefold() in lowered for term in write_terms
    )


def _visual_write_status_answer(visual_context: dict[str, Any]) -> str:
    slot = visual_context.get("slot_validation") if isinstance(visual_context.get("slot_validation"), dict) else {}
    create_tasks = visual_context.get("create_tasks") is True
    status = str(slot.get("status") or "")
    if create_tasks and status == "ready":
        return "这张图已经生成本地日历候选，仍需要你确认；我没有写入外部日历。"
    if create_tasks and status == "needs_clarification":
        question = str(slot.get("question") or "还缺少日期、标题或动作信息。")
        return f"还没有生成日历候选，也没有写入外部日历；原因是信息不够完整：{question}"
    return "还没有写入日历，也没有创建事件；这张图当前只作为本轮聊天的 OCR 视觉上下文和本地证据。"


def _visual_source_id(visual_context: dict[str, Any]) -> str:
    source_id = str(visual_context.get("source_id") or "").strip()
    if source_id:
        return source_id
    message_id = str(visual_context.get("message_id") or "").strip()
    return f"email:{message_id}" if message_id else "current_visual_context"


def _visual_label(visual_context: dict[str, Any]) -> str:
    label = str(visual_context.get("visual_label") or "").strip()
    if label:
        return label
    try:
        index = int(visual_context.get("visual_index") or 0)
    except (TypeError, ValueError):
        index = 0
    return f"图 {index}" if index > 0 else str(visual_context.get("filename") or "图片")


def _visual_confidence(visual_context: dict[str, Any]) -> float:
    try:
        return max(0.0, min(1.0, float(visual_context.get("confidence") or 0)))
    except (TypeError, ValueError):
        return 0.0


def _visual_citations(source_id: str, text: str) -> tuple[Citation, ...]:
    if not text:
        return ()
    return (
        Citation(
            source_id=source_id,
            source_type="visual_ocr",
            evidence=text[:360],
            captured_at="",
        ),
    )
