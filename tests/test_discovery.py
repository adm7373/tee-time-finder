"""Tests for the discovery and fingerprint Lambdas.

Both Lambdas touch the network and DynamoDB in production, so every external
edge is faked here: the geocoder returns canned places, the TeeItUp probe is
stubbed, and the tables are in-memory dicts. What is pinned is the decision
logic — what gets a row, what counts as what, and what the fingerprint verdicts
look like.
"""

import pytest

from app import fingerprint as fp
from app.discovery import CourseStore, DiscoveryResult, discover
from app.geo import Coordinates


class FakeTable:
    def __init__(self):
        self.items: dict[str, dict] = {}

    def get_item(self, Key):  # noqa: N803 - mirrors boto3's signature
        item = self.items.get(Key["pk"])
        return {"Item": item} if item else {}

    def put_item(self, Item):  # noqa: N803
        self.items[Item["pk"]] = Item

    def scan(self, **kwargs):
        items = list(self.items.values())
        start = kwargs.get("ExclusiveStartKey") or {}
        if start:
            keys = list(self.items)
            offset = keys.index(start["pk"]) + 1
            items = items[offset:]
        return {"Items": items}


class FakeGeocoder:
    def __init__(self, origin, places):
        self.origin = origin
        self.places = places

    def by_zip(self, zip_code):
        return self.origin

    def golf_course_places(self, origin, radius_miles):
        return self.places

    def golf_courses_near(self, origin, radius_miles):
        return [(p.name, p.coords) for p in self.places]


QUINCY = Coordinates(lat=42.2461701, lon=-71.0057746, display_name="02169, Quincy")
NEAR = Coordinates(lat=42.26, lon=-71.02, display_name="Near CC, Quincy, MA")

from app.geo import CoursePlace  # noqa: E402


def _place(name="Near CC", website=""):
    return CoursePlace(
        name=name, coords=NEAR, website=website, display_name=f"{name}, Quincy, MA"
    )


def _stores(places):
    geocoder = FakeGeocoder(QUINCY, places)
    table = FakeTable()
    from app.geo import GeocodeStore

    geo_table = FakeTable()
    geo_table.items["zip#02169"] = {"lat": "42.2", "lon": "-71.0"}
    geocode_store = GeocodeStore("g", table=geo_table)
    return geocoder, CourseStore("c", table=table), geocode_store


# --- discovery ---------------------------------------------------------------


def test_unknown_course_gets_a_row_with_coordinates(monkeypatch):
    monkeypatch.setattr("app.discovery.facility_id_for", lambda alias: None)
    geocoder, store, geocode_store = _stores([_place()])
    result = discover(
        "02169",
        25.0,
        store=store,
        geocode_store=geocode_store,
        geocoder=geocoder,
        configured_facility_ids=set(),
    )
    assert result.added == 1
    assert result.error == ""
    row = store.get("Near CC")
    assert row["lat"] == str(NEAR.lat)
    assert row["provider"] == "unknown"


def test_out_of_radius_courses_leave_no_row():
    from app.geo import CoursePlace

    far = CoursePlace(
        name="Far CC",
        coords=Coordinates(lat=42.0, lon=-72.5, display_name="Far"),
        website="",
    )
    geocoder, store, geocode_store = _stores([_place(), far])
    result = discover(
        "02169",
        5.0,
        store=store,
        geocode_store=geocode_store,
        geocoder=geocoder,
        configured_facility_ids=set(),
    )
    assert result.skipped_outside_radius == 1
    assert result.added == 1
    assert store.get("Far CC") is None


def test_confirmed_teeitup_pairing_is_recorded(monkeypatch):
    monkeypatch.setattr("app.discovery.facility_id_for", lambda alias: "9999")
    monkeypatch.setattr(
        "app.discovery.confirm_course", lambda alias, fid, date: "course-id-1"
    )
    geocoder, store, geocode_store = _stores([_place()])
    result = discover(
        "02169",
        25.0,
        store=store,
        geocode_store=geocode_store,
        geocoder=geocoder,
        configured_facility_ids=set(),
    )
    assert result.tee_it_up == 1
    row = store.get("Near CC")
    assert row["provider"] == "teeitup-confirmed"
    assert row["facility_id"] == "9999"
    assert result.details == ["Near CC -> near-cc.book.teeitup.golf (facility 9999)"]


