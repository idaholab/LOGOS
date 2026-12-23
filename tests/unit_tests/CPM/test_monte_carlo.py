"""
Unit tests for the native Monte Carlo (``CPM.monte_carlo``).

Coverage:
- Distributions: validation, Swanson default, sampling support and
  frequencies, LogNormal.from_percentiles, JSON round-trip and parse errors
- Runner, known answers: degenerate distributions reproduce the plan; a
  serial chain's finish is the sum of sampled durations; criticality of a
  fork-join equals the probability that a branch is the longest
- Runner, contract: planned finish equals a plain scheduler run; durations and
  priorities are restored (also on error); seeded runs reproduce; common
  random numbers across activities; parallel runs equal serial runs
- Priority policies: baseline freezes the order; dynamic rules need
  per_sample
- Incomplete samples: a missed time window and an exhausted dose budget are
  recorded as not finished, with the blocking activity named
- MonteCarloResult statistics: inverted-CDF percentiles, inf handling, JSON
- Pert: generateInfo(extended_metrics=False) defers the extended priority
  metrics, and priority_calculation() recomputes them before use
- RAVEN workflow: per_sample gives the same finish, sample by sample, as the
  set_durations + schedule loop of ``BaseCPMmodel.run()`` (and the real
  ``run()`` when RAVEN is installed)
- Timing check on a synthetic outage of 2,000 activities (slow)
"""
import json
import math
import os
import random
import time
import zlib
from concurrent.futures.process import BrokenProcessPool
from datetime import datetime

import numpy as np
import pytest

from conftest import REPO_ROOT, SCHEMA_PATH, assert_valid_schedule
from CPM.activity import Activity
from CPM.monte_carlo import (
    AUTO_MIN_SAMPLES_PER_WORKER, AUTO_PARALLEL_MIN_SECONDS, SWANSON_PROBABILITIES,
    Empirical, LogNormal, MonteCarloResult, ThreePoint, _baseline_priorities, auto_workers,
    distribution_from_dict, plan_order_priorities, run_monte_carlo, schedule_start_hours)
import CPM.monte_carlo as monte_carlo
from CPM.outage_data import EquipmentPool, LocationPool, OutageData, ResourcePool
from CPM.pert import Pert

_START = datetime(2027, 3, 1)
NPP_OUTAGE = str(REPO_ROOT / "doc" / "demos" / "rcpsp" / "outage_demo" / "npp_outage.json")
TEST_CASE_1 = str(REPO_ROOT / "doc" / "demos" / "rcpsp" / "examples" / "test_case_1.json")
EXAMPLE_10 = str(REPO_ROOT / "doc" / "demos" / "rcpsp" / "examples" / "example_10.json")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _schedulable(fwd):
    """Pert on graph ``fwd`` with unlimited pools and a start time."""
    p = Pert(graph=fwd)
    p.crew_pool, p.equipment_pool, p.location_pool = ResourcePool(), EquipmentPool(), LocationPool()
    p.consumable_pool = None
    p.system_state_pool = None
    p.startTime = _START
    p.generateInfo()
    return p


def _chain(durations):
    """START -> T0 -> T1 -> ... -> END with the given durations."""
    acts = [Activity("START", 0.0)] + [Activity(f"T{i}", d) for i, d in enumerate(durations)] \
        + [Activity("END", 0.0)]
    fwd = {a: [acts[i + 1]] if i + 1 < len(acts) else [] for i, a in enumerate(acts)}
    return _schedulable(fwd)


def _fork_join():
    """START -> {A(4), B(6)} -> C(2) -> END."""
    start, a, b, c, end = (Activity("START", 0.0), Activity("A", 4.0), Activity("B", 6.0),
                           Activity("C", 2.0), Activity("END", 0.0))
    return _schedulable({start: [a, b], a: [c], b: [c], c: [end], end: []})


def _durations(p):
    return {a.name: a.duration for a in p.forwardDict}


def _load(path):
    p = Pert.from_json_file(path, schema_path=SCHEMA_PATH)
    p.generateInfo()
    return p


def _spread(p, lo=0.8, hi=1.6):
    """Three-point distribution around every non-dummy activity's duration."""
    return {a.name: ThreePoint(lo * a.duration, a.duration, hi * a.duration)
            for a in p.forwardDict if a.name not in ("START", "END") and a.duration > 0}


def _synthetic_outage(n, seed=1, skills=("MECH", "ELEC", "IC", "HP"), width=40):
    """Layered random outage with ``n`` activities competing for four crews."""
    rng = random.Random(seed)
    tasks = [{"task_id": "START", "duration": 0, "successors": [], "required_resources": [],
              "required_equipment": [], "is_hold_point": False}]
    ids = [f"T{i:05d}" for i in range(n)]
    for tid in ids:
        tasks.append({"task_id": tid, "duration": rng.choice([2, 4, 6, 8, 12]), "successors": [],
                      "location_id": None, "required_equipment": [], "is_hold_point": False,
                      "required_resources": [{"skill_type": rng.choice(skills),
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
        "available_count": 12}]} for s in skills]
    data = {"outage": {"outage_id": "SYNTHETIC", "start_date": "2027-01-01",
                       "target_end_date": "2027-12-31", "working_hours_per_day": 24},
            "tasks": tasks, "resources": crews, "equipment": [], "locations": []}
    p = Pert(outage_data=OutageData.from_dict(data))
    p.generateInfo()
    return p


# ---------------------------------------------------------------------------
# Distributions
# ---------------------------------------------------------------------------

