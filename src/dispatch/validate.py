"""Independent plan validator (must not import route.py).

Why this validator exists
-------------------------
- The brief (sections 6 and 8) requires every route of the final plan to be re-checked;
  a plan that fails cannot get full credit.
- It is a SECOND, independent implementation: it never imports route.py and
  never calls VehicleType.unload_time_min, so one bug would have to be made
  twice to slip through.
- It also checks what the workbook does not: every Monday order delivered
  exactly once, and the plan's reported numbers are true.

Plan CSV format (rows in visit order)
-------------------------------------
    route_id, vehicle, LocationIndex, OrderIndex,
    miles_total, miles_interstop, drive_min, unload_min, duty_min,
    span_min, volume_ft3            <- REPORTED metrics, same on every row
    depart_min                      <- OPTIONAL: when the route leaves the depot
                                       (minutes after midnight), same on every row.
                                       Absent or empty = no departure time, and the
                                       span limit is the whole window (M1 plans).
                                       Given = service at the first stop starts at
                                       max(window open, depart_min + first leg) and
                                       span must fit before the window closes.
    wave                            <- OPTIONAL: dock wave number (1, 2, ...), same on every
                                       row. Only read when check_dock=True.
    service_start_min               <- OPTIONAL claim: when the first delivery starts.
                                       Never trusted: recomputed from the matrix and
                                       reported as metric_mismatch if it differs.
Each route's first and last row is the depot with OrderIndex empty.
Consecutive rows at the same location are one stop. Example, depot -> 4 -> 7:
    (0, -) (4, 4) (4, 10) (7, 3) (7, 41) (0, -)

M2 vehicle rules
----------------
- Each route is held to ITS OWN vehicle's capacity (1,400 ft3 for the Straight
  Truck, 3,200 for the Van).
- "eligibility": an order with RequiresStraightTruck = 1 (read from the instance,
  never from the plan file) must be on a Straight Truck route. Off by default
  (enforce_eligibility=False) because M1 plans put every order on a Van.
- A location may be visited by two DIFFERENT routes (e.g. location 7: order 41 on
  a truck, order 3 on a van). "repeat_stop" is per route, so that is legal.

M2 dock rules (only with check_dock=True; each has its own code)
----------------------------------------------------------------
The dock opens at dock_open_min and releases vehicles dock_bays at a time, one
wave every dock_load_min_per_vehicle. A departure is "on the grid" if it equals
open + k * load for a whole number k >= 0; its wave is then k + 1.
- "missing_departure": a route has no depart_min or no wave.
- "dock_slot": a departure is not on the grid, or more than dock_bays routes
  share one departure time.
- "window": service starts at max(window_start, depart_min + drive to the first
  stop), recomputed from the distance matrix, and the span must end by
  window_end. (This is the same departure-aware limit that is called "span" when
  check_dock is off, so earlier behaviour does not change.)
- "wave_mismatch": the wave column is not k + 1 for the route's departure.
The grid is rebuilt here from the three dock values; Params.departure_slots is
not used, so this stays an independent check.

Units: miles, minutes, ft3.
"""
from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from dispatch.ingest.data import Instance
from dispatch.ingest.params import STRAIGHT_TRUCK_NAME, VAN_NAME, Params

# The numbers a plan claims for each route (names in the plan file).
METRIC_COLS = ["miles_total", "miles_interstop", "drive_min", "unload_min",
               "duty_min", "span_min", "volume_ft3"]
# The data file rounds each order's unload time to 2 decimals, so it can differ
# from max(floor, rate * volume) by up to this much PER ORDER (DATA_FINDINGS #2).
UNLOAD_TOL_PER_ORDER = 0.006
# Every column the plan file must have, or we cannot check it.
REQUIRED_COLS = ["route_id", "vehicle", "LocationIndex", "OrderIndex", *METRIC_COLS]


# frozen=True: a Violation can't be edited after it is created.
@dataclass(frozen=True)
class Violation:
    """One problem: which route (None = whole plan), a short code, the numbers."""

    route_id: int | None   # which route is wrong; None = the whole plan
    check: str             # short label, e.g. "span" or "duplicate_order"
    detail: str            # sentence with the numbers, for a human to read