def test_already_configured_facility_is_not_recounted(monkeypatch):
    monkeypatch.setattr("app.discovery.facility_id_for", lambda alias: "5720")
    geocoder, store, geocode_store = _stores([_place()])
    result = discover(
        "02169",
        25.0,
        store=store,
        geocode_store=geocode_store,
        geocoder=geocoder,
        configured_facility_ids={"5720"},
    )
    assert result.already_configured == 1
    assert result.tee_it_up == 0
    assert store.get("Near CC")["provider"] == "teeitup"


def test_known_courses_are_skipped_not_rewritten(monkeypatch):
    monkeypatch.setattr(
        "app.discovery.facility_id_for",
        lambda alias: (_ for _ in ()).throw(AssertionError("no probe")),
    )
    geocoder, store, geocode_store = _stores([_place()])
    store.put({"pk": "course#near-cc", "name": "Near CC", "provider": "teeitup"})
    result = discover(
        "02169",
        25.0,
        store=store,
        geocode_store=geocode_store,
        geocoder=geocoder,
        configured_facility_ids=set(),
    )
    assert result.known == 1
    assert result.added == 0


def test_ungeocodable_zip_is_a_run_error():
    class NoZip(FakeGeocoder):
        def by_zip(self, zip_code):
            return None

    from app.geo import GeocodeStore

    store = CourseStore("c", table=FakeTable())
    result = discover(
        "02169",
        25.0,
        store=store,
        geocode_store=GeocodeStore(None),
        geocoder=NoZip(None, []),
        configured_facility_ids=set(),
    )
    assert isinstance(result, DiscoveryResult)
    assert "02169" in result.error
    assert result.added == 0


# --- fingerprint -------------------------------------------------------------


def _course(**overrides):
    row = {
        "name": "Near CC",
        "website": "",
        "display_name": "Near CC, Quincy, MA",
        "provider": "unknown",
        "booking_domain": "",
        "facility_id": "",
    }
    row.update(overrides)
    return row


def test_teeitup_redirect_is_detected(monkeypatch):
    monkeypatch.setattr(
        fp,
        "_fetch",
        lambda url: (
            "https://near-cc.book.teeitup.golf/",
            '<html data-gnFacilityIds="[9999]"></html>',
        ),
    )
    monkeypatch.setattr(fp, "_teeitup_facility_id", lambda body: "9999")
    verdict = fp.fingerprint(_course(website="https://nearcc.com"))
    assert verdict.provider == "teeitup"
    assert verdict.booking_domain == "near-cc.book.teeitup.golf"
    assert verdict.facility_id == "9999"


def test_teeitup_com_booking_pages_are_detected(monkeypatch):
    monkeypatch.setattr(
        fp,
        "_fetch",
        lambda url: (
            "https://leo-j-martin-memorial-golf-course.book.teeitup.com/",
            '<html data-facility-id="12345"></html>',
        ),
    )
    verdict = fp.fingerprint(_course(website="https://course.example"))
    assert verdict.provider == "teeitup"
    assert (
        verdict.booking_domain == "leo-j-martin-memorial-golf-course.book.teeitup.com"
    )
    assert verdict.x_be_alias == "leo-j-martin-memorial-golf-course"
    assert verdict.facility_id == "12345"


def test_leo_j_martin_uses_the_dcr_booking_page_hint(monkeypatch):
    dcr = (
        '<a href="https://leo-j-martin-memorial-golf-course.book.teeitup.com/">'
        "Book a tee time</a>"
    )

    def fetch(url):
        if "statemadcrgolf.com" in url:
            return url, dcr
        if "book.teeitup.com" in url:
            return url, '<html data-facility-id="12345"></html>'
        return url, "<html>course information</html>"

    monkeypatch.setattr(fp, "_fetch", fetch)
    verdict = fp.fingerprint(
        _course(
            name="Leo Jerome Martin Memorial Golf Course",
            website="https://www.mass.gov/locations/leo-j-martin-memorial-golf-course",
        )
    )
    assert verdict.provider == "teeitup"
    assert verdict.facility_id == "12345"
    assert "statemadcrgolf.com" in verdict.evidence


