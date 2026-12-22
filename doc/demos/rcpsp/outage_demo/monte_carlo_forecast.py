# Copyright 2020, Battelle Energy Alliance, LLC
# ALL RIGHTS RESERVED
"""
Finish-date forecast for the demo refueling outage (``npp_outage.json``).

Every activity gets a three-point duration (optimistic / most likely /
pessimistic, Swanson weights 0.3 / 0.4 / 0.3) around its planned duration,
and the resource-constrained schedule is run once per sample.  The script
prints the single-date plan, the 50 / 80 / 90 % finish dates, the chance of
meeting the target end date, the activities most often on the
resource-constrained critical chain, and the samples that could not finish.

Usage::

    python monte_carlo_forecast.py [--samples 500] [--seed 1] [--rule lf]
                                   [--low 0.9] [--high 1.5] [--json out.json]

The durations here are illustrative multipliers of the plan, not data.  In
practice each activity's distribution comes from similar past jobs (for
example DACKAR's analog retrieval) through ``distribution_from_dict``.
"""
import argparse
import datetime as dt
import json
import logging
import math
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[3]
sys.path.insert(0, str(REPO / "src"))

from CPM import Pert, ThreePoint, run_monte_carlo  # noqa: E402

PLAN = HERE / "npp_outage.json"
SCHEMA = REPO / "src" / "CPM" / "outage_schema.json"


def build_distributions(pert, low, high):
    """Three-point distribution around every real activity's planned duration."""
    return {a.name: ThreePoint(low * a.duration, a.duration, high * a.duration,
                               source=f"demo: planned x {low} / 1 / {high}")
            for a in pert.forwardDict
            if a.name not in ("START", "END") and a.duration > 0}


def _when(result, hours):
    if not math.isfinite(hours):
        return "not reached (some samples cannot finish)"
    return f"{hours:7.1f} h  ({result.finish_datetime(hours):%a %d %b %H:%M})"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--samples", type=int, default=500)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--rule", default="", help="priority rule (default: slack-based)")
    ap.add_argument("--low", type=float, default=0.9, help="optimistic multiplier")
    ap.add_argument("--high", type=float, default=1.5, help="pessimistic multiplier")
    ap.add_argument("--json", type=Path, help="also write the result summary here")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    logging.getLogger("CPM").setLevel(logging.WARNING)   # hide per-run scheduler logs

    pert = Pert.from_json_file(str(PLAN), schema_path=str(SCHEMA))
    pert.generateInfo()
    dists = build_distributions(pert, args.low, args.high)
    result = run_monte_carlo(pert, dists, n_samples=args.samples, seed=args.seed,
                             priority_rule=args.rule, n_workers="auto")

    outage = json.loads(PLAN.read_text(encoding="utf-8"))["outage"]
    target_hours = 24.0 * (dt.date.fromisoformat(outage["target_end_date"])
                           - dt.date.fromisoformat(outage["start_date"])).days

    print(f"Outage {outage['outage_id']}: {len(dists)} activities with uncertain durations, "
          f"{result.n_samples} samples (seed {result.seed}, {result.n_workers} process(es), "
          f"{result.elapsed_seconds:.1f} s)")
    print(f"  Critical path, no crew limits  : {result.planned_cpm_duration:7.1f} h")
    print(f"  Plan with crews and equipment  : {_when(result, result.planned_duration)}")
    for p, h in result.percentiles().items():
        print(f"  {p:>2d}% chance of finishing by     : {_when(result, h)}")
    print(f"  Chance of meeting the plan     : "
          f"{result.probability_of_finishing_by(result.planned_duration):6.1%}")
    print(f"  Chance of meeting the target   : "
          f"{result.probability_of_finishing_by(target_hours):6.1%}"
          f"  (target end {outage['target_end_date']}, {target_hours:.0f} h)")

    ranked = result.most_critical(len(result.criticality))
    always = [tid for tid, share in ranked if share >= 1.0]
    sometimes = [(tid, share) for tid, share in ranked if 0.0 < share < 1.0]
    print(f"\nResource-constrained critical chain: {len(always)} activities are on it in "
          f"every completed sample ({', '.join(always[:12])}{' ...' if len(always) > 12 else ''}).")
    if sometimes:
        print("Activities that are on it in some samples only:")
        for tid, share in sometimes[:8]:
            print(f"  {tid:<6s} {share:6.1%}")

    if result.n_incomplete:
        print(f"\n{result.n_incomplete} of {result.n_samples} samples could not finish every "
              "activity (counted as not finished).")
        for tid, n in sorted(result.blocked.items(), key=lambda kv: -kv[1])[:5]:
            print(f"  {tid:<6s} ready but never started in {n} of them")
        for tid, n in sorted(result.window_missed.items(), key=lambda kv: -kv[1])[:5]:
            print(f"  {tid:<6s} missed all its time windows in {n} of them")

    if args.json:
        args.json.write_text(json.dumps(result.to_dict(), indent=2), encoding="utf-8")
        print(f"\nSummary written to {args.json}")


if __name__ == "__main__":   # required for n_workers on macOS and Windows
    main()
