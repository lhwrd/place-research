"""Tests for the server-rendered web UI."""

from unittest.mock import AsyncMock, Mock

import pytest

from app.db import PropertyStatus
from app.main import app
from app.services.property_service import (
    AMENITY_TYPES,
    PREFERRED_PLACES,
    PropertyService,
    get_property_service,
)
from app.web.routes import duration

WALK_SCORES = {"walk_score": 72, "bike_score": 55}
ENRICHMENT = {
    "distance_provider": {
        "distances": [
            {"location_name": "Mom", "status": "OK", "duration_minutes": 18, "distance_miles": 9.2}
        ]
    },
    "places_nearby_provider": {
        "places_nearby": [
            {
                "name": "King Soopers",
                "type": "Grocery store",
                "drive_minutes": 75,
                "drive_miles": 41.26,
            },
            {"name": "Mystery Spot"},
        ]
    },  # fmt: skip
    "census_provider": {
        "acs_year": 2024,
        "city": {"name": "Denver", "population": 715000},
        "tract": {"age_groups": {"Under 18": 21.5}},
    },
}


@pytest.fixture
def service(db):
    service = PropertyService(db=db, geocoder=Mock(), orchestrator=Mock())
    service.enrich = AsyncMock()
    return service


@pytest.fixture(autouse=True)
def walk_scores(monkeypatch):
    """Walk Score is asked on every property page view; answer for it here."""
    from app.web import routes

    lookup = AsyncMock(return_value=dict(WALK_SCORES))
    monkeypatch.setattr(routes, "live_walk_scores", lookup)
    return lookup


@pytest.fixture
def web(client, service):
    app.dependency_overrides[get_property_service] = lambda: service
    return client


@pytest.fixture
def enriched(db):
    return db.create_property(
        {
            "address": "42 Elm St, Denver, CO",
            "price": 615000,
            "beds": 3,
            "baths": 2.5,
            "status": PropertyStatus.ENRICHED,
            "latitude": 39.7,
            "longitude": -104.9,
            "enrichment": ENRICHMENT,
        }
    )


class TestPropertyList:
    def test_empty(self, web):
        response = web.get("/")

        assert response.status_code == 200
        assert "Nothing here yet" in response.text

    def test_lists_properties(self, web, enriched):
        html = web.get("/").text

        assert "42 Elm St, Denver, CO" in html
        assert "$615,000" in html
        assert "3 bd" in html and "2.5 ba" in html
        assert "Walk" not in html  # scores can't be stored, and the list doesn't fetch them
        assert f'href="/properties/{enriched}"' in html

    def test_sort(self, web, db):
        db.create_property({"address": "Cheap", "price": 100})
        db.create_property({"address": "Pricey", "price": 900})

        html = web.get("/?sort=price_desc").text

        assert html.index("Pricey") < html.index("Cheap")
        assert web.get("/?sort=bogus").status_code == 200

    def test_add_address_queues_enrichment(self, web, db, service):
        response = web.post("/properties", data={"query": "1 Main St, Boulder, CO"})

        assert response.status_code == 200  # followed the redirect to the detail page
        assert "1 Main St, Boulder, CO" in response.text
        [prop] = db.list_properties()
        service.enrich.assert_awaited_once_with(prop["id"], use_cached=True)

    def test_add_existing_address_does_not_re_enrich(self, web, db, service, enriched):
        response = web.post(
            "/properties", data={"query": "42 elm st, denver, co"}, follow_redirects=False
        )

        assert response.headers["location"] == f"/properties/{enriched}"
        service.enrich.assert_not_called()


