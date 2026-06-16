from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sentineldesk import db
from sentineldesk.cdp import CDPCapture
from sentineldesk.config import get_paths
from sentineldesk.email.attachments import parse_attachment_file
from sentineldesk.email.ingest import ingest_messages, load_email_json, stored_email_messages
from sentineldesk.monitor import run_target
from sentineldesk.tasks import list_tasks, task_evidence
from sentineldesk.vision.ocr import VisionOcrResult


class MultimodalEvidenceTests(unittest.TestCase):
    def test_image_attachment_ocr_enters_facts_with_low_trust_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            image = root / "bill.png"
            image.write_bytes(b"fake image payload")
            emails = root / "emails.json"
            emails.write_text(
                json.dumps(
                    {
                        "messages": [
                            {
                                "message_id": "m-vision-bill",
                                "thread_id": "t-vision-bill",
                                "sender": "billing@example.com",
                                "subject": "Bill screenshot",
                                "received_at": "2026-06-10T09:00:00Z",
                                "body": "Please see the attached screenshot.",
                                "attachment_paths": ["bill.png"],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            with patch(
                "sentineldesk.email.attachments.ocr_image_file",
                return_value=VisionOcrResult(
                    "Utility Bill\nAmount due: $142.17\nPlease pay by July 8, 2026.",
                    confidence=0.91,
                    page_count=1,
                ),
            ):
                messages = load_email_json(emails)

            message = messages[0]
            self.assertEqual(message.attachment_names, ("bill.png",))
            self.assertIn("$142.17", message.attachment_texts[0])
            self.assertEqual(message.attachment_metadata[0]["modality"], "image_ocr")
            self.assertEqual(message.attachment_metadata[0]["trust_label"], "visual_derived_needs_review")

            paths = get_paths(root / "home")
            ingest_messages(paths, messages, ingested_at="2026-06-10T12:00:00Z")
            amount_fact = db.list_email_facts(paths, kind="amount")[0]
            self.assertEqual(amount_fact["value"], "$142.17")
            self.assertLess(amount_fact["confidence"], 0.75)
            self.assertEqual(amount_fact["metadata"]["evidence_modality"], "image_ocr")
            self.assertEqual(amount_fact["metadata"]["needs_verification"], "true")

            stored = stored_email_messages(paths)[0]
            self.assertEqual(stored.attachment_metadata[0]["modality"], "image_ocr")
            row = db.list_email_messages(paths)[0]
            self.assertEqual(row["attachment_metadata"][0]["modality"], "image_ocr")

            amount_task = list_tasks(paths, kind="amount")[0]
            evidence = task_evidence(paths, task_id=amount_task["task_id"])
            fact = evidence["sources"][0]["matched_facts"][0]
            self.assertEqual(fact["modality"], "image_ocr")
            self.assertTrue(fact["needs_verification"])
            self.assertEqual(evidence["sources"][0]["attachment_metadata"][0]["modality"], "image_ocr")

    def test_scanned_pdf_ocr_fallback_only_when_text_layer_is_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdf = Path(tmp) / "notice.pdf"
            pdf.write_bytes(b"%PDF fake")

            class PageWithText:
                def extract_text(self) -> str:
                    return "Text-layer notice: submit by August 1, 2026."

            class PageWithoutText:
                def extract_text(self) -> str:
                    return ""

            class ReaderWithText:
                def __init__(self, path: str) -> None:
                    self.pages = [PageWithText()]

            class ReaderWithoutText:
                def __init__(self, path: str) -> None:
                    self.pages = [PageWithoutText()]

            with patch("sentineldesk.email.attachments._load_pdf_parser", return_value=ReaderWithText):
                with patch("sentineldesk.email.attachments.ocr_pdf_pages") as ocr:
                    parsed = parse_attachment_file(pdf)
            self.assertIn("Text-layer notice", parsed.text)
            ocr.assert_not_called()
            self.assertEqual(parsed.metadata["modality"], "pdf_text")

            with patch("sentineldesk.email.attachments._load_pdf_parser", return_value=ReaderWithoutText):
                with patch(
                    "sentineldesk.email.attachments.ocr_pdf_pages",
                    return_value=VisionOcrResult(
                        "Scanned notice: submit by August 1, 2026.",
                        confidence=0.88,
                        page_count=1,
                        parser="local_pdf_ocr",
                    ),
                ) as ocr:
                    parsed = parse_attachment_file(pdf)
            ocr.assert_called_once()
            self.assertIn("Scanned notice", parsed.text)
            self.assertIn("pdf_text_empty", parsed.warnings)
            self.assertEqual(parsed.metadata["modality"], "scanned_pdf_ocr")

    def test_ocr_unavailable_warns_without_crashing_ingest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            image = root / "empty.png"
            image.write_bytes(b"fake image payload")
            emails = root / "emails.json"
            emails.write_text(
                json.dumps(
                    {
                        "messages": [
                            {
                                "message_id": "m-empty-ocr",
                                "thread_id": "t-empty-ocr",
                                "sender": "notice@example.com",
                                "subject": "Image only",
                                "received_at": "2026-06-10T09:00:00Z",
                                "body": "No deadline in body.",
                                "attachment_paths": ["empty.png"],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            with patch(
                "sentineldesk.email.attachments.ocr_image_file",
                return_value=VisionOcrResult("", warnings=("vision_ocr_unavailable",), page_count=1),
            ):
                messages = load_email_json(emails)

            self.assertEqual(messages[0].attachment_texts, ("",))
            self.assertIn("vision_ocr_unavailable", messages[0].attachment_metadata[0]["parser_warnings"])
            paths = get_paths(root / "home")
            summary = ingest_messages(paths, messages, ingested_at="2026-06-10T12:00:00Z")
            self.assertEqual(summary["messages_persisted"], 1)

    def test_portal_screenshot_ocr_writes_visual_observation_for_unknown_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = get_paths(Path(tmp) / "home")
            db.init_db(paths)
            db.upsert_target(
                paths,
                name="portal",
                url="cdp://127.0.0.1:9222/current?id=target-1",
                kind="opt",
                high_stakes=True,
                created_at="2026-06-10T12:00:00Z",
            )
            target = db.get_target(paths, name="portal")
            assert target is not None
            html = "<!doctype html><html><head><title>Portal</title></head><body>" + ("Account details " * 20) + "</body></html>"

            with patch(
                "sentineldesk.monitor.capture_from_url",
                return_value=CDPCapture(html=html, final_url="https://example.edu/portal", screenshot=b"fake-png"),
            ):
                with patch(
                    "sentineldesk.monitor.ocr_image_bytes",
                    return_value=VisionOcrResult("Portal screenshot says submit by July 9, 2026.", confidence=0.82),
                ):
                    run = run_target(paths, target)

            evidence = json.loads(Path(run["evidence"]["path"]).read_text(encoding="utf-8"))
            self.assertEqual(evidence["visual_observation"]["modality"], "portal_screenshot_ocr")
            self.assertTrue(evidence["visual_observation"]["needs_verification"])
            self.assertIn("July 9, 2026", evidence["visual_observation"]["text_preview"])


if __name__ == "__main__":
    unittest.main()
