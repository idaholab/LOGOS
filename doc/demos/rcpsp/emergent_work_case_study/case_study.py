# Copyright 2020, Battelle Energy Alliance, LLC
# ALL RIGHTS RESERVED
"""
Emergent-work case study: unconstrained vs resource-constrained schedule impact.

For the same emergent event, inserted at the same
point of the same outage plan, with the same duration distribution and seed,
DACKAR's outage pipeline (Stages A-G) is run twice:

- **CPM**: Stage E's unconstrained critical-path Monte Carlo (crews, equipment,
  dose and system constraints ignored);
- **RC**:  Stage E with the LOGOS schedule engine
  (``CPM.dackar_adapter.LogosScheduleAdapter``): the job is inserted into the
  resource-constrained schedule and its duration sampled through the scheduler.

Data: DACKAR's synthetic Millbrook Unit 2 case (``examples/outage/millbrook_u2``),
whose RF-22 outage is LOGOS's ``doc/demos/rcpsp/outage_demo/npp_outage.json``.

The plan of record is the best sequence the scheduler finds: every static
priority rule is tried on the RF-22 plan and the one with the shortest
resource-constrained finish is used throughout (the default rule's plan is
reported for contrast).  The adapter then keeps that sequence when a job is
inserted (``priority_policy='baseline'``), so a delay is the job's own effect.

- Part 1 runs the three RF-22 scenarios end to end (A-G).
- Part 2 replays every emergent job recorded in RF-22 at its recorded duration.
- Part 3 inserts one standard job (12 h, 2 mechanics) after every activity of
  the plan, to show where float on the critical-path network hides a delay.

DACKAR is located with ``$DACKAR_ROOT`` (default: a ``DACKAR`` checkout next to
this LOGOS checkout).  Run from anywhere::

    python doc/demos/rcpsp/emergent_work_case_study/case_study.py [--samples N] [--out DIR]

It writes ``results.json``, ``results.md`` and ``case_study.png`` to ``--out``
(default: this folder).
"""
from __future__ import annotations

import argparse
import contextlib
import json
import logging
import math
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

HERE = Path(__file__).resolve().parent
LOGOS_ROOT = HERE.parents[3]
sys.path.insert(0, str(LOGOS_ROOT / "src"))

from CPM import priority_rules  # noqa: E402
from CPM.dackar_adapter import LogosScheduleAdapter  # noqa: E402
from CPM.monte_carlo import _baseline_priorities  # noqa: E402

JsonDict = Dict[str, Any]

PLAN_FILE = LOGOS_ROOT / "doc" / "demos" / "rcpsp" / "outage_demo" / "npp_outage.json"
OUTAGE_ID = "RF-22"
SEED = 20261222

# Crews for the emergent jobs (the dataset records only the discipline).
# RCP seal work matches the RCS leak check it follows (2 mechanics).
CREWS: Dict[str, List[JsonDict]] = {
    "2RCS-P-001A": [{"skill_type": "MECHANIC", "crew_count": 2}],
    "2RCS-E-001A": [{"skill_type": "MECHANIC", "crew_count": 2}],
    "2RCS-S-014A": [{"skill_type": "MECHANIC", "crew_count": 2}],
    "2SIS-V-012A": [{"skill_type": "MECHANIC", "crew_count": 2}],
    "2EGS-G-001A": [{"skill_type": "MECHANIC", "crew_count": 2}],
    "2EPS-B-001B": [{"skill_type": "ELECTRICIAN", "crew_count": 2}],
    "2AFW-V-033A": [{"skill_type": "MECHANIC", "crew_count": 1}],
}

SCENARIOS = ("RCP1_SEAL_LEAK", "SNUBBER_SCOPE", "AFW_DRAIN_VALVE")

SCENARIO_NAMES = {"RCP1_SEAL_LEAK": "RCP-1 seal leak",
                  "SNUBBER_SCOPE": "Snubber scope expansion",
                  "AFW_DRAIN_VALVE": "AFW drain valve leak"}

# Part 3: the standard job inserted after every activity.
SWEEP_JOB_HOURS = 12.0
SWEEP_CREW = [{"skill_type": "MECHANIC", "crew_count": 2}]


