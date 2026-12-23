"""
Tests for the P6 XER → PRISM plan converter (CPM.p6_to_prism).

* Round trip: the outage demo plan written as a P6 export
  (doc/demos/rcpsp/p6_import/make_npp_p6_export.py) converts back to
  doc/demos/rcpsp/outage_demo/npp_outage.json, apart from what P6 cannot hold,
  and the converted plan schedules exactly like the original.
* One test per conversion rule, on small inline exports.
"""
from __future__ import annotations

import importlib.util
import json
import logging
import sys
from datetime import datetime, timedelta

import pytest

from conftest import REPO_ROOT, SCHEMA_PATH
from CPM.p6_to_prism import (
    ConversionError,
    SiteMapping,
    convert_xer,
    main,
    read_xer,
)
from CPM.pert import Pert

_GENERATOR = REPO_ROOT / "doc" / "demos" / "rcpsp" / "p6_import" / "make_npp_p6_export.py"
_spec = importlib.util.spec_from_file_location("make_npp_p6_export", _GENERATOR)
fixture = importlib.util.module_from_spec(_spec)
_write_bytecode, sys.dont_write_bytecode = sys.dont_write_bytecode, True   # no __pycache__ in doc/
_spec.loader.exec_module(fixture)
sys.dont_write_bytecode = _write_bytecode

# ---------------------------------------------------------------------------
# Round trip
# ---------------------------------------------------------------------------


def _canonical(plan):
    """Drop what P6 cannot carry: limit reasons, and an explicit zero earliest start."""
    plan = json.loads(json.dumps(plan))
    for t in plan["tasks"]:
        if t.get("window_earliest_start_hours") == 0:
            t.pop("window_earliest_start_hours")
    for key in ("resources", "equipment"):
        for item in plan[key]:
            for period in item["availability_periods"]:
                period.pop("reason", None)
    return plan


@pytest.fixture(scope="module")
def npp():
    return convert_xer(fixture.XER_PATH, fixture.MAPPING_PATH, fixture.SUPPLEMENT_PATH,
                       project="UNIT2_RFO_SPRING")


class TestDemoRoundTrip:
    def test_gives_back_the_plan(self, npp):
        original = json.loads(fixture.PLAN_PATH.read_text(encoding="utf-8"))
        assert _canonical(npp.plan) == _canonical(original)

    def test_report_is_clean(self, npp):
        rep = npp.report
        assert rep.ok and not rep.warnings
        assert rep.encoding == "cp1252"
        assert rep.counts["activities"] == 68
        assert rep.counts["links"] == 89
        assert (rep.counts["crews"], rep.counts["equipment"], rep.counts["consumables"]) == (4, 3, 1)
        notes = {(i.category, tuple(i.items)) for i in rep.issues}
        assert ("activities", ("LOE-100",)) in notes
        assert ("resources", ("OUTAGE_MGR",)) in notes

    def test_limit_rows_before_the_outage_are_clipped(self, npp):
        crews = {r["skill_type"]: r for r in npp.plan["resources"]}
        assert crews["ELECTRICIAN"]["availability_periods"][0]["start_date"] == "2025-04-07T00:00:00"

    def test_needs_a_project_when_the_file_holds_two(self):
        with pytest.raises(ConversionError, match="UNIT1_RFO_FALL"):
            convert_xer(fixture.XER_PATH, fixture.MAPPING_PATH, fixture.SUPPLEMENT_PATH)
        with pytest.raises(ConversionError, match="not in the file"):
            convert_xer(fixture.XER_PATH, project="NOPE")

    def test_the_other_project_converts_on_its_own(self):
        r = convert_xer(fixture.XER_PATH, project="UNIT1_RFO_FALL")
        ids = [t["task_id"] for t in r.plan["tasks"]]
        assert ids == ["START", "U1-A100", "U1-A200", "U1-A300", "END"]
        assert r.plan["tasks"][1]["description"] == "Unit 1 breaker alignment — placeholder"
        mech = r.plan["resources"][0]
        assert mech["skill_type"] == "MECHANIC"
        assert mech["availability_periods"] == [{"start_date": "2025-10-06T00:00:00",
                                                 "end_date": "2025-10-28T23:59:59",
                                                 "available_count": 6}]

    def test_committed_fixture_is_up_to_date(self):
        assert fixture.main(["--check"]) == 0


# ---------------------------------------------------------------------------
# Inline exports
# ---------------------------------------------------------------------------

TASK_FIELDS = ["task_id", "proj_id", "wbs_id", "clndr_id", "task_type", "status_code", "task_code",
               "task_name", "target_drtn_hr_cnt", "remain_drtn_hr_cnt", "cstr_type", "cstr_date",
               "cstr_type2", "cstr_date2"]


def _task(p6_id, code, hours, *, ttype="TT_Task", status="TK_NotStart", remain=None, clndr="1",
          cstr=("", ""), cstr2=("", ""), wbs="10"):
    return [p6_id, "100", wbs, clndr, ttype, status, code, f"Activity {code}", str(hours),
            str(hours if remain is None else remain), cstr[0], cstr[1], cstr2[0], cstr2[1]]


def _write(tmp_path, tables, *, header=True, encoding="utf-8", name="t.xer"):
    lines = ["ERMHDR\t19.12\t2025-01-01\tProject\tadmin"] if header else []
    for tname, (fields, rows) in tables.items():
        lines += [f"%T\t{tname}", "%F\t" + "\t".join(fields)]
        lines += ["%R\t" + "\t".join(str(c) for c in row) for row in rows]
    lines.append("%E")
    path = tmp_path / name
    path.write_bytes(("\r\n".join(lines) + "\r\n").encode(encoding))
    return path


def _export(tmp_path, tasks, links=(), *, rsrc=(), rates=(), assign=(), calendars=None, extra=None,
            data_date="", **kw):
    tables = {
        "PROJECT": (["proj_id", "proj_short_name", "clndr_id", "plan_start_date", "plan_end_date",
                     "last_recalc_date"],
                    [["100", "OUT-1", "1", "2025-04-07 00:00", "2025-04-20 00:00", data_date]]),
        "CALENDAR": (["clndr_id", "clndr_name", "day_hr_cnt"],
                     calendars or [["1", "24x7", "24"], ["2", "Day shift", "10"]]),
        "PROJWBS": (["wbs_id", "proj_id", "parent_wbs_id", "proj_node_flag", "wbs_short_name"],
                    [["10", "100", "", "Y", "ROOT"], ["11", "100", "10", "N", "PKG_A"],
                     ["12", "100", "11", "N", "PKG_A_SUB"]]),
        "TASK": (TASK_FIELDS, tasks),
        "TASKPRED": (["task_pred_id", "task_id", "pred_task_id", "pred_type", "lag_hr_cnt"],
                     [[str(900 + i), s, p, t, lag] for i, (p, s, t, lag) in enumerate(links)]),
    }
    if rsrc:
        tables["RSRC"] = (["rsrc_id", "rsrc_short_name", "rsrc_name", "rsrc_type"], list(rsrc))
    if rates:
        tables["RSRCRATE"] = (["rsrc_rate_id", "rsrc_id", "max_qty_per_hr", "start_date"],
                              [[str(800 + i), *r] for i, r in enumerate(rates)])
    if assign:
        tables["TASKRSRC"] = (["taskrsrc_id", "task_id", "rsrc_id", "target_qty_per_hr", "target_qty",
                               "role_id"],
                              [[str(700 + i), *a, *([""] * (5 - len(a)))] for i, a in enumerate(assign)])
    tables.update(extra or {})
    return _write(tmp_path, tables, **kw)


def _tasks(result):
    return {t["task_id"]: t for t in result.plan["tasks"]}


def _issue(result, category, contains=""):
    return [i for i in result.report.issues if i.category == category and contains in i.message]


def _chain(*specs):
    return [_task(str(i + 1), code, h) for i, (code, h) in enumerate(specs)]


# ---------------------------------------------------------------------------
# Links
# ---------------------------------------------------------------------------

class TestLinks:
    def test_finish_to_start_with_lag(self, tmp_path):
        r = convert_xer(_export(tmp_path, _chain(("A", 4), ("B", 2)), [("1", "2", "PR_FS", "3")]))
        assert _tasks(r)["A"]["successors"] == [{"task_id": "B", "lag_hours": 3}]
        assert r.report.ok and not r.report.warnings

    @pytest.mark.parametrize("ltype", ["PR_SS", "PR_FF", "PR_SF", "SS"])
    def test_other_link_types_become_finish_to_start(self, tmp_path, ltype):
        r = convert_xer(_export(tmp_path, _chain(("A", 4), ("B", 2)), [("1", "2", ltype, "1")]))
        assert _tasks(r)["A"]["successors"] == [{"task_id": "B", "lag_hours": 1}]
        assert _issue(r, "links", "converted to finish-to-start")

    def test_other_link_types_can_be_dropped(self, tmp_path):
        r = convert_xer(_export(tmp_path, _chain(("A", 4), ("B", 2)), [("1", "2", "PR_SS", "0")]),
                        non_fs_links="drop")
        assert "B" not in _tasks(r)["A"]["successors"]
        assert _issue(r, "links", "left out")

    def test_other_link_types_can_be_refused(self, tmp_path):
        with pytest.raises(ConversionError, match="not finish-to-start"):
            convert_xer(_export(tmp_path, _chain(("A", 4), ("B", 2)), [("1", "2", "PR_FF", "0")]),
                        non_fs_links="error")

    def test_negative_lag_becomes_zero(self, tmp_path):
        r = convert_xer(_export(tmp_path, _chain(("A", 4), ("B", 2)), [("1", "2", "PR_FS", "-2")]))
        assert _tasks(r)["A"]["successors"] == ["B"]
        assert _issue(r, "links", "Negative lags")

    def test_duplicate_links_keep_the_largest_lag(self, tmp_path):
        r = convert_xer(_export(tmp_path, _chain(("A", 4), ("B", 2)),
                                [("1", "2", "PR_FS", "1"), ("1", "2", "PR_SS", "5")]))
        assert _tasks(r)["A"]["successors"] == [{"task_id": "B", "lag_hours": 5}]
        assert _issue(r, "links", "merged")

    def test_links_to_a_dropped_duplicate_are_reported_with_it(self, tmp_path):
        # A second "A" (P6 id 2) is left out; its link is not "another project".
        r = convert_xer(_export(tmp_path, [_task("1", "A", 4), _task("2", "A", 2), _task("3", "B", 1)],
                                [("2", "3", "PR_FS", "0")]))
        assert _issue(r, "activities", "left-out duplicate")[0].items == ["A->B"]
        assert not _issue(r, "links", "other projects")

    def test_links_to_other_projects_are_dropped(self, tmp_path):
        r = convert_xer(_export(tmp_path, _chain(("A", 4)), [("999", "1", "PR_FS", "0")]))
        assert _issue(r, "links", "other projects")

    def test_loop_is_an_error(self, tmp_path):
        r = convert_xer(_export(tmp_path, _chain(("A", 4), ("B", 2)),
                                [("1", "2", "PR_FS", "0"), ("2", "1", "PR_FS", "0")]))
        assert not r.report.ok
        items = _issue(r, "references", "reference checks")[0].items
        assert any("Circular dependency" in i for i in items)


