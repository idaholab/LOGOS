.. _sec-dackar-adapter:

Emergent-Work Impact for DACKAR
-------------------------------

DACKAR's outage workflow assesses an emergent job, found during the outage,
in seven stages. Its schedule-impact stage (Stage E) needs to know how far the
job moves the outage finish. On its own it uses the critical-path network and
the float of the activity the job follows. ``CPM.dackar_adapter`` lets Stage E
use the LOGOS resource-constrained scheduler instead, so the impact counts the
crews, equipment and locations the job takes from the rest of the plan.

DACKAR never imports LOGOS. Stage E takes three injected dependencies, and
:class:`~CPM.dackar_adapter.LogosScheduleAdapter` implements all three:

.. list-table::
   :header-rows: 1
   :widths: 35 65

   * - Stage E dependency
     - What the adapter does
   * - ``schedule_loader(outage_id, version=...)``
     - ``adapter.load``: returns the plan as an ``OutageData``, validated
       against ``outage_schema.json``.
   * - ``schedule_graph_builder.build(outage_data)``
     - Returns a ``Pert`` with its critical-path data computed.
   * - ``schedule_engine.assess_insertion(request)``
     - Inserts the job into the plan and schedules it with crews and
       equipment, at the planned duration and over the job's duration
       distribution.
   * - ``schedule_engine.planned_schedule(outage_id, version)`` (optional)
     - Returns the plan's own resource-constrained start and finish times,
       without the job. Stage E picks the insertion point on them instead of
       the critical path.

Wiring it in
^^^^^^^^^^^^

.. code-block:: python

   from CPM.dackar_adapter import LogosScheduleAdapter
   from dackar.outage.stages.stage_e_schedule import ScheduleImpactAssessor

   adapter = LogosScheduleAdapter({"RF-22": "rf22_schedule.json"})
   stage_e = ScheduleImpactAssessor(
       schedule_loader=adapter.load,
       schedule_graph_builder=adapter,
       schedule_engine=adapter,
   )

``plans`` maps an outage to its plan: a path to an outage JSON file, the JSON
as a dict, or an ``OutageData``. A key ``(outage_id, version)`` gives a
separate plan for one schedule version and wins over a key ``outage_id``.
With only an ``outage_id`` key, the plan serves the ``'working'`` and
``'baseline'`` versions, and any other version raises ``ValueError``. A
``'baseline'`` served this way is the working plan, so DACKAR's baseline
compares the plan with itself: the adapter logs a warning when it is loaded,
and every later response for that outage carries a note saying so.
``plans`` can also be a callable ``(outage_id, version) -> source``, which is
called on every request.

A plan from a path or dict is rebuilt when its file or content changes, so an
updated working schedule is picked up on the next call. The other options are
the schedule generation scheme (``sgs``), the priority rule, the Monte Carlo
task-order policy (``priority_policy``, see the Monte Carlo forecast), the
number of worker processes, and extra discipline-to-skill aliases.

What a request returns
^^^^^^^^^^^^^^^^^^^^^^

The request names the outage, the job (its id, planned duration above 0,
optional duration distribution, crews and location) and where it goes: after
``after_task_id`` and before ``before_task_id``, with an optional permit or
approval lead time. A missing ``before_task_id`` puts the job before END, and
a missing ``after_task_id`` after START. An optional ``earliest_start_hours``
(DACKAR sends the job's actual start, or else its detection time) holds the job
until then; a lead time runs from it. It is noted only when it is later than
the job's predecessor allows, and it must lie within the plan's horizon, the
end of its last crew, equipment or location availability period. All times
are hours from the outage start. ``contract_version``, when given, must read
``<major>.<minor>``.

.. list-table::
   :header-rows: 1
   :widths: 35 65

   * - Response field
     - Meaning
   * - ``baseline_finish_hours``
     - Resource-constrained finish of the plan without the job.
   * - ``planned_finish_hours``
     - Finish with the job at its planned duration; ``null`` when that plan
       cannot finish (for example, the job needs more crew than the plan has).
   * - ``finish_hours``
     - P50, P80 and P90 finish over the job's duration distribution; ``null``
       for a percentile that samples which cannot finish reach.
   * - ``emergent_criticality``
     - Fraction of finished samples in which the job is on the
       resource-constrained critical chain.
   * - ``probability_of_meeting_baseline``
     - Fraction of samples that finish by the baseline finish.
   * - ``n_samples``, ``n_incomplete``
     - Samples run, and how many could not finish every activity. Without a
       distribution, one run at the planned duration is the only sample.
   * - ``contract_version``
     - The contract version the adapter implements (``CONTRACT_VERSION``,
       1.2). A request with a different major version gets a note.
   * - ``working_hours_per_day``
     - The plan's working day. Under 24 h, LOGOS allows work only in that
       shift each day while durations count elapsed hours, so the finishes
       are not comparable with an unconstrained critical path that ignores the
       shift. DACKAR's Stage E notes this; the adapter only reports the day.
   * - ``notes``
     - Plain-language notes: crews or locations not in the plan, a crew larger
       than the plan ever has, a job held until its earliest start, samples
       that could not finish, a plan that finishes earlier with the job (a
       priority-rule effect), a baseline served from the working plan, and a
       plan converted from P6 that kept a shorter calendar's working hours
       (``outage.source_calendar`` with conversion ``'continuous'``), whose
       finishes then come out shorter than P6's.

Every number in the response is finite or ``null``. The adapter raises
``ValueError`` for a malformed request, a version that is not configured, an
earliest start past the plan's horizon, an insertion after END, before START or
that makes a loop, and for a plan that cannot finish even without the job.
DACKAR's Stage E then falls back to its critical-path calculation with a note.

Only the job's duration is uncertain in this calculation. The rest of the plan
keeps its planned durations and, with ``priority_policy='baseline'`` (the
default), the order of the plan of record, so the result isolates the effect
of the job. With ``'per_sample'`` every sample re-ranks the tasks with the rule.

Keeping the two sides in step
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

DACKAR's ``dackar.outage.schedule_engine`` module defines the request and the
response, and checks every response before Stage E uses it.
``tests/unit_tests/CPM/test_dackar_adapter.py`` checks the adapter against a
copy of DACKAR's required keys. When DACKAR is importable, it also runs
DACKAR's own response check on several kinds of request, checks that both
sides use the same ``CONTRACT_VERSION``, and runs DACKAR's Stage E end to end
through the adapter; those tests are skipped otherwise. The
``DACKAR integration`` GitHub workflow runs them, and the case study's headline
figures, against a pinned DACKAR commit. A change to the contract therefore
needs a change in both repositories, and a new pin.

The case study in ``doc/demos/rcpsp/emergent_work_case_study`` runs DACKAR's
synthetic Millbrook Unit 2 scenarios through the adapter and compares the
resource-constrained impact with the critical-path one.
