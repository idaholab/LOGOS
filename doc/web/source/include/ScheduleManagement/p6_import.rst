.. _sec-p6-import:

Importing a Primavera P6 Schedule
---------------------------------

Most plants keep their outage schedule in Oracle Primavera P6.
``CPM.p6_to_prism`` turns a P6 XER export into a PRISM outage plan in the
``outage_schema.json`` format, so the scheduler, the Monte Carlo forecast and
the re-plan run on the plant's own schedule. It also writes a report of
everything it approximated, left out or could not resolve. No P6 software or
XER library is needed.

Running it
^^^^^^^^^^

From the command line, in ``src``:

.. code-block:: bash

   python -m CPM.p6_to_prism export.xer \
       --mapping site_mapping.json --supplement plant_supplement.json \
       --out plan.json --report report.json

From Python:

.. code-block:: python

   from CPM.p6_to_prism import convert_xer

   result = convert_xer("export.xer", mapping="site_mapping.json",
                        supplement="plant_supplement.json")
   print(result.report.summary())
   if result.report.ok:
       plan = result.plan          # a dict in the outage_schema.json format

The command exits with 0 for a clean conversion, 1 when the report has errors
(the plan is still written), and 2 when the file cannot be converted at all.

Three inputs
^^^^^^^^^^^^

.. list-table::
   :header-rows: 1
   :widths: 25 75

   * - Input
     - What it holds
   * - The XER export
     - The P6 schedule. UTF-8 or Windows-1252 (P6's usual encoding) is
       detected; ``encoding=`` (``--encoding``) overrides it, and bytes that
       do not decode are counted in the report.
   * - The site mapping (optional)
     - Which activity codes and user-defined fields hold the plant fields P6
       has no standard place for: work location, hold point, dose rate,
       zones, required system states, mobilization lead and work windows.
       It also says which P6 resource types are crews, equipment or
       materials, which activity types to leave out, and whether WBS packages
       become PRISM WBS groups (off by default, since a WBS group is a
       scheduling rule).
   * - The plant supplement (optional)
     - What P6 does not hold: location limits, plant systems and safety
       functions, consumable stock and restocks, crew dose budgets, outage
       fields, and extras for named activities such as execution modes or
       substitute crafts.

What is converted
^^^^^^^^^^^^^^^^^

- **Activities and links.** Activities keep their P6 activity ID and name,
  with their planned duration in hours. Finish-to-start links keep their lag.
  Level-of-effort and WBS-summary activities are left out, and milestones get
  a small positive duration (0.001 h by default), since the plan format needs
  one.
- **Crews, equipment and materials** and their assignments. Workers per hour
  gives the crew size, and an assignment to a role alone becomes a crew named
  after the role. Limits over time come from ``RSRCRATE`` for resources and
  from ``ROLELIMIT`` (or, for a role without one, ``ROLERATE``) for roles.
- **Date constraints** become time windows in hours from the outage start.
- **Project dates** set the outage start and target end. A start time after
  midnight holds back the first work.
- **Checks.** The plan is checked against ``outage_schema.json`` and by
  LOGOS's data validator (links, hold points, crafts, equipment, locations,
  loops), plus the plant systems, zones, consumables and substitute crafts the
  validator does not cover. Every problem is a report error.

Calendars
^^^^^^^^^

P6 durations and lags are working hours on each activity's calendar, while
PRISM runs work around the clock. ``calendar='continuous'`` (the default)
keeps the P6 hours, so work on a 5-day, 8-hour calendar finishes sooner than
in P6. ``calendar='elapsed'`` stretches durations and lags by 168 over the
calendar's hours per week, spreading the work evenly over the week. Either
way, activities on calendars shorter than 24 x 7 are reported. Which hours
and days are worked, and holidays, are not modelled.

Mid-outage exports
^^^^^^^^^^^^^^^^^^

With ``duration_basis='remaining'`` (``--duration-basis remaining``) the plan
is a re-plan from the P6 data date. Finished work is left out, work in
progress keeps its remaining duration, and nothing starts before the data
date. The plan starts at midnight of the data-date day, so every hour,
constraints included, counts from that midnight. Hours given from the first
outage day (work windows, restock deliveries) move to the data-date day, and
windows already closed are dropped. Consumable stock adds the deliveries
already made and takes off what finished and in-progress work used. A link
from finished work still holds: its successor waits for the actual finish (or
start) plus the lag.

Known limits
^^^^^^^^^^^^

Each one is reported when it applies.

- LOGOS has only finish-to-start links with zero or positive lag.
  Start-to-start, finish-to-finish and start-to-finish links become
  finish-to-start by default, which can only make the plan longer;
  ``non_fs_links='drop'`` leaves them out and ``'error'`` refuses them.
  Negative lags (leads) become zero.
- Not read: shift-based limits, resource calendars, expected-finish dates,
  suspend and resume dates, and resource-dependent scheduling.
- A crew or equipment limit whose first row is dated after the outage start
  leaves no capacity before it.
- A truncated or damaged export still converts, with a warning.

Tests
^^^^^

``tests/unit_tests/CPM/test_p6_to_prism.py`` covers each conversion rule,
and converts ``doc/demos/rcpsp/p6_import/npp_outage_p6.xer`` back to the
outage demo plan exactly. That export is generated from the LOGOS plan, so it
shows the conversion is self-consistent.
``tests/unit_tests/CPM/test_p6_independent_export.py`` converts a small export
written by hand in P6's table layout, with milestones, an 8-hour calendar,
progress with actual dates and a role limit. Both are synthetic; an export
from a plant is still needed to confirm compatibility with real P6 data.
