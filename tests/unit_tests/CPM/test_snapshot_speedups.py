"""
The two scheduler speedups must not change any schedule, and work must not
start in a gap between availability periods.

* Capacity snapshots seed pool availability for the whole grid in one pass
  (``*_on_grid``) instead of one ``*_in_range`` call per grid cell.
* ``Pert._no_candidate_can_start`` skips the snapshot at events where crews
  alone rule out every candidate.

Each is checked two ways: the new pool methods against the per-call methods
they replace, and whole schedules with the speedup switched off.  The random
plans include availability gaps, time-varying limits, substitute crafts,
equipment, zone task and worker limits, zero-duration activities and windows.
"""
import logging
import random
from datetime import datetime, timedelta

import pytest

from conftest import REPO_ROOT, SCHEMA_PATH
from CPM.outage_data import OutageData
from CPM.pert import Pert

T0 = datetime(2027, 1, 1)
NPP = str(REPO_ROOT / "doc" / "demos" / "rcpsp" / "outage_demo" / "npp_outage.json")
STRATEGIES = [("max_use_res_ranked", None), ("max_use_res_ranked", "LF"), ("first", "GRPW"),
              ("max_use_res_shuffled", None)]
# The snapshot is also built by these, but they do not use the pre-check.
SNAPSHOT_ONLY = [("md_knapsack", None), ("look_ahead", None)]