def test_olde_salem_uses_the_city_booking_page_hint(monkeypatch):
    city = (
        '<a href="https://www.chronogolf.com/club/olde-salem-greens-golf-course">'
        "Book a tee time</a>"
    )

    def fetch(url):
        if "salemma.gov" in url:
            return url, city
        if "chronogolf.com" in url:
            return url, "Chronogolf tee sheet"
        return url, "<html>course information</html>"

    monkeypatch.setattr(fp, "_fetch", fetch)
    verdict = fp.fingerprint(
        _course(
            name="Olde Salem Greens",
            website="http://oldesalemgreens.com/",
        )
    )
    assert verdict.provider == "chronogolf"
    assert verdict.booking_link.endswith("/olde-salem-greens-golf-course")


def test_embedded_widget_counts_as_teeitup(monkeypatch):
    monkeypatch.setattr(fp, "_fetch", lambda url: (url, "book now via TeeItUp widget"))
    monkeypatch.setattr(fp, "_teeitup_facility_id", lambda body: None)
    verdict = fp.fingerprint(_course(website="https://nearcc.com"))
    assert verdict.provider == "teeitup"
    assert "widget" in verdict.evidence


def test_golfnow_booking_link_is_named(monkeypatch):
    site = '<a href="https://www.golfnow.com/tee-times/123">Book tee times</a>'

    def fetch(url):
        return (url, site) if "nearcc" in url else (url, "golfnow booking engine")

    monkeypatch.setattr(fp, "_fetch", fetch)
    verdict = fp.fingerprint(_course(website="https://nearcc.com"))
    assert verdict.provider == "golfnow"
    assert "golfnow" in verdict.evidence


@pytest.mark.parametrize(
    "host, verdict",
    [
        ("peabody.cps.golf", "cps-golf"),
        # A clubhouse portal is not an engine: recording it as one would claim
        # an adapter could unlock a members-only club.
        ("thecapeclubofsharon.clubhouseonline-e3.net", "members-only"),
        ("wampatuck.membersfirst.com", "members-only"),
        ("bluehill.northstarclub.com", "members-only"),
        ("cohasset.clubessential.com", "members-only"),
    ],
)
def test_other_engine_hosts_are_named(host, verdict):
    page = f'<a href="https://{host}/book">Book a tee time</a>'
    assert fp._other_provider("https://course.test", page) == verdict


def test_a_real_engine_outranks_a_member_portal_on_the_same_page():
    page = (
        '<a href="https://club.clubhouseonline-e3.net/">Members login</a>'
        '<a href="https://peabody.cps.golf/book">Book a tee time</a>'
    )
    assert fp._other_provider("https://course.test", page) == "cps-golf"


def test_foreup_booking_link_yields_the_ids_the_adapter_needs():
    ids = fp.foreup_ids(
        "https://foreupsoftware.com/index.php/booking/19865/2748#/teetimes"
    )
    assert ids == {"foreup_course_id": "19865", "foreup_schedule_id": "2748"}


def test_foreup_ids_ignore_links_that_are_not_booking_pages():
    assert fp.foreup_ids("https://example.com/tee-times") == {}
    assert fp.foreup_ids("") == {}


def test_foreup_ids_keep_a_lone_course_id():
    """Ould Newbury's link names the course but not the schedule."""
    ids = fp.foreup_ids("https://foreupsoftware.com/index.php/booking/19969#/teetimes")
    assert ids == {"foreup_course_id": "19969"}


def test_fingerprint_records_the_booking_link_it_found(monkeypatch):
    site = (
        '<a href="https://foreupsoftware.com/index.php/booking/19865/2748">'
        "Book a tee time</a>"
    )

    monkeypatch.setattr(fp, "_fetch", lambda url: (url, site))
    verdict = fp.fingerprint(_course(website="https://nearcc.com"))

    assert verdict.provider == "foreup"
    assert verdict.booking_link == (
        "https://foreupsoftware.com/index.php/booking/19865/2748"
    )
    assert fp.foreup_ids(verdict.booking_link)["foreup_schedule_id"] == "2748"


