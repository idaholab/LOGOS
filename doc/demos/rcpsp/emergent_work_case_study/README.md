# Emergent-work case study: unconstrained vs resource-constrained impact

This study asks one question: **when emergent work appears during an outage, does
ignoring crews and equipment change the answer?** Each emergent job is inserted at
the same point of the same plan, with the same duration distribution and seed, and
its impact on the outage finish is computed two ways:

- **Unconstrained (CPM):** float on the critical-path network. Crews, equipment,
  dose and system constraints are ignored.
- **Resource-constrained:** the LOGOS scheduler with the job inserted, through
  `CPM.dackar_adapter.LogosScheduleAdapter`. Sampled durations go through the
  native Monte Carlo (`CPM.monte_carlo`).

Part 1 runs the whole DACKAR pipeline (Stages A–G), so it also shows whether
Stage G's decision changes.

![Case study results](case_study.png)

## Data

- **Plan:** `doc/demos/rcpsp/outage_demo/npp_outage.json` (66 activities plus START and END, 4 crafts, dose
  budget, system states).
- **Emergent work:** DACKAR's synthetic *Millbrook Unit 2* case
  (`examples/outage/millbrook_u2`). Its RF-22 outage is this plan, and its records
  give each emergent job's component, the activity it followed, and its recorded
  duration. All data is synthetic.
- **Crews:** the dataset records only the discipline, so the crew sizes in
  `case_study.py` (`CREWS`) are assumptions, typically 2 mechanics.

## What it computes

| Part | What | Stages |
|---|---|---|
| Plan | The plan's finish under every static priority rule. The shortest becomes the plan of record. | — |
| 1 | The three RF-22 scenarios (RCP-1 seal leak, snubber scope expansion, AFW drain valve leak) with Stage D's duration distribution, 1,000 samples | A–G |
| 2 | Each of the 7 emergent jobs recorded in RF-22, at its recorded duration | E only |
| 3 | A 12 h, 2-mechanic job inserted after each of the 66 activities | E only |

Results are in [results.md](results.md) (tables) and `results.json` (everything).
The run is seeded, so it reproduces exactly.

## Findings

1. **The sequence matters as much as the crews.** On the critical-path network the
   plan finishes at 238 h. With crews and equipment it finishes at 240 h under the
   best rule, but at 319 h under the scheduler's default rule. That's a third
   longer for the same work, only because of the order the tasks get their crews.
2. **Float on the critical-path network hides delays.** In Part 3, the job delays
   the outage at 22 of 66 points once crews are counted, against 10 on float
   alone. At 12 points the job sits in float yet still delays the outage, because
   it takes mechanics the plan needs elsewhere. The resource view never shows a
   smaller delay than the float view.
3. **Some delays are much longer than the job.** At 6 points a 12 h job delays the
   outage by 79 h. Holding mechanics at the wrong moment pushes critical-path task
   T02 back, and the plan falls into the 319 h sequence. See the limits below.
4. **Recorded jobs:** 3 of the 7 delay the outage once crews are counted (65 h in
   total, each taken alone), against 1 on float alone (48 h).
5. **One decision changes.** The AFW drain valve leak has no similar past jobs,
   so the zero-analog rule applies.
   - **Unconstrained:** it reads as non-critical, so the decision is **MONITOR**.
   - **Resource-constrained:** the 4 h job never lies on the critical chain
     itself (0% of samples), but in at least 20% of samples it holds back the
     mechanics T02 needs, and the 80% and 90% finishes move by 79 h. Stage E marks it
     near-critical, and Stage G **ESCALATES**.

## Limits

- **No re-planning after the insertion.** Planned work keeps its sequence from the
  plan of record, and the job joins when its predecessor finishes. That's the right
  baseline for the job's own effect, but a planner would re-sequence after the
  insertion. Large knock-on delays (the 79 h cases) are therefore an upper bound.
  LOGOS's `Pert.replan` can re-sequence after an accepted insertion, with a
  frozen window, pinned activities, and the plan-of-record or a re-optimized
  order; this study doesn't use it yet. Offering a re-planned impact next to the
  plan-of-record one would bound those cases from below.
- **No insertion times.** Each scenario gives the insertion point as a task pair,
  with no planned start or finish. So Stage E skips its resource-conflict check,
  the defer option never sees a conflict, and insert-now reads "Insertion
  point: TBD". Stage E does send an earliest start, from each job's detection
  time (237, 61 and 25 h), but none of them binds: each job's predecessor
  finishes later, so the job starts as soon as its predecessor finishes, and
  the adapter adds no "held" note. The results would change if a detection
  time fell after the predecessor's finish.
- **Greedy dispatch.** The scheduler is a heuristic, so a small change can move a
  tight plan between its sequences. Keeping the plan's order removes most of that,
  and no insertion in this study gives a negative delay. A job of zero length
  can still shift a tight plan, because its successor joins the dispatch one
  round later at the same instant. Real jobs have a length.
- **Only the delay figures are resource-constrained.** Float, displaced tasks and
  resource conflicts in Stage E are still computed on the critical-path network.
  Stage E only raises the criticality label from the resource-constrained finish;
  it never lowers it.
- **Stage D runs without the NLP similarity engine**, as in the Millbrook Unit 2
  example: similar past jobs come from a fixed rule.

## Running it

It needs a DACKAR checkout with the Stage E schedule-engine interface, contract
version 1.2: DACKAR commit `925fcd44`, which the `DACKAR integration` CI job
pins. The recorded results were made with `d739af3d` and reproduce exactly with
`925fcd44`. They are not yet those of DACKAR's main branch: DACKAR's outage
branches regenerate the Millbrook Unit 2 dataset, which changes three recorded
jobs (the total resource-constrained delay goes from 65 to 62 h). The results,
the pin and this paragraph will move together once those branches merge, and
`test_case_study_headlines.py` fails until they do. The script also calls three
private helpers, so a change to them can break it without breaking either
package's tests:
LOGOS's `CPM.monte_carlo._baseline_priorities`, and the Millbrook Unit 2
example's `_ground_truth` and `_activity`. By default the script looks for
`../DACKAR` next to this LOGOS checkout; set `DACKAR_ROOT` to point elsewhere.

```bash
python doc/demos/rcpsp/emergent_work_case_study/case_study.py            # 1,000 samples, about 40 s
python doc/demos/rcpsp/emergent_work_case_study/case_study.py --samples 200 --out /tmp/cs
```

It writes `results.json`, `results.md` and `case_study.png` to `--out` (default:
this folder), and prints the tables.
