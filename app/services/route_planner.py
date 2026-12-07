"""Plan a day of viewings: the quickest order to drive between a set of homes.

This is the travelling salesman problem. Up to EXACT_LIMIT homes get the provably shortest
order (Held-Karp); beyond that an exact answer takes too long, so a nearest-neighbour route
is improved until no single move or reversal shortens it, which lands within a few percent.

Drive times come from the self-hosted OSRM server. Without one (or when it fails) they are
estimated from straight-line distance, which still orders the homes sensibly.
"""

import logging
from dataclasses import dataclass, field
from itertools import combinations
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote, urlencode

from app.core.config import settings
from app.integrations.osrm_api import METERS_PER_MILE, OsrmAPI
from app.utils.distance_calculator import haversine_distance

logger = logging.getLogger(__name__)

Matrix = List[List[float]]
Point = Tuple[float, float]  # (lat, lon)

# Homes routed exactly; one more roughly triples the work
EXACT_LIMIT = 12
# Most homes on one route. Past this the improvement passes get slow, and OSRM's table
# service stops at 100 coordinates
MAX_STOPS = 50

# Straight-line estimates: roads run about 30% longer than the crow flies, at 35 mph or so
DETOUR_FACTOR = 1.3
ESTIMATE_METERS_PER_SECOND = 35 * METERS_PER_MILE / 3600

APPLE_MAPS_DIRECTIONS = "https://maps.apple.com/directions"
# Apple Maps routes through at most 15 stops, so longer routes are split into several links
APPLE_MAPS_STOPS = 14


# Ordering


def best_order(durations: Matrix, *, fixed_start: bool, round_trip: bool = False) -> List[int]:
    """
    The order to visit every point in, as indexes into `durations` (seconds from row to
    column; it need not be symmetric).

    With `fixed_start` the route begins at point 0, and with `round_trip` it is chosen to
    be shortest including the drive back there. Otherwise it may begin and end anywhere.
    """
    n = len(durations)
    if n <= 2:
        return list(range(n))
    if not fixed_start:
        # A free point 0 that costs nothing to leave or return to: the best loop through
        # it is the best path through the rest, starting and ending wherever is shortest
        loop = [[0.0] * (n + 1)] + [[0.0, *row] for row in durations]
        return [i - 1 for i in _best_loop(loop)[1:]]
    if round_trip:
        return _best_loop(durations)
    # Returning to the start costs nothing: the best loop is the best one-way route
    return _best_loop([[0.0, *row[1:]] for row in durations])


def _best_loop(cost: Matrix) -> List[int]:
    """The shortest loop from point 0 through every other point, without the return to 0."""
    if len(cost) - 1 <= EXACT_LIMIT:
        return _held_karp(cost)
    return _improve(_nearest_neighbour(cost), cost)


def _held_karp(cost: Matrix) -> List[int]:
    """Exact shortest loop from 0 by dynamic programming over subsets of visited points."""
    n = len(cost)
    if n == 1:
        return [0]
    # best[(visited, last)] = (cost of the best path 0 -> ...visited... -> last, previous)
    # `visited` is a bitmask over points 1..n-1
    best: Dict[Tuple[int, int], Tuple[float, int]] = {
        (1 << (k - 1), k): (cost[0][k], 0) for k in range(1, n)
    }
    for size in range(2, n):
        for subset in combinations(range(1, n), size):
            visited = sum(1 << (k - 1) for k in subset)
            for last in subset:
                before = visited & ~(1 << (last - 1))
                best[(visited, last)] = min(
                    (best[(before, prev)][0] + cost[prev][last], prev)
                    for prev in subset
                    if prev != last
                )

    everything = (1 << (n - 1)) - 1
    last = min(range(1, n), key=lambda k: best[(everything, k)][0] + cost[k][0])
    order, visited = [], everything
    while last:
        order.append(last)
        visited, last = visited & ~(1 << (last - 1)), best[(visited, last)][1]
    return [0, *reversed(order)]


def _nearest_neighbour(cost: Matrix) -> List[int]:
    order, left = [0], set(range(1, len(cost)))
    while left:
        nearest = min(left, key=lambda k: cost[order[-1]][k])
        order.append(nearest)
        left.remove(nearest)
    return order


def _loop_cost(order: Sequence[int], cost: Matrix) -> float:
    return sum(cost[a][b] for a, b in zip(order, [*order[1:], order[0]]))


def _improve(order: List[int], cost: Matrix) -> List[int]:
    """Keep reversing stretches and moving single points while either shortens the loop."""
    best, best_cost = order, _loop_cost(order, cost)
    improved = True
    while improved:
        improved = False
        for i in range(1, len(best)):
            for j in range(1, len(best)):
                if i == j:
                    continue
                if i < j:  # reverse best[i..j]
                    candidate = best[:i] + best[i : j + 1][::-1] + best[j + 1 :]
                    candidate_cost = _loop_cost(candidate, cost)
                    if candidate_cost < best_cost - 1e-9:
                        best, best_cost, improved = candidate, candidate_cost, True
                # move the point at i to position j
                candidate = best[:i] + best[i + 1 :]
                candidate.insert(j, best[i])
                candidate_cost = _loop_cost(candidate, cost)
                if candidate_cost < best_cost - 1e-9:
                    best, best_cost, improved = candidate, candidate_cost, True
    return best


