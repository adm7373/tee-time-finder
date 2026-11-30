"""Booking-page fingerprinting: who takes this course's bookings, and where?

Discovery knows a course exists and where it is; this module answers the next
question. Given a course row (name plus either a website or a list of website
guesses), it fetches each candidate page and classifies what it finds:

- **teeitup**: the page is (or redirects to, or frames) a TeeItUp booking
  engine. The facility ID is read out of the page when it is there.
- **other**: the course books elsewhere — the verdict names the provider when
  it is recognized (GolfNow, Chronogolf/Lightspeed, foreUP, Club Caddie,
  GolfBack, Teesnap, Gallus, Supreme Golf/Notes) and ``other`` otherwise.
- **unknown**: nothing loaded, or nothing recognizable was found. The row keeps
  its guesses so the next run can try again without repeating failures.

Guesses come from three places, cheapest first: the course's own website from
OpenStreetMap, the usual ``golf<town>.com``-style domains, and — for names that
look like a town course — the town site. Nothing here creates an account or
submits a form; it reads public pages the way a browser would.
"""

import logging
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from functools import lru_cache

import certifi

from .teeitup_probe import facility_id_for, slug_candidates

logger = logging.getLogger(__name__)

#: A page that reached a booking engine, directly or through one hop.
#:
#: TeeItUp has used both domains for facility booking pages. The newer
#: ``.com`` pages redirect to (or share the same API as) the older ``.golf``
#: pages, so both are the same engine rather than two providers.
TEEITUP_HOST_SUFFIX = ".book.teeitup.golf"
TEEITUP_HOST_SUFFIXES = (TEEITUP_HOST_SUFFIX, ".book.teeitup.com")

#: TeeItUp's booking widget, embedded by courses that keep their own site.
#: "lightspeed" is deliberately absent: Lightspeed Golf is Chronogolf, so a
#: site saying only "Chronogolf by Lightspeed" is a Chronogolf course, and
#: matching it here labelled two of them as TeeItUp.
TEEITUP_WIDGET_MARKERS = (
    "book.teeitup.golf",
    "book.teeitup.com",
    "teeitup",
)

#: Recognizable booking providers, matched against page URLs and content.
#: Order matters: more specific markers first.
OTHER_PROVIDERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("golfnow", ("golfnow.com", "golfnow")),
    ("chronogolf", ("chronogolf",)),
    ("foreup", ("foreup", "foreupsoftware")),
    ("cps-golf", ("cps.golf",)),
    ("clubcaddie", ("clubcaddie",)),
    ("golfback", ("golfback",)),
    ("teesnap", ("teesnap",)),
    ("gallus", ("gallusgolf", "gallus")),
    ("supreme-golf", ("supremenow.com", "supreme golf")),
)

#: Hosts that are club member portals, not booking engines. A course linking to
#: one is recorded as ``members-only``: there is no public tee sheet to read, so
#: no adapter could ever unlock it, and discovery should stop probing.
MEMBER_PORTALS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "members-only",
        (
            "clubhouseonline",
            "membersfirst",
            "northstar",
            "clubessential",
        ),
    ),
)

#: Paths on a course's own site that usually hold the booking link.
BOOKING_PATH_HINTS = (
    "/tee-times",
    "/book-a-tee-time",
    "/book-tee-time",
    "/reservations",
    "/golf/tee-times",
    "/rates-and-tee-times",
)

# Some public courses put their booking link on an official municipal or
# state page rather than on the website discovery found in OpenStreetMap. Keep
# these as page hints, not provider-specific course adapters: the next fetch
# still has to find a real engine marker before the course is classified.
OFFICIAL_BOOKING_PAGE_HINTS = {
    "https://www.mass.gov/locations/leo-j-martin-memorial-golf-course": (
        "https://www.statemadcrgolf.com/",
    ),
    "http://oldesalemgreens.com": (
        "https://www.salemma.gov/recreation/pages/public-golf-course",
    ),
}

#: How many external pages a single course costs at most. Course sites are slow
#: and redirect-happy; without a cap one bad site eats the Lambda's budget.
MAX_FETCHES_PER_COURSE = 12

_last_fetch = 0.0
FETCH_INTERVAL_SECONDS = 1.0


@lru_cache(maxsize=1)
def _tls_context() -> ssl.SSLContext:
    return ssl.create_default_context(cafile=certifi.where())