class TestThreePoint:

    def test_default_is_swanson(self):
        assert ThreePoint(1, 2, 3).probabilities == SWANSON_PROBABILITIES

    def test_probabilities_are_normalized(self):
        assert ThreePoint(1, 2, 3, probabilities=(1, 2, 1)).probabilities == (0.25, 0.5, 0.25)

    @pytest.mark.parametrize("low,mid,high", [(3, 2, 4), (1, 5, 4), (-1, 2, 3), (1, 2, math.inf)])
    def test_rejects_bad_values(self, low, mid, high):
        with pytest.raises(ValueError):
            ThreePoint(low, mid, high)

    @pytest.mark.parametrize("probs", [(0.5, 0.5), (0, 0, 0), (-0.1, 0.6, 0.5)])
    def test_rejects_bad_probabilities(self, probs):
        with pytest.raises(ValueError):
            ThreePoint(1, 2, 3, probabilities=probs)

    def test_samples_only_the_three_points_at_their_frequencies(self):
        draws = ThreePoint(8, 12, 20).sample(np.random.default_rng(0), 40000)
        assert set(np.unique(draws)) == {8.0, 12.0, 20.0}
        freq = [np.mean(draws == v) for v in (8, 12, 20)]
        assert freq == pytest.approx(SWANSON_PROBABILITIES, abs=0.01)

    def test_mean(self):
        assert ThreePoint(8, 12, 20).mean() == pytest.approx(0.3 * 8 + 0.4 * 12 + 0.3 * 20)


class TestEmpirical:

    def test_defaults(self):
        d = Empirical((3, 5, 9))
        assert d.weights is None
        assert d.n_observations == 3

    def test_weights_normalized_and_used(self):
        d = Empirical((10, 20), weights=(3, 1))
        assert d.weights == (0.75, 0.25)
        draws = d.sample(np.random.default_rng(1), 40000)
        assert np.mean(draws == 10) == pytest.approx(0.75, abs=0.01)
        assert d.mean() == pytest.approx(12.5)

    @pytest.mark.parametrize("values,weights", [((), None), ((1, -2), None), ((1, 2), (1,)),
                                                ((1, 2), (0, 0))])
    def test_rejects_bad_input(self, values, weights):
        with pytest.raises(ValueError):
            Empirical(values, weights)

    def test_rejects_bad_provenance(self):
        with pytest.raises(ValueError):
            Empirical((1, 2), n_observations=-1)
        with pytest.raises(ValueError):
            Empirical((1, 2), source=3)


class TestLogNormal:

    def test_from_percentiles_reproduces_p50_and_p80(self):
        d = LogNormal.from_percentiles(12.0, 15.0)
        assert d.median == pytest.approx(12.0)
        draws = d.sample(np.random.default_rng(2), 200000)
        assert np.percentile(draws, 50) == pytest.approx(12.0, rel=0.01)
        assert np.percentile(draws, 80) == pytest.approx(15.0, rel=0.01)

    def test_zero_sigma_is_deterministic(self):
        draws = LogNormal(7.0, 0.0).sample(np.random.default_rng(3), 10)
        assert np.all(draws == 7.0)

    @pytest.mark.parametrize("median,sigma", [(0, 0.3), (-1, 0.3), (5, -0.1)])
    def test_rejects_bad_parameters(self, median, sigma):
        with pytest.raises(ValueError):
            LogNormal(median, sigma)

    def test_from_percentiles_rejects_p80_below_p50(self):
        with pytest.raises(ValueError):
            LogNormal.from_percentiles(10, 8)


class TestDistributionJson:

    @pytest.mark.parametrize("dist", [
        Empirical((4, 6, 9), weights=(1, 2, 1), source="analogs", n_observations=3),
        ThreePoint(8, 12, 20, source="planner"),
        ThreePoint(1, 2, 3, probabilities=(0.2, 0.5, 0.3), n_observations=5),
        LogNormal(12.0, 0.25, source="paper"),
    ])
    def test_round_trip(self, dist):
        text = json.dumps(dist.to_dict())
        assert distribution_from_dict(json.loads(text)) == dist

    def test_lognormal_from_p50_p80(self):
        d = distribution_from_dict({"type": "lognormal", "p50": 12, "p80": 15})
        assert d == LogNormal.from_percentiles(12, 15)

    def test_three_point_defaults_to_swanson(self):
        d = distribution_from_dict({"type": "three_point", "low": 1, "mid": 2, "high": 3})
        assert d.probabilities == SWANSON_PROBABILITIES

    @pytest.mark.parametrize("bad", [
        {"type": "beta", "a": 1},
        {"values": [1, 2]},
        {"type": "three_point", "low": 1, "mid": 2},
        {"type": "empirical", "values": [1], "extra": 1},
        {"type": "lognormal", "median": 12, "sigma": 0.2, "p50": 12},
        "three_point",
        {"type": "three_point", "low": 1, "mid": 2, "high": 3, "probabilities": 0.5},
        {"type": "empirical", "values": 5},
        {"type": "empirical", "values": [1, 2], "weights": "equal"},
        {"type": "lognormal", "median": None, "sigma": 0.2},
        {"type": "lognormal", "p50": 12, "p80": None},
        {"type": "three_point", "low": "one", "mid": 2, "high": 3},
        {"type": "lognormal", "median": "12", "sigma": 0.2},
        {"type": "lognormal", "p50": 12, "p80": "15"},
        {"type": "three_point", "low": 1, "mid": "2", "high": 3},
        {"type": "empirical", "values": [1, "2"]},
        {"type": "empirical", "values": [1, 2], "weights": [1, "1"]},
        {"type": "three_point", "low": 1, "mid": 2, "high": 3, "probabilities": [0.3, "0.4", 0.3]},
        {"type": "lognormal", "median": True, "sigma": 0.2},
    ])
    def test_rejects_bad_json(self, bad):
        with pytest.raises(ValueError):
            distribution_from_dict(bad)

    def test_bad_json_names_the_activity(self):
        p = _chain([4.0, 3.0])
        with pytest.raises(ValueError, match="activity 'T0'.*must be a list"):
            run_monte_carlo(p, {"T0": {"type": "empirical", "values": 5}}, n_samples=2)
        with pytest.raises(ValueError, match="activity 'T0'.*invalid value"):
            run_monte_carlo(p, {"T0": {"type": "lognormal", "median": None, "sigma": 0.2}},
                            n_samples=2)

    def test_streams_are_keyed_by_the_whole_id(self):
        # Two different ids never share a stream.  "plumless" and "buckeroo" have
        # the same CRC32, so a 32-bit hash of the id would give them one stream.
        assert zlib.crc32(b"plumless") == zlib.crc32(b"buckeroo")
        a = monte_carlo._task_stream(7, "plumless").random(4)
        b = monte_carlo._task_stream(7, "buckeroo").random(4)
        c = monte_carlo._task_stream(7, "plumless").random(4)
        assert not np.array_equal(a, b) and np.array_equal(a, c)