# ---------------------------------------------------------------------------
# DACKAR imports
# ---------------------------------------------------------------------------

def _dackar_root() -> Path:
    """The DACKAR checkout to use: ``DACKAR_ROOT``, else ``../DACKAR``.

    Returns
    -------
    Path
        The checkout's root (it has ``src/dackar``).

    Raises
    ------
    SystemExit
        If there is no DACKAR checkout there.
    """
    root = Path(os.environ.get("DACKAR_ROOT", LOGOS_ROOT.parent / "DACKAR")).resolve()
    if not (root / "src" / "dackar").is_dir():
        raise SystemExit(f"DACKAR not found at {root}; set DACKAR_ROOT to a DACKAR checkout")
    return root


def import_dackar():
    """Make DACKAR's package and the Millbrook Unit 2 example importable."""
    root = _dackar_root()
    for sub in ("src", "examples/outage/millbrook_u2",
                "examples/outage/unexpected_act_workflow_1",
                "examples/outage/unexpected_act_workflow_2"):
        p = str(root / sub)
        if p not in sys.path:
            sys.path.insert(0, p)
    import millbrook_u2_case as u2  # noqa: E402
    from dackar.outage.stages.stage_e_schedule import (  # noqa: E402
        ScheduleImpactAssessor, ScheduleImpactConfig)
    from dackar.outage.stages.stage_f_options import InsertionOptionGenerator  # noqa: E402
    from dackar.outage.stages.stage_g_recommendation import RecommendationSynthesizer  # noqa: E402
    return u2, ScheduleImpactAssessor, ScheduleImpactConfig, InsertionOptionGenerator, \
        RecommendationSynthesizer


@contextlib.contextmanager
def _quiet():
    """Silence per-run scheduler INFO logging (and DACKAR's NLP import notice)."""
    loggers = [logging.getLogger(n) for n in ("CPM", "dackar")]
    old = [lg.level for lg in loggers]
    for lg in loggers:
        lg.setLevel(logging.WARNING)
    try:
        yield
    finally:
        for lg, lvl in zip(loggers, old):
            lg.setLevel(lvl)


class _InsertAfter:
    """Precomputed insertion point for Stage E (``schedule_context``)."""

    def __init__(self, emergent_task_id: str, after: str, before: Optional[str]):
        """Insert ``emergent_task_id`` after ``after`` and before ``before``.

        Parameters
        ----------
        emergent_task_id : str
            The job's id in Stage E.
        after, before : str or None
            The insertion task pair; ``before`` None means END.
        """
        self.after_task_id = after
        self.insertion_on_cp = None
        self._ip = {"emergent_task_id": emergent_task_id, "after_task_id": after,
                    "before_task_id": before, "outage_phase": "unknown",
                    "proposed_start": None, "proposed_finish": None}

    def to_insertion_point(self) -> JsonDict:
        """The insertion point in Stage E's form.

        Returns
        -------
        dict
            A copy, with no proposed start or finish.
        """
        return dict(self._ip)


def _first_successor(adapter: LogosScheduleAdapter, task_id: str) -> Optional[str]:
    """The first successor of ``task_id`` in the RF-22 plan, or None for END."""
    pert = adapter.build(adapter.load(OUTAGE_ID))
    act = pert.task_to_activity[task_id]
    succ = pert.forwardDict.get(act) or []
    return succ[0].name if succ else None


# ---------------------------------------------------------------------------
# Part 1: three scenarios through Stages A-G, CPM vs RC
# ---------------------------------------------------------------------------

def _stage_e(dackar, adapter, engine: bool, n_samples: int):
    """DACKAR's Stage E on the RF-22 plan, with the adapter as engine or without one."""
    _, Assessor, Config, _, _ = dackar
    cfg = Config(monte_carlo_runs=n_samples, random_seed=SEED, baseline_schedule_version="")
    return Assessor(cfg, schedule_loader=adapter.load, schedule_graph_builder=adapter,
                    schedule_engine=adapter if engine else None)


