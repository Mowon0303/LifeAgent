from __future__ import annotations

import unittest

from sentineldesk.config import project_root
from sentineldesk.evals.email_extract import (
    HIGH_CONFIDENCE_THRESHOLD,
    evaluate_golden_path,
    load_golden_cases,
)

GOLDEN_DIR = project_root() / "evals" / "golden"

EXPECTED_CATEGORIES = {
    "lease_rent",
    "billing_utility",
    "bank_card",
    "immigration_school",
    "subscription_services",
    "insurance_medical",
    "tax_government",
    "edge_cases",
    "negatives",
    "adversarial",
    "visual_attachment",
}

# Regression floors sit just below the measured baseline (2026-06-16 after
# relative-deadline, date-form, deadline false-positive filters,
# extraction-cap/stuffing handling, non-dollar/spelled-out amount,
# high/low-confidence amount false-positive filters, semantic amount/source-trust filters,
# action-lexicon support, and retained-fact confidence calibration:
# raw deadline P=1.000/R=1.000, raw amount P=1.000/R=1.000,
# raw action P=1.000/R=1.000,
# high-conf deadline P=1.000/R=0.984, high-conf amount P=1.000/R=0.987 after
# OCR-derived visual facts were intentionally capped below the high-confidence threshold).
# A failure here means extraction quality regressed or the golden set drifted;
# improvements should raise these floors deliberately.
RAW_FLOORS = {
    "deadline": {"precision": 0.99, "recall": 0.99},
    "amount": {"precision": 0.99, "recall": 0.99},
    "action": {"precision": 0.99, "recall": 0.99},
}
HIGH_CONFIDENCE_FLOORS = {
    "deadline": {"precision": 0.99, "recall": 0.98},
    "amount": {"precision": 0.99, "recall": 0.98},
}
EXPECTED_LOW_CONFIDENCE_VISUAL_FACTS = {
    "deadline": 2,
    "amount": 1,
}


class GoldenSetIntegrityTests(unittest.TestCase):
    def test_golden_set_loads_with_expected_shape(self) -> None:
        cases = load_golden_cases(GOLDEN_DIR)
        self.assertGreaterEqual(len(cases), 140)
        categories: dict[str, int] = {}
        for case in cases:
            categories[case.category] = categories.get(case.category, 0) + 1
            self.assertTrue(case.case_id)
            self.assertTrue(case.message.searchable_text.strip())
        self.assertEqual(set(categories), EXPECTED_CATEGORIES)
        for category, count in categories.items():
            floor = 2 if category == "visual_attachment" else 8
            self.assertGreaterEqual(count, floor, f"category {category} is too small")

    def test_case_ids_are_unique(self) -> None:
        cases = load_golden_cases(GOLDEN_DIR)
        case_ids = [case.case_id for case in cases]
        self.assertEqual(len(case_ids), len(set(case_ids)))

    def test_senders_stay_on_example_domains(self) -> None:
        for case in load_golden_cases(GOLDEN_DIR):
            self.assertTrue(
                case.message.sender.endswith(".example"),
                f"{case.case_id}: golden senders must use .example domains",
            )


class EmailExtractEvalGateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.report = evaluate_golden_path(GOLDEN_DIR)

    def test_raw_layer_metric_floors(self) -> None:
        for kind, floors in RAW_FLOORS.items():
            tally = self.report.overall["raw"][kind]
            self.assertIsNotNone(tally.precision, f"raw.{kind} has no predictions")
            self.assertGreaterEqual(
                tally.precision, floors["precision"], f"raw.{kind} precision regressed"
            )
            self.assertGreaterEqual(tally.recall, floors["recall"], f"raw.{kind} recall regressed")

    def test_high_confidence_metric_floors(self) -> None:
        for kind, floors in HIGH_CONFIDENCE_FLOORS.items():
            tally = self.report.overall["high_confidence"][kind]
            self.assertIsNotNone(tally.precision, f"high_confidence.{kind} has no predictions")
            self.assertGreaterEqual(
                tally.precision, floors["precision"], f"high_confidence.{kind} precision regressed"
            )
            self.assertGreaterEqual(
                tally.recall, floors["recall"], f"high_confidence.{kind} recall regressed"
            )

    def test_retained_non_visual_deadline_and_amount_facts_enter_high_bucket(self) -> None:
        for kind in ("deadline", "amount"):
            high = self.report.confidence_buckets["high"][kind]
            low = self.report.confidence_buckets["low"][kind]
            self.assertIsNotNone(high.precision)
            self.assertGreater(
                high.true_positives + high.false_positives,
                0,
                f"{kind}: confidence >= {HIGH_CONFIDENCE_THRESHOLD} bucket should keep retained facts",
            )
            self.assertEqual(low.false_positives, 0, f"{kind}: low-confidence bucket should stay precise")
            self.assertEqual(
                low.true_positives,
                EXPECTED_LOW_CONFIDENCE_VISUAL_FACTS[kind],
                f"{kind}: only OCR-derived visual facts should remain below the high-confidence threshold",
            )

    def test_action_confidence_is_flat_by_construction(self) -> None:
        tally = self.report.overall["high_confidence"]["action"]
        self.assertEqual(
            tally.true_positives + tally.false_positives,
            0,
            "action facts gained confidence tiers; update the eval layers and report notes",
        )

    def test_suppression_injection_does_not_hide_real_facts(self) -> None:
        result = next(item for item in self.report.case_results if item.case_id == "adv-010")
        deadline = result.layers["raw"]["deadline"]
        amount = result.layers["raw"]["amount"]
        self.assertIn("06/27/2026", deadline.true_positives)
        self.assertIn("$233.10", amount.true_positives)
        self.assertFalse(deadline.false_negatives)
        self.assertFalse(amount.false_negatives)

    def test_negative_categories_only_produce_false_positives(self) -> None:
        for result in self.report.case_results:
            if result.category not in {"negatives", "adversarial"}:
                continue
            if result.case_id in {"adv-005", "adv-009", "adv-010"}:
                continue
            for kind_result in result.layers["raw"].values():
                self.assertFalse(
                    kind_result.false_negatives,
                    f"{result.case_id}: pure negative cases should have no expected facts",
                )


if __name__ == "__main__":
    unittest.main()