# ---------------------------------------------------------------------------
# Runner: known answers
# ---------------------------------------------------------------------------

class TestKnownAnswers:

    def test_degenerate_distributions_reproduce_the_plan(self):
        p = _load(TEST_CASE_1)
        dists = {a.name: ThreePoint(a.duration, a.duration, a.duration)
                 for a in p.forwardDict if a.name not in ("START", "END")}
        r = run_monte_carlo(p, dists, n_samples=20, seed=1)
        assert r.n_incomplete == 0
        assert np.all(r.finish_hours == pytest.approx(r.planned_duration))
        assert r.probability_of_finishing_by(r.planned_duration) == 1.0
        assert r.percentile(90) == pytest.approx(r.planned_duration)

    def test_serial_chain_finish_is_the_sum_of_durations(self):
        p = _chain([4.0, 3.0, 2.0])
        r = run_monte_carlo(p, {"T1": ThreePoint(2.0, 3.0, 9.0)}, n_samples=400, seed=5)
        assert r.planned_duration == pytest.approx(9.0)
        assert set(np.round(r.finish_hours, 9)) == {8.0, 9.0, 15.0}
        assert r.percentile(30) == pytest.approx(8.0)
        assert r.percentile(50) == pytest.approx(9.0)
        assert r.percentile(90) == pytest.approx(15.0)
        assert all(r.criticality[t] == 1.0 for t in ("T0", "T1", "T2"))

    def test_fork_join_criticality_is_the_branch_probability(self):
        # B is 6 h; A (planned 4 h) is longer than B only when it draws 8 h.
        p = _fork_join()
        r = run_monte_carlo(p, {"A": ThreePoint(2.0, 4.0, 8.0)}, n_samples=4000, seed=11)
        p_long = float(np.mean(r.finish_hours > 8.0 + 1e-9))
        assert p_long == pytest.approx(0.3, abs=0.03)
        assert r.criticality["A"] == pytest.approx(p_long)
        assert r.criticality["B"] == pytest.approx(1.0 - p_long)
        assert r.criticality["C"] == 1.0
        assert "START" not in r.criticality and "END" not in r.criticality

    def test_resource_contention_lengthens_the_finish(self):
        p = _load(EXAMPLE_10)
        r = run_monte_carlo(p, _spread(p), n_samples=50, seed=2)
        assert r.planned_duration >= r.planned_cpm_duration
        assert r.n_completed == 50
        assert r.percentile(50) >= r.planned_cpm_duration


# ---------------------------------------------------------------------------
# Runner: contract
# ---------------------------------------------------------------------------