# ---------------------------------------------------------------------------
# Activities, durations, calendars
# ---------------------------------------------------------------------------

class TestActivities:
    def test_start_and_end_added(self, tmp_path):
        r = convert_xer(_export(tmp_path, _chain(("A", 4), ("B", 2)), [("1", "2", "PR_FS", "0")]))
        t = _tasks(r)
        assert list(t) == ["START", "A", "B", "END"]
        assert t["START"]["successors"] == ["A"] and t["B"]["successors"] == ["END"]
        assert t["START"]["duration"] == pytest.approx(0.001)

    def test_start_and_end_optional(self, tmp_path):
        r = convert_xer(_export(tmp_path, _chain(("A", 4))), add_start_end=False)
        assert list(_tasks(r)) == ["A"]

    def test_milestones_and_level_of_effort(self, tmp_path):
        tasks = [_task("1", "M1", 0, ttype="TT_Mile"), _task("2", "A", 8),
                 _task("3", "LOE", 50, ttype="TT_LOE"), _task("4", "Z", 0)]
        r = convert_xer(_export(tmp_path, tasks, [("1", "2", "PR_FS", "0"), ("2", "3", "PR_SS", "0")]),
                        milestone_hours=0.01)
        t = _tasks(r)
        assert "LOE" not in t
        assert t["M1"]["duration"] == pytest.approx(0.01) and t["Z"]["duration"] == pytest.approx(0.01)
        assert _issue(r, "activities", "Milestones") and _issue(r, "activities", "no duration")
        assert _issue(r, "links", "left-out")
        assert not _issue(r, "links", "converted")

    def test_started_work_is_flagged_in_a_planning_conversion(self, tmp_path):
        tasks = [_task("1", "A", 10, status="TK_Complete", remain=0),
                 _task("2", "B", 10, status="TK_Active", remain=4), _task("3", "C", 10)]
        planned = convert_xer(_export(tmp_path, tasks))
        assert [_tasks(planned)[k]["duration"] for k in "ABC"] == [10, 10, 10]
        assert _issue(planned, "status", "duration_basis='remaining'")

    @pytest.mark.parametrize("mode", [None, "continuous"])
    def test_other_calendars_are_reported(self, tmp_path, mode):
        r = convert_xer(_export(tmp_path, [_task("1", "A", 10, clndr="2"), _task("2", "B", 5)]),
                        calendar=mode)
        assert r.plan["outage"]["working_hours_per_day"] == 24
        [issue] = _issue(r, "calendar")
        assert issue.items == ["A"] and "Day shift (10 h/day)" in issue.message
        # The project calendar is 24 x 7, so none is recorded.
        assert "source_calendar" not in r.plan["outage"]

    def test_a_short_project_calendar_does_not_gate_the_day(self, tmp_path):
        # PRISM's working day starts at midnight; an 8 h P6 calendar must not become one.
        # By default the hours are stretched to elapsed time instead.
        r = convert_xer(_export(tmp_path, [_task("1", "A", 10)], calendars=[["1", "5x8", "8"]]))
        assert r.plan["outage"]["working_hours_per_day"] == 24
        assert _tasks(r)["A"]["duration"] == pytest.approx(30)
        assert r.plan["outage"]["source_calendar"] == {"name": "5x8", "hours_per_day": 8,
                                                       "conversion": "elapsed"}
        [issue] = _issue(r, "calendar")
        assert issue.items == ["A"] and "stretched to elapsed time" in issue.message
        kept = convert_xer(_export(tmp_path, [_task("1", "A", 10)], calendars=[["1", "5x8", "8"]],
                                   name="k.xer"), calendar="continuous")
        assert _tasks(kept)["A"]["duration"] == 10
        assert kept.plan["outage"]["source_calendar"]["conversion"] == "continuous"
        [issue] = _issue(kept, "calendar")
        assert "around the clock" in issue.message

    def test_no_project_table(self, tmp_path):
        path = _write(tmp_path, {"TASK": (TASK_FIELDS, [_task("1", "A", 4)])})
        r = convert_xer(path, supplement={"outage": {"start_date": "2025-04-07",
                                                     "target_end_date": "2025-04-20"}})
        assert r.plan["outage"]["outage_id"] == "100"          # the numeric proj_id
        assert _issue(r, "project", "No PROJECT table")
        assert [t["task_id"] for t in r.plan["tasks"]] == ["START", "A", "END"]

    def test_a_project_chosen_by_its_numeric_id(self, tmp_path):
        r = convert_xer(_export(tmp_path, [_task("1", "A", 4)]), project="100")
        assert r.plan["outage"]["outage_id"] == "OUT-1"

    def test_excluded_task_types_can_be_set(self, tmp_path):
        tasks = [_task("1", "A", 4), _task("2", "B", 2, ttype="TT_LOE"), _task("3", "C", 1, ttype="TT_Rsrc")]
        default = _tasks(convert_xer(_export(tmp_path, tasks)))
        assert "B" not in default and "C" in default
        custom = _tasks(convert_xer(_export(tmp_path, tasks, name="c.xer"),
                                    {"excluded_task_types": ["TT_Rsrc"]}))
        assert "B" in custom and "C" not in custom

    def test_without_a_finish_date_limits_run_60_days(self, tmp_path):
        tables = {"PROJECT": (["proj_id", "proj_short_name", "plan_start_date"],
                              [["100", "OUT-1", "2025-04-07 00:00"]]),
                  "TASK": (TASK_FIELDS, [_task("1", "A", 4)]),
                  "RSRC": (["rsrc_id", "rsrc_short_name", "rsrc_type"], [["61", "MECH", "RT_Labor"]]),
                  "TASKRSRC": (["taskrsrc_id", "task_id", "rsrc_id", "target_qty_per_hr"],
                               [["1", "1", "61", "2"]])}
        r = convert_xer(_write(tmp_path, tables))
        assert r.plan["resources"][0]["availability_periods"][0]["end_date"] == "2025-06-06T00:00:00"
        assert _issue(r, "outage", "No target end date")

    def test_duplicate_ids_are_an_error(self, tmp_path):
        r = convert_xer(_export(tmp_path, [_task("1", "A", 4), _task("2", "A", 2)]))
        assert not r.report.ok and _issue(r, "activities", "Duplicate")

    def test_outage_section(self, tmp_path):
        r = convert_xer(_export(tmp_path, [_task("1", "A", 4)]))
        assert r.plan["outage"] == {"outage_id": "OUT-1", "start_date": "2025-04-07",
                                    "target_end_date": "2025-04-20", "working_hours_per_day": 24}


# ---------------------------------------------------------------------------
# Calendars
# ---------------------------------------------------------------------------

CALENDARS = (["clndr_id", "clndr_name", "day_hr_cnt", "week_hr_cnt"],
             [["1", "24x7", "24", "168"], ["2", "5x8", "8", "40"], ["3", "Day shift", "10", ""]])


class TestCalendars:
    TASKS = [_task("1", "A", 16, clndr="2"), _task("2", "B", 8), _task("3", "C", 12, clndr="3"),
             _task("4", "M", 0, ttype="TT_Mile", clndr="2")]
    LINKS = [("1", "2", "PR_FS", "8"), ("2", "3", "PR_FS", "8"), ("3", "4", "PR_FS", "0")]

    def _convert(self, tmp_path, **kw):
        return convert_xer(_export(tmp_path, self.TASKS, self.LINKS, extra={"CALENDAR": CALENDARS}),
                           **kw)

    def test_continuous_keeps_the_p6_hours(self, tmp_path):
        r = self._convert(tmp_path, calendar="continuous")
        t = _tasks(r)
        assert [t[k]["duration"] for k in "ABC"] == [16, 8, 12]
        assert t["A"]["successors"] == [{"task_id": "B", "lag_hours": 8}]
        assert r.plan["outage"]["working_hours_per_day"] == 24
        msgs = {tuple(i.items): i.message for i in _issue(r, "calendar")}
        assert set(msgs) == {("A",), ("C",)}                               # milestones are not listed
        assert "5x8 (8 h/day, 40 h/week)" in msgs[("A",)]
        assert "finish sooner than in P6" in msgs[("C",)]

    def test_elapsed_stretches_durations_and_lags(self, tmp_path):
        r = self._convert(tmp_path, calendar="elapsed")
        t = _tasks(r)
        assert t["A"]["duration"] == pytest.approx(16 * 168 / 40)          # by hours per week
        assert t["B"]["duration"] == 8                                     # 24 x 7
        assert t["C"]["duration"] == pytest.approx(12 * 24 / 10)           # by hours per day
        assert t["M"]["duration"] == pytest.approx(0.001)                  # milestones stay
        # A lag runs on the predecessor's calendar (P6's default).
        assert t["A"]["successors"] == [{"task_id": "B", "lag_hours": pytest.approx(8 * 4.2)}]
        assert t["B"]["successors"] == [{"task_id": "C", "lag_hours": 8}]
        msgs = {tuple(i.items): i.message for i in _issue(r, "calendar")}
        assert "x4.2" in msgs[("A",)] and "x2.4" in msgs[("C",)]

    def test_elapsed_keeps_crew_sizes(self, tmp_path):
        # Crew size from total work divides by working hours, not elapsed hours.
        for mode in ("continuous", "elapsed"):
            r = convert_xer(_export(tmp_path, [_task("1", "A", 16, clndr="2")], rsrc=RSRC[:1],
                                    assign=[["1", "61", "", "32"]], extra={"CALENDAR": CALENDARS}),
                            calendar=mode)
            assert _tasks(r)["A"]["required_resources"] == [{"skill_type": "MECH", "crew_count": 2}]

    def test_elapsed_replan_stretches_remaining_hours(self, tmp_path):
        tasks = [_task("1", "A", 16, clndr="2", status="TK_Active", remain=4)]
        r = convert_xer(_export(tmp_path, tasks, data_date="2025-04-08 00:00",
                                extra={"CALENDAR": CALENDARS}),
                        duration_basis="remaining", calendar="elapsed")
        assert _tasks(r)["A"]["duration"] == pytest.approx(4 * 4.2)

    def test_a_24x7_plan_reports_nothing(self, tmp_path):
        tasks = [_task("1", "A", 16), _task("2", "B", 8)]
        for mode in ("continuous", "elapsed"):
            r = convert_xer(_export(tmp_path, tasks, extra={"CALENDAR": CALENDARS}), calendar=mode)
            assert not _issue(r, "calendar") and _tasks(r)["A"]["duration"] == 16

    def test_supplement_hours_per_day_are_written_and_noted(self, tmp_path):
        r = self._convert(tmp_path, supplement={"outage": {"working_hours_per_day": 10}})
        assert r.plan["outage"]["working_hours_per_day"] == 10
        assert _issue(r, "calendar", "from the supplement")

    def test_unknown_mode(self, tmp_path):
        with pytest.raises(ValueError, match="calendar must be one of"):
            self._convert(tmp_path, calendar="workdays")

    def test_command_line(self, tmp_path):
        xer = _export(tmp_path, self.TASKS, self.LINKS, extra={"CALENDAR": CALENDARS})
        out = tmp_path / "plan.json"
        main([str(xer), "-o", str(out), "--calendar", "elapsed", "--no-validate"])
        tasks = {t["task_id"]: t for t in json.loads(out.read_text())["tasks"]}
        assert tasks["A"]["duration"] == pytest.approx(67.2)


