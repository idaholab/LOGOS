# Copyright 2020, Battelle Energy Alliance, LLC
# ALL RIGHTS RESERVED
"""
Tests for CPM.dackar_adapter: the LOGOS implementation of DACKAR Stage E's
schedule dependencies (loader, graph builder and resource-constrained engine).

The contract tests check the request/response shape DACKAR's
``dackar.outage.schedule_engine`` documents, without importing DACKAR.  The
end-to-end test at the bottom runs DACKAR's real Stage E through the adapter
and is skipped when DACKAR is not installed.
"""
import copy
import json
import os

import pytest

from conftest import REPO_ROOT
from CPM.dackar_adapter import (
    CONTRACT_VERSION,
    DEFAULT_SKILL_ALIASES,
    ENGINE_NAME,
    METHOD,
    LogosScheduleAdapter,
    _plan_order_priorities,
)
from CPM.outage_data import OutageData
from CPM.pert import Pert

NPP_OUTAGE = REPO_ROOT / "doc" / "demos" / "rcpsp" / "outage_demo" / "npp_outage.json"

# Keys DACKAR's schedule_engine.validate_response requires.
RESPONSE_REQUIRED_KEYS = (
    "engine", "method", "baseline_finish_hours", "planned_finish_hours",
    "finish_hours", "emergent_criticality", "n_samples", "n_incomplete",
)


@pytest.fixture(scope="module")
def plan_json():
    with open(NPP_OUTAGE, encoding="utf-8") as f:
        return json.load(f)


@pytest.fixture()
def adapter():
    return LogosScheduleAdapter({"RF-22": NPP_OUTAGE})


def _request(**over):
    req = {
        "outage_id": "RF-22",
        "schedule_version": "working",
        "emergent_task": {
            "task_id": "EA::ACT-1",
            "description": "RCP seal leak",
            "planned_duration_hours": 20.0,
            "duration_distribution": {"type": "three_point", "low": 10.0, "mid": 20.0,
                                      "high": 40.0, "probabilities": [0.3, 0.4, 0.3],
                                      "source": "historical_analogs", "n_observations": 5},
            "required_resources": [{"skill_type": "MECH", "crew_count": 2}],
            "location_id": None,
        },
        "insertion": {"after_task_id": "T11", "before_task_id": "END", "lead_hours": 0.0},
        "n_samples": 40,
        "seed": 5,
    }
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(req.get(key), dict):
            req[key] = {**req[key], **value}
        else:
            req[key] = value
    return req


# ---------------------------------------------------------------------------
# Loader and graph builder
# ---------------------------------------------------------------------------

class TestLoadAndBuild:

    def test_path_source(self, adapter):
        data = adapter.load("RF-22")
        assert isinstance(data, OutageData)
        assert data.outage_config["version_id"] == "RF-22::working"

    def test_callable_alias(self, adapter):
        assert adapter("RF-22", version="baseline").outage_config["version_id"] == "RF-22::baseline"

    def test_dict_and_outagedata_sources_are_copied(self, plan_json):
        od = OutageData.from_dict(copy.deepcopy(plan_json))
        ad = LogosScheduleAdapter({"A": plan_json, "B": od})
        a, b = ad.load("A"), ad.load("B")
        assert len(a.tasks) == len(b.tasks) == len(plan_json["tasks"])
        a.tasks.pop()
        assert len(ad.load("A").tasks) == len(plan_json["tasks"])
        assert b is not od

    def test_version_specific_key_wins(self, plan_json):
        short = copy.deepcopy(plan_json)
        short["outage"]["outage_id"] = "SHORT"
        ad = LogosScheduleAdapter({"RF-22": plan_json, ("RF-22", "baseline"): short})
        assert ad.load("RF-22", "baseline").outage_id == "SHORT"
        assert ad.load("RF-22", "working").outage_id == plan_json["outage"]["outage_id"]

    def test_callable_plans(self):
        seen = []
        ad = LogosScheduleAdapter(lambda oid, ver: seen.append((oid, ver)) or NPP_OUTAGE)
        ad.load("RF-22", "as_run")
        assert seen == [("RF-22", "as_run")]

    def test_existing_version_id_is_kept(self, plan_json):
        data = copy.deepcopy(plan_json)
        data["outage"]["version_id"] = "P6-UPDATE-7"  # not in outage_schema.json
        ad = LogosScheduleAdapter({"X": data}, validate=False)
        assert ad.load("X").outage_config["version_id"] == "P6-UPDATE-7"

    def test_unknown_outage_raises(self, adapter):
        with pytest.raises(KeyError, match="no plan configured"):
            adapter.load("RF-99")

    def test_bad_plans_type_raises(self):
        with pytest.raises(TypeError):
            LogosScheduleAdapter(["not", "a", "mapping"])

    def test_invalid_plan_is_rejected(self, plan_json):
        bad = copy.deepcopy(plan_json)
        del bad["outage"]["start_date"]
        with pytest.raises(ValueError, match="outage_schema.json"):
            LogosScheduleAdapter({"X": bad}).load("X")

    def test_validation_can_be_switched_off(self, plan_json):
        data = copy.deepcopy(plan_json)
        data["tasks"][0]["unexpected_field"] = 1  # schema allows no extra keys
        with pytest.raises(ValueError):
            LogosScheduleAdapter({"X": data}).load("X")
        assert LogosScheduleAdapter({"X": data}, validate=False).load("X").tasks

    def test_build_returns_a_pert_with_cpm_data(self, adapter):
        pert = adapter.build(adapter.load("RF-22"))
        assert isinstance(pert, Pert)
        assert pert.getProjectDuration() == pytest.approx(238.0)
        assert pert.startTime is not None
        assert all(info.get("ef") is not None for info in pert.infoDict.values())


# ---------------------------------------------------------------------------
# Engine contract
# ---------------------------------------------------------------------------