class TestPropertyDetail:
    def test_shows_enrichment(self, web, enriched, walk_scores):
        html = web.get(f"/properties/{enriched}").text

        assert "Walk score" in html and ">72<" in html
        # The Walk Score credit sits under the section that holds the scores
        neighborhood = html.split('id="neighborhood"')[1].split("</section>")[0]
        assert "<h2>Neighborhood</h2>" in neighborhood and "Walk Score<sup>" in neighborhood
        walk_scores.assert_awaited_once_with(39.7, -104.9, "42 Elm St, Denver, CO")
        assert "Mom" in html and "18m" in html
        assert "Denver" in html and "715,000" in html
        assert "Under 18" in html
        assert "King Soopers" in html and "1h 15m" in html and "41.3 mi" in html
        assert "Mystery Spot" in html and "unavailable" in html
        assert "query=39.7,-104.9" in html

    def test_renting_section_uses_the_listing_rent(self, web, db, enriched):
        db.update_property(
            enriched,
            {
                "price": 2600,
                "beds": 2,
                "enrichment": {
                    **ENRICHMENT,
                    "census_provider": {
                        "acs_year": 2024,
                        "tract": {"median_gross_rent_by_bedrooms": {"2": 1789}},
                    },
                    "electric_utility_provider": {
                        "utilities": [{"name": "ORLANDO UTILITIES COMM", "type": "municipal"}]
                    },
                },
            },
        )

        html = web.get(f"/properties/{enriched}").text

        assert "<h2>Renting</h2>" in html
        assert "$2,600 asking · 45% above the tract&#39;s 2-bedroom median of $1,789" in html
        assert "Orlando Utilities Comm (municipal)" in html

    def test_no_renting_section_without_its_data(self, web, enriched):
        assert "<h2>Renting</h2>" not in web.get(f"/properties/{enriched}").text

    def test_unknown_property(self, web):
        assert web.get("/properties/999").status_code == 404

    def test_status(self, web, enriched):
        assert web.get(f"/properties/{enriched}/status").json() == {
            "status": "enriched",
            "filling": False,
        }

    def test_pending_property_polls(self, web, db):
        property_id = db.create_property({"address": "1 Main"})

        html = web.get(f"/properties/{property_id}").text

        assert f"/properties/{property_id}/status" in html

    def test_error_is_shown(self, web, db):
        property_id = db.create_property(
            {"address": "1 Main", "status": PropertyStatus.ERROR, "error": "Geocoding failed"}
        )

        assert "Geocoding failed" in web.get(f"/properties/{property_id}").text

    def test_save_notes(self, web, db, enriched):
        response = web.post(
            f"/properties/{enriched}/notes",
            data={"notes": " Big yard ", "rating": "4", "visited": "on"},
            follow_redirects=False,
        )

        assert response.status_code == 303
        prop = db.get_property(enriched)
        assert (prop["notes"], prop["rating"], prop["visited"]) == ("Big yard", 4, True)

        web.post(f"/properties/{enriched}/notes", data={"notes": "", "rating": "9"})
        prop = db.get_property(enriched)
        assert (prop["rating"], prop["visited"]) == (None, False)

    def test_save_facts(self, web, db, enriched):
        web.post(
            f"/properties/{enriched}/facts",
            data={"address": "42 Elm Street", "price": "$599,000", "beds": "4", "baths": "x",
                  "garage_spaces": "2"},
        )  # fmt: skip

        prop = db.get_property(enriched)
        assert prop["address"] == "42 Elm Street"
        assert (prop["price"], prop["beds"], prop["baths"]) == (599000, 4.0, None)
        assert prop["garage_spaces"] == 2
        assert "2-car garage" in web.get(f"/properties/{enriched}").text
        assert "2-car garage" in web.get("/").text

        web.post(
            f"/properties/{enriched}/facts", data={"address": "42 Elm Street", "garage_spaces": "0"}
        )
        assert db.get_property(enriched)["garage_spaces"] == 0
        assert "No garage" in web.get(f"/properties/{enriched}").text

    def test_walk_score_links_to_walkscore(self, web, enriched, walk_scores):
        html = web.get(f"/properties/{enriched}").text
        assert 'href="https://www.walkscore.com/how-it-works/"' in html

        for link, shown in [
            ("https://www.walkscore.com/score/42-elm-st", True),
            ("https://evil.example/walkscore", False),
        ]:
            walk_scores.return_value = {**WALK_SCORES, "link": link}
            assert (f'href="{link}"' in web.get(f"/properties/{enriched}").text) is shown

    def test_walk_scores_are_fetched_per_view_and_never_stored(
        self, web, db, enriched, walk_scores
    ):
        web.get(f"/properties/{enriched}")
        web.get(f"/properties/{enriched}")

        assert walk_scores.await_count == 2
        assert "walk_score" not in str(db.get_property(enriched)["enrichment"])

    def test_page_renders_without_walk_scores(self, web, db, enriched, walk_scores):
        walk_scores.return_value = {}

        html = web.get(f"/properties/{enriched}").text

        assert "Walk score" not in html and "walkscore.com" not in html
        assert "Mom" in html

    def test_no_lookup_before_the_property_is_located(self, web, db, walk_scores):
        property_id = db.create_property({"address": "1 New St"})

        assert web.get(f"/properties/{property_id}").status_code == 200
        walk_scores.assert_not_awaited()

    def test_reenrich_keeps_results_that_are_still_good(self, web, db, service, enriched):
        web.post(f"/properties/{enriched}/reenrich")

        assert db.get_property(enriched)["status"] == PropertyStatus.NEW
        service.enrich.assert_awaited_once_with(enriched, use_cached=True)

    def test_reenrich_while_filling_in_is_ignored(self, web, db, service, enriched):
        service._in_progress.add(enriched)
        service._filling[enriched] = ["flood_zone_provider"]

        web.post(f"/properties/{enriched}/reenrich")

        assert db.get_property(enriched)["status"] == PropertyStatus.ENRICHED
        service.enrich.assert_not_awaited()

    def test_filling_in_shows_what_is_still_coming(self, web, service, enriched):
        service._in_progress.add(enriched)
        service._filling[enriched] = ["flood_zone_provider", "listing_photo"]

        html = web.get(f"/properties/{enriched}").text

        assert "Still waiting on flood zone, listing photo." in html
        assert "var waitForFill = true" in html
        assert web.get(f"/properties/{enriched}/status").json()["filling"] is True

    def test_redo_all_runs_every_provider(self, web, service, enriched):
        web.post(f"/properties/{enriched}/reenrich", data={"everything": "1"})

        service.enrich.assert_awaited_once_with(enriched, use_cached=False)

    def test_new_address_forgets_the_old_location(self, web, db, enriched):
        db.update_property(enriched, {"enrichment_meta": {"walk_score_provider": {"ok": True}}})

        web.post(f"/properties/{enriched}/facts", data={"address": "9 Other Rd"})

        prop = db.get_property(enriched)
        assert (prop["latitude"], prop["longitude"]) == (None, None)
        assert prop["enrichment_meta"] == {}

    def test_same_address_keeps_the_location(self, web, db, enriched):
        before = db.get_property(enriched)

        web.post(f"/properties/{enriched}/facts", data={"address": before["address"]})

        assert db.get_property(enriched)["latitude"] == before["latitude"]

    def test_delete(self, web, db, enriched):
        response = web.post(f"/properties/{enriched}/delete", follow_redirects=False)

        assert response.headers["location"] == "/"
        assert db.get_property(enriched) is None