def run_scenario(dackar, adapter, name: str, n_samples: int) -> JsonDict:
    """One Millbrook Unit 2 scenario through Stages A-G, critical path vs crews.

    Stages A-D come from the example; Stage E runs twice (without and with
    the adapter), and Stages F and G run on each result.
    """
    u2, _, _, OptionGen, Synth = dackar
    with _quiet():
        base = u2.run_scenario(name)  # Stages A-D (and the example's own E-G)
    spec = u2.SCENARIO_SPECS[name]
    truth = u2._ground_truth(spec["component_id"])
    activity = u2._activity(name)
    activity["outage_id"] = OUTAGE_ID
    activity["required_resources"] = CREWS[spec["component_id"]]
    anchor = truth["logos_anchor_task"]
    ctx = _InsertAfter(f"EA::{activity['activity_id']}", anchor,
                       _first_successor(adapter, anchor))
    run_ctx = {"run_id": f"CASE-1.4::{name}", "started_at": activity["detection_timestamp"]}

    out: JsonDict = {"scenario": name, "component_id": spec["component_id"],
                     "inserted_after": anchor, "crew": CREWS[spec["component_id"]],
                     "duration_distribution": base["analogs"]["duration_distribution"],
                     "recorded_duration_hours": truth["actual_duration_hrs"]}
    for label, engine in (("cpm", False), ("rc", True)):
        with _quiet():
            stage_e = _stage_e(dackar, adapter, engine, n_samples)
            schedule = stage_e.assess(activity, base["intake"], base["analogs"], run_ctx,
                                      schedule_context=ctx)
            options = OptionGen().generate(activity, base["intake"], base["temporal"],
                                           schedule, base["analogs"], run_ctx)
            rec = Synth().synthesize(activity, base["intake"], base["timeline"],
                                     base["temporal"], base["analogs"], schedule, options,
                                     run_ctx)
        cp, fa = schedule["cp_impact"], schedule["float_analysis"]
        out[label] = {
            "method": cp.get("method"),
            "baseline_hours": cp.get("baseline_cp_hours"),
            "p50_hours": cp.get("estimated_new_cp_hours"),
            "p80_hours": cp.get("p80_cp_hours"),
            "p90_hours": cp.get("p90_cp_hours"),
            "delay_p50_hours": cp.get("cp_drag_hours"),
            "delay_p90_hours": (None if cp.get("p90_cp_hours") is None
                                else round(max(0.0, cp["p90_cp_hours"] - cp["baseline_cp_hours"]), 2)),
            "criticality_index": cp.get("cp_sensitivity_score"),
            "criticality_label": fa.get("criticality_label"),
            "criticality_basis": fa.get("criticality_basis"),
            "decision": rec["decision_status"],
            "recommended_option": (rec.get("primary_recommendation") or {}).get("option_type"),
        }
    return out


# ---------------------------------------------------------------------------
# Part 2: every recorded RF-22 emergent job at its recorded duration
# ---------------------------------------------------------------------------

def replay_recorded(dackar, adapter) -> List[JsonDict]:
    """Stage E for each emergent job recorded in RF-22, at its recorded duration."""
    u2 = dackar[0]
    rows = []
    cpm_pert = adapter.build(adapter.load(OUTAGE_ID))
    cpm_base = cpm_pert.getProjectDuration()
    for truth in u2.load_dataset()["rf22_ground_truth"]:
        cid, anchor, dur = truth["component_id"], truth["logos_anchor_task"], truth["actual_duration_hrs"]
        before = _first_successor(adapter, anchor)
        tid = f"EA::{truth['activity_id']}"
        cpm = cpm_pert.clone_for_analysis()
        cpm.insert_task({"task_id": tid, "duration": dur,
                         "successors": [before] if before else []},
                        after_task_id=anchor, before_task_id=before)
        cpm.resetInfo()
        cpm.generateInfo()
        with _quiet():
            rc = adapter.assess_insertion({
                "outage_id": OUTAGE_ID,
                "emergent_task": {"task_id": tid, "planned_duration_hours": dur,
                                  "duration_distribution": None,
                                  "required_resources": CREWS[cid]},
                "insertion": {"after_task_id": anchor, "before_task_id": before},
            })
        rows.append({
            "component_id": cid, "inserted_after": anchor, "recorded_duration_hours": dur,
            "crew": CREWS[cid],
            "cpm_delay_hours": round(max(0.0, cpm.getProjectDuration() - cpm_base), 2),
            "rc_delay_hours": round(rc["planned_finish_hours"] - rc["baseline_finish_hours"], 2),
            "rc_on_critical_chain": bool(rc["emergent_criticality"]),
        })
    return rows