class TestAssessInsertion:

    def test_response_has_the_contract_keys(self, adapter):
        resp = adapter.assess_insertion(_request())
        assert set(RESPONSE_REQUIRED_KEYS) <= set(resp)
        assert resp["engine"] == ENGINE_NAME and resp["method"] == METHOD
        assert set(resp["finish_hours"]) == {"p50", "p80", "p90"}
        json.dumps(resp, allow_nan=False)  # JSON-ready, no NaN or inf

    def test_resource_constrained_baseline_exceeds_cpm(self, adapter):
        resp = adapter.assess_insertion(_request())
        # npp_outage: 238 h unconstrained, 319 h with crews and equipment.
        assert resp["baseline_finish_hours"] == pytest.approx(319.0)

    def test_critical_job_moves_the_finish(self, adapter):
        resp = adapter.assess_insertion(_request())
        f = resp["finish_hours"]
        assert f["p50"] > resp["baseline_finish_hours"]
        assert f["p50"] <= f["p80"] <= f["p90"]
        assert resp["emergent_criticality"] == pytest.approx(1.0)
        assert resp["n_samples"] == 40 and resp["n_incomplete"] == 0
        assert resp["probability_of_meeting_baseline"] == pytest.approx(0.0)

    def test_seed_reproduces(self, adapter):
        # A continuous distribution, so a different seed visibly changes the result.
        lognormal = {"emergent_task": {"duration_distribution": {
            "type": "lognormal", "median": 20.0, "sigma": 0.5}}}
        a = adapter.assess_insertion(_request(**lognormal))
        b = LogosScheduleAdapter({"RF-22": NPP_OUTAGE}).assess_insertion(_request(**lognormal))
        c = adapter.assess_insertion(_request(seed=6, **lognormal))
        assert a["finish_hours"] == b["finish_hours"] and a["seed"] == b["seed"] == 5
        assert c["finish_hours"] != a["finish_hours"] and c["seed"] == 6

    def test_lead_time_is_a_task_ahead_of_the_job(self, adapter):
        no_lead = adapter.assess_insertion(_request())
        lead = adapter.assess_insertion(_request(insertion={"lead_hours": 4.0}))
        assert lead["planned_finish_hours"] == pytest.approx(no_lead["planned_finish_hours"] + 4.0)
        assert any("lead time" in n for n in lead["notes"])

    def test_updated_plan_file_is_picked_up(self, plan_json, tmp_path):
        path = tmp_path / "plan.json"
        path.write_text(json.dumps(plan_json), encoding="utf-8")
        ad = LogosScheduleAdapter({"RF-22": str(path)})
        before = ad.assess_insertion(_request())["baseline_finish_hours"]
        assert ad.assess_insertion(_request())["baseline_finish_hours"] == before  # reused
        longer = copy.deepcopy(plan_json)
        t11 = next(t for t in longer["tasks"] if t["task_id"] == "T11")
        t11["duration"] += 50.0
        path.write_text(json.dumps(longer), encoding="utf-8")
        st = os.stat(path)
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        assert ad.assess_insertion(_request())["baseline_finish_hours"] > before

    def test_changed_dict_plan_is_picked_up(self, plan_json):
        data = copy.deepcopy(plan_json)
        ad = LogosScheduleAdapter({"RF-22": data})
        before = ad.assess_insertion(_request())["baseline_finish_hours"]
        next(t for t in data["tasks"] if t["task_id"] == "T11")["duration"] += 50.0
        assert ad.assess_insertion(_request())["baseline_finish_hours"] > before

    def test_callable_plans_are_reloaded_every_call(self):
        calls = []
        ad = LogosScheduleAdapter(lambda oid, ver: calls.append(1) or NPP_OUTAGE)
        ad.assess_insertion(_request(emergent_task={"duration_distribution": None}))
        ad.assess_insertion(_request(emergent_task={"duration_distribution": None}))
        assert len(calls) == 2

    def test_plan_is_not_mutated_between_requests(self, adapter):
        first = adapter.assess_insertion(_request())
        second = adapter.assess_insertion(_request())  # same task id again: no clash
        assert first["baseline_finish_hours"] == second["baseline_finish_hours"]

    def test_discipline_codes_map_to_plan_skills(self, adapter):
        assert DEFAULT_SKILL_ALIASES["MECH"] == "MECHANIC"
        resp = adapter.assess_insertion(_request())
        assert not any("not used by the plan" in n for n in resp["notes"])

    def test_unknown_skill_is_dropped_with_a_note(self, adapter):
        resp = adapter.assess_insertion(_request(emergent_task={
            "required_resources": [{"skill_type": "PAINTER", "crew_count": 1}]}))
        assert any("'PAINTER' is not used by the plan" in n for n in resp["notes"])
        assert resp["n_incomplete"] == 0

    def test_crew_beyond_capacity_is_flagged(self, adapter):
        resp = adapter.assess_insertion(_request(emergent_task={
            "required_resources": [{"skill_type": "MECHANIC", "crew_count": 999}]}))
        assert any("never has more than" in n for n in resp["notes"])
        assert resp["n_incomplete"] == resp["n_samples"]
        assert resp["finish_hours"]["p50"] is None

    def test_unknown_location_is_dropped_with_a_note(self, adapter):
        resp = adapter.assess_insertion(_request(emergent_task={"location_id": "NOWHERE"}))
        assert any("'NOWHERE' is not in the plan" in n for n in resp["notes"])
        assert resp["finish_hours"]["p50"] is not None

    def test_skills_match_whatever_the_case(self, adapter):
        # "mechanic" is the plan's MECHANIC, which no alias covers.
        lower = adapter.assess_insertion(_request(emergent_task={
            "duration_distribution": None,
            "required_resources": [{"skill_type": "mechanic", "crew_count": 2}]}))
        upper = adapter.assess_insertion(_request(emergent_task={"duration_distribution": None}))
        assert lower["planned_finish_hours"] == upper["planned_finish_hours"]
        assert not any("not used by the plan" in n for n in lower["notes"])

    def test_a_whole_float_crew_count_is_accepted(self, adapter):
        resp = adapter.assess_insertion(_request(emergent_task={
            "duration_distribution": None,
            "required_resources": [{"skill_type": "MECH", "crew_count": 2.0}]}))
        assert resp["planned_finish_hours"] is not None

    def test_a_bad_priority_policy_is_rejected_at_once(self):
        with pytest.raises(ValueError, match="priority_policy"):
            LogosScheduleAdapter({"RF-22": NPP_OUTAGE}, priority_policy="nope")

    def test_an_outage_only_plan_is_noted_for_other_versions(self, caplog):
        ad = LogosScheduleAdapter({"RF-22": NPP_OUTAGE})
        with caplog.at_level("WARNING", logger="CPM.dackar_adapter"):
            ad.load("RF-22", "baseline")  # what DACKAR's Stage E calls for the baseline
        assert any("'baseline'" in r.getMessage() for r in caplog.records)
        resp = ad.assess_insertion(_request(schedule_version="baseline",
                                            emergent_task={"duration_distribution": None}))
        assert any("version 'baseline'" in n for n in resp["notes"])
        # A plan keyed by (outage, version) is not noted.
        keyed = LogosScheduleAdapter({("RF-22", "baseline"): NPP_OUTAGE, "RF-22": NPP_OUTAGE})
        with caplog.at_level("WARNING", logger="CPM.dackar_adapter"):
            caplog.clear()
            keyed.load("RF-22", "baseline")
        assert not caplog.records
        # The default version needs no note.
        resp = ad.assess_insertion(_request(emergent_task={"duration_distribution": None}))
        assert not any("No plan is configured" in n for n in resp["notes"])

    def test_custom_alias(self):
        ad = LogosScheduleAdapter({"RF-22": NPP_OUTAGE}, skill_aliases={"pipefitter": "WELDER"})
        resp = ad.assess_insertion(_request(emergent_task={
            "required_resources": [{"skill_type": "PIPEFITTER", "crew_count": 1}]}))
        assert not any("not used by the plan" in n for n in resp["notes"])

    def test_non_critical_job_leaves_the_finish(self, adapter):
        # T56 (CCW return to service) has ~200 h of float in the plan.
        resp = adapter.assess_insertion(_request(
            emergent_task={"planned_duration_hours": 4.0,
                           "duration_distribution": {"type": "three_point", "low": 3.0,
                                                     "mid": 4.0, "high": 6.0},
                           "required_resources": []},
            insertion={"after_task_id": "T56"}))
        assert resp["finish_hours"]["p90"] == pytest.approx(resp["baseline_finish_hours"])
        assert resp["emergent_criticality"] == pytest.approx(0.0)

    def test_without_a_distribution_one_run_is_the_sample(self, adapter):
        resp = adapter.assess_insertion(_request(emergent_task={"duration_distribution": None}))
        assert resp["n_samples"] == 1 and resp["n_incomplete"] == 0 and resp["seed"] is None
        p = resp["planned_finish_hours"]
        assert resp["finish_hours"] == {"p50": p, "p80": p, "p90": p}
        assert any("only sample" in n for n in resp["notes"])

    @pytest.mark.parametrize("dist", [
        {"type": "empirical", "values": [10.0, 20.0, 30.0], "weights": [0.2, 0.5, 0.3]},
        {"type": "lognormal", "p50": 20.0, "p80": 26.0},
        {"type": "lognormal", "median": 20.0, "sigma": 0.2},
    ])
    def test_all_stage_d_forms_are_accepted(self, adapter, dist):
        resp = adapter.assess_insertion(_request(emergent_task={"duration_distribution": dist}))
        assert resp["finish_hours"]["p50"] is not None

    @pytest.mark.parametrize("over,err,match", [
        ({"outage_id": None}, ValueError, "outage_id"),
        ({"emergent_task": {"task_id": None}}, ValueError, "task_id"),
        ({"emergent_task": {"planned_duration_hours": None}}, ValueError, "planned_duration_hours"),
        ({"emergent_task": {"planned_duration_hours": -1}}, ValueError, "planned_duration_hours"),
        # DACKAR's contract requires a positive duration.
        ({"emergent_task": {"planned_duration_hours": 0.0}}, ValueError, "must be > 0"),
        ({"emergent_task": {"task_id": "T11"}}, ValueError, "already exists"),
        ({"insertion": {"after_task_id": "NOPE"}}, KeyError, "NOPE"),
        ({"insertion": {"lead_hours": -2}}, ValueError, "lead_hours"),
        ({"n_samples": 0}, ValueError, "n_samples"),
        ({"n_samples": True}, ValueError, "n_samples"),
        ({"n_samples": 2.5}, ValueError, "n_samples"),
        ({"emergent_task": {"duration_distribution": {"type": "beta"}}}, ValueError, "beta"),
        ({"emergent_task": {"planned_duration_hours": float("nan")}}, ValueError, "finite"),
        ({"emergent_task": {"planned_duration_hours": float("inf")}}, ValueError, "finite"),
        ({"emergent_task": {"planned_duration_hours": "20"}}, ValueError, "number"),
        ({"emergent_task": {"planned_duration_hours": True}}, ValueError, "number"),
        ({"insertion": {"lead_hours": float("nan")}}, ValueError, "finite"),
        ({"insertion": {"lead_hours": float("inf")}}, ValueError, "finite"),
        ({"emergent_task": {"required_resources": [{"skill_type": "MECH", "crew_count": 0}]}},
         ValueError, "crew_count"),
        ({"emergent_task": {"required_resources": [{"skill_type": "MECH", "crew_count": -3}]}},
         ValueError, "crew_count"),
        ({"emergent_task": {"required_resources": [{"skill_type": "MECH", "crew_count": 2.7}]}},
         ValueError, "crew_count"),
    ])
    def test_malformed_requests_raise(self, adapter, over, err, match):
        with pytest.raises(err, match=match):
            adapter.assess_insertion(_request(**over))


