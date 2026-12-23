"""
sweep_schedules.py: record resource-constrained schedules to compare two versions.

Schedules a fixed set of plans with several strategies and writes, for each
plan and strategy, the finish, the number of completed activities and every
activity's start and finish.  Run it on two checkouts and compare the files to
see exactly which schedules a scheduler change moves.

The plans are

- the demo outage ``doc/demos/rcpsp/outage_demo/npp_outage.json``,
- every plan in ``doc/demos/rcpsp/examples/`` that loads as an outage plan
  (the PSPLIB instances there use another format and are skipped), and
- random plans (seeds 0 to 23 by default) from a copy of the generator in
  ``tests/unit_tests/CPM/test_snapshot_speedups.py``, which have availability
  gaps, time-varying limits, substitute crafts, equipment, zones,
  zero-duration work and windows.  The copy keeps the script runnable on
  older checkouts; a test checks that the two generators agree.

Usage (from the repository root)::

    python doc/demos/rcpsp/comp_perf/sweep_schedules.py --out new.json
    python doc/demos/rcpsp/comp_perf/sweep_schedules.py --repo ../LOGOS-old --out old.json
    python doc/demos/rcpsp/comp_perf/sweep_schedules.py --compare old.json new.json

``--repo`` selects the checkout whose ``src`` is imported; the plans always come
from this checkout, so both runs schedule the same plans.
"""

import argparse
import json
import logging
import random
import sys
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parents[4]
DEMO = HERE / "doc" / "demos" / "rcpsp" / "outage_demo" / "npp_outage.json"
EXAMPLES = HERE / "doc" / "demos" / "rcpsp" / "examples"
T0 = datetime(2027, 1, 1)
STRATEGIES = [
    ("max_use_res_ranked", None),
    ("max_use_res_ranked", "LF"),
    ("first", "GRPW"),
    ("max_use_res_shuffled", None),
    ("md_knapsack", None),
    ("look_ahead", None),
    ("max_use_res_ranked", "wcs"),
]