def test_path_hints_are_only_probed_on_the_courses_own_site(monkeypatch):
    seen = []

    def fetch(url):
        seen.append(url)
        return (url, "<html>welcome to the club</html>")

    monkeypatch.setattr(fp, "_fetch", fetch)
    verdict = fp.fingerprint(
        _course(
            name="Near CC",
            website="https://real-site.com",
            display_name="Near CC, Quincy, MA",
        )
    )

    assert verdict.provider == "unknown"
    assert "https://real-site.com/tee-times" in seen
    assert "https://real-site.com/book-a-tee-time" in seen

    guessed = [url for url in seen if "real-site.com" not in url]
    assert guessed, "a domain guessed from the name still gets one look"
    assert not any(
        url.endswith(("/tee-times", "/book-a-tee-time")) for url in guessed
    ), guessed


def test_evidence_says_when_no_page_loaded(monkeypatch):
    monkeypatch.setattr(fp, "_fetch", lambda url: (url, ""))
    verdict = fp.fingerprint(_course(website="https://nearcc.com"))

    assert verdict.provider == "unknown"
    assert verdict.evidence.startswith("site unreachable")
    assert "attempts" in verdict.evidence


def test_evidence_says_when_a_page_loaded_but_named_no_engine(monkeypatch):
    monkeypatch.setattr(fp, "_fetch", lambda url: (url, "<html>welcome</html>"))
    verdict = fp.fingerprint(_course(website="https://real-site.com"))

    assert verdict.provider == "unknown"
    assert verdict.evidence.startswith("no known booking engine on ")


def test_dead_site_stays_unknown(monkeypatch):
    monkeypatch.setattr(fp, "_fetch", lambda url: (url, ""))
    verdict = fp.fingerprint(_course(website="https://nearcc.com"))
    assert verdict.provider == "unknown"
    assert verdict.checked_urls, "attempts should be recorded for the next run"


def test_known_teeitup_engine_is_rechecked_not_trusted(monkeypatch):
    calls = []

    def fetch(url):
        calls.append(url)
        return ("https://near-cc.book.teeitup.golf/", "engine page")

    monkeypatch.setattr(fp, "_fetch", fetch)
    monkeypatch.setattr(fp, "_teeitup_facility_id", lambda body: "9999")
    verdict = fp.fingerprint(
        _course(
            provider="teeitup-confirmed",
            booking_domain="near-cc.book.teeitup.golf",
            facility_id="9999",
        )
    )
    assert verdict.provider == "teeitup"
    assert verdict.facility_id == "9999"
    assert calls == ["https://near-cc.book.teeitup.golf/"]


class LimitBeforeFilterTable:
    """Scan the way DynamoDB does: Limit caps items read, the filter runs after."""

    def __init__(self, rows: list[dict]):
        self.rows = rows
        self.calls: list[dict] = []

    def scan(self, **kwargs):
        self.calls.append(kwargs)
        limit = kwargs.get("Limit") or len(self.rows)
        start = kwargs.get("ExclusiveStartKey")
        offset = 0
        if start:
            offset = (
                next(i for i, row in enumerate(self.rows) if row["pk"] == start["pk"])
                + 1
            )
        end = offset + limit
        page = self.rows[offset:end]
        result = {"Items": [row for row in page if row.get("provider") == "unknown"]}
        if end < len(self.rows):
            result["LastEvaluatedKey"] = {"pk": self.rows[end - 1]["pk"]}
        return result


