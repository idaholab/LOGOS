# Copyright 2020, Battelle Energy Alliance, LLC
# ALL RIGHTS RESERVED
"""
The P6 converter on a small export written independently of it.

The round-trip fixture in ``doc/demos/rcpsp/p6_import`` is generated from a
LOGOS plan by a script that follows the converter's own conventions, so it
proves self-consistency.  This export is written by hand instead, in the
table layout of a P6 XER export: P6's field order with the columns the
converter does not read left in place, numeric project and activity ids,
start and finish milestones, a level-of-effort activity, an 8-hour calendar
next to a 24 x 7 one, progress with actual dates, a role assignment with a
role limit, equipment and a material.

It is synthetic and written from the documented XER layout, not taken from a
plant export; a real export from a partner plant remains the test that
matters.
"""
from __future__ import annotations

import pytest

from CPM.p6_to_prism import convert_xer

# (field list, rows) per table, fields in the order P6 writes them.  Cells
# left out at the end of a row are empty, as in a P6 export.
TABLES = {
    "PROJECT": (
        ["proj_id", "fy_start_month_num", "rsrc_self_add_flag", "allow_complete_flag",
         "rsrc_multi_assign_flag", "checkout_flag", "project_flag", "step_complete_flag",
         "cost_qty_recalc_flag", "batch_sum_flag", "name_sep_char", "def_complete_pct_type",
         "proj_short_name", "acct_id", "orig_proj_id", "source_proj_id", "base_type_id", "clndr_id",
         "sum_base_proj_id", "task_code_base", "task_code_step", "priority_num", "wbs_max_sum_level",
         "strgy_priority_num", "last_checksum", "critical_drtn_hr_cnt", "def_cost_per_qty",
         "last_recalc_date", "plan_start_date", "plan_end_date", "scd_end_date", "add_date"],
        [["4711", "1", "Y", "Y", "Y", "N", "Y", "N", "N", "Y", ".", "CP_Drtn", "U3-RF09", "", "", "",
          "", "601", "", "1000", "10", "10", "2", "500", "", "0", "0.00", "{data_date}",
          "2025-05-05 00:00", "2025-05-25 00:00", "2025-05-12 18:00", "2025-01-15 09:12"]],
    ),
    "CALENDAR": (
        ["clndr_id", "default_flag", "clndr_name", "proj_id", "base_clndr_id", "last_chng_date",
         "clndr_type", "day_hr_cnt", "week_hr_cnt", "month_hr_cnt", "year_hr_cnt", "rsrc_private",
         "clndr_data"],
        [["601", "N", "Outage 24x7", "4711", "", "2025-01-15 09:12", "CA_Project", "24", "168",
          "720", "8760", "N", ""],
         ["602", "N", "Day shift 8 h", "4711", "", "2025-01-15 09:12", "CA_Project", "8", "40",
          "172", "2000", "N", ""]],
    ),
    "PROJWBS": (
        ["wbs_id", "proj_id", "obs_id", "seq_num", "est_wt", "proj_node_flag", "sum_data_flag",
         "status_code", "wbs_short_name", "wbs_name", "phase_id", "parent_wbs_id"],
        [["7001", "4711", "", "0", "1", "Y", "N", "WS_Open", "U3-RF09", "Unit 3 RF09", "", ""],
         ["7002", "4711", "", "10", "1", "N", "N", "WS_Open", "RHR-PUMP", "RHR pump overhaul", "",
          "7001"]],
    ),
    "RSRC": (
        ["rsrc_id", "parent_rsrc_id", "clndr_id", "role_id", "shift_id", "user_id", "pobs_id", "guid",
         "rsrc_seq_num", "email_addr", "employee_code", "office_phone", "other_phone", "rsrc_name",
         "rsrc_short_name", "rsrc_title_name", "def_qty_per_hr", "cost_qty_type", "ot_factor",
         "active_flag", "auto_compute_act_flag", "def_cost_qty_link_flag", "ot_flag", "curr_id",
         "unit_id", "rsrc_type"],
        [["3001", "", "601", "", "", "", "", "", "1", "", "", "", "", "Mechanics", "MECH", "", "1",
          "QT_Hour", "", "Y", "N", "Y", "N", "1", "", "RT_Labor"],
         ["3002", "", "601", "", "", "", "", "", "2", "", "", "", "", "40 t mobile crane", "CRANE40",
          "", "1", "QT_Hour", "", "Y", "N", "Y", "N", "1", "", "RT_Equip"],
         ["3003", "", "601", "", "", "", "", "", "3", "", "", "", "", "Pump gasket kit", "GASKET", "",
          "1", "QT_Hour", "", "Y", "N", "Y", "N", "1", "", "RT_Mat"]],
    ),
    "RSRCRATE": (
        ["rsrc_rate_id", "rsrc_id", "max_qty_per_hr", "cost_per_qty", "start_date", "shift_period_id"],
        [["5101", "3001", "6", "95.00", "2025-05-01 00:00", ""],
         ["5102", "3002", "1", "400.00", "2025-05-01 00:00", ""]],
    ),
    "ROLES": (
        ["role_id", "parent_role_id", "seq_num", "role_name", "role_short_name", "pobs_id",
         "def_cost_qty_link_flag", "cost_qty_type", "role_descr", "last_checksum"],
        [["4001", "", "1", "Rigger", "RIGGER", "", "Y", "QT_Hour", "", ""]],
    ),
    "ROLELIMIT": (
        ["role_limit_id", "role_id", "start_date", "max_qty_per_hr"],
        [["5201", "4001", "2025-05-01 00:00", "2"]],
    ),
    "TASK": (
        ["task_id", "proj_id", "wbs_id", "clndr_id", "phys_complete_pct", "rev_fdbk_flag", "est_wt",
         "lock_plan_flag", "auto_compute_act_flag", "complete_pct_type", "task_type", "duration_type",
         "status_code", "task_code", "task_name", "rsrc_id", "total_float_hr_cnt", "free_float_hr_cnt",
         "remain_drtn_hr_cnt", "act_work_qty", "remain_work_qty", "target_work_qty",
         "target_drtn_hr_cnt", "target_equip_qty", "act_equip_qty", "remain_equip_qty", "cstr_date",
         "act_start_date", "act_end_date", "late_start_date", "late_end_date", "expect_end_date",
         "early_start_date", "early_end_date", "restart_date", "reend_date", "target_start_date",
         "target_end_date", "rem_late_start_date", "rem_late_end_date", "cstr_type"],
        [
            # Start milestone, done at the outage start.
            ["9001", "4711", "7001", "601", "100", "N", "1", "N", "N", "CP_Drtn", "TT_StartMile",
             "DT_FixedDUR2", "TK_Complete", "M-BEGIN", "Breakers open", "", "0", "0", "0", "0", "0",
             "0", "0", "0", "0", "0", "", "2025-05-05 00:00", "2025-05-05 00:00", "", "", "", "", "",
             "", "", "2025-05-05 00:00", "2025-05-05 00:00", "", "", ""],
            # 16 working hours on the 8-hour calendar, finished.
            ["9002", "4711", "7002", "602", "100", "N", "1", "N", "N", "CP_Drtn", "TT_Task",
             "DT_FixedDUR2", "TK_Complete", "A100", "Disassemble pump — motor end", "", "0", "0",
             "0", "32", "0", "32", "16", "0", "0", "0", "", "2025-05-05 06:00", "2025-05-06 14:00",
             "", "", "", "", "", "", "", "2025-05-05 06:00", "2025-05-06 14:00", "", "", ""],
            # 8 h on the 8-hour calendar, half done at the data date.
            ["9003", "4711", "7002", "602", "50", "N", "1", "N", "N", "CP_Drtn", "TT_Task",
             "DT_FixedDUR2", "TK_Active", "A110", "Inspect impeller", "", "40", "0", "4", "8", "8",
             "16", "8", "0", "0", "0", "", "2025-05-07 06:00", "", "", "", "", "", "", "", "",
             "2025-05-07 06:00", "2025-05-07 14:00", "", "", ""],
            # 24 h around the clock, must finish by May 20 18:00.
            ["9004", "4711", "7002", "601", "0", "N", "1", "N", "N", "CP_Drtn", "TT_Task",
             "DT_FixedDUR2", "TK_NotStart", "A120", "Reassemble pump", "", "40", "0", "24", "0", "72",
             "72", "24", "24", "0", "24", "2025-05-20 18:00", "", "", "", "", "", "", "", "", "",
             "2025-05-08 00:00", "2025-05-09 00:00", "", "", "CS_MEOB"],
            # Finish milestone.
            ["9005", "4711", "7001", "601", "0", "N", "1", "N", "N", "CP_Drtn", "TT_FinMile",
             "DT_FixedDUR2", "TK_NotStart", "M-DONE", "Pump returned to service", "", "40", "40", "0",
             "0", "0", "0", "0", "0", "0", "0", "", "", "", "", "", "", "", "", "", "",
             "2025-05-09 00:00", "2025-05-09 00:00", "", "", ""],
            # Level of effort: left out.
            ["9006", "4711", "7001", "601", "0", "N", "1", "N", "N", "CP_Drtn", "TT_LOE",
             "DT_FixedDUR2", "TK_Active", "L900", "Outage support", "", "0", "0", "300", "0", "0", "0",
             "480", "0", "0", "0", "", "2025-05-05 00:00", "", "", "", "", "", "", "", "",
             "2025-05-05 00:00", "2025-05-25 00:00", "", "", ""],
        ],
    ),
    "TASKPRED": (
        ["task_pred_id", "task_id", "pred_task_id", "proj_id", "pred_proj_id", "pred_type",
         "lag_hr_cnt", "comments", "float_path", "aref", "arls"],
        [["6001", "9002", "9001", "4711", "4711", "PR_FS", "0", "", "", "", ""],
         ["6002", "9003", "9002", "4711", "4711", "PR_FS", "2", "", "", "", ""],
         ["6003", "9004", "9003", "4711", "4711", "PR_FS", "0", "", "", "", ""],
         ["6004", "9005", "9004", "4711", "4711", "PR_FS", "0", "", "", "", ""],
         ["6005", "9006", "9002", "4711", "4711", "PR_SS", "0", "", "", "", ""]],
    ),
    "TASKRSRC": (
        ["taskrsrc_id", "task_id", "proj_id", "cost_qty_link_flag", "role_id", "acct_id", "rsrc_id",
         "pobs_id", "skill_level", "remain_qty", "target_qty", "remain_qty_per_hr",
         "target_lag_drtn_hr_cnt", "target_qty_per_hr", "act_ot_qty", "act_reg_qty"],
        [["8001", "9002", "4711", "Y", "", "", "3001", "", "", "0", "32", "2", "0", "2", "0", "32"],
         ["8002", "9003", "4711", "Y", "", "", "3001", "", "", "8", "16", "2", "0", "2", "0", "8"],
         ["8003", "9003", "4711", "Y", "", "", "3003", "", "", "1", "2", "", "0", "", "0", "1"],
         ["8004", "9004", "4711", "Y", "", "", "3001", "", "", "72", "72", "3", "0", "3", "0", "0"],
         ["8005", "9004", "4711", "Y", "", "", "3002", "", "", "24", "24", "1", "0", "1", "0", "0"],
         ["8006", "9004", "4711", "Y", "4001", "", "", "", "", "48", "48", "2", "0", "2", "0", "0"],
         ["8007", "9004", "4711", "Y", "", "", "3003", "", "", "2", "2", "", "0", "", "0", "0"]],
    ),
}