# Copy of the random-plan generator in tests/unit_tests/CPM/test_snapshot_speedups.py.
def _ts(hours):
    return (T0 + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S")


def _periods(rng, key, lo, hi, allow_none=False):
    cuts = sorted(rng.sample(range(3, 300), rng.randint(0, 4)))
    edges = [0] + cuts + [1500]
    out = []
    for a, b in zip(edges, edges[1:]):
        if rng.random() < 0.2:
            continue  # a gap
        period = {"start_date": _ts(a), "end_date": _ts(b), key: rng.randint(lo, hi)}
        if allow_none and rng.random() < 0.6:
            period["max_concurrent_workers"] = rng.randint(2, 10)
        out.append(period)
    return out or [{"start_date": _ts(0), "end_date": _ts(1500), key: hi}]


def _random_plan(seed):
    rng = random.Random(seed)
    skills = ["A", "B", "C"]
    ids = [f"T{i:03d}" for i in range(rng.randint(20, 70))]
    tasks = [
        {
            "task_id": "START",
            "duration": 0,
            "successors": [],
            "required_resources": [],
            "required_equipment": [],
            "is_hold_point": False,
        }
    ]
    for tid in ids:
        req = []
        for s in rng.sample(skills, rng.randint(1, 2)):
            r = {"skill_type": s, "crew_count": rng.randint(1, 4)}
            if rng.random() < 0.25:
                r["alternative_skill_types"] = [x for x in skills if x != s][: rng.randint(1, 2)]
            req.append(r)
        t = {
            "task_id": tid,
            "duration": rng.choice([0, 1, 2.5, 4, 6, 8, 12]),
            "successors": [],
            "required_resources": req,
            "is_hold_point": False,
            "required_equipment": (
                [{"equipment_id": "CRANE", "quantity_needed": rng.randint(1, 2)}]
                if rng.random() < 0.15
                else []
            ),
        }
        if rng.random() < 0.3:
            t["location_id"] = rng.choice(["Z1", "Z2"])
            if rng.random() < 0.3:
                t["zone_ids"] = ["Z1", "Z2"]
        if rng.random() < 0.1:
            t["window_earliest_start_hours"] = rng.choice([0, 10, 24, 48])
        tasks.append(t)
    by_id = {t["task_id"]: t for t in tasks}
    for i, tid in enumerate(ids):
        preds = rng.sample(ids[:i], min(i, rng.randint(0, 3))) if i else []
        for p in preds or ["START"]:
            by_id[p]["successors"].append(tid)
    tasks.append(
        {
            "task_id": "END",
            "duration": 0,
            "successors": [],
            "required_resources": [],
            "required_equipment": [],
            "is_hold_point": False,
        }
    )
    for t in tasks[1:-1]:
        t["successors"] = t["successors"] or ["END"]
    return {
        "outage": {
            "outage_id": f"R{seed}",
            "start_date": "2027-01-01",
            "target_end_date": "2027-12-31",
            "working_hours_per_day": 24,
        },
        "tasks": tasks,
        "resources": [
            {"skill_type": s, "availability_periods": _periods(rng, "available_count", 2, 9)}
            for s in skills
        ],
        "equipment": [
            {
                "equipment_id": "CRANE",
                "description": "crane",
                "availability_periods": _periods(rng, "quantity_available", 1, 2),
            }
        ],
        "locations": [
            {
                "location_id": z,
                "description": z,
                "availability_periods": _periods(
                    rng, "max_concurrent_tasks", 1, 3, allow_none=True
                ),
            }
            for z in ("Z1", "Z2")
        ],
    }


def _plans(n_random):
    """``(name, plan dict)`` for every plan in the sweep."""
    plans = [("npp_outage", json.loads(DEMO.read_text()))]
    for path in sorted(EXAMPLES.glob("*.json")):
        data = json.loads(path.read_text())
        if isinstance(data, dict) and "tasks" in data and "outage" in data:
            plans.append((path.stem, data))
    plans += [(f"random_{seed}", _random_plan(seed)) for seed in range(n_random)]
    return plans


def sweep(n_random=24):
    """Schedule every plan with every strategy.

    Returns:
        dict: ``{"<plan>|<sgs>|<rule>": {"finish", "n_completed", "times"}}``,
        with times in hours from the plan start (``None`` when unscheduled).
    """
    from CPM.outage_data import OutageData
    from CPM.pert import Pert

    out = {}
    for name, data in _plans(n_random):
        for sgs, rule in STRATEGIES:
            pert = Pert(outage_data=OutageData.from_dict(json.loads(json.dumps(data))))
            pert.generateInfo()
            random.seed(7)
            logging.disable(logging.CRITICAL)
            try:
                res = pert.calculateScheduleWithResources(sgs, priority_rule=rule)
            finally:
                logging.disable(logging.NOTSET)
            t0 = pert.startTime
            times = {}
            for act in pert.forwardDict:
                start, end = act.returnAbsTimes()
                times[act.returnName()] = (
                    None
                    if start is None or end is None
                    else [
                        round((start - t0).total_seconds() / 3600, 6),
                        round((end - t0).total_seconds() / 3600, 6),
                    ]
                )
            out[f"{name}|{sgs}|{rule}"] = {
                "finish": res.get("scheduled_duration"),
                "n_completed": res.get("n_completed"),
                "times": times,
            }
    return out


def compare(old, new):
    """Print each schedule that differs between two sweep files; return how many."""
    changed = 0
    for key in sorted(set(old) | set(new)):
        a, b = old.get(key), new.get(key)
        if a == b:
            continue
        changed += 1
        if a is None or b is None:
            print(f"{key}: only in {'new' if a is None else 'old'}")
            continue
        moved = sum(
            1 for k in set(a["times"]) | set(b["times"]) if a["times"].get(k) != b["times"].get(k)
        )
        print(
            f"{key}: finish {a['finish']} -> {b['finish']}, completed {a['n_completed']} -> "
            f"{b['n_completed']}, {moved} activities moved"
        )
    print(f"{changed} of {len(set(old) | set(new))} schedules differ")
    return changed


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--repo", type=Path, default=HERE, help="checkout whose src/ is imported")
    parser.add_argument("--random", type=int, default=24, help="number of random plans")
    parser.add_argument("--out", type=Path, help="write the sweep to this JSON file")
    parser.add_argument(
        "--compare",
        nargs=2,
        type=Path,
        metavar=("OLD", "NEW"),
        help="compare two sweep files instead of running",
    )
    args = parser.parse_args()
    if args.compare:
        old, new = (json.loads(p.read_text()) for p in args.compare)
        compare(old, new)
        return
    sys.path.insert(0, str(args.repo.resolve() / "src"))
    result = sweep(args.random)
    text = json.dumps(result, sort_keys=True)
    if args.out:
        args.out.write_text(text)
    import CPM

    print(f"{len(result)} schedules, CPM from {Path(CPM.__file__).parent}")


if __name__ == "__main__":
    main()