def test_fingerprint_batch_fills_past_pages_that_match_nothing():
    """A page of classified rows must not leave the batch short of its limit."""
    from app.fingerprint_handler import _unfingerprinted

    rows = [{"pk": f"course#done{i:03d}", "provider": "golfnow"} for i in range(120)]
    rows += [{"pk": f"course#todo{i:03d}", "provider": "unknown"} for i in range(40)]
    rows += [{"pk": f"course#more{i:03d}", "provider": "teeitup"} for i in range(40)]
    table = LimitBeforeFilterTable(rows)

    batch = _unfingerprinted(table, 5)

    assert len(batch) == 5
    assert all(row["provider"] == "unknown" for row in batch)
    # One call per page of evaluated items, not one call per course still missing.
    assert len(table.calls) == 2


class EmptyResultTable:
    """A scan whose pages match nothing, as when every row is classified."""

    def scan(self, **kwargs):
        return {"Items": []}


def test_a_permanently_broken_row_cannot_block_the_queue():
    """The batch is the oldest-checked rows, not whatever sits first in the table."""
    from app.fingerprint_handler import _unfingerprinted

    table = FakeTable()
    table.items["course#broken"] = {
        "pk": "course#broken",
        "provider": "unknown",
        # Re-probed by the last run and still unknown: it must go to the back.
        "last_checked": "2026-11-21T02:32:00+00:00",
    }
    table.items["course#recent"] = {
        "pk": "course#recent",
        "provider": "unknown",
        "last_checked": "2026-11-01T00:00:00+00:00",
    }
    table.items["course#stale"] = {
        "pk": "course#stale",
        "provider": "unknown",
        "last_checked": "2026-09-01T00:00:00+00:00",
    }
    table.items["course#never"] = {"pk": "course#never", "provider": "unknown"}

    batch = _unfingerprinted(table, 3)

    assert [row["pk"] for row in batch] == [
        "course#never",
        "course#stale",
        "course#recent",
    ]
    assert "course#broken" not in {row["pk"] for row in batch}


def test_fingerprint_batch_is_empty_when_nothing_is_unclassified():
    from app.fingerprint_handler import _unfingerprinted

    assert _unfingerprinted(EmptyResultTable(), 5) == []


def test_guesses_prefer_the_osm_website():
    guesses = fp.website_guesses(
        _course(website="https://real-site.com", display_name="Near CC, Quincy, MA")
    )
    assert guesses[0] == "https://real-site.com"


# --- the nightly run must not re-sweep -------------------------------------


def test_sweep_only_runs_on_the_first_run_of_a_month():
    from app.discovery import due_for_sweep
    import datetime

    utc = datetime.timezone.utc
    assert due_for_sweep(None, datetime.datetime(2026, 5, 14, tzinfo=utc))
    assert due_for_sweep(
        "2026-04-01T10:00:00+00:00", datetime.datetime(2026, 5, 14, tzinfo=utc)
    )
    # Same month: already swept, so no Nominatim request.
    assert not due_for_sweep(
        "2026-05-02T10:00:00+00:00", datetime.datetime(2026, 5, 14, tzinfo=utc)
    )
    # A corrupt timestamp should not silently disable discovery forever.
    assert due_for_sweep("not-a-date", datetime.datetime(2026, 5, 14, tzinfo=utc))


def test_second_run_in_a_month_makes_no_nominatim_request(monkeypatch):
    """The whole point: a nightly run must not re-ask for the same list."""
    import datetime

    calls = []

    class Counting(FakeGeocoder):
        def golf_course_places(self, origin, radius_miles):
            calls.append(radius_miles)
            return super().golf_course_places(origin, radius_miles)

    monkeypatch.setattr("app.discovery.facility_id_for", lambda alias: None)
    geocoder = Counting(QUINCY, [_place()])
    table = FakeTable()
    from app.geo import GeocodeStore

    geo_table = FakeTable()
    geo_table.items["zip#02169"] = {"lat": "42.2", "lon": "-71.0"}
    store = CourseStore("c", table=table)
    geocode_store = GeocodeStore("g", table=geo_table)
    utc = datetime.timezone.utc

    first = discover(
        "02169",
        25.0,
        store=store,
        geocode_store=geocode_store,
        geocoder=geocoder,
        configured_facility_ids=set(),
        now=datetime.datetime(2026, 5, 14, 10, tzinfo=utc),
    )
    second = discover(
        "02169",
        25.0,
        store=store,
        geocode_store=geocode_store,
        geocoder=geocoder,
        configured_facility_ids=set(),
        now=datetime.datetime(2026, 5, 15, 10, tzinfo=utc),
    )

    assert first.swept and first.added == 1
    assert not second.swept and second.added == 0
    assert len(calls) == 1, "the second run should not have asked Nominatim"


