"""Route handlers for email facts, RAG, the assistant ask loop, ledgers, and retention."""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import parse_qs

from .. import db
from ..agent.model import load_model_provider
from ..agent.rag_index import search_index
from ..agent.tools import default_tool_registry
from ..agent.workflow import answer_with_workflow
from ..calendar.validation import validate_visual_calendar_slots
from ..calendar.view import build_calendar_items
from ..daily import build_daily_landing_summary
from ..email.deadline_gate import deadline_gate_for_paths
from ..email.extract import extract_email_facts
from ..email.ingest import stored_email_messages
from ..email.models import EmailMessage
from ..extract import utc_now
from ..relative_dates import resolve_relative_date
from ..retention import plan_purge, purge, result_to_dict
from ..vision.ocr import ocr_image_bytes
from .helpers import sanitize_ask_history, sanitize_visual_context, sanitize_visual_contexts

if TYPE_CHECKING:  # pragma: no cover - typing only
    from urllib.parse import ParseResult

    from .app import Handler


def handle_email_facts(h: "Handler", parsed: "ParseResult") -> None:
    query = parse_qs(parsed.query)
    h.send_json(db.list_email_facts(h.paths, kind=query.get("kind", [None])[0], limit=100))


def handle_audit_events(h: "Handler", parsed: "ParseResult") -> None:
    h.send_json(db.list_audit_events(h.paths, limit=100))


def handle_approvals(h: "Handler", parsed: "ParseResult") -> None:
    h.send_json(db.list_approval_records(h.paths, limit=100))


def handle_connectors_state(h: "Handler", parsed: "ParseResult") -> None:
    h.send_json(db.list_connector_states(h.paths, limit=100))


def handle_model_calls(h: "Handler", parsed: "ParseResult") -> None:
    h.send_json(
        {
            "summary": db.model_calls_summary(h.paths),
            "calls": db.list_model_calls(h.paths, limit=100),
        }
    )


def handle_integration_verifications(h: "Handler", parsed: "ParseResult") -> None:
    h.send_json(db.list_integration_verifications(h.paths, limit=50))


def handle_rag_docs(h: "Handler", parsed: "ParseResult") -> None:
    h.send_json(db.list_rag_documents(h.paths, limit=100))


def handle_rag_search(h: "Handler", parsed: "ParseResult") -> None:
    query = parse_qs(parsed.query)
    results = search_index(h.paths, query.get("q", [""])[0], limit=10)
    h.send_json([result.__dict__ for result in results])


def handle_ask(h: "Handler", parsed: "ParseResult") -> None:
    body = h.read_json_body()
    question = str(body.get("question") or "").strip()
    if not question:
        h.send_json({"error": "question field required"}, status=400)
        return
    raw_history = body.get("history") if isinstance(body, dict) else None
    history = sanitize_ask_history(raw_history)
    visual_context = sanitize_visual_context(body.get("visual_context") if isinstance(body, dict) else None)
    visual_contexts = sanitize_visual_contexts(body.get("visual_contexts") if isinstance(body, dict) else None)
    # The task overview answers from accepted calendar deadlines (facts), not raw
    # extraction — so build the same calendar view the board uses and pass it in.
    calendar_items = build_calendar_items(
        db.list_calendar_drafts(h.paths, limit=200),
        db.list_approval_records(h.paths, limit=200),
    )
    try:
        answer = answer_with_workflow(
            question,
            provider=load_model_provider(h.paths),
            messages=stored_email_messages(h.paths),
            registry=default_tool_registry(h.paths),
            paths=h.paths,
            history=history,
            calendar=calendar_items,
            visual_context=visual_context,
            visual_contexts=visual_contexts,
        )
        h.send_json(
            {
                "intent": answer.intent.value,
                "answer": answer.answer,
                "confidence": answer.confidence,
                "uncertain": answer.uncertain,
                "requires_confirmation": answer.requires_confirmation,
                "tool_calls": list(answer.tool_calls),
                "citations": [citation.__dict__ for citation in answer.citations],
                "metadata": answer.metadata,
            }
        )
    except Exception as error:  # noqa: BLE001 - fail-soft API surface
        h.send_json({"error": str(error)}, status=500)


