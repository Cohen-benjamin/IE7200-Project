"""Large neighbourhood search (LNS) for M2 plans, on top of local_search.improve.

One iteration: DESTROY part of the current plan (remove k units, or one whole route), REPAIR it by greedy cheapest
feasible insertion, run local_search.improve on the result, then ACCEPT or reject the new plan with a simulated-annealing
rule (an improving plan is always kept; a worse one is kept with probability exp(-extra miles / temperature), and the
temperature falls every iteration). The best plan ever seen is returned, so the result is never worse than the start.

All randomness comes from one random.Random(seed); every scan and sort is deterministic, so the same seed gives the
same plan. Every parameter is an argument of solve() with a default; nothing is fixed in the code.

A unit is the orders at one stop of one route with the same eligibility (see local_search._units); "k" counts units.
Feasibility is never re-implemented here: the four limits and vehicle eligibility come from local_search._fit_vehicle
(route_metrics underneath) and the dock from local_search._waves (dock.assign_waves underneath).

Units: miles, minutes (runtime in seconds), ft3.
"""
from __future__ import annotations

import dataclasses
import math
import random
import time
from typing import Sequence

from dispatch.dock import to_specs
from dispatch.ingest.data import Instance
from dispatch.solution import Solution, make_solution
from dispatch.solvers import clarke_wright, local_search
from dispatch.solvers.local_search import (DEFAULT_MOVES, _Ctx, _eligible, _fit_vehicle, _insert_positions, _miles, _units,
                                           _waves)

Plan = list
DESTROY_OPS = ("random", "related", "worst_route")


def _make_ctx(inst: Instance, allow_split: bool) -> _Ctx:
    """The shared local-search context (fleet in params order, restricted flags, locations, caches)."""
    return _Ctx(inst, tuple(v.name for v in inst.params.vehicle_types), allow_split,
                inst.orders["RequiresStraightTruck"] == 1, inst.orders["LocationIndex"])


def _plan_of(solution: Solution) -> Plan:
    """A Solution as a plan: list of (vehicle name, stops tuple, orders tuple sorted)."""
    return [(r.vehicle, tuple(r.stops), tuple(sorted(r.orders))) for r in solution.routes]


def _solution_of(plan: Plan, inst: Instance, ctx: _Ctx, method: str, runtime_s: float) -> Solution | None:
    """A plan as a Solution with departures and waves, or None if the dock cannot serve it. runtime_s in seconds."""
    waves = _waves(plan, ctx)
    if waves is None:
        return None
    routes = [(v, list(s), list(o)) for v, s, o in plan]
    return make_solution(to_specs(routes, waves), inst, method, runtime_s)


def _all_units(plan: Plan, ctx: _Ctx) -> list:
    """Every unit of the plan as (route index, stop, orders), in route order then stop order."""
    return [(r, stop, unit) for r, route in enumerate(plan) for stop, unit in _units(route, ctx)]


def _route_miles_per_ft3(route: tuple, ctx: _Ctx) -> float:
    """Miles driven per ft3 delivered by one route (miles / ft3): the 'cost' that worst_route ranks routes by."""
    volume = float(sum(ctx.inst.orders.loc[o, "Volume_ft3"] for o in route[2]))
    return _miles(route[1], ctx) / volume if volume > 0 else float("inf")