class TestEarliestStart:
    """``insertion.earliest_start_hours`` holds the job until it can start."""

    @staticmethod
    def _planned(adapter, **insertion):
        req = _request(insertion=insertion, emergent_task={"duration_distribution": None})
        return adapter.assess_insertion(req)

    def test_the_job_waits_for_its_start(self, adapter):
        # T11 -> job (20 h) -> END (1 h in this plan): held until 400 h, the
        # plan finishes at 421 h.
        resp = self._planned(adapter, earliest_start_hours=400.0)
        assert resp["planned_finish_hours"] == pytest.approx(421.0)
        assert resp["finish_hours"]["p50"] == pytest.approx(421.0)
        assert any("cannot start before 400 h" in n for n in resp["notes"])

    def test_the_lead_time_runs_from_it(self, adapter):
        resp = self._planned(adapter, earliest_start_hours=400.0, lead_hours=4.0)
        assert resp["planned_finish_hours"] == pytest.approx(425.0)
        assert any("lead time runs from then" in n for n in resp["notes"])

    def test_sampled_finishes_wait_too(self, adapter):
        resp = adapter.assess_insertion(_request(insertion={"earliest_start_hours": 400.0}))
        # Three-point 10 / 20 / 40 h after 400 h, then END's hour.
        assert resp["finish_hours"]["p50"] == pytest.approx(421.0)
        assert resp["finish_hours"]["p90"] == pytest.approx(441.0)

    def test_an_earlier_start_changes_nothing(self, adapter):
        free = self._planned(adapter)
        early = self._planned(adapter, earliest_start_hours=1.0)
        zero = self._planned(adapter, earliest_start_hours=0.0)
        assert early["planned_finish_hours"] == pytest.approx(free["planned_finish_hours"])
        assert zero["planned_finish_hours"] == pytest.approx(free["planned_finish_hours"])
        assert not any("cannot start before" in n for n in zero["notes"])
        # T11 finishes long after 1 h, so the earliest start does not bind.
        assert not any("cannot start before" in n for n in early["notes"])

    def test_it_is_noted_only_when_it_binds(self, adapter):
        # After START the job could start at 0 h, so 5 h holds it.
        binding = self._planned(adapter, after_task_id=None, earliest_start_hours=5.0)
        assert any("cannot start before 5 h" in n for n in binding["notes"])
        starts = self._starts(adapter)
        t11 = adapter._plan_pert("RF-22", "working").task_to_activity["T11"]
        t11_finish = starts["T11"] + float(t11.duration)
        below = self._planned(adapter, earliest_start_hours=t11_finish - 1.0)
        assert not any("cannot start before" in n for n in below["notes"])
        above = self._planned(adapter, earliest_start_hours=t11_finish + 1.0)
        assert any("cannot start before" in n for n in above["notes"])

    @pytest.mark.parametrize("value", [1e4, 1e6, 1e9, float(2 ** 63)])
    def test_a_start_past_the_horizon_is_an_error(self, adapter, value):
        # The demo's last availability period ends at 432 h.
        with pytest.raises(ValueError, match="horizon|latest date"):
            self._planned(adapter, earliest_start_hours=value)

    def test_a_start_inside_the_horizon_is_accepted(self, adapter):
        resp = self._planned(adapter, earliest_start_hours=431.0)
        assert resp["baseline_finish_hours"] == pytest.approx(319.0)

    def test_the_plan_of_record_order_waits_for_it(self, adapter):
        # After T01 (finishes early) but held until 200 h: the job joins the
        # dispatch order at 200 h, not at T01's finish, so planned work that
        # starts before 200 h keeps its place ahead of it.
        req = _request(insertion={"after_task_id": "T01", "before_task_id": None,
                                  "earliest_start_hours": 200.0},
                       emergent_task={"duration_distribution": None})
        captured = {}
        orig = LogosScheduleAdapter._plan_with_job

        def spy(self, *a, **kw):
            captured["pert"] = orig(self, *a, **kw)
            return captured["pert"]

        LogosScheduleAdapter._plan_with_job = spy
        try:
            adapter.assess_insertion(req)
        finally:
            LogosScheduleAdapter._plan_with_job = orig
        prio = captured["pert"].priorities
        starts = self._starts(adapter)
        assert starts["T01"] + 50.0 < 200.0  # T01 really finishes long before
        before = [t for t, h in starts.items() if h is not None and h < 200.0]
        after = [t for t, h in starts.items() if h is not None and h > 200.0]
        assert before and after
        assert all(prio[t] > prio["EA::ACT-1"] for t in before)
        assert all(prio[t] < prio["EA::ACT-1"] for t in after)

    @staticmethod
    def _starts(adapter):
        from CPM.dackar_adapter import _start_hours
        plan = adapter._plan_pert("RF-22", "working")
        baseline, _ = adapter._schedule_baseline(plan, "RF-22")
        return _start_hours(baseline)

    @pytest.mark.parametrize("value,match", [
        (-1.0, "earliest_start_hours must be >= 0"),
        (float("nan"), "earliest_start_hours"),
        ("30", "earliest_start_hours"),
        (True, "earliest_start_hours"),
    ])
    def test_bad_values_raise(self, adapter, value, match):
        with pytest.raises(ValueError, match=match):
            adapter.assess_insertion(_request(insertion={"earliest_start_hours": value}))


