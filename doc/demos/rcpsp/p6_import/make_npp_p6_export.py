"""
Write the outage demo plan as a Primavera P6 XER export.

Synthetic.  The output is the round-trip fixture for the P6 → PRISM converter
(``src/CPM/p6_to_prism.py``): converting ``npp_outage_p6.xer`` with
``npp_p6_mapping.json`` and ``npp_p6_supplement.json`` must give back
``../outage_demo/npp_outage.json``, apart from what P6 cannot hold (the
free-text reason on crew and equipment limits).

The export follows real P6 conventions:

* codes ``PR_FS``, ``RT_Labor`` / ``RT_Equip`` / ``RT_Mat``, ``CS_MSOA`` /
  ``CS_MEOB``, ``TT_Task`` / ``TT_LOE``; a single ``%E`` closes the file;
* Windows-1252 encoding and CRLF line endings;
* plant fields in activity codes ("Work Location", "Hold Point") and
  activity UDFs (dose rate, zones, system states, mobilization lead, work
  windows), WBS packages one level below the project node;
* things a converter must leave out or tolerate: a level-of-effort activity
  linked start-to-start / finish-to-finish, a resource used only by it, an
  unmapped "Discipline" code, crew limit rows dated before the outage, a
  second project in the same file, and non-ASCII characters (the em dashes
  in some activity names, written as Windows-1252 byte 0x97).

What P6 does not hold goes in the plant supplement: locations and their
limits, plant systems, safety functions, consumable stock, the RCT dose
budget, and per-activity extras (execution modes, substitute crafts).

Usage::

    python make_npp_p6_export.py           # (re)write the three files
    python make_npp_p6_export.py --check   # fail if the committed files differ
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
PLAN_PATH = HERE.parent / "outage_demo" / "npp_outage.json"
XER_PATH = HERE / "npp_outage_p6.xer"
MAPPING_PATH = HERE / "npp_p6_mapping.json"
SUPPLEMENT_PATH = HERE / "npp_p6_supplement.json"

PROJ_ID, OTHER_PROJ_ID = "1001", "1002"
CAL_OUTAGE, CAL_DAYSHIFT = "501", "502"
LOE_ID = "3999"

LOCATION_CODE = "Work Location"
HOLD_CODE = "Hold Point"
DISCIPLINE_CODE = "Discipline"
UDF_LABELS = {
    "dose_rate_mrem_per_hour": ("Dose Rate (mrem/h)", "FT_FLOAT_2_DECIMALS"),
    "zone_ids": ("Work Zones", "FT_TEXT"),
    "required_system_states": ("Required System States", "FT_TEXT"),
    "mobilization_lead_hours": ("Mobilization Lead (h)", "FT_FLOAT_2_DECIMALS"),
    "time_windows": ("Work Windows (h)", "FT_TEXT"),
}
OVERRIDE_FIELDS = ("modes",)          # per-activity extras kept in the supplement

P6_DATE = "%Y-%m-%d %H:%M"


def _fmt(x) -> str:
    if x is None:
        return ""
    if isinstance(x, float) and x == int(x):
        return str(int(x))
    return str(x)


def _hours(origin: datetime, h: float) -> str:
    return (origin + timedelta(hours=h)).strftime(P6_DATE)


def _schedule(tasks):
    """Early / late start in hours (finish-to-start with lags, earliest windows).

    Latest-finish windows are ignored, so the total float written to the
    export can exceed what LOGOS computes (for example 157 h where LOGOS gives
    120 h).  The converter does not read float, so the
    round trip is unaffected.
    """
    succ = {t["task_id"]: [(s, 0.0) if isinstance(s, str) else (s["task_id"], float(s.get("lag_hours", 0)))
                           for s in t["successors"]] for t in tasks}
    dur = {t["task_id"]: float(t["duration"]) for t in tasks}
    indeg = defaultdict(int)
    for tid in succ:
        for s, _ in succ[tid]:
            indeg[s] += 1
    order, ready = [], [t["task_id"] for t in tasks if indeg[t["task_id"]] == 0]
    while ready:
        tid = ready.pop(0)
        order.append(tid)
        for s, _ in succ[tid]:
            indeg[s] -= 1
            if indeg[s] == 0:
                ready.append(s)
    es = {t["task_id"]: float(t.get("window_earliest_start_hours") or 0) for t in tasks}
    for tid in order:
        for s, lag in succ[tid]:
            es[s] = max(es[s], es[tid] + dur[tid] + lag)
    finish = max(es[t] + dur[t] for t in es)
    ls = {t: finish - dur[t] for t in es}
    for tid in reversed(order):
        for s, lag in succ[tid]:
            ls[tid] = min(ls[tid], ls[s] - lag - dur[tid])
    return es, ls, dur, finish


def build(plan: dict):
    """Return (xer_text, mapping, supplement) for the plan."""
    outage = plan["outage"]
    origin = datetime.strptime(outage["start_date"], "%Y-%m-%d")
    horizon = datetime.strptime(outage["target_end_date"], "%Y-%m-%d") + timedelta(hours=23, minutes=59,
                                                                                  seconds=59)
    tasks = plan["tasks"]
    es, ls, dur, finish = _schedule(tasks)
    p6 = {t["task_id"]: str(3001 + i) for i, t in enumerate(tasks)}
    tables = []

    def table(name, fields, rows):
        tables.append((name, fields, rows))

    # PROJECT, CALENDAR
    table("PROJECT", ["proj_id", "proj_short_name", "clndr_id", "plan_start_date", "plan_end_date",
                      "scd_end_date", "last_recalc_date", "def_duration_type", "task_code_base"], [
        [PROJ_ID, outage["outage_id"], CAL_OUTAGE, origin.strftime(P6_DATE),
         datetime.strptime(outage["target_end_date"], "%Y-%m-%d").strftime(P6_DATE),
         _hours(origin, finish), "2025-03-28 16:00", "DT_FixedDUR2", "1000"],
        [OTHER_PROJ_ID, "UNIT1_RFO_FALL", CAL_OUTAGE, "2025-10-06 00:00", "2025-10-28 00:00",
         "2025-10-27 18:00", "2025-03-28 16:00", "DT_FixedDUR2", "1000"],
    ])
    calendar_data = ("(0||CalendarData()(  (0||DaysOfWeek()(    (0||1()(      (0||0(s|00:00|f|00:00)())))"
                     "    (0||2()(      (0||0(s|00:00|f|00:00)()))))))")
    table("CALENDAR", ["clndr_id", "default_flag", "clndr_name", "proj_id", "base_clndr_id", "clndr_type",
                       "day_hr_cnt", "week_hr_cnt", "month_hr_cnt", "year_hr_cnt", "clndr_data"], [
        [CAL_OUTAGE, "N", "24x7 Outage", PROJ_ID, "", "CA_Project", "24", "168", "720", "8760", calendar_data],
        [CAL_DAYSHIFT, "N", "Day shift 5x10", "", "", "CA_Rsrc", "10", "50", "217", "2600", calendar_data],
    ])

    # PROJWBS: project node + one package per wbs_group (first-seen order)
    groups = list(dict.fromkeys(t["wbs_group"] for t in tasks if t.get("wbs_group")))
    wbs_id = {g: str(2002 + i) for i, g in enumerate(groups)}
    wbs_rows = [["2001", PROJ_ID, "", "Y", "1", "U2-RF22", "Unit 2 Refueling Outage RF-22"]]
    wbs_rows += [[wbs_id[g], PROJ_ID, "2001", "N", str(10 * (i + 2)), g, g.replace("_", " ").title()]
                 for i, g in enumerate(groups)]
    wbs_rows.append(["2901", OTHER_PROJ_ID, "", "Y", "1", "U1-RF31", "Unit 1 Refueling Outage RF-31"])
    table("PROJWBS", ["wbs_id", "proj_id", "parent_wbs_id", "proj_node_flag", "seq_num", "wbs_short_name",
                      "wbs_name"], wbs_rows)

    # RSRC, RSRCRATE
    rsrc, rsrc_rows = {}, []

    def add_rsrc(name, rtype, label, clndr=CAL_OUTAGE):
        rid = str(6001 + len(rsrc))
        rsrc[name] = rid
        rsrc_rows.append([rid, "", clndr, label, name, rtype, "1" if rtype == "RT_Labor" else ""])

    for r in plan["resources"]:
        add_rsrc(r["skill_type"], "RT_Labor", r["skill_type"].title() + " crew")
    for e in plan["equipment"]:
        add_rsrc(e["equipment_id"], "RT_Equip", e["description"])
    for c in plan.get("consumables", []):
        add_rsrc(c["item_id"], "RT_Mat", c["description"])
    add_rsrc("OUTAGE_MGR", "RT_Labor", "Outage management team", CAL_DAYSHIFT)
    table("RSRC", ["rsrc_id", "parent_rsrc_id", "clndr_id", "rsrc_name", "rsrc_short_name", "rsrc_type",
                   "def_qty_per_hr"], rsrc_rows)

    rate_rows = []

    def rates(name, periods, key, early_start=False):
        rid = rsrc[name]
        for i, p in enumerate(periods):
            start = datetime.fromisoformat(p["start_date"])
            if early_start and i == 0 and start == origin:
                start = datetime(2024, 1, 1)          # limit row dated before the outage
            rate_rows.append([str(6501 + len(rate_rows)), rid, _fmt(p[key]), start.strftime(P6_DATE)])
            end = datetime.fromisoformat(p["end_date"])
            nxt = datetime.fromisoformat(periods[i + 1]["start_date"]) if i + 1 < len(periods) else None
            if end != horizon and end != nxt:
                if end.second:
                    raise ValueError(f"{name}: P6 dates have no seconds ({p['end_date']})")
                rate_rows.append([str(6501 + len(rate_rows)), rid, "0", end.strftime(P6_DATE)])

    for r in plan["resources"]:
        rates(r["skill_type"], r["availability_periods"], "available_count",
              early_start=r["skill_type"] in ("ELECTRICIAN", "WELDER"))
    for e in plan["equipment"]:
        rates(e["equipment_id"], e["availability_periods"], "quantity_available")
    rate_rows.append([str(6501 + len(rate_rows)), rsrc["OUTAGE_MGR"], "1", origin.strftime(P6_DATE)])
    table("RSRCRATE", ["rsrc_rate_id", "rsrc_id", "max_qty_per_hr", "start_date"], rate_rows)

    # ACTVTYPE, ACTVCODE
    locations = list(dict.fromkeys(t["location_id"] for t in tasks if t.get("location_id")))
    holds = list(dict.fromkeys(t["hold_point_type"] for t in tasks if t.get("is_hold_point")))
    disciplines = list(dict.fromkeys(t["required_resources"][0]["skill_type"]
                                     for t in tasks if t["required_resources"]))
    table("ACTVTYPE", ["actv_code_type_id", "actv_short_len", "seq_num", "actv_code_type", "proj_id",
                       "actv_code_type_scope"], [
        ["8001", "20", "1", LOCATION_CODE, PROJ_ID, "AS_Project"],
        ["8002", "12", "2", HOLD_CODE, PROJ_ID, "AS_Project"],
        ["8003", "12", "3", DISCIPLINE_CODE, "", "AS_Global"],
    ])
    code_id, code_rows = {}, []
    for type_id, values in (("8001", locations), ("8002", holds), ("8003", disciplines)):
        for v in values:
            cid = str(8101 + len(code_rows))
            code_id[(type_id, v)] = cid
            code_rows.append([cid, "", type_id, v.replace("_", " ").title(), v, str(len(code_rows) + 1)])
    table("ACTVCODE", ["actv_code_id", "parent_actv_code_id", "actv_code_type_id", "actv_code_name",
                       "short_name", "seq_num"], code_rows)

    # UDFTYPE
    udf_id = {fld: str(9001 + i) for i, fld in enumerate(UDF_LABELS)}
    table("UDFTYPE", ["udf_type_id", "table_name", "udf_type_name", "udf_type_label", "logical_data_type",
                      "super_flag"],
          [[udf_id[f], "TASK", f"user_field_{9001 + i}", label, dtype, "N"]
           for i, (f, (label, dtype)) in enumerate(UDF_LABELS.items())])

    # TASK
    task_fields = ["task_id", "proj_id", "wbs_id", "clndr_id", "phys_complete_pct", "complete_pct_type",
                   "task_type", "duration_type", "status_code", "task_code", "task_name",
                   "total_float_hr_cnt", "free_float_hr_cnt", "remain_drtn_hr_cnt", "target_drtn_hr_cnt",
                   "target_work_qty", "cstr_date", "cstr_type", "early_start_date", "early_end_date",
                   "late_start_date", "late_end_date", "target_start_date", "target_end_date",
                   "act_start_date", "act_end_date", "cstr_date2", "cstr_type2", "driving_path_flag"]
    task_rows = []
    for t in tasks:
        tid = t["task_id"]
        work = sum(r["crew_count"] for r in t["required_resources"]) * dur[tid]
        cons = []
        if t.get("window_earliest_start_hours"):
            cons.append(("CS_MSOA", _hours(origin, t["window_earliest_start_hours"])))
        if t.get("window_latest_finish_hours"):
            cons.append(("CS_MEOB", _hours(origin, t["window_latest_finish_hours"])))
        (c1, d1), (c2, d2) = (cons + [("", ""), ("", "")])[:2]
        tf = ls[tid] - es[tid]
        task_rows.append([
            p6[tid], PROJ_ID, wbs_id.get(t.get("wbs_group"), "2001"), CAL_OUTAGE, "0", "CP_Drtn",
            "TT_Task", "DT_FixedDUR2", "TK_NotStart", tid, t["description"], _fmt(round(tf, 2)), "0",
            _fmt(dur[tid]), _fmt(dur[tid]), _fmt(work), d1, c1,
            _hours(origin, es[tid]), _hours(origin, es[tid] + dur[tid]),
            _hours(origin, ls[tid]), _hours(origin, ls[tid] + dur[tid]),
            _hours(origin, es[tid]), _hours(origin, es[tid] + dur[tid]), "", "", d2, c2,
            "Y" if tf <= 0 else "N"])
    task_rows.append([LOE_ID, PROJ_ID, "2001", CAL_DAYSHIFT, "0", "CP_Drtn", "TT_LOE", "DT_FixedDUR2",
                      "TK_NotStart", "LOE-100", "Outage management and oversight", "0", "0",
                      _fmt(finish), _fmt(finish), _fmt(finish), "", "", origin.strftime(P6_DATE),
                      _hours(origin, finish), origin.strftime(P6_DATE), _hours(origin, finish),
                      origin.strftime(P6_DATE), _hours(origin, finish), "", "", "", "", "N"])
    other = [("3901", "U1-A100", "Unit 1 breaker alignment — placeholder", 8),
             ("3902", "U1-A200", "Unit 1 RHR pump inspection", 16),
             ("3903", "U1-A300", "Unit 1 return to service", 4)]
    for p6_id, code, name, h in other:
        task_rows.append([p6_id, OTHER_PROJ_ID, "2901", CAL_OUTAGE, "0", "CP_Drtn", "TT_Task",
                          "DT_FixedDUR2", "TK_NotStart", code, name, "0", "0", _fmt(h), _fmt(h), "0",
                          "", "", "", "", "", "", "", "", "", "", "", "", "N"])
    table("TASK", task_fields, task_rows)

    # TASKPRED
    pred_rows = []

    def link(succ, pred, ptype, lag, proj=PROJ_ID):
        pred_rows.append([str(4001 + len(pred_rows)), succ, pred, proj, proj, ptype, _fmt(lag)])

    for t in tasks:
        for s in t["successors"]:
            sid, lag = (s, 0) if isinstance(s, str) else (s["task_id"], s.get("lag_hours", 0))
            link(p6[sid], p6[t["task_id"]], "PR_FS", lag)
    link(LOE_ID, p6["START"], "PR_SS", 0)
    link(p6["END"], LOE_ID, "PR_FF", 0)
    link("3902", "3901", "PR_FS", 0, OTHER_PROJ_ID)
    link("3903", "3902", "PR_FS", 0, OTHER_PROJ_ID)
    table("TASKPRED", ["task_pred_id", "task_id", "pred_task_id", "proj_id", "pred_proj_id", "pred_type",
                       "lag_hr_cnt"], pred_rows)

    # TASKRSRC
    ra_rows = []

    def assign(p6_task, name, per_hr, qty, rtype, proj=PROJ_ID):
        ra_rows.append([str(7001 + len(ra_rows)), p6_task, proj, rsrc[name], _fmt(per_hr), _fmt(qty),
                        _fmt(per_hr), _fmt(qty), rtype])

    for t in tasks:
        tid = t["task_id"]
        for r in t["required_resources"]:
            assign(p6[tid], r["skill_type"], r["crew_count"], r["crew_count"] * dur[tid], "RT_Labor")
        for e in t["required_equipment"]:
            assign(p6[tid], e["equipment_id"], e["quantity_needed"], e["quantity_needed"] * dur[tid],
                   "RT_Equip")
        for c in t.get("required_consumables") or []:
            assign(p6[tid], c["item_id"], round(c["quantity_needed"] / dur[tid], 4), c["quantity_needed"],
                   "RT_Mat")
    assign(LOE_ID, "OUTAGE_MGR", 1, finish, "RT_Labor")
    assign("3902", "MECHANIC", 2, 32, "RT_Labor", OTHER_PROJ_ID)
    table("TASKRSRC", ["taskrsrc_id", "task_id", "proj_id", "rsrc_id", "target_qty_per_hr", "target_qty",
                       "remain_qty_per_hr", "remain_qty", "rsrc_type"], ra_rows)

    # TASKACTV
    actv_rows = []
    for t in tasks:
        tid = t["task_id"]
        if t.get("location_id"):
            actv_rows.append([p6[tid], "8001", code_id[("8001", t["location_id"])], PROJ_ID])
        if t.get("is_hold_point"):
            actv_rows.append([p6[tid], "8002", code_id[("8002", t["hold_point_type"])], PROJ_ID])
        if t["required_resources"]:
            actv_rows.append([p6[tid], "8003", code_id[("8003", t["required_resources"][0]["skill_type"])],
                              PROJ_ID])
    table("TASKACTV", ["task_id", "actv_code_type_id", "actv_code_id", "proj_id"], actv_rows)

    # UDFVALUE
    udf_rows = []
    for t in tasks:
        tid = t["task_id"]
        values = {
            "dose_rate_mrem_per_hour": t.get("dose_rate_mrem_per_hour"),
            "zone_ids": ", ".join(t["zone_ids"]) if t.get("zone_ids") else None,
            "required_system_states": "; ".join(f"{s['system_id']}={s['required_state']}"
                                                for s in t["required_system_states"])
            if t.get("required_system_states") else None,
            "mobilization_lead_hours": t.get("mobilization_lead_hours"),
            "time_windows": "; ".join(f"{_fmt(w['earliest'])}-{_fmt(w['latest'])}" for w in t["time_windows"])
            if t.get("time_windows") else None,
        }
        for fld, v in values.items():
            if v is None:
                continue
            numeric = UDF_LABELS[fld][1] != "FT_TEXT"
            udf_rows.append([udf_id[fld], p6[tid], PROJ_ID, _fmt(v) if numeric else "", "" if numeric else v])
    table("UDFVALUE", ["udf_type_id", "fk_id", "proj_id", "udf_number", "udf_text"], udf_rows)

    lines = ["ERMHDR\t19.12\t2025-03-28\tProject\tadmin\tPlanner\tdbxDatabaseNoName\tProject Management\tUSD"]
    for name, fields, rows in tables:
        lines.append(f"%T\t{name}")
        lines.append("%F\t" + "\t".join(fields))
        for row in rows:
            assert len(row) == len(fields), (name, row)
            lines.append("%R\t" + "\t".join(row))
    lines.append("%E")
    xer = "\r\n".join(lines) + "\r\n"

    mapping = {
        "description": "Outage demo (synthetic): where the P6 export keeps plant fields.",
        "activity_codes": {"location_id": LOCATION_CODE, "hold_point_type": HOLD_CODE},
        "task_udfs": {fld: label for fld, (label, _) in UDF_LABELS.items()},
        "wbs_group": {"source": "wbs", "level": 1},
    }

    # Crew fields P6 has no place for; "renewable" is the converter's default.
    resources = {r["skill_type"]: {k: v for k, v in r.items()
                                   if k not in ("skill_type", "availability_periods")
                                   and not (k == "resource_type" and v == "renewable")}
                 for r in plan["resources"]}
    equipment = {e["equipment_id"]: {k: v for k, v in e.items()
                                     if k not in ("equipment_id", "description", "availability_periods")}
                 for e in plan["equipment"]}
    overrides = {}
    for t in tasks:
        extra = {k: t[k] for k in OVERRIDE_FIELDS if t.get(k)}
        if any(r.get("alternative_skill_types") for r in t["required_resources"]):
            extra["required_resources"] = t["required_resources"]
        if extra:
            overrides[t["task_id"]] = extra
    supplement = {
        "description": "Outage demo (synthetic): plant data that P6 does not hold.",
        "resources": {k: v for k, v in resources.items() if v},
        "equipment": {k: v for k, v in equipment.items() if v},
        "locations": plan["locations"],
        "consumables": plan.get("consumables", []),
        "plant_systems": plan.get("plant_systems", []),
        "safety_functions": plan.get("safety_functions", []),
        "task_overrides": overrides,
    }
    return xer, mapping, supplement


def _json(obj) -> str:
    return json.dumps(obj, indent=2, ensure_ascii=False) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--check", action="store_true", help="fail if the committed files differ")
    args = ap.parse_args(argv)
    plan = json.loads(PLAN_PATH.read_text(encoding="utf-8"))
    xer, mapping, supplement = build(plan)
    outputs = [(XER_PATH, xer.encode("cp1252")),
               (MAPPING_PATH, _json(mapping).encode("utf-8")),
               (SUPPLEMENT_PATH, _json(supplement).encode("utf-8"))]
    if args.check:
        stale = [p.name for p, data in outputs if not p.is_file() or p.read_bytes() != data]
        if stale:
            print("out of date: " + ", ".join(stale), file=sys.stderr)
            return 1
        print("up to date")
        return 0
    for p, data in outputs:
        p.write_bytes(data)
        print(f"wrote {p.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