def destroy(plan: Plan, ctx: _Ctx, op: str, k: int, rng: random.Random) -> tuple:
    """Remove units from a plan. Returns (partial plan, removed) where removed = [(stop, orders), ...].

    Inputs:
        plan: list of (vehicle, stops, orders).
        op: "random" (k units uniformly), "related" (one random unit plus the k - 1 units whose stops are nearest to
            its stop by the distance matrix, ties by scan order), or "worst_route" (every unit of the route with the
            most miles per ft3, ties: lowest index; k is ignored).
        k: number of units to remove (at most the number of units in the plan).
        rng: the run's random.Random (only random and related draw from it).
    Output:
        the plan without those orders (a stop with no order left disappears, an empty route disappears) and the
        removed units in the order they will be re-inserted."""
    units = _all_units(plan, ctx)
    k = min(k, len(units))
    if op == "random":
        chosen = sorted(rng.sample(range(len(units)), k))
    elif op == "related":
        seed_unit = rng.randrange(len(units))
        dist = ctx.inst.dist_mi
        near = sorted((i for i in range(len(units)) if i != seed_unit),
                      key=lambda i: (float(dist[units[seed_unit][1], units[i][1]]), i))
        chosen = sorted([seed_unit] + near[:k - 1])
    elif op == "worst_route":
        worst = max(range(len(plan)), key=lambda r: (_route_miles_per_ft3(plan[r], ctx), -r))
        chosen = [i for i, u in enumerate(units) if u[0] == worst]
    else:
        raise ValueError(f"unknown destroy operator {op!r}; choose from {list(DESTROY_OPS)}")
    gone = {o for i in chosen for o in units[i][2]}
    partial = []
    for vehicle, stops, orders in plan:
        left = tuple(o for o in orders if o not in gone)
        if left:
            partial.append((vehicle, tuple(x for x in stops if any(ctx.location[o] == x for o in left)), left))
    return partial, [(units[i][1], units[i][2]) for i in chosen]


def repair(partial: Plan, removed: Sequence, ctx: _Ctx):
    """Greedy cheapest feasible insertion of the removed units. Returns the full plan, or None if one cannot be placed.

    Each round lists every way to place every remaining unit: join a route at every position (a stop the route already
    visits just takes the orders), or open a new route; the cost is the added miles. Options are sorted by (added
    miles, unit, route, position) and the first one that passes the four limits (local_search._fit_vehicle: eligibility
    and route_metrics, current vehicle first) AND gets a wave assignment for the whole plan (dock) is taken.
    Inputs: partial (plan), removed ([(stop, orders)]), ctx. Output: plan (list of routes) or None."""
    plan, left = list(partial), list(removed)
    fleet = ctx.fleet
    while left:
        options = []
        for u, (stop, unit) in enumerate(left):
            for r, route in enumerate(plan):
                if not _eligible(route[0], unit, ctx):
                    continue
                orders = tuple(sorted(route[2] + unit))
                for p, new_stops in enumerate(_insert_positions(route[1], stop)):
                    options.append((_miles(new_stops, ctx) - _miles(route[1], ctx), u, r, p, route[0], new_stops, orders))
            options.append((_miles((stop,), ctx), u, len(plan), 0, fleet[0], (stop,), tuple(sorted(unit))))   # a new route
        options.sort(key=lambda o: o[:4])
        for _added, u, r, _p, vehicle, new_stops, orders in options:
            name = _fit_vehicle(new_stops, orders, vehicle, ctx)
            if name is None:
                continue
            trial = list(plan)
            if r == len(plan):
                trial.append((name, new_stops, orders))
            else:
                trial[r] = (name, new_stops, orders)
            if _waves(trial, ctx) is None:
                continue
            plan = trial
            del left[u]
            break
        else:
            return None                                # no remaining unit fits anywhere
    return plan


