# monday-dispatch (IE7200 Project)

Vehicle routing / dispatch for the IE7200 Monday instance: a mixed fleet (Vans and Straight Trucks) loaded in dock waves.
Every plan is checked against the raw data by an independent validator before it is saved.

## Setup (Python 3.11+, tested on 3.12; pinned versions)
```bash
python -m venv .venv
.venv\Scripts\activate           # macOS / Linux: source .venv/bin/activate
pip install -r requirements.txt    # numpy 2.5.4, pandas 3.1.1
```

## How to run
Run everything from the project folder, with the environment from "Setup" activated. The runner has two choices:

```bash
python Run_Scripts/run_selection.py                 # Final: the best plan found, 1,583 miles (30 to 90 seconds, depending on the machine)
python Run_Scripts/run_selection.py Clarke-Wright   # Clarke-Wright + local search, 1,607 miles (about 1 second)
```

| Choice | What it runs | Result |
|---|---|---|
| `Final` (the default) | LNS (large neighbourhood search) from the hand-built plan, seed 0, 50 rounds | 1,583 mi, 4 Vans + 2 Straight Trucks |
| `Clarke-Wright` | mixed-fleet Clarke-Wright with re-sequenced routes, then local search | 1,607 mi, 3 Vans + 3 Straight Trucks |

1. **Pick a choice.** Run it with no argument for **Final - large neighborhood with local seach**, or add `Clarke-Wright` (any capitalisation). `--help` shows both.
2. **Read the console line.** It ends in `VALID` and the output folder, for example
   `Clarke-Wright: 1607 mi, 6 routes (3 Van, 3 Straight Truck), 0.9 s, VALID -> <project folder>\results\clarke-wright`.
   `VALID` means the saved plan was re-read and passed the independent validator (the four route limits, vehicle
   eligibility, dock waves). An invalid plan stops the run with an error and writes nothing.
   Two more lines follow, `Routes CSV: file:///...` and `Summary: file:///...`; in the VS Code terminal Ctrl+click opens the file.
3. **Open the results** in `results/final/` or `results/clarke-wright/` (created on the first run):
   - `summary.md`: total miles, routes and fleet, tightest limits, one row per route (stops in visit order, miles, drive,
     unload, duty and span minutes, volume, departure time and dock wave), and the command that reproduces the run.
   - `routes.csv`: the full plan, one row per stop and order, in the format the validator reads.
4. **Check it is repeatable.** Running the same choice again gives the same plan (Final uses a fixed seed); only the runtime changes.

Optional flags: `--out-dir FOLDER` writes the results somewhere else (default `results/`), and `--data-dir FOLDER` reads the
instance from another folder with the same CSV files.

The limits (capacity, 660 / 840 / 600 minutes, speed, dock) are rows of `data/csv/ie7200_Mon_parameters.csv`; edit a row and
re-run to see the effect. Do not edit the unload rows: the validator cross-checks them against the data file.
See `runbook.md` for the environment, the step-by-step workflow and known limitations.

## Layout
| Role | Path | Purpose |
|---|---|---|
| **Run** | `Run_Scripts/run_selection.py` | The one-command runner: Final (default) or Clarke-Wright; validates and saves the plan |
| **Data** | `data/csv/` | Monday instance CSVs (`ie7200_Mon_*.csv`) |
| **Data ingestion** | `src/dispatch/ingest/params.py` | `Params`, `VehicleType` dataclasses, read from the parameters CSV |
| | `src/dispatch/ingest/data.py` | `load_instance` -> `Instance` (orders, locations, distance matrix) |
| **Model** | `src/dispatch/route.py` | Metrics and feasibility of one route with a fixed stop order |
| | `src/dispatch/sequencing.py` | Visit order for a stop set (`nn`, `nn_2opt`, `exact`) |
| | `src/dispatch/dock.py` | Dock waves: departure slot for every route |
| | `src/dispatch/solution.py` | `Solution`, plan CSV export, summary tables |
| | `src/dispatch/reference_plan.py` | The hand-built start plan (2,149 miles) that Final improves |
| **Solvers** | `src/dispatch/solvers/clarke_wright.py` | Mixed-fleet Clarke-Wright savings |
| | `src/dispatch/solvers/local_search.py` | Relocate, swap, 2-opt*, route merge |
| | `src/dispatch/solvers/lns.py` | Large neighbourhood search (destroy, repair, simulated annealing) |
| **Validator** | `src/dispatch/validate.py` | Independent plan validator: re-checks all four limits, eligibility and dock waves from the raw data |
| **Documentation** | `README.md`, `runbook.md` | How to run; environment, workflow, known limitations |
| | `DATA_FINDINGS.md` | Data quirks found |
| **Environment** | `requirements.txt`, `pyproject.toml` | Pinned package versions (Python 3.11+) |