class TestCalendarDefaults:
    """Elapsed by default; continuous when the supplement already gates the day."""

    SHORT = (["clndr_id", "clndr_name", "day_hr_cnt", "week_hr_cnt"], [["1", "5x8", "8", "40"]])

    def _export(self, tmp_path, tasks=None, end="2025-04-08 00:00", rates=(), name="s.xer",
                **kw):
        project = {"PROJECT": (["proj_id", "proj_short_name", "clndr_id", "plan_start_date",
                                "plan_end_date"], [["100", "OUT-1", "1", "2025-04-07 00:00", end]])}
        return _export(tmp_path, tasks or [_task("1", "A", 20), _task("2", "B", 20)],
                       [("1", "2", "PR_FS", "0")], rsrc=RSRC[:1] if rates else (), rates=rates,
                       assign=[["1", "61", "1"]] if rates else (),
                       extra={**project, "CALENDAR": self.SHORT}, name=name, **kw)

    def test_the_default_stretches_and_records_the_calendar(self, tmp_path):
        r = convert_xer(self._export(tmp_path))
        assert _tasks(r)["A"]["duration"] == pytest.approx(84)
        assert r.plan["outage"]["source_calendar"] == {
            "name": "5x8", "hours_per_day": 8, "hours_per_week": 40, "conversion": "elapsed"}
        assert r.report.ok, r.report.summary()      # the new field passes the schema

    def test_a_supplement_working_day_makes_continuous_the_default(self, tmp_path):
        r = convert_xer(self._export(tmp_path), supplement={"outage": {"working_hours_per_day": 8}})
        assert _tasks(r)["A"]["duration"] == 20
        assert r.plan["outage"]["source_calendar"]["conversion"] == "continuous"
        assert _issue(r, "calendar", "the default with a supplement working day")

    def test_elapsed_with_a_supplement_working_day_is_refused(self, tmp_path):
        with pytest.raises(ValueError, match="count the calendar twice"):
            convert_xer(self._export(tmp_path), calendar="elapsed",
                        supplement={"outage": {"working_hours_per_day": 8}})

    def test_a_24_hour_supplement_day_keeps_the_elapsed_default(self, tmp_path):
        r = convert_xer(self._export(tmp_path), supplement={"outage": {"working_hours_per_day": 24}})
        assert _tasks(r)["A"]["duration"] == pytest.approx(84)

    def test_the_command_line_defaults_to_elapsed(self, tmp_path):
        out = tmp_path / "plan.json"
        main([str(self._export(tmp_path)), "-o", str(out), "--no-validate"])
        tasks = {t["task_id"]: t for t in json.loads(out.read_text())["tasks"]}
        assert tasks["A"]["duration"] == pytest.approx(84)

    def test_limits_are_extended_for_the_stretched_work(self, tmp_path):
        rates = [["61", "2", "2025-04-07 00:00"]]
        kept = convert_xer(self._export(tmp_path, rates=rates), calendar="continuous")
        stretched = convert_xer(self._export(tmp_path, rates=rates, name="e.xer"))
        end = lambda r: datetime.fromisoformat(
            r.plan["resources"][0]["availability_periods"][-1]["end_date"])
        start = datetime(2025, 4, 7)
        # Written to the second.
        assert abs((end(stretched) - start) - (end(kept) - start) * 4.2) < timedelta(seconds=2)
        assert _issue(stretched, "calendar", "are extended to")
        # The 40 h chain fits the 48 h horizon, and stretched (168 h) it fits
        # the stretched one: no horizon warning either way.
        assert not _issue(kept, "outage", "runs past") and not _issue(stretched, "outage", "runs past")

    def test_location_periods_to_the_end_are_extended(self, tmp_path):
        locations = [{"location_id": "RB", "description": "Reactor building",
                      "availability_periods": [{"start_date": "2025-04-07T00:00:00",
                                                "end_date": "2025-04-08T23:59:59",
                                                "max_concurrent_tasks": 2}]},
                     {"location_id": "TB", "description": "Turbine building",
                      "availability_periods": [{"start_date": "2025-04-07T00:00:00",
                                                "end_date": "2025-04-07T12:00:00",
                                                "max_concurrent_tasks": 1}]}]
        r = convert_xer(self._export(tmp_path), supplement={"locations": locations})
        ends = {loc["location_id"]: loc["availability_periods"][-1]["end_date"]
                for loc in r.plan["locations"]}
        assert ends["TB"] == "2025-04-07T12:00:00"                 # ends before the outage does
        assert datetime.fromisoformat(ends["RB"]) > datetime(2025, 4, 15)
        assert _issue(r, "calendar", "Location periods")[0].items == ["RB"]

    def test_a_critical_path_past_the_limits_is_warned(self, tmp_path):
        long_chain = [_task("1", "A", 40), _task("2", "B", 40)]   # 80 h against a 48 h horizon
        r = convert_xer(self._export(tmp_path, long_chain, rates=[["61", "2", "2025-04-07 00:00"]]),
                        calendar="continuous")
        [w] = _issue(r, "outage", "runs past")
        assert "80 h" in w.message and "48 h" in w.message
        no_limits = convert_xer(self._export(tmp_path, long_chain, name="n.xer"),
                                calendar="continuous")
        assert not _issue(no_limits, "outage", "runs past")

    def test_a_deadline_the_critical_path_misses_is_warned(self, tmp_path):
        # Stretched, A (20 h on 5x8) finishes at 84 h, after its 50 h deadline.
        tasks = [_task("1", "A", 20, cstr=("CS_MEOB", "2025-04-09 02:00")), _task("2", "B", 20)]
        r = convert_xer(self._export(tmp_path, tasks))
        assert _issue(r, "constraints", "cannot be met")[0].items == ["A"]
        kept = convert_xer(self._export(tmp_path, tasks, name="k.xer"), calendar="continuous")
        assert not _issue(kept, "constraints", "cannot be met")

    def test_limit_rows_at_the_start_time_are_not_late(self, tmp_path):
        tables = _project("2025-04-07 07:00")
        at_start = convert_xer(_export(tmp_path, [_task("1", "A", 10)], rsrc=RSRC[:1],
                                       rates=[["61", "4", "2025-04-07 07:00"]],
                                       assign=[["1", "61", "2"]], extra=tables))
        assert not _issue(at_start, "resources", "start after the outage start")
        later = convert_xer(_export(tmp_path, [_task("1", "A", 10)], rsrc=RSRC[:1],
                                    rates=[["61", "4", "2025-04-07 09:00"]],
                                    assign=[["1", "61", "2"]], extra=tables, name="l.xer"))
        assert _issue(later, "resources", "start after the outage start")[0].items == [
            "MECH: none for the first 2 h"]

    def test_the_validator_does_not_log_to_the_console(self, tmp_path, caplog):
        with caplog.at_level("INFO", logger="CPM.validate_outage_data"):
            convert_xer(self._export(tmp_path))
        assert not [r for r in caplog.records if r.name == "CPM.validate_outage_data"]

    def test_holidays_on_a_24x7_calendar_are_reported(self, tmp_path):
        cal = (["clndr_id", "clndr_name", "day_hr_cnt", "week_hr_cnt", "clndr_data"],
               [["1", "24x7", "24", "168",
                 "(0||CalendarData()( (0||Exceptions()( (0||0(d|45757)()) ))))"]])
        r = convert_xer(_export(tmp_path, [_task("1", "A", 10)], extra={"CALENDAR": cal}))
        [w] = _issue(r, "calendar", "holidays")
        assert w.items == ["A"]
        plain = convert_xer(_export(tmp_path, [_task("1", "A", 10)], name="p.xer"))
        assert not _issue(plain, "calendar", "holidays")


# ---------------------------------------------------------------------------
# Re-plan from a mid-outage export
# ---------------------------------------------------------------------------

class TestReplan:
    """Day 3: A finished, B in progress with 4 h left, C waits for B, D for A."""

    TASKS = [_task("1", "A", 48, status="TK_Complete", remain=0),
             _task("2", "B", 30, status="TK_Active", remain=4), _task("3", "C", 10),
             _task("4", "D", 6, cstr=("CS_MSOA", "2025-04-10 06:00"))]
    LINKS = [("1", "2", "PR_FS", "0"), ("2", "3", "PR_FS", "0"), ("1", "4", "PR_FS", "0")]

    def _replan(self, tmp_path, **kw):
        return convert_xer(_export(tmp_path, self.TASKS, self.LINKS, data_date="2025-04-09 14:00"),
                           duration_basis="remaining", **kw)

    def test_overrides_for_finished_work_are_not_called_missing(self, tmp_path):
        r = self._replan(tmp_path, supplement={"task_overrides": {"A": {"blocks_tasks": []},
                                                                  "NOPE": {}}})
        assert _issue(r, "supplement", "finished activities")[0].items == ["A"]
        assert _issue(r, "supplement", "not in the export")[0].items == ["NOPE"]

    def test_starts_at_the_data_date_without_finished_work(self, tmp_path):
        r = self._replan(tmp_path)
        t = _tasks(r)
        assert r.plan["outage"]["start_date"] == "2025-04-09"
        assert "A" not in t
        assert t["B"]["duration"] == 4 and t["B"]["successors"] == ["C"]
        assert t["START"]["successors"] == ["B", "D"]
        assert t["START"]["window_earliest_start_hours"] == 14
        assert r.report.counts["links_satisfied"] == 2
        assert _issue(r, "status", "Finished activities left out")[0].items == ["A"]
        assert _issue(r, "status", "Re-plan from the P6 data date 2025-04-09 14:00")

    def test_constraints_are_measured_from_the_data_date_midnight(self, tmp_path):
        # Data date 14:00 on Apr 9: hours count from Apr 9 00:00, so 30, not 16.
        assert _tasks(self._replan(tmp_path))["D"]["window_earliest_start_hours"] == 30

    def test_without_start_end_every_source_waits_for_the_data_date(self, tmp_path):
        t = _tasks(self._replan(tmp_path, add_start_end=False))
        assert t["B"]["window_earliest_start_hours"] == 14
        assert t["D"]["window_earliest_start_hours"] == 30         # its own constraint is later
        assert "window_earliest_start_hours" not in t["C"]

    def test_out_of_sequence_progress_is_reported(self, tmp_path):
        tasks = [_task("1", "A", 8), _task("2", "B", 8, status="TK_Active", remain=2),
                 _task("3", "C", 8, status="TK_Complete", remain=0)]
        r = convert_xer(_export(tmp_path, tasks, [("1", "2", "PR_FS", "0"), ("1", "3", "PR_FS", "0")],
                                data_date="2025-04-08 00:00"), duration_basis="remaining")
        assert _issue(r, "links", "Out-of-sequence")[0].items == ["A->B", "A->C"]
        assert _tasks(r)["A"]["successors"] == ["B"]

    def test_normal_progress_is_not_out_of_sequence_in_a_planned_conversion(self, tmp_path):
        # A finished, B in progress after it: normal progress, no warning.
        tasks = [_task("1", "A", 8, status="TK_Complete", remain=0),
                 _task("2", "B", 8, status="TK_Active", remain=2)]
        r = convert_xer(_export(tmp_path, tasks, [("1", "2", "PR_FS", "0")]))
        assert not _issue(r, "links", "Out-of-sequence")
        # B started before A finished started: that is out of sequence.
        tasks = [_task("1", "A", 8), _task("2", "B", 8, status="TK_Complete", remain=0)]
        r = convert_xer(_export(tmp_path, tasks, [("1", "2", "PR_FS", "0")]))
        assert _issue(r, "links", "Out-of-sequence")[0].items == ["A->B"]

    def test_data_date_before_the_outage_start(self, tmp_path):
        tasks = [_task("1", "A", 8), _task("2", "B", 4)]
        r = convert_xer(_export(tmp_path, tasks, [("1", "2", "PR_FS", "0")], data_date="2025-03-28 16:00"),
                        duration_basis="remaining")
        assert r.plan["outage"]["start_date"] == "2025-04-07"
        assert "window_earliest_start_hours" not in _tasks(r)["START"]

    def test_needs_the_data_date(self, tmp_path):
        with pytest.raises(ConversionError, match="data date"):
            convert_xer(_export(tmp_path, self.TASKS, self.LINKS), duration_basis="remaining")

    def test_supplement_start_date_is_ignored(self, tmp_path):
        r = self._replan(tmp_path, supplement={"outage": {"start_date": "2025-04-01"}})
        assert r.plan["outage"]["start_date"] == "2025-04-09"
        assert _issue(r, "supplement", "start_date ignored")


