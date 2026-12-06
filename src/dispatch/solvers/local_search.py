"""Local search for M2 plans (framework, four moves, first / best improvement).

Starts from any valid M2 plan (every route has a vehicle, and the dock can give every route a departure)
and repeatedly applies an improving move. Moves: relocate, swap, 2-opt*, route merge. Every move can change miles;
the objective is total miles and nothing else (no tie-breaks), so a candidate is accepted only if it saves miles.

A plan is a list of routes (vehicle name, stops in visit order, orders), all tuples. A MOVE is a generator
``move(plan, ctx)`` that yields ``(new_plan, label)`` candidates in a fixed order; adding a move means writing one
more such generator and listing it in ``moves``.

How a candidate is judged (cheap first, exact last)
---------------------------------------------------
1. miles: arithmetic on the distance matrix (the same formula as route.py). A candidate must beat the bound (the
   current miles, or the best found so far in "best" mode) by more than `tol`; otherwise it is dropped.
2. limits: every changed route must pass the four limits in route_metrics, on its current vehicle or, if that fails,
   on another type that may carry its orders. Routes left empty disappear.
3. dock: the whole plan goes through dock.assign_waves (a route's departure depends on the plan, so it is not
   fixed per candidate; results are cached per plan). None = rejected.
4. on acceptance each changed route is measured again with route_metrics at its assigned departure (a safety check).
strategy "first": take the first improving candidate in scan order, then restart the scan.
strategy "best": scan every candidate of every move, take the one with the fewest miles (ties: first in scan order),
then rescan.
Stops when a full scan finds nothing, or after max_moves accepted moves.

Units: miles, minutes (departures in minutes after midnight), ft3.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable, Iterator

from dispatch.dock import assign_waves, to_specs
from dispatch.ingest.data import Instance
from dispatch.ingest.params import STRAIGHT_TRUCK_NAME
from dispatch.route import route_metrics
from dispatch.sequencing import exact_sequence
from dispatch.solution import Solution, make_solution

Route = tuple      # (vehicle name, stops tuple, orders tuple)
Plan = list        # list of Route
STRATEGIES = ("first", "best")


@dataclass
class _Ctx:
    """What the moves and the judge need: the instance, the fleet, the split rule, the exact cap and the caches."""

    inst: Instance
    fleet: tuple                      # vehicle type names, the tie-break order (current type is tried first)
    allow_split: bool                 # True: any single order is a unit; False: bundles by (location, eligibility)
    restricted: object                # order -> True if it needs a Straight Truck
    location: object                  # order -> LocationIndex
    max_exact_stops: int = 7          # merge_routes sequences exactly up to this many stops
    miles_cache: dict = field(default_factory=dict)    # stops -> miles
    fit_cache: dict = field(default_factory=dict)      # (vehicle, stops, orders) -> feasible on the four limits?
    wave_cache: dict = field(default_factory=dict)     # tuple of routes -> WaveAssignment or None
    seq_cache: dict = field(default_factory=dict)      # (vehicle, stops, orders) -> best order or None


def _miles(stops: tuple, ctx: _Ctx) -> float:
    """Miles of depot -> stops -> depot (0 for no stops), straight from the distance matrix."""
    if stops not in ctx.miles_cache:
        d, depot = ctx.inst.dist_mi, ctx.inst.depot_index
        path = (depot, *stops, depot)
        ctx.miles_cache[stops] = float(sum(d[a, b] for a, b in zip(path, path[1:]))) if stops else 0.0
    return ctx.miles_cache[stops]


def _eligible(vehicle: str, orders, ctx: _Ctx) -> bool:
    """A restricted order may only ride the Straight Truck."""
    return vehicle == STRAIGHT_TRUCK_NAME or not any(ctx.restricted[o] for o in orders)


def _feasible(vehicle: str, stops: tuple, orders: tuple, ctx: _Ctx) -> bool:
    """The four limits (no departure) for one route on one vehicle, from route_metrics, cached."""
    key = (vehicle, stops, orders)
    if key not in ctx.fit_cache:
        m = route_metrics(list(stops), list(orders), ctx.inst, ctx.inst.params.vehicle(vehicle))
        ctx.fit_cache[key] = m.feasible
    return ctx.fit_cache[key]


def _fit_vehicle(stops: tuple, orders: tuple, current: str, ctx: _Ctx):
    """First eligible vehicle (the current one first) that passes the four limits, or None."""
    for vehicle in (current, *[v for v in ctx.fleet if v != current]):
        if _eligible(vehicle, orders, ctx) and _feasible(vehicle, stops, orders, ctx):
            return vehicle
    return None


def _units(route: Route, ctx: _Ctx) -> list:
    """The units on a route: (stop, orders) bundles in stop order.

    A bundle is the orders at one stop with the same eligibility, i.e. a whole location except at the mixed
    locations (7, 12, 24 on Monday), where restricted and unrestricted orders are separate. With allow_split
    every single order is a unit."""
    _, stops, orders = route
    out = []
    for stop in stops:
        here = [o for o in orders if ctx.location[o] == stop]
        if ctx.allow_split:
            out += [(stop, (o,)) for o in here]
        else:
            for flag in (False, True):
                group = tuple(o for o in here if bool(ctx.restricted[o]) == flag)
                if group:
                    out.append((stop, group))
    return out


def _without(route: Route, unit: tuple, ctx: _Ctx) -> tuple:
    """(stops, orders) of a route after the unit's orders leave; a stop with no order left disappears."""
    left = tuple(o for o in route[2] if o not in unit)
    return tuple(x for x in route[1] if any(ctx.location[o] == x for o in left)), left


