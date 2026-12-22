"""
Unit tests for the replan stability options (risk-platform plan items 1.7 and
1.8): ``Pert.replan(freeze_hours=..., pinned=...)``, the ``changes`` report,
and ``Pert.compare_replans``.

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
import os
import re
from datetime import datetime, timedelta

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