def _udf_windows(values):
    """UDF tables giving activities (by P6 id) a time_windows text field 'TW'."""
    return {"UDFTYPE": (["udf_type_id", "table_name", "udf_type_label"], [["5", "TASK", "TW"]]),
            "UDFVALUE": (["udf_type_id", "fk_id", "udf_text"], [["5", k, v] for k, v in values.items()])}


TW_MAPPING = {"task_udfs": {"time_windows": "TW"}}

ASSIGN_FIELDS = ["taskrsrc_id", "task_id", "rsrc_id", "target_qty", "remain_qty", "act_reg_qty"]


class TestReplanRebasesHours:
    """The re-plan's plan starts 48 h after the first outage day (data date day 3, 14:00).

    Hours that the supplement and P6 user fields give from the first day move back 48 h.
    """

    TASKS, LINKS = TestReplan.TASKS, TestReplan.LINKS

    def _replan(self, tmp_path, *, udf=None, supplement=None, assign=None, **kw):
        extra = dict(_udf_windows(udf or {}))
        if assign is not None:
            extra["RSRC"] = (["rsrc_id", "rsrc_short_name", "rsrc_name", "rsrc_type"], [RSRC[2]])
            extra["TASKRSRC"] = (ASSIGN_FIELDS, [[str(700 + i), *a] for i, a in enumerate(assign)])
        return convert_xer(_export(tmp_path, self.TASKS, self.LINKS, data_date="2025-04-09 14:00",
                                   extra=extra), TW_MAPPING if udf else None, supplement,
                           duration_basis="remaining", **kw)

    def test_user_field_windows_move_to_the_data_date_day(self, tmp_path):
        r = self._replan(tmp_path, udf={"3": "10-20; 50-62; 70-90"})
        assert _tasks(r)["C"]["time_windows"] == [{"earliest": 22, "latest": 42}]
        [closed] = _issue(r, "status", "window closed before the data date")
        assert closed.items == ["C"] and "user field TW" in closed.message
        assert _issue(r, "status", "moved back 48 h")[0].items == ["C"]

    def test_a_moved_window_binds_in_the_schedule(self, tmp_path):
        # C waits for B (4 h from hour 14 → 18) and for its window (hour 70 on day 1 → 22).
        r = self._replan(tmp_path, udf={"3": "70-90"})
        path = tmp_path / "plan.json"
        path.write_text(json.dumps(r.plan), encoding="utf-8")
        logging.disable(logging.WARNING)
        try:
            pert = Pert.from_json_file(str(path), schema_path=SCHEMA_PATH)
            pert.generateInfo()
            pert.calculateScheduleWithResources()
        finally:
            logging.disable(logging.NOTSET)
        day3 = datetime(2025, 4, 9)
        starts = {a.returnName(): (a.returnAbsTimes()[0] - day3).total_seconds() / 3600
                  for a in pert.forwardDict}
        assert starts["B"] == pytest.approx(14, abs=0.01) and starts["C"] == pytest.approx(22)

    def test_every_window_closed(self, tmp_path):
        r = self._replan(tmp_path, udf={"3": "10-20"})
        assert "time_windows" not in _tasks(r)["C"]
        assert _issue(r, "status", "every window closed")[0].items == ["C"]

    def test_override_hours_move(self, tmp_path):
        r = self._replan(tmp_path, supplement={"task_overrides": {
            "C": {"window_earliest_start_hours": 60, "window_latest_finish_hours": 100},
            "B": {"window_latest_finish_hours": 50},
            "D": {"time_windows": [{"earliest": 40, "latest": 120}]}}})
        t = _tasks(r)
        assert (t["C"]["window_earliest_start_hours"], t["C"]["window_latest_finish_hours"]) == (12, 52)
        assert "window_latest_finish_hours" not in t["B"]
        assert _issue(r, "status", "finish-by hour already past")[0].items == ["B"]
        assert t["D"]["time_windows"] == [{"earliest": 0, "latest": 72}]
        assert t["D"]["window_earliest_start_hours"] == 30                 # from its P6 constraint

    def test_source_windows_wait_for_the_data_date(self, tmp_path):
        r = self._replan(tmp_path, udf={"2": "40-100"}, add_start_end=False,
                         supplement={"task_overrides": {"D": {"window_earliest_start_hours": 50}}})
        t = _tasks(r)
        assert t["B"]["time_windows"] == [{"earliest": 14, "latest": 52}]
        assert t["D"]["window_earliest_start_hours"] == 14         # 50 - 48, then the data date

    def test_a_planning_conversion_moves_nothing(self, tmp_path):
        r = convert_xer(_export(tmp_path, [_task("1", "A", 8)], extra=_udf_windows({"1": "70-90"})),
                        TW_MAPPING)
        assert _tasks(r)["A"]["time_windows"] == [{"earliest": 70, "latest": 90}]
        assert not _issue(r, "status")

    def test_a_data_date_before_the_outage_moves_nothing(self, tmp_path):
        tasks = [_task("1", "A", 8)]
        r = convert_xer(_export(tmp_path, tasks, data_date="2025-03-28 16:00",
                                extra=_udf_windows({"1": "70-90"})), TW_MAPPING,
                        duration_basis="remaining")
        assert _tasks(r)["A"]["time_windows"] == [{"earliest": 70, "latest": 90}]

    def test_stock_counts_deliveries_and_use(self, tmp_path):
        # A (finished) used 3; B (in progress) used 4 of 6; C still needs 1.
        r = self._replan(tmp_path, assign=[["1", "63", "3", "0", ""], ["2", "63", "6", "2", ""],
                                           ["3", "63", "1", "1", ""]],
                         supplement={"consumables": [{
                             "item_id": "SUIT", "description": "Suits", "total_quantity": 10,
                             "restocks": [{"delivery_hour": 30, "quantity": 5},
                                          {"delivery_hour": 70, "quantity": 4}]}]})
        [suit] = r.plan["consumables"]
        assert suit["total_quantity"] == 10 + 5 - 7
        assert suit["restocks"] == [{"delivery_hour": 22, "quantity": 4}]
        t = _tasks(r)
        assert t["B"]["required_consumables"] == [{"item_id": "SUIT", "quantity_needed": 2}]
        assert t["C"]["required_consumables"] == [{"item_id": "SUIT", "quantity_needed": 1}]
        note = _issue(r, "status", "Re-plan stock of SUIT")[0]
        assert note.items == ["A", "B"] and "10 + 5 delivered - 7 used so far = 8" in note.message
        assert r.report.ok

    def test_actual_quantities_come_first(self, tmp_path):
        r = self._replan(tmp_path, assign=[["1", "63", "3", "0", "5"]],
                         supplement={"consumables": [{"item_id": "SUIT", "description": "Suits",
                                                      "total_quantity": 10}]})
        assert r.plan["consumables"][0]["total_quantity"] == 5

    def test_work_with_nothing_left_to_use_needs_none(self, tmp_path):
        r = self._replan(tmp_path, assign=[["2", "63", "6", "0", ""]],
                         supplement={"consumables": [{"item_id": "SUIT", "description": "Suits",
                                                      "total_quantity": 10}]})
        assert "required_consumables" not in _tasks(r)["B"]
        assert r.plan["consumables"][0]["total_quantity"] == 4

    def test_used_up_stock(self, tmp_path):
        r = self._replan(tmp_path, assign=[["1", "63", "3", "0", ""], ["3", "63", "1", "1", ""]],
                         supplement={"consumables": [{"item_id": "SUIT", "description": "Suits",
                                                      "total_quantity": 2}]})
        assert 0 < r.plan["consumables"][0]["total_quantity"] < 1e-3
        [w] = _issue(r, "status", "used up at the data date")
        assert "1 more used than was there" in w.message and r.report.ok

    def test_use_without_supplement_stock(self, tmp_path):
        r = self._replan(tmp_path, assign=[["1", "63", "3", "0", ""]], supplement={"consumables": []})
        assert _issue(r, "status", "gives no stock for it")[0].items == ["A"]


def _task_table(rows, **columns):
    """A TASK table with extra columns, given as {column: {p6_id: value}}."""
    fields = TASK_FIELDS + list(columns)
    return {"TASK": (fields, [row + [columns[c].get(row[0], "") for c in columns] for row in rows])}


def _project(start="2025-04-07 00:00", data_date=""):
    return {"PROJECT": (["proj_id", "proj_short_name", "clndr_id", "plan_start_date", "plan_end_date",
                         "last_recalc_date"],
                        [["100", "OUT-1", "1", start, "2025-04-20 00:00", data_date]])}