class TestRunnerContract:

    @pytest.mark.parametrize("path", [TEST_CASE_1, EXAMPLE_10, NPP_OUTAGE])
    def test_planned_finish_equals_a_plain_scheduler_run(self, path):
        p = _load(path)
        plain = p.calculateScheduleWithResources("max_use_res_ranked")["scheduled_duration"]
        r = run_monte_carlo(p, _spread(p), n_samples=3, seed=1)
        assert r.planned_duration == pytest.approx(plain)

    def test_state_is_restored(self):
        p = _load(EXAMPLE_10)
        before = _durations(p)
        run_monte_carlo(p, _spread(p), n_samples=10, seed=1)
        assert _durations(p) == before
        assert p.priorities is None
        assert p._extended_metrics_stale is False
        p.calculateScheduleWithResources("max_use_res_ranked")
        assert_valid_schedule(p)

    def test_external_priorities_are_kept_and_restored(self):
        p = _fork_join()
        prio = {"START": 1.0, "A": 0.2, "B": 0.9, "C": 0.5, "END": 0.0}
        p.set_priorities(prio)
        run_monte_carlo(p, {"A": ThreePoint(2, 4, 8)}, n_samples=5, seed=1)
        assert p.priorities == prio

    def test_state_is_restored_when_the_rule_is_rejected(self):
        p = _load(EXAMPLE_10)
        before = _durations(p)
        with pytest.raises(ValueError, match="per_sample"):
            run_monte_carlo(p, _spread(p), n_samples=5, seed=1, priority_rule="wcs")
        assert _durations(p) == before
        assert p.priorities is None

    def test_same_seed_reproduces(self):
        p = _load(EXAMPLE_10)
        a = run_monte_carlo(p, _spread(p), n_samples=30, seed=42)
        b = run_monte_carlo(p, _spread(p), n_samples=30, seed=42)
        assert np.array_equal(a.finish_hours, b.finish_hours)
        assert a.criticality == b.criticality

    def test_generated_seed_is_reported_and_reproduces(self):
        p = _chain([4.0, 3.0])
        dists = {"T0": LogNormal(4.0, 0.3)}
        a = run_monte_carlo(p, dists, n_samples=20)
        b = run_monte_carlo(p, dists, n_samples=20, seed=a.seed)
        assert np.array_equal(a.finish_hours, b.finish_hours)

    def test_different_seeds_differ(self):
        p = _chain([4.0, 3.0])
        dists = {"T0": LogNormal(4.0, 0.3)}
        a = run_monte_carlo(p, dists, n_samples=20, seed=1)
        b = run_monte_carlo(p, dists, n_samples=20, seed=2)
        assert not np.array_equal(a.finish_hours, b.finish_hours)

    def test_common_random_numbers_across_activities(self):
        # Adding a (degenerate) distribution for T1 must not change T0's draws.
        p = _chain([4.0, 3.0])
        a = run_monte_carlo(p, {"T0": LogNormal(4.0, 0.3)}, n_samples=50, seed=9)
        b = run_monte_carlo(p, {"T0": LogNormal(4.0, 0.3), "T1": ThreePoint(3, 3, 3)},
                            n_samples=50, seed=9)
        assert np.allclose(a.finish_hours, b.finish_hours)

    def test_accepts_json_distributions(self):
        p = _chain([4.0, 3.0])
        a = run_monte_carlo(p, {"T0": ThreePoint(2, 4, 8)}, n_samples=30, seed=3)
        b = run_monte_carlo(p, {"T0": {"type": "three_point", "low": 2, "mid": 4, "high": 8}},
                            n_samples=30, seed=3)
        assert np.array_equal(a.finish_hours, b.finish_hours)
        assert b.distributions["T0"]["type"] == "three_point"

    def test_parallel_equals_serial(self):
        p = _load(EXAMPLE_10)
        a = run_monte_carlo(p, _spread(p), n_samples=24, seed=4)
        b = run_monte_carlo(p, _spread(p), n_samples=24, seed=4, n_workers=2)
        assert np.array_equal(a.finish_hours, b.finish_hours)
        assert a.criticality == b.criticality
        assert _durations(p) == {x.name: x.duration for x in p.forwardDict}

    @pytest.mark.parametrize("kwargs", [
        {"sgs": "max_use_res_shuffled"},
        {"sgs": "max_use_res_shuffled", "priority_policy": "per_sample"},
        {"priority_rule": "random", "priority_policy": "per_sample"},
    ])
    def test_randomized_strategies_are_reproducible(self, kwargs):
        # The scheduler's own randomness (shuffled dispatch, the 'random' rule) is
        # seeded per sample: the same seed gives the same result on the same plan,
        # in one process or several, and the caller's random state is untouched.
        p = _load(EXAMPLE_10)
        random.seed(123)
        expected_next = random.random()
        random.seed(123)
        a = run_monte_carlo(p, _spread(p), n_samples=16, seed=4, **kwargs)
        assert random.random() == expected_next
        b = run_monte_carlo(p, _spread(p), n_samples=16, seed=4, **kwargs)
        c = run_monte_carlo(p, _spread(p), n_samples=16, seed=4, n_workers=3, **kwargs)
        for other in (b, c):
            assert np.array_equal(a.finish_hours, other.finish_hours)
            assert a.criticality == other.criticality
            assert a.planned_duration == other.planned_duration

    def test_the_scheduler_randomness_matters_here(self):
        # Guards the test above: with these settings the scheduler's random draws
        # do change the result, so seeding them is what makes the runs agree.
        p = _load(EXAMPLE_10)
        kwargs = {"priority_rule": "random", "priority_policy": "per_sample"}
        draws = _spread(p)
        a = run_monte_carlo(p, draws, n_samples=16, seed=4, **kwargs)
        monte_carlo_seed = monte_carlo._scheduler_seed
        try:
            monte_carlo._scheduler_seed = lambda seed, sample: monte_carlo_seed(seed + 1, sample)
            b = run_monte_carlo(p, draws, n_samples=16, seed=4, **kwargs)
        finally:
            monte_carlo._scheduler_seed = monte_carlo_seed
        assert not np.array_equal(a.finish_hours, b.finish_hours)

    def test_an_incomplete_plan_is_not_reported_as_a_finish(self, caplog):
        # One activity needs more crew than the plan ever has: the planned schedule
        # cannot complete, so it has no finish to compare the samples against.
        data = json.load(open(EXAMPLE_10))
        task = next(t for t in data["tasks"] if t.get("required_resources"))
        task["required_resources"][0]["crew_count"] = 999
        p = Pert(outage_data=OutageData.from_dict(data))
        p.generateInfo()
        with caplog.at_level("WARNING", logger="CPM.monte_carlo"):
            r = run_monte_carlo(p, _spread(p), n_samples=8, seed=1)
        assert r.planned_complete is False
        assert r.planned_duration == math.inf
        d = r.to_dict()
        assert d["planned_complete"] is False
        assert d["planned_duration_hours"] is None
        assert d["probability_of_meeting_plan"] is None
        json.dumps(d)
        assert "planned schedule itself completes only" in caplog.text

    def test_a_complete_plan_is_flagged_complete(self):
        p = _load(EXAMPLE_10)
        r = run_monte_carlo(p, _spread(p), n_samples=4, seed=1)
        assert r.planned_complete is True and math.isfinite(r.planned_duration)
        assert r.to_dict()["planned_complete"] is True

    @pytest.mark.parametrize("kwargs,exc", [
        ({"n_samples": 0}, ValueError),
        ({"n_samples": 2.5}, ValueError),
        ({"seed": -1}, ValueError),
        ({"priority_policy": "oracle"}, ValueError),
        ({"priority_rule": "no_such_rule"}, ValueError),
        ({"n_workers": 0}, ValueError),
        ({"n_workers": "all"}, ValueError),
        ({"n_workers": 1.5}, ValueError),
    ])
    def test_rejects_bad_arguments(self, kwargs, exc):
        p = _chain([4.0, 3.0])
        with pytest.raises(exc):
            run_monte_carlo(p, {"T0": ThreePoint(2, 4, 8)}, **kwargs)

    def test_rejects_unknown_activity_and_empty_input(self):
        p = _chain([4.0, 3.0])
        with pytest.raises(KeyError):
            run_monte_carlo(p, {"NOPE": ThreePoint(2, 4, 8)})
        with pytest.raises(ValueError):
            run_monte_carlo(p, {})
        with pytest.raises(ValueError, match="T0"):
            run_monte_carlo(p, {"T0": {"type": "three_point", "low": 5, "mid": 4, "high": 8}})

    def test_requires_start_time(self):
        p = _chain([4.0, 3.0])
        p.startTime = None
        with pytest.raises(ValueError):
            run_monte_carlo(p, {"T0": ThreePoint(2, 4, 8)})