def validate_plan(plan: pd.DataFrame, instance: Instance, params: Params,
                  metric_tol: float = 1e-6, *,
                  enforce_eligibility: bool = False,
                  check_dock: bool = False) -> list[Violation]:
    """Check a plan against raw data and return EVERY problem found.

    Inputs:
        plan: plan table in the format above (e.g. pd.read_csv of a plan file).
        instance: loaded instance (distance matrix, orders table).
        params: limits to enforce; instance.params is NOT used.
        metric_tol: allowed |reported - recomputed| per metric (float noise).
        enforce_eligibility: keyword only. False (default) = M1 behaviour: any
            order may ride any vehicle. True = M2: orders with
            RequiresStraightTruck = 1 must be on a Straight Truck route.
        check_dock: keyword only. False (default) = M1 behaviour: departures
            are optional and not checked against the dock. True = M2: every
            route needs depart_min and wave, departures must be on the dock
            grid with at most dock_bays routes per time, and the wave must
            agree (codes missing_departure, dock_slot, window, wave_mismatch).
            Needs the three dock values in params, or ValueError is raised.
    Output:
        list of Violation; empty list = valid plan. `plan` is not modified.
    """
    if check_dock and (params.dock_open_min is None or params.dock_bays is None
                       or params.dock_load_min_per_vehicle is None):
        raise ValueError("check_dock=True needs dock_open_min, dock_bays and "
                         "dock_load_min_per_vehicle in params")
    # Step 0: a missing column makes every later check meaningless, so stop here.
    missing = [c for c in REQUIRED_COLS if c not in plan.columns]
    if missing:
        return [Violation(None, "schema", f"missing columns: {missing}")]
    df = plan.copy()                  # work on a copy: never change the caller's table
    # Depot rows have an empty OrderIndex; to_numeric turns empty into NaN ("no number").
    df["OrderIndex"] = pd.to_numeric(df["OrderIndex"], errors="coerce")

    # Step 1: look at the whole plan: is every order delivered exactly once?
    out = _check_coverage(df, instance)
    # Step 2: look at each route on its own. groupby splits the table by route_id;
    # the rows inside each route stay in file order (= visit order).
    for route_id, rows in df.groupby("route_id", sort=True):
        # Is it a real route? Also collects the stops/orders/vehicle for the next step.
        problems, stops, orders, vehicle, broken = _check_shape(int(route_id), rows, instance, params)
        out += problems               # add this route's shape problems to the list
        # Step 3: the numbers only make sense for a sound route, so skip them otherwise.
        if not problems and not broken:
            out += _check_numbers(int(route_id), rows, stops, orders, vehicle,
                                  instance, params, metric_tol, enforce_eligibility, check_dock)
    if check_dock:
        out += _check_dock_capacity(df, params, metric_tol)   # needs every route at once, so it is a plan-level check
    return out                        # empty list = nothing wrong


def _check_coverage(df: pd.DataFrame, instance: Instance) -> list[Violation]:
    """Unknown, duplicated and missing orders over the whole plan.

    Inputs: plan table (OrderIndex numeric, NaN on depot rows); instance.
    Output: plan-level Violations (route_id None).
    """
    # Every order number in the plan; dropna removes depot rows (they have no order).
    delivered = df["OrderIndex"].dropna().astype(int)
    known = set(instance.orders.index)    # the 43 orders that MUST be delivered
    out = []
    # Set difference (A - B = items in A that are not in B).
    # In the plan but not in the data: the plan invented an order.
    for o in sorted(set(delivered) - known):
        out.append(Violation(None, "unknown_order", f"order {o}"))
    # value_counts = how many times each order appears in the plan.
    counts = delivered.value_counts()
    # Appearing twice means it was delivered twice (same route or two routes).
    for o in sorted(counts.index[counts > 1]):
        out.append(Violation(None, "duplicate_order", f"order {o} delivered {counts[o]} times"))
    # In the data but not in the plan: an order was forgotten.
    never = sorted(known - set(delivered))
    if never:
        out.append(Violation(None, "missing_order", f"orders never delivered: {never}"))
    return out


