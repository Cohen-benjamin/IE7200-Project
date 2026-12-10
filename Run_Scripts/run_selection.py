"""Run one of two solutions of the M2 problem (mixed fleet of Vans and Straight Trucks, dock waves) and save its plan.

Choose one (from the project folder):
    python Run_Scripts/run_selection.py                 # Final (the default): the best plan found, 1,583 miles, 30 to 90 s depending on the machine
    python Run_Scripts/run_selection.py Clarke-Wright   # the Clarke-Wright heuristic plus local search, 1,607 miles, about 1 s

    Final           LNS (large neighbourhood search) from the hand-built plan, seed 0, 50 rounds
    Clarke-Wright   mixed-fleet Clarke-Wright with re-sequenced routes, then local search

What you get in results/<choice>/ (results/final/ or results/clarke-wright/)
    routes.csv   the plan (every route, stop and order, with departure and wave)
    summary.md   settings, totals, tightest limits, validation verdict, one row per route, the reproduce command
Every plan is saved, re-read and checked by validate_plan (the four route limits, vehicle eligibility, dock waves)
BEFORE anything is kept: an invalid plan stops the run and writes nothing.

Units: miles, minutes, seconds (runtime), ft3; utilization in percent of each limit.
"""
import argparse
import sys
import tempfile
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))      # lets "import dispatch" work without "pip install -e ."

from dispatch.ingest.data import FILE_PREFIX, load_instance
from dispatch.ingest.params import load_params
from dispatch.reference_plan import reference_specs
from dispatch.solution import make_solution
from dispatch.solvers import clarke_wright, lns, local_search
from dispatch.validate import validate_plan

DATA_DIR = ROOT / "data" / "csv"
RESULTS_DIR = ROOT / "results"                          # gitignored; results are never committed

# ============================ SETTINGS =======================================
# The configuration that gave the best plan found (a search over 20 seeded LNS runs): 1,583 miles.
BEST_SEED, BEST_ROUNDS = 0, 50
DEFAULT_CHOICE = "final"
# =============================================================================

CHOICES = {                    # key -> (name shown, what it runs, what to expect)
    "final": ("Final", f"LNS from the hand-built plan, seed {BEST_SEED}, {BEST_ROUNDS} rounds", "1,583 mi, 30 to 90 s depending on the machine"),
    "clarke-wright": ("Clarke-Wright", "mixed-fleet Clarke-Wright with re-sequenced routes, then local search",
                      "1,607 mi, about 1 s"),
}


def _hand_built_plan(instance):
    """The hand-built reference plan (2,149 mi) with departures and waves: the start of Final."""
    return make_solution(reference_specs(instance), instance, "hand-built", 0.0)


def build_plan(choice: str, instance) -> tuple:
    """Solve with the chosen method. Returns (Solution, the instance the plan must be validated against).

    Inputs: choice ("final" or "clarke-wright"), instance (the full instance).
    Output: (solution, instance). Raises ValueError for an unknown choice."""
    if choice == "final":
        return lns.solve(instance, _hand_built_plan(instance), seed=BEST_SEED, iterations=BEST_ROUNDS), instance
    if choice == "clarke-wright":
        fleet = tuple(v.name for v in instance.params.vehicle_types)
        return local_search.improve(clarke_wright.solve(instance, fleet=fleet, resequence=True), instance), instance
    raise ValueError(f"unknown choice {choice!r}; choose from {list(CHOICES)}")


def validate_saved_plan(sol, instance, params, tmp_dir) -> list:
    """Save a plan with Solution.to_csv, read it back, and validate it with EVERY rule.

    M2 is the only problem, so there is one rule set for every plan: enforce_eligibility=True and check_dock=True
    (restricted orders on trucks, every route with a departure on the dock grid and a matching wave, span ending
    by the window close, and the four route limits). A plan from an M1 solver (all Vans, no departures) is
    therefore rejected.

    Inputs:
        sol: the Solution to check.
        instance: the instance it was solved on (for the raw data).
        params: limits and dock values read from the raw parameters CSV.
        tmp_dir: folder for the temporary plan file (minutes, miles, ft3 as in the plan CSV).
    Output:
        list of Violation; empty = valid.
    """
    path = Path(tmp_dir) / "routes.csv"
    sol.to_csv(path, instance)
    plan = pd.read_csv(path)
    return validate_plan(plan, instance, params, enforce_eligibility=True, check_dock=True)


def _md_table(header: list, rows: list) -> str:
    """A markdown table from a header row and a list of row lists."""
    lines = ["| " + " | ".join(header) + " |", "|" + "|".join("---" for _ in header) + "|"]
    return "\n".join(lines + ["| " + " | ".join(str(c) for c in row) + " |" for row in rows])


