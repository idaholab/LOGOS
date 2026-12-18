"""Replan page: the selected scenario's overlay panel + execution-mode picker."""
from __future__ import annotations

import json

from prismGui.app._streamlit import st
from prismGui.app.components import _render_issues
from prismGui.domain.replan import replan_preflight
from prismGui.domain.run_config import ModeSelection
from prismGui.domain.scenario import Scenario
from prismGui.app.edit_model import (
    _as_float, _availability_options, _dependency_options, _equipment_availability_options,
    _equipment_options, _location_availability_options, _location_options, _mode_options,
    _resource_options, _task_options,
)
from prismGui.app.scenario_model import (
    _SCN_INTENTS, _add_checkpoint_hour, _add_dependency_suppression, _add_duration_override,
    _add_emergent_dependency,
    _add_emergent_task, _add_equipment_change, _add_location_change, _add_resource_change,
    _add_task_suppression, _current_schedule_payload, _is_whatif, _remove_checkpoint_hour,
    _remove_dependency_suppression,
    _remove_duration_override, _remove_emergent_dependency, _remove_emergent_task,
    _remove_equipment_change, _remove_location_change, _remove_resource_change,
    _remove_task_suppression, _scenario_dependency_suppression_rows, _scenario_duration_rows,
    _scenario_emergent_dependency_rows, _scenario_emergent_task_rows, _scenario_equipment_rows,
    _scenario_is_empty, _scenario_location_rows, _scenario_resource_rows,
    _scenario_task_suppression_rows, _cleared_overlay, _scenario_change_lines,
)
from prismGui.app.plan_of_record_model import (
    _adopt_step, _next_scenario_after_adopt, _por_is_empty, _por_next_asof_floor,
    _por_timeline_rows, _revert_last, _run_is_adoptable,
)
from prismGui.app.view_data import _fmt_clock


def _window_inputs(key_prefix: str, start=None):
    """Shared 'initial hour' + optional 'final hour' inputs for a period-based what-if. Returns
    ``(from_hour, to_hour)`` where ``to_hour is None`` means an open-ended change (from the initial
    hour onward); checking the box reveals a bounded ``[from, to)`` window.

    With a project ``start`` anchor, a live wall-clock caption echoes the picked from/until instants
    below the inputs (it reflects the last committed values and refreshes on the next Streamlit
    rerun). Absent ``start`` the widgets are unchanged."""
    c1, c2 = st.columns([1, 1])
    from_hour = c1.number_input("From hour", min_value=0.0, value=0.0, step=1.0,
                                key=f"{key_prefix}_from")
    bounded = c2.checkbox("Set final hour (bounded window)", value=False, key=f"{key_prefix}_bounded",
                          help="Leave unchecked for an open-ended change — the new value holds from "
                               "the initial hour to the end of the horizon.")
    to_hour = None
    if bounded:
        to_hour = st.number_input("Until hour", min_value=float(from_hour), value=float(from_hour) + 1.0,
                                  step=1.0, key=f"{key_prefix}_to")
    if start is not None:
        clock = (f"from {_fmt_clock(from_hour, start)}" if to_hour is None
                 else f"{_fmt_clock(from_hour, start)} – {_fmt_clock(to_hour, start)}")
        st.caption(f"↳ wall-clock: {clock}")
    return from_hour, to_hour


def _window_label(from_hour, to_hour, start=None) -> str:
    """Human window text: 'from hour X' (open-ended) or 'from hour X until Y' (bounded ``[from, to)``).
    With a project ``start`` anchor a wall-clock companion is appended in parentheses (from/until are
    datable instants); ``start=None`` reproduces the bare-hours string byte-for-byte."""
    base = (f"from hour {from_hour:g}" if to_hour is None
            else f"from hour {from_hour:g} until {to_hour:g}")
    if start is None:
        return base
    clock = (f"from {_fmt_clock(from_hour, start)}" if to_hour is None
             else f"{_fmt_clock(from_hour, start)} – {_fmt_clock(to_hour, start)}")
    return f"{base} ({clock})"


def _location_period_caption(p) -> str:
    """One current-location period as text; the worker cap is shown only when the baseline sets one."""
    base = f"[{p['start_date']} … {p['end_date']}) × {p['max_concurrent_tasks']} tasks"
    mw = p.get("max_concurrent_workers")
    return base if mw is None else base + f", {mw} workers"


# --- draft model -------------------------------------------------------------
# The manual panel edits a DRAFT of the current scenario, not the stored scenario: every add/remove
# stages into ``st.session_state[_SCN_DRAFTS][scenario_id]``, and only **Save** commits the draft to
# the session (``add_scenario``). So an in-progress edit never affects a Run until saved, **Discard**
# reverts to the stored overlay, and switching scenarios keeps each one's own in-progress draft.
_SCN_DRAFTS = "prism_scn_drafts"