# ---------------------------------------------------------------------------
# Parallel runs
# ---------------------------------------------------------------------------

class _FailingPool:
    """Stands in for ProcessPoolExecutor when worker processes cannot start."""

    def __init__(self, *args, **kwargs):
        raise self.error

    error: Exception = OSError("no processes")


class _PoolWhoseSampleFails:
    """Stands in for ProcessPoolExecutor: the workers start, a sample raises."""

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def map(self, *args):
        raise RuntimeError("a sample failed in the worker")


class TestParallel:
    def test_auto_stays_serial_for_quick_runs(self):
        assert auto_workers(1000, 0.001, cpu_count=12) == 1
        just_under = (AUTO_PARALLEL_MIN_SECONDS - 0.1) / 100
        assert auto_workers(100, just_under, cpu_count=12) == 1

    def test_auto_uses_the_cores_for_long_runs(self):
        assert auto_workers(1000, 0.3, cpu_count=12) == 12
        assert auto_workers(1000, 0.3, cpu_count=1) == 1

    def test_auto_keeps_a_minimum_of_samples_per_worker(self):
        n = 5 * AUTO_MIN_SAMPLES_PER_WORKER
        assert auto_workers(n, 10.0, cpu_count=12) == 5

    def test_auto_gives_the_serial_answer(self, monkeypatch):
        p = _load(EXAMPLE_10)
        a = run_monte_carlo(p, _spread(p), n_samples=24, seed=4)
        # Force 'auto' to choose workers on this small plan.
        monkeypatch.setattr(monte_carlo, "AUTO_PARALLEL_MIN_SECONDS", 0.0)
        b = run_monte_carlo(p, _spread(p), n_samples=24, seed=4, n_workers="auto")
        assert b.n_workers > 1 or (os.cpu_count() or 1) < 2
        assert np.array_equal(a.finish_hours, b.finish_hours)
        assert a.criticality == b.criticality
        assert b.to_dict()["n_workers"] == b.n_workers

    def test_quick_auto_run_reports_one_worker(self):
        p = _chain([4.0, 3.0])
        r = run_monte_carlo(p, {"T0": ThreePoint(2, 4, 8)}, n_samples=20, seed=1,
                            n_workers="auto")
        assert r.n_workers == 1
        assert r.to_dict()["n_workers"] == 1

    def test_workers_capped_at_the_sample_count(self):
        p = _load(EXAMPLE_10)
        r = run_monte_carlo(p, _spread(p), n_samples=3, seed=2, n_workers=8)
        assert r.n_workers == 3

    @pytest.mark.parametrize("error", [OSError("no processes"), BrokenProcessPool("worker died")])
    def test_falls_back_to_one_process(self, monkeypatch, caplog, error):
        p = _load(EXAMPLE_10)
        a = run_monte_carlo(p, _spread(p), n_samples=12, seed=5)
        monkeypatch.setattr(_FailingPool, "error", error)
        monkeypatch.setattr(monte_carlo, "ProcessPoolExecutor", _FailingPool)
        with caplog.at_level("WARNING", logger=monte_carlo.logger.name):
            b = run_monte_carlo(p, _spread(p), n_samples=12, seed=5, n_workers=4)
        assert b.n_workers == 1
        assert np.array_equal(a.finish_hours, b.finish_hours)
        assert "__main__" in caplog.text
        assert _durations(p) == {x.name: x.duration for x in p.forwardDict}

    @pytest.mark.parametrize("error", [OSError("no processes"), BrokenProcessPool("worker died")])
    def test_a_starting_worker_does_not_fall_back(self, monkeypatch, error):
        # A worker importing an unguarded script must fail fast rather than
        # run every sample itself.
        p = _load(EXAMPLE_10)
        monkeypatch.setattr(_FailingPool, "error", error)
        monkeypatch.setattr(monte_carlo, "ProcessPoolExecutor", _FailingPool)
        monkeypatch.setattr(monte_carlo, "_starting_worker", lambda: True)
        with pytest.raises(type(error)):
            run_monte_carlo(p, _spread(p), n_samples=12, seed=5, n_workers=4)

    def test_an_error_in_a_sample_is_not_a_start_failure(self, monkeypatch, caplog):
        p = _load(EXAMPLE_10)
        before = _durations(p)
        monkeypatch.setattr(monte_carlo, "ProcessPoolExecutor", _PoolWhoseSampleFails)
        with caplog.at_level("WARNING", logger=monte_carlo.logger.name):
            with pytest.raises(RuntimeError, match="a sample failed"):
                run_monte_carlo(p, _spread(p), n_samples=12, seed=5, n_workers=4)
        assert "__main__" not in caplog.text                 # no "could not start" advice
        assert _durations(p) == before                        # and the plan is restored

    def test_each_worker_gets_only_its_draws(self, monkeypatch):
        seen = []
        real = monte_carlo._run_samples

        def spy(pert, ids, draws, columns, *rest):
            seen.append((draws.shape[1], len(columns)))
            return real(pert, ids, draws, columns, *rest)

        class _InProcessPool(_PoolWhoseSampleFails):
            def map(self, fn, *iterables):
                return [spy(pickle.loads(args[0]), *args[1:]) for args in zip(*iterables)]

        import pickle
        p = _load(EXAMPLE_10)
        serial = run_monte_carlo(p, _spread(p), n_samples=10, seed=4)
        monkeypatch.setattr(monte_carlo, "ProcessPoolExecutor", _InProcessPool)
        par = run_monte_carlo(p, _spread(p), n_samples=10, seed=4, n_workers=3)
        assert seen == [(4, 4), (3, 3), (3, 3)]
        assert np.array_equal(serial.finish_hours, par.finish_hours)