SUPPLEMENT = {"consumables": [{"item_id": "GASKET", "description": "Pump gasket kit",
                               "total_quantity": 5}]}


def _write(tmp_path, data_date: str = ""):
    lines = ["ERMHDR\t19.12\t2025-05-07\tProject\tplanner\tPlanner\tdbxDatabaseNoName\t"
             "Project Management\tUSD"]
    for name, (fields, rows) in TABLES.items():
        lines += [f"%T\t{name}", "%F\t" + "\t".join(fields)]
        for row in rows:
            cells = [c.replace("{data_date}", data_date) for c in row]
            while cells and cells[-1] == "":          # P6 leaves trailing empty cells out
                cells.pop()
            lines.append("%R\t" + "\t".join(cells))
    lines.append("%E")
    path = tmp_path / "u3_rf09.xer"
    path.write_bytes(("\r\n".join(lines) + "\r\n").encode("cp1252"))
    return path


def _tasks(result):
    return {t["task_id"]: t for t in result.plan["tasks"]}


def _issue(result, category, contains=""):
    return [i for i in result.report.issues if i.category == category and contains in i.message]


@pytest.fixture()
def planned(tmp_path):
    # P6's working hours as they are, to check what is read.
    return convert_xer(_write(tmp_path), supplement=SUPPLEMENT, calendar="continuous")


