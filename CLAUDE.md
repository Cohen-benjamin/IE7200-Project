# CLAUDE.md

Guidance for Claude Code in this repo.

- Package lives in `src/dispatch/`; install with `pip install -e .` from repo root.
- `route.py` evaluates a fixed sequence; `sequencing.py` chooses the order. Keep that split.
- `validate.py` must stay independent of `route.py` (no shared feasibility code).
- Every solver exposes `solve(inst: Instance, ...) -> Solution`.
- Route-level feasibility (4 limits for one route) lives in `route.py`.
  Plan-level feasibility (dock waves, departures) lives in `dock.py`. Keep that split.
- Record data quirks in `DATA_FINDINGS.md`; log AI-assisted work in `AI_USAGE.md`.
- Learning notes live in `docs/learning/` (one file per step, plus `INDEX.md`).
- Don't commit generated results (`results/` is gitignored).

## Current milestone
M2: mixed fleet (Van + Straight Truck) and dock-wave scheduling.
M1 behaviour must stay reproducible: with default arguments every M1 solver
must give the same plan as before (Van only, no dock waves).

## My goal
I must explain and defend every line in written/recorded follow-ups.
Optimise for my understanding, not speed.

## Rules for you
- Before writing code, propose a design (functions, signatures, data flow) and wait for my approval.
- One module or function group per task. Small diffs. Do not touch files I didn't name.
- No new dependencies without asking. Allowed: numpy, pandas, pytest, matplotlib.
- Every function: docstring with inputs, outputs, units (miles, minutes, ft3).
- No hard-coded constants. All parameters come from the Params object.
- Never "fix" a failing test by changing the test without telling me why.
- After implementing, write the learning entry `docs/learning/NN_<step>.md`
  using `docs/learning/TEMPLATE.md`, add one line to `docs/learning/INDEX.md`,
  and in chat give only: (1) the entry's path, (2) the one line most likely
  to hide a bug, (3) the test command and its result.
- Learning entries explain WHY before HOW, quote at most 10 lines of code each,
  and put quiz answers under a "Answers" heading at the end.

## Domain facts
- Unit of coverage = ORDER (43). Stop = location visit (34 locations). One stop may discharge several orders; unload time is paid per order.
- Distance matrix is symmetric but NOT metric. Never assume triangle inequality.
- Route feasibility = ALL of: volume <= vehicle cap; drive (1.5 min/mi, incl. depot legs) <= 660; drive + unload <= 840; span (inter-stop drive + all unload) fits the window.
- Span depends on SEQUENCE. A stop set is feasible if ANY ordering passes.

## M2 domain facts
- Fleet: Van 3,200 ft3, 0.03 min/ft3; Straight Truck 1,400 ft3, 0.043 min/ft3; both 30-min floor per order.
- RequiresStraightTruck is per ORDER, never per location. 10 orders, 1,576 ft3 -> at least 2 trucks.
  Locations 7, 12, 24 mix restricted and unrestricted orders: they may need two visits by different vehicles.
- Dock: 2 bays, first wave 05:00 (300), 90 min per vehicle. Departures 300, 300, 390, 390, 480, ...
- Service at the first stop starts at max(480, depart + drive to first stop). Span must fit between that and 1080.
  So the first depot leg now matters on its own, and reversing a route can change feasibility.
- UnloadTime_min in the data is computed at the VAN rate. Never cross-check truck unload against it.
- The exact-sequencing shortcut (total + inter-stop miles) is only valid with no departure time.
  With a departure time the first leg is a third number.