# ---------------------------------------------------------------------------
# Priority policies
# ---------------------------------------------------------------------------

class TestPriorityPolicy:

    def test_static_rule_runs_under_both_policies(self):
        p = _load(EXAMPLE_10)
        for policy in ("baseline", "per_sample"):
            r = run_monte_carlo(p, _spread(p), n_samples=10, seed=1, priority_rule="lf",
                                priority_policy=policy)
            assert r.n_completed == 10
            assert r.priority_rule == "lf" and r.priority_policy == policy

    def test_dynamic_rule_needs_per_sample(self):
        p = _load(EXAMPLE_10)
        with pytest.raises(ValueError, match="per_sample"):
            run_monte_carlo(p, _spread(p), n_samples=5, seed=1, priority_rule="wcs")
        r = run_monte_carlo(p, _spread(p), n_samples=5, seed=1, priority_rule="wcs",
                            priority_policy="per_sample")
        assert r.n_completed == 5

    def test_policies_can_differ_on_a_contended_network(self):
        p = _synthetic_outage(400)
        dists = _spread(p)
        a = run_monte_carlo(p, dists, n_samples=8, seed=3, priority_policy="baseline")
        b = run_monte_carlo(p, dists, n_samples=8, seed=3, priority_policy="per_sample")
        assert a.planned_duration == pytest.approx(b.planned_duration)
        assert not np.array_equal(a.finish_hours, b.finish_hours)


class TestPlanOfRecord:
    """The baseline policy dispatches every sample in the plan's schedule order."""

    def test_plan_order_priorities(self):
        prio = plan_order_priorities({"A": 0.0, "B": 5.0, "C": 5.0, "D": None},
                                     {"B": 0.2, "C": 0.9}, {"X": 5.0})
        # Same start: the rule's value breaks the tie; a joined activity comes
        # after the planned ones starting at its ready hour; never-started last.
        assert sorted(prio, key=prio.get, reverse=True) == ["A", "C", "B", "X", "D"]
        assert len(set(prio.values())) == len(prio)
        assert all(0.0 < v <= 1.0 for v in prio.values())
        assert plan_order_priorities({}) == {}

    @pytest.mark.parametrize("rule", ["", "lf", "np"])
    def test_planned_duration_is_the_rules_schedule(self, rule):
        p = _load(NPP_OUTAGE)
        ref = p.clone_for_analysis()
        ref.generateInfo()
        expected = ref.calculateScheduleWithResources(priority_rule=rule)["scheduled_duration"]
        r = run_monte_carlo(p, _spread(p, 1.0, 1.2), n_samples=4, seed=2, priority_rule=rule)
        assert r.planned_duration == pytest.approx(expected)

    @pytest.mark.parametrize("plan,rule", [(EXAMPLE_10, "grpw"), (NPP_OUTAGE, "grpw"),
                                           (NPP_OUTAGE, "lf"), (NPP_OUTAGE, "")])
    def test_plan_of_record_is_a_plain_run_with_the_rule(self, plan, rule):
        # The order comes from scheduling with the rule itself, not with its
        # values frozen (which gives a different schedule for some rules).
        p = _load(plan)
        ref = p.clone_for_analysis()
        ref.generateInfo()
        ref.calculateScheduleWithResources(priority_rule=rule)
        plain = schedule_start_hours(ref)
        p.generateInfo()
        order = monte_carlo._plan_of_record(p, rule, "max_use_res_ranked")
        p.priorities = order
        p.calculateScheduleWithResources(priority_rule="")
        assert schedule_start_hours(p) == plain

    def test_planned_schedule_replays_exactly(self):
        p = _load(NPP_OUTAGE)
        p.priorities = _baseline_priorities(p, "")
        p.calculateScheduleWithResources(priority_rule="")
        starts = schedule_start_hours(p)
        p.priorities = plan_order_priorities(starts, p.priorities)
        p.calculateScheduleWithResources(priority_rule="")
        assert schedule_start_hours(p) == starts

    @pytest.mark.parametrize("rule", ["", "lf"])
    def test_longer_durations_never_finish_before_the_plan(self, rule):
        # Regression: with the default rule's tied values frozen, some samples
        # in which every activity ran longer finished up to 71 h before the plan,
        # because the sample was scheduled to a different sequence.
        p = _load(NPP_OUTAGE)
        r = run_monte_carlo(p, _spread(p, 1.0, 1.3), n_samples=60, seed=3, priority_rule=rule)
        done = r.finish_hours[np.isfinite(r.finish_hours)]
        assert len(done) > 0
        assert done.min() >= r.planned_duration - 1e-6

    def test_caller_priorities_are_used_as_given(self):
        p = _load(EXAMPLE_10)
        names = [a.name for a in p.forwardDict]
        given = {n: 1.0 - i / len(names) for i, n in enumerate(names)}
        p.priorities = dict(given)
        ref = p.clone_for_analysis()
        expected = ref.calculateScheduleWithResources(priority_rule="")["scheduled_duration"]
        r = run_monte_carlo(p, _spread(p), n_samples=4, seed=1)
        assert r.planned_duration == pytest.approx(expected)
        assert p.priorities == given