class TestPlannedConversion:
    def test_converts_cleanly(self, planned):
        assert planned.report.ok, planned.report.summary()
        assert planned.report.encoding == "cp1252"
        assert planned.report.counts["schema_checked"] == 1
        assert planned.plan["outage"]["outage_id"] == "U3-RF09"
        assert planned.plan["outage"]["start_date"] == "2025-05-05"

    def test_non_ascii_names_survive(self, planned):
        assert _tasks(planned)["A100"]["description"] == "Disassemble pump — motor end"

    def test_milestones_and_level_of_effort(self, planned):
        t = _tasks(planned)
        assert t["M-BEGIN"]["duration"] == t["M-DONE"]["duration"] == pytest.approx(0.001)
        assert "L900" not in t
        assert _issue(planned, "activities", "Level-of-effort")[0].items == ["L900"]
        assert sorted(_issue(planned, "activities", "Milestones")[0].items) == ["M-BEGIN", "M-DONE"]

    def test_links_and_lags(self, planned):
        t = _tasks(planned)
        assert t["M-BEGIN"]["successors"] == ["A100"]
        assert t["A100"]["successors"] == [{"task_id": "A110", "lag_hours": 2}]
        assert t["A120"]["successors"] == ["M-DONE"]

    def test_finish_constraint(self, planned):
        # May 20 18:00 is 15 days and 18 h after May 5 00:00.
        assert _tasks(planned)["A120"]["window_latest_finish_hours"] == 15 * 24 + 18

    def test_short_calendar_is_reported(self, planned):
        [w] = _issue(planned, "calendar")
        assert sorted(w.items) == ["A100", "A110"]

    def test_crews_roles_equipment_and_material(self, planned):
        t = _tasks(planned)
        assert t["A120"]["required_resources"] == [{"skill_type": "MECH", "crew_count": 3},
                                                   {"skill_type": "RIGGER", "crew_count": 2}]
        assert t["A120"]["required_equipment"][0]["equipment_id"] == "CRANE40"
        assert t["A120"]["required_consumables"] == [{"item_id": "GASKET", "quantity_needed": 2}]
        limits = {c["skill_type"]: c["availability_periods"][0]["available_count"]
                  for c in planned.plan["resources"]}
        assert limits == {"MECH": 6, "RIGGER": 2}

    def test_progress_in_a_planned_conversion_is_reported(self, planned):
        [w] = _issue(planned, "status", "already started or finished")
        assert sorted(w.items) == ["A100", "A110", "M-BEGIN"]
        assert not _issue(planned, "links", "Out-of-sequence")

    @pytest.mark.parametrize("mode", [None, "elapsed"])       # elapsed is the default
    def test_elapsed_calendar_stretches_the_day_shift(self, tmp_path, mode):
        r = convert_xer(_write(tmp_path), supplement=SUPPLEMENT, calendar=mode)
        t = _tasks(r)
        assert t["A100"]["duration"] == pytest.approx(16 * 168 / 40)
        assert t["A100"]["successors"] == [{"task_id": "A110", "lag_hours": pytest.approx(8.4)}]
        assert t["A120"]["duration"] == pytest.approx(24)          # 24 x 7: unchanged