class TestStartTime:
    def test_a_later_start_time_holds_back_the_first_work(self, tmp_path):
        r = convert_xer(_export(tmp_path, [_task("1", "A", 8), _task("2", "B", 4)], [("1", "2", "PR_FS", "0")],
                                extra=_project("2025-04-07 07:00")))
        t = _tasks(r)
        assert r.plan["outage"]["start_date"] == "2025-04-07"
        assert t["START"]["window_earliest_start_hours"] == 7
        assert "window_earliest_start_hours" not in t["B"]
        assert _issue(r, "outage", "starts at 07:00")

    def test_without_start_end_every_source_waits(self, tmp_path):
        tasks = [_task("1", "A", 8, cstr=("CS_MSOA", "2025-04-07 05:00")),
                 _task("2", "B", 4, cstr=("CS_MSOA", "2025-04-07 09:00"))]
        t = _tasks(convert_xer(_export(tmp_path, tasks, extra=_project("2025-04-07 07:00")),
                               add_start_end=False))
        assert (t["A"]["window_earliest_start_hours"], t["B"]["window_earliest_start_hours"]) == (7, 9)

    def test_a_midnight_start_adds_nothing(self, tmp_path):
        r = convert_xer(_export(tmp_path, [_task("1", "A", 8)]))
        assert "window_earliest_start_hours" not in _tasks(r)["START"]
        assert not _issue(r, "outage", "starts at")


class TestReplanLagsAfterFinishedWork:
    """Data date day 3, 14:00 (hour 14 of the plan). A finished at 10:00 that day; B is in progress."""

    TASKS = [_task("1", "A", 48, status="TK_Complete", remain=0),
             _task("2", "B", 30, status="TK_Active", remain=4), _task("3", "C", 10), _task("4", "D", 6)]
    ACTUALS = {"act_start_date": {"1": "2025-04-07 10:00", "2": "2025-04-09 00:00"},
               "act_end_date": {"1": "2025-04-09 10:00"}}

    def _replan(self, tmp_path, links, actuals=None, **kw):
        extra = _task_table(self.TASKS, **(self.ACTUALS if actuals is None else actuals))
        return convert_xer(_export(tmp_path, [], links, data_date="2025-04-09 14:00", extra=extra),
                           duration_basis="remaining", **kw)

    def test_a_finish_to_start_lag_still_holds(self, tmp_path):
        r = self._replan(tmp_path, [("1", "4", "PR_FS", "48"), ("1", "3", "PR_FS", "2")])
        t = _tasks(r)
        assert t["D"]["window_earliest_start_hours"] == 10 + 48
        assert "window_earliest_start_hours" not in t["C"]       # 10 + 2 is before the data date
        [note] = _issue(r, "links", "still hold")
        assert note.items == ["A->D FS+48h: from hour 58"]

    @pytest.mark.parametrize("ltype,lag,earliest", [
        ("PR_SS", "60", -38 + 60),        # from A's actual start (hour -38)
        ("PR_FF", "60", 10 + 60 - 6),     # D finishes 60 h after A finished
        ("PR_SF", "100", -38 + 100 - 6),
    ])
    def test_other_link_types(self, tmp_path, ltype, lag, earliest):
        t = _tasks(self._replan(tmp_path, [("1", "4", ltype, lag)]))
        assert t["D"]["window_earliest_start_hours"] == earliest

    def test_dropped_link_types_hold_nothing(self, tmp_path):
        t = _tasks(self._replan(tmp_path, [("1", "4", "PR_SS", "60")], non_fs_links="drop"))
        assert "window_earliest_start_hours" not in t["D"]

    def test_started_successors_are_left_alone(self, tmp_path):
        t = _tasks(self._replan(tmp_path, [("1", "2", "PR_FS", "48")]))
        assert "window_earliest_start_hours" not in t["B"]

    def test_no_actual_date(self, tmp_path):
        r = self._replan(tmp_path, [("1", "4", "PR_FS", "48")], actuals={})
        assert "window_earliest_start_hours" not in _tasks(r)["D"]
        assert _issue(r, "links", "no actual date")[0].items == ["A->D"]

    def test_the_release_moves_the_work_windows_too(self, tmp_path):
        r = self._replan(tmp_path, [("1", "4", "PR_FS", "48")], supplement={"task_overrides": {
            "D": {"time_windows": [{"earliest": 40, "latest": 100}, {"earliest": 110, "latest": 150}]}}})
        # Day-1 hours 40-100 and 110-150 are hours -8 to 52 and 62 to 102 of the re-plan.
        assert _tasks(r)["D"]["time_windows"] == [{"earliest": 62, "latest": 102}]
        assert _issue(r, "constraints", "close before the activity can start")[0].items == ["D"]

    def test_elapsed_stretches_the_lag(self, tmp_path):
        tasks = [_task("1", "A", 48, status="TK_Complete", remain=0, clndr="2"), _task("4", "D", 6)]
        extra = {**_task_table(tasks, **self.ACTUALS), "CALENDAR": CALENDARS}
        r = convert_xer(_export(tmp_path, [], [("1", "4", "PR_FS", "40")], data_date="2025-04-09 14:00",
                                extra=extra), duration_basis="remaining", calendar="elapsed")
        assert _tasks(r)["D"]["window_earliest_start_hours"] == pytest.approx(10 + 40 * 4.2)


class TestUnreadContent:
    def test_expected_finish_suspend_and_resource_dependent(self, tmp_path):
        tasks = [_task("1", "A", 8), _task("2", "B", 8, status="TK_Active", remain=4),
                 _task("3", "C", 8, ttype="TT_Rsrc")]
        r = convert_xer(_export(tmp_path, [], extra=_task_table(
            tasks, expect_end_date={"1": "2025-04-08 00:00"}, suspend_date={"2": "2025-04-07 04:00"})))
        msgs = {i.message.split(" (")[0].split(":")[0]: i.items for i in _issue(r, "activities")}
        assert msgs["Expected-finish dates are not read"] == ["A"]
        assert msgs["Suspended work"] == ["B"]
        assert msgs["Resource-dependent activities are scheduled as task-dependent"] == ["C"]

    def test_a_resume_date_without_a_suspend_date(self, tmp_path):
        r = convert_xer(_export(tmp_path, [], extra=_task_table(
            [_task("1", "A", 8)], resume_date={"1": "2025-04-08 00:00"})))
        assert _issue(r, "activities", "Resume dates without a suspend date")[0].items == ["A"]

    def test_resource_calendars_and_shifts(self, tmp_path):
        extra = {"CALENDAR": CALENDARS,
                 "RSRC": (["rsrc_id", "rsrc_short_name", "rsrc_name", "rsrc_type", "clndr_id", "shift_id"],
                          [["61", "MECH", "Mechanics", "RT_Labor", "2", ""],
                           ["62", "CRANE", "Polar crane", "RT_Equip", "1", "7"],
                           ["64", "IDLE", "Unused", "RT_Labor", "2", "7"]])}
        r = convert_xer(_export(tmp_path, [_task("1", "A", 8)], assign=[["1", "61", "2"], ["1", "62", "1"]],
                                extra=extra))
        assert _issue(r, "resources", "Resource calendar 5x8")[0].items == ["MECH"]
        assert _issue(r, "resources", "Shift-based limits")[0].items == ["CRANE"]

    def test_a_plain_export_reports_none_of_these(self, tmp_path):
        r = convert_xer(_export(tmp_path, [_task("1", "A", 8)], rsrc=RSRC[:1], assign=[["1", "61", "2"]]))
        assert not _issue(r, "activities", "not read") and not _issue(r, "resources", "not read")


class TestDamagedFiles:
    def test_a_truncated_export(self, tmp_path):
        lines = fixture.XER_PATH.read_bytes().split(b"\r\n")
        cut = next(i for i, ln in enumerate(lines) if ln.startswith(b"%T\tTASKPRED")) + 40
        path = tmp_path / "cut.xer"
        path.write_bytes(b"\r\n".join(lines[:cut]) + b"\r\n")
        r = convert_xer(path, fixture.MAPPING_PATH, fixture.SUPPLEMENT_PATH, project="UNIT2_RFO_SPRING")
        assert _issue(r, "file", "No %E end marker")

    def test_undecodable_bytes_are_counted(self, tmp_path):
        path = _export(tmp_path, [_task("1", "A", 4)])
        raw = path.read_bytes().replace(b"Activity A", b"Activity \x81A\x9d")   # undefined in cp1252
        path.write_bytes(raw)
        r = convert_xer(path)
        assert r.report.encoding == "cp1252"
        assert _issue(r, "file", "2 byte(s) do not decode as cp1252")
        clean = convert_xer(_export(tmp_path, [_task("1", "A", 4)], name="ok.xer"))
        assert not _issue(clean, "file", "do not decode")

    def test_the_encoding_can_be_given(self, tmp_path):
        path = _export(tmp_path, [_task("1", "A", 4)])
        path.write_bytes(path.read_bytes().replace(b"Activity A", "Aktivität A".encode("latin-1")))
        assert _tasks(convert_xer(path, encoding="latin-1"))["A"]["description"] == "Aktivität A"
        with pytest.raises(ValueError, match="unknown encoding"):
            convert_xer(path, encoding="no-such-codec")

    def test_malformed_rows(self, tmp_path):
        path = tmp_path / "bad.xer"
        rows = ["ERMHDR\t19.12", "%R\torphan", "%T\tPROJECT", "%R\tbefore fields",
                "%F\tproj_id\tproj_short_name\tclndr_id\tplan_start_date",
                "%R\t100\tOUT-1\t1\t2025-04-07 00:00\tsurplus", "garbage line",
                "%T\tTASK", "%F\t" + "\t".join(TASK_FIELDS), "%R\t" + "\t".join(_task("1", "A", 8)), "%E"]
        path.write_bytes(("\r\n".join(rows) + "\r\n").encode())
        problems = []
        tables = read_xer(path, "utf-8", problems)
        assert tables["project"][0]["proj_short_name"] == "OUT-1"
        assert sorted(problems) == sorted([
            "2 rows outside a table or before its field list (ignored).",
            "1 rows with more cells than fields in PROJECT (extra cells dropped).",
            "1 lines that are not %T / %F / %R / %E (ignored)."])
        assert len(_issue(convert_xer(path), "file")) == 3

    def test_a_whole_export_has_no_file_problems(self, npp):
        assert not _issue(npp, "file")


# ---------------------------------------------------------------------------
# Constraints
# ---------------------------------------------------------------------------

class TestConstraints:
    @pytest.mark.parametrize("ctype,date,field,hours,noted", [
        ("CS_MSOA", "2025-04-08 06:00", "window_earliest_start_hours", 30, False),
        ("MSOA", "2025-04-08 06:00", "window_earliest_start_hours", 30, False),
        ("CS_MSO", "2025-04-08 06:00", "window_earliest_start_hours", 30, True),
        ("CS_MANDSTART", "2025-04-08 06:00", "window_earliest_start_hours", 30, True),
        ("CS_MEOB", "2025-04-09 00:00", "window_latest_finish_hours", 48, False),
        ("CS_MEO", "2025-04-09 00:00", "window_latest_finish_hours", 48, True),
        ("CS_MSOB", "2025-04-08 00:00", "window_latest_finish_hours", 34, True),
        ("CS_MEOA", "2025-04-09 00:00", "window_earliest_start_hours", 38, True),
    ])
    def test_constraint_types(self, tmp_path, ctype, date, field, hours, noted):
        r = convert_xer(_export(tmp_path, [_task("1", "A", 10, cstr=(ctype, date))]))
        assert _tasks(r)["A"][field] == hours
        assert bool(_issue(r, "constraints")) is noted

    def test_primary_and_secondary(self, tmp_path):
        r = convert_xer(_export(tmp_path, [_task("1", "A", 10, cstr=("CS_MSOA", "2025-04-08 00:00"),
                                                 cstr2=("CS_MEOB", "2025-04-10 00:00"))]))
        a = _tasks(r)["A"]
        assert (a["window_earliest_start_hours"], a["window_latest_finish_hours"]) == (24, 72)

    @pytest.mark.parametrize("ctype,date,note", [
        ("CS_ALAP", "", "As late as possible"),
        ("CS_MSOA", "2025-04-01 00:00", "before the outage start"),
        ("CS_XYZ", "2025-04-08 00:00", "Unknown constraint"),
        ("CS_MSOA", "", "without a date"),
        ("CS_MEOB", "2025-04-06 00:00", "Finish constraint at or before the outage start"),
    ])
    def test_ignored_constraints(self, tmp_path, ctype, date, note):
        r = convert_xer(_export(tmp_path, [_task("1", "A", 10, cstr=(ctype, date))]))
        a = _tasks(r)["A"]
        assert "window_earliest_start_hours" not in a and "window_latest_finish_hours" not in a
        assert _issue(r, "constraints", note)


