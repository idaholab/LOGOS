.. _sec-monte-carlo:

Monte Carlo Forecast of the Resource-Constrained Schedule
---------------------------------------------------------

A single-date plan answers "when will the outage finish if every activity takes
its planned time?". Activity durations are uncertain, and resource limits make
the effect of a long activity hard to predict: a delay can pass harmlessly
through float or hold a crew that a critical activity is waiting for. The
``CPM.monte_carlo`` module forecasts the finish date by sampling activity
durations and running the resource-constrained scheduler
(:ref:`sec-pert-class`) once per sample. It runs in-process; the RAVEN workflow
(:ref:`sec-CPM`) is not needed.

Each sample gives a project finish and the resource-constrained critical chain.
Together, the samples give:

- the finish-date percentiles, for example the date by which there is an 80%
  chance of finishing;
- the chance of finishing by a given date, such as the plan or the target end
  date;
- a *criticality index* for every activity: the fraction of samples in which it
  is on the resource-constrained critical chain.

Usage
~~~~~

.. code-block:: python

   from CPM import Pert, ThreePoint, run_monte_carlo

   plan = Pert.from_json_file("npp_outage.json", schema_path="outage_schema.json")
   plan.generateInfo()

   distributions = {
       "T07": ThreePoint(30.0, 36.0, 54.0, source="planner estimate"),
       "T12": {"type": "empirical", "values": [10, 12, 12, 15, 22],
               "source": "analogs:WO-101,WO-118"},
   }
   result = run_monte_carlo(plan, distributions, n_samples=1000, seed=1,
                            priority_rule="lf", n_workers="auto")

   result.percentiles()                     # {50: ..., 80: ..., 90: ...} hours
   result.probability_of_finishing_by(320)  # chance of finishing within 320 h
   result.most_critical(10)                 # [(task_id, criticality), ...]
   result.to_dict()                         # JSON-ready summary

Activities without a distribution keep their planned duration. The demo script
``doc/demos/rcpsp/outage_demo/monte_carlo_forecast.py`` runs a complete
forecast of the demo refueling outage.

Duration distributions
~~~~~~~~~~~~~~~~~~~~~~

Each distribution records its provenance (``source``, ``n_observations``), so
the choice made for a small sample remains visible in the result. Three types
are available, each with a JSON form that ``distribution_from_dict`` reads.
Callers such as DACKAR use the JSON form.

- **Empirical**: the past durations are sampled as they are, optionally
  weighted, for example by similarity score. It suits about ten or more
  similar past jobs.

  .. code-block:: json

     {"type": "empirical", "values": [10, 12, 15], "weights": [0.5, 0.3, 0.2]}

- **ThreePoint**: optimistic, most likely, and pessimistic durations with fixed
  probabilities, by default Swanson's rule 0.3 / 0.4 / 0.3. It suits small
  samples, where the values are typically the P10, P50, and P90 of the similar
  past jobs, and planner estimates.

  .. code-block:: json

     {"type": "three_point", "low": 8, "mid": 12, "high": 20,
      "probabilities": [0.3, 0.4, 0.3]}

- **LogNormal**: a parametric fit, kept for continuity with earlier studies.
  It is given by its median and the standard deviation of the log-duration, or
  by its P50 and P80.

  .. code-block:: text

     {"type": "lognormal", "median": 12, "sigma": 0.3}
     {"type": "lognormal", "p50": 12, "p80": 15}

Every activity draws from its own random stream, keyed by the seed and the
activity identifier. Adding or removing another activity's distribution
therefore leaves an activity's draws unchanged, so two scenarios with the same
seed are compared on common random numbers.

The scheduler's randomized strategies (``sgs='max_use_res_shuffled'`` and the
``random`` priority rule) draw from Python's ``random`` module. Before the
planned schedule and before every sample, that module is seeded from the seed
and the sample number, so these runs are reproducible too, and the caller's
``random`` state is restored on return. The module is shared by the whole
process: another thread that uses ``random`` during a run disturbs the run's
draws, and the run disturbs that thread's, so neither is reproducible then.

Task order: the priority policy
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The ``priority_policy`` argument decides how the scheduler orders the
activities in each sample.

- ``'baseline'`` (**default**): the *plan of record*. The plan is scheduled
  once with the rule and the planned durations, as a plain run would, and
  every sample then dispatches the activities in the order that schedule
  started them. Replaying that order on the planned durations gives the
  plan's schedule in nearly every case (515 of 520 plan-rule pairs tested; the
  others, all resource-based rules, finish within 1 h of it). This models a crew
  working to a fixed plan whose sequence was set before the durations were
  known. If ``pert.priorities`` is set, it fixes the order instead.
