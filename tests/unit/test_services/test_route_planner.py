"""Tests for the viewing route planner."""

import random
from itertools import permutations
from unittest.mock import AsyncMock, patch

import pytest

from app.services import route_planner
from app.services.route_planner import (
    EXACT_LIMIT,
    Route,
    Stop,
    best_order,
    directions_url,
    estimated_matrices,
    plan_route,
)


def random_matrix(n, seed):
    rng = random.Random(seed)
    return [[0 if i == j else rng.uniform(60, 3600) for j in range(n)] for i in range(n)]


def path_cost(order, matrix, round_trip=False):
    cost = sum(matrix[a][b] for a, b in zip(order, order[1:]))
    return cost + (matrix[order[-1]][order[0]] if round_trip else 0)


def brute_force(matrix, fixed_start, round_trip):
    n = len(matrix)
    orders = (
        ([0, *rest] for rest in permutations(range(1, n)))
        if fixed_start
        else (list(p) for p in permutations(range(n)))
    )
    return min(path_cost(o, matrix, round_trip) for o in orders)


class TestBestOrder:
    @pytest.mark.parametrize("n", [0, 1, 2])
    def test_trivial(self, n):
        assert best_order(random_matrix(n, 1), fixed_start=False) == list(range(n))

    @pytest.mark.parametrize("seed", range(5))
    @pytest.mark.parametrize(
        "fixed_start, round_trip", [(False, False), (True, False), (True, True)]
    )
    def test_matches_brute_force(self, seed, fixed_start, round_trip):
        matrix = random_matrix(7, seed)
        order = best_order(matrix, fixed_start=fixed_start, round_trip=round_trip)
        assert sorted(order) == list(range(7))
        if fixed_start:
            assert order[0] == 0
        assert path_cost(order, matrix, round_trip) == pytest.approx(
            brute_force(matrix, fixed_start, round_trip)
        )

    def test_points_along_a_road_are_visited_in_line(self):
        positions = [5, 1, 4, 2, 3, 0]
        matrix = [[abs(a - b) for b in positions] for a in positions]
        order = best_order(matrix, fixed_start=False)
        assert [positions[i] for i in order] in ([0, 1, 2, 3, 4, 5], [5, 4, 3, 2, 1, 0])

    @pytest.mark.parametrize("fixed_start", [False, True])
    def test_many_points_visits_each_once_and_beats_nearest_neighbour(self, fixed_start):
        n = EXACT_LIMIT + 10
        rng = random.Random(3)
        points = [(rng.random(), rng.random()) for _ in range(n)]
        matrix = [[((a - c) ** 2 + (b - d) ** 2) ** 0.5 for c, d in points] for a, b in points]
        order = best_order(matrix, fixed_start=fixed_start)
        assert sorted(order) == list(range(n))
        greedy = route_planner._nearest_neighbour(matrix)
        assert path_cost(order, matrix) <= path_cost(greedy, matrix)


HOMES = [
    {"id": 1, "address": "1 Far St, Orlando, FL", "latitude": 28.9, "longitude": -81.3},
    {"id": 2, "address": "2 Near St, Orlando, FL", "latitude": 28.51, "longitude": -81.3},
    {"id": 3, "address": "3 Mid St, Orlando, FL", "latitude": 28.7, "longitude": -81.3},
]
HOTEL = {"id": 9, "name": "Hotel", "address": "9 Inn Rd", "latitude": 28.5, "longitude": -81.3}


