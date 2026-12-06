"""The hand-built reference M2 plan (2,149 miles): the start plan of the Final choice.

No solver and no sequencing code is used. The stop lists are written out by hand; each route takes the restricted
orders (Straight Truck) or the unrestricted orders (Van) at its stops from the data.
Units: miles, minutes, ft3.
"""
from dispatch.ingest.data import Instance

TRUCK = "Straight Truck"

# (vehicle, stops in visit order, dock wave). Far routes leave in early waves; each wave holds at most dock_bays routes.
REFERENCE_ROUTES = [
    ("Van", [15, 30, 29, 27, 28], 1),
    ("Van", [31, 32, 33, 34], 1),
    ("Van", [14], 2),
    ("Van", [13, 24, 18, 19], 2),
    ("Van", [7, 25, 26, 17, 16, 22, 21, 23], 3),
    (TRUCK, [24, 20], 3),
    ("Van", [3, 12, 11, 9, 8, 2, 1], 4),
    (TRUCK, [4, 5, 6, 7, 10, 12], 4),
]


def reference_specs(inst: Instance, routes=None) -> list:
    """Route specs (vehicle, stops, orders, depart_min, wave) for make_solution.

    Inputs: instance; routes = list of (vehicle, stops, wave), default REFERENCE_ROUTES.
    Output: specs. Orders: the restricted ones at the stops for a truck, the rest for a van.
        depart_min = dock_open_min + (wave - 1) * dock_load_min_per_vehicle, both from the params (minutes).
    """
    p = inst.params
    specs = []
    for vehicle, stops, wave in (routes or REFERENCE_ROUTES):
        want = 1 if vehicle == TRUCK else 0
        orders = [o for s in stops for o in inst.orders_at[s]
                  if inst.orders.loc[o, "RequiresStraightTruck"] == want]
        depart = p.dock_open_min + (wave - 1) * p.dock_load_min_per_vehicle
        specs.append((vehicle, stops, orders, depart, wave))
    return specs