class TestReview:
    @pytest.fixture
    def three(self, db):
        return [
            db.create_property({"address": f"{n} Oak St", "status": PropertyStatus.ENRICHED})
            for n in (1, 2, 3)
        ]

    def test_list_filters_by_rating(self, web, db, three):
        db.update_property(three[0], {"rating": 5})

        to_review = web.get("/?show=unrated").text
        rated = web.get("/?show=rated").text

        assert "1 Oak St" not in to_review and "2 Oak St" in to_review
        assert f'href="/properties/{three[1]}?review=1"' in to_review
        assert "1 Oak St" in rated and "2 Oak St" not in rated
        assert "Review 2 unrated" in web.get("/").text
        assert web.get("/?show=bogus").status_code == 200

    def test_nothing_left_to_review(self, web, db, enriched):
        db.update_property(enriched, {"rating": 3})

        html = web.get("/?show=unrated").text

        assert "All caught up" in html
        assert 'href="/review"' not in html

    def test_start_opens_the_oldest_unrated(self, web, db, three):
        db.update_property(three[0], {"rating": 5})

        response = web.get("/review", follow_redirects=False)

        assert response.headers["location"] == f"/properties/{three[1]}?review=1"

    def test_start_with_nothing_to_review_goes_to_the_list(self, web):
        assert web.get("/review", follow_redirects=False).headers["location"] == "/?show=unrated"

    def test_review_page_offers_to_skip(self, web, three):
        html = web.get(f"/properties/{three[0]}?review=1").text

        assert "<strong>3</strong> left to rate" in html
        assert f'href="/properties/{three[1]}?review=1">Skip' in html
        assert "Save &amp; next" in html
        assert "review-bar" not in web.get(f"/properties/{three[0]}").text

    def test_rating_moves_on_to_the_next_unrated(self, web, db, three):
        response = web.post(
            f"/properties/{three[0]}/notes",
            data={"rating": "4", "notes": "Nice", "review": "1"},
            follow_redirects=False,
        )

        assert db.get_property(three[0])["rating"] == 4
        assert response.headers["location"] == f"/properties/{three[1]}?review=1"

    def test_skipped_properties_come_round_again(self, web, db, three):
        response = web.post(
            f"/properties/{three[2]}/notes",
            data={"rating": "2", "review": "1"},
            follow_redirects=False,
        )

        assert response.headers["location"] == f"/properties/{three[0]}?review=1"

    def test_rating_the_last_one_ends_the_review(self, web, db, enriched):
        response = web.post(
            f"/properties/{enriched}/notes",
            data={"rating": "5", "review": "1"},
            follow_redirects=False,
        )

        assert response.headers["location"] == "/?show=unrated"

    def test_saving_outside_a_review_stays_put(self, web, three):
        response = web.post(
            f"/properties/{three[0]}/notes", data={"rating": "4"}, follow_redirects=False
        )

        assert response.headers["location"] == f"/properties/{three[0]}#notes"

    def test_neighborhood_rating_stays_in_the_review(self, web, three):
        response = web.post(
            f"/properties/{three[0]}/neighborhood",
            data={"neighborhood_rating": "3", "review": "1"},
            follow_redirects=False,
        )

        assert response.headers["location"] == f"/properties/{three[0]}?review=1#street-view"