def handle_email_visual_upload(h: "Handler", parsed: "ParseResult") -> None:
    body = h.read_json_body()
    data_url = str(body.get("data_url") or body.get("image") or "").strip()
    if not data_url:
        h.send_json({"error": "data_url field required"}, status=400)
        return
    filename = _safe_upload_name(str(body.get("filename") or "uploaded-image.png"))
    fallback_content_type = str(body.get("content_type") or "image/png")
    try:
        payload, content_type = _decode_image_payload(data_url, fallback_content_type=fallback_content_type)
    except ValueError as error:
        h.send_json({"error": str(error)}, status=400)
        return
    if len(payload) > 8 * 1024 * 1024:
        h.send_json({"error": "image payload too large; limit is 8MB"}, status=413)
        return
    create_tasks = body.get("create_tasks") is True
    create_tasks_source = str(body.get("create_tasks_source") or ("explicit" if create_tasks else "visual_only"))[:80]

    result = ocr_image_bytes(payload)
    now = utc_now()
    digest = hashlib.sha256(payload).hexdigest()[:12]
    message_id = f"visual-upload-{now.replace(':', '').replace('+', 'z')}-{digest}"
    metadata = {
        "attachment_name": filename,
        "content_type": content_type,
        "trust_label": "visual_derived_needs_review",
        **result.metadata(modality="image_ocr"),
    }
    if result.warnings:
        metadata["parser_warnings"] = ",".join(result.warnings)
    message = EmailMessage(
        message_id=message_id,
        thread_id=f"visual-upload-{digest}",
        sender="local-evidence@lifeagent.local",
        subject="Image evidence",
        received_at=now,
        body_text="Local visual evidence provided by user.",
        attachment_texts=(result.text,),
        attachment_names=(filename,),
        attachment_metadata=(metadata,),
        source_type="email",
        trust_label="email_evidence",
    )
    slot_validation = None
    if create_tasks:
        db.init_db(h.paths)
        facts = extract_email_facts(message, deadline_gate=deadline_gate_for_paths(h.paths))
        slot_validation = validate_visual_calendar_slots(facts, ocr_text=result.text, evidence_uri=message.source_id)
        persisted_facts = list(slot_validation.facts or tuple(facts))
        message_row_id = db.upsert_email_message(h.paths, message=message, facts=persisted_facts, ingested_at=now)
        calendar_row_ids: list[int] = []
        if slot_validation.status == "ready":
            for event in slot_validation.draft.events:
                calendar_row_ids.append(
                    db.upsert_calendar_draft(
                        h.paths,
                        event=event,
                        created_at=now,
                        updated_at=now,
                        sync_state="local_draft",
                    )
                )
        db.insert_audit_event(
            h.paths,
            action="email.ingest",
            actor="system",
            subject="email_messages",
            capability="email_read",
            side_effect="local_db_write",
            allowed=True,
            confirmation_id="",
            metadata={
                "messages_seen": 1,
                "messages_persisted": 1,
                "facts_extracted": len(persisted_facts),
                "deadline_events_drafted": len(calendar_row_ids),
                "create_tasks": True,
                "create_tasks_source": create_tasks_source,
                "slot_validation_status": slot_validation.status,
                "missing_fields": list(slot_validation.missing_fields),
            },
            created_at=now,
        )
        summary = {
            "messages_seen": 1,
            "messages_persisted": 1,
            "facts_extracted": len(persisted_facts),
            "deadline_events_drafted": len(calendar_row_ids),
            "message_row_ids": [message_row_id],
            "calendar_draft_row_ids": calendar_row_ids,
            "confirmation_required": bool(calendar_row_ids),
            "slot_validation": slot_validation.to_dict(),
        }
    else:
        db.init_db(h.paths)
        message_row_id = db.upsert_email_message(h.paths, message=message, facts=[], ingested_at=now)
        db.insert_audit_event(
            h.paths,
            action="email.visual_ocr",
            actor="system",
            subject="email_messages",
            capability="email_read",
            side_effect="local_db_write",
            allowed=True,
            confirmation_id="",
            metadata={
                "messages_seen": 1,
                "messages_persisted": 1,
                "facts_extracted": 0,
                "deadline_events_drafted": 0,
                "create_tasks": False,
                "create_tasks_source": create_tasks_source,
            },
            created_at=now,
        )
        summary = {
            "messages_seen": 1,
            "messages_persisted": 1,
            "facts_extracted": 0,
            "deadline_events_drafted": 0,
            "message_row_ids": [message_row_id],
            "calendar_draft_row_ids": [],
            "confirmation_required": False,
            "visual_only": True,
        }
    row = next((item for item in db.list_email_messages(h.paths, limit=20) if item.get("message_id") == message_id), {})
    facts = list(row.get("facts") or [])
    daily_summary = build_daily_landing_summary(h.paths, task_limit=20, calendar_limit=20, actor="dashboard", record_audit=False)
    h.send_json(
        {
            "status": "ready",
            "mode": "visual_upload",
            "message_id": message_id,
            "filename": filename,
            "content_type": content_type,
            "create_tasks": create_tasks,
            "create_tasks_source": create_tasks_source,
            "slot_validation": slot_validation.to_dict() if slot_validation is not None else {"status": "not_requested"},
            "ocr": {
                "text_preview": result.text[:1000],
                "text_length": len(result.text),
                "confidence": result.confidence,
                "warnings": list(result.warnings),
                "parser": result.parser,
                "modality": "image_ocr",
                "needs_verification": True,
            },
            "facts": facts,
            "fact_count": len(facts),
            "ingest": summary,
            "daily_summary": daily_summary,
            "external_network": False,
            "external_writes_performed": False,
        }
    )