def _insert_positions(stops: tuple, stop: int) -> list:
    """Stop sequences after adding a stop: unchanged if it is already visited, else every position, ascending."""
    if stop in stops:
        return [stops]
    return [stops[:k] + (stop,) + stops[k:] for k in range(len(stops) + 1)]


def relocate(plan: Plan, ctx: _Ctx) -> Iterator:
    """Move one unit to another route. Yields (new plan, label).

    The target route gets the orders at the unit's stop if it already visits it, otherwise the stop is inserted at
    every position. A restricted unit only goes to a truck route. The source loses the stop when no order is left
    there, and the route when it is empty. Order: source routes, units in stop order, targets, positions ascending."""
    for s, source in enumerate(plan):
        for stop, unit in _units(source, ctx):
            left_stops, left = _without(source, unit, ctx)
            for t, target in enumerate(plan):
                if t == s or not _eligible(target[0], unit, ctx):
                    continue
                orders = tuple(sorted(target[2] + unit))
                for new_stops in _insert_positions(target[1], stop):
                    cand = list(plan)
                    cand[t] = (target[0], new_stops, orders)
                    cand[s] = (source[0], left_stops, left)
                    yield [r for r in cand if r[2]], f"relocate {unit} from route {s} to route {t}"


def swap(plan: Plan, ctx: _Ctx) -> Iterator:
    """Exchange one unit of route i with one unit of route j (i < j). Yields (new plan, label).

    Each unit joins the stop if the other route already visits that location, otherwise it is inserted at every
    position. Both directions must be eligible (a restricted unit only lands on a truck route). Order: route pairs,
    units of i, units of j, positions of the first insertion, then of the second, ascending."""
    for i, a in enumerate(plan):
        for j in range(i + 1, len(plan)):
            b = plan[j]
            for stop_a, unit_a in _units(a, ctx):
                if not _eligible(b[0], unit_a, ctx):
                    continue
                a_stops, a_left = _without(a, unit_a, ctx)
                for stop_b, unit_b in _units(b, ctx):
                    if not _eligible(a[0], unit_b, ctx):
                        continue
                    b_stops, b_left = _without(b, unit_b, ctx)
                    a_orders, b_orders = tuple(sorted(a_left + unit_b)), tuple(sorted(b_left + unit_a))
                    for new_a in _insert_positions(a_stops, stop_b):
                        for new_b in _insert_positions(b_stops, stop_a):
                            cand = list(plan)
                            cand[i], cand[j] = (a[0], new_a, a_orders), (b[0], new_b, b_orders)
                            yield cand, f"swap {unit_a} (route {i}) with {unit_b} (route {j})"


def _piece(route: Route, stops: tuple, ctx: _Ctx) -> tuple:
    """A piece of a route: (stops, the route's orders at those stops)."""
    return stops, tuple(o for o in route[2] if ctx.location[o] in stops)


def _glue(first: tuple, second: tuple) -> tuple:
    """Drive two pieces one after the other: (stops, orders); a location in both pieces is visited once."""
    return tuple(dict.fromkeys(first[0] + second[0])), tuple(sorted(first[1] + second[1]))