def _draft_store() -> dict:
    """The per-scenario draft map held on session_state ({scenario_id: draft Scenario})."""
    return st.session_state.setdefault(_SCN_DRAFTS, {})

def _current_draft(session, cur_id: str) -> Scenario:
    """The editing draft for ``cur_id``, seeded from the stored scenario on first touch (or when the
    stored id changed under the same slot). Always returns a Scenario bound to the current schedule."""
    drafts = _draft_store()
    draft = drafts.get(cur_id)
    if draft is None or draft.scenario_id != cur_id:
        draft = session.get_scenario()
        drafts[cur_id] = draft
    return draft

def _stage(session, new_scenario: Scenario, *, success_msg: str) -> Scenario:
    """Stage an edited overlay into the current scenario's DRAFT (does NOT persist to the session —
    Save commits it) and return it, so the caller re-reads the draft within the same rerun. Shows a
    toast; the panel writes the final draft to the store after all tabs. (``session`` is unused but
    kept so all 16 tab call sites stay uniform.)"""
    _draft_store()[new_scenario.scenario_id] = new_scenario
    if _scenario_is_empty(new_scenario):
        st.info("Draft is now empty — saving would make the run use the plain baseline.")
    else:
        st.success(success_msg)
    return new_scenario

def _render_duration_tab(session, baseline, scenario, raw_tree) -> Scenario:
    """Task duration override tab. Returns the (possibly updated) scenario so the caller re-reads
    the current overlay after an add/remove within the same rerun."""
    tasks = _task_options(raw_tree)
    if not tasks:
        st.caption("No tasks to override.")
    else:
        t_labels = [f"{t['task_id']} (current {t['duration']}h)" for t in tasks]
        t_pick = st.selectbox("Task", range(len(tasks)), format_func=lambda k: t_labels[k],
                              key="prism_scn_dur_task")
        chosen_t = tasks[t_pick]
        dur = st.number_input("Override duration (hours)", min_value=0.0,
                              value=float(_as_float(chosen_t["duration"], 1.0)),
                              step=1.0, key="prism_scn_dur_hours")
        if st.button("Add duration override", key="prism_scn_dur_add"):
            scenario = _stage(
                session, _add_duration_override(scenario, baseline, chosen_t["task_id"], dur),
                success_msg=f"Scenario: {chosen_t['task_id']} duration → {dur:g}h.")

    for row in _scenario_duration_rows(scenario):
        c1, c2 = st.columns([4, 1])
        c1.caption(f"• {row['task_id']} → {row['duration_hours']:g}h")
        if c2.button("Remove", key=f"prism_scn_dur_rm_{row['task_id']}"):
            scenario = _stage(
                session, _remove_duration_override(scenario, baseline, row["task_id"]),
                success_msg=f"Removed duration override for {row['task_id']}.")
    return scenario


def _render_skills_tab(session, baseline, scenario, raw_tree) -> Scenario:
    """Skill-pool availability what-if tab (intent-tagged: a roster correction is redirected to
    the Plan editor, never authored here). A bounded ``[from, until)`` window is optional."""
    start = baseline.content.meta.start_date
    intent = st.radio("This change is a…", _SCN_INTENTS, index=0, horizontal=True,
                      key="prism_scn_res_intent")
    pools = _resource_options(raw_tree)
    if not pools:
        st.caption("No resource pools in this plan.")
    else:
        r_labels = [f"{p['skill_type']} ({p['n_periods']} period(s))" for p in pools]
        r_pick = st.selectbox("Skill pool", range(len(pools)),
                              format_func=lambda k: r_labels[k], key="prism_scn_res_pool")
        chosen_r = pools[r_pick]
        existing = _availability_options(raw_tree, chosen_r["index"])
        if existing:
            st.caption("Current availability: " + "; ".join(
                f"[{p['start_date']} … {p['end_date']}) × {p['available_count']}"
                for p in existing))
        from_hour, to_hour = _window_inputs("prism_scn_res", start=start)
        new_count = st.number_input("New available count", min_value=0, value=0, step=1,
                                    key="prism_scn_res_count")
        if _is_whatif(intent):
            if st.button("Add resource what-if", key="prism_scn_res_add"):
                scenario = _stage(
                    session,
                    _add_resource_change(scenario, baseline, chosen_r["skill_type"],
                                         from_hour, new_count, to_hour=to_hour),
                    success_msg=(f"Scenario: {chosen_r['skill_type']} → {int(new_count)} "
                                 f"{_window_label(from_hour, to_hour, start=start)}."))
        else:
            st.info(
                "A roster **correction** is a baseline change, not a what-if. Make it in the "
                "**Resources & availability** tab of the plan editor above (open a draft → "
                "change the pool's available count → commit). That keeps the correction in "
                "your baseline, where scheduling and provenance expect it.")

    for row in _scenario_resource_rows(scenario):
        c1, c2 = st.columns([4, 1])
        c1.caption(f"• {row['skill_type']} → {row['new_count']} "
                   f"{_window_label(row['from_hour'], row['to_hour'], start=start)}")
        if c2.button("Remove", key=f"prism_scn_res_rm_{row['index']}"):
            scenario = _stage(
                session, _remove_resource_change(scenario, baseline, row["index"]),
                success_msg=f"Removed resource change for {row['skill_type']}.")
    return scenario