# ---------------------------------------------------------------------------
# Incomplete samples
# ---------------------------------------------------------------------------

class TestIncompleteSamples:

    def test_missed_time_window_counts_as_not_finished(self):
        # B must finish by h=10; it does when A takes 4 h, not when A takes 8 h.
        start, a, b, end = (Activity("START", 0.0), Activity("A", 4.0), Activity("B", 4.0),
                            Activity("END", 0.0))
        b.window_latest_finish_hours = 10.0
        p = _schedulable({start: [a], a: [b], b: [end], end: []})
        r = run_monte_carlo(p, {"A": ThreePoint(3.0, 4.0, 8.0)}, n_samples=1000, seed=6)
        missed = r.window_missed.get("B", 0)
        assert missed == r.n_incomplete
        assert missed / 1000 == pytest.approx(0.3, abs=0.04)
        assert np.isinf(r.finish_hours).sum() == missed
        assert r.probability_of_finishing_by(1e9) == pytest.approx(1 - missed / 1000)
        assert math.isinf(r.percentile(90))
        assert math.isfinite(r.percentile(50))

    def test_exhausted_dose_budget_names_the_blocked_activity(self):
        # In the demo outage, long early tasks use up the RCT dose budget and
        # T07 (4 RCTs x 3 mrem/h x 36 h) can no longer start.
        p = _load(NPP_OUTAGE)
        r = run_monte_carlo(p, _spread(p), n_samples=200, seed=7)
        assert r.n_incomplete > 0
        assert r.blocked.get("T07") == r.n_incomplete
        assert r.window_missed == {}
        assert r.n_completed == 200 - r.n_incomplete
        assert r.probability_of_finishing_by(1e9) == pytest.approx(r.n_completed / 200)
        summary = r.to_dict()
        json.dumps(summary)
        assert summary["percentiles"][-1]["hours"] is None


# ---------------------------------------------------------------------------
# MonteCarloResult statistics
# ---------------------------------------------------------------------------

def _result(finishes, planned=10.0):
    return MonteCarloResult(
        n_samples=len(finishes), seed=0, sgs="max_use_res_ranked", priority_rule="",
        priority_policy="baseline", start_time=_START, planned_duration=planned,
        planned_cpm_duration=planned, finish_hours=np.asarray(finishes, dtype=float),
        criticality={"A": 1.0}, n_incomplete=int(np.isinf(finishes).sum()), distributions={})


class TestResult:

    def test_percentiles_use_the_inverted_cdf(self):
        r = _result([float(h) for h in range(1, 11)])
        assert r.percentiles() == {50: 5.0, 80: 8.0, 90: 9.0}
        assert r.percentile(0) == 1.0 and r.percentile(100) == 10.0
        assert r.percentile(81) == 9.0

    def test_probability_of_finishing_by(self):
        r = _result([8.0, 10.0, 12.0, 14.0])
        assert r.probability_of_finishing_by(10.0) == 0.5
        assert r.probability_of_finishing_by(7.9) == 0.0

    def test_incomplete_samples_reach_the_tail(self):
        r = _result([8.0, 9.0, 10.0, math.inf])
        assert r.n_completed == 3
        assert r.percentile(75) == 10.0
        assert math.isinf(r.percentile(80))
        assert r.probability_of_finishing_by(1e9) == 0.75

    def test_finish_datetime_and_json(self):
        r = _result([24.0, 48.0])
        assert r.finish_datetime(24.0) == datetime(2027, 3, 2)
        d = r.to_dict()
        json.dumps(d)
        assert d["probability_of_meeting_plan"] == 0.0
        assert d["percentiles"][0] == {"p": 50, "hours": 24.0, "finish": "2027-03-02T00:00:00"}

    def test_rejects_bad_percentile(self):
        with pytest.raises(ValueError):
            _result([1.0]).percentile(101)

    def test_most_critical_orders_by_index_then_name(self):
        r = _result([1.0])
        r.criticality = {"B": 0.5, "A": 0.5, "C": 0.9}
        assert r.most_critical(2) == [("C", 0.9), ("A", 0.5)]


# ---------------------------------------------------------------------------
# Pert: deferred extended priority metrics
# ---------------------------------------------------------------------------