# ---------------------------------------------------------------------------
# Plan of record: the best static priority rule
# ---------------------------------------------------------------------------

def _static_rules() -> List[str]:
    """Names of the priority rules whose values depend only on the plan."""
    out = []
    for name in priority_rules.PRIORITY_RULE_NAMES:
        spec = priority_rules.get_rule(name)
        if all(priority_rules.get_rule(c).kind == "static" for c in (spec.components or (name,))):
            out.append(name)
    return out


def choose_rule(adapter: LogosScheduleAdapter) -> JsonDict:
    """Resource-constrained RF-22 finish under every static rule; pick the shortest."""
    plan = adapter.build(adapter.load(OUTAGE_ID))
    finishes: Dict[str, float] = {}
    for rule in [""] + _static_rules():  # "" = the scheduler's default (slack-based)
        pert = plan.clone_for_analysis()
        pert.priorities = _baseline_priorities(pert, rule)
        res = pert.calculateScheduleWithResources(adapter.sgs, priority_rule=rule)
        if res["n_completed"] >= res["n_activities"]:
            finishes[rule] = float(res["scheduled_duration"])
    best = min(finishes, key=lambda r: (finishes[r], r != ""))
    return {"rule": best, "finish_hours": finishes[best],
            "default_finish_hours": finishes.get(""),
            "rules_tried": len(finishes),
            "rules_at_best": sorted(r or "(default)" for r, f in finishes.items()
                                    if f == finishes[best])}


# ---------------------------------------------------------------------------
# Part 3: one standard job after every activity
# ---------------------------------------------------------------------------

def sweep(adapter: LogosScheduleAdapter) -> JsonDict:
    """Insert a 12 h, 2-mechanic job after every activity; delay on float vs with crews."""
    plan = adapter.build(adapter.load(OUTAGE_ID))
    cpm_base = plan.getProjectDuration()
    rows = []
    for act in plan.forwardDict:
        if act.name in ("START", "END"):
            continue
        before = _first_successor(adapter, act.name)
        cpm = plan.clone_for_analysis()
        cpm.insert_task({"task_id": "EA::SWEEP", "duration": SWEEP_JOB_HOURS,
                         "successors": [before] if before else []},
                        after_task_id=act.name, before_task_id=before)
        cpm.resetInfo()
        cpm.generateInfo()
        rc = adapter.assess_insertion({
            "outage_id": OUTAGE_ID,
            "emergent_task": {"task_id": "EA::SWEEP", "planned_duration_hours": SWEEP_JOB_HOURS,
                              "required_resources": SWEEP_CREW},
            "insertion": {"after_task_id": act.name, "before_task_id": before},
        })
        rows.append({"inserted_after": act.name,
                     "cpm_delay_hours": round(max(0.0, cpm.getProjectDuration() - cpm_base), 2),
                     "rc_delay_hours": round(rc["planned_finish_hours"] - rc["baseline_finish_hours"], 2)})
    hidden = [r for r in rows if r["rc_delay_hours"] > r["cpm_delay_hours"]]
    return {
        "job_hours": SWEEP_JOB_HOURS, "crew": SWEEP_CREW, "rows": rows,
        "n_points": len(rows),
        "n_cpm_delay": sum(r["cpm_delay_hours"] > 0 for r in rows),
        "n_rc_delay": sum(r["rc_delay_hours"] > 0 for r in rows),
        "n_rc_larger": len(hidden),
        "n_rc_only": sum(r["cpm_delay_hours"] == 0 for r in hidden),
        "n_cpm_larger": sum(r["cpm_delay_hours"] > r["rc_delay_hours"] for r in rows),
        "n_negative": sum(r["rc_delay_hours"] < 0 for r in rows),
        "max_rc_delay_hours": max(r["rc_delay_hours"] for r in rows),
    }


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def _h(x) -> str:
    """Hours for a table cell: a dash for None or infinity."""
    if x is None or (isinstance(x, float) and not math.isfinite(x)):
        return "—"
    return f"{x:g}"