def _check_shape(route_id: int, rows: pd.DataFrame, instance: Instance, params: Params):
    """Is this a real route? Depot at both ends, real orders at their own stops.

    Inputs: route id; this route's rows in visit order; instance; params.
    Output: (violations, stops, orders, vehicle, broken)
        stops   LocationIndex of each stop, in visit order
        orders  OrderIndex values delivered
        vehicle the VehicleType named on the route (None if unknown)
        broken  True if an unknown order (reported by coverage) blocks the numbers
    """
    depot = instance.depot_index                         # matrix index of the depot (0)
    true_loc = instance.orders["LocationIndex"]          # raw data: where each order really goes
    locs = rows["LocationIndex"].astype(int).tolist()    # location of each row, in order
    ords = rows["OrderIndex"].tolist()                   # order of each row (NaN = no order)
    # Lists we fill as we read the route, plus a flag for "can't continue".
    out, stops, orders, broken = [], [], [], False

    # --- Both ends of a route must be the depot, delivering nothing ---------
    starts_ok = locs[0] == depot and pd.isna(ords[0])    # first row = depot, no order
    # (needs 2+ rows, or one row would count as both start and end)
    ends_ok = len(rows) >= 2 and locs[-1] == depot and pd.isna(ords[-1])
    if not starts_ok:
        out.append(Violation(route_id, "depot_start", f"first row is location {locs[0]}"))
    if not ends_ok:
        out.append(Violation(route_id, "depot_end", f"last row is location {locs[-1]}"))

    # --- Which rows are real stops? Everything between the depot rows -------
    # If an end row is missing, that row is a real stop: keep it, don't skip it.
    first = 1 if starts_ok else 0                        # skip row 0 only if it is the depot
    last = len(locs) - 1 if ends_ok else len(locs)       # skip the last row only if it is the depot
    # zip walks the two lists together: (location, order) one row at a time.
    for loc, o in zip(locs[first:last], ords[first:last]):
        if pd.isna(o):                                   # a stop row with no order,
            out.append(Violation(route_id, "order_location",    # e.g. depot mid-route
                                 f"row at location {loc} has no order"))
            continue                                     # nothing else to check on this row
        o = int(o)                                       # NaN made it a float; back to a whole number
        if o not in true_loc.index:                      # order doesn't exist in the data:
            broken = True                                # coverage already reported it, so
            continue                                     # just skip the numbers for this route
        # An order must be delivered at its own location, from the raw data.
        # This one rule also catches a bogus location or a depot visit mid-route.
        if int(true_loc[o]) != loc:
            out.append(Violation(route_id, "order_location",
                                 f"order {o} belongs at {int(true_loc[o])}, row says {loc}"))
        orders.append(o)                                 # remember the order for the numbers
        # Same location as the previous row = same stop (two orders there).
        # A different location = a new stop.
        if not stops or stops[-1] != loc:
            if loc in stops:                             # new stop, but visited before: a revisit
                out.append(Violation(route_id, "repeat_stop", f"location {loc} visited twice"))
            stops.append(loc)
    # A route must deliver something (unless an unknown order already explains it).
    if not orders and not broken:
        out.append(Violation(route_id, "empty_route", "route delivers no orders"))

    # --- The vehicle name must match one in params --------------------------
    name = rows["vehicle"].iloc[0]                       # the route's vehicle, e.g. "Van"
    # next(...) takes the first match, or None if there is none.
    vehicle = next((vt for vt in params.vehicle_types if vt.name == name), None)
    if vehicle is None:
        out.append(Violation(route_id, "unknown_vehicle", f"vehicle {name!r}"))
    return out, stops, orders, vehicle, broken


def _grid_index(depart: float, params: Params, metric_tol: float):
    """Which dock slot a departure is: k if depart = open + k * load, else None.

    Inputs: departure (minutes after midnight), params (dock values), metric_tol (min).
    Output: whole number k >= 0 (0 = first wave), or None if the time is off the
        grid or before the dock opens.
    """
    k = round((float(depart) - params.dock_open_min) / params.dock_load_min_per_vehicle)
    on_grid = abs(float(depart) - (params.dock_open_min + k * params.dock_load_min_per_vehicle)) <= metric_tol
    return int(k) if (k >= 0 and on_grid) else None


