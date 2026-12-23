"""
Unit tests for the replan stability options:
``Pert.replan(freeze_hours=..., pinned=..., sequence=...)``, the ``changes``
report, and ``Pert.compare_replans``.

Coverage:
- Defaults: no freeze and no pins keeps the old behaviour (nothing kept, a
  no-change replan moves nothing on the demo outage)
- Frozen next shift: every activity planned in the window keeps its start, no
  other activity (including a new one) starts in the window, schedules stay
  feasible on every example plan
- A frozen activity is not kept when it now follows a new activity, when an
  in-progress predecessor overran, or when its crews are cut; the rest stays
  feasible and the reason is reported
- Pins: the pinned activity and the not-yet-started work leading to it keep
  their starts; an already-started pin is ignored; unknown pins are rejected
- Release times are cleared after the replan, also when it fails
- Change report: moved starts, finish before/after
- Plan-of-record order (default): a no-change replan gives the plan back on
  every example, for several rules and the priority-ordered strategies;
  external priorities are restored; 'reoptimize' keeps the old re-ranking;
  when the old order would miss a window, the replan falls back to
  re-optimizing and says why; no trial run when nothing can be dropped
- compare_replans: the plan is left unchanged, default alternatives, settings
  reproduce the row when applied with replan, input checks
"""
import copy
import glob
import json
import os
import re
from datetime import datetime, timedelta

import networkx as nx
import pytest

from conftest import REPO_ROOT, SCHEMA_PATH
from CPM.activity import Activity
from CPM.pert import Pert

NPP = str(REPO_ROOT / "doc" / "demos" / "rcpsp" / "outage_demo" / "npp_outage.json")
EXAMPLES = sorted(glob.glob(str(REPO_ROOT / "doc" / "demos" / "rcpsp" / "examples" / "*.json")))
TOL = 1e-6


def _planned(path=NPP):
    p = Pert.from_json_file(path, schema_path=SCHEMA_PATH)
    p.generateInfo()
    p.calculateScheduleWithResources("max_use_res_ranked")
    return p


def _hours(p, t):
    return None if t is None else (t - p.startTime).total_seconds() / 3600.0


def _starts(p):
    return {a.name: _hours(p, a.returnAbsTimes()[0]) for a in p.forwardDict}


def _job(name="EMERG", hours=16.0, mechanics=4, successors=("END",)):
    a = Activity(name, hours, required_resources=[{"skill_type": "MECHANIC",
                                                   "crew_count": mechanics}])
    a.childs = list(successors)
    return a


def _capacity_errors_after(p, hours):
    """Crew / equipment / location errors the validator reports at or after ``hours``."""
    cut = p.startTime + timedelta(hours=hours)
    out = []
    for v in p.validate_schedule().violations:
        if v.severity != "error" or v.type not in ("crew", "equipment", "location"):
            continue
        m = re.search(r"at (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)", v.detail)
        if m is None or datetime.fromisoformat(m.group(1)) >= cut:
            out.append(str(v))
    return out


# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------

class TestDefaults:

    def test_no_change_replan_keeps_the_plan(self):
        p = _planned()
        before = _starts(p)
        r = p.replan(80.0)
        c = r["changes"]
        assert c["freeze_hours"] == 0.0 and c["kept"] == [] and c["not_kept"] == []
        assert c["n_moved"] == 0 and c["moved"] == []
        assert c["finish_before_hours"] == pytest.approx(319.0)
        assert c["finish_after_hours"] == pytest.approx(r["scheduled_duration"])
        assert _starts(p) == pytest.approx(before)

    def test_moved_lists_the_shifted_starts(self):
        p = _planned()
        before = _starts(p)
        r = p.replan(40.0, new_activities=[_job()], predecessor_wiring={"EMERG": ["T01"]})
        after = _starts(p)
        moved = {m["task_id"]: m for m in r["changes"]["moved"]}
        assert moved and r["changes"]["n_moved"] == len(moved)
        for name, m in moved.items():
            assert m["old_start_hours"] == pytest.approx(before[name])
            assert m["new_start_hours"] == pytest.approx(after[name])
            assert m["shift_hours"] == pytest.approx(after[name] - before[name])
        unmoved = [n for n, h in before.items()
                   if h is not None and h >= 40.0 and n not in moved and n not in ("START", "END")]
        assert all(after[n] == pytest.approx(before[n], abs=1e-3) for n in unmoved)
        assert "EMERG" not in moved   # new work has no old start

    def test_input_checks(self):
        p = _planned()
        with pytest.raises(KeyError, match="NOPE"):
            p.replan(40.0, pinned=["NOPE"])
        with pytest.raises(ValueError, match="freeze_hours"):
            p.replan(40.0, freeze_hours=-1.0)


# ---------------------------------------------------------------------------
# Frozen next shift
# ---------------------------------------------------------------------------