def _render_equipment_tab(session, baseline, scenario, raw_tree) -> Scenario:
    """Equipment availability what-if tab (e.g. a crane out of service for a window). A bounded
    ``[from, until)`` window is optional; ``new quantity = 0`` == out of service."""
    start = baseline.content.meta.start_date
    st.caption("A what-if change to equipment availability. To permanently correct equipment "
               "availability, edit the baseline on the **Plan** page instead.")
    equip = _equipment_options(raw_tree)
    if not equip:
        st.caption("No equipment in this plan.")
    else:
        e_labels = [f"{e['equipment_id']} ({e['n_periods']} period(s))" for e in equip]
        e_pick = st.selectbox("Equipment", range(len(equip)),
                              format_func=lambda k: e_labels[k], key="prism_scn_eqp_pick")
        chosen_e = equip[e_pick]
        existing = _equipment_availability_options(raw_tree, chosen_e["index"])
        if existing:
            st.caption("Current availability: " + "; ".join(
                f"[{p['start_date']} … {p['end_date']}) × {p['quantity_available']}"
                for p in existing))
        from_hour, to_hour = _window_inputs("prism_scn_eqp", start=start)
        new_qty = st.number_input("New quantity available", min_value=0, value=0, step=1,
                                  key="prism_scn_eqp_qty")
        if st.button("Add equipment what-if", key="prism_scn_eqp_add"):
            scenario = _stage(
                session,
                _add_equipment_change(scenario, baseline, chosen_e["equipment_id"],
                                      from_hour, new_qty, to_hour=to_hour),
                success_msg=(f"Scenario: {chosen_e['equipment_id']} → {int(new_qty)} "
                             f"{_window_label(from_hour, to_hour, start=start)}."))

    for row in _scenario_equipment_rows(scenario):
        c1, c2 = st.columns([4, 1])
        c1.caption(f"• {row['equipment_id']} → {row['new_quantity']} "
                   f"{_window_label(row['from_hour'], row['to_hour'], start=start)}")
        if c2.button("Remove", key=f"prism_scn_eqp_rm_{row['index']}"):
            scenario = _stage(
                session, _remove_equipment_change(scenario, baseline, row["index"]),
                success_msg=f"Removed equipment change for {row['equipment_id']}.")
    return scenario


def _render_locations_tab(session, baseline, scenario, raw_tree) -> Scenario:
    """Location concurrency-cap what-if tab. Sets max concurrent tasks (always) and, optionally,
    max concurrent workers; leaving the worker box unchecked keeps the baseline worker cap."""
    start = baseline.content.meta.start_date
    st.caption("A what-if change to a location's concurrency caps. To permanently correct a "
               "location, edit the baseline on the **Plan** page instead.")
    locs = _location_options(raw_tree)
    if not locs:
        st.caption("No locations in this plan.")
    else:
        l_labels = [f"{lo['location_id']} ({lo['n_periods']} period(s))" for lo in locs]
        l_pick = st.selectbox("Location", range(len(locs)),
                              format_func=lambda k: l_labels[k], key="prism_scn_loc_pick")
        chosen_l = locs[l_pick]
        existing = _location_availability_options(raw_tree, chosen_l["index"])
        if existing:
            st.caption("Current availability: " + "; ".join(
                _location_period_caption(p) for p in existing))
        from_hour, to_hour = _window_inputs("prism_scn_loc", start=start)
        c1, c2 = st.columns([1, 1])
        new_tasks = c1.number_input("New max concurrent tasks", min_value=0, value=0, step=1,
                                    key="prism_scn_loc_tasks")
        set_workers = c2.checkbox("Also set max concurrent workers", value=False,
                                  key="prism_scn_loc_setw")
        new_workers = None
        if set_workers:
            new_workers = st.number_input("New max concurrent workers", min_value=0, value=0,
                                          step=1, key="prism_scn_loc_workers")
        if st.button("Add location what-if", key="prism_scn_loc_add"):
            scenario = _stage(
                session,
                _add_location_change(scenario, baseline, chosen_l["location_id"], from_hour,
                                     new_tasks, to_hour=to_hour,
                                     new_max_concurrent_workers=new_workers),
                success_msg=(f"Scenario: {chosen_l['location_id']} tasks → {int(new_tasks)}"
                             + ("" if new_workers is None else f", workers → {int(new_workers)}")
                             + f" {_window_label(from_hour, to_hour, start=start)}."))

    for row in _scenario_location_rows(scenario):
        c1, c2 = st.columns([4, 1])
        wtxt = ("" if row["new_max_concurrent_workers"] is None
                else f", workers → {row['new_max_concurrent_workers']}")
        c1.caption(f"• {row['location_id']} tasks → {row['new_max_concurrent_tasks']}{wtxt} "
                   f"{_window_label(row['from_hour'], row['to_hour'], start=start)}")
        if c2.button("Remove", key=f"prism_scn_loc_rm_{row['index']}"):
            scenario = _stage(
                session, _remove_location_change(scenario, baseline, row["index"]),
                success_msg=f"Removed location change for {row['location_id']}.")
    return scenario