def _check_dock_route(route_id, rows, params, metric_tol):
    """Route-level dock rules: missing_departure, dock_slot (grid), wave_mismatch.

    Inputs: route id, this route's rows, params, metric_tol.
    Output: Violations. A route without a departure or wave gets one
        missing_departure and nothing else; an off-grid departure gets
        dock_slot and no wave_mismatch (there is no wave to compare with).
    """
    first = rows.iloc[0]                                  # claims repeat on every row; read the first
    depart = first["depart_min"] if "depart_min" in rows.columns else float("nan")
    wave = first["wave"] if "wave" in rows.columns else float("nan")
    absent = [name for name, v in (("depart_min", depart), ("wave", wave)) if pd.isna(v)]
    if absent:
        return [Violation(route_id, "missing_departure", f"route has no {' and no '.join(absent)}")]
    k = _grid_index(depart, params, metric_tol)
    if k is None:
        return [Violation(route_id, "dock_slot",
                          f"departure {float(depart):.1f} is not dock_open_min + k * dock_load_min_per_vehicle "
                          f"({params.dock_open_min:.0f} + k * {params.dock_load_min_per_vehicle:.0f})")]
    if abs(float(wave) - (k + 1)) > metric_tol:           # wave w leaves at open + (w - 1) * load
        return [Violation(route_id, "wave_mismatch",
                          f"wave {float(wave):g} but departure {float(depart):.1f} is wave {k + 1}")]
    return []


def _check_dock_capacity(df, params, metric_tol):
    """Plan-level dock rule: at most dock_bays routes per departure time.

    Inputs: whole plan table, params, metric_tol.
    Output: Violations with route_id None, code dock_slot, one per overfull slot.
        Only on-grid departures are counted (off-grid ones are reported per route).
    """
    if "depart_min" not in df.columns:
        return []                                         # nothing to count; every route is already missing_departure
    per_slot: dict[int, int] = {}
    for _, rows in df.groupby("route_id", sort=True):
        depart = rows["depart_min"].iloc[0]
        if pd.isna(depart):
            continue
        k = _grid_index(depart, params, metric_tol)
        if k is not None:
            per_slot[k] = per_slot.get(k, 0) + 1          # one more route leaves in slot k
    return [Violation(None, "dock_slot",
                      f"{n} routes leave at {params.dock_open_min + k * params.dock_load_min_per_vehicle:.1f}, "
                      f"the dock has {params.dock_bays:g} bays")
            for k, n in sorted(per_slot.items()) if n > params.dock_bays]


