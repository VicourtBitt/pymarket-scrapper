"""Replay the auto-link policy over analysts' decisions to tune thresholds.

Usage:
    DATABASE_URL=... python scripts/identity_tuning_report.py --entity vendor [--marketplace amazon]

Prints Markdown: for each auto_accept / min_auto_evidence pair, how many of the
records a person decided would have been linked automatically, correctly or
wrongly. Nothing is changed.
"""

import argparse
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from identity import load_identity_config  # noqa: E402
from identity.sync import session_factory_for  # noqa: E402
from identity.tuning import recommend, replay  # noqa: E402


MIN_DECISIONS = 30


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--entity", default="vendor", choices=["vendor", "product"])
    parser.add_argument("--marketplace")
    parser.add_argument("--config-dir", type=Path, default=PROJECT_ROOT / "configs" / "identity")
    parser.add_argument("--database-url", default=os.getenv("DATABASE_URL"))
    args = parser.parse_args()
    if not args.database_url:
        parser.error("DATABASE_URL or --database-url is required")

    config = load_identity_config(args.entity, args.config_dir)
    current = (config.thresholds.auto_accept, config.thresholds.min_auto_evidence)
    with session_factory_for(args.database_url)() as session:
        results = replay(session, config, (80, 85, 90, 95, 98), (0.0, 0.5), args.marketplace)
    decisions = results[0].decisions if results else 0
    print(f"# Threshold tuning from {decisions} human decisions ({args.entity})\n")
    if decisions == 0:
        print("No decisions by analysts yet. Review some records first.")
        return 0
    print("| auto_accept | min_auto_evidence | Would link correctly | Would link WRONGLY | Still reviewed |")
    print("|---|---|---|---|---|")
    for r in results:
        cells = [f"{r.auto_accept:g}", f"{r.min_auto_evidence:g}", str(r.would_link_correctly),
                 str(r.would_link_wrongly), str(r.still_reviewed)]
        if (r.auto_accept, r.min_auto_evidence) == current:
            cells = [f"**{c}**" for c in cells]
        print("| " + " | ".join(cells) + " |")
    best = recommend(results)
    print()
    if decisions < MIN_DECISIONS:
        print(f"Only {decisions} decisions: too few to recommend a change "
              f"(at least {MIN_DECISIONS} are needed). Keep the current settings.")
    elif best:
        print(f"Most automation with no wrong links: auto_accept {best.auto_accept:g}, "
              f"min_auto_evidence {best.min_auto_evidence:g} ({best.would_link_correctly} of {decisions} "
              "decisions would not have needed a person). Check on a larger sample before changing.")
    else:
        print("No setting automates any of these decisions without a wrong link; keep the current one.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