# ---------------------------------------------------------------------------
# Resources
# ---------------------------------------------------------------------------

RSRC = [["61", "MECH", "Mechanics", "RT_Labor"], ["62", "CRANE", "Polar crane", "RT_Equip"],
        ["63", "SUIT", "Protective suits", "RT_Mat"], ["64", "TRUCK", "Truck", "RT_Other"]]


class TestResources:
    @pytest.mark.parametrize("rates,warned", [
        ([["61", "4", "2025-04-09 00:00"]], "MECH: none for the first 48 h"),
        ([["61", "0", "2025-04-07 00:00"], ["61", "4", "2025-04-09 00:00"]], None),   # an explicit 0
        ([["61", "4", "2025-01-01 00:00"]], None),
    ])
    def test_a_limit_that_starts_late(self, tmp_path, rates, warned):
        r = convert_xer(_export(tmp_path, [_task("1", "A", 10)], rsrc=RSRC[:1], rates=rates,
                                assign=[["1", "61", "2"]]))
        found = _issue(r, "resources", "start after the outage start")
        assert (found[0].items == [warned]) if warned else not found


    def test_half_a_worker_rounds_up(self, tmp_path):
        # 2.5 workers per hour is 3 (Python's round() would give 2), and noted.
        r = convert_xer(_export(tmp_path, [_task("1", "A", 10)], rsrc=RSRC[:1],
                                rates=[["61", "4.5", "2025-04-07 00:00"]], assign=[["1", "61", "2.5"]]))
        assert _tasks(r)["A"]["required_resources"] == [{"skill_type": "MECH", "crew_count": 3}]
        assert r.plan["resources"][0]["availability_periods"][0]["available_count"] == 5
        assert _issue(r, "resources", "rounded")

    def test_an_ignored_resource_type_is_left_out_quietly(self, tmp_path):
        r = convert_xer(_export(tmp_path, [_task("1", "A", 10)], rsrc=RSRC,
                                assign=[["1", "61", "2"], ["1", "64", "1"]]),
                        {"resource_types": {"RT_Labor": "crew", "RT_Other": "ignore"}})
        assert _tasks(r)["A"]["required_resources"] == [{"skill_type": "MECH", "crew_count": 2}]
        assert not _tasks(r)["A"].get("required_equipment")
        assert [c["skill_type"] for c in r.plan["resources"]] == ["MECH"]
        assert not _issue(r, "resources", "type")

    def test_crews_equipment_and_materials(self, tmp_path):
        r = convert_xer(_export(
            tmp_path, [_task("1", "A", 10)], rsrc=RSRC,
            rates=[["61", "4", "2024-01-01 00:00"], ["61", "8", "2025-04-10 00:00"],
                   ["61", "0", "2025-04-15 00:00"], ["62", "1", "2025-04-07 00:00"]],
            assign=[["1", "61", "2", "20"], ["1", "62", "1", "10"], ["1", "63", "", "6"]]),
            supplement={"consumables": [{"item_id": "SUIT", "description": "Suits", "total_quantity": 10}]})
        a = _tasks(r)["A"]
        assert a["required_resources"] == [{"skill_type": "MECH", "crew_count": 2}]
        assert a["required_equipment"] == [{"equipment_id": "CRANE", "quantity_needed": 1}]
        assert a["required_consumables"] == [{"item_id": "SUIT", "quantity_needed": 6}]
        mech = r.plan["resources"][0]
        assert mech == {"skill_type": "MECH", "resource_type": "renewable", "availability_periods": [
            {"start_date": "2025-04-07T00:00:00", "end_date": "2025-04-10T00:00:00", "available_count": 4},
            {"start_date": "2025-04-10T00:00:00", "end_date": "2025-04-15T00:00:00", "available_count": 8}]}
        crane = r.plan["equipment"][0]
        assert crane["description"] == "Polar crane"
        assert crane["availability_periods"][0]["end_date"] == "2025-04-20T23:59:59"
        assert r.report.ok

    def test_workers_from_total_units_when_per_hour_is_missing(self, tmp_path):
        r = convert_xer(_export(tmp_path, [_task("1", "A", 10)], rsrc=RSRC[:1],
                                rates=[["61", "4", "2025-04-07 00:00"]], assign=[["1", "61", "", "30"]]))
        assert _tasks(r)["A"]["required_resources"] == [{"skill_type": "MECH", "crew_count": 3}]

    def test_rounding_and_merging(self, tmp_path):
        r = convert_xer(_export(tmp_path, [_task("1", "A", 10)], rsrc=RSRC[:1],
                                rates=[["61", "4.5", "2025-04-07 00:00"]],
                                assign=[["1", "61", "1.6", ""], ["1", "61", "1", ""]]))
        assert _tasks(r)["A"]["required_resources"] == [{"skill_type": "MECH", "crew_count": 3}]
        assert _issue(r, "resources", "rounded to whole workers")
        assert _issue(r, "resources", "added up")
        assert _issue(r, "resources", "limits rounded")

    def test_no_limit_in_p6(self, tmp_path):
        r = convert_xer(_export(tmp_path, [_task("1", "A", 10), _task("2", "B", 5)], rsrc=RSRC[:1],
                                assign=[["1", "61", "2", ""], ["2", "61", "3", ""]]))
        assert r.plan["resources"][0]["availability_periods"][0]["available_count"] == 5
        assert _issue(r, "resources", "No limit in P6")

    def test_zero_limit_in_p6(self, tmp_path):
        r = convert_xer(_export(tmp_path, [_task("1", "A", 10)], rsrc=RSRC[:1],
                                rates=[["61", "0", "2025-04-01 00:00"]], assign=[["1", "61", "2", ""]]))
        assert r.plan["resources"][0]["availability_periods"][0]["available_count"] == 0
        assert _issue(r, "resources", "limit is zero")

    def test_unmapped_resource_type(self, tmp_path):
        r = convert_xer(_export(tmp_path, [_task("1", "A", 10)], rsrc=RSRC,
                                assign=[["1", "64", "1", ""]]))
        assert _issue(r, "resources", "type the mapping does not cover")
        assert _tasks(r)["A"]["required_equipment"] == []

    def test_unknown_resource_is_an_error(self, tmp_path):
        r = convert_xer(_export(tmp_path, [_task("1", "A", 10)], rsrc=RSRC[:1],
                                assign=[["1", "99", "1", ""]]))
        assert not r.report.ok

    def test_role_assignments_become_crews(self, tmp_path):
        roles = {"ROLES": (["role_id", "role_short_name", "role_name"], [["81", "PIPEFITTER", "Pipefitter"]]),
                 "ROLELIMIT": (["role_limit_id", "role_id", "max_qty_per_hr", "start_date"],
                               [["1", "81", "5", "2025-04-01 00:00"], ["2", "81", "3", "2025-04-12 00:00"]])}
        r = convert_xer(_export(tmp_path, [_task("1", "A", 10)], rsrc=RSRC[:1], extra=roles,
                                assign=[["1", "", "2", "", "81"], ["1", "61", "1", "", "81"]]))
        assert _tasks(r)["A"]["required_resources"] == [{"skill_type": "PIPEFITTER", "crew_count": 2},
                                                        {"skill_type": "MECH", "crew_count": 1}]
        fitter = next(c for c in r.plan["resources"] if c["skill_type"] == "PIPEFITTER")
        assert [p["available_count"] for p in fitter["availability_periods"]] == [5, 3]
        assert _issue(r, "resources", "made to a role")[0].items == ["A:PIPEFITTER"]

    def test_role_limits_from_rolerate(self, tmp_path):
        roles = {"ROLES": (["role_id", "role_short_name"], [["81", "FITTER"]]),
                 "ROLERATE": (["role_rate_id", "role_id", "max_qty_per_hr", "start_date"],
                              [["1", "81", "4", "2025-04-07 00:00"]])}
        r = convert_xer(_export(tmp_path, [_task("1", "A", 10)], extra=roles,
                                assign=[["1", "", "2", "", "81"]]))
        assert r.plan["resources"][0]["availability_periods"][0]["available_count"] == 4

    def test_rolerate_is_read_for_roles_without_rolelimit(self, tmp_path):
        roles = {"ROLES": (["role_id", "role_short_name"], [["81", "FITTER"], ["82", "RIGGER"]]),
                 "ROLELIMIT": (["role_limit_id", "role_id", "max_qty_per_hr", "start_date"],
                               [["1", "81", "5", "2025-04-07 00:00"]]),
                 "ROLERATE": (["role_rate_id", "role_id", "max_qty_per_hr", "start_date"],
                              [["1", "81", "9", "2025-04-07 00:00"], ["2", "82", "3", "2025-04-07 00:00"]])}
        r = convert_xer(_export(tmp_path, [_task("1", "A", 10)], extra=roles,
                                assign=[["1", "", "2", "", "81"], ["1", "", "1", "", "82"]]))
        counts = {c["skill_type"]: c["availability_periods"][0]["available_count"]
                  for c in r.plan["resources"]}
        assert counts == {"FITTER": 5, "RIGGER": 3}        # ROLELIMIT wins for FITTER only
        assert not _issue(r, "resources", "no limit")

    def test_role_and_resource_with_one_name_are_one_crew(self, tmp_path):
        roles = {"ROLES": (["role_id", "role_short_name"], [["81", "MECH"]])}
        r = convert_xer(_export(tmp_path, [_task("1", "A", 10), _task("2", "B", 4)], rsrc=RSRC[:1],
                                extra=roles, rates=[["61", "4", "2025-04-07 00:00"]],
                                assign=[["1", "61", "2"], ["2", "", "1", "", "81"]]))
        assert [c["skill_type"] for c in r.plan["resources"]] == ["MECH"]
        assert _issue(r, "resources", "share a short name")

    def test_assignment_without_resource_or_role(self, tmp_path):
        r = convert_xer(_export(tmp_path, [_task("1", "A", 10)], assign=[["1", "", "2"]]))
        assert not r.report.ok and _issue(r, "resources", "not in the export")

    def test_supplement_fields_are_merged(self, tmp_path):
        r = convert_xer(_export(tmp_path, [_task("1", "A", 10)], rsrc=RSRC[:1],
                                rates=[["61", "4", "2025-04-07 00:00"]], assign=[["1", "61", "2", ""]]),
                        supplement={"resources": {"MECH": {"resource_type": "consumable",
                                                           "dose_budget_per_worker_mrem": 300},
                                                  "WELD": {"resource_type": "renewable"}}})
        mech = r.plan["resources"][0]
        assert (mech["resource_type"], mech["dose_budget_per_worker_mrem"]) == ("consumable", 300)
        assert _issue(r, "supplement", "not used")


