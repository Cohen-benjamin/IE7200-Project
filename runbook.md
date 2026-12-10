# Runbook

## 1. Environment
- **Python 3.11 or newer** (results were produced on 3.12). pandas 3 and numpy 2.5 do not support 3.10.
- **Pinned packages** in `requirements.txt`: numpy 2.5.4, pandas 3.1.1.
- Set up once, from the project folder:

| Step | Windows (PowerShell) | macOS / Linux |
|---|---|---|
| Make a clean environment | `python -m venv .venv` | `python3 -m venv .venv` |
| Turn it on | `.venv\Scripts\Activate.ps1` | `source .venv/bin/activate` |
| Install the pinned packages | `pip install -r requirements.txt` | `pip install -r requirements.txt` |

No `pip install -e .` is needed: the scripts add `src/` to Python's search path themselves.

## 2. How to run
Run from the project folder with the environment turned on. There are two choices:

| Command | What it runs | Result | Time |
|---|---|---|---|
| `python Run_Scripts/run_selection.py` | **Final**: large neighbourhood search (LNS) from the hand-built plan, seed 0, 50 rounds | 1,583 miles, 4 Vans + 2 Straight Trucks | 30 to 90 s, depending on the machine |
| `python Run_Scripts/run_selection.py Clarke-Wright` | **Clarke-Wright** with re-sequenced routes, then local search | 1,607 miles, 3 Vans + 3 Straight Trucks | about 1 s |

1. **Put the data in place.** The instance CSVs live in `data/csv/` (`ie7200_Mon_parameters.csv`, `_locations.csv`,
   `_orders.csv`, `_distance.csv`, `_vehicle_types.csv`). Limits (capacity, 660 / 840 / 600 minutes, speed, dock) come only from the parameters CSV.
   Use `--data-dir FOLDER` to read the CSVs from another folder.
2. **Run a choice** (either command above; names work in any capitalisation, `--help` lists both).
3. **Read the console line.** It looks like
   `Final: 1583 mi, 6 routes (4 Van, 2 Straight Truck), 30.1 s, VALID -> <project folder>\results\final`.
   `VALID` means the saved plan was re-read and passed the independent validator (four route limits, vehicle eligibility,
   dock waves). An invalid plan stops the run with an error and writes nothing.
   Two more lines follow, `Routes CSV: file:///...` and `Summary: file:///...`; in the VS Code terminal Ctrl+click opens the file.
4. **Open the results** in `results/final/` or `results/clarke-wright/` (created on the first run; `--out-dir FOLDER` changes the location):
   - `summary.md`: total miles, routes and fleet, tightest limits, one row per route (stops in visit order, miles, drive, unload,
     duty and span minutes, volume, departure time, dock wave) and the command that reproduces the run.
   - `routes.csv`: the full plan, one row per stop and order (`summary.md` links to it).

**Reproducibility:** the same choice always gives the same plan (Final uses a fixed seed, so only the runtime changes).
Do not edit the unload rows of the parameters CSV: the validator cross-checks them against the data file.

## 3. Known limitations
- **File names are fixed** to the `ie7200_Mon` prefix (`FILE_PREFIX` in `src/dispatch/ingest/data.py`); another day needs that changed.
- **No optimality proof for the full 34-stop problem.** The Final plan is the best found, not proven optimal.
- **The hand-built start plan** (`src/dispatch/reference_plan.py`) is written for the Monday instance: its stop lists and waves do not apply to other data,
  so Final needs a new start plan for another day. Clarke-Wright does not need one.
- **Run time** depends on the machine; the plan does not.
- **Distance matrix is not metric** (some legs have a cheaper two-leg path); legs are charged as given, never shortened.
- **Unload times** are recomputed as max(30, rate x volume) per order and cross-checked against the data file; editing the unload rows makes every plan fail that check.
- **Depot:** the data's depot is ZIP 01887 (Wilmington), not "Ayer" as the brief says (see `DATA_FINDINGS.md`).
- **Not committed:** `results/` is gitignored; run a choice to regenerate it.