class TestPlannedSchedule:

    @pytest.mark.parametrize("rule,finish", [("", 319.0), ("grpw", None)])
    def test_it_is_the_baseline_the_impact_is_measured_against(self, rule, finish):
        # With 'grpw' the plan-of-record baseline differs from a plain run
        # with the rule (9 tasks start at other times), so this also checks
        # that the planned schedule is that baseline, not a fresh run.
        adapter = LogosScheduleAdapter({"RF-22": NPP_OUTAGE}, priority_rule=rule)
        sched = adapter.planned_schedule("RF-22", "working")
        resp = adapter.assess_insertion(_request())
        assert sched["finish_hours"] == pytest.approx(resp["baseline_finish_hours"])
        if finish is not None:
            assert sched["finish_hours"] == finish
        starts = TestEarliestStart._starts(adapter)
        assert {"START", "END", "T01", "T11"} <= set(sched["tasks"])
        for task_id, times in sched["tasks"].items():
            assert times["start_hours"] == pytest.approx(starts[task_id])
            assert times["start_hours"] <= times["finish_hours"] <= sched["finish_hours"]
        json.dumps(sched, allow_nan=False)

    def test_durations_match_the_plan(self, adapter, plan_json):
        sched = adapter.planned_schedule("RF-22")
        for task in plan_json["tasks"][:10]:
            t = sched["tasks"][task["task_id"]]
            assert t["finish_hours"] - t["start_hours"] == pytest.approx(task["duration"])

    def test_unknown_outage_raises(self, adapter):
        with pytest.raises(KeyError):
            adapter.planned_schedule("NOPE")

    def test_grpw_baseline_differs_from_a_plain_run(self):
        # Guards the test above: if the two schedules were the same it could
        # not tell them apart.
        adapter = LogosScheduleAdapter({"RF-22": NPP_OUTAGE}, priority_rule="grpw")
        sched = adapter.planned_schedule("RF-22")
        plain = adapter._plan_pert("RF-22", "working").clone_for_analysis()
        plain.calculateScheduleWithResources(adapter.sgs, priority_rule="grpw")
        t0 = plain.startTime
        differ = [n for n, a in plain.task_to_activity.items()
                  if abs((a.startTime - t0).total_seconds() / 3600.0
                         - sched["tasks"][n]["start_hours"]) > 1e-6]
        assert differ