def _render_emergent_task_section(session, baseline, scenario, raw_tree) -> Scenario:
    """Author an emergent (added) task. Limited to the fields materialize writes; no hold point is
    authored here (materialize forces ``is_hold_point:False`` — the schema's vacuous conditional).
    An id colliding with a baseline or already-added task is rejected up front (materialize would
    also reject it → EMERGENT_ID_COLLISION). Referential validity (ghost skill/equipment/location)
    is checked by materialize at Run time."""
    st.markdown("**Add a task**")
    existing_ids = {t["task_id"] for t in _task_options(raw_tree)}
    existing_ids |= {r["task_id"] for r in _scenario_emergent_task_rows(scenario)}

    new_id = st.text_input("New task id", key="prism_scn_act_task_id").strip()
    desc = st.text_input("Description (optional)", key="prism_scn_act_task_desc").strip()
    dur = st.number_input("Duration (hours)", min_value=0.0, value=1.0, step=1.0,
                          key="prism_scn_act_task_dur")

    loc_opts = _location_options(raw_tree)
    loc_labels = ["(no location)"] + [lo["location_id"] for lo in loc_opts]
    loc_pick = st.selectbox("Location", range(len(loc_labels)),
                            format_func=lambda k: loc_labels[k], key="prism_scn_act_task_loc")
    location_id = None if loc_pick == 0 else loc_opts[loc_pick - 1]["location_id"]

    skill_opts = [p["skill_type"] for p in _resource_options(raw_tree)]
    chosen_skills = st.multiselect("Required skills", skill_opts, key="prism_scn_act_task_skills")
    req_resources = [
        (sk, int(st.number_input(f"Crew for {sk}", min_value=1, value=1, step=1,
                                 key=f"prism_scn_act_task_crew_{sk}")))
        for sk in chosen_skills
    ]

    equip_opts = [e["equipment_id"] for e in _equipment_options(raw_tree)]
    chosen_equip = st.multiselect("Required equipment", equip_opts, key="prism_scn_act_task_equip")
    req_equipment = [
        (eq, int(st.number_input(f"Quantity for {eq}", min_value=1, value=1, step=1,
                                 key=f"prism_scn_act_task_eqty_{eq}")))
        for eq in chosen_equip
    ]

    collision = bool(new_id) and new_id in existing_ids
    if collision:
        st.warning(f"Task id “{new_id}” already exists — choose a new id.")
    if st.button("Add task", key="prism_scn_act_task_add", disabled=(not new_id or collision)):
        scenario = _stage(
            session,
            _add_emergent_task(scenario, baseline, new_id, dur, description=desc or None,
                               location_id=location_id, required_resources=req_resources,
                               required_equipment=req_equipment),
            success_msg=f"Scenario: added task {new_id} ({dur:g}h).")

    for row in _scenario_emergent_task_rows(scenario):
        c1, c2 = st.columns([4, 1])
        rr = ", ".join(f"{r['skill_type']}×{r['crew_count']}"
                       for r in row["required_resources"]) or "no skills"
        c1.caption(f"• {row['task_id']} ({row['duration']:g}h) — {rr}")
        if c2.button("Remove", key=f"prism_scn_act_task_rm_{row['task_id']}"):
            scenario = _stage(
                session, _remove_emergent_task(scenario, baseline, row["task_id"]),
                success_msg=f"Removed added task {row['task_id']}.")
    return scenario