def _ts(hours):
    return (T0 + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S")


def _periods(rng, key, lo, hi, allow_none=False):
    cuts = sorted(rng.sample(range(3, 300), rng.randint(0, 4)))
    edges = [0] + cuts + [1500]
    out = []
    for a, b in zip(edges, edges[1:]):
        if rng.random() < 0.2:
            continue                                   # a gap
        period = {"start_date": _ts(a), "end_date": _ts(b), key: rng.randint(lo, hi)}
        if allow_none and rng.random() < 0.6:
            period["max_concurrent_workers"] = rng.randint(2, 10)
        out.append(period)
    return out or [{"start_date": _ts(0), "end_date": _ts(1500), key: hi}]


def _random_plan(seed):
    rng = random.Random(seed)
    skills = ["A", "B", "C"]
    ids = [f"T{i:03d}" for i in range(rng.randint(20, 70))]
    tasks = [{"task_id": "START", "duration": 0, "successors": [], "required_resources": [],
              "required_equipment": [], "is_hold_point": False}]
    for tid in ids:
        req = []
        for s in rng.sample(skills, rng.randint(1, 2)):
            r = {"skill_type": s, "crew_count": rng.randint(1, 4)}
            if rng.random() < 0.25:
                r["alternative_skill_types"] = [x for x in skills if x != s][:rng.randint(1, 2)]
            req.append(r)
        t = {"task_id": tid, "duration": rng.choice([0, 1, 2.5, 4, 6, 8, 12]), "successors": [],
             "required_resources": req, "is_hold_point": False,
             "required_equipment": ([{"equipment_id": "CRANE", "quantity_needed": rng.randint(1, 2)}]
                                    if rng.random() < 0.15 else [])}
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
    tasks.append({"task_id": "END", "duration": 0, "successors": [], "required_resources": [],
                  "required_equipment": [], "is_hold_point": False})
    for t in tasks[1:-1]:
        t["successors"] = t["successors"] or ["END"]
    return {
        "outage": {"outage_id": f"R{seed}", "start_date": "2027-01-01", "target_end_date": "2027-12-31",
                   "working_hours_per_day": 24},
        "tasks": tasks,
        "resources": [{"skill_type": s, "availability_periods": _periods(rng, "available_count", 2, 9)}
                      for s in skills],
        "equipment": [{"equipment_id": "CRANE", "description": "crane",
                       "availability_periods": _periods(rng, "quantity_available", 1, 2)}],
        "locations": [{"location_id": z, "description": z,
                       "availability_periods": _periods(rng, "max_concurrent_tasks", 1, 3, allow_none=True)}
                      for z in ("Z1", "Z2")],
    }


def _plan(name):
    if name == "npp":
        return Pert.from_json_file(NPP, schema_path=SCHEMA_PATH)
    return Pert(outage_data=OutageData.from_dict(_random_plan(name)))


def _schedule(pert, sgs, rule, seed=7):
    random.seed(seed)
    logging.disable(logging.CRITICAL)
    try:
        out = pert.calculateScheduleWithResources(sgs, priority_rule=rule)
    finally:
        logging.disable(logging.NOTSET)
    return _outcome(pert, out)


def _outcome(pert, out):
    """Everything a forecast reads from a run: times, finish, and the snapshot-based analytics."""
    times = {a.returnName(): a.returnAbsTimes() for a in pert.forwardDict}
    chain = sorted(a.returnName() for a in pert.constrained_chain_set)
    tf = {a.returnName(): v for a, v in pert.actual_tf.items()}
    return out["scheduled_duration"], out["n_completed"], times, chain, tf


def _replan(pert, hours):
    logging.disable(logging.CRITICAL)
    try:
        pert.calculateScheduleWithResources()
        out = pert.replan(hours)
    finally:
        logging.disable(logging.NOTSET)
    return _outcome(pert, out)


def _random_grid(rng, n_max=12):
    hours = sorted({round(rng.uniform(-5, 320), rng.choice([0, 1, 3])) for _ in range(rng.randint(1, n_max))})
    return [T0 + timedelta(hours=h) for h in hours]


# ---------------------------------------------------------------------------
# The pool methods against the per-call methods they replace
# ---------------------------------------------------------------------------

class TestGridMethods:
    @pytest.mark.parametrize("seed", range(40))
    def test_equal_to_the_per_cell_lookups(self, seed):
        data = OutageData.from_dict(_random_plan(seed))
        rng = random.Random(seed)
        for _ in range(25):
            grid = _random_grid(rng)
            cells = list(zip(grid, grid[1:]))
            for skill in data.crew_pool.get_all_skills():
                expect = [data.crew_pool.get_availability_in_cell(skill, a, b) for a, b in cells]
                expect.append(data.crew_pool.get_availability(skill, grid[-1]))
                assert data.crew_pool.availability_on_grid(skill, grid) == expect
            for eq in data.equipment_pool.get_all_equipment_ids():
                expect = [data.equipment_pool.get_availability_in_cell(eq, a, b) for a, b in cells]
                expect.append(data.equipment_pool.get_availability(eq, grid[-1]))
                assert data.equipment_pool.availability_on_grid(eq, grid) == expect
            for loc in data.location_pool.get_all_location_ids():
                caps = [data.location_pool.get_capacity_in_cell(loc, a, b) for a, b in cells]
                caps.append(data.location_pool.get_capacity(loc, grid[-1]))
                tasks, workers = data.location_pool.capacity_on_grid(loc, grid)
                assert tasks == [c["max_tasks"] for c in caps]
                assert workers == [c.get("max_workers") for c in caps]

    def test_unknown_ids(self):
        data = OutageData.from_dict(_random_plan(0))
        grid = [T0, T0 + timedelta(hours=5)]
        assert data.crew_pool.availability_on_grid("NOPE", grid) == [0, 0]
        assert data.equipment_pool.availability_on_grid("NOPE", grid) == [0, 0]
        assert data.location_pool.capacity_on_grid("NOPE", grid) == ([0, 0], [None, 0])
        assert data.crew_pool.availability_upper_bound("NOPE", T0) == 0

    @pytest.mark.parametrize("seed", range(40))
    def test_upper_bound_is_the_largest_cell_value(self, seed):
        data = OutageData.from_dict(_random_plan(seed))
        rng = random.Random(1000 + seed)
        for skill in data.crew_pool.get_all_skills():
            for _ in range(30):
                t = T0 + timedelta(hours=round(rng.uniform(-5, 1600), 2))
                ends = [t + timedelta(hours=x) for x in (1e-3, 0.5, 1, 3, 10, 50, 200, 2000)]
                starts = [p["start_date"] for p in data.crew_pool.resources[skill].periods
                          if p["start_date"] > t]
                ends += [s + timedelta(seconds=1) for s in starts]   # just into each later period
                values = [data.crew_pool.get_availability_in_cell(skill, t, e) for e in ends]
                assert data.crew_pool.availability_upper_bound(skill, t) == max(values)

    def test_upper_bound_in_a_gap_is_zero(self):
        data = OutageData.from_dict({
            "outage": {"outage_id": "G", "start_date": "2027-01-01", "target_end_date": "2027-02-01",
                       "working_hours_per_day": 24},
            "tasks": [{"task_id": "A", "duration": 1, "successors": [], "required_resources": [],
                       "required_equipment": [], "is_hold_point": False}],
            "resources": [{"skill_type": "M", "availability_periods": [
                {"start_date": _ts(0), "end_date": _ts(8), "available_count": 2},
                {"start_date": _ts(16), "end_date": _ts(24), "available_count": 5}]}],
            "equipment": [], "locations": []})
        pool = data.crew_pool
        assert pool.availability_upper_bound("M", T0 + timedelta(hours=10)) == 0      # in the gap
        assert pool.availability_upper_bound("M", T0 + timedelta(hours=3)) == 2
        assert pool.availability_upper_bound("M", T0 + timedelta(hours=16)) == 5
        assert pool.availability_upper_bound("M", T0 + timedelta(hours=30)) == 0      # after the last
        # The range minimum still ignores the gap (the analytics rely on it).
        assert pool.get_availability_in_range("M", T0 + timedelta(hours=10), T0 + timedelta(hours=20)) == 5


# ---------------------------------------------------------------------------
# Whole schedules with each speedup switched off
# ---------------------------------------------------------------------------

class _WithoutGridMethods:
    """A pool proxy that hides the grid methods, forcing the per-cell snapshot."""

    _HIDDEN = {"availability_on_grid", "capacity_on_grid"}
    _PER_CELL = {"get_availability_in_range", "get_capacity_in_range"}

    def __init__(self, pool):
        self._pool = pool
        self.per_cell_calls = 0

    def __getattr__(self, name):
        if name in self._HIDDEN:
            raise AttributeError(name)
        attr = getattr(self._pool, name)
        if name in self._PER_CELL:
            def counted(*args, **kwargs):
                self.per_cell_calls += 1
                return attr(*args, **kwargs)
            return counted
        return attr


PLANS = ["npp"] + list(range(24))


class TestSchedulesUnchanged:
    @pytest.mark.parametrize("plan", PLANS)
    @pytest.mark.parametrize("sgs, rule", STRATEGIES + SNAPSHOT_ONLY)
    def test_snapshot_fast_path(self, plan, sgs, rule):
        fast = _plan(plan)
        fast.generateInfo()
        slow = _plan(plan)
        slow.generateInfo()
        for attr in ("crew_pool", "equipment_pool", "location_pool"):
            setattr(slow, attr, _WithoutGridMethods(getattr(slow, attr)))
        assert _schedule(fast, sgs, rule) == _schedule(slow, sgs, rule)
        assert slow.crew_pool.per_cell_calls > 0           # the per-cell path really ran

    @pytest.mark.parametrize("plan", PLANS)
    @pytest.mark.parametrize("sgs, rule", STRATEGIES)
    def test_no_candidate_precheck(self, plan, sgs, rule, monkeypatch):
        with_check = _plan(plan)
        with_check.generateInfo()
        result = _schedule(with_check, sgs, rule)
        without = _plan(plan)
        without.generateInfo()
        monkeypatch.setattr(Pert, "_no_candidate_can_start", lambda self, ordered, t: False)
        assert _schedule(without, sgs, rule) == result

    @pytest.mark.parametrize("plan, hours", [("npp", 40.0), ("npp", 120.0), (3, 10.0), (11, 20.0), (17, 6.0)])
    def test_replan(self, plan, hours, monkeypatch):
        fast = _plan(plan)
        fast.generateInfo()
        expected = _replan(fast, hours)
        slow = _plan(plan)
        slow.generateInfo()
        for attr in ("crew_pool", "equipment_pool", "location_pool"):
            setattr(slow, attr, _WithoutGridMethods(getattr(slow, attr)))
        monkeypatch.setattr(Pert, "_no_candidate_can_start", lambda self, ordered, t: False)
        assert _replan(slow, hours) == expected

    @pytest.mark.parametrize("plan", ["npp", 3, 11])
    def test_with_varied_durations(self, plan, monkeypatch):
        """As in a Monte Carlo sample: durations change, then the plan is rescheduled."""
        results = []
        for precheck in (True, False):
            if not precheck:
                monkeypatch.setattr(Pert, "_no_candidate_can_start", lambda self, ordered, t: False)
            pert = _plan(plan)
            pert.generateInfo()
            runs = []
            for k in range(4):
                r = random.Random(f"{plan}-{k}")
                pert.set_durations({a.returnName(): a.duration * r.choice([0.7, 1.0, 1.4])
                                    for a in pert.forwardDict if a.duration > 0}, extended_metrics=False)
                runs.append(_schedule(pert, "max_use_res_ranked", None))
            results.append(runs)
        assert results[0] == results[1]


class TestPrecheckFires:
    def test_skips_events_on_a_crew_limited_plan(self, monkeypatch):
        pert = _plan("npp")
        pert.generateInfo()
        calls = {"skipped": 0, "events": 0}
        original = Pert._no_candidate_can_start

        def counting(self, ordered, t):
            calls["events"] += 1
            skipped = original(self, ordered, t)
            calls["skipped"] += skipped
            return skipped

        monkeypatch.setattr(Pert, "_no_candidate_can_start", counting)
        _schedule(pert, "max_use_res_ranked", None)
        assert calls["events"] > 50
        assert calls["skipped"] > 0.2 * calls["events"]     # about half on this plan

    def test_never_rules_out_zero_duration_work(self):
        pert = _plan(0)
        pert.generateInfo()
        zero = [a for a in pert.forwardDict if pert._effective_duration(a) <= 0]
        assert zero
        busy = [a for a in pert.forwardDict if a.getRequiredResources()]
        # Even with every crew taken, a zero-duration candidate keeps the event open.
        pert.ongoing = []
        huge = [{"skill_type": s, "crew_count": 10 ** 6} for s in pert.crew_pool.get_all_skills()]
        blocked = busy[0]
        blocked.required_resources = huge
        assert pert._no_candidate_can_start([blocked], pert.startTime) is True
        assert pert._no_candidate_can_start([blocked, zero[0]], pert.startTime) is False

    def test_pools_without_the_bound_disable_it(self):
        pert = _plan("npp")
        pert.generateInfo()
        pert.crew_pool = object()
        assert pert._no_candidate_can_start(list(pert.forwardDict), pert.startTime) is False


# ---------------------------------------------------------------------------
# Work does not start in a gap between availability periods
# ---------------------------------------------------------------------------

def _gap_plan(crew_periods, *, first=7.2, second=4.0, equipment_periods=None, location_periods=None):
    """START -> A (first h, no crew) -> B (second h, 2 x M) -> END."""
    b = {"task_id": "B", "duration": second, "successors": ["END"], "is_hold_point": False,
         "required_resources": [{"skill_type": "M", "crew_count": 2}], "required_equipment": []}
    if equipment_periods:
        b["required_equipment"] = [{"equipment_id": "CRANE", "quantity_needed": 1}]
    if location_periods:
        b["location_id"] = "BAY"
    data = {
        "outage": {"outage_id": "GAP", "start_date": "2027-01-01", "target_end_date": "2027-02-01",
                   "working_hours_per_day": 24},
        "tasks": [
            {"task_id": "START", "duration": 0, "successors": ["A"], "required_resources": [],
             "required_equipment": [], "is_hold_point": False},
            {"task_id": "A", "duration": first, "successors": ["B"], "required_resources": [],
             "required_equipment": [], "is_hold_point": False},
            b,
            {"task_id": "END", "duration": 0, "successors": [], "required_resources": [],
             "required_equipment": [], "is_hold_point": False}],
        "resources": [{"skill_type": "M", "availability_periods": [
            {"start_date": _ts(a), "end_date": _ts(z), "available_count": n} for a, z, n in crew_periods]}],
        "equipment": ([{"equipment_id": "CRANE", "description": "crane", "availability_periods": [
            {"start_date": _ts(a), "end_date": _ts(z), "quantity_available": 1} for a, z in equipment_periods]}]
                      if equipment_periods else []),
        "locations": ([{"location_id": "BAY", "description": "bay", "availability_periods": [
            {"start_date": _ts(a), "end_date": _ts(z), "max_concurrent_tasks": 1} for a, z in location_periods]}]
                      if location_periods else []),
    }
    pert = Pert(outage_data=OutageData.from_dict(data))
    pert.generateInfo()
    logging.disable(logging.CRITICAL)
    try:
        pert.calculateScheduleWithResources()
    finally:
        logging.disable(logging.NOTSET)
    start, end = next(a for a in pert.forwardDict if a.returnName() == "B").returnAbsTimes()
    return (start - T0).total_seconds() / 3600, (end - T0).total_seconds() / 3600


class TestAvailabilityGaps:
    def test_waits_for_the_crew_to_arrive(self):
        # Ready at 7.2 h; the crew's first period starts at 8 h.
        assert _gap_plan([(8, 200, 2)]) == (8.0, 12.0)

    def test_waits_through_a_gap_between_periods(self):
        # Ready at 11 h, inside the gap from 10 h to 14 h.
        assert _gap_plan([(0, 10, 2), (14, 200, 2)], first=11.0) == (14.0, 18.0)

    def test_starts_at_once_when_the_crew_is_there(self):
        assert _gap_plan([(0, 10, 2), (14, 200, 2)], first=3.0) == (3.0, 7.0)

    def test_work_already_started_may_run_into_a_gap(self):
        # Starts at 7 h with the crew there and runs past the 10 h period end, as before.
        assert _gap_plan([(0, 10, 2), (14, 200, 2)], first=7.0) == (7.0, 11.0)

    def test_equipment_and_locations_follow_the_same_rule(self):
        crew = [(0, 200, 2)]
        assert _gap_plan(crew, equipment_periods=[(9, 200)]) == (9.0, 13.0)
        assert _gap_plan(crew, location_periods=[(9.5, 200)]) == (9.5, 13.5)

    def test_end_of_day_join_is_not_a_gap(self):
        data = OutageData.from_dict({
            "outage": {"outage_id": "J", "start_date": "2027-01-01", "target_end_date": "2027-02-01",
                       "working_hours_per_day": 24},
            "tasks": [{"task_id": "A", "duration": 1, "successors": [], "required_resources": [],
                       "required_equipment": [], "is_hold_point": False}],
            "resources": [{"skill_type": "M", "availability_periods": [
                {"start_date": "2027-01-01T00:00:00", "end_date": "2027-01-01T23:59:59", "available_count": 3},
                {"start_date": "2027-01-02T00:00:00", "end_date": "2027-01-05T23:59:59", "available_count": 4}]}],
            "equipment": [], "locations": []})
        pool = data.crew_pool
        in_join = datetime(2027, 1, 1, 23, 59, 59, 500000)
        assert pool.get_availability_in_cell("M", in_join, in_join + timedelta(hours=2)) == 4
        assert pool.availability_upper_bound("M", in_join) == 4
        in_gap = datetime(2027, 1, 5, 23, 59, 59) + timedelta(minutes=5)
        assert pool.get_availability_in_cell("M", in_gap, in_gap + timedelta(hours=2)) == 0

    def test_the_demo_outage_is_unchanged(self):
        pert = _plan("npp")
        pert.generateInfo()
        finish, completed, *_ = _schedule(pert, "max_use_res_ranked", None)
        assert (finish, completed) == (319.0, 68)