def test_a_start_the_calendar_cannot_hold_is_an_error():
    # A plan without availability periods has no horizon; the date limit
    # still gives a ValueError, not an OverflowError.
    from datetime import datetime
    from types import SimpleNamespace
    from CPM.dackar_adapter import _check_within_horizon
    plan = SimpleNamespace(startTime=datetime(2025, 4, 7), crew_pool=None,
                           equipment_pool=None, location_pool=None)
    _check_within_horizon(plan, 1e5)
    with pytest.raises(ValueError, match="latest date"):
        _check_within_horizon(plan, 1e9)


class TestPlanVersions:
    """Unknown versions raise; a baseline served from the working plan is said."""

    @pytest.mark.parametrize("call", ["load", "planned_schedule", "assess_insertion"])
    def test_an_unknown_version_raises(self, adapter, call):
        with pytest.raises(ValueError, match="version 'nope'"):
            if call == "load":
                adapter.load("RF-22", "nope")
            elif call == "planned_schedule":
                adapter.planned_schedule("RF-22", "nope")
            else:
                adapter.assess_insertion({**_no_samples(), "schedule_version": "nope"})

    def test_an_explicit_version_key_is_served(self):
        ad = LogosScheduleAdapter({("RF-22", "nope"): NPP_OUTAGE})
        assert ad.planned_schedule("RF-22", "nope")["finish_hours"] == pytest.approx(319.0)

    def test_a_baseline_fallback_is_logged_by_planned_schedule(self, adapter, caplog):
        with caplog.at_level("WARNING", logger="CPM.dackar_adapter"):
            adapter.planned_schedule("RF-22", "baseline")
        assert any("'baseline'" in r.getMessage() for r in caplog.records)

    def test_dackars_baseline_fallback_reaches_later_responses(self):
        # Stage E loads 'baseline' with load(), then asks for the 'working'
        # version: the response says the baseline was the working plan.
        ad = LogosScheduleAdapter({"RF-22": NPP_OUTAGE})
        fresh = ad.assess_insertion(_no_samples())
        assert not any("No 'baseline' plan" in n for n in fresh["notes"])
        ad.load("RF-22", "baseline")
        resp = ad.assess_insertion(_no_samples())
        assert any("No 'baseline' plan is configured for 'RF-22'" in n for n in resp["notes"])
        keyed = LogosScheduleAdapter({("RF-22", "baseline"): NPP_OUTAGE, "RF-22": NPP_OUTAGE})
        keyed.load("RF-22", "baseline")
        assert not any("No 'baseline' plan" in n
                       for n in keyed.assess_insertion(_no_samples())["notes"])


class TestContractVersionAndShifts:

    def test_response_reports_its_version_and_day(self, adapter):
        resp = adapter.assess_insertion(_request(contract_version=CONTRACT_VERSION))
        assert resp["contract_version"] == CONTRACT_VERSION == "1.2"
        assert resp["working_hours_per_day"] == 24
        assert not any("contract version" in n or "h a day" in n for n in resp["notes"])

    def test_another_major_version_is_noted(self, adapter):
        resp = adapter.assess_insertion(_request(contract_version="2.0"))
        assert any("contract version 2.0" in n for n in resp["notes"])

    @pytest.mark.parametrize("value", [1.1, 2, ["1"], "", "v1", "1", "1.2.3", "1.x", " 1.2"])
    def test_a_malformed_version_raises(self, adapter, value):
        with pytest.raises(ValueError, match="contract_version"):
            adapter.assess_insertion(_request(contract_version=value))

    def test_a_short_working_day_is_reported_not_noted(self, plan_json):
        # DACKAR's Stage E notes it (it compares its two baselines), so the
        # adapter only reports the day.
        plan = copy.deepcopy(plan_json)
        plan["outage"]["working_hours_per_day"] = 12
        resp = LogosScheduleAdapter({"RF-22": plan}).assess_insertion(
            _request(emergent_task={"duration_distribution": None}))
        assert resp["working_hours_per_day"] == 12
        assert not any("h a day" in n for n in resp["notes"])

    @pytest.mark.parametrize("calendar,noted", [
        ({"hours_per_day": 8, "hours_per_week": 40, "conversion": "continuous"}, "4.2 times"),
        ({"hours_per_day": 10, "conversion": "continuous"}, "2.4 times"),
        ({"hours_per_day": 8, "hours_per_week": 40, "conversion": "elapsed"}, None),
        ({"hours_per_day": 24, "hours_per_week": 168, "conversion": "continuous"}, None),
        (None, None),
    ])
    def test_a_source_calendar_kept_as_working_hours_is_noted(self, plan_json, calendar, noted):
        plan = copy.deepcopy(plan_json)
        if calendar is not None:
            plan["outage"]["source_calendar"] = {"name": "Day shift", **calendar}
        resp = LogosScheduleAdapter({"RF-22": plan}).assess_insertion(
            _request(emergent_task={"duration_distribution": None}))
        found = [n for n in resp["notes"] if "converted from a schedule" in n]
        if noted:
            assert len(found) == 1 and noted in found[0]
        else:
            assert not found