def _render_emergent_dependency_section(session, baseline, scenario) -> Scenario:
    """Author an emergent (added) dependency edge. Endpoints are picked from the MATERIALIZED task
    list, so a task just added in THIS scenario is selectable as an endpoint (that is how an
    emergent task gets its links — materialize hardcodes the new task's own ``successors:[]``)."""
    st.markdown("**Add a dependency**")
    payload, _warning = _current_schedule_payload(baseline, scenario)
    ids = [t["task_id"] for t in _task_options(payload)]
    if len(ids) < 2:
        st.caption("Need at least two tasks to add a dependency.")
    else:
        c1, c2, c3 = st.columns([2, 2, 1])
        pred = c1.selectbox("Predecessor", ids, key="prism_scn_act_dep_pred")
        succ = c2.selectbox("Successor", ids, key="prism_scn_act_dep_succ")
        lag = c3.number_input("Lag (h)", min_value=0.0, value=0.0, step=1.0,
                              key="prism_scn_act_dep_lag")
        if st.button("Add dependency", key="prism_scn_act_dep_add", disabled=(pred == succ)):
            scenario = _stage(
                session, _add_emergent_dependency(scenario, baseline, pred, succ, lag_hours=lag),
                success_msg=f"Scenario: added dependency {pred} → {succ}.")
        if pred == succ:
            st.caption("Predecessor and successor must differ.")

    for row in _scenario_emergent_dependency_rows(scenario):
        c1, c2 = st.columns([4, 1])
        lag_txt = "" if not row["lag_hours"] else f" (lag {row['lag_hours']:g}h)"
        c1.caption(f"• {row['predecessor_id']} → {row['successor_id']}{lag_txt}")
        if c2.button("Remove", key=f"prism_scn_act_dep_rm_{row['index']}"):
            scenario = _stage(
                session, _remove_emergent_dependency(scenario, baseline, row["index"]),
                success_msg=(f"Removed added dependency {row['predecessor_id']} → "
                             f"{row['successor_id']}."))
    return scenario


def _render_task_suppression_section(session, baseline, scenario) -> Scenario:
    """Suppress (remove) a task from the effective plan. The pick list is the MATERIALIZED task
    list, so an already-suppressed task is gone from it (no double-suppression) and an emergent
    task can also be suppressed. Materialization strips the removed id from every remaining task's
    successors, so no edge is left dangling."""
    st.markdown("**Remove a task**")
    payload, _warning = _current_schedule_payload(baseline, scenario)
    ids = [t["task_id"] for t in _task_options(payload)]
    if not ids:
        st.caption("No tasks to remove.")
    else:
        pick = st.selectbox("Task to remove", ids, key="prism_scn_act_sup_task")
        if st.button("Remove task", key="prism_scn_act_sup_task_add"):
            scenario = _stage(
                session, _add_task_suppression(scenario, baseline, pick),
                success_msg=f"Scenario: task {pick} removed.")

    for row in _scenario_task_suppression_rows(scenario):
        c1, c2 = st.columns([4, 1])
        c1.caption(f"• {row['task_id']} — removed")
        if c2.button("Undo", key=f"prism_scn_act_sup_task_rm_{row['task_id']}"):
            scenario = _stage(
                session, _remove_task_suppression(scenario, baseline, row["task_id"]),
                success_msg=f"Restored task {row['task_id']}.")
    return scenario


def _render_dependency_suppression_section(session, baseline, scenario) -> Scenario:
    """Suppress (remove) one precedence edge without removing either task. The pick list is the
    MATERIALIZED dependency list (bare-string or object successor forms both surface)."""
    st.markdown("**Remove a dependency**")
    payload, _warning = _current_schedule_payload(baseline, scenario)
    edges = _dependency_options(payload)
    if not edges:
        st.caption("No dependencies to remove.")
    else:
        labels = [f"{e['predecessor']} → {e['successor']}" for e in edges]
        pick = st.selectbox("Dependency to remove", range(len(edges)),
                            format_func=lambda k: labels[k], key="prism_scn_act_sup_dep")
        chosen = edges[pick]
        if st.button("Remove dependency", key="prism_scn_act_sup_dep_add"):
            scenario = _stage(
                session,
                _add_dependency_suppression(scenario, baseline, chosen["predecessor"],
                                            chosen["successor"]),
                success_msg=(f"Scenario: dependency {chosen['predecessor']} → "
                             f"{chosen['successor']} removed."))

    for row in _scenario_dependency_suppression_rows(scenario):
        c1, c2 = st.columns([4, 1])
        c1.caption(f"• {row['predecessor_id']} → {row['successor_id']} — removed")
        if c2.button("Undo", key=f"prism_scn_act_sup_dep_rm_{row['index']}"):
            scenario = _stage(
                session, _remove_dependency_suppression(scenario, baseline, row["index"]),
                success_msg=(f"Restored dependency {row['predecessor_id']} → "
                             f"{row['successor_id']}."))
    return scenario


def _render_activities_tab(session, baseline, scenario, raw_tree) -> Scenario:
    """Activity what-ifs: ADD emergent tasks & dependencies, and REMOVE (suppress) baseline/emergent
    tasks & dependencies. Add-endpoints and removal pick-lists read the MATERIALIZED current
    schedule so staged adds are linkable and staged removals drop out of the pickers. Returns the
    (possibly updated) scenario so the caller re-reads the overlay after an add/remove."""
    scenario = _render_emergent_task_section(session, baseline, scenario, raw_tree)
    st.divider()
    scenario = _render_emergent_dependency_section(session, baseline, scenario)
    st.divider()
    scenario = _render_task_suppression_section(session, baseline, scenario)
    st.divider()
    scenario = _render_dependency_suppression_section(session, baseline, scenario)
    return scenario