def solve(inst: Instance, start: Solution | None = None, *, seed: int = 0, iterations: int = 50,
          time_limit_s: float | None = None, destroy_ops: Sequence[str] = DESTROY_OPS,
          destroy_weights: Sequence[float] | None = None, k_min: int = 2, k_max: int = 6,
          start_temp_frac: float = 0.01, cooling: float = 0.95, min_temp: float = 1e-6,
          improve_moves: tuple = DEFAULT_MOVES, improve_strategy: str = "first", allow_split: bool = False,
          tol: float = 1e-9, history: list | None = None) -> Solution:
    """Large neighbourhood search from a valid M2 plan; returns the best plan found (never worse than the start).

    Inputs:
        inst: the instance (the fleet and the dock come from inst.params).
        start: a valid M2 Solution; None = mixed-fleet Clarke-Wright with re-sequencing.
        seed: seed of the one random generator (same seed, same plan).
        iterations: maximum number of destroy-repair-improve rounds.
        time_limit_s: stop before starting a round once this many seconds have passed (None = no limit).
        destroy_ops: operators to draw from ("random", "related", "worst_route").
        destroy_weights: draw weights for destroy_ops (None = equal).
        k_min, k_max: each round removes k units, k drawn uniformly from k_min..k_max (worst_route ignores k).
        start_temp_frac: start temperature as a fraction of the start plan's miles (miles per unit of fraction).
        cooling: temperature is multiplied by this after every round (0 < cooling <= 1).
        min_temp: the temperature never falls below this (miles).
        improve_moves, improve_strategy, allow_split: passed to local_search.improve.
        tol: a plan must save more than this many miles to count as an improvement (float noise guard).
        history: optional list; one dict is appended per round, round 0 = the start: iteration, runtime_s (seconds
            since the start of solve), best_miles, current_miles, candidate_miles (None if the repair failed),
            accepted, temperature, destroy_op, k, removed (units actually removed). Convergence plots use it.
    Output:
        the best Solution seen (method "lns[seed=..,rounds=..]"), valid under every M2 rule. Raises ValueError for a
        bad parameter."""
    if not 1 <= k_min <= k_max:
        raise ValueError("need 1 <= k_min <= k_max")
    if not 0 < cooling <= 1:
        raise ValueError("cooling must be in (0, 1]")
    if not destroy_ops or any(op not in DESTROY_OPS for op in destroy_ops):
        raise ValueError(f"destroy_ops must be a non-empty subset of {list(DESTROY_OPS)}")
    if destroy_weights is not None and len(destroy_weights) != len(destroy_ops):
        raise ValueError("destroy_weights needs one weight per destroy operator")
    t0 = time.perf_counter()
    rng = random.Random(seed)
    ctx = _make_ctx(inst, allow_split)
    if start is None:
        start = clarke_wright.solve(inst, fleet=ctx.fleet, resequence=True)
    current = best = start
    temperature = max(min_temp, start_temp_frac * start.total_miles)         # miles; never 0, so exp(-delta / T) is defined
    log = history if history is not None else []

    def record(it, cand_miles, accepted, op, k, removed):
        log.append(dict(iteration=it, runtime_s=time.perf_counter() - t0, best_miles=best.total_miles,
                        current_miles=current.total_miles, candidate_miles=cand_miles, accepted=accepted,
                        temperature=temperature, destroy_op=op, k=k, removed=removed))

    record(0, None, True, None, None, 0)
    rounds = 0
    for it in range(1, iterations + 1):
        if time_limit_s is not None and time.perf_counter() - t0 >= time_limit_s:
            break
        rounds = it
        op = rng.choices(list(destroy_ops), weights=destroy_weights)[0]
        k = rng.randint(k_min, k_max)
        partial, removed = destroy(_plan_of(current), ctx, op, k, rng)
        plan = repair(partial, removed, ctx)
        candidate = None if plan is None else _solution_of(plan, inst, ctx, "lns-repair", 0.0)
        if candidate is None:                                    # the repair failed: keep the current plan
            accepted, cand_miles = False, None
        else:
            candidate = local_search.improve(candidate, inst, improve_moves, allow_split=allow_split,
                                             strategy=improve_strategy, tol=tol)
            cand_miles = candidate.total_miles
            delta = cand_miles - current.total_miles
            accepted = delta < -tol or rng.random() < math.exp(-delta / temperature)
            if accepted:
                current = candidate
            if cand_miles < best.total_miles - tol:
                best = candidate
        record(it, cand_miles, accepted, op, k, len(removed))
        temperature = max(min_temp, temperature * cooling)
    return dataclasses.replace(best, method=f"lns[seed={seed},rounds={rounds}]",
                               runtime_s=start.runtime_s + time.perf_counter() - t0)