def _fetch(url: str) -> tuple[str, str]:
    """Fetch a page, following redirects. Returns (final_url, body)."""
    global _last_fetch
    import time

    elapsed = time.monotonic() - _last_fetch
    if elapsed < FETCH_INTERVAL_SECONDS:
        time.sleep(FETCH_INTERVAL_SECONDS - elapsed)
    _last_fetch = time.monotonic()

    request = urllib.request.Request(
        url,
        headers={"User-Agent": "tee-time-finder/0.1 (personal tool)"},
    )
    try:
        with urllib.request.urlopen(request, timeout=20, context=_tls_context()) as r:
            final = r.geturl()
            body = r.read().decode("utf-8", "replace")
            return final, body[:200_000]
    except (urllib.error.URLError, TimeoutError) as error:
        logger.info("fingerprint fetch failed for %s: %s", url, error)
        return url, ""


def _host(url: str) -> str:
    return urllib.parse.urlparse(url).netloc.lower()


def _teeitup_facility_id(body: str) -> str | None:
    pushes = "".join(
        re.findall(r'self\.__next_f\.push\(\[1,"(.{0,60000}?)"\]\)', body, re.S)
    )
    match = re.search(
        r'gnFacilityIds\\?"?:\s*\\?"?\[([\d,\s]*)\]', pushes.replace('\\"', '"')
    )
    if not match:
        match = re.search(
            r'gnFacilityIds\\?"?:\s*\\?"?\[([\d,\s]*)\]', body.replace('\\"', '"')
        )
    if not match:
        match = re.search(r'data-facility-id=["\'](\d+)["\']', body)
    if not match:
        return None
    ids = [i.strip() for i in match.group(1).split(",") if i.strip()]
    return ids[0] if ids else None


def _alias_from_teeitup_host_or_url(url_or_host: str) -> str:
    host = _host(url_or_host) if "://" in url_or_host else url_or_host.lower()
    for suffix in TEEITUP_HOST_SUFFIXES:
        if host.endswith(suffix):
            subdomain = host[: -len(suffix)]
            return subdomain.split(".")[-1]
    return ""


def _is_teeitup_host(url_or_host: str) -> bool:
    """Return whether a URL or host is one of TeeItUp's booking domains."""
    host = _host(url_or_host) if "://" in url_or_host else url_or_host.lower()
    return any(host.endswith(suffix) for suffix in TEEITUP_HOST_SUFFIXES)


def _find_teeitup_alias_in_body(body: str) -> str:
    match = re.search(r"([a-z0-9-]+)\.book\.teeitup\.(?:golf|com)", body, re.I)
    if match:
        return match.group(1).lower()
    match = re.search(r'data-(?:be-)?alias=["\']([a-z0-9-]+)["\']', body, re.I)
    if match:
        return match.group(1).lower()
    return ""


def _other_provider(url: str, body: str) -> str | None:
    """Which booking engine, or member portal, the URL or page names.

    Portals are checked after engines so a real booking link on the same page
    wins; ``members-only`` is a terminal verdict, not a provider to implement.
    """
    haystack = f"{url}\n{body[:50_000]}".lower()
    for provider, markers in OTHER_PROVIDERS + MEMBER_PORTALS:
        if any(marker in haystack for marker in markers):
            return provider
    return None


def _other_provider_link(body: str, base: str, provider: str) -> str:
    """The first anchor on a page that points at ``provider``, or empty."""
    markers = dict(OTHER_PROVIDERS).get(provider, (provider,))
    for link in _booking_links(body, base):
        if any(marker in link.lower() for marker in markers):
            return link
    return ""


#: foreup booking pages put the ids the API needs in the path:
#: ``/index.php/booking/<course_id>``, sometimes followed by ``/<schedule_id>``.
FOREUP_BOOKING_RE = re.compile(
    r"foreupsoftware\.com/index\.php/booking/(?P<course>\d+)(?:/(?P<schedule>\d+))?",
    re.I,
)


def foreup_ids(link: str) -> dict[str, str]:
    """The foreup ids a booking link carries, as course-row fields.

    The fingerprint records the link it followed; reading the ids from the row
    is cheaper than fetching the booking page on every search. A link may name
    only the course (``/booking/19969``), so the course id is returned on its
    own then; only the pair is enough to query the times API. Empty when the
    link is not a foreup booking page.
    """
    match = FOREUP_BOOKING_RE.search(link or "")
    if not match:
        return {}
    ids = {"foreup_course_id": match.group("course")}
    if match.group("schedule"):
        ids["foreup_schedule_id"] = match.group("schedule")
    return ids