class TestReplanFromTheDataDate:
    @pytest.fixture()
    def replan(self, tmp_path):
        return convert_xer(_write(tmp_path, data_date="2025-05-07 12:00"), supplement=SUPPLEMENT,
                           duration_basis="remaining", calendar="continuous")

    def test_finished_work_is_left_out(self, replan):
        t = _tasks(replan)
        assert "A100" not in t and "M-BEGIN" not in t
        assert replan.plan["outage"]["start_date"] == "2025-05-07"
        assert replan.report.ok, replan.report.summary()

    def test_work_in_progress_keeps_its_remaining_duration(self, replan):
        assert _tasks(replan)["A110"]["duration"] == 4

    def test_nothing_starts_before_the_data_date(self, replan):
        # Hours count from May 7 00:00; the data date is 12:00.
        assert _tasks(replan)["START"]["window_earliest_start_hours"] == 12

    def test_the_constraint_moves_with_the_origin(self, replan):
        assert _tasks(replan)["A120"]["window_latest_finish_hours"] == 13 * 24 + 18

    def test_stock_takes_off_what_was_used(self, replan):
        # 5 kits; A110 has used 1 of its 2 and needs 1 more; A120 needs 2.
        assert replan.plan["consumables"][0]["total_quantity"] == 4
        t = _tasks(replan)
        assert t["A110"]["required_consumables"] == [{"item_id": "GASKET", "quantity_needed": 1}]