def _render_scenario_panel(session, baseline) -> None:
    """Author the CURRENT scenario's overlay as a DRAFT. Every add/remove stages into the scenario's
    draft (``_stage`` → ``_draft_store``); the footer commits or reverts it: **Save** writes the
    draft to the session (``add_scenario``), **Discard** reverts to the stored overlay, **Clear all**
    empties the draft. So an in-progress edit never affects a Run until it is saved, and each scenario
    keeps its own draft across selection changes. Deltas span several families — task duration
    overrides; availability what-ifs for every time-dependent resource type (skills, equipment,
    locations), each with an optional bounded ``[from, until)`` window; and activity what-ifs (add
    emergent tasks & dependencies, remove tasks & dependencies). A *what-if* becomes a Scenario
    overlay (materialized into the effective plan at Run time); a *baseline correction* is redirected
    to the Plan editor, never authored here. Families live on separate tabs. Empty scenario == plain
    baseline."""
    cur_id = session.get_current_scenario_id()
    stored = session.get_scenario()
    raw_tree = json.loads(baseline.raw_snapshot)["payload"]

    st.markdown(f"**Editing scenario “{stored.name or cur_id}”**")
    st.caption("Edits below are staged as a draft — click **Save** to commit them to this scenario. "
               "Unsaved edits do NOT affect a Run.")

    scenario = _current_draft(session, cur_id)
    tab_dur, tab_skill, tab_equip, tab_loc, tab_act = st.tabs(
        ["Task duration", "Skills", "Equipment", "Locations", "Activities"])
    with tab_dur:
        scenario = _render_duration_tab(session, baseline, scenario, raw_tree)
    with tab_skill:
        scenario = _render_skills_tab(session, baseline, scenario, raw_tree)
    with tab_equip:
        scenario = _render_equipment_tab(session, baseline, scenario, raw_tree)
    with tab_loc:
        scenario = _render_locations_tab(session, baseline, scenario, raw_tree)
    with tab_act:
        scenario = _render_activities_tab(session, baseline, scenario, raw_tree)

    _draft_store()[cur_id] = scenario          # persist this rerun's edits back to the draft

    # --- staged changes + Save / Discard / Clear -------------------------------
    st.divider()
    lines = _scenario_change_lines(scenario, start=baseline.content.meta.start_date)
    dirty = scenario != stored                 # frozen-dataclass equality: draft vs committed
    if lines:
        st.markdown("**Staged changes** — " + ("_unsaved_" if dirty else "_saved_"))
        for family, detail in lines:
            st.caption(f"• [{family}] {detail}")
    else:
        st.caption("No deltas staged — this scenario is empty (a Run would use the plain baseline).")

    c1, c2, c3 = st.columns(3)
    if c1.button("💾 Save to scenario", key="prism_scn_save", type="primary", disabled=not dirty):
        session.add_scenario(scenario)
        st.success(f"Saved to scenario “{stored.name or cur_id}”.")
        st.rerun()
    if c2.button("↩ Discard edits", key="prism_scn_discard", disabled=not dirty):
        _draft_store()[cur_id] = stored
        st.rerun()
    if c3.button("🗑 Clear all deltas", key="prism_scn_clear",
                 disabled=_scenario_is_empty(scenario)):
        _draft_store()[cur_id] = _cleared_overlay(scenario)
        st.rerun()

def _render_mode_picker(session, baseline) -> None:
    """Pick an execution MODE per multi-mode task in the current schedule. The picks are held on
    the session and merged into the RunConfig at Run (in ``main()``), so they ride the run-config
    hash / freshness rather than becoming a scenario delta. Reads the MATERIALIZED current
    schedule, so an emergent multi-mode task would be offered too. No shipping sample defines
    modes → the caption path, and the stored selection is cleared so a stale pick never rides."""
    with st.expander("Execution modes (optional)", expanded=False):
        payload, _warning = _current_schedule_payload(baseline, session.get_scenario())
        options = _mode_options(payload)
        if not options:
            st.caption("No multi-mode tasks in this plan.")
            session.set_mode_selections(())
            return
        st.caption("Choose an execution mode per multi-mode task; the picks apply to the run.")
        existing = {ms.task_id: ms.mode_name for ms in session.get_mode_selections()}
        selections: list[ModeSelection] = []
        for row in options:
            names = [m["mode_name"] for m in row["modes"]]
            labels = {m["mode_name"]: f"{m['mode_name']} ({m['duration']}h)" for m in row["modes"]}
            default = existing.get(row["task_id"], names[0])
            idx = names.index(default) if default in names else 0
            pick = st.selectbox(
                f"Mode for {row['task_id']}", names, index=idx,
                format_func=lambda n: labels.get(n, n), key=f"prism_mode_{row['task_id']}")
            selections.append(ModeSelection(task_id=row["task_id"], mode_name=pick))
        session.set_mode_selections(tuple(selections))

