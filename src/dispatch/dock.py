"""Plan-level dock rules: give every route a departure slot.

Split of responsibilities: route-level feasibility (the four limits of ONE route) lives in route.py and is
always decided by ``route.route_metrics``; this module only decides WHEN each route leaves the dock.
Nothing here re-implements a limit.

The dock releases vehicles in waves (``Params.departure_slots``: 300, 300, 390, 390, 480, ... with
2 bays). A route that leaves at t starts service at its first stop at max(window_start, t + first
leg), and its span must end by window_end. A late slot therefore hurts routes with a long span or a
far first stop, so WHICH route gets WHICH slot matters.

Closed form: the latest departure
---------------------------------
Notation, for one orientation of a route:
    ws, we   window start / end (480, 1080)          r  minutes per mile
    S        span = inter-stop driving + unload (the same whatever the departure)
    F        first leg = d[depot, first stop] * r (minutes)
A departure t starts service at a = max(ws, t + F), and the route fits iff a + S <= we.
  Case A, t + F <= ws (service would start at 480 anyway): a = ws, so it fits iff S <= we - ws,
          whatever t is.
  Case B, t + F >  ws: a = t + F, so it fits iff t <= we - S - F.
If S > we - ws nothing fits. Otherwise we - S - F >= ws - F, so case A (t <= ws - F) and case B
(ws - F < t <= we - S - F) join up and
    latest departure  L = we - S - F          (every earlier departure fits too: the vehicle waits).
The departure-independent limits (volume, drive, duty and S <= we - ws) are exactly
``route_metrics(..., depart_min=None).feasible``; if that is False the route has no latest departure.
Span slack at departure t:  slack(t) = min(W, L - t)  with  W = we - ws - S
(flat at W while the vehicle waits for the window, then it falls minute for minute).

Reversal: a route and its reverse have the same S and the same miles (the matrix is symmetric, as
sequencing.py assumes) but a different F: the old last stop's depot leg. The orientation with the
shorter first leg has the larger L and the same W, so it is never worse. Each route picks its own
better orientation independently of the others (ties keep the forward order). The reversed route
is still judged by route_metrics.

Why earliest-deadline order is optimal (exchange argument)
----------------------------------------------------------
The slots t_1 <= t_2 <= ... are identical resources except for their time (the bays just repeat a
time), and a route has only a deadline L and a cap W: slack(route, slot) = min(W, L - t).
  - Swap step. Suppose L_a <= L_b but route b has the earlier slot t_i and a the later one t_j
    (t_i <= t_j). After swapping, a has slack min(W_a, L_a - t_i) >= min(W_a, L_a - t_j), and b has
    min(W_b, L_b - t_j) >= min(W_a, L_a - t_j) because W_b >= b's old slack >= the old minimum and
    L_b - t_j >= L_a - t_j. So both new slacks are at least the old minimum of the pair: a swap
    never lowers the tightest slack, and never turns a feasible assignment infeasible.
  - Repeating the swap sorts the assignment: sorted deadlines get sorted slots. Hence if ANY
    assignment is feasible, the sorted one is, and its tightest slack is the maximum possible.
  - The first n slots are the best n: moving a route to an earlier slot never lowers its slack.
  - Routes may be reversed independently (above), so the choice of orientation does not interact
    with the choice of slot.

Units: minutes after midnight, minutes, miles.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import NamedTuple, Sequence

from dispatch.ingest.data import Instance
from dispatch.ingest.params import VehicleType
from dispatch.route import route_metrics


class LatestDeparture(NamedTuple):
    """Latest departure of a route.

    Attributes:
        depart_min: latest departure (minutes after midnight) at which all four limits still hold.
        is_reversed: True if the REVERSED stop order gives the later latest departure.
    """

    depart_min: float
    is_reversed: bool


class _Candidate(NamedTuple):
    """One orientation of a route that passes the four limits."""

    latest: float            # L = we - S - F (minutes after midnight)
    wait_slack: float        # W = we - ws - S: the span slack while the vehicle waits for the window (min)
    is_reversed: bool        # True for the reversed stop order
    stops: tuple             # the stop order of this orientation


@dataclass(frozen=True)
class WaveAssignment:
    """Departure slots for a list of routes. Every tuple is indexed like the input routes.

    Attributes:
        stops: final stop order of each route (reversed where that is better).
        depart_min: departure of each route (minutes after midnight), from Params.departure_slots.
        wave: dock wave number of each route (1, 2, ...).
        reversed_flags: True where the route is driven in reverse.
        tightest_span_slack_min: the smallest span slack over all routes at these departures (min);
            the only slack that depends on the assignment. inf for no routes.
    """

    stops: tuple
    depart_min: tuple
    wave: tuple
    reversed_flags: tuple
    tightest_span_slack_min: float


def _first_leg_min(stops: Sequence[int], inst: Instance) -> float:
    """Driving time depot -> first stop (min)."""
    return float(inst.dist_mi[inst.depot_index, stops[0]]) * inst.params.drive_min_per_mile


def _candidate(stops, orders, vehicle, inst, is_reversed) -> _Candidate | None:
    """One orientation: its latest departure, or None if it fails a departure-independent limit."""
    m = route_metrics(stops, orders, inst, vehicle)          # no departure: volume, drive, duty, span <= window
    if not m.feasible:
        return None
    p = inst.params
    latest = p.window_end_min - m.span_min - _first_leg_min(stops, inst)       # L = we - S - F
    wait_slack = (p.window_end_min - p.window_start_min) - m.span_min          # W = we - ws - S
    return _Candidate(latest, wait_slack, is_reversed, tuple(stops))


def _best_candidate(stops, orders, vehicle, inst, allow_reverse) -> _Candidate | None:
    """The orientation with the later latest departure (ties: forward), or None if neither fits."""
    if len(stops) == 0:
        raise ValueError("a route needs at least one stop")
    options = [_candidate(stops, orders, vehicle, inst, False)]
    if allow_reverse and len(stops) > 1:
        options.append(_candidate(list(stops)[::-1], orders, vehicle, inst, True))
    options = [c for c in options if c is not None]
    if not options:
        return None
    return max(options, key=lambda c: c.latest)              # max keeps the first (forward) on a tie


def latest_departure(stops, orders, vehicle: VehicleType, inst: Instance, *,
                     allow_reverse: bool = True) -> LatestDeparture | None:
    """Latest departure at which a route still meets all four limits (closed form in the module docstring).

    Inputs:
        stops: LocationIndex values in visit order (depot not included), at least one.
        orders: OrderIndex values the route delivers.
        vehicle: the VehicleType driving it.
        inst: problem instance (window, minutes per mile and dock values come from inst.params).
        allow_reverse: also try the reversed stop order and keep the one with the later latest departure.
    Output:
        LatestDeparture(depart_min, is_reversed): L = window_end - span - first leg (minutes after midnight),
        or None if the route fails volume, drive, duty or span even with no departure time.
        Every departure up to L is feasible (earlier ones just wait for the window to open).
        Raises ValueError for an empty stop list.
    """
    c = _best_candidate(stops, orders, vehicle, inst, allow_reverse)
    return None if c is None else LatestDeparture(c.latest, c.is_reversed)


def assign_waves(routes: Sequence[tuple], inst: Instance) -> WaveAssignment | None:
    """Give every route a departure slot so that all routes are feasible, if that is possible.

    Earliest-deadline order is optimal (exchange argument in the module docstring): sort the routes by
    latest departure ascending and hand out the slots of Params.departure_slots in order.

    Inputs:
        routes: list of (vehicle_name, stops, orders), the shape make_solution takes.
        inst: problem instance (dock values must be set in inst.params).
    Output:
        WaveAssignment (departures in minutes after midnight, waves, reversal flags and the tightest span
        slack), or None if some route fits no departure or the sorted deadlines miss their slots, which
        means no assignment at all is feasible. No routes gives an empty assignment.
        Ties in latest departure keep the input order, so the result is deterministic.
        Raises ValueError if the dock values are missing.
    """
    n = len(routes)
    if n == 0:
        return WaveAssignment((), (), (), (), float("inf"))
    candidates = []
    for vehicle_name, stops, orders in routes:
        c = _best_candidate(stops, orders, inst.params.vehicle(vehicle_name), inst, True)
        if c is None:
            return None                                       # this route fits no departure at all
        candidates.append(c)
    slots = inst.params.departure_slots(n)                    # n slot times, earliest first
    bays = int(inst.params.dock_bays)
    # Earliest deadline first: the route that must leave soonest gets the earliest slot.
    order = sorted(range(n), key=lambda i: (candidates[i].latest, i))
    depart = [0.0] * n
    wave = [0] * n
    tightest = float("inf")
    for position, i in enumerate(order):
        t = slots[position]
        c = candidates[i]
        if c.latest < t:
            return None                                       # Hall check: this deadline misses its slot, so no assignment works
        depart[i] = t
        wave[i] = position // bays + 1                        # bays routes share each wave
        tightest = min(tightest, c.wait_slack, c.latest - t)  # slack(t) = min(W, L - t)
    return WaveAssignment(tuple(c.stops for c in candidates), tuple(depart), tuple(wave),
                          tuple(c.is_reversed for c in candidates), tightest)


def to_specs(routes: Sequence[tuple], assignment: WaveAssignment) -> list:
    """Route specs for make_solution: (vehicle, stops in final order, orders, depart_min, wave).

    Inputs: the routes given to assign_waves and its result.
    Output: one spec per route, in input order.
    """
    return [(vehicle_name, list(assignment.stops[i]), list(orders),
             assignment.depart_min[i], assignment.wave[i])
            for i, (vehicle_name, _stops, orders) in enumerate(routes)]
