from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sentineldesk.email.attachments import IMAGE_SUFFIXES, parse_attachment_file


VISUAL_PARSE_SUFFIXES = IMAGE_SUFFIXES | {".pdf"}


@dataclass
class VisualParseReport:
    fixture_dir: str
    file_count: int = 0
    parsed_count: int = 0
    warning_count: int = 0
    files: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "fixture_dir": self.fixture_dir,
            "file_count": self.file_count,
            "parsed_count": self.parsed_count,
            "warning_count": self.warning_count,
            "files": self.files,
            "status": "skipped" if self.file_count == 0 else "completed",
        }


def evaluate_visual_parse(fixture_dir: str | Path) -> VisualParseReport:
    root = Path(fixture_dir)
    files = sorted(path for path in root.rglob("*") if path.is_file() and path.suffix.lower() in VISUAL_PARSE_SUFFIXES)
    report = VisualParseReport(fixture_dir=str(root), file_count=len(files))
    for path in files:
        parsed = parse_attachment_file(path)
        has_text = bool(parsed.text.strip())
        warnings = list(parsed.warnings)
        report.files.append(
            {
                "name": path.name,
                "content_type": parsed.content_type,
                "modality": parsed.metadata.get("modality", ""),
                "parser": parsed.metadata.get("parser", ""),
                "has_text": has_text,
                "text_length": len(parsed.text),
                "warnings": warnings,
            }
        )
        if has_text:
            report.parsed_count += 1
        report.warning_count += len(warnings)
    return report


def render_visual_parse_summary(report: VisualParseReport) -> str:
    data = report.to_dict()
    lines = [
        f"visual parse eval: {data['status']}",
        f"fixture_dir: {report.fixture_dir}",
        f"files: {report.file_count}",
        f"parsed_with_text: {report.parsed_count}",
        f"warnings: {report.warning_count}",
    ]
    for item in report.files:
        warning_text = ", ".join(item["warnings"]) if item["warnings"] else "none"
        lines.append(
            f"- {item['name']}: has_text={item['has_text']} modality={item['modality']} parser={item['parser']} warnings={warning_text}"
        )
    return "\n".join(lines)
