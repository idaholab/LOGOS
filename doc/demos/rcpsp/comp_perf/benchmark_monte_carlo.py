"""
benchmark_monte_carlo.py: time per Monte Carlo sample of the resource-constrained schedule.

Times ``run_monte_carlo`` (one process) on

- the demo outage ``doc/demos/rcpsp/outage_demo/npp_outage.json`` (68 activities), and
- synthetic layered outages of the requested sizes, with four crews of 12
  (the same generator as ``tests/unit_tests/CPM/test_monte_carlo.py``).

Every activity gets a three-point duration (0.8x, 1x, 1.6x its plan).  The
script uses only the public API, so it can be run on any checkout that has
``CPM.monte_carlo`` to compare versions on the same plans and seeds.

Usage (from the repository root)::

    python doc/demos/rcpsp/comp_perf/benchmark_monte_carlo.py
    python doc/demos/rcpsp/comp_perf/benchmark_monte_carlo.py --sizes 1000 3000 --samples 10
    python doc/demos/rcpsp/comp_perf/benchmark_monte_carlo.py --out results.json
"""
import argparse
import json
import logging
import random
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO / "src"))

from CPM.monte_carlo import ThreePoint, run_monte_carlo  # noqa: E402
from CPM.outage_data import OutageData  # noqa: E402
from CPM.pert import Pert  # noqa: E402

DEMO = REPO / "doc" / "demos" / "rcpsp" / "outage_demo" / "npp_outage.json"
SCHEMA = REPO / "src" / "CPM" / "outage_schema.json"
SKILLS = ("MECH", "ELEC", "IC", "HP")


def synthetic_outage(n, seed=1, width=40):
    """Layered random outage with ``n`` activities competing for four crews of 12."""
    rng = random.Random(seed)
    tasks = [{"task_id": "START", "duration": 0, "successors": [], "required_resources": [],
              "required_equipment": [], "is_hold_point": False}]
    ids = [f"T{i:05d}" for i in range(n)]
    for tid in ids:
        tasks.append({"task_id": tid, "duration": rng.choice([2, 4, 6, 8, 12]), "successors": [],
                      "location_id": None, "required_equipment": [], "is_hold_point": False,
                      "required_resources": [{"skill_type": rng.choice(SKILLS),
                                              "crew_count": rng.randint(1, 3)}]})
    by_id = {t["task_id"]: t for t in tasks}
    layers = [ids[i:i + width] for i in range(0, n, width)]
    by_id["START"]["successors"] = list(layers[0])
    for prev, nxt in zip(layers, layers[1:]):
        for tid in nxt:
            for pred in rng.sample(prev, min(2, len(prev))):
                by_id[pred]["successors"].append(tid)
    tasks.append({"task_id": "END", "duration": 0, "successors": [], "required_resources": [],
                  "required_equipment": [], "is_hold_point": False})
    for t in tasks[1:-1]:
        t["successors"] = t["successors"] or ["END"]
    crews = [{"skill_type": s, "availability_periods": [{
        "start_date": "2027-01-01T00:00:00", "end_date": "2028-12-31T23:59:59",
        "available_count": 12}]} for s in SKILLS]
    data = {"outage": {"outage_id": "SYNTHETIC", "start_date": "2027-01-01",
                       "target_end_date": "2027-12-31", "working_hours_per_day": 24},
            "tasks": tasks, "resources": crews, "equipment": [], "locations": []}
    return Pert(outage_data=OutageData.from_dict(data))


def spread(pert):
    return {a.name: ThreePoint(0.8 * a.duration, a.duration, 1.6 * a.duration)
            for a in pert.forwardDict if a.name not in ("START", "END") and a.duration > 0}


def time_per_sample(pert, n_samples, seed, reps):
    """Best of ``reps`` runs, in seconds per sample (the planned run included)."""
    pert.generateInfo()
    best = float("inf")
    for _ in range(reps):
        t0 = time.perf_counter()
        result = run_monte_carlo(pert, spread(pert), n_samples=n_samples, seed=seed)
        best = min(best, (time.perf_counter() - t0) / n_samples)
    return best, result


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--sizes", type=int, nargs="*", default=[3000],
                    help="synthetic outage sizes (default: 3000)")
    ap.add_argument("--samples", type=int, default=5, help="samples per run (default: 5)")
    ap.add_argument("--demo-samples", type=int, default=100,
                    help="samples on the demo outage (default: 100)")
    ap.add_argument("--reps", type=int, default=3, help="runs per plan; the best is kept")
    ap.add_argument("--seed", type=int, default=1, help="plan and sampling seed (default: 1)")
    ap.add_argument("--out", help="write the results to this JSON file")
    args = ap.parse_args(argv)
    logging.disable(logging.WARNING)

    rows = []
    plans = [("demo outage (68 activities)",
              lambda: Pert.from_json_file(str(DEMO), schema_path=str(SCHEMA)), args.demo_samples)]
    plans += [(f"synthetic, {n} activities, seed {args.seed}",
               (lambda n=n: synthetic_outage(n, seed=args.seed)), args.samples) for n in args.sizes]
    for label, build, n_samples in plans:
        seconds, result = time_per_sample(build(), n_samples, args.seed, args.reps)
        rows.append({"plan": label, "samples": n_samples, "seconds_per_sample": seconds,
                     "planned_hours": result.planned_duration, "p50_hours": result.percentile(50)})
        print(f"{label:40s} {seconds:8.4f} s per sample  ({n_samples} samples, best of {args.reps})")
    if args.out:
        Path(args.out).write_text(json.dumps(rows, indent=2))


if __name__ == "__main__":
    main()