# ---------------------------------------------------------------------------
# Site mapping: activity codes, UDFs, WBS groups
# ---------------------------------------------------------------------------

CODE_TABLES = {
    "ACTVTYPE": (["actv_code_type_id", "actv_code_type"], [["1", "Location"], ["2", "Hold"]]),
    "ACTVCODE": (["actv_code_id", "actv_code_type_id", "short_name"],
                 [["11", "1", "CAVITY"], ["21", "2", "qa"], ["22", "2", "Witness"]]),
    "TASKACTV": (["task_id", "actv_code_type_id", "actv_code_id"],
                 [["1", "1", "11"], ["1", "2", "21"], ["2", "2", "22"]]),
    "UDFTYPE": (["udf_type_id", "table_name", "udf_type_label", "logical_data_type"],
                [["1", "TASK", "Dose", "FT_FLOAT_2_DECIMALS"], ["2", "TASK", "Systems", "FT_TEXT"],
                 ["3", "TASK", "Zones", "FT_TEXT"], ["4", "TASK", "Windows", "FT_TEXT"]]),
    "UDFVALUE": (["udf_type_id", "fk_id", "udf_number", "udf_text"],
                 [["1", "1", "2.5", ""], ["2", "1", "", "ECCS_A=OOS; RHR=OOS"],
                  ["3", "1", "", "CAVITY, POOL"],
                  ["4", "1", "", "10-20; 30-40"], ["2", "2", "", "ECCS_A OOS"]]),
}
MAPPING = {"activity_codes": {"location_id": "Location", "hold_point_type": "Hold"},
           "task_udfs": {"dose_rate_mrem_per_hour": "Dose", "required_system_states": "Systems",
                         "zone_ids": "Zones", "time_windows": "Windows"}}
_ALWAYS = [{"start_date": "2025-04-07T00:00:00", "end_date": "2025-04-24T23:59:59",
            "max_concurrent_tasks": 1}]
SUPPLEMENT = {"locations": [{"location_id": "CAVITY", "description": "Reactor cavity",
                             "availability_periods": _ALWAYS},
                            {"location_id": "POOL", "description": "Spent fuel pool",
                             "availability_periods": _ALWAYS}],
              "plant_systems": [{"system_id": "ECCS_A", "description": "ECCS train A",
                                 "valid_states": ["OOS", "OPERATIONAL"]},
                                {"system_id": "RHR", "description": "Residual heat removal",
                                 "valid_states": ["OOS"]}]}


class TestSiteMapping:
    def _convert(self, tmp_path, mapping=MAPPING, supplement=SUPPLEMENT):
        return convert_xer(_export(tmp_path, [_task("1", "A", 10, wbs="12"), _task("2", "B", 5, wbs="11"),
                                              _task("3", "C", 5)], extra=CODE_TABLES),
                           mapping, supplement)

    @pytest.mark.parametrize("text,why", [("10 to 20", "EARLIEST-LATEST"),
                                          ("30-20", "ends before it starts")])
    def test_a_malformed_time_window_is_left_out(self, tmp_path, text, why):
        extra = {"UDFTYPE": (["udf_type_id", "table_name", "udf_type_label"], [["4", "TASK", "Windows"]]),
                 "UDFVALUE": (["udf_type_id", "fk_id", "udf_text"], [["4", "1", text]])}
        r = convert_xer(_export(tmp_path, [_task("1", "A", 10)], extra=extra),
                        {"task_udfs": {"time_windows": "Windows"}})
        assert "time_windows" not in _tasks(r)["A"]
        [err] = _issue(r, "mapping", "could not be read")[0].items
        assert err.startswith("A:Windows:") and why in err

    def test_hold_point_from_a_udf(self, tmp_path):
        extra = {"UDFTYPE": (["udf_type_id", "table_name", "udf_type_label"], [["5", "TASK", "HP"]]),
                 "UDFVALUE": (["udf_type_id", "fk_id", "udf_text"], [["5", "1", "nrc"]])}
        r = convert_xer(_export(tmp_path, [_task("1", "A", 10)], extra=extra),
                        {"task_udfs": {"hold_point_type": "HP"}})
        a = _tasks(r)["A"]
        assert (a["is_hold_point"], a["hold_point_type"]) == (True, "NRC")

    def test_blank_wbs_names_give_no_group(self, tmp_path):
        extra = {"PROJWBS": (["wbs_id", "proj_id", "parent_wbs_id", "proj_node_flag", "wbs_short_name"],
                             [["10", "100", "", "Y", "ROOT"], ["11", "100", "10", "N", ""]])}
        r = convert_xer(_export(tmp_path, [_task("1", "A", 10, wbs="11")], extra=extra),
                        {"wbs_group": {"source": "wbs", "level": 1}})
        assert "wbs_group" not in _tasks(r)["A"]

    def test_codes_and_udfs(self, tmp_path):
        r = self._convert(tmp_path)
        a, b = _tasks(r)["A"], _tasks(r)["B"]
        assert (a["location_id"], a["is_hold_point"], a["hold_point_type"]) == ("CAVITY", True, "QA")
        assert a["dose_rate_mrem_per_hour"] == 2.5
        assert a["zone_ids"] == ["CAVITY", "POOL"]
        assert a["required_system_states"] == [{"system_id": "ECCS_A", "required_state": "OOS"},
                                               {"system_id": "RHR", "required_state": "OOS"}]
        assert a["time_windows"] == [{"earliest": 10, "latest": 20}, {"earliest": 30, "latest": 40}]
        assert b["is_hold_point"] is False
        assert "required_system_states" not in b

    def test_bad_values_are_errors(self, tmp_path):
        r = self._convert(tmp_path)
        assert not r.report.ok
        assert [i.items for i in _issue(r, "mapping", "Hold-point")] == [["B=Witness"]]
        assert _issue(r, "mapping", "could not be read")[0].items == ["B:Systems: expected SYSTEM=STATE, "
                                                                      "got 'ECCS_A OOS'"]

    def test_wbs_groups_only_when_asked(self, tmp_path):
        assert "wbs_group" not in _tasks(self._convert(tmp_path))["A"]
        r = self._convert(tmp_path, {**MAPPING, "wbs_group": {"source": "wbs", "level": 1}})
        t = _tasks(r)
        assert (t["A"]["wbs_group"], t["B"]["wbs_group"]) == ("PKG_A", "PKG_A")
        assert "wbs_group" not in t["C"]
        r2 = self._convert(tmp_path, {**MAPPING, "wbs_group": {"source": "wbs", "level": 2}})
        assert _tasks(r2)["A"]["wbs_group"] == "PKG_A_SUB" and "wbs_group" not in _tasks(r2)["B"]

    def test_missing_definitions_are_errors(self, tmp_path):
        r = self._convert(tmp_path, supplement={"plant_systems": [{"system_id": "ECCS_A",
                                                                   "description": "ECCS train A",
                                                                   "valid_states": ["OPERATIONAL"]}]})
        messages = {i.message for i in r.report.errors}
        logos = _issue(r, "references", "reference checks")[0].items
        assert any("non-existent location" in i for i in logos)      # LOGOS's validator
        assert "Work zones not defined in the supplement." in messages
        assert "Plant systems not defined in the supplement." in messages
        assert "System states not listed for that system." in messages

    def test_mapping_names_missing_from_the_export(self, tmp_path):
        r = convert_xer(_export(tmp_path, [_task("1", "A", 10)]),
                        {"activity_codes": {"location_id": "Area"}, "task_udfs": {"zone_ids": "Z"}})
        assert len(_issue(r, "mapping", "not in the export")) == 2

    @pytest.mark.parametrize("mapping,match", [
        ({"activity_codes": {"duration": "X"}}, "cannot fill"),
        ({"task_udfs": {"successors": "X"}}, "cannot fill"),
        ({"activity_codes": {"location_id": "X"}, "task_udfs": {"location_id": "Y"}}, "both"),
        ({"wbs_group": {"source": "wbs", "level": 0}}, "level"),
        ({"wbs_group": {"source": "code"}}, "source"),
        ({"resource_types": {"RT_Labor": "people"}}, "resource_types"),
        ({"surprise": 1}, "unknown mapping keys"),
    ])
    def test_invalid_mappings(self, mapping, match):
        with pytest.raises(ValueError, match=match):
            SiteMapping.from_dict(mapping)


# ---------------------------------------------------------------------------
# Supplement, file handling, command line
# ---------------------------------------------------------------------------