- ``'per_sample'``: the priorities are recomputed from each sample's
  durations, as in the RAVEN workflow (``BaseCPMmodel``). The rule therefore
  "sees" durations that would not yet be known, so this policy tends to be
  optimistic. It is the only option for dynamic rules, whose ranking depends on
  the schedule state.

The baseline order is taken from the planned schedule rather than from the
rule's priority values because many rules give most activities equal values.
The default slack-based ordering, for example, gives almost every activity off
the critical path the same value. With tied values, a sampled duration can
change which activity wins a crew, and the sample is then scheduled to a
different plan: even a sample in which every activity runs longer can finish
before the plan.

Incomplete samples
~~~~~~~~~~~~~~~~~~

A sample is *incomplete* when the scheduler cannot finish every activity. This
happens when an activity misses all of its time windows (its successors can
then never start), when a budget runs out (for example, a crew's dose budget
cannot cover the next activity once earlier ones ran long), or when the run
reaches the scheduler's time limit.

An incomplete sample has no finish, so it is recorded as an infinite finish
rather than dropped. It counts as "not finished" in
``probability_of_finishing_by``, and a percentile is infinite when incomplete
samples reach into its tail. Leaving such samples out would make the forecast
look better than it is. The criticality index and the mean finish are computed
over completed samples only. The result names the cause:

- ``blocked``: ``{task_id: number of incomplete samples}`` in which the
  activity was ready, with all predecessors done, but never started;
- ``window_missed``: ``{task_id: number of samples}`` in which the activity
  missed all its time windows.

The planned schedule itself can be incomplete, for example when an activity
needs more crew than the plan ever has. The run then logs a warning,
``planned_complete`` is ``False`` and ``planned_duration`` is infinite; in
``to_dict`` the planned duration and ``probability_of_meeting_plan`` are
``null``.

Parallel runs
~~~~~~~~~~~~~

``n_workers`` spreads the samples over processes. With ``n_workers='auto'``,
the machine's cores are used when the run is long enough to pay for starting
them, as estimated from the planned schedule. Every worker gets at least four
samples. The draws, and the scheduler's random state for every sample, are
fixed before the samples are split, so the result does not depend on the
number of workers, whatever the strategy.

On macOS and Windows, and on Linux from Python 3.14, processes are started by
*spawning*. A script that calls
``run_monte_carlo`` with workers must then guard its entry point with
``if __name__ == "__main__":``. If the worker processes cannot be started, the
run falls back to a single process with a warning that names the guard.

Arguments and result
~~~~~~~~~~~~~~~~~~~~

``run_monte_carlo(pert, distributions, n_samples=1000, seed=None, *, sgs,
priority_rule, priority_policy, n_workers)`` accepts:

- **pert**: the plan, with resource pools and a start time. Its durations and
  priorities are restored on return. Its schedule state is that of the last
  run in this process (the last sample with one process, the planned schedule
  with several), so the scheduler must be rerun to get the planned schedule
  back.
- **distributions**: ``{task_id: distribution}``, as objects or JSON forms.
- **n_samples** (int): the number of samples (**default**: 1000).
- **seed** (int, optional): the seed. When it is omitted, a seed is generated
  and reported in the result, so every run can be reproduced.
- **sgs** (string): the schedule generation scheme (**default**:
  ``max_use_res_ranked``).
- **priority_rule** (string): a priority rule (:ref:`sec-priority-rules`); empty
  for the default slack-based ordering.
- **priority_policy**: ``'baseline'`` (**default**) or ``'per_sample'``.
- **n_workers**: a number of processes or ``'auto'`` (**default**: 1).

The returned ``MonteCarloResult`` holds the finish of every sample
(``finish_hours``), the single-date plan (``planned_duration`` and
``planned_complete``), the
unconstrained critical-path length (``planned_cpm_duration``), the
criticality index, the incomplete-sample counts, the seed, and the
distributions used. Its methods are ``percentile``, ``percentiles``,
``probability_of_finishing_by``, ``finish_datetime``, ``most_critical``, and
``to_dict``. All durations are hours from the outage start.

Performance
~~~~~~~~~~~

On a synthetic outage of 3,000 activities competing for four crews, one sample
takes about 0.5 s in one process, so 1,000 samples take about a minute on 12
cores; a sample of the 68-activity demo outage takes about 7 ms.
``doc/demos/rcpsp/comp_perf/benchmark_monte_carlo.py`` reproduces these
timings on any machine or version. To make
per-sample updates cheap, ``set_durations(new_durations,
extended_metrics=False)`` recomputes the CPM values at once and defers the
extended priority metrics until a rule first reads them (see
:ref:`sec-pert-class`).