class TestPlansThatCannotFinish:

    def test_some_samples_not_finishing_are_counted(self, adapter, monkeypatch):
        import numpy as np
        import CPM.dackar_adapter as mod
        real = mod.run_monte_carlo

        def three_never_finish(*a, **k):
            res = real(*a, **k)
            res.finish_hours = np.array(res.finish_hours, dtype=float)
            res.finish_hours[:3] = np.inf
            res.n_incomplete = 3
            return res

        monkeypatch.setattr(mod, "run_monte_carlo", three_never_finish)
        resp = adapter.assess_insertion(_request(n_samples=10))
        assert resp["n_samples"] == 10 and resp["n_incomplete"] == 3
        assert any("3 of 10 samples could not finish" in n for n in resp["notes"])
        json.dumps(resp, allow_nan=False)

    @pytest.mark.parametrize("dist", [None, {"type": "three_point", "low": 10.0, "mid": 20.0,
                                             "high": 40.0}])
    def test_a_job_that_can_never_start_has_no_finish(self, adapter, dist):
        # 999 mechanics: the plan never has that many, so the job never starts.
        resp = adapter.assess_insertion(_request(emergent_task={
            "duration_distribution": dist,
            "required_resources": [{"skill_type": "MECH", "crew_count": 999}]}))
        assert resp["planned_finish_hours"] is None
        assert resp["finish_hours"] == {"p50": None, "p80": None, "p90": None}
        assert resp["n_incomplete"] == resp["n_samples"] >= 1
        assert resp["emergent_criticality"] == 0.0
        assert resp["probability_of_meeting_baseline"] == 0.0
        assert not any("earlier than the baseline" in n for n in resp["notes"])
        assert any("there is no planned finish" in n for n in resp["notes"])
        json.dumps(resp, allow_nan=False)

    def test_a_plan_that_cannot_finish_without_the_job_is_an_error(self, plan_json):
        broken = copy.deepcopy(plan_json)
        task = next(t for t in broken["tasks"] if t.get("required_resources"))
        task["required_resources"][0]["crew_count"] = 50
        ad = LogosScheduleAdapter({"RF-22": broken})
        with pytest.raises(ValueError, match="cannot finish even without the emergent job"):
            ad.assess_insertion(_request())


class TestInsertionPoint:

    def test_no_successor_means_before_end(self, adapter):
        a = adapter.assess_insertion(_request(
            emergent_task={"duration_distribution": None, "planned_duration_hours": 30.0},
            insertion={"after_task_id": "T11", "before_task_id": None}))
        b = adapter.assess_insertion(_request(
            emergent_task={"duration_distribution": None, "planned_duration_hours": 30.0},
            insertion={"after_task_id": "T11", "before_task_id": "END"}))
        assert a["planned_finish_hours"] == b["planned_finish_hours"]
        assert a["emergent_criticality"] == b["emergent_criticality"]

    def test_a_job_that_delays_the_finish_is_on_the_chain(self, adapter):
        # T11 with no successor used to leave the job off the path to END: the
        # finish moved while the criticality read 0.
        resp = adapter.assess_insertion(_request(
            emergent_task={"duration_distribution": None, "planned_duration_hours": 200.0},
            insertion={"after_task_id": "T11", "before_task_id": None}))
        assert resp["planned_finish_hours"] > resp["baseline_finish_hours"]
        assert resp["emergent_criticality"] == 1.0

    def test_no_predecessor_means_after_start(self, adapter):
        resp = adapter.assess_insertion(_request(
            emergent_task={"duration_distribution": None, "planned_duration_hours": 4.0,
                           "required_resources": []},
            insertion={"after_task_id": None, "before_task_id": "END"}))
        assert resp["planned_finish_hours"] == pytest.approx(resp["baseline_finish_hours"])

    @pytest.mark.parametrize("after,before,match", [
        ("END", None, "after 'END'"),
        ("END", "END", "after 'END'"),
        (None, "START", "before 'START'"),
        ("T11", "START", "before 'START'"),
        ("T11", "T11", "both 'T11'"),
    ])
    def test_impossible_insertion_points_raise(self, adapter, after, before, match):
        with pytest.raises(ValueError, match=match):
            adapter.assess_insertion(_request(
                insertion={"after_task_id": after, "before_task_id": before}))

    def test_an_insertion_that_makes_a_loop_raises(self, adapter):
        # T09 -> T10: inserting after T10 and before T09 closes a loop.
        with pytest.raises(ValueError, match="loop|cycle"):
            adapter.assess_insertion(_request(
                emergent_task={"duration_distribution": None},
                insertion={"after_task_id": "T10", "before_task_id": "T09"}))

    @pytest.mark.parametrize("over", [
        {},
        {"emergent_task": {"duration_distribution": None}},
        {"emergent_task": {"required_resources": [{"skill_type": "MECH", "crew_count": 999}]}},
        {"emergent_task": {"duration_distribution": None,
                           "required_resources": [{"skill_type": "MECH", "crew_count": 999}]}},
        {"insertion": {"after_task_id": "T36", "before_task_id": "T38"}},
        {"insertion": {"lead_hours": 6.0}},
    ])
    def test_every_value_is_finite_or_null(self, adapter, over):
        resp = adapter.assess_insertion(_request(**over))
        json.dumps(resp, allow_nan=False)
        assert isinstance(resp["n_samples"], int) and resp["n_samples"] >= 1
        assert isinstance(resp["n_incomplete"], int)
        assert 0 <= resp["n_incomplete"] <= resp["n_samples"]
        assert isinstance(resp["emergent_criticality"], float)
        assert 0.0 <= resp["emergent_criticality"] <= 1.0
        assert 0.0 <= resp["probability_of_meeting_baseline"] <= 1.0
        assert resp["baseline_finish_hours"] > 0
        for value in [resp["planned_finish_hours"], *resp["finish_hours"].values()]:
            assert value is None or (isinstance(value, float) and value > 0)