def summary_markdown(choice: str, sol, n_orders: int) -> str:
    """The summary.md text for one validated plan.

    Inputs: choice (key of CHOICES), sol (the Solution), n_orders (orders in the instance, for the validation line).
    Output: markdown with the choice, results, a link to routes.csv, tightest limits, validation verdict, one row per route (with departure
    and wave) and the reproduce command."""
    name, what, _expect = CHOICES[choice]
    util, slack = sol.utilization(), sol.tightest_slack()
    results = [["Routes", sol.n_routes], ["Fleet", ", ".join(f"{n} {k}" for k, n in sol.fleet_mix().items())],
               ["Total miles", f"{sol.total_miles:.0f}"],
               ["Volume utilization (avg / max)", f"{util['volume_pct'].mean():.0f}% / {util['volume_pct'].max():.0f}%"],
               ["Duty utilization (avg / max)", f"{util['duty_pct'].mean():.0f}% / {util['duty_pct'].max():.0f}%"],
               ["Span utilization (avg / max)", f"{util['span_pct'].mean():.0f}% / {util['span_pct'].max():.0f}%"],
               ["Runtime", f"{sol.runtime_s:.2f} s"]]
    limits = [[row_name, f"{row.slack:.1f}", int(row.route_id)] for row_name, row in slack.iterrows()]
    routes = [[r["route"], r["vehicle"], r["stops"].replace("-", " - "), int(r["n_orders"]), f"{r['miles_total']:.0f}",
               f"{r['drive_min']:.1f}", f"{r['unload_min']:.1f}", f"{r['duty_min']:.1f}", f"{r['span_min']:.1f}",
               f"{r['volume_ft3']:.0f}", f"{r['depart_min']:.0f}", int(r["wave"])]
              for _, r in sol.summary_table().iloc[:-1].iterrows()]
    return "\n".join([
        f"# Results: {name}", "", f"{what}.", "", "## Results", "", _md_table(["Measure", "Value"], results), "",
        "## Tightest limits (smallest slack over all routes)", "",
        _md_table(["Constraint", "Slack (ft3 or min)", "Route"], limits), "",
        "Plan file: [routes.csv](routes.csv)", "",
        "## Validation", "",
        f"**VALID.** routes.csv was saved and re-checked by validate_plan against the raw data: all {n_orders} orders "
        "delivered exactly once, the four limits met on every route, restricted orders on Straight Trucks, every route's "
        "departure and wave consistent with the dock, and the reported numbers match the recomputed ones.", "",
        "## Routes (stops in visit order, depot at both ends)", "",
        _md_table(["Route", "Vehicle", "Stops", "Orders", "Miles", "Drive (min)", "Unload (min)", "Duty (min)", "Span (min)",
                   "Volume (ft3)", "Departs (min)", "Wave"], routes), "",
        f"Reproduce: `python Run_Scripts/run_selection.py {choice}`", ""])


def run_method(choice: str, instance, params, out_dir: Path) -> dict:
    """Solve, validate the saved plan, then write routes.csv and summary.md.

    Inputs: choice (key of CHOICES), instance (the full instance), params (limits for the validator, from the raw
    parameters CSV), out_dir (the folder that will hold this choice's own sub-folder).
    Output: dict with choice, routes, fleet, total_miles, runtime_s and path.
    Raises RuntimeError if the plan fails validation; nothing is written in that case."""
    sol, plan_instance = build_plan(choice, instance)
    with tempfile.TemporaryDirectory() as tmp:
        problems = validate_saved_plan(sol, plan_instance, params, tmp)
    if problems:
        details = "\n".join(f"  route {v.route_id}: [{v.check}] {v.detail}" for v in problems)
        raise RuntimeError(f"{choice}: plan failed validation, nothing written:\n{details}")
    folder = Path(out_dir) / choice
    folder.mkdir(parents=True, exist_ok=True)
    sol.to_csv(folder / "routes.csv", plan_instance)
    (folder / "summary.md").write_text(summary_markdown(choice, sol, len(plan_instance.orders)), encoding="utf-8")
    return {"choice": choice, "routes": sol.n_routes, "total_miles": sol.total_miles,
            "fleet": ", ".join(f"{n} {k}" for k, n in sol.fleet_mix().items()), "runtime_s": sol.runtime_s, "path": folder}


def build_parser() -> argparse.ArgumentParser:
    """The command line: one optional choice (Final or Clarke-Wright, any capitalisation) and two folder options."""
    menu = "\n".join(f"  {name:<14} {what} ({expect})" for name, what, expect in CHOICES.values())
    p = argparse.ArgumentParser(description="Run Final or Clarke-Wright on the M2 problem and save its plan.",
                                epilog="choices:\n" + menu, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("choice", nargs="?", default=DEFAULT_CHOICE, type=str.lower, choices=list(CHOICES),
                   metavar="{Final,Clarke-Wright}", help="which solution to run (default: Final)")
    p.add_argument("--data-dir", type=Path, default=DATA_DIR, help="folder with the instance CSVs")
    p.add_argument("--out-dir", type=Path, default=RESULTS_DIR, help="where results are written")
    return p


def main(argv=None) -> dict:
    """Parse the command line, run the chosen solution, print a short summary. Returns the result dict."""
    args = build_parser().parse_args(argv)
    instance = load_instance(args.data_dir)
    params = load_params(Path(args.data_dir) / f"{FILE_PREFIX}_parameters.csv")
    result = run_method(args.choice, instance, params, args.out_dir)
    print(f"{CHOICES[args.choice][0]}: {result['total_miles']:.0f} mi, {result['routes']} routes ({result['fleet']}), "
          f"{result['runtime_s']:.1f} s, VALID -> {result['path']}")
    for label, name in (("Routes CSV", "routes.csv"), ("Summary   ", "summary.md")):
        print(f"{label}: {(Path(result['path']) / name).resolve().as_uri()}")    # a link the terminal can click
    return result


if __name__ == "__main__":
    main()