def _booking_links(body: str, base: str) -> list[str]:
    """Anchor targets on a course page that look like they lead to booking."""
    links: list[str] = []
    for match in re.finditer(
        r'<a\b[^>]*\bhref="([^"]+)"[^>]*>(.*?)</a>', body, re.I | re.S
    ):
        href, text = match.group(1), re.sub(r"<[^>]+>", "", match.group(2))
        blob = f"{href} {text}".lower()
        if any(
            word in blob
            for word in ("tee time", "teetime", "book", "reserve", "reservation")
        ):
            links.append(urllib.parse.urljoin(base, href.strip()))
    # Deduplicate while keeping page order: the first booking link is usually
    # the real one and the rest are nav/footer repeats.
    seen: set[str] = set()
    return [u for u in links if u and not (u in seen or seen.add(u))]


def website_guesses(course: dict) -> list[str]:
    """Candidate starting pages for a course, cheapest first.

    The OSM website wins when present. Otherwise the course name plus its town
    (from the display_name discovery saved) suggest the usual domain shapes —
    but those are guesses, so the course name is only ever used to *suggest*
    pages, never as evidence of anything.
    """
    guesses: list[str] = []
    if course.get("website"):
        website = course["website"].rstrip("/")
        guesses.append(course["website"])
        guesses.extend(OFFICIAL_BOOKING_PAGE_HINTS.get(website, ()))
    town = ""
    for part in (course.get("display_name") or "").split(","):
        part = part.strip()
        if part and part not in (course.get("name"),):
            town = part
            break
    slug = re.sub(r"[^a-z0-9]+", "", (course.get("name") or "").lower())
    town_slug = re.sub(r"[^a-z0-9]+", "", town.lower())
    for host in (f"{slug}.com", f"{slug}golf.com", f"golf{town_slug}.com"):
        if slug and host not in guesses:
            guesses.append(f"https://{host}")
    return guesses


@dataclass
class Fingerprint:
    # teeitup | <engine> | members-only | other | unknown
    provider: str = "unknown"
    booking_domain: str = ""
    #: The booking URL itself when one was found; engines can carry ids in it.
    booking_link: str = ""
    facility_id: str = ""
    x_be_alias: str = ""
    evidence: str = ""
    checked_urls: list[str] = field(default_factory=list)