class TestStreetView:
    @pytest.fixture(autouse=True)
    def keys(self, monkeypatch):
        from app.web import routes

        monkeypatch.setattr(routes.settings, "google_maps_api_key", "server-key")
        monkeypatch.setattr(routes.settings, "google_maps_embed_key", "browser-key")

    def test_embed_faces_the_house(self, web, db, enriched):
        db.update_property(
            enriched,
            {"enrichment": {**ENRICHMENT, "street_view_provider": {
                "available": True, "pano_id": "PANO1", "heading": 212, "date": "2024-03"}}},
        )  # fmt: skip

        html = web.get(f"/properties/{enriched}").text

        assert "maps/embed/v1/streetview?key=browser-key" in html
        assert "pano=PANO1" in html and "heading=212" in html
        assert "server-key" not in html
        assert "Imagery from 2024-03" in html

    def test_falls_back_to_location_without_a_panorama(self, web, enriched):
        html = web.get(f"/properties/{enriched}").text

        assert "key=browser-key" in html
        assert "location=39.7%2C-104.9" in html

    def test_server_key_is_never_sent_to_the_browser(self, web, enriched, monkeypatch):
        from app.web import routes

        monkeypatch.setattr(routes.settings, "google_maps_embed_key", None)

        html = web.get(f"/properties/{enriched}").text

        assert "server-key" not in html
        assert "maps/embed" not in html
        assert "GOOGLE_MAPS_EMBED_KEY" in html

    def test_no_coverage(self, web, db, enriched):
        db.update_property(
            enriched,
            {"enrichment": {**ENRICHMENT, "street_view_provider": {"available": False}}},
        )

        html = web.get(f"/properties/{enriched}").text

        assert "maps/embed" not in html
        assert "no Street View imagery" in html

    def test_no_key(self, web, enriched, monkeypatch):
        from app.web import routes

        monkeypatch.setattr(routes.settings, "google_maps_embed_key", None)
        monkeypatch.setattr(routes.settings, "google_maps_api_key", None)

        html = web.get(f"/properties/{enriched}").text

        assert "maps/embed" not in html
        assert "GOOGLE_MAPS_EMBED_KEY" in html

    def test_neighborhood_rating(self, web, db, enriched):
        response = web.post(
            f"/properties/{enriched}/neighborhood",
            data={"neighborhood_rating": "4"},
            follow_redirects=False,
        )

        assert response.headers["location"] == f"/properties/{enriched}#street-view"
        assert db.get_property(enriched)["neighborhood_rating"] == 4
        assert (
            'id="nr4" name="neighborhood_rating" value="4" checked'
            in web.get(f"/properties/{enriched}").text
        )
        assert "Area 4/5" in web.get("/").text

        web.post(f"/properties/{enriched}/neighborhood", data={})
        assert db.get_property(enriched)["neighborhood_rating"] is None