def test_unclassified_course_is_probed_again_next_run(monkeypatch):
    """A row that says 'unknown' is a backlog item, not a known course."""
    import datetime

    monkeypatch.setattr("app.discovery.facility_id_for", lambda alias: None)
    table = FakeTable()
    table.items["course#old-cc"] = {
        "pk": "course#old-cc",
        "name": "Old CC",
        "provider": "unknown",
        "discovery_attempts": 1,
    }
    store = CourseStore("c", table=table)
    from app.geo import GeocodeStore

    result = discover(
        "02169",
        25.0,
        store=store,
        geocode_store=GeocodeStore("g", table=FakeTable()),
        geocoder=FakeGeocoder(QUINCY, []),
        configured_facility_ids=set(),
        now=datetime.datetime(2026, 5, 15, 10, tzinfo=datetime.timezone.utc),
    )
    assert result.probed == 1
    assert table.items["course#old-cc"]["discovery_attempts"] == 2


def test_members_only_rows_are_not_probed():
    """A club portal is terminal: discovery should not keep asking."""
    from app.discovery import needs_probe

    assert needs_probe({"provider": "members-only"}) is False


def test_classified_course_is_left_alone(monkeypatch):
    import datetime

    monkeypatch.setattr(
        "app.discovery.facility_id_for",
        lambda alias: (_ for _ in ()).throw(AssertionError("should not probe")),
    )
    table = FakeTable()
    table.items["course#done-cc"] = {
        "pk": "course#done-cc",
        "name": "Done CC",
        "provider": "golfnow",
    }
    store = CourseStore("c", table=table)
    from app.geo import GeocodeStore

    result = discover(
        "02169",
        25.0,
        store=store,
        geocode_store=GeocodeStore("g", table=FakeTable()),
        geocoder=FakeGeocoder(QUINCY, []),
        configured_facility_ids=set(),
        now=datetime.datetime(2026, 5, 15, 10, tzinfo=datetime.timezone.utc),
    )
    assert result.probed == 0


def test_attempts_are_capped(monkeypatch):
    import datetime

    monkeypatch.setattr("app.discovery.facility_id_for", lambda alias: None)
    table = FakeTable()
    table.items["course#hopeless"] = {
        "pk": "course#hopeless",
        "name": "Hopeless CC",
        "provider": "unknown",
        "discovery_attempts": 5,
    }
    store = CourseStore("c", table=table)
    from app.geo import GeocodeStore

    result = discover(
        "02169",
        25.0,
        store=store,
        geocode_store=GeocodeStore("g", table=FakeTable()),
        geocoder=FakeGeocoder(QUINCY, []),
        configured_facility_ids=set(),
        now=datetime.datetime(2026, 5, 15, 10, tzinfo=datetime.timezone.utc),
    )
    assert result.probed == 0
    assert table.items["course#hopeless"]["discovery_attempts"] == 5


def test_handler_logs_each_confirmed_booking(monkeypatch, caplog):
    """A run's result should be readable in CloudWatch, course by course."""
    import logging

    import app.discovery as discovery
    from app.config import Settings

    result = discovery.DiscoveryResult(
        run_id="run#near",
        swept=True,
        added=1,
        tee_it_up=1,
        details=["Near CC -> near-cc.book.teeitup.golf (facility 9999)"],
    )
    monkeypatch.setattr("app.config.get_settings", lambda: Settings(_env_file=None))
    monkeypatch.setattr(discovery, "discover", lambda *a, **k: result)
    caplog.set_level(logging.INFO)

    discovery.handler({})

    messages = [record.getMessage() for record in caplog.records]
    assert (
        "discovery run#near: confirmed Near CC -> near-cc.book.teeitup.golf "
        "(facility 9999)" in messages
    )