# ---------------------------------------------------------------------------
# Plan of record: the baseline sequence is kept when a job is inserted
# ---------------------------------------------------------------------------

def _no_samples(**task):
    return _request(emergent_task={"duration_distribution": None, **task})


class TestPlanOfRecordOrder:

    def test_priorities_follow_baseline_starts(self):
        prio = _plan_order_priorities({"A": 0.0, "B": 5.0, "C": 5.0, "D": None},
                                      {"B": 0.2, "C": 0.9}, {"X": 5.0})
        order = sorted(prio, key=prio.get, reverse=True)
        # Same start: the rule's priority breaks the tie, the joined job comes
        # after the planned work starting at its ready hour, never-started last.
        assert order == ["A", "C", "B", "X", "D"]
        assert len(set(prio.values())) == len(prio)
        assert all(0.0 < v <= 1.0 for v in prio.values())

    def test_response_records_the_order(self, adapter):
        assert adapter.assess_insertion(_no_samples())["priority_order"] == "plan_of_record"
        per_sample = LogosScheduleAdapter({"RF-22": NPP_OUTAGE}, priority_policy="per_sample")
        assert per_sample.assess_insertion(_no_samples())["priority_order"] == "reranked"

    @pytest.mark.parametrize("after,before", [("T42", "END"), ("T36", "T38"), ("T01", "T02"),
                                              ("T09", "T10"), ("T30", "T11")])
    def test_a_job_that_takes_nothing_leaves_the_plan(self, adapter, after, before):
        resp = adapter.assess_insertion(_request(
            emergent_task={"duration_distribution": None, "planned_duration_hours": 0.001,
                           "required_resources": []},
            insertion={"after_task_id": after, "before_task_id": before}))
        # 0.001 h (a duration must be positive) moves the finish by that much
        # at most.
        assert resp["planned_finish_hours"] == pytest.approx(resp["baseline_finish_hours"],
                                                             abs=0.0015)

    def test_inserted_job_cannot_reshuffle_the_plan(self, adapter):
        # Regression: re-ranking every task after inserting this job (22.5 h,
        # 2 mechanics, after T42) let it reshuffle the default rule's tied
        # priorities, and the "impact" came out 81 h *earlier* than the plan.
        resp = adapter.assess_insertion(_request(
            emergent_task={"duration_distribution": None, "planned_duration_hours": 22.5},
            insertion={"after_task_id": "T42", "before_task_id": "END"}))
        assert resp["planned_finish_hours"] >= resp["baseline_finish_hours"]
        assert not any("finishes" in n and "earlier" in n for n in resp["notes"])

    def test_no_insertion_point_finishes_before_the_baseline(self, adapter):
        plan = adapter.build(adapter.load("RF-22"))
        for act in plan.forwardDict:
            if act.name in ("START", "END"):
                continue
            before = plan.forwardDict[act][0].name
            resp = adapter.assess_insertion(_request(
                emergent_task={"duration_distribution": None, "planned_duration_hours": 12.0},
                insertion={"after_task_id": act.name, "before_task_id": before}))
            assert resp["planned_finish_hours"] >= resp["baseline_finish_hours"] - 1e-9, act.name

    def test_a_lagged_link_keeps_its_lag(self, adapter):
        # T09 -> T10 carries a 6 h lag: a 1 h job on that link must not let
        # T10 start before the lag has run (it used to finish 5 h early).
        resp = adapter.assess_insertion(_request(
            emergent_task={"duration_distribution": None, "planned_duration_hours": 1.0,
                           "required_resources": []},
            insertion={"after_task_id": "T09", "before_task_id": "T10"}))
        assert resp["planned_finish_hours"] == pytest.approx(resp["baseline_finish_hours"])

    def test_an_earlier_finish_is_flagged(self, adapter, monkeypatch):
        real = Pert.calculateScheduleWithResources

        def schedule(self, *a, **k):
            res = real(self, *a, **k)
            if any(act.name == "EA::ACT-1" for act in self.forwardDict):
                # The plan with the job: pretend it finishes earlier.
                res = {**res, "scheduled_duration": res["scheduled_duration"] - 7.0}
            return res

        monkeypatch.setattr(Pert, "calculateScheduleWithResources", schedule)
        resp = adapter.assess_insertion(_request(
            emergent_task={"duration_distribution": None, "planned_duration_hours": 2.0,
                           "required_resources": []},
            insertion={"after_task_id": "T36", "before_task_id": "T38"}))
        assert resp["planned_finish_hours"] == pytest.approx(resp["baseline_finish_hours"] - 7.0)
        assert any("earlier than the baseline" in n for n in resp["notes"])


class TestInsertTask:

    @staticmethod
    def _edge(pert, a, b):
        acts = pert.task_to_activity
        return acts[b] in pert.forwardDict[acts[a]], acts[a] in pert.backwardDict[acts[b]]

    def test_plain_link_is_bypassed(self, adapter):
        pert = adapter.build(adapter.load("RF-22"))
        pert.insert_task({"task_id": "NEW", "duration": 2.0, "successors": ["T38"]},
                         after_task_id="T36", before_task_id="T38")
        assert self._edge(pert, "T36", "T38") == (False, False)
        assert self._edge(pert, "T36", "NEW") == (True, True)
        assert self._edge(pert, "NEW", "T38") == (True, True)

    def test_lagged_link_is_kept(self, adapter):
        pert = adapter.build(adapter.load("RF-22"))
        acts = pert.task_to_activity
        assert pert.lag_dict[(acts["T09"], acts["T10"])] == pytest.approx(6.0)
        es_before = pert.infoDict[acts["T10"]]["es"]
        pert.insert_task({"task_id": "NEW", "duration": 1.0, "successors": ["T10"]},
                         after_task_id="T09", before_task_id="T10")
        assert self._edge(pert, "T09", "T10") == (True, True)
        assert pert.nxgraph is None or pert.nxgraph.has_edge(acts["T09"], acts["T10"])
        pert.resetInfo()
        pert.generateInfo()
        assert pert.infoDict[acts["T10"]]["es"] == pytest.approx(es_before)