def _check_numbers(route_id, rows, stops, orders, vehicle, instance, params, metric_tol,
                   enforce_eligibility=False, check_dock=False):
    """Recompute the route from raw data; check the 4 limits and reported metrics.

    Inputs: route id, its rows, stops and orders (from _check_shape), vehicle,
        instance, params, metric_tol, enforce_eligibility and check_dock
        (see validate_plan).
    Output: Violations for limits exceeded ("volume", "drive", "duty", "span";
        the span limit is called "window" when check_dock is on and the route
        has a departure), dock rules ("missing_departure", "dock_slot",
        "wave_mismatch"),
        for restricted orders on the wrong vehicle ("eligibility"), for a Van
        route whose unload disagrees with the data file ("unload_vs_data"), and
        for reported numbers that differ ("metric_mismatch").
    Unload, by vehicle:
        The data file's UnloadTime_min is computed at the VAN rate. So the
        "unload_vs_data" cross-check is applied to Van routes only; on a truck
        route it would always fail. A truck's unload is still recomputed here,
        independently, from raw volume, the truck's own rate and the per-order
        floor, and compared with the plan's claim in "metric_mismatch". Limit:
        the truck rate comes from params, so this catches a wrong CLAIM, not a
        wrong rate in the parameters file.
    """
    # --- Rebuild every number from raw data (never trust the plan's claims) -
    d = instance.dist_mi                                 # raw distance matrix (miles)
    # The full drive: depot -> each stop in order -> depot.
    path = [instance.depot_index, *stops, instance.depot_index]
    # zip(path, path[1:]) pairs each location with the next one = every leg.
    miles = sum(d[a, b] for a, b in zip(path, path[1:]))
    # Same, but only between stops: no depot legs (this feeds SPAN).
    inter = sum(d[a, b] for a, b in zip(stops, stops[1:]))
    vols = instance.orders.loc[orders, "Volume_ft3"]     # raw volume of each order on this route
    # Unload is paid PER ORDER: apply the 30-min floor to each, then add them up.
    unload = sum(max(vehicle.min_unload_min, vehicle.unload_min_per_ft3 * v) for v in vols)
    # Cross-check with the unload times printed in the data file itself: if the
    # rate or the floor were read wrongly, our formula would drift away from them.
    file_unload = float(instance.orders.loc[orders, "UnloadTime_min"].sum())
    rate = params.drive_min_per_mile                     # minutes of driving per mile
    calc = {                                             # what the route really costs
        "miles_total": float(miles),
        "miles_interstop": float(inter),
        "drive_min": float(miles) * rate,                # all driving, depot legs included
        "unload_min": float(unload),
        "duty_min": float(miles) * rate + float(unload), # driving + unloading
        "span_min": float(inter) * rate + float(unload), # no depot legs: the delivery window
        "volume_ft3": float(vols.sum()),
    }
    out = []

    # --- Span limit: the window length, or less if the vehicle leaves late -----
    span_limit = params.window_end_min - params.window_start_min    # e.g. 1080 - 480 = 600
    span_note = ""                                                  # extra words for the violation text
    span_code = "span"                                              # label of this limit
    service_start = params.window_start_min                         # no departure: service starts when the window opens
    # Optional column: when the route leaves the depot (same value on every row). Not in REQUIRED_COLS.
    depart = rows["depart_min"].iloc[0] if "depart_min" in rows.columns else float("nan")
    if not pd.isna(depart) and len(stops) > 0:
        # First leg only (depot -> first stop), straight from the raw matrix.
        first_leg = d[instance.depot_index, stops[0]] * rate
        # Service cannot start before the window opens or before the vehicle arrives.
        service_start = max(params.window_start_min, float(depart) + first_leg)
        span_limit = params.window_end_min - service_start         # what is left of the window
        span_note = f"; leaves at {float(depart):.1f}, service starts at {service_start:.1f}"
        if check_dock:
            span_code = "window"       # with a dock schedule this limit is "service must end by window close"

    # --- The four limits (label, number to test, its limit) ------------------
    limits = [("volume", "volume_ft3", vehicle.capacity_ft3),
              ("drive", "drive_min", params.max_drive_min),
              ("duty", "duty_min", params.max_duty_min),
              (span_code, "span_min", span_limit)]
    for code, key, limit in limits:
        if calc[key] > limit:                            # over the limit by any amount = violation
            note = span_note if code == span_code else ""
            out.append(Violation(route_id, code,
                                 f"{key} {calc[key]:.2f} > {limit:.2f} (over by {calc[key] - limit:.2f}){note}"))

    # Dock rules: missing_departure, dock_slot (grid), wave_mismatch. ("window" is the span limit above.)
    if check_dock:
        out += _check_dock_route(route_id, rows, params, metric_tol)

    # A claimed service start is never trusted: compare it with the one recomputed above.
    if "service_start_min" in rows.columns and not pd.isna(rows["service_start_min"].iloc[0]):
        claimed_start = float(rows["service_start_min"].iloc[0])
        if abs(claimed_start - service_start) > metric_tol:
            out.append(Violation(route_id, "metric_mismatch",
                                 f"service_start_min: reported {claimed_start}, recomputed {service_start:.6f}"))

    # Restricted orders need a Straight Truck. The flag comes from the instance, not the plan file.
    if enforce_eligibility and vehicle.name != STRAIGHT_TRUCK_NAME:
        restricted = [o for o in orders if instance.orders.loc[o, "RequiresStraightTruck"] == 1]
        if restricted:
            out.append(Violation(route_id, "eligibility",
                                 f"orders {restricted} need a {STRAIGHT_TRUCK_NAME}, route uses {vehicle.name}"))

    # The data file's unload times are Van-rate, so this cross-check only makes sense for Van routes.
    if vehicle.name == VAN_NAME and abs(float(unload) - file_unload) > UNLOAD_TOL_PER_ORDER * len(orders):
        out.append(Violation(route_id, "unload_vs_data",
                             f"unload formula gives {float(unload):.2f}, data file UnloadTime_min sums to {file_unload:.2f}"))

    # --- Do the plan's claimed numbers match the real ones? ------------------
    claimed = rows.iloc[0]                               # claims repeat on every row; read the first
    for key, value in calc.items():
        reported = claimed[key]
        # Missing, or off by more than float rounding noise (metric_tol) = a wrong claim.
        if pd.isna(reported) or abs(float(reported) - value) > metric_tol:
            out.append(Violation(route_id, "metric_mismatch",
                                 f"{key}: reported {reported}, recomputed {value:.6f}"))
    return out