def two_opt_star(plan: Plan, ctx: _Ctx) -> Iterator:
    """Cut two routes and join the pieces differently (2-opt*). Yields (new plan, label).

    Route i is cut after position p and route j after position q (0 .. length, so the end cuts merge whole routes).
    Orders travel with their stop. Two ways to join (the matrix is not metric, so direction matters):
    "tails": head i + tail j and head j + tail i; "heads": head i + reversed head j and reversed tail i + tail j.
    A location in both pieces is visited once. Joins that rebuild the same two routes, or only reverse both whole routes
    (same miles; the dock already picks the better orientation), are skipped. The vehicle of
    each new route starts as its parent's; the judge refits it. Order: route pairs, p ascending, q ascending."""
    for i, a in enumerate(plan):
        for j in range(i + 1, len(plan)):
            b = plan[j]
            for p in range(len(a[1]) + 1):
                a_head, a_tail = _piece(a, a[1][:p], ctx), _piece(a, a[1][p:], ctx)
                for q in range(len(b[1]) + 1):
                    b_head, b_tail = _piece(b, b[1][:q], ctx), _piece(b, b[1][q:], ctx)
                    joins = (("tails", _glue(a_head, b_tail), _glue(b_head, a_tail)),
                             ("heads", _glue(a_head, (b_head[0][::-1], b_head[1])), _glue((a_tail[0][::-1], a_tail[1]), b_tail)))
                    for kind, (stops_1, orders_1), (stops_2, orders_2) in joins:
                        if (stops_1, stops_2) in ((a[1], b[1]), (b[1], a[1])):
                            continue
                        if kind == "heads" and p == 0 and q == len(b[1]):
                            continue                           # only reverses both routes: same miles, the dock picks the orientation
                        cand = list(plan)
                        cand[i], cand[j] = (a[0], stops_1, orders_1), (b[0], stops_2, orders_2)
                        yield [r for r in cand if r[2]], f"2-opt* {kind} routes {i}/{j} cut {p}/{q}"


def _best_order(vehicle: str, stops: tuple, orders: tuple, ctx: _Ctx):
    """Cheapest feasible stop order for a stop set on one vehicle (exact, no departure), or None; cached."""
    key = (vehicle, tuple(sorted(stops)), orders)
    if key not in ctx.seq_cache:
        r = exact_sequence(stops, list(orders), ctx.inst, ctx.inst.params.vehicle(vehicle), ctx.max_exact_stops)
        ctx.seq_cache[key] = tuple(r.sequence) if r.sequence is not None else None
    return ctx.seq_cache[key]


def merge_routes(plan: Plan, ctx: _Ctx) -> Iterator:
    """Put two whole routes on one vehicle (i < j). Yields (new plan, label).

    Up to ctx.max_exact_stops stops the order is the cheapest feasible one from sequencing.exact_sequence, once for
    each eligible vehicle type (the two routes' own types first); above the cap the two concatenations are tried.
    The merged route sits where route i was; route j disappears, which frees its vehicle."""
    for i, a in enumerate(plan):
        for j in range(i + 1, len(plan)):
            b = plan[j]
            stops = tuple(dict.fromkeys(a[1] + b[1]))
            orders = tuple(sorted(a[2] + b[2]))
            options = []
            if len(stops) <= ctx.max_exact_stops:
                for vehicle in dict.fromkeys((a[0], b[0], *ctx.fleet)):
                    order = _best_order(vehicle, stops, orders, ctx) if _eligible(vehicle, orders, ctx) else None
                    if order is not None:
                        options.append((vehicle, order))
            else:
                options = [(a[0], tuple(dict.fromkeys(a[1] + b[1]))), (a[0], tuple(dict.fromkeys(b[1] + a[1])))]
            for vehicle, order in options:
                cand = list(plan)
                cand[i] = (vehicle, order, orders)
                del cand[j]
                yield cand, f"merge routes {i} and {j} on {vehicle}"


DEFAULT_MOVES: tuple[Callable, ...] = (relocate, swap, two_opt_star, merge_routes)


def _waves(plan: Plan, ctx: _Ctx):
    """dock.assign_waves on a plan (None if the dock cannot serve it), cached per plan."""
    key = tuple(plan)
    if key not in ctx.wave_cache:
        ctx.wave_cache[key] = assign_waves([(v, list(s), list(o)) for v, s, o in plan], ctx.inst)
    return ctx.wave_cache[key]


def _fit_changed(cand: Plan, old: set, ctx: _Ctx):
    """The plan with every changed route on a vehicle that passes the four limits, or None if one has none."""
    fitted = []
    for route in cand:
        name = route[0] if route in old else _fit_vehicle(route[1], route[2], route[0], ctx)
        if name is None:
            return None
        fitted.append((name, route[1], route[2]))
    return fitted