def _render_checkpoint_controls(session, baseline) -> None:
    """Author the replan **as-of hour T** (``checkpoint_hour``). Staged into the current scenario
    DRAFT like any edit — the panel's **Save** below commits it, and the **Run replan** action is
    enabled once the SAVED scenario carries a T. T is a scalar run parameter, NOT a delta family:
    a checkpoint-only scenario still reads "empty", so the sidebar's normal **Run schedule** ignores
    it (a from-hour-0 counterfactual) while **Run replan** reschedules the remainder from T. Set /
    Clear stage into the draft (mirroring the tab add/remove buttons) so Save/Discard govern it too."""
    cur_id = session.get_current_scenario_id()
    draft = _current_draft(session, cur_id)
    saved = session.get_scenario().checkpoint_hour
    start = baseline.content.meta.start_date

    # Rolling plan of record: a chained replan must reschedule at or after the last adopted
    # step's as-of hour (each step freezes the previous prefix before its own T), so floor the
    # as-of input there. None ⇒ no PoR ⇒ a plain hub-and-spoke replan from hour 0.
    por = session.get_plan_of_record()
    floor = _por_next_asof_floor(por)

    st.markdown("**Replan as-of hour (T)**")
    if floor is not None:
        floor_date = f" ({_fmt_clock(floor, start)})" if start is not None else ""
        st.caption(f"📌 Rolling plan of record active — **{len(por.steps)} adopted step(s)**. This "
                   f"replan chains from the adopted schedule and must reschedule at or after "
                   f"**h={floor:g}**{floor_date} (the last adopted as-of hour).")
    if saved is None:
        st.caption("No as-of hour saved yet — set one below and **Save** (panel footer) to enable "
                   "**Run replan**. Leaving it unset keeps this a plain from-hour-0 scenario.")
    else:
        saved_date = f" ({_fmt_clock(saved, start)})" if start is not None else ""
        st.caption(f"Saved as-of hour: **{saved:g} h**{saved_date} — a replan freezes activities "
                   f"underway or complete at T and reschedules the remainder under the saved "
                   f"supported deltas.")

    min_value = float(floor) if floor is not None else 0.0
    default = float(draft.checkpoint_hour) if draft.checkpoint_hour is not None else min_value
    if default < min_value:          # a pre-PoR draft T below the new floor would break number_input
        default = min_value
    c1, c2 = st.columns([2, 1])
    hour = c1.number_input(
        "As-of hour (T)", min_value=min_value, value=default, step=1.0, key="prism_replan_asof",
        help="Hours from outage start. Activities underway/complete at T are frozen; the rest are "
             "rescheduled applying the staged supported deltas.")
    if start is not None:
        c1.caption(f"↳ wall-clock: {_fmt_clock(hour, start)}")
    if c1.button("Set as-of hour", key="prism_replan_asof_set"):
        _draft_store()[cur_id] = _add_checkpoint_hour(draft, baseline, hour)
        st.rerun()
    if c2.button("Clear as-of hour", key="prism_replan_asof_clear",
                 disabled=draft.checkpoint_hour is None):
        _draft_store()[cur_id] = _remove_checkpoint_hour(draft, baseline)
        st.rerun()

def _render_run_replan(session, baseline, run_replan) -> None:
    """The **Run replan** action + its warn-only preflight. Enabled ONLY when the SAVED scenario
    carries a checkpoint (the single hard gate — unsupported families never block). The preflight
    lists, informationally, the families / emergent edges the replan will drop (``replan_preflight``);
    the run itself reschedules from T via ``run_replan`` (wired in ``main`` to ``prepare_replan`` →
    engine ``replan()``) and lands the result on **Results**."""
    st.divider()
    st.markdown("**Run replan**")
    scenario = session.get_scenario()
    start = baseline.content.meta.start_date
    ready = scenario.checkpoint_hour is not None
    if not ready:
        st.caption(
            "This scenario has no as-of hour, so it is a **from-hour-0 counterfactual** — run it with "
            "the sidebar’s **Run schedule** (with this scenario selected + its edits *saved*), then "
            "compare scenarios under Results → **Compare runs**. Set and **Save** an as-of hour above "
            "*only* to reschedule the tail mid-outage — that is what feeds Results → **Replan vs original**.")
    else:
        warnings = replan_preflight(scenario, baseline)
        if warnings:
            st.caption("Replan applies only the supported deltas — the following are ignored:")
            _render_issues(warnings, empty_msg="")
        else:
            cp_date = (f" ({_fmt_clock(scenario.checkpoint_hour, start)})"
                       if start is not None else "")
            st.caption(f"Replan reschedules the remainder from hour "
                       f"{scenario.checkpoint_hour:g}{cp_date}, applying the saved supported deltas.")
    if st.button("▶ Run replan", key="prism_run_replan", type="primary", disabled=not ready):
        if run_replan is None:      # not wired (headless) — nothing to run
            return
        outcome = run_replan(scenario)
        if outcome.ok:
            st.success("Replan complete — open **Results** to see the rescheduled schedule.")
        else:
            st.error(f"Replan blocked at {outcome.stage}.")
            _render_issues(outcome.issues)

    # --- Adopt as plan of record ------------------------------------------------
    # Fold the SELECTED result into the rolling plan of record so the NEXT replan chains from it
    # (freeze against the adopted schedule, layer new deltas). Gated on the selected result being
    # THIS working scenario's own completed replan (_run_is_adoptable), so a stale / mismatched /
    # from-hour-0 run can never be adopted (Risk #3).
    selected_id = session.get_selected_result_id()
    selected = session.get_run_result(selected_id) if selected_id else None
    adoptable = _run_is_adoptable(selected, scenario)
    help_txt = ("Make the selected replan the current plan of record; the next replan then chains "
                "from its schedule (freeze against it, layer new deltas).")
    if not adoptable:
        help_txt += (" Enabled once the selected result is THIS scenario's completed replan — run "
                     "the replan above first.")
    if st.button("✅ Adopt as plan of record", key="prism_replan_adopt", disabled=not adoptable,
                 help=help_txt):
        session.set_plan_of_record(
            _adopt_step(session.get_plan_of_record(), baseline, scenario, selected.run_id))
        # Reset the working overlay to a fresh EMPTY scenario for the next incremental step, and
        # drop its stale page draft so the panel re-seeds empty (a checkpoint-less overlay also
        # re-disables Adopt until the next replan runs).
        fresh = _next_scenario_after_adopt(baseline)
        session.set_scenario(fresh)
        _draft_store().pop(fresh.scenario_id, None)
        st.success("Adopted as plan of record — the working overlay reset for the next step.")
        st.rerun()