def handle_email_visual_clarify(h: "Handler", parsed: "ParseResult") -> None:
    body = h.read_json_body()
    message_id = str(body.get("message_id") or "").strip()
    clarification = str(body.get("clarification") or body.get("text") or "").strip()
    if not message_id:
        h.send_json({"error": "message_id field required"}, status=400)
        return
    if not clarification:
        h.send_json({"error": "clarification field required"}, status=400)
        return

    db.init_db(h.paths)
    row = _stored_visual_message_row(h.paths, message_id)
    if not row:
        h.send_json({"error": "visual evidence not found"}, status=404)
        return
    if not _row_has_visual_ocr(row):
        h.send_json({"error": "message is not visual OCR evidence"}, status=400)
        return

    now = utc_now()
    original_ocr = _row_ocr_text(row)
    normalized_clarification = _normalize_visual_clarification(clarification, today=now[:10])
    message = _clarified_visual_message(row, clarification=clarification, normalized=normalized_clarification)
    facts = extract_email_facts(message, deadline_gate=deadline_gate_for_paths(h.paths))
    title_probe_text = "\n".join(part for part in (original_ocr, clarification) if part)
    slot_validation = validate_visual_calendar_slots(facts, ocr_text=title_probe_text, evidence_uri=message.source_id)
    persisted_facts = list(slot_validation.facts or tuple(facts))
    message_row_id = db.upsert_email_message(h.paths, message=message, facts=persisted_facts, ingested_at=now)
    calendar_row_ids: list[int] = []
    if slot_validation.status == "ready":
        for event in slot_validation.draft.events:
            calendar_row_ids.append(
                db.upsert_calendar_draft(
                    h.paths,
                    event=event,
                    created_at=now,
                    updated_at=now,
                    sync_state="local_draft",
                )
            )
    db.insert_audit_event(
        h.paths,
        action="email.visual_clarify",
        actor="system",
        subject="email_messages",
        capability="email_read",
        side_effect="local_db_write",
        allowed=True,
        confirmation_id="",
        metadata={
            "messages_seen": 1,
            "messages_persisted": 1,
            "facts_extracted": len(persisted_facts),
            "deadline_events_drafted": len(calendar_row_ids),
            "create_tasks": True,
            "create_tasks_source": "clarification",
            "slot_validation_status": slot_validation.status,
            "missing_fields": list(slot_validation.missing_fields),
        },
        created_at=now,
    )
    refreshed = _stored_message_row(h.paths, message_id) or {}
    facts_payload = list(refreshed.get("facts") or [])
    daily_summary = build_daily_landing_summary(h.paths, task_limit=20, calendar_limit=20, actor="dashboard", record_audit=False)
    summary = {
        "messages_seen": 1,
        "messages_persisted": 1,
        "facts_extracted": len(persisted_facts),
        "deadline_events_drafted": len(calendar_row_ids),
        "message_row_ids": [message_row_id],
        "calendar_draft_row_ids": calendar_row_ids,
        "confirmation_required": bool(calendar_row_ids),
        "slot_validation": slot_validation.to_dict(),
        "visual_clarification": True,
    }
    h.send_json(
        {
            "status": "ready",
            "mode": "visual_clarification",
            "message_id": message_id,
            "filename": _row_filename(row),
            "content_type": _row_content_type(row),
            "create_tasks": True,
            "create_tasks_source": "clarification",
            "slot_validation": slot_validation.to_dict(),
            "ocr": {
                "text_preview": original_ocr[:1000],
                "text_length": len(original_ocr),
                "confidence": _row_ocr_confidence(row),
                "warnings": _row_parser_warnings(row),
                "parser": _row_parser(row),
                "modality": _row_modality(row),
                "needs_verification": True,
            },
            "clarification": clarification[:500],
            "facts": facts_payload,
            "fact_count": len(facts_payload),
            "ingest": summary,
            "daily_summary": daily_summary,
            "external_network": False,
            "external_writes_performed": False,
        }
    )