class TestDeferredExtendedMetrics:

    def test_deferred_metrics_are_recomputed_before_a_rule_reads_them(self):
        lazy = _load(EXAMPLE_10)
        eager = _load(EXAMPLE_10)
        new = {a.name: 2.0 * a.duration for a in lazy.forwardDict}
        lazy.set_durations(new, extended_metrics=False)
        eager.set_durations(new)
        assert lazy._extended_metrics_stale is True

        rank = lambda p: [a.name for a, _, _ in p.priority_calculation(list(p.forwardDict), "lrpw")]
        assert rank(lazy) == rank(eager)
        assert lazy._extended_metrics_stale is False
        for a_lazy, a_eager in zip(lazy.forwardDict, eager.forwardDict):
            assert lazy.infoDict[a_lazy]["rpw"] == pytest.approx(eager.infoDict[a_eager]["rpw"])

    def test_core_cpm_values_are_still_recomputed(self):
        p = _chain([4.0, 3.0])
        p.set_durations({"T0": 10.0}, extended_metrics=False)
        assert p.getProjectDuration() == pytest.approx(13.0)

    def test_clone_carries_the_stale_flag(self):
        p = _load(EXAMPLE_10)
        p.set_durations({a.name: a.duration for a in p.forwardDict}, extended_metrics=False)
        assert p.clone_for_analysis()._extended_metrics_stale is True

    def test_default_keeps_eager_behaviour(self):
        p = _load(EXAMPLE_10)
        p.set_durations({a.name: a.duration for a in p.forwardDict})
        assert p._extended_metrics_stale is False


# ---------------------------------------------------------------------------
# Same answer as the RAVEN workflow
# ---------------------------------------------------------------------------

def _same_draws(dists, n_samples, seed):
    """The duration samples run_monte_carlo draws: {task_id: array of n_samples}."""
    return {tid: np.maximum(dists[tid].sample(monte_carlo._task_stream(seed, tid), n_samples), 0.0)
            for tid in sorted(dists)}


def _raven_style_loop(path, draws, n_samples, sgs, priority_rule=""):
    """
    What one RAVEN realization of ``BaseCPMmodel.run()`` does, per sample, on a
    fresh plan: ``set_durations`` with the sampled values, then schedule.
    """
    p = _load(path)
    finishes = []
    for k in range(n_samples):
        p.set_durations({tid: float(v[k]) for tid, v in draws.items()})
        res = p.calculateScheduleWithResources(sgs, priority_rule=priority_rule)
        finishes.append(float(res["scheduled_duration"])
                        if res["n_completed"] == res["n_activities"] else math.inf)
    return np.array(finishes)


class TestMatchesRavenWorkflow:
    """
    ``priority_policy='per_sample'`` is the RAVEN workflow's policy: each
    sample re-ranks the activities from its own durations.  On the same draws
    it must give the same finish, sample by sample, as the loop that
    ``BaseCPMmodel.run()`` performs.
    """

    @pytest.mark.parametrize("path,sgs,rule", [
        (NPP_OUTAGE, "max_use_res_ranked", ""),
        (EXAMPLE_10, "max_use_res_ranked", ""),
        (EXAMPLE_10, "first", "lf"),
    ])
    def test_per_sample_equals_the_raven_loop(self, path, sgs, rule):
        n, seed = 12, 7
        p = _load(path)
        dists = _spread(p)
        r = run_monte_carlo(p, dists, n_samples=n, seed=seed, sgs=sgs, priority_rule=rule,
                            priority_policy="per_sample")
        expected = _raven_style_loop(path, _same_draws(dists, n, seed), n, sgs, rule)
        assert np.array_equal(r.finish_hours, expected)

    def test_per_sample_equals_base_cpm_model_run(self):
        """The same check through the real ``BaseCPMmodel.run()`` (needs RAVEN)."""
        pytest.importorskip("ravenframework")
        from CPM.BaseCPMmodel import BaseCPMmodel

        n, seed = 8, 11
        p = _load(NPP_OUTAGE)
        dists = _spread(p)
        r = run_monte_carlo(p, dists, n_samples=n, seed=seed, priority_policy="per_sample")
        draws = _same_draws(dists, n, seed)

        m = BaseCPMmodel.__new__(BaseCPMmodel)   # bypass the RAVEN base __init__
        m.pert = _load(NPP_OUTAGE)
        m.mapping = {f"d_{tid}": (tid, "duration") for tid in draws}
        m.sgs = "max_use_res_ranked"
        m.CPtime = "cp_time"
        m.scheduled_time = "scheduled_time"

        class _Container:
            pass

        for k in range(n):
            c = _Container()
            m.run(c, {f"d_{tid}": np.array([v[k]]) for tid, v in draws.items()})
            assert float(c.__dict__["scheduled_time"]) == r.finish_hours[k]


# ---------------------------------------------------------------------------
# Timing check
# ---------------------------------------------------------------------------

@pytest.mark.slow
def test_timing_on_a_2000_activity_outage():
    """
    Smoke-level timing check on a synthetic outage of
    2,000 activities and four crews.  The bound is generous (CI machines
    vary); the measured time per sample is printed for the record.
    """
    p = _synthetic_outage(2000)
    n = 5
    t0 = time.perf_counter()
    r = run_monte_carlo(p, _spread(p), n_samples=n, seed=1)
    per_sample = (time.perf_counter() - t0) / n
    print(f"\n2,000 activities: {per_sample:.2f} s per sample "
          f"(planned {r.planned_duration:.0f} h, P50 {r.percentile(50):.0f} h)")
    assert r.n_completed == n
    assert r.planned_duration > r.planned_cpm_duration  # crews are binding
    assert per_sample < 10.0