class TestPhotos:
    def test_upload_view_delete(self, web, db, enriched):
        web.post(
            f"/properties/{enriched}/photos",
            files=[
                ("file", ("a.jpg", b"jpeg-1", "image/jpeg")),
                ("file", ("b.png", b"png-2", "image/png")),
            ],
        )
        first, second = db.photo_ids(enriched)

        photo = web.get(f"/photos/{first}")
        assert photo.content == b"jpeg-1"
        assert photo.headers["content-type"] == "image/jpeg"
        assert f'src="/photos/{first}"' in web.get("/").text  # cover photo

        web.post(f"/photos/{first}/delete")
        assert db.photo_ids(enriched) == [second]

    def test_rejects_non_images(self, web, enriched):
        response = web.post(
            f"/properties/{enriched}/photos", files=[("file", ("a.txt", b"hi", "text/plain"))]
        )
        assert response.status_code == 415

    def test_unknown_photo(self, web):
        assert web.get("/photos/999").status_code == 404


class TestLocations:
    def test_add_edit_delete(self, web, db):
        web.post(
            "/locations",
            data={"name": "Mom", "address": "2 Home St", "type": "Family", "priority": "5"},
        )
        [loc] = db.list_locations()
        assert (loc["name"], loc["type"], loc["priority"], loc["active"]) == (
            "Mom", "Family", 5, True,
        )  # fmt: skip
        assert "2 Home St" in web.get("/locations").text

        # Unchecked "active" checkbox is absent from the form
        web.post(
            f"/locations/{loc['id']}",
            data={"name": "Mom & Dad", "address": "2 Home St", "type": "bogus", "priority": ""},
        )
        [loc] = db.list_locations()
        assert (loc["name"], loc["type"], loc["priority"], loc["active"]) == (
            "Mom & Dad", None, 0, False,
        )  # fmt: skip

        web.post(f"/locations/{loc['id']}/delete")
        assert db.list_locations() == []