def handle_retention_purge(h: "Handler", parsed: "ParseResult") -> None:
    query = parse_qs(parsed.query)
    before = query.get("before", [""])[0]
    sources = tuple(query.get("source", [])) or ("email", "calendar", "tasks", "audit", "approvals")
    confirmed = query.get("confirm", ["0"])[0] in {"1", "true", "yes"}
    if not before:
        h.send_json({"error": "before query parameter required"}, status=400)
        return
    try:
        result = (
            purge(h.paths, before=before, sources=sources, confirmed=True, actor="dashboard")
            if confirmed
            else plan_purge(h.paths, before=before, sources=sources)
        )
        h.send_json(result_to_dict(result))
    except ValueError as error:
        h.send_json({"error": str(error)}, status=400)
    except Exception as error:  # noqa: BLE001 - fail-soft API surface
        h.send_json({"error": str(error)}, status=500)


def _decode_image_payload(data_url: str, *, fallback_content_type: str) -> tuple[bytes, str]:
    content_type = fallback_content_type if fallback_content_type.startswith("image/") else "image/png"
    payload = data_url
    match = re.match(r"^data:([^;,]+)?;base64,(.*)$", data_url, flags=re.DOTALL)
    if match:
        if match.group(1):
            content_type = match.group(1)
        payload = match.group(2)
    if not content_type.startswith("image/"):
        raise ValueError("only image uploads are supported")
    try:
        decoded = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError) as error:
        raise ValueError("invalid base64 image payload") from error
    if not decoded:
        raise ValueError("image payload is empty")
    return decoded, content_type


def _safe_upload_name(filename: str) -> str:
    name = Path(filename or "uploaded-image.png").name
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip(".-")
    return name or "uploaded-image.png"


def _stored_message_row(paths, message_id: str) -> dict | None:
    return next((item for item in db.list_email_messages(paths, limit=5000) if item.get("message_id") == message_id), None)


def _stored_visual_message_row(paths, message_id: str) -> dict | None:
    row = _stored_message_row(paths, message_id)
    if not row:
        return None
    return row


