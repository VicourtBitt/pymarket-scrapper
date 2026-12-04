"""Measure identity-resolution quality on the labelled test set.

Usage:
    python scripts/evaluate_identity.py                 # report for configs/identity/vendor.yml
    python scripts/evaluate_identity.py --no-sweep      # skip the threshold comparison
    python scripts/evaluate_identity.py --fail-on-wrong-links

Writes Markdown to stdout (and to $GITHUB_STEP_SUMMARY in GitHub Actions).
"""

import argparse
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from identity import load_identity_config  # noqa: E402
from identity.evaluation import (  # noqa: E402
    AUTO_CORRECT, AUTO_WRONG, CORRECT_NO_MATCH, MISSED, REVIEW_NOT_IN_ERP, REVIEW_WITH_ANSWER,
    REVIEW_WITHOUT_ANSWER, GOLDEN_DIR, REFERENCE_CONFIG_DIR, evaluate, with_thresholds,
)

LABELS = {
    AUTO_CORRECT: "✅ linked correctly",
    AUTO_WRONG: "❌ linked WRONG",
    REVIEW_WITH_ANSWER: "👀 review (answer offered)",
    REVIEW_WITHOUT_ANSWER: "⚠️ review (answer missing)",
    REVIEW_NOT_IN_ERP: "👀 review (not in ERP)",
    MISSED: "⚠️ missed",
    CORRECT_NO_MATCH: "✅ no match (correct)",
}


def pct(value: float) -> str:
    return f"{value * 100:.0f}%"


def summary_lines(report, title: str) -> list[str]:
    counts = report.counts
    total, in_erp = len(report.results), report.in_erp
    review = counts[REVIEW_WITH_ANSWER] + counts[REVIEW_WITHOUT_ANSWER] + counts[REVIEW_NOT_IN_ERP]
    return [
        f"## {title}",
        "",
        f"{total} scraped vendors, {in_erp} of them exist in the ERP.",
        "",
        "| Result | Value |",
        "|---|---|",
        f"| Wrong automatic links | **{report.wrong_links}** |",
        f"| Linked automatically (of those in the ERP) | {counts[AUTO_CORRECT]} / {in_erp} ({pct(report.automation_rate)}) |",
        f"| Linked, or right answer offered for review | {counts[AUTO_CORRECT] + counts[REVIEW_WITH_ANSWER]} / {in_erp} ({pct(report.found_rate)}) |",
        f"| Precision of automatic links | {pct(report.auto_precision)} |",
        f"| Sent to review | {review} / {total} |",
        f"| In the ERP but missed | {counts[MISSED] + counts[REVIEW_WITHOUT_ANSWER]} |",
        f"| Not in the ERP and correctly left unmatched | {counts[CORRECT_NO_MATCH]} / {total - in_erp} |",
        "",
    ]


def case_lines(report) -> list[str]:
    lines = ["## Every case", "", "| Vendor | Case | Expected | Outcome | Top candidates |", "|---|---|---|---|---|"]
    for result in report.results:
        top = ", ".join(f"{key} {score:.0f}%" for key, score in result.candidates[:3]) or "—"
        outcome = LABELS[result.outcome]
        if result.linked:
            outcome += f" → {result.linked}"
        lines.append(f"| {result.vendor_id} {result.name} | {result.case} | {result.expected or 'not in ERP'} "
                     f"| {outcome} | {top} |")
    return lines + [""]


def sweep_lines(config) -> list[str]:
    lines = [
        "## Threshold comparison",
        "",
        "Same test set, different settings (current setting in bold).",
        "",
        "| auto_accept | min_auto_evidence | Wrong links | Linked automatically | Found (linked or offered) | Sent to review |",
        "|---|---|---|---|---|---|",
    ]
    current = (config.thresholds.auto_accept, config.thresholds.min_auto_evidence)
    for auto_accept in (90, 95, 98):
        for evidence in (0.0, 0.5):
            report = evaluate(with_thresholds(config, auto_accept=auto_accept, min_auto_evidence=evidence))
            counts = report.counts
            review = counts[REVIEW_WITH_ANSWER] + counts[REVIEW_WITHOUT_ANSWER] + counts[REVIEW_NOT_IN_ERP]
            cells = [f"{auto_accept:g}", f"{evidence:g}", str(report.wrong_links), pct(report.automation_rate),
                     pct(report.found_rate), str(review)]
            if (auto_accept, evidence) == current:
                cells = [f"**{cell}**" for cell in cells]
            lines.append("| " + " | ".join(cells) + " |")
    return lines + [""]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config-dir", type=Path, default=REFERENCE_CONFIG_DIR,
                        help="Directory with vendor.yml (default: the reference config of the test set; "
                             "pass configs/identity to measure your production config)")
    parser.add_argument("--no-sweep", action="store_true")
    parser.add_argument("--fail-on-wrong-links", action="store_true")
    args = parser.parse_args()

    config = load_identity_config("vendor", args.config_dir)
    report = evaluate(config)
    lines = ["# Identity resolution quality", "",
             f"Test set: `{GOLDEN_DIR.relative_to(PROJECT_ROOT)}`, configuration: "
             f"`{(args.config_dir / 'vendor.yml').resolve().relative_to(PROJECT_ROOT)}`.", ""]
    lines += summary_lines(report, "Current configuration")
    if not args.no_sweep:
        lines += sweep_lines(config)
    lines += case_lines(report)
    text = "\n".join(lines)
    print(text)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as handle:
            handle.write(text + "\n")
    return 1 if args.fail_on_wrong_links and report.wrong_links else 0


if __name__ == "__main__":
    raise SystemExit(main())