def to_markdown(results: JsonDict) -> str:
    """The tables of ``results.md``."""
    sc, rp, sw, pr = (results["scenarios"], results["recorded_jobs"], results["sweep"],
                      results["plan_of_record"])
    others = [r for r in pr["rules_at_best"] if r != pr["rule"]]
    lines = [
        "# Emergent-work case study: results",
        "",
        f"Generated by `case_study.py` ({results['n_samples']} samples per run, seed "
        f"{results['seed']}).",
        "",
        "## The plan",
        "",
        f"- Unconstrained (CPM) finish: **{_h(results['cpm_baseline_hours'])} h**.",
        f"- Resource-constrained finish, plan of record: **{_h(pr['finish_hours'])} h**, with "
        f"priority rule `{pr['rule'] or 'default'}`, the shortest of {pr['rules_tried'] - 1} static "
        "rules and the default" + (f" (tied with {', '.join(f'`{r}`' for r in others)})" if others else "")
        + ".",
        f"- With the scheduler's default rule the same plan finishes at "
        f"**{_h(pr['default_finish_hours'])} h**: the sequence matters as much as the crews.",
        "",
        "## Part 1: three RF-22 scenarios, Stages A–G",
        "",
        "Same insertion point, duration distribution and seed; only Stage E's "
        "calculation differs. Delays are against each method's own baseline.",
        "",
        "| Scenario | Inserted after | Method | P50 delay (h) | P90 delay (h) | "
        "Critical in | Criticality | Decision |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for r in sc:
        for label, name in (("cpm", "CPM"), ("rc", "Resource-constrained")):
            m = r[label]
            ci = m["criticality_index"]
            lines.append(
                f"| {r['scenario']} | {r['inserted_after']} | {name} | {_h(m['delay_p50_hours'])} | "
                f"{_h(m['delay_p90_hours'])} | {'—' if ci is None else f'{ci:.0%}'} of samples | "
                f"{m['criticality_label']} | {m['decision']} |")
    lines += [
        "",
        "## Part 2: every emergent job recorded in RF-22, at its recorded duration",
        "",
        "| Component | Inserted after | Duration (h) | Crew | CPM delay (h) | "
        "Resource-constrained delay (h) |",
        "|---|---|---|---|---|---|",
    ]
    for r in rp:
        crew = ", ".join(f"{c['crew_count']} {c['skill_type'].lower()}" for c in r["crew"])
        lines.append(f"| {r['component_id']} | {r['inserted_after']} | {_h(r['recorded_duration_hours'])} | "
                     f"{crew} | {_h(r['cpm_delay_hours'])} | {_h(r['rc_delay_hours'])} |")
    s = results["summary"]
    lines += [
        "",
        f"Jobs that delay the outage: **{s['cpm_delaying']}** of {s['n_jobs']} unconstrained, "
        f"**{s['rc_delaying']}** of {s['n_jobs']} resource-constrained. Total delay if each "
        f"happened alone: {_h(s['cpm_total_delay_hours'])} h vs {_h(s['rc_total_delay_hours'])} h.",
        "",
        f"## Part 3: a {_h(sw['job_hours'])} h, 2-mechanic job after each of the "
        f"{sw['n_points']} activities",
        "",
        f"- The unconstrained view shows a delay at **{sw['n_cpm_delay']}** points; the "
        f"resource-constrained view at **{sw['n_rc_delay']}**.",
        f"- At **{sw['n_rc_only']}** points the job sits in float on the critical-path network "
        "but still delays the outage, because it takes mechanics the plan needs elsewhere.",
        f"- The resource-constrained delay is larger at {sw['n_rc_larger']} points and smaller "
        f"at {sw['n_cpm_larger']}; the largest is **{_h(sw['max_rc_delay_hours'])} h** for a "
        f"{_h(sw['job_hours'])} h job.",
        f"- Points where inserting the job made the plan finish earlier: {sw['n_negative']}.",
        "",
        "| Inserted after | CPM delay (h) | Resource-constrained delay (h) |",
        "|---|---|---|",
    ]
    for r in sorted(sw["rows"], key=lambda r: (-r["rc_delay_hours"], -r["cpm_delay_hours"])):
        if r["rc_delay_hours"] or r["cpm_delay_hours"]:
            lines.append(f"| {r['inserted_after']} | {_h(r['cpm_delay_hours'])} | "
                         f"{_h(r['rc_delay_hours'])} |")
    lines += ["", f"The other {sum(1 for r in sw['rows'] if not (r['rc_delay_hours'] or r['cpm_delay_hours']))} "
              "points show no delay either way.", ""]
    return "\n".join(lines)


def plot(results: JsonDict, path: Path) -> None:
    """Two panels: the three scenarios (Part 1) and the job sweep (Part 3)."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    ink, muted, grid, surface = "#191919", "#666666", "#e5e5e5", "#ffffff"
    c_cpm, c_rc = "#9c9c9c", "#257de0"   # neutral reference vs categorical slot 1
    labels = {"cpm": "Unconstrained (CPM)", "rc": "Resource-constrained"}
    fig, (ax1, ax2) = plt.subplots(
        1, 2, figsize=(12, 5.6), constrained_layout=True, facecolor=surface,
        gridspec_kw={"width_ratios": [1, 1.25]})

    # Part 1: P50 (dot) to P90 (tick) per method.
    sc = results["scenarios"]
    xmax = max(1.0, max((r[k]["delay_p90_hours"] or 0.0) for r in sc for k in ("cpm", "rc")))
    for i, r in enumerate(sc):
        for off, key, color in ((-0.17, "cpm", c_cpm), (0.17, "rc", c_rc)):
            m, y = r[key], i + off
            p50, p90 = m["delay_p50_hours"] or 0.0, m["delay_p90_hours"] or 0.0
            ax1.plot([p50, p90], [y, y], color=color, lw=2, solid_capstyle="round", zorder=1)
            ax1.scatter([p90], [y], marker="|", s=90, color=color, lw=2, zorder=2)
            ax1.scatter([p50], [y], s=48, color=color, edgecolor=surface, lw=2, zorder=3,
                        label=labels[key] if i == 0 else None)
            text = f"{p50:g} h" if p90 == p50 else f"{p50:g} to {p90:g} h"
            ax1.text(p90 + xmax * 0.02, y, f"{text} · {m['decision']}", va="center",
                     fontsize=8.5, color=ink)
    ax1.set_yticks(range(len(sc)), [SCENARIO_NAMES.get(r["scenario"], r["scenario"]) for r in sc])
    ax1.set_ylim(len(sc) - 0.5, -0.5)
    ax1.set_xlim(-xmax * 0.03, xmax * 1.45)
    ax1.set_xlabel("Outage delay (h): dot = P50, tick = P90")
    ax1.set_title("Three RF-22 scenarios, with Stage G's decision", loc="left", color=ink,
                  fontsize=11)

    # Part 3: every insertion point with a delay either way, CPM vs RC.
    sw = results["sweep"]
    rows = sorted((r for r in sw["rows"] if r["rc_delay_hours"] or r["cpm_delay_hours"]),
                  key=lambda r: (r["rc_delay_hours"], r["cpm_delay_hours"]))
    ys = range(len(rows))
    for y, r in zip(ys, rows):
        ax2.plot([r["cpm_delay_hours"], r["rc_delay_hours"]], [y, y], color=grid, lw=2, zorder=1)
    ax2.scatter([r["cpm_delay_hours"] for r in rows], ys, s=48, color=c_cpm,
                edgecolor=surface, lw=2, zorder=2, label=labels["cpm"])
    ax2.scatter([r["rc_delay_hours"] for r in rows], ys, s=48, color=c_rc,
                edgecolor=surface, lw=2, zorder=3, label=labels["rc"])
    ax2.axvline(sw["job_hours"], color=muted, lw=1, ls=(0, (3, 3)), zorder=0)
    ax2.text(sw["job_hours"] + 1, -0.9, f"job length ({sw['job_hours']:g} h)",
             fontsize=8.5, color=muted, va="bottom")
    ax2.set_ylim(-1.2, len(rows) - 0.4)
    ax2.set_yticks(list(ys), [f"after {r['inserted_after']}" for r in rows], fontsize=8)
    ax2.set_xlabel("Outage delay (h); one dot where both views agree")
    ax2.set_title(
        f"A {sw['job_hours']:g} h, 2-mechanic job after each activity: {sw['n_rc_only']} of "
        f"{sw['n_points']} points\nlook free on the critical-path network but delay the outage",
        loc="left", color=ink, fontsize=11)

    for ax in (ax1, ax2):
        ax.set_facecolor(surface)
        ax.grid(axis="x", color=grid, lw=0.8)
        ax.set_axisbelow(True)
        for side in ("top", "right", "left"):
            ax.spines[side].set_visible(False)
        ax.spines["bottom"].set_color(grid)
        ax.tick_params(colors=muted, labelsize=9, length=0)
        ax.xaxis.label.set_color(muted)
    ax2.set_xlim(left=-2)
    handles, names = ax2.get_legend_handles_labels()
    fig.legend(handles, names, frameon=False, loc="outside lower center", ncol=2, fontsize=9.5)
    pr = results["plan_of_record"]
    fig.suptitle(
        f"RF-22 plan: {results['cpm_baseline_hours']:g} h on the critical-path network, "
        f"{pr['finish_hours']:g} h with crews and equipment (best of {pr['rules_tried']} "
        f"priority rules; {pr['default_finish_hours']:g} h with the default rule)",
        color=ink, fontsize=11.5, x=0.01, ha="left")
    fig.savefig(path, dpi=160, facecolor=surface)
    plt.close(fig)


def run(n_samples: int = 1000, out: Optional[Path] = None, figure: bool = True) -> JsonDict:
    """Run every part; write ``results.json``, ``results.md`` and the figure to ``out``."""
    dackar = import_dackar()
    with _quiet():
        plan_of_record = choose_rule(LogosScheduleAdapter({OUTAGE_ID: str(PLAN_FILE)}))
        adapter = LogosScheduleAdapter({OUTAGE_ID: str(PLAN_FILE)},
                                       priority_rule=plan_of_record["rule"])
        scenarios = [run_scenario(dackar, adapter, name, n_samples) for name in SCENARIOS]
        recorded = replay_recorded(dackar, adapter)
        swept = sweep(adapter)
    results = {
        "n_samples": n_samples,
        "seed": SEED,
        "plan": str(PLAN_FILE.relative_to(LOGOS_ROOT)),
        "plan_of_record": plan_of_record,
        "cpm_baseline_hours": scenarios[0]["cpm"]["baseline_hours"],
        "rc_baseline_hours": scenarios[0]["rc"]["baseline_hours"],
        "scenarios": scenarios,
        "recorded_jobs": recorded,
        "sweep": swept,
        "summary": {
            "n_jobs": len(recorded),
            "cpm_delaying": sum(r["cpm_delay_hours"] > 0 for r in recorded),
            "rc_delaying": sum(r["rc_delay_hours"] > 0 for r in recorded),
            "cpm_total_delay_hours": round(sum(r["cpm_delay_hours"] for r in recorded), 2),
            "rc_total_delay_hours": round(sum(max(0.0, r["rc_delay_hours"]) for r in recorded), 2),
        },
    }
    if out is not None:
        out.mkdir(parents=True, exist_ok=True)
        (out / "results.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
        (out / "results.md").write_text(to_markdown(results), encoding="utf-8")
        if figure:
            plot(results, out / "case_study.png")
    return results


def main(argv=None) -> int:
    """Command-line entry point (``--samples``, ``--out``, ``--no-figure``)."""
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--samples", type=int, default=1000)
    ap.add_argument("--out", type=Path, default=HERE)
    ap.add_argument("--no-figure", action="store_true")
    args = ap.parse_args(argv)
    results = run(args.samples, args.out, figure=not args.no_figure)
    print(to_markdown(results))
    return 0


if __name__ == "__main__":
    sys.exit(main())