def _render_plan_of_record_panel(session, baseline) -> None:
    """The rolling plan-of-record timeline: the adopted steps in T-order (as-of hour, run-id,
    makespan, incremental slip vs the prior step) with a **Revert last adoption** undo. An empty /
    absent PoR shows a one-line explainer. Reads the stored RunResults so an adopted step whose run
    was evicted still lists (makespan blank)."""
    st.divider()
    st.markdown("**Plan of record (rolling)**")
    por = session.get_plan_of_record()
    if _por_is_empty(por):
        st.caption("No plan of record yet — run a replan above and **Adopt** it to start a rolling "
                   "chain. Each adopted step becomes the starting point the next replan chains from.")
        return
    st.caption("The next replan chains from the last adopted step (its rescheduled prefix is frozen "
               "before the new as-of hour). Revert drops the most recent adoption.")
    start = baseline.content.meta.start_date
    results_by_id = {r.run_id: r for r in session.list_run_results()}
    for row in _por_timeline_rows(por, results_by_id):
        asof = row["as_of_hour"]
        asof_txt = "?" if asof is None else f"{asof:g}"
        asof_date = (f" ({_fmt_clock(asof, start)})"
                     if asof is not None and start is not None else "")
        ms = row["makespan_hours"]
        ms_txt = "—" if ms is None else f"{ms:g} h"
        # makespan is a finish measured from hour 0 → a projected return-to-service date.
        ms_date = (f" → finish {_fmt_clock(ms, start)}"
                   if ms is not None and start is not None else "")
        slip = row["slip_from_prev_hours"]
        slip_txt = "" if slip is None else f" ({'+' if slip >= 0 else ''}{slip:g} h vs prior)"
        st.caption(f"{row['index'] + 1}. as-of **h={asof_txt}**{asof_date} — run `{row['run_id']}`, "
                   f"makespan {ms_txt}{ms_date}{slip_txt}")
    if st.button("↩ Revert last adoption", key="prism_por_revert"):
        session.set_plan_of_record(_revert_last(por))
        st.rerun()


def _render_replan(session, baseline, run_replan=None) -> None:
    """Replan page: pick an as-of hour T, author the SELECTED scenario's overlay (task-duration
    overrides, resource / equipment / location what-ifs, activity add/remove) as a draft, plus its
    execution modes, then **Run replan** to reschedule the remainder from T (engine ``replan()``).
    Requires a scenario picked in the sidebar (or created on **Scenarios**); empty-state otherwise.
    A from-hour-0 counterfactual is still available via the sidebar's **Run schedule** (which ignores
    T). (Guided resource augmentation was unwired here — its builders and ``_render_run_augmentation``
    remain in the results module, unused by the app.)"""
    st.subheader("Manual scenario")
    if session.get_current_scenario_id() is None:
        st.info("Select a scenario in the sidebar, or create one on the **Scenarios** page, to "
                "author an overlay manually. (The baseline itself is edited on the **Plan** page.)")
        return
    _render_checkpoint_controls(session, baseline)
    st.divider()
    _render_scenario_panel(session, baseline)
    _render_mode_picker(session, baseline)
    _render_run_replan(session, baseline, run_replan)
    _render_plan_of_record_panel(session, baseline)