def test_backlog_order_reaches_past_the_nearest_ten(monkeypatch):
    """The budget walks the whole set instead of grinding on the same ten."""
    import datetime

    monkeypatch.setattr("app.discovery.facility_id_for", lambda alias: None)
    table = FakeTable()
    for index in range(25):
        table.items[f"course#c{index:02d}"] = {
            "pk": f"course#c{index:02d}",
            "name": f"C{index:02d}",
            "provider": "unknown",
            "discovery_attempts": 0,
        }
    # The first ten are already on their second try.
    for index in range(10):
        table.items[f"course#c{index:02d}"]["discovery_attempts"] = 2

    store = CourseStore("c", table=table)
    from app.geo import GeocodeStore

    discover(
        "02169",
        25.0,
        store=store,
        geocode_store=GeocodeStore("g", table=FakeTable()),
        geocoder=FakeGeocoder(QUINCY, []),
        configured_facility_ids=set(),
        now=datetime.datetime(2026, 5, 15, 10, tzinfo=datetime.timezone.utc),
    )
    # Least-tried first: the untouched ten, not the ones already at two.
    assert all(
        table.items[f"course#c{i:02d}"]["discovery_attempts"] == 1
        for i in range(10, 20)
    )


def test_a_lightspeed_chronogolf_site_is_not_a_teeitup_widget(monkeypatch):
    """Lightspeed Golf is Chronogolf; the word alone must not mean TeeItUp."""
    body = (
        '<a href="https://www.chronogolf.com/club/sassamon-trace">Book a time online</a>'
        "<p>Chronogolf by Lightspeed</p>"
    )
    monkeypatch.setattr(fp, "_fetch", lambda url: (url, body))

    verdict = fp.fingerprint(_course(website="https://www.sassamontrace.com/"))

    assert verdict.provider == "chronogolf"


def test_a_hidden_row_is_not_created_again_by_a_sweep():
    """Hiding is meant to stick: the seed must leave the row alone, not re-add it."""
    geocoder, store, geocode_store = _stores([_place()])
    store.put(
        {
            "pk": "course#near-cc",
            "name": "Near CC",
            "provider": "unknown",
            "hidden": True,
        }
    )

    result = discover(
        "02169",
        25.0,
        store=store,
        geocode_store=geocode_store,
        geocoder=geocoder,
        configured_facility_ids=set(),
    )

    assert result.added == 0
    assert store.get("Near CC")["hidden"] is True
    assert store.get("Near CC")["provider"] == "unknown"
    # Not counted as ``known`` either: the sweep did not recognise this course.
    assert result.known == 0


def test_the_fingerprint_queue_skips_hidden_rows():
    from app.fingerprint_handler import _unfingerprinted

    table = FakeTable()
    table.items["course#hidden"] = {
        "pk": "course#hidden",
        "provider": "unknown",
        "hidden": True,
    }
    table.items["course#visible"] = {"pk": "course#visible", "provider": "unknown"}

    batch = _unfingerprinted(table, 5)

    assert [row["pk"] for row in batch] == ["course#visible"]


def test_a_hidden_row_is_never_selected_for_the_backlog(monkeypatch):
    """A hidden course must not spend an attempt or take a probe slot."""
    from app.discovery import _backlog, attempts_for

    probed: list[str] = []

    def fake_probe(row, configured_facility_ids, check_date, geocode_store=None):
        probed.append(row["pk"])
        return "none"

    monkeypatch.setattr("app.discovery._probe", fake_probe)
    geocoder, store, geocode_store = _stores([])
    store.put(
        {
            "pk": "course#pitch-and-putt",
            "name": "Pitch and Putt",
            "provider": "unknown",
            "hidden": True,
            "discovery_attempts": 0,
        }
    )
    store.put(
        {
            "pk": "course#real",
            "name": "Real GC",
            "provider": "unknown",
            "discovery_attempts": 0,
        }
    )
    result = DiscoveryResult(run_id="run")

    _backlog(result, store, set(), geocode_store=geocode_store)

    assert probed == ["course#real"]
    assert result.probed == 1
    assert attempts_for(store.get("Pitch and Putt")) == 0