def fingerprint(course: dict) -> Fingerprint:
    """Classify how a course takes bookings, starting from its website guesses."""
    result = Fingerprint()
    fetches = 0
    fetched = 0

    def visit(url: str) -> tuple[str, str] | None:
        nonlocal fetches, fetched
        if fetches >= MAX_FETCHES_PER_COURSE or url in result.checked_urls:
            return None
        fetches += 1
        result.checked_urls.append(url)
        page = _fetch(url)
        if page[1]:
            fetched += 1
        return page

    # The discovery Lambda may already have confirmed TeeItUp; re-check it is
    # still there rather than taking the old row's word for it.
    known_domain = course.get("booking_domain") or ""
    if known_domain and course.get("provider") in ("teeitup", "teeitup-confirmed"):
        final, body = _fetch(f"https://{known_domain}/")
        result.checked_urls.append(f"https://{known_domain}/")
        facility_id = _teeitup_facility_id(body)
        if _is_teeitup_host(final) or facility_id:
            alias = course.get("x_be_alias") or _alias_from_teeitup_host_or_url(
                known_domain
            )
            result.provider = "teeitup"
            result.booking_domain = known_domain
            result.x_be_alias = alias
            result.facility_id = (
                facility_id
                or course.get("facility_id")
                or (facility_id_for(alias) if alias else "")
                or ""
            )
            result.evidence = f"booking engine still answers at {known_domain}"
            return result

    #: Path hints are worth trying on the course's own site. A domain invented
    #: from the course name gets exactly one look: three paths on four guessed
    #: domains is most of a run's budget spent proving names do not exist.
    own_site = (course.get("website") or "").rstrip("/")

    for start in website_guesses(course):
        first = visit(start)
        if first is None:
            continue
        final, body = first
        if _is_teeitup_host(final):
            alias = _alias_from_teeitup_host_or_url(_host(final))
            facility_id = _teeitup_facility_id(body) or (
                facility_id_for(alias) if alias else ""
            )
            result.provider = "teeitup"
            result.booking_domain = _host(final)
            result.x_be_alias = alias
            result.facility_id = facility_id or ""
            result.evidence = f"website {start} redirects to TeeItUp engine"
            return result
        lowered = body.lower()
        booking_links = _booking_links(body, final)
        has_teeitup_booking_link = any(_is_teeitup_host(link) for link in booking_links)
        if (
            any(marker in lowered for marker in TEEITUP_WIDGET_MARKERS)
            and not has_teeitup_booking_link
        ):
            alias = _find_teeitup_alias_in_body(body)
            facility_id = _teeitup_facility_id(body)
            if not alias and course.get("name"):
                for candidate in slug_candidates(course["name"]):
                    fid = facility_id_for(candidate)
                    if fid:
                        alias = candidate
                        facility_id = fid
                        break
            if alias and not facility_id:
                facility_id = facility_id_for(alias)
            result.provider = "teeitup"
            result.x_be_alias = alias
            result.booking_domain = (
                f"{alias}.book.teeitup.golf"
                if alias
                else f"{_host(start)} (embedded widget)"
            )
            result.facility_id = facility_id or ""
            result.evidence = f"course site {start} embeds the TeeItUp widget"
            return result
        other = _other_provider(final, body)
        if other:
            result.provider = other
            result.booking_domain = _host(final)
            result.evidence = f"course site {start} points at {other}"
            result.booking_link = _other_provider_link(body, final, other)
            return result

        # Follow the site's own booking links one hop: that is usually where
        # the provider — TeeItUp engine, GolfNow, or something else — lives.
        for link in booking_links[:4]:
            step = visit(link)
            if step is None:
                continue
            link_final, link_body = step
            if _is_teeitup_host(link_final) or _teeitup_facility_id(link_body):
                alias = _alias_from_teeitup_host_or_url(
                    _host(link_final)
                ) or _find_teeitup_alias_in_body(link_body)
                facility_id = _teeitup_facility_id(link_body) or (
                    facility_id_for(alias) if alias else ""
                )
                result.provider = "teeitup"
                result.x_be_alias = alias
                result.booking_domain = (
                    f"{alias}.book.teeitup.golf" if alias else _host(link_final)
                )
                result.facility_id = facility_id or ""
                result.evidence = f"booking link {link} leads to TeeItUp engine"
                return result
            other = _other_provider(link_final, link_body)
            if other:
                result.provider = other
                result.booking_domain = _host(link_final)
                result.evidence = f"booking link {link} leads to {other}"
                result.booking_link = link
                return result

        # A couple of conventional booking paths, for sites whose booking link
        # is JavaScript rather than an anchor. Only the real site gets these.
        on_own_site = bool(own_site) and start.rstrip("/") == own_site
        for hint in BOOKING_PATH_HINTS[:2] if on_own_site else ():
            probe = urllib.parse.urljoin(final, hint)
            step = visit(probe)
            if step is None:
                continue
            probe_final, probe_body = step
            if _is_teeitup_host(probe_final) or _teeitup_facility_id(probe_body):
                alias = _alias_from_teeitup_host_or_url(
                    _host(probe_final)
                ) or _find_teeitup_alias_in_body(probe_body)
                facility_id = _teeitup_facility_id(probe_body) or (
                    facility_id_for(alias) if alias else ""
                )
                result.provider = "teeitup"
                result.x_be_alias = alias
                result.booking_domain = (
                    f"{alias}.book.teeitup.golf" if alias else _host(probe_final)
                )
                result.facility_id = facility_id or ""
                result.evidence = f"booking path {probe} is a TeeItUp engine"
                return result

    # Say why the row is still unknown: a site that never answered needs a
    # different response (backoff, maybe a person) from a page that loaded and
    # simply named no engine we know.
    if not result.checked_urls:
        result.evidence = "no website to check"
    elif not fetched:
        result.evidence = f"site unreachable: no page loaded in {fetches} attempts"
    else:
        result.evidence = (
            f"no known booking engine on {fetched} of {fetches} fetched pages"
        )
    return result