def _row_has_visual_ocr(row: dict) -> bool:
    if str(row.get("message_id") or "").startswith("visual-upload-"):
        return True
    for metadata in row.get("attachment_metadata") or []:
        if isinstance(metadata, dict) and str(metadata.get("modality") or "") in {"image_ocr", "scanned_pdf_ocr"}:
            return True
    return False


def _row_ocr_text(row: dict) -> str:
    return "\n".join(str(item) for item in row.get("attachment_texts") or () if str(item or "").strip()).strip()


def _clarified_visual_message(row: dict, *, clarification: str, normalized: str) -> EmailMessage:
    body_parts = ["Local visual evidence provided by user."]
    if clarification:
        body_parts.append("User clarification:\n" + clarification)
    if normalized:
        body_parts.append("Normalized clarification:\n" + normalized)
    return EmailMessage(
        message_id=str(row.get("message_id") or ""),
        thread_id=str(row.get("thread_id") or "visual-upload"),
        sender=str(row.get("sender") or "local-evidence@lifeagent.local"),
        subject=str(row.get("subject") or "Image evidence"),
        received_at=str(row.get("received_at") or utc_now()),
        body_text="\n\n".join(body_parts),
        attachment_texts=tuple(str(item) for item in row.get("attachment_texts") or ()),
        attachment_names=tuple(str(item) for item in row.get("attachment_names") or ()),
        attachment_metadata=tuple(
            {str(key): str(value) for key, value in item.items()}
            for item in row.get("attachment_metadata") or ()
            if isinstance(item, dict)
        ),
        source_type=str(row.get("source_type") or "email"),
        trust_label=str(row.get("trust_label") or "email_evidence"),
        labels=tuple(str(item) for item in row.get("labels") or ()),
        list_unsubscribe=str(row.get("list_unsubscribe") or ""),
    )


def _normalize_visual_clarification(clarification: str, *, today: str) -> str:
    lines: list[str] = []
    relative = resolve_relative_date(clarification, today)
    if relative:
        lines.append(f"Deadline: {relative}")
    for value in _chinese_month_day_dates(clarification, today=today):
        line = f"Deadline: {value}"
        if line not in lines:
            lines.append(line)
    return "\n".join(lines)


_CN_MONTH_DAY_RE = re.compile(r"(?:(\d{4})\s*[年/-]\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]?")


def _chinese_month_day_dates(text: str, *, today: str) -> list[str]:
    year_default = today[:4] if re.match(r"\d{4}", today) else utc_now()[:4]
    values: list[str] = []
    for match in _CN_MONTH_DAY_RE.finditer(text):
        year = int(match.group(1) or year_default)
        month = int(match.group(2))
        day = int(match.group(3))
        if 1 <= month <= 12 and 1 <= day <= 31:
            values.append(f"{year:04d}-{month:02d}-{day:02d}")
    return values


def _first_attachment_metadata(row: dict) -> dict:
    for metadata in row.get("attachment_metadata") or []:
        if isinstance(metadata, dict):
            return metadata
    return {}


def _row_filename(row: dict) -> str:
    names = [str(item) for item in row.get("attachment_names") or () if str(item or "").strip()]
    if names:
        return names[0]
    return str(_first_attachment_metadata(row).get("attachment_name") or "uploaded image")


def _row_content_type(row: dict) -> str:
    return str(_first_attachment_metadata(row).get("content_type") or "image/png")


def _row_ocr_confidence(row: dict) -> float:
    try:
        return float(_first_attachment_metadata(row).get("ocr_confidence") or 0)
    except (TypeError, ValueError):
        return 0.0


def _row_parser_warnings(row: dict) -> list[str]:
    value = str(_first_attachment_metadata(row).get("parser_warnings") or "")
    return [item.strip() for item in value.split(",") if item.strip()]


def _row_parser(row: dict) -> str:
    return str(_first_attachment_metadata(row).get("parser") or "local_ocr")


def _row_modality(row: dict) -> str:
    return str(_first_attachment_metadata(row).get("modality") or "image_ocr")