class TestSupplementAndFiles:
    def test_task_overrides(self, tmp_path):
        r = convert_xer(_export(tmp_path, [_task("1", "A", 10)]),
                        supplement={"task_overrides": {"A": {"blocks_tasks": ["END"]}, "NOPE": {}}})
        assert _tasks(r)["A"]["blocks_tasks"] == ["END"]
        assert _issue(r, "supplement", "not in the export")[0].items == ["NOPE"]

    def test_supplement_outage_dates_set_the_origin(self, tmp_path):
        r = convert_xer(_export(tmp_path, [_task("1", "A", 10, cstr=("CS_MSOA", "2025-04-08 06:00"))]),
                        supplement={"outage": {"start_date": "2025-04-08", "target_end_date": "2025-04-30",
                                               "working_hours_per_day": 20}})
        assert r.plan["outage"] == {"outage_id": "OUT-1", "start_date": "2025-04-08",
                                    "target_end_date": "2025-04-30", "working_hours_per_day": 20}
        assert _tasks(r)["A"]["window_earliest_start_hours"] == 6

    def test_substitute_crafts_and_consumables_are_checked(self, tmp_path):
        r = convert_xer(_export(tmp_path, [_task("1", "A", 10)]),
                        supplement={"task_overrides": {"A": {
                            "required_consumables": [{"item_id": "GASKET", "quantity": 1}]}}})
        assert _issue(r, "references", "without stock")[0].items == ["A:GASKET"]

    def test_unknown_blocked_activities_are_errors(self, tmp_path):
        r = convert_xer(_export(tmp_path, [_task("1", "A", 10)]),
                        supplement={"task_overrides": {"A": {"blocks_tasks": ["NOPE"]}}})
        items = _issue(r, "references", "reference checks")[0].items
        assert "Hold task 'A' blocks non-existent task 'NOPE'" in items

    def test_schema_check(self, tmp_path):
        schema = tmp_path / "schema.json"
        schema.write_text(json.dumps({"type": "object", "properties": {"outage": {
            "type": "object", "properties": {"working_hours_per_day": {"maximum": 12}}}}}))
        r = convert_xer(_export(tmp_path, [_task("1", "A", 10)]), schema=schema)
        assert _issue(r, "schema")[0].items == ["outage/working_hours_per_day: 24 is greater than "
                                                "the maximum of 12"]
        ok = tmp_path / "ok.json"
        ok.write_text(json.dumps({"type": "object"}))
        assert convert_xer(_export(tmp_path, [_task("1", "A", 10)]), schema=ok).report.ok

    def test_unknown_supplement_keys(self, tmp_path):
        with pytest.raises(ValueError, match="unknown supplement keys"):
            convert_xer(_export(tmp_path, [_task("1", "A", 10)]), supplement={"crews": []})

    def test_encodings(self, tmp_path):
        tasks = [_task("1", "A", 10)]
        tasks[0][7] = "Valve — packing"
        for enc in ("utf-8", "cp1252", "utf-8-sig"):
            r = convert_xer(_export(tmp_path, tasks, encoding=enc, name=f"{enc}.xer"))
            assert r.report.encoding == enc
            assert _tasks(r)["A"]["description"] == "Valve — packing"

    def test_not_an_export(self, tmp_path):
        r = convert_xer(_export(tmp_path, [_task("1", "A", 10)], header=False))
        assert _issue(r, "file", "ERMHDR")
        with pytest.raises(ConversionError, match="no TASK table"):
            convert_xer(_write(tmp_path, {"PROJECT": (["proj_id"], [["1"]])}, name="empty.xer"))
        with pytest.raises(ConversionError, match="no such file"):
            convert_xer(tmp_path / "missing.xer")

    @pytest.mark.parametrize("kwargs", [{"non_fs_links": "keep"}, {"duration_basis": "actual"},
                                        {"milestone_hours": 0}])
    def test_bad_options(self, tmp_path, kwargs):
        with pytest.raises(ValueError):
            convert_xer(_export(tmp_path, [_task("1", "A", 10)]), **kwargs)

    def test_command_line(self, tmp_path, capsys):
        out, rep = tmp_path / "plan.json", tmp_path / "report.json"
        code = main([str(fixture.XER_PATH), "--mapping", str(fixture.MAPPING_PATH),
                     "--supplement", str(fixture.SUPPLEMENT_PATH), "--project", "UNIT2_RFO_SPRING",
                     "-o", str(out), "--report", str(rep)])
        assert code == 0
        assert len(json.loads(out.read_text(encoding="utf-8"))["tasks"]) == 68
        assert json.loads(rep.read_text(encoding="utf-8"))["ok"] is True
        assert "68 activities" in capsys.readouterr().err

    def test_command_line_can_skip_the_schema_check(self, tmp_path):
        bad = tmp_path / "bad.json"
        bad.write_text(json.dumps({"locations": [{"location_id": "CAVITY"}]}), encoding="utf-8")
        xer = _export(tmp_path, [_task("1", "A", 10)])
        assert main([str(xer), "--supplement", str(bad), "-o", str(tmp_path / "p.json")]) == 1
        assert main([str(xer), "--supplement", str(bad), "--no-validate",
                     "-o", str(tmp_path / "p.json")]) == 0

    def test_command_line_exit_codes(self, tmp_path, capsys):
        loop = _export(tmp_path, _chain(("A", 4), ("B", 2)),
                       [("1", "2", "PR_FS", "0"), ("2", "1", "PR_FS", "0")])
        assert main([str(loop), "-o", str(tmp_path / "p.json")]) == 1
        assert main([str(fixture.XER_PATH)]) == 2
        assert "several projects" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# LOGOS side: the bundled schema, the XER reader, and scheduling the result
# ---------------------------------------------------------------------------


class TestValidation:
    def test_checked_against_the_bundled_schema_by_default(self, npp):
        assert npp.report.counts.get("schema_checked") == 1

    def test_violations_are_errors(self, tmp_path):
        bad = {"locations": [{"location_id": "CAVITY"}]}          # no description or periods
        r = convert_xer(_export(tmp_path, [_task("1", "A", 10)]), supplement=bad)
        assert not r.report.ok
        assert any(item.startswith("locations/0:") for item in _issue(r, "schema")[0].items)

    def test_can_be_switched_off(self, tmp_path):
        bad = {"locations": [{"location_id": "CAVITY"}]}
        r = convert_xer(_export(tmp_path, [_task("1", "A", 10)]), supplement=bad, validate=False)
        assert r.report.ok and "schema_checked" not in r.report.counts


class TestReader:
    def test_tables_fields_and_blank_cells(self, tmp_path):
        path = tmp_path / "x.xer"
        path.write_bytes("\ufeffERMHDR\t19.12\r\n%T\tTASK\r\n%F\tTASK_ID\tTask_Name\tExtra\r\n"
                         "%R\t1\tPump \u2014 seal\t\r\n%R\t2\tShort row\r\n\r\n"
                         "%T\tPROJECT\r\n%F\tproj_id\r\n%R\t9\r\n%E\r\n".encode("utf-8"))
        tables = read_xer(path, "utf-8-sig")
        assert tables["task"] == [{"task_id": "1", "task_name": "Pump \u2014 seal", "extra": None},
                                  {"task_id": "2", "task_name": "Short row", "extra": None}]
        assert tables["project"] == [{"proj_id": "9"}]

    def test_the_demo_export(self):
        tables = read_xer(fixture.XER_PATH, "cp1252")
        # Every row of every table: the outage's 68 activities and its
        # level-of-effort activity (69), plus the second project's 3.
        sizes = {name: len(rows) for name, rows in tables.items()}
        assert (sizes["project"], sizes["task"], sizes["taskpred"], sizes["projwbs"]) == (2, 72, 93, 16)
        assert sum(r["proj_id"] == "1001" for r in tables["task"]) == 69
        assert "Unit 1 breaker alignment \u2014 placeholder" in {r["task_name"] for r in tables["task"]}


def _schedule(plan, tmp_path, name):
    path = tmp_path / name
    path.write_text(json.dumps(plan), encoding="utf-8")
    logging.disable(logging.WARNING)
    try:
        pert = Pert.from_json_file(str(path), schema_path=SCHEMA_PATH)
        pert.generateInfo()
        out = pert.calculateScheduleWithResources()
    finally:
        logging.disable(logging.NOTSET)
    return out


def _early_dates(plan):
    """Forward pass (finish-to-start, lags, earliest-start windows): {task_id: (ES, EF)}."""
    tasks = {t["task_id"]: t for t in plan["tasks"]}
    preds = {tid: [] for tid in tasks}
    for t in plan["tasks"]:
        for s in t["successors"]:
            succ, lag = (s, 0.0) if isinstance(s, str) else (s["task_id"], s.get("lag_hours", 0.0))
            preds[succ].append((t["task_id"], lag))
    dates = {}

    def visit(tid):
        if tid not in dates:
            es = max([tasks[tid].get("window_earliest_start_hours") or 0.0]
                     + [visit(p)[1] + lag for p, lag in preds[tid]])
            dates[tid] = (es, es + tasks[tid]["duration"])
        return dates[tid]

    for tid in tasks:
        visit(tid)
    return dates


class TestSchedulesLikeTheOriginal:
    """The converted plan gives LOGOS exactly what the original gives it."""

    def test_same_finish_with_and_without_crews(self, npp, tmp_path):
        original = json.loads(fixture.PLAN_PATH.read_text(encoding="utf-8"))
        a = _schedule(original, tmp_path, "original.json")
        b = _schedule(npp.plan, tmp_path, "converted.json")
        keys = ("cpm_duration", "scheduled_duration", "n_completed")
        assert {k: b[k] for k in keys} == {k: a[k] for k in keys}
        assert a["cpm_duration"] == pytest.approx(238.0)
        assert a["scheduled_duration"] == pytest.approx(319.0)
        assert a["n_completed"] == a["n_activities"] == 68

    def test_mid_outage_export_replans_to_the_same_finish(self, tmp_path):
        """Day-3 export: work done to plan, re-planned from the data date, still ends at 238 h."""
        original = json.loads(fixture.PLAN_PATH.read_text(encoding="utf-8"))
        dates, data_hours = _early_dates(original), 60.0
        assert dates["END"][1] == pytest.approx(238.0)
        origin = fixture.datetime.strptime(original["outage"]["start_date"], "%Y-%m-%d")
        stamp = lambda h: (origin + fixture.timedelta(hours=h)).strftime("%Y-%m-%d %H:%M")

        lines = fixture.XER_PATH.read_bytes().decode("cp1252").split("\r\n")
        table, fields, out, done, active = None, [], [], 0, 0
        for line in lines:
            parts = line.split("\t")
            if parts[0] == "%T":
                table = parts[1]
            elif parts[0] == "%F":
                fields = parts[1:]
            elif parts[0] == "%R" and table == "PROJECT" and parts[1 + fields.index("proj_id")] == "1001":
                parts[1 + fields.index("last_recalc_date")] = stamp(data_hours)
            elif parts[0] == "%R" and table == "TASK":
                col = {f: 1 + i for i, f in enumerate(fields)}
                code = parts[col["task_code"]]
                if code in dates and parts[col["proj_id"]] == "1001":
                    es, ef = dates[code]
                    if ef <= data_hours:
                        parts[col["status_code"]], parts[col["remain_drtn_hr_cnt"]] = "TK_Complete", "0"
                        parts[col["act_start_date"]], parts[col["act_end_date"]] = stamp(es), stamp(ef)
                        done += 1
                    elif es < data_hours:
                        parts[col["status_code"]] = "TK_Active"
                        parts[col["remain_drtn_hr_cnt"]] = f"{ef - data_hours:g}"
                        parts[col["act_start_date"]] = stamp(es)
                        active += 1
            out.append("\t".join(parts))
        export = tmp_path / "day3.xer"
        export.write_bytes("\r\n".join(out).encode("cp1252"))
        assert done > 5 and active > 2

        r = convert_xer(export, fixture.MAPPING_PATH, fixture.SUPPLEMENT_PATH,
                        project="UNIT2_RFO_SPRING", duration_basis="remaining")
        assert r.report.ok, r.report.summary()
        assert r.report.counts.get("schema_checked") == 1
        # The plan's start is a date, so a 12:00 data date gives a plan from 00:00 that day;
        # the re-planned work starts no earlier than the data date within it.
        new_start = fixture.datetime.strptime(r.plan["outage"]["start_date"], "%Y-%m-%d")
        assert new_start.strftime("%Y-%m-%d") == stamp(data_hours)[:10]
        day_offset = (new_start - origin).total_seconds() / 3600.0
        finished = {c for c, (es, ef) in dates.items() if ef <= data_hours}
        ids = {t["task_id"] for t in r.plan["tasks"]}
        assert "START" in finished and "START" in ids              # a fresh start for the re-plan
        assert ids == set(dates) - finished | {"START"}
        finish = day_offset + _schedule(r.plan, tmp_path, "day3.json")["cpm_duration"]
        assert finish == pytest.approx(238.0, abs=0.01)             # + the new START's 0.001 h