def _judge(cand: Plan, old: set, bound: float, ctx: _Ctx, c: dict, tol: float):
    """Run one candidate through the pipeline. Returns (fitted plan, waves, miles) if its miles beat `bound` by more than
    tol and the limits and the dock accept it, else None. Updates the counters c.

    Inputs: cand (plan), old (set of routes in the current plan), bound (miles to beat), ctx, c (counters), tol (miles)."""
    miles = sum(_miles(s, ctx) for _, s, _ in cand)
    if not miles < bound - tol:
        return None                                    # 1. not fewer miles: dropped
    c["miles_pass"] += 1
    fitted = _fit_changed(cand, old, ctx)              # 2. the four limits of every changed route
    if fitted is None:
        return None
    c["limits_pass"] += 1
    c["wave_checks"] += 1
    waves = _waves(fitted, ctx)                        # 3. the dock decides for the whole plan
    if waves is None:
        c["wave_rejected"] += 1                        # the dock cannot serve this plan
        return None
    return fitted, waves, miles


def improve(solution: Solution, inst: Instance, moves: tuple = DEFAULT_MOVES, *, allow_split: bool = False,
            strategy: str = "first", tol: float = 1e-9, max_moves: int = 1000, max_exact_stops: int = 7,
            stats: dict | None = None) -> Solution:
    """Improve a valid M2 plan by local search.

    Inputs:
        solution: a valid M2 plan (a feasible wave assignment must exist for its routes).
        inst: the instance (its params hold the fleet and the dock).
        moves: move generators, tried in this order (default: all four).
        allow_split: False = a location's orders move together (bundles by eligibility, so only the mixed
            locations 7, 12, 24 can be split); True = any single order can move alone.
        strategy: "first" = take the first improving candidate then rescan; "best" = scan everything, take the best.
        tol: a candidate must save more than this many miles to count (float noise guard).
        max_moves: cap on accepted moves (a safeguard); stats["stopped_by_cap"] says if it was hit.
        max_exact_stops: merge_routes sequences exactly up to this many stops.
        stats: optional dict, filled with per-move counters (candidates, miles_pass, limits_pass, wave_checks,
            wave_rejected, accepted) and start_miles, end_miles, passes, stopped_by_cap.
    Output:
        a new Solution (method "<old>+local_search") with miles <= the start, every route valid, departures and
        waves assigned. Raises ValueError if the start plan has no feasible wave assignment or the strategy is
        unknown, RuntimeError if a changed route fails the departure re-check (cannot happen if the judge is right).
    """
    if strategy not in STRATEGIES:
        raise ValueError(f"unknown strategy {strategy!r}; choose from {list(STRATEGIES)}")
    t0 = time.perf_counter()
    ctx = _Ctx(inst, tuple(v.name for v in inst.params.vehicle_types), allow_split,
               inst.orders["RequiresStraightTruck"] == 1, inst.orders["LocationIndex"], max_exact_stops)
    plan: Plan = [(r.vehicle, tuple(r.stops), tuple(sorted(r.orders))) for r in solution.routes]
    assignment = _waves(plan, ctx)
    if assignment is None:
        raise ValueError("start plan has no feasible wave assignment")
    miles_now = sum(_miles(s, ctx) for _, s, _ in plan)
    counters = {m.__name__: dict(candidates=0, miles_pass=0, limits_pass=0, wave_checks=0, wave_rejected=0,
                                 accepted=0) for m in moves}
    start_miles, passes, accepted_total, capped = miles_now, 0, 0, False

    while True:
        passes += 1
        old, found = set(plan), None                   # found = (judged candidate, move name)
        for move in moves:
            c = counters[move.__name__]
            for cand, _label in move(plan, ctx):
                c["candidates"] += 1
                bound = miles_now if found is None else found[0][2]
                hit = _judge(cand, old, bound, ctx, c, tol)
                if hit is not None:
                    found = (hit, move.__name__)
                    if strategy == "first":
                        break
            if found is not None and strategy == "first":
                break
        if found is None:
            break
        (fitted, waves, new_miles), name = found
        for i, route in enumerate(fitted):             # 5. safety: changed routes at their departure
            if route not in old:
                m = route_metrics(list(waves.stops[i]), list(route[2]), inst,
                                  inst.params.vehicle(route[0]), depart_min=waves.depart_min[i])
                if not m.feasible:
                    raise RuntimeError(f"accepted route {route} fails at departure {waves.depart_min[i]}")
        plan = [(v, tuple(waves.stops[i]), o) for i, (v, _, o) in enumerate(fitted)]
        assignment, miles_now = waves, new_miles
        counters[name]["accepted"] += 1
        accepted_total += 1
        if accepted_total >= max_moves:
            capped = True
            break

    if stats is not None:
        stats.update(counters)
        stats.update(start_miles=start_miles, end_miles=miles_now, passes=passes, stopped_by_cap=capped)
    routes = [(v, list(s), list(o)) for v, s, o in plan]
    return make_solution(to_specs(routes, assignment), inst, f"{solution.method}+local_search",
                         solution.runtime_s + time.perf_counter() - t0)