class TestPlanRoute:
    @pytest.mark.asyncio
    async def test_nothing_to_visit(self):
        assert (await plan_route([])).stops == []

    @pytest.mark.asyncio
    async def test_estimates_without_osrm(self):
        route = await plan_route(HOMES, HOTEL)
        assert route.estimated
        assert [s.home["id"] for s in route.stops] == [2, 3, 1]
        assert all(s.minutes > 0 and s.miles > 0 for s in route.stops)
        assert route.return_minutes is None
        assert route.total_minutes == pytest.approx(sum(s.minutes for s in route.stops))

    @pytest.mark.asyncio
    async def test_no_start_means_no_drive_to_the_first_home(self):
        route = await plan_route(HOMES)
        assert [s.home["id"] for s in route.stops] in ([1, 3, 2], [2, 3, 1])
        assert route.stops[0].minutes is None
        assert route.stops[1].minutes > 0

    @pytest.mark.asyncio
    async def test_round_trip_counts_the_drive_back(self):
        one_way = await plan_route(HOMES, HOTEL)
        route = await plan_route(HOMES, HOTEL, round_trip=True)
        assert route.return_minutes > 0
        assert route.total_minutes > one_way.total_minutes
        assert not (await plan_route(HOMES, None, round_trip=True)).round_trip

    @pytest.mark.asyncio
    async def test_uses_osrm_drive_times(self):
        # By road, home 1 is right next to the hotel and home 2 is far from everything
        seconds = [[0, 60, 9000, 600], [60, 0, 9000, 600], [9000] * 4, [600, 600, 9000, 0]]
        meters = [[s * 10 for s in row] for row in seconds]
        meters[3][2] = None  # no road found: keep the estimate for this pair
        with (
            patch.object(route_planner.settings, "osrm_url", "http://osrm:5000"),
            patch.object(route_planner.OsrmAPI, "table", AsyncMock(return_value=(seconds, meters))),
        ):
            route = await plan_route(HOMES, HOTEL)
        assert not route.estimated
        assert [s.home["id"] for s in route.stops] == [1, 3, 2]
        assert route.stops[0].minutes == 1
        assert route.stops[2].minutes == pytest.approx(
            estimated_matrices([(28.7, -81.3), (28.51, -81.3)])[0][0][1] / 60
        )

    @pytest.mark.asyncio
    async def test_osrm_failure_falls_back_to_estimates(self):
        with (
            patch.object(route_planner.settings, "osrm_url", "http://osrm:5000"),
            patch.object(route_planner.OsrmAPI, "table", AsyncMock(side_effect=RuntimeError)),
        ):
            route = await plan_route(HOMES, HOTEL)
        assert route.estimated
        assert [s.home["id"] for s in route.stops] == [2, 3, 1]


class TestAppleMapsLinks:
    def test_directions_to_one_address(self):
        assert directions_url("12 Oak Ave #3, Orlando, FL") == (
            "https://maps.apple.com/directions"
            "?destination=12%20Oak%20Ave%20%233%2C%20Orlando%2C%20FL&mode=driving"
        )

    def test_whole_route(self):
        route = Route(stops=[Stop(home=h) for h in HOMES], start=HOTEL, round_trip=True)
        (link,) = route.maps_links
        assert link["url"] == (
            "https://maps.apple.com/directions?source=9%20Inn%20Rd&destination=9%20Inn%20Rd"
            "&waypoint=1%20Far%20St%2C%20Orlando%2C%20FL&waypoint=2%20Near%20St%2C%20Orlando%2C%20FL"
            "&waypoint=3%20Mid%20St%2C%20Orlando%2C%20FL&mode=driving"
        )

    def test_without_a_start_directions_begin_where_you_are(self):
        (link,) = Route(stops=[Stop(home=h) for h in HOMES]).maps_links
        assert "source=" not in link["url"]
        assert "destination=3%20Mid%20St" in link["url"]

    def test_long_routes_are_split(self):
        homes = [{"address": f"{i} Elm St"} for i in range(1, 31)]
        links = Route(stops=[Stop(home=h) for h in homes], start=HOTEL).maps_links
        assert [(link["first"], link["last"]) for link in links] == [(1, 14), (15, 28), (29, 30)]
        assert "source=9%20Inn%20Rd" in links[0]["url"]
        assert "source=" not in links[1]["url"]
        assert links[1]["url"].count("waypoint=") == 13
        assert "destination=28%20Elm%20St" in links[1]["url"]