# ---------------------------------------------------------------------------
# End to end: DACKAR Stage E through the adapter (skipped without DACKAR)
# ---------------------------------------------------------------------------

class TestDackarContract:
    """Run only when DACKAR is importable: the copied keys and every kind of
    response the adapter gives must pass DACKAR's own response check."""

    @pytest.fixture()
    def engine_mod(self):
        return pytest.importorskip("dackar.outage.schedule_engine")

    def test_required_keys_match_dackar(self, engine_mod):
        assert tuple(engine_mod.RESPONSE_REQUIRED_KEYS) == RESPONSE_REQUIRED_KEYS

    def test_planned_schedule_passes_dackars_check(self, engine_mod, adapter):
        if not hasattr(engine_mod, "validate_planned_schedule"):
            pytest.skip("this DACKAR predates the planned-schedule method")
        assert isinstance(adapter, engine_mod.PlannedScheduleProvider)
        checked = engine_mod.validate_planned_schedule(adapter.planned_schedule("RF-22"))
        assert checked["finish_hours"] == pytest.approx(319.0)

    def test_contract_version_matches_dackar(self, engine_mod):
        if not hasattr(engine_mod, "CONTRACT_VERSION"):
            pytest.skip("this DACKAR predates contract versions")
        assert engine_mod.CONTRACT_VERSION == CONTRACT_VERSION

    @pytest.mark.parametrize("over", [
        {},
        {"emergent_task": {"duration_distribution": None}},
        {"emergent_task": {"required_resources": [{"skill_type": "MECH", "crew_count": 999}]}},
        {"emergent_task": {"duration_distribution": None,
                           "required_resources": [{"skill_type": "MECH", "crew_count": 999}]}},
        {"insertion": {"after_task_id": "T11", "before_task_id": None}},
        {"insertion": {"lead_hours": 6.0}},
        {"insertion": {"earliest_start_hours": 400.0, "lead_hours": 2.0}},
        {"contract_version": "1.1"},
    ])
    def test_every_response_passes_dackars_check(self, engine_mod, adapter, over):
        resp = adapter.assess_insertion(_request(**over))
        engine_mod.validate_response(resp)
        json.dumps(resp, allow_nan=False)


class TestDackarStageEEndToEnd:

    @pytest.fixture()
    def stage_e(self):
        stage_mod = pytest.importorskip("dackar.outage.stages.stage_e_schedule")
        engine_mod = pytest.importorskip("dackar.outage.schedule_engine")
        ad = LogosScheduleAdapter({"RF-22": NPP_OUTAGE})
        assert isinstance(ad, engine_mod.ScheduleImpactEngine)
        cfg = stage_mod.ScheduleImpactConfig(monte_carlo_runs=60, random_seed=3,
                                             baseline_schedule_version="")
        return stage_mod.ScheduleImpactAssessor(
            cfg, schedule_loader=ad.load, schedule_graph_builder=ad, schedule_engine=ad)

    @staticmethod
    def _inputs():
        ea = {"activity_id": "RCP1", "outage_id": "RF-22", "planned_duration_hours": 36.0,
              "actual_start": "2025-04-08T10:00:00", "discipline": "MECH", "crew_size": 2,
              "raw_description": "RCP-1 seal leak"}
        analogs = {"duration_distribution": {
            "p50_hours": 36.0, "p80_hours": 51.0, "p90_hours": 60.0,
            "confidence_tier": "data_supported", "distribution_type": "empirical",
            "sample_size": 5,
            "sampling_distribution": {"type": "three_point", "low": 28.0, "mid": 36.0,
                                      "high": 60.0, "probabilities": [0.3, 0.4, 0.3],
                                      "source": "historical_analogs", "n_observations": 5}}}
        return ea, {"outage_phase": "maintenance"}, analogs, {
            "run_id": "R-E2E", "started_at": "2025-04-08T10:00:00Z"}

    class _AfterT11:
        """Precomputed insertion point: after the RCS leak check (critical)."""
        after_task_id = "T11"
        insertion_on_cp = True

        @staticmethod
        def to_insertion_point():
            return {"emergent_task_id": "EA::RCP1", "after_task_id": "T11",
                    "before_task_id": "END", "outage_phase": "maintenance",
                    "proposed_start": None, "proposed_finish": None}

    def test_rcp_seal_leak_after_the_leak_check(self, stage_e):
        out = stage_e.assess(*self._inputs(), schedule_context=self._AfterT11())
        cp = out["cp_impact"]
        assert cp["method"] == METHOD
        assert cp["cpm_baseline_cp_hours"] == pytest.approx(238.0)
        assert cp["baseline_cp_hours"] == pytest.approx(319.0)
        assert cp["cp_drag_hours"] > 0
        assert cp["cp_sensitivity_score"] == pytest.approx(1.0)
        assert out["provenance"]["schedule_engine"] == ENGINE_NAME
        assert out["float_analysis"]["criticality_label"] == "critical"

    def test_insertion_with_float_has_no_resource_constrained_drag(self, stage_e):
        # Stage E's own insertion point for this start time has ~190 h of float.
        out = stage_e.assess(*self._inputs())
        assert out["float_analysis"]["criticality_label"] == "non_critical"
        assert out["cp_impact"]["cp_drag_hours"] == pytest.approx(0.0)
        assert out["cp_impact"]["method"] == METHOD