# Drive times


def estimated_matrices(points: Sequence[Point]) -> Tuple[Matrix, Matrix]:
    """(seconds, meters) between every pair of points, guessed from straight-line distance."""
    meters = [
        [haversine_distance(*a, *b) * DETOUR_FACTOR if a != b else 0.0 for b in points]
        for a in points
    ]
    seconds = [[m / ESTIMATE_METERS_PER_SECOND for m in row] for row in meters]
    return seconds, meters


async def drive_matrices(points: Sequence[Point]) -> Tuple[Matrix, Matrix, bool]:
    """
    (seconds, meters, estimated) between every pair of points. `estimated` is True when
    OSRM isn't set up or didn't answer and every figure is a straight-line guess. A pair
    OSRM can't route between gets a guess on its own.
    """
    seconds, meters = estimated_matrices(points)
    if not settings.osrm_url or len(points) < 2:
        return seconds, meters, True

    client = OsrmAPI(settings.osrm_url)
    try:
        osrm_seconds, osrm_meters = await client.table(points)
    except Exception as e:  # pylint: disable=broad-except
        logger.warning("Route planner: OSRM failed, estimating drive times instead: %s", e)
        return seconds, meters, True
    finally:
        await client.close()

    for i in range(len(points)):
        for j in range(len(points)):
            if osrm_seconds[i][j] is not None and osrm_meters[i][j] is not None:
                seconds[i][j], meters[i][j] = osrm_seconds[i][j], osrm_meters[i][j]
    return seconds, meters, False


# The planned route


@dataclass
class Stop:
    """One home on the route, with the drive that gets you there."""

    home: Dict[str, Any]  # the property row
    # None for the first home when the route has no set start
    minutes: Optional[float] = None
    miles: Optional[float] = None

    @property
    def directions_url(self) -> str:
        return directions_url(self.home["address"])


@dataclass
class Route:
    stops: List[Stop] = field(default_factory=list)
    start: Optional[Dict[str, Any]] = None  # the location row driven from
    round_trip: bool = False
    # The drive home after the last stop, on a round trip
    return_minutes: Optional[float] = None
    return_miles: Optional[float] = None
    estimated: bool = False

    @property
    def total_minutes(self) -> float:
        return sum(s.minutes or 0 for s in self.stops) + (self.return_minutes or 0)

    @property
    def total_miles(self) -> float:
        return sum(s.miles or 0 for s in self.stops) + (self.return_miles or 0)

    @property
    def maps_links(self) -> List[Dict[str, Any]]:
        """Apple Maps links covering the whole route in order, a few stops per link."""
        addresses = [s.home["address"] for s in self.stops]
        chunks = [
            addresses[i : i + APPLE_MAPS_STOPS] for i in range(0, len(addresses), APPLE_MAPS_STOPS)
        ]
        links = []
        for number, chunk in enumerate(chunks):
            first = number * APPLE_MAPS_STOPS + 1
            source = self.start["address"] if self.start and number == 0 else None
            if self.round_trip and self.start and number == len(chunks) - 1:
                chunk = [*chunk, self.start["address"]]
            links.append(
                {
                    "first": first,
                    "last": min(first + APPLE_MAPS_STOPS - 1, len(addresses)),
                    "url": directions_url(chunk[-1], via=chunk[:-1], source=source),
                }
            )
        return links


def directions_url(destination: str, via: Sequence[str] = (), source: Optional[str] = None) -> str:
    """
    Apple Maps driving directions to an address, through `via` on the way. Without a
    `source` they start from wherever you are. Opens the Maps app on an iPhone or Mac.
    """
    params = [("source", source)] if source else []
    params += [("destination", destination), *(("waypoint", stop) for stop in via)]
    return f"{APPLE_MAPS_DIRECTIONS}?{urlencode([*params, ('mode', 'driving')], quote_via=quote)}"


async def plan_route(
    properties: Sequence[Dict[str, Any]],
    start: Optional[Dict[str, Any]] = None,
    round_trip: bool = False,
) -> Route:
    """
    The quickest order to visit `properties` (each with latitude and longitude), from the
    `start` location row if there is one, and back to it on a `round_trip`.
    """
    round_trip = round_trip and start is not None
    route = Route(start=start, round_trip=round_trip)
    if not properties:
        return route

    places = [*([start] if start else []), *properties]
    points = [(p["latitude"], p["longitude"]) for p in places]
    seconds, meters, route.estimated = await drive_matrices(points)
    order = best_order(seconds, fixed_start=start is not None, round_trip=round_trip)

    previous = None
    for index in order:
        if start is None or index != 0:
            stop = Stop(home=places[index])
            if previous is not None:
                stop.minutes = seconds[previous][index] / 60
                stop.miles = meters[previous][index] / METERS_PER_MILE
            route.stops.append(stop)
        previous = index
    if round_trip:
        route.return_minutes = seconds[order[-1]][0] / 60
        route.return_miles = meters[order[-1]][0] / METERS_PER_MILE
    return route