class TestFrozenNextShift:

    @pytest.mark.parametrize("freeze", [12.0, 24.0])
    def test_window_runs_as_planned(self, freeze):
        now = 40.0
        p = _planned()
        before = _starts(p)
        r = p.replan(now, new_activities=[_job()], predecessor_wiring={"EMERG": ["T01"]},
                     freeze_hours=freeze)
        after = _starts(p)
        in_window = {n for n, h in before.items() if h is not None and now < h < now + freeze}
        kept = {k["task_id"] for k in r["changes"]["kept"]}
        assert kept == in_window and kept
        for k in r["changes"]["kept"]:
            assert k["reason"] == "next_shift"
            assert after[k["task_id"]] == pytest.approx(before[k["task_id"]], abs=TOL)
            assert k["start_hours"] == pytest.approx(before[k["task_id"]], abs=TOL)
        for name, h in after.items():
            if name in kept or before.get(name) is not None and before[name] <= now:
                continue
            assert h >= now + freeze - TOL, name    # nothing else starts in the window
        assert after["EMERG"] >= now + freeze - TOL
        assert r["n_completed"] == r["n_activities"]
        assert p.validate_schedule().is_feasible

    def test_new_work_waits_for_the_window_to_end(self):
        """A job that needs no crew could start at once; a frozen shift holds it back."""
        starts = {}
        for freeze in (0.0, 12.0):
            p = _planned()
            job = Activity("EMERG", 6.0)
            job.childs = ["END"]
            p.replan(40.0, new_activities=[job], predecessor_wiring={"EMERG": ["T01"]},
                     freeze_hours=freeze)
            starts[freeze] = _hours(p, p.task_to_activity["EMERG"].returnAbsTimes()[0])
        assert starts[0.0] == pytest.approx(40.0)
        assert starts[12.0] == pytest.approx(52.0)

    def test_freezing_keeps_more_of_the_near_term_plan(self):
        moved = {}
        for freeze in (0.0, 24.0):
            p = _planned()
            r = p.replan(40.0, new_activities=[_job()], predecessor_wiring={"EMERG": ["T01"]},
                         freeze_hours=freeze)
            moved[freeze] = r["changes"]["n_moved"]
        assert moved[24.0] < moved[0.0]

    @pytest.mark.parametrize("path", EXAMPLES + [NPP], ids=os.path.basename)
    @pytest.mark.parametrize("frac", [0.25, 0.5])
    def test_feasible_on_every_example(self, path, frac):
        base = _planned(path)
        now = round(frac * max(h for h in [_hours(base, a.returnAbsTimes()[1])
                                           for a in base.forwardDict] if h is not None), 1)
        for freeze in (12.0, 24.0):
            p = copy.deepcopy(base)
            before = _starts(p)
            r = p.replan(now, freeze_hours=freeze)
            after = _starts(p)
            assert r["n_completed"] == r["n_activities"]
            assert p.validate_schedule().is_feasible
            kept = {k["task_id"] for k in r["changes"]["kept"]}
            # work planned to start exactly at `now` counts as started
            assert kept == {n for n, h in before.items()
                            if h is not None and now < h < now + freeze}
            for n in kept:
                assert after[n] == pytest.approx(before[n], abs=TOL)

    def test_not_kept_when_it_now_follows_a_new_activity(self):
        p = _planned()
        before = _starts(p)
        target = min((h, n) for n, h in before.items() if h is not None and 40.0 < h < 52.0)[1]
        r = p.replan(40.0, new_activities=[_job(successors=(target,))],
                     predecessor_wiring={"EMERG": ["T01"]}, freeze_hours=12.0)
        nk = {x["task_id"]: x for x in r["changes"]["not_kept"]}
        assert target in nk and "new activity EMERG" in nk[target]["why"]
        after = _starts(p)
        emerg_end = _hours(p, p.task_to_activity["EMERG"].returnAbsTimes()[1])
        assert after[target] >= emerg_end - TOL
        assert p.validate_schedule().is_feasible

    def test_not_kept_when_an_in_progress_predecessor_overruns(self):
        p = _planned()
        starts = _starts(p)
        # an activity running at t=40 with a successor planned in the next shift
        running = [a for a in p.forwardDict
                   if starts[a.name] is not None and starts[a.name] < 40.0
                   < _hours(p, a.returnAbsTimes()[1])]
        pair = next((a, s) for a in running for s in p.forwardDict[a]
                    if starts.get(s.name) is not None and 40.0 <= starts[s.name] < 64.0)
        pred, succ = pair
        r = p.replan(40.0, duration_overrides={pred.name: pred.duration + 30.0},
                     freeze_hours=24.0)
        nk = {x["task_id"]: x for x in r["changes"]["not_kept"]}
        assert succ.name in nk and f"predecessor {pred.name}" in nk[succ.name]["why"]
        assert _hours(p, succ.returnAbsTimes()[0]) >= _hours(p, pred.returnAbsTimes()[1]) - TOL
        assert p.validate_schedule().is_feasible

    def test_not_kept_when_crews_are_cut(self):
        p = _planned()
        r = p.replan(40.0, freeze_hours=24.0,
                     resource_updates=[{"skill_type": "MECHANIC", "from_hour": 40, "new_count": 4}])
        nk = r["changes"]["not_kept"]
        assert any("no longer available" in x["why"] for x in nk)
        assert r["changes"]["kept"]
        assert r["n_completed"] == r["n_activities"]
        assert _capacity_errors_after(p, 40.0) == []

    def test_release_times_are_cleared(self):
        p = _planned()
        p.replan(40.0, freeze_hours=12.0)
        assert p._release_hours == {}

    def test_release_times_are_cleared_when_the_replan_fails(self, monkeypatch):
        p = _planned()

        def boom(*args, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(p, "calculateScheduleWithResources_from", boom)
        with pytest.raises(RuntimeError, match="boom"):
            p.replan(40.0, freeze_hours=12.0)
        assert p._release_hours == {}


# ---------------------------------------------------------------------------
# Plan-of-record order
# ---------------------------------------------------------------------------

J301 = str(REPO_ROOT / "doc" / "demos" / "rcpsp" / "examples" / "j301_1.json")


def _planned_with(path, sgs="max_use_res_ranked", rule=""):
    p = Pert.from_json_file(path, schema_path=SCHEMA_PATH)
    p.generateInfo()
    p.calculateScheduleWithResources(sgs, priority_rule=rule)
    return p


def _finish(p):
    return max(_hours(p, a.returnAbsTimes()[1]) for a in p.forwardDict
               if a.returnAbsTimes()[1] is not None)


class TestPlanOfRecord:

    @pytest.mark.parametrize("path", EXAMPLES + [NPP], ids=os.path.basename)
    @pytest.mark.parametrize("sgs,rule", [("max_use_res_ranked", ""),
                                          ("max_use_res_ranked", "lf"),
                                          ("first", "")])
    def test_no_change_replan_gives_the_plan_back(self, path, sgs, rule):
        base = _planned_with(path, sgs, rule)
        before = _starts(base)
        for frac in (0.1, 0.25, 0.5, 0.75):
            p = copy.deepcopy(base)
            r = p.replan(round(frac * _finish(base), 1), sgs=sgs, priority_rule=rule)
            assert r["changes"]["n_moved"] == 0, frac
            assert r["changes"]["sequence"] == "plan_of_record"
            assert r["changes"]["sequence_note"] is None
            assert _starts(p) == pytest.approx(before, abs=1e-3)

    def test_reoptimize_keeps_the_old_re_ranking(self):
        """The re-ranking that a no-change replan used to do can move work."""
        base = _planned_with(J301)
        p = copy.deepcopy(base)
        r = p.replan(22.5, sequence="reoptimize")
        assert r["changes"]["sequence"] == "reoptimize"
        assert r["changes"]["n_moved"] > 0
        assert r["changes"]["finish_after_hours"] > r["changes"]["finish_before_hours"]
        p = copy.deepcopy(base)
        assert p.replan(22.5)["changes"]["n_moved"] == 0

    def test_external_priorities_are_restored(self, monkeypatch):
        p = _planned()
        mine = {a.name: float(i) for i, a in enumerate(p.forwardDict)}
        p.priorities = dict(mine)
        p.replan(40.0)
        assert p.priorities == mine
        p.priorities = None
        p.replan(60.0)
        assert p.priorities is None

        def boom(*args, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(p, "calculateScheduleWithResources_from", boom)
        p.priorities = dict(mine)
        with pytest.raises(RuntimeError):
            p.replan(80.0)
        assert p.priorities == mine

    def test_falls_back_when_the_old_order_would_miss_a_window(self):
        """With mechanics cut, keeping the old order lets T18 slip past T19's window."""
        cut = [{"skill_type": "MECHANIC", "from_hour": 40, "new_count": 4}]
        p = _planned()
        r = p.replan(40.0, resource_updates=cut)
        c = r["changes"]
        assert c["sequence_requested"] == "plan_of_record" and c["sequence"] == "reoptimize"
        assert "T19" in c["sequence_note"] and "re-optimized" in c["sequence_note"]
        assert r["n_completed"] == r["n_activities"] and not r.get("window_violations")
        strict = _planned()._replan_once(40.0, resource_updates=cut)   # no fallback
        assert strict["n_completed"] < strict["n_activities"]

    def test_no_trial_when_nothing_can_be_dropped(self, monkeypatch):
        p = _planned_with(J301)
        assert not p._replan_can_drop_work()
        assert _planned()._replan_can_drop_work()   # windows and dose budgets
        calls = []
        real = Pert._replan_once

        def counting(self, *args, **kwargs):
            calls.append(kwargs.get("sequence"))
            return real(self, *args, **kwargs)

        monkeypatch.setattr(Pert, "_replan_once", counting)
        p.replan(10.0)
        assert calls == ["plan_of_record"]

    def test_order_rule(self):
        """Ranked by planned start; ties by the given priorities; new work joins
        at its ready hour after the planned work of that hour; unstarted last."""
        from CPM.pert import plan_order_priorities
        pr = plan_order_priorities({"A": 5.0, "B": 2.0, "C": 5.0, "D": None},
                                   tie_break={"A": 1.0, "C": 9.0}, joined={"NEW": 5.0})
        assert sorted(pr, key=pr.get, reverse=True) == ["B", "C", "A", "NEW", "D"]
        assert len(set(pr.values())) == len(pr) and max(pr.values()) == 1.0

    def test_invalid_sequence(self):
        with pytest.raises(ValueError, match="sequence"):
            _planned().replan(40.0, sequence="best")


# ---------------------------------------------------------------------------
# Pins
# ---------------------------------------------------------------------------

def _ancestors(p, name, not_before):
    starts = _starts(p)
    seen, stack = set(), list(p.backwardDict[p.task_to_activity[name]])
    while stack:
        a = stack.pop()
        if a.name in seen or starts.get(a.name) is None or starts[a.name] < not_before:
            continue
        seen.add(a.name)
        stack.extend(p.backwardDict[a])
    return seen


class TestPins:

    def test_pinned_activity_and_its_lead_up_keep_their_starts(self):
        p = _planned()
        before = _starts(p)
        lead_up = _ancestors(p, "T12", 40.0)
        r = p.replan(40.0, new_activities=[_job()], predecessor_wiring={"EMERG": ["T01"]},
                     pinned=["T12"])
        after = _starts(p)
        kept = {k["task_id"]: k["reason"] for k in r["changes"]["kept"]}
        assert kept["T12"] == "pinned"
        assert set(kept) == lead_up | {"T12"}
        assert all(kept[n] == "leads to pinned T12" for n in lead_up)
        for n in kept:
            assert after[n] == pytest.approx(before[n], abs=TOL)
        assert p.validate_schedule().is_feasible

    def test_a_pin_does_not_hold_back_other_work(self):
        """Unlike the frozen window, a pin leaves other work free to start now."""
        pinned = _planned()
        rp = pinned.replan(40.0, new_activities=[_job()], predecessor_wiring={"EMERG": ["T01"]},
                           pinned=["T12"])
        free = _planned()
        free.replan(40.0, new_activities=[_job()], predecessor_wiring={"EMERG": ["T01"]})
        assert rp["n_completed"] == rp["n_activities"]
        assert _hours(pinned, pinned.task_to_activity["EMERG"].returnAbsTimes()[0]) == \
            pytest.approx(_hours(free, free.task_to_activity["EMERG"].returnAbsTimes()[0]))

    def test_pins_combine_with_the_frozen_window(self):
        p = _planned()
        r = p.replan(40.0, freeze_hours=12.0, pinned=["T12"])
        reasons = {k["reason"] for k in r["changes"]["kept"]}
        assert "next_shift" in reasons and "pinned" in reasons
        assert p.validate_schedule().is_feasible

    def test_already_started_pin_is_ignored(self):
        p = _planned()
        r = p.replan(40.0, pinned=["T01"])
        c = r["changes"]
        assert all(x["task_id"] != "T01" for x in c["kept"] + c["not_kept"])


# ---------------------------------------------------------------------------
# compare_replans
# ---------------------------------------------------------------------------

class TestCompareReplans:

    def _compare(self, p, **kw):
        return p.compare_replans(40.0, new_activities=[_job()],
                                 predecessor_wiring={"EMERG": ["T01"]}, **kw)

    def test_plan_and_inputs_are_left_unchanged(self):
        p = _planned()
        before = {a.name: a.returnAbsTimes() for a in p.forwardDict}
        job = _job()
        p.compare_replans(40.0, new_activities=[job], predecessor_wiring={"EMERG": ["T01"]})
        assert {a.name: a.returnAbsTimes() for a in p.forwardDict} == before
        assert "EMERG" not in p.task_to_activity
        assert job.returnAbsTimes() == (None, None)

    def test_default_alternatives(self):
        p = _planned()
        rows = self._compare(p)
        assert [r["name"] for r in rows] == ["next shift fixed", "next shift free",
                                             "next shift free, re-optimized"]
        assert rows[0]["settings"] == {"freeze_hours": 12.0, "pinned": [],
                                       "sequence": "plan_of_record"}
        assert rows[2]["settings"]["sequence"] == "reoptimize"
        rows = self._compare(p, pinned=["T12"])
        assert [r["name"] for r in rows] == ["next shift fixed", "next shift free",
                                             "next shift free, re-optimized",
                                             "next shift free, no pins"]
        assert rows[1]["settings"]["pinned"] == ["T12"] and rows[3]["settings"]["pinned"] == []

    def test_rows_match_a_replan_with_the_same_settings(self):
        base = _planned()
        rows = self._compare(base, pinned=["T12"], shift_hours=12.0)
        for row in rows:
            p = copy.deepcopy(base)
            r = p.replan(40.0, new_activities=[_job()], predecessor_wiring={"EMERG": ["T01"]},
                         **row["settings"])
            c = r["changes"]
            assert row["finish_hours"] == pytest.approx(c["finish_after_hours"])
            assert row["finish_change_hours"] == pytest.approx(
                c["finish_after_hours"] - c["finish_before_hours"])
            assert row["n_moved"] == c["n_moved"]
            shifts = [abs(m["shift_hours"]) for m in c["moved"] if m["shift_hours"] is not None]
            assert row["total_move_hours"] == pytest.approx(sum(shifts))
            assert row["largest_move_hours"] == pytest.approx(max(shifts, default=0.0))
            assert row["n_kept"] == len(c["kept"]) and row["n_not_kept"] == len(c["not_kept"])
            nxt = [m for m in c["moved"] if m["old_start_hours"] < 52.0]
            fol = [m for m in c["moved"] if 52.0 <= m["old_start_hours"] < 64.0]
            assert row["n_moved_next_shift"] == len(nxt)
            assert row["n_moved_following_shift"] == len(fol)

    def test_custom_alternatives(self):
        p = _planned()
        rows = self._compare(p, alternatives=[{"name": "two shifts fixed", "freeze_hours": 24.0},
                                              {"freeze_hours": 0.0}])
        assert [r["name"] for r in rows] == ["two shifts fixed", "alternative 2"]
        assert rows[0]["n_kept"] > 0 and rows[1]["n_kept"] == 0

    def test_input_checks(self):
        p = _planned()
        with pytest.raises(TypeError, match="freeze_hours"):
            p.compare_replans(40.0, freeze_hours=12.0)
        with pytest.raises(TypeError, match="sequence"):
            p.compare_replans(40.0, sequence="reoptimize")
        with pytest.raises(ValueError, match="shift_hours"):
            p.compare_replans(40.0, shift_hours=0)
        with pytest.raises(ValueError, match="empty"):
            p.compare_replans(40.0, alternatives=[])


# ---------------------------------------------------------------------------
# Review fixes: graph-built plans, system states, the frozen window, ties
# ---------------------------------------------------------------------------

from CPM.outage_data import EquipmentPool, LocationPool, ResourcePool, SystemStatePool  # noqa: E402

_T0 = datetime(2026, 1, 1)


def _graph_plan(chain, extra_edges=(), states=None):
    """Plan built from a graph (no JSON): ``chain`` is ``[(name, hours), ...]``
    run in order; ``extra_edges`` adds ``(pred, succ)`` links; ``states`` maps a
    name to its required ``(system, state)``.  Empty pools, so only precedence
    and system states bind."""
    acts = {name: Activity(name, float(h)) for name, h in chain}
    start, end = Activity("START", 0.0), Activity("END", 0.0)
    for name, (system, state) in (states or {}).items():
        acts[name].required_system_states = [{"system_id": system, "required_state": state}]
    fwd = {start: [], end: []}
    fwd.update({a: [] for a in acts.values()})
    names = [n for n, _ in chain]
    for a, b in zip(names, names[1:]):
        fwd[acts[a]].append(acts[b])
    for a, b in extra_edges:
        fwd[acts[a]].append(acts[b])
    has_pred = {s for succs in fwd.values() for s in succs}
    for a in acts.values():
        if a not in has_pred:
            fwd[start].append(a)
        if not fwd[a]:
            fwd[a].append(end)
    p = Pert(graph=fwd)
    p.crew_pool, p.equipment_pool, p.location_pool = ResourcePool(), EquipmentPool(), LocationPool()
    if states:
        systems = sorted({s for s, _ in states.values()})
        p.system_state_pool = SystemStatePool.from_json(
            [{"system_id": s, "description": s, "valid_states": ["ISOLATED", "ENERGIZED"]}
             for s in systems])
    p.startTime = _T0
    p.generateInfo()
    p.calculateScheduleWithResources()
    return p


def _state_overlaps(p):
    """Pairs of activities that overlap in time while needing one system in different states."""
    held = []
    for a in p.forwardDict:
        st, et = a.returnAbsTimes()
        for r in getattr(a, "required_system_states", []) or []:
            if st is not None and et is not None and et > st:
                held.append((a.name, st, et, r["system_id"], r["required_state"]))
    return sorted({tuple(sorted((x[0], y[0]))) for x in held for y in held
                   if x[0] != y[0] and x[3] == y[3] and x[4] != y[4]
                   and x[1] < y[2] and y[1] < x[2]})


class TestGraphBuiltPlans:
    def test_freeze_on_a_graph_built_plan(self):
        p = _graph_plan([("A", 4), ("B", 4), ("C", 4), ("D", 4)])
        before = _starts(p)
        out = p.replan(5.0, freeze_hours=12)
        kept = {k["task_id"] for k in out["changes"]["kept"]}
        assert kept >= {"C", "D"}                  # planned at 8 h and 12 h, inside 5-17 h
        assert _starts(p) == before

    def test_pins_on_a_graph_built_plan(self):
        p = _graph_plan([("A", 4), ("B", 4), ("C", 4), ("D", 4)])
        out = p.replan(5.0, pinned=["D"])
        assert {k["task_id"] for k in out["changes"]["kept"]} == {"C", "D"}

    def test_compare_replans_on_a_graph_built_plan(self):
        p = _graph_plan([("A", 4), ("B", 4), ("C", 4), ("D", 4)])
        rows = p.compare_replans(5.0, pinned=["D"])
        assert {r["name"] for r in rows} >= {"next shift fixed", "next shift free"}
        assert all(r["finish_hours"] == 16.0 for r in rows)


# A and C need system S in ISOLATED, B and D in ENERGIZED; no precedence among
# them, so the system state alone sequences them: A and C at 0 h, then B and D
# at 4 h.
_STATES = {"A": ("S", "ISOLATED"), "B": ("S", "ENERGIZED"),
           "C": ("S", "ISOLATED"), "D": ("S", "ENERGIZED")}


def _state_plan():
    p = _graph_plan([("A", 4), ("B", 3), ("C", 2), ("D", 4)], states=_STATES)
    # Make the four independent: rebuild without the chain links.
    acts = {a.name: a for a in p.forwardDict}
    fwd = {acts["START"]: [acts[n] for n in "ABCD"], acts["END"]: []}
    fwd.update({acts[n]: [acts["END"]] for n in "ABCD"})
    q = Pert(graph=fwd)
    q.crew_pool, q.equipment_pool, q.location_pool = p.crew_pool, p.equipment_pool, p.location_pool
    q.system_state_pool = p.system_state_pool
    q.startTime = _T0
    for a in q.forwardDict:
        a.reset()
    q.generateInfo()
    q.calculateScheduleWithResources()
    return q


class TestSystemStatesOfKeptWork:
    def test_the_plan_alternates_states(self):
        p = _state_plan()
        starts = _starts(p)
        # The state really sequences them: the ISOLATED pair, then the ENERGIZED pair.
        assert {starts[n] for n in "AC"} == {0.0} and {starts[n] for n in "BD"} == {4.0}
        assert _state_overlaps(p) == []

    @pytest.mark.parametrize("hours", [0.5, 2.0, 4.5, 6.0, 8.0])
    def test_a_frozen_replan_with_no_change_moves_nothing(self, hours):
        p = _state_plan()
        before = _starts(p)
        out = p.replan(hours, freeze_hours=24)
        assert out["changes"]["not_kept"] == []
        assert _starts(p) == before
        assert _state_overlaps(p) == []

    @pytest.mark.parametrize("hours", [0.5, 2.0, 4.5])
    def test_a_pin_with_no_change_moves_nothing(self, hours):
        p = _state_plan()
        before = _starts(p)
        last = max("ABCD", key=lambda n: before[n])
        p.replan(hours, pinned=[last])
        assert _starts(p) == before
        assert _state_overlaps(p) == []

    def test_kept_work_blocks_conflicting_work_over_its_interval(self):
        # D (ENERGIZED) is kept at its planned start; a new ISOLATED job that is
        # ready now may run only where it does not overlap D or another holder.
        p = _state_plan()
        new = Activity("NEW", 2.0)
        new.required_system_states = [{"system_id": "S", "required_state": "ISOLATED"}]
        p.replan(0.5, freeze_hours=24, new_activities=[new])
        assert _state_overlaps(p) == []
        assert next(a for a in p.forwardDict if a.name == "NEW").returnAbsTimes()[0] is not None

    def test_a_pinned_job_blocks_conflicting_work_before_it_starts(self):
        # D (ENERGIZED) is pinned at 4-8 h.  A new 6 h ISOLATED job ready at 0.5 h
        # would overlap D, although nothing ENERGIZED is held at the replan time.
        p = _state_plan()
        new = Activity("NEW", 6.0)
        new.required_system_states = [{"system_id": "S", "required_state": "ISOLATED"}]
        p.replan(0.5, pinned=["D"], new_activities=[new])
        assert _starts(p)["D"] == 4.0
        assert _state_overlaps(p) == []
        assert _starts(p)["NEW"] >= 8.0 - 1e-9

    def test_kept_work_does_not_release_a_state_others_hold(self):
        # P (ENERGIZED, 0-8 h) is running at the replan; K (ENERGIZED, 5-7 h) is
        # pinned.  K never took the lock in the pool, so when it finishes it must
        # not free the state P still holds: a new ISOLATED job waits for P.
        acts = {n: Activity(n, h) for n, h in
                [("START", 0), ("A", 4), ("P", 8), ("Z", 5), ("K", 2), ("END", 0)]}
        for n, st in [("A", "ISOLATED"), ("P", "ENERGIZED"), ("K", "ENERGIZED")]:
            acts[n].required_system_states = [{"system_id": "S", "required_state": st}]
        fwd = {acts["START"]: [acts["A"], acts["P"], acts["Z"]], acts["Z"]: [acts["K"]],
               acts["A"]: [acts["END"]], acts["P"]: [acts["END"]], acts["K"]: [acts["END"]],
               acts["END"]: []}
        p = Pert(graph=fwd)
        p.crew_pool, p.equipment_pool, p.location_pool = ResourcePool(), EquipmentPool(), LocationPool()
        p.system_state_pool = SystemStatePool.from_json(
            [{"system_id": "S", "description": "S", "valid_states": ["ISOLATED", "ENERGIZED"]}])
        p.startTime = _T0
        p.generateInfo()
        p.calculateScheduleWithResources()
        assert (_starts(p)["P"], _starts(p)["K"]) == (0.0, 5.0)
        new = Activity("NEW", 1.0)
        new.required_system_states = [{"system_id": "S", "required_state": "ISOLATED"}]
        out = p.replan(4.5, pinned=["K"], new_activities=[new])
        assert [k["task_id"] for k in out["changes"]["kept"]] == ["K"]
        assert _state_overlaps(p) == []
        assert _starts(p)["NEW"] >= 8.0 - 1e-9


class TestDroppedWorkInTheFrozenWindow:
    def test_an_overrun_costs_only_the_overrun(self):
        # A overruns by 1 h: B, C, D lose their planned starts but are not held
        # back to the end of the frozen window.
        free = _graph_plan([("A", 4), ("B", 4), ("C", 4), ("D", 4)])
        fixed = _graph_plan([("A", 4), ("B", 4), ("C", 4), ("D", 4)])
        r_free = free.replan(2.0, duration_overrides={"A": 5.0})
        r_fixed = fixed.replan(2.0, duration_overrides={"A": 5.0}, freeze_hours=12)
        assert _finish(free) == _finish(fixed) == 17.0
        assert {d["task_id"] for d in r_fixed["changes"]["not_kept"]} >= {"B"}
        assert r_free["n_completed"] == r_fixed["n_completed"]

    def test_a_deadline_inside_the_window_is_kept(self):
        p = _graph_plan([("A", 4), ("B", 4), ("C", 4)])
        b = next(a for a in p.forwardDict if a.name == "B")
        b.time_windows = [{"earliest": 0.0, "latest": 10.0}]
        p.calculateScheduleWithResources()
        out = p.replan(2.0, duration_overrides={"A": 5.0}, freeze_hours=12)
        assert out["n_completed"] == out["n_activities"]
        assert not out.get("window_violations")
        assert _starts(p)["B"] == 5.0

    def test_the_window_never_closes_a_deadline(self):
        # A new job due by 10 h would be released at the end of a 12 h frozen
        # window (14 h), after its deadline: the deadline wins.
        p = _graph_plan([("A", 4), ("B", 4)])
        urgent = Activity("URGENT", 2.0)
        urgent.time_windows = [{"earliest": 0.0, "latest": 10.0}]
        out = p.replan(2.0, freeze_hours=12, new_activities=[urgent])
        assert out["n_completed"] == out["n_activities"]
        assert not out.get("window_violations")
        assert _starts(p)["URGENT"] + 2.0 <= 10.0 + 1e-9

    def test_work_planned_after_the_window_still_waits_for_it(self):
        p = _graph_plan([("A", 4), ("B", 4)], extra_edges=())
        late = Activity("LATE", 1.0)
        p.replan(2.0, freeze_hours=12, new_activities=[late])
        assert _starts(p)["LATE"] >= 14.0 - 1e-9


class TestSameStartOrder:
    def test_a_milestone_between_two_kept_activities(self):
        # A -> M (0 h) -> B: M and B start at the same time; M must be decided
        # first so that B is kept.
        p = _graph_plan([("A", 4), ("M", 0), ("B", 4)])
        m = next(a for a in p.forwardDict if a.name == "M")
        m.duration = 0.0
        before = _starts(p)
        out = p.replan(1.0, freeze_hours=12)
        assert {k["task_id"] for k in out["changes"]["kept"]} >= {"B"}
        assert _starts(p) == before


# ---------------------------------------------------------------------------
# Review follow-ups: one run when nothing is lost, the fallback on a small
# plan, the report's added / unscheduled work, pins and input checks
# ---------------------------------------------------------------------------

def _task(tid, dur, succ, crew=0, **kw):
    t = {"task_id": tid, "description": tid, "duration": dur, "successors": succ,
         "location_id": None, "is_hold_point": False, "hold_point_type": None,
         "blocks_tasks": [], "required_equipment": [],
         "required_resources": [{"skill_type": "X", "crew_count": crew}] if crew else []}
    t.update(kw)
    return t


def _deadline_plan(tmp_path):
    """One crew X.  Plan: C 0-4, A 4-8, B (after E, finish by 12) 8-10."""
    plan = {"outage": {"outage_id": "FB", "start_date": "2026-01-01",
                       "target_end_date": "2026-01-10", "working_hours_per_day": 24},
            "tasks": [_task("START", 0.001, ["A", "C", "E"]), _task("A", 4, ["END"], 1),
                      _task("C", 4, ["D"], 1), _task("D", 10, ["END"]), _task("E", 5, ["B"]),
                      _task("B", 2, ["END"], 1, window_latest_finish_hours=12),
                      _task("END", 0.001, [])],
            "resources": [{"skill_type": "X", "resource_type": "renewable",
                           "availability_periods": [{"start_date": "2026-01-01T00:00:00",
                                                     "end_date": "2026-01-10T00:00:00",
                                                     "available_count": 1}]}],
            "equipment": [], "locations": []}
    path = tmp_path / "deadline.json"
    path.write_text(json.dumps(plan))
    return _planned(str(path))


class TestFallbackOnASmallPlan:
    def test_the_old_order_misses_the_deadline_and_reoptimizing_meets_it(self, tmp_path):
        # C overruns to 7 h: in the old order A goes next and B finishes at 13.
        p = _deadline_plan(tmp_path)
        strict = copy.deepcopy(p)._replan_once(1.0, duration_overrides={"C": 7})
        assert strict["n_completed"] < strict["n_activities"]
        r = p.replan(1.0, duration_overrides={"C": 7})
        c = r["changes"]
        assert c["sequence"] == "reoptimize" and "time window of B" in c["sequence_note"]
        assert r["n_completed"] == r["n_activities"] and c["complete"]
        s = _starts(p)                                  # the plan holds the adopted result
        assert s["B"] == pytest.approx(7.001, abs=1e-3) and s["A"] > s["B"]
        assert p.replan(2.0)["changes"]["n_moved"] == 0  # and can be replanned again

    def test_one_run_when_the_old_order_loses_nothing(self, monkeypatch):
        p = _planned()
        assert p._replan_can_drop_work()
        expected = copy.deepcopy(p)._replan_once(40.0)
        calls = []
        real = Pert._replan_once

        def counting(self, *args, **kwargs):
            calls.append(kwargs.get("sequence"))
            return real(self, *args, **kwargs)

        monkeypatch.setattr(Pert, "_replan_once", counting)
        r = p.replan(40.0)
        assert calls == ["plan_of_record"]
        assert r["scheduled_duration"] == expected["scheduled_duration"]
        assert r["changes"]["moved"] == expected["changes"]["moved"]


class TestReportAdditions:
    def test_new_work_is_listed_as_added(self):
        p = _planned()
        r = p.replan(40.0, new_activities=[_job()])
        [added] = r["changes"]["added"]
        assert added["task_id"] == "EMERG" and added["new_start_hours"] >= 40.0
        assert _planned().replan(40.0)["changes"]["added"] == []

    def test_unscheduled_work_is_flagged(self):
        p = _planned()
        r = p.replan(40.0, resource_updates=[{"skill_type": "MECHANIC", "from_hour": 40,
                                              "new_count": 0}])
        c = r["changes"]
        assert not c["complete"] and c["unscheduled"]
        # Every activity with no start, except END (not work), which waits for them.
        assert set(c["unscheduled"]) == {n for n, h in _starts(p).items() if h is None} - {"END"}
        rows = _planned().compare_replans(40.0, resource_updates=[
            {"skill_type": "MECHANIC", "from_hour": 40, "new_count": 0}])
        assert all(row["complete"] is False for row in rows)

    def test_start_and_end_are_not_listed_as_kept(self, tmp_path):
        p = _deadline_plan(tmp_path)
        c = p.replan(1.0, freeze_hours=20.0)["changes"]
        names = {k["task_id"] for k in c["kept"] + c["not_kept"]}
        assert names and not names & {"START", "END"}


class TestPinInputs:
    def test_a_string_is_rejected(self):
        with pytest.raises(TypeError, match="list of task ids"):
            _planned().replan(40.0, pinned="T12")

    def test_a_new_activity_cannot_be_pinned(self):
        with pytest.raises(KeyError, match="EMERG"):
            _planned().replan(40.0, new_activities=[_job()], pinned=["EMERG"])

    def test_a_pin_on_started_work_is_reported(self):
        p = _planned()
        started = min((a for a in p.forwardDict if a.name not in ("START", "END")),
                      key=lambda a: a.returnAbsTimes()[0])
        c = p.replan(40.0, pinned=[started.name])["changes"]
        assert c["pins_ignored"] == [{"task_id": started.name,
                                      "why": "it has already started or finished"}]

    def test_a_pin_that_cannot_hold_is_warned(self, caplog):
        p = _planned()
        later = [a.name for a in p.forwardDict
                 if a.returnAbsTimes()[0] is not None and _hours(p, a.returnAbsTimes()[0]) > 60
                 and any(r["skill_type"] == "MECHANIC" for r in a.getRequiredResources())]
        with caplog.at_level("WARNING"):
            c = p.replan(40.0, pinned=[later[0]], resource_updates=[
                {"skill_type": "MECHANIC", "from_hour": 40, "new_count": 0}])["changes"]
        assert [n["task_id"] for n in c["not_kept"] if n["reason"] == "pinned"] == [later[0]]
        assert f"pinned {later[0]} cannot keep its planned start" in caplog.text

    def test_reoptimize_warns_that_external_priorities_win(self, caplog):
        p = _planned()
        p.priorities = {a.name: float(i) for i, a in enumerate(p.forwardDict)}
        with caplog.at_level("WARNING"):
            p.replan(40.0, sequence="reoptimize", priority_rule="lf")
        assert "priority_rule='lf' is ignored" in caplog.text


class TestReoptimizeIsTheEarlierReplan:
    def test_same_schedule_as_the_steps_replan_used_to_run(self):
        base = _planned_with(J301)
        p = copy.deepcopy(base)
        p.replan(22.5, sequence="reoptimize")
        q = copy.deepcopy(base)       # replan's body before ``sequence`` existed
        q._partial_reset(22.5)
        q.nxgraph = nx.DiGraph(q.forwardDict)
        q._generate_info_from(22.5)
        q.calculateScheduleWithResources_from(22.5, sgs="max_use_res_ranked", priority_rule="")
        assert _starts(p) == _starts(q)


# ---------------------------------------------------------------------------
# Second review follow-ups: the report's added work, declared windows in a
# violation, the system-state interval of kept work, dose and consumables
# ---------------------------------------------------------------------------

class TestAddedIsOnlyNewWork:
    def test_planned_work_left_unscheduled_is_not_added(self):
        # C cannot meet its window, so the plan leaves it unscheduled; once the
        # window is lifted the replan schedules it.  It is planned work, not new.
        p = _graph_plan([("A", 4), ("B", 4)])
        c = Activity("C", 4.0)
        c.time_windows = [{"earliest": 0.0, "latest": 1.0}]
        start = next(a for a in p.forwardDict if a.name == "START")
        end = next(a for a in p.forwardDict if a.name == "END")
        p.forwardDict[start].append(c)
        p.forwardDict[c] = [end]
        p.resetInitialGraph()
        p.generateInfo()
        p.calculateScheduleWithResources()
        assert _starts(p)["C"] is None
        c.time_windows = []
        out = p.replan(2.0, pinned=["C"])
        ch = out["changes"]
        assert ch["added"] == []
        assert [n["task_id"] for n in ch["newly_scheduled"]] == ["C"]
        assert ch["pins_ignored"] == [{"task_id": "C", "why": "it has no start in the current plan"}]

    def test_unscheduled_never_lists_start_or_end(self):
        p = _planned()
        c = p.replan(40.0, resource_updates=[{"skill_type": "MECHANIC", "from_hour": 40,
                                              "new_count": 0}])["changes"]
        assert c["unscheduled"] and not {"START", "END"} & set(c["unscheduled"])


class TestViolationShowsTheDeclaredWindow:
    def test_a_raised_window_is_not_reported_as_the_activitys(self):
        # A -> X -> W, W due by 17 h.  Replanning at 2 h with a 12 h frozen window
        # releases W at 14 h (its window becomes 14-17 h); A's 2 h overrun then
        # makes W miss it.  The violation shows W's own window, 0-17 h.
        p = _graph_plan([("A", 4), ("X", 10), ("W", 3)])
        w = next(a for a in p.forwardDict if a.name == "W")
        w.time_windows = [{"earliest": 0.0, "latest": 17.0}]
        p.calculateScheduleWithResources()
        assert _starts(p)["W"] == 14.0
        out = p.replan(2.0, freeze_hours=12, duration_overrides={"A": 6.0})
        [v] = [v for v in out["window_violations"] if v["activity"] == "W"]
        assert v["windows"] == [{"earliest": 0.0, "latest": 17.0}]


class TestKeptWorkStateInterval:
    def test_an_overrun_into_a_kept_jobs_interval_drops_it(self):
        # P (ENERGIZED) runs 0-4 h; K (ISOLATED) is pinned at 5-7 h, after Z, with
        # no link to P.  P now overruns to 6 h, into K's planned interval, so K
        # cannot keep its start without overlapping P in the other state.
        acts = {n: Activity(n, h) for n, h in
                [("START", 0), ("P", 4), ("Z", 5), ("K", 2), ("END", 0)]}
        acts["P"].required_system_states = [{"system_id": "S", "required_state": "ENERGIZED"}]
        acts["K"].required_system_states = [{"system_id": "S", "required_state": "ISOLATED"}]
        fwd = {acts["START"]: [acts["P"], acts["Z"]], acts["Z"]: [acts["K"]],
               acts["P"]: [acts["END"]], acts["K"]: [acts["END"]], acts["END"]: []}
        p = Pert(graph=fwd)
        p.crew_pool, p.equipment_pool, p.location_pool = ResourcePool(), EquipmentPool(), LocationPool()
        p.system_state_pool = SystemStatePool.from_json(
            [{"system_id": "S", "description": "S", "valid_states": ["ISOLATED", "ENERGIZED"]}])
        p.startTime = _T0
        p.generateInfo()
        p.calculateScheduleWithResources()
        assert (_starts(p)["P"], _starts(p)["K"]) == (0.0, 5.0)
        out = p.replan(2.0, pinned=["K"], duration_overrides={"P": 6.0})
        [nk] = out["changes"]["not_kept"]
        assert nk["task_id"] == "K" and "holds a plant system" in nk["why"]
        assert _state_overlaps(p) == []
        assert _starts(p)["K"] >= 6.0 - 1e-9


class TestDoseAndConsumablesOfKeptWork:
    def test_kept_work_draws_its_dose_and_consumables_once(self):
        # A no-change replan with a frozen window over dose-drawing (T20) and
        # consumable-using (T24) work ends with the same dose used and stock left
        # as the plan itself: kept work draws them once, not twice or not at all.
        p = _planned()
        starts = _starts(p)
        dose = {s: t.consumed_mrem for s, t in p.dose_trackers.items()}
        stock = p.consumable_pool.get_remaining("AC_SUIT")
        now = min(starts["T20"], starts["T24"]) - 1.0
        freeze = max(starts["T20"], starts["T24"]) - now + 1.0
        out = p.replan(now, freeze_hours=freeze)
        kept = {k["task_id"] for k in out["changes"]["kept"]}
        assert {"T20", "T24"} <= kept
        assert _starts(p) == starts
        assert {s: t.consumed_mrem for s, t in p.dose_trackers.items()} == pytest.approx(dose)
        assert p.consumable_pool.get_remaining("AC_SUIT") == pytest.approx(stock)