class TestSettings:
    def test_save(self, web, db):
        response = web.post(
            "/settings", data={"amenity_types": "park\ngym\n", "preferred_places": "Costco"}
        )

        assert "Saved." in response.text
        assert db.get_setting(AMENITY_TYPES) == "park\ngym"
        assert db.get_setting(PREFERRED_PLACES) == "Costco"
        assert "Costco" in response.text


class TestRoute:
    @pytest.fixture
    def homes(self, db):
        def add(address, lat, rating, **extra):
            return db.create_property(
                {
                    "address": address,
                    "status": PropertyStatus.ENRICHED,
                    "latitude": lat,
                    "longitude": None if lat is None else -81.3,
                    "rating": rating,
                    **extra,
                }
            )

        return {
            "far": add("1 Far St", 28.9, 5),
            "near": add("2 Near St", 28.51, 4),
            "mid": add("3 Mid St", 28.7, 4),
            "meh": add("4 Meh St", 28.6, 3),
            "seen": add("5 Seen St", 28.8, 5, visited=True),
            "lost": add("6 Lost St", None, 5),
            "unrated": add("7 New St", 28.6, None),
        }

    @pytest.fixture
    def hotel(self, db):
        return db.create_location(
            {
                "name": "Hotel",
                "address": "9 Inn Rd",
                "active": 1,
                "latitude": 28.5,
                "longitude": -81.3,
            }
        )

    @staticmethod
    def stops(html):
        import re

        return re.findall(r'class="address" href="/properties/(\d+)"', html)

    def test_routes_the_four_and_five_star_homes_not_yet_visited(self, web, homes, hotel):
        html = web.get(f"/route?start={hotel}").text
        assert self.stops(html) == [str(homes[k]) for k in ("near", "mid", "far")]
        assert "3 homes" in html
        assert "Whole route in Apple Maps" in html
        assert (
            "https://maps.apple.com/directions?destination=2%20Near%20St&amp;mode=driving" in html
        )
        assert "Not located yet" in html and "6 Lost St" in html
        assert "4 Meh St" not in html and "7 New St" not in html and "5 Seen St" not in html

    def test_filters(self, web, homes, hotel):
        html = web.get(f"/route?start={hotel}&min=3&visited=1&round=1").text
        assert self.stops(html) == [str(homes[k]) for k in ("near", "meh", "mid", "seen", "far")]
        assert "Back to Hotel" in html
        assert self.stops(web.get("/route?min=5").text) == [str(homes["far"])]
        assert len(self.stops(web.get("/route?min=77").text)) == 3

    def test_remove_and_put_back(self, web, homes, hotel):
        html = web.get(f"/route?start={hotel}").text
        skip = f"/route?min=4&amp;start={hotel}&amp;skip={homes['mid']}"
        assert skip in html
        html = web.get(skip.replace("&amp;", "&")).text
        assert self.stops(html) == [str(homes["near"]), str(homes["far"])]
        assert "Removed:" in html
        assert f'href="/route?min=4&amp;start={hotel}">Put back' in html

    def test_nothing_to_route(self, web):
        html = web.get("/route").text
        assert "No homes rated 4 stars and up" in html
        assert "Apple Maps ↗" not in html

    def test_unknown_start(self, web, homes):
        html = web.get("/route?start=999").text
        assert "couldn't be found" in html
        assert len(self.stops(html)) == 3

    def test_property_page_links_to_directions(self, web, enriched):
        html = web.get(f"/properties/{enriched}").text
        assert (
            "https://maps.apple.com/directions?destination=42%20Elm%20St%2C%20Denver%2C%20CO"
            in html
        )


@pytest.mark.parametrize(
    "minutes,text",
    [(None, "—"), (0, "0m"), (45, "45m"), (59.6, "1h"), (60, "1h"), (90, "1h 30m"),
     (125.4, "2h 5m")],
)  # fmt: skip
def test_duration(minutes, text):
    assert duration(minutes) == text


def test_health(client):
    assert client.get("/health").json()["status"] == "healthy"
