# Copyright 2020, Battelle Energy Alliance, LLC
# ALL RIGHTS RESERVED
"""
Headline figures of the emergent-work case study, rerun against DACKAR.

``doc/demos/rcpsp/emergent_work_case_study/case_study.py`` runs DACKAR's
Millbrook Unit 2 scenarios through ``CPM.dackar_adapter`` and records the
results in ``results.json``.  This test reruns it and checks the figures a
reader quotes: the plan of record, both baselines, each scenario's decision,
recommendation, criticality label and finish percentiles, the summary and the
insertion sweep.  A change on either side that moves them fails here; when
the move is intended, regenerate ``results.json`` with the same DACKAR commit
the ``DACKAR integration`` workflow pins.

It needs a DACKAR checkout with the schedule-engine contract (``DACKAR_ROOT``,
or ``../DACKAR`` next to this checkout) and is skipped otherwise.  It takes
about a minute.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import REPO_ROOT

CASE_DIR = REPO_ROOT / "doc" / "demos" / "rcpsp" / "emergent_work_case_study"


def _dackar_root():
    root = Path(os.environ.get("DACKAR_ROOT", REPO_ROOT.parent / "DACKAR")).resolve()
    if not (root / "src" / "dackar" / "outage" / "schedule_engine.py").is_file():
        pytest.skip(f"no DACKAR checkout with the schedule-engine contract at {root}")
    return root


def _headlines(results):
    """The figures this test pins, from a ``results.json``."""
    out = {
        "plan_of_record": results["plan_of_record"],
        "cpm_baseline_hours": results["cpm_baseline_hours"],
        "rc_baseline_hours": results["rc_baseline_hours"],
        "summary": results["summary"],
        "sweep": results["sweep"],
        "scenarios": {},
    }
    for sc in results["scenarios"]:
        out["scenarios"][sc["scenario"]] = {
            path: {k: sc[path][k] for k in (
                "method", "decision", "recommended_option", "criticality_label",
                "baseline_hours", "p50_hours", "p80_hours", "p90_hours")}
            for path in ("cpm", "rc")
        }
    return out


@pytest.fixture(scope="module")
def rerun(tmp_path_factory):
    root = _dackar_root()
    out = tmp_path_factory.mktemp("case_study")
    env = {**os.environ, "DACKAR_ROOT": str(root),
           "PYTHONPATH": os.pathsep.join([str(REPO_ROOT / "src"), str(root / "src")])}
    proc = subprocess.run(
        [sys.executable, str(CASE_DIR / "case_study.py"), "--out", str(out), "--no-figure"],
        env=env, capture_output=True, text=True, timeout=900)
    assert proc.returncode == 0, proc.stderr[-2000:]
    return json.loads((out / "results.json").read_text(encoding="utf-8"))


def test_headline_figures_match_the_recorded_results(rerun):
    recorded = json.loads((CASE_DIR / "results.json").read_text(encoding="utf-8"))
    assert _headlines(rerun) == _headlines(recorded)


def test_every_scenario_is_resource_constrained_on_the_engine_path(rerun):
    assert {sc["rc"]["method"] for sc in rerun["scenarios"]} == {
        "resource_constrained_monte_carlo"}
