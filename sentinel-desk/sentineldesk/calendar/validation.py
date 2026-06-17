from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Any

from sentineldesk.email.models import EmailFact
from sentineldesk.extract import normalize_text

from .draft import draft_events_from_facts
from .models import CalendarDraft
from .view import parse_deadline_date


@dataclass(frozen=True)
class VisualCalendarSlotValidation:
    status: str
    missing_fields: tuple[str, ...] = ()
    question: str = ""
    title: str = ""
    reason: str = ""
    draft: CalendarDraft = CalendarDraft(events=())
    facts: tuple[EmailFact, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "missing_fields": list(self.missing_fields),
            "question": self.question,
            "title": self.title,
            "reason": self.reason,
        }


def validate_visual_calendar_slots(
    facts: list[EmailFact], *, ocr_text: str, evidence_uri: str
) -> VisualCalendarSlotValidation:
    """Validate visual evidence before turning it into a calendar candidate.

    OCR evidence is noisier and usually lacks a useful email subject. For visual
    uploads we require both a concrete calendar date and a meaningful event
    title/action before drafting; otherwise the assistant should ask a follow-up.
    """
    date_probe = draft_events_from_facts(facts, evidence_uri=evidence_uri)
    title = _derive_visual_title(ocr_text, facts)
    missing: list[str] = []
    if not date_probe.events:
        missing.append("date")
    if not title:
        missing.append("title")
    if missing:
        return VisualCalendarSlotValidation(
            status="needs_clarification",
            missing_fields=tuple(missing),
            question=_clarifying_question(missing),
            title=title,
            reason="missing_required_calendar_slots",
            facts=tuple(_facts_with_visual_title(facts, title) if title else facts),
        )

    titled_facts = _facts_with_visual_title(facts, title)
    return VisualCalendarSlotValidation(
        status="ready",
        title=title,
        draft=draft_events_from_facts(titled_facts, evidence_uri=evidence_uri),
        facts=tuple(titled_facts),
    )


def _facts_with_visual_title(facts: list[EmailFact], title: str) -> list[EmailFact]:
    if not title:
        return list(facts)
    updated: list[EmailFact] = []
    for fact in facts:
        metadata = dict(fact.metadata)
        metadata["subject"] = title
        updated.append(replace(fact, metadata=metadata))
    return updated


def _derive_visual_title(ocr_text: str, facts: list[EmailFact]) -> str:
    for line in _candidate_lines(ocr_text):
        if _line_can_be_title(line):
            return _clean_title(line)
    for fact in facts:
        if fact.kind == "action" and fact.value:
            title = _clean_action_title(str(fact.value))
            if title:
                return title
    if any(fact.kind == "amount" for fact in facts):
        return "Payment due"
    return ""


def _candidate_lines(text: str) -> list[str]:
    return [
        normalize_text(line).strip(" -:|")
        for line in str(text or "").splitlines()
        if normalize_text(line).strip(" -:|")
    ][:8]


def _line_can_be_title(line: str) -> bool:
    value = normalize_text(line)
    if len(value) < 4 or len(value) > 80:
        return False
    lower = value.casefold()
    if lower in {"image evidence", "local visual evidence", "screenshot", "attachment"}:
        return False
    if parse_deadline_date(value):
        return False
    if re.fullmatch(r"[$€£¥￥]?\s*[0-9][0-9,]*(?:\.[0-9]{1,2})?", value):
        return False
    if re.search(r"\b(deadline|due date|date)\b|截止|日期", lower):
        return False
    if not re.search(r"[A-Za-z\u4e00-\u9fff]", value):
        return False
    return True


def _clean_title(value: str) -> str:
    title = normalize_text(value).strip(" .:-|")
    return title[:80]


def _clean_action_title(value: str) -> str:
    title = normalize_text(value).strip(" .:-|")
    title = re.sub(
        r"\s+\b(?:by|before|on)\s+"
        r"(?:\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?|"
        r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\s+\d{1,2},?\s*\d{0,4}).*$",
        "",
        title,
        flags=re.IGNORECASE,
    ).strip(" .:-|")
    if not title:
        return ""
    return title[:1].upper() + title[1:80]


def _clarifying_question(missing: list[str]) -> str:
    fields = set(missing)
    if {"date", "title"}.issubset(fields):
        return "我没有识别到明确日期和事项内容。你想把这张图记录成什么事项，哪一天？"
    if "date" in fields:
        return "我没有识别到明确日期或截止日。你想把这个事项记到哪一天？"
    return "我看到了日期，但没看清要记录成什么事项。这个日期要记录成什么标题？"
