# Importing a Primavera P6 schedule

`src/CPM/p6_to_prism.py` turns a P6 XER export into a PRISM outage plan
(`src/CPM/outage_schema.json`). It also writes a report of everything it
approximated, left out or could not resolve. No P6 software or XER library is
needed.

```bash
cd src
python -m CPM.p6_to_prism export.xer \
    --mapping site_mapping.json --supplement plant_supplement.json \
    --out plan.json --report report.json
```

```python
from CPM.p6_to_prism import convert_xer

result = convert_xer("export.xer", mapping="site_mapping.json",
                     supplement="plant_supplement.json")
print(result.report.summary())
if result.report.ok:
    plan = result.plan          # a dict in the outage_schema.json format
```

The exit code is 0 for a clean conversion, 1 when the report has errors (the
plan is still written), and 2 when the file can't be converted at all.

## What is converted

- **Standard P6 content:**
  - activities and their durations
  - finish-to-start links with lags
  - crews, equipment and materials, and their assignments (workers per hour
    gives the crew size; an assignment to a role alone becomes a crew named
    after the role)
  - crew and equipment limits over time (`RSRCRATE`, `ROLELIMIT`, or
    `ROLERATE` for a role without `ROLELIMIT`)
  - date constraints, which become time windows
  - project dates (a start time after midnight holds back the first work)

  Level-of-effort and WBS-summary activities are left out.
- **Mid-outage exports** (`--duration-basis remaining`) become a re-plan from
  the P6 data date. Finished work is left out, work in progress keeps its
  remaining duration, and nothing starts before the data date. Hours the
  supplement or P6 user fields give from the first outage day (work windows,
  restock deliveries) move to the data-date day, windows already closed are
  dropped, and consumable stock takes off what finished and in-progress work
  used. A link from finished work still holds: its successor waits for the
  actual finish (or start) plus the lag.
- **Calendars** (`--calendar`): P6 durations and lags are working hours on
  each activity's calendar, while PRISM runs work around the clock.
  `elapsed` (the default) stretches durations and lags by 168 / the
  calendar's hours per week, spreading the work evenly over the week, so the
  plan is as long as in P6; crew and equipment limits, and location periods
  that run to the end of the outage, are extended by the same factor so the
  stretched work can still be scheduled. `continuous` keeps the P6 hours, so
  work on a 5-day, 8-hour calendar finishes sooner than in P6. When the
  supplement sets `outage.working_hours_per_day` under 24, `continuous` is the
  default (that gate already models the shorter day) and `elapsed` is refused.
  Either way, activities on calendars shorter than 24 x 7 are reported, and a
  shorter project calendar is recorded in `outage.source_calendar`, which the
  DACKAR adapter reads to note a plan that kept P6's working hours.
- **Checks:** the plan is checked against `outage_schema.json` by default,
  and every violation is a report error (`--no-validate`, or `validate=False`,
  skips this). LOGOS's data validator always checks links, hold points,
  crafts, equipment, locations and loops; its errors and warnings go into the
  report (category `references`, which also holds a loop) and its progress
  lines are kept off the console. The converter adds plant systems, zones,
  consumables and substitute crafts, and warns when the critical path alone
  runs past the crew and equipment limits, or past a deadline or time window,
  since the scheduler would leave that work unscheduled.
- **Encoding:** UTF-8 or Windows-1252 is detected; `--encoding` overrides it,
  and bytes that don't decode are counted in a warning.
- **The site mapping** (`--mapping`) says which activity codes and
  user-defined fields hold plant fields that P6 has no standard place for:
  work location, hold point, dose rate, zones, required system states,
  mobilization lead and work windows. It also says whether WBS packages become
  PRISM WBS groups. That's off by default, because a WBS group is a scheduling
  rule.
- **The plant supplement** (`--supplement`) holds what P6 doesn't:
  - location limits
  - plant systems and safety functions
  - consumable stock
  - crew dose budgets
  - extras for individual activities, such as execution modes

## Known limits

Each one is reported when it applies.

- LOGOS has only finish-to-start links with zero or positive lag.
  Start-to-start, finish-to-finish and start-to-finish links become
  finish-to-start by default, which can only make the plan longer.
  `--non-fs-links drop` leaves them out; `error` refuses them. Negative lags
  (leads) become zero.
- Calendars are approximated: work runs around the clock, either for the P6
  working hours or stretched to elapsed time (see **Calendars**). Which hours
  and days are worked, and holidays, are not modelled; holidays on a 24 x 7
  calendar are reported. Date constraints and time windows are not stretched,
  so on a short calendar a deadline built for P6's dates can become unmeetable;
  that is reported.
- Milestones get a small positive duration (0.001 h by default), because the
  plan format needs one.
- Not read yet: shift-based limits, resource calendars, expected-finish dates,
  suspend/resume dates (a resume date without a suspend date included) and
  resource-dependent scheduling.
- A crew or equipment limit whose first row is dated after the outage start
  (its start time, or the data date in a re-plan) leaves no capacity before
  it.
- A truncated or damaged export (no `%E` end marker, rows outside a table or
  with extra cells) still converts, with a warning.

## The round-trip fixture

`make_npp_p6_export.py` writes the 68-activity outage demo
(`../outage_demo/npp_outage.json`) as a P6 export that follows real P6
conventions. It uses Windows-1252 and CRLF, real code values, plant fields in
activity codes and UDFs, a level-of-effort activity, and a second project in
the same file. Its only non-ASCII characters are the em dashes in some activity
names. The total float it writes ignores latest-finish windows; the converter
doesn't read float.

| File | Contents |
|---|---|
| `npp_outage_p6.xer` | the export |
| `npp_p6_mapping.json` | where the export keeps plant fields |
| `npp_p6_supplement.json` | plant data P6 doesn't hold |

Converting the export with the mapping and supplement gives
`npp_outage.json` back. The only loss is the free-text reason on crew and
equipment limits, which P6 has no field for. The converted plan schedules
exactly like the original: 238 h on the critical path and 319 h with crews and
equipment. A mid-outage version of the export also re-plans to the same
finish. Both checks are in `tests/unit_tests/CPM/test_p6_to_prism.py`.

```bash
python make_npp_p6_export.py           # rewrite the three files
python make_npp_p6_export.py --check   # fail if they differ from a fresh run
```

All data here is synthetic.
