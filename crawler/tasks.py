import logging
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone as dt_timezone

import redis
from celery import shared_task
from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from candidates.models import CandidateRecord
from common.exceptions import SessionExpiredError
from crawler.browser import (
    check_shine_session_valid,
    is_login_page,
    shine_browser_session,
    throttle_between_pages,
    wait_for_acceptable_load,
)
from crawler.extractors import shine as shine_extractor
from crawler.locations import LOCATION_VALUES, slice_label
from polling.tasks import VERIFY_GIVE_UP_AFTER
from sessions.models import CrawlSession
from submission.client import phones_existing_in_db

logger = logging.getLogger(__name__)

# Cached result of the lightweight session-health check, read by the
# dashboard via stats/'s API — kept in the same Redis DB as the
# browser singleton lock. TTL is generous relative to how often the
# check itself runs (SHINE_SESSION_CHECK_INTERVAL_SECONDS) so a
# temporarily-stopped beat/worker doesn't instantly make the dashboard
# show a stale "unknown" state.
SHINE_SESSION_VALID_KEY = "crawler:shine_session:valid"
SHINE_SESSION_CHECKED_AT_KEY = "crawler:shine_session:checked_at"
_SHINE_SESSION_CACHE_TTL_SECONDS = 30 * 60

# Same threshold the submit layer uses: a real card's text is hundreds of
# characters, anything shorter was never extracted properly.
_MIN_TEXT_LEN = 40


def _redis_client():
    return redis.Redis.from_url(settings.CELERY_STATE_REDIS_URL)


# Per-session set of search terms whose results have been crawled to the
# end. control.tasks.next_search_term skips these, so a term that already
# ran to its last page is not re-run (and re-read page by page, with
# every card dropped by the session's dedup) for the rest of the night.
_DONE_TERMS_TTL_SECONDS = 24 * 60 * 60
# A pagination timeout before this page is treated as a transient failure
# (the term stays eligible for another run); at or after it, as the end
# of the results Shine is willing to show for one search.
_MIN_PAGES_TO_TRUST_END = 30
# A search that shows no cards at all is usually a slow page, not a term
# with no results, so it is retried this many times before being skipped.
_MAX_EMPTY_ATTEMPTS = 3


def _done_terms_key(session_id: int) -> str:
    return f"crawler:session:{session_id}:done_terms"


def _mark_term_done(session_id: int, term: str) -> None:
    client = _redis_client()
    key = _done_terms_key(session_id)
    client.sadd(key, term)
    client.expire(key, _DONE_TERMS_TTL_SECONDS)


def _count_empty_attempt(session_id: int, term: str) -> int:
    client = _redis_client()
    key = f"crawler:session:{session_id}:empty_attempts"
    attempts = client.hincrby(key, term, 1)
    client.expire(key, _DONE_TERMS_TTL_SECONDS)
    return attempts


def done_terms_for_session(session_id: int) -> set:
    return {t.decode() for t in _redis_client().smembers(_done_terms_key(session_id))}


# Across nights: when each search slice (term, or "term @ city") was last
# crawled to its end. control.tasks.next_search_term puts slices finished
# within CRAWLER_SLICE_COOLDOWN_DAYS behind the rest, so successive nights
# move down the city list instead of re-reading the same top slices.
_SLICES_FINISHED_AT_KEY = "crawler:slices:finished_at"


def _record_slice_finished(label: str) -> None:
    _redis_client().zadd(_SLICES_FINISHED_AT_KEY, {label: timezone.now().timestamp()})


def slices_finished_since(cutoff_timestamp: float) -> set:
    return {
        s.decode()
        for s in _redis_client().zrangebyscore(_SLICES_FINISHED_AT_KEY, cutoff_timestamp, "+inf")
    }


@shared_task
def check_shine_session_health():
    """
    Lightweight periodic check (see
    crawler.browser.check_shine_session_valid — plain HTTP, no
    Chromium) that keeps a cached "is the saved Shine login still
    good?" status the dashboard can show at a glance, instead of an
    operator only finding out when a real crawl attempt fails with
    SessionExpiredError. Deliberately does not attempt to launch a
    browser or re-crawl anything itself — this task's only job is to
    check and record status.
    """
    valid = check_shine_session_valid()
    client = _redis_client()
    checked_at = datetime.now(dt_timezone.utc).isoformat()

    if valid is None:
        # Couldn't determine (no saved session file, or a transient
        # network error) — record "unknown" rather than leaving the
        # previous cached value looking falsely current.
        client.delete(SHINE_SESSION_VALID_KEY)
        client.set(
            SHINE_SESSION_CHECKED_AT_KEY, checked_at, ex=_SHINE_SESSION_CACHE_TTL_SECONDS
        )
        return

    client.set(
        SHINE_SESSION_VALID_KEY, "1" if valid else "0", ex=_SHINE_SESSION_CACHE_TTL_SECONDS
    )
    client.set(SHINE_SESSION_CHECKED_AT_KEY, checked_at, ex=_SHINE_SESSION_CACHE_TTL_SECONDS)

    if not valid:
        logger.warning(
            "Shine session health check: saved login has expired. "
            "Re-run `manage.py shine_login` before the next crawl."
        )


def _advanced_search_url() -> str:
    return f"{settings.SHINE_BASE_URL}/advancedsearch/"


def _profile_url_for_card(card_id: str) -> str:
    """
    TODO: the candidate card's real per-profile deep link hasn't been
    confirmed — content.js never needed one, since the extension reads
    contact info directly off the list-page card rather than
    navigating to a profile page. Until that's confirmed, the card's
    own stable "cnd_div_<hash>" id is used as a URL-shaped surrogate
    (a fragment on the search page itself) purely so it satisfies
    CandidateRecord.shine_profile_url's URLField and stays unique per
    candidate — it is NOT a real navigable profile link.
    """
    return f"{settings.SHINE_BASE_URL}/recruiter/search/advanced/#{card_id}"


@dataclass
class PagePlan:
    """What to do with each card on one results page."""

    to_extract: dict = field(default_factory=dict)  # card_id -> phone (new candidates)
    already: dict = field(default_factory=dict)  # card_id -> phone (known / in WF DB)
    no_phone: list = field(default_factory=list)  # card_ids without a usable phone


def _plan_page(session, peek) -> PagePlan:
    """
    Decides, from (card_id, phone) pairs alone, which cards are worth
    extracting. Order of checks, cheapest first:
      1. cards this session already has a row for are ignored entirely;
      2. cards with no usable phone are recorded as FAILED (the ATS
         would reject them anyway);
      3. a phone that is SUCCESS locally (any session), SUBMITTED within
         the last VERIFY_GIVE_UP_AFTER, or QUEUED in a session that is
         still running, is a duplicate — this covers the gap between
         "extracted" and "landed in the White Force DB". Nothing else
         counts: ALREADY_EXTRACTED rows were never sent, neither is a
         QUEUED row of a finished session, and an older SUBMITTED row
         has had its time to land;
      4. the remaining phones go to White Force's bulk exists API, 40
         per call; exists=true means already in their DB.
    Only the cards that survive all of this get their details extracted.
    """
    plan = PagePlan()
    urls = {card_id: _profile_url_for_card(card_id) for card_id, _ in peek}
    seen_urls = set(
        session.candidates.filter(shine_profile_url__in=list(urls.values())).values_list(
            "shine_profile_url", flat=True
        )
    )
    fresh = [(cid, ph) for cid, ph in peek if urls[cid] not in seen_urls]

    plan.no_phone = [cid for cid, ph in fresh if not ph]
    with_phone = [(cid, ph) for cid, ph in fresh if ph]

    local_known = set(
        CandidateRecord.objects.filter(phone__in=[ph for _, ph in with_phone])
        .filter(
            Q(status=CandidateRecord.Status.SUCCESS)
            | Q(
                status=CandidateRecord.Status.SUBMITTED,
                submitted_at__gte=timezone.now() - VERIFY_GIVE_UP_AFTER,
            )
            | Q(
                status=CandidateRecord.Status.QUEUED,
                session__status=CrawlSession.Status.RUNNING,
            )
        )
        .values_list("phone", flat=True)
    )
    # Fails open: if the White Force API is down, these phones are treated
    # as new and the ATS still does its own dedup on submission.
    in_wf = phones_existing_in_db(
        {ph for _, ph in with_phone if ph not in local_known}, strict=False
    )

    seen_on_page = set()
    for cid, ph in with_phone:
        if ph in local_known or ph in in_wf or ph in seen_on_page:
            plan.already[cid] = ph
        else:
            plan.to_extract[cid] = ph
        seen_on_page.add(ph)
    return plan


def _extract_with_retry(page, card_phones: dict, capture_structured: bool, attempts: int = 3):
    """
    Extracts only the wanted cards and re-tries the ones that did not
    render in time, so one slow card doesn't cost the whole page.
    """
    got: dict = {}
    remaining = set(card_phones)
    for _ in range(attempts):
        if not remaining:
            break
        for card in shine_extractor.extract_candidate_cards_html(
            page, capture_structured=capture_structured, only_card_ids=remaining
        ):
            got[card[0]] = card
        remaining -= got.keys()
    if remaining:
        logger.warning(
            "%d card(s) never rendered on this page: %s", len(remaining), sorted(remaining)
        )
    return list(got.values())


def _save_page(session, search_term, page_number, results_page_url, plan, cards) -> int:
    """
    Writes one row per card of the page:
      - extracted new candidates  -> QUEUED (with their details)
      - known candidates          -> ALREADY_EXTRACTED (no details; raw_text
                                     is empty by design)
      - cards without usable phone -> FAILED with a reason
    Returns how many new QUEUED candidates were saved.
    """
    Status = CandidateRecord.Status

    def _create(card_id, phone, text, elements, images, files, status, reason=None):
        _, created = CandidateRecord.objects.get_or_create(
            session=session,
            shine_profile_url=_profile_url_for_card(card_id),
            defaults={
                "raw_text": text,
                "elements_json": elements,
                "images_json": images,
                "files_json": files,
                "phone": phone,
                "search_term": search_term,
                "page_number": page_number,
                "results_page_url": results_page_url,
                "status": status,
                "failure_reason": reason,
            },
        )
        return created

    saved = 0
    for card_id, phone, text, elements, images, files in cards:
        if len(text.strip()) < _MIN_TEXT_LEN:
            continue
        if phone != plan.to_extract.get(card_id):
            logger.warning("Phone changed between peek and extract for %s, skipping", card_id)
            continue
        saved += _create(card_id, phone, text, elements, images, files, Status.QUEUED)

    for card_id, phone in plan.already.items():
        _create(card_id, phone, "", [], [], [], Status.ALREADY_EXTRACTED)
    for card_id in plan.no_phone:
        _create(
            card_id,
            None,
            "",
            [],
            [],
            [],
            Status.FAILED,
            reason="no usable phone number on card (missing or masked)",
        )
    return saved


def _should_stop_crawling(session) -> bool:
    """
    True once the session is no longer running, or — for a SCHEDULED
    session — the night crawl window has closed.
    """
    # Imported here: control.tasks imports this module.
    from control.tasks import is_within_night_window

    session.refresh_from_db(fields=["status"])
    if session.status != CrawlSession.Status.RUNNING:
        return True
    return (
        session.triggered_by != CrawlSession.TriggeredBy.MANUAL
        and not is_within_night_window()
    )


def _slice_is_saturated(recent_pages) -> bool:
    """True once the last CRAWLER_SLICE_SKIP_WINDOW_PAGES pages together
    were at least CRAWLER_SLICE_SKIP_ALREADY_PERCENT % already known."""
    threshold = settings.CRAWLER_SLICE_SKIP_ALREADY_PERCENT
    if not threshold or len(recent_pages) < recent_pages.maxlen:
        return False
    seen = sum(c for c, _ in recent_pages)
    known = sum(k for _, k in recent_pages)
    return seen > 0 and known * 100 >= threshold * seen


@shared_task(bind=True, time_limit=4 * 3600, soft_time_limit=4 * 3600 - 60)
def crawl_search_term(self, session_id: int, term: str, location: str | None = None):
    """
    Runs one search slice to completion — a term, optionally limited to
    one city (a label from crawler/locations.py): opens a single browser session,
    paginates through every results page for that term, and for each
    page:

      1. peeks every card's (id, phone) — no text yet;
      2. drops cards already known (this session, any earlier row with
         that phone, or already in the White Force DB via the bulk
         exists API, 40 phones per call);
      3. extracts the details of the remaining NEW candidates only and
         saves them as QUEUED (submission/ sends them to the ATS on its
         own schedule; polling/ confirms they landed).

    One task = one term, so control/'s round-robin rotation and the
    backlog pause/resume check both operate between task runs rather
    than mid-crawl.
    """
    # The slice's name ("term" or "term @ city") is used for logging, the
    # candidates' search_term and the done bookkeeping from here on.
    search_term = slice_label(term, location)
    location_value = LOCATION_VALUES.get(location) if location else None
    if location and location_value is None:
        logger.error("Unknown location %r for %r, skipping", location, term)
        return

    session = CrawlSession.objects.get(pk=session_id)

    if session.status != CrawlSession.Status.RUNNING:
        logger.info("Session #%s is not running, skipping %r", session_id, search_term)
        return

    if session.is_paused:
        logger.info("Session #%s is paused, skipping %r", session_id, search_term)
        return

    try:
        with shine_browser_session() as page:
            page.goto(_advanced_search_url(), wait_until="networkidle")

            if is_login_page(page):
                raise SessionExpiredError(
                    "Shine redirected to login while opening the search form "
                    f"for {search_term!r} — saved session has expired."
                )

            try:
                shine_extractor.submit_keyword_search(
                    page,
                    term,
                    timeout_ms=settings.CRAWLER_PAGE_LOAD_TIMEOUT_MS,
                    location_value=location_value,
                    sort_by_freshness=settings.CRAWLER_SORT_BY_FRESHNESS,
                )
            except Exception:
                # A failure here means this term just doesn't get crawled
                # this cycle, not that the whole session is broken.
                # Logged loudly so it's visible rather than silently skipped.
                logger.error(
                    "Failed to submit search for %r, skipping this cycle",
                    search_term,
                    exc_info=True,
                )
                return

            page_number = 1
            total_saved = 0
            total_cards = 0
            retries = 0
            # True only when this term genuinely ran out of pages (not when it
            # was stopped, errored out or hit a transient failure).
            finished = False
            # (cards, already known) of the last few pages, for the
            # saturated-slice check.
            recent_pages = deque(maxlen=settings.CRAWLER_SLICE_SKIP_WINDOW_PAGES)

            while True:
                # Re-checked every page, not just once at task start —
                # otherwise a "Stop Crawling" click mid-pagination has
                # no effect until this term finishes ALL its pages.
                wait_for_acceptable_load(should_stop=lambda: _should_stop_crawling(session))
                if _should_stop_crawling(session):
                    logger.info(
                        "Session #%s stopped or night window over; halting %r after page %s",
                        session_id,
                        search_term,
                        page_number - 1,
                    )
                    break

                try:
                    peek = shine_extractor.peek_candidate_cards(page)
                    plan = _plan_page(session, peek)
                    cards = _extract_with_retry(
                        page, plan.to_extract, settings.CRAWLER_CAPTURE_ELEMENTS
                    )
                except Exception:
                    retries += 1
                    logger.warning(
                        "Extraction failed on page %s for %r (attempt %s/%s)",
                        page_number,
                        search_term,
                        retries,
                        settings.CRAWLER_MAX_RETRIES_PER_PAGE,
                        exc_info=True,
                    )
                    if retries > settings.CRAWLER_MAX_RETRIES_PER_PAGE:
                        logger.error(
                            "Giving up on page %s for %r after %s retries",
                            page_number,
                            search_term,
                            retries,
                        )
                        break
                    throttle_between_pages()
                    continue

                retries = 0
                total_cards += len(peek)
                page_saved = _save_page(
                    session, search_term, page_number, page.url, plan, cards
                )
                total_saved += page_saved
                logger.info(
                    "Page %s of %r: %d cards, %d new queued, %d already known, %d no phone",
                    page_number,
                    search_term,
                    len(peek),
                    page_saved,
                    len(plan.already),
                    len(plan.no_phone),
                )

                # Mostly people we already have: move on to the next slice
                # (usually another city) instead of paging to the end.
                recent_pages.append((len(peek), len(plan.already)))
                if _slice_is_saturated(recent_pages):
                    seen = sum(c for c, _ in recent_pages)
                    known = sum(k for _, k in recent_pages)
                    logger.info(
                        "Skipping %r after page %s: %d of the last %d cards already known",
                        search_term,
                        page_number,
                        known,
                        seen,
                    )
                    finished = True
                    break

                if not shine_extractor.has_next_page(page):
                    finished = total_cards > 0 or (
                        _count_empty_attempt(session_id, search_term) >= _MAX_EMPTY_ATTEMPTS
                    )
                    break

                throttle_between_pages()
                try:
                    shine_extractor.go_to_next_page(page)
                except (TimeoutError, PlaywrightTimeoutError):
                    # Shine stops advancing at the end of a search's results
                    # (observed at page ~44-48). Past _MIN_PAGES_TO_TRUST_END
                    # pages this is treated as the natural end of the term;
                    # earlier than that it is a transient failure and the
                    # term stays eligible for another run.
                    logger.warning(
                        "Pagination stopped advancing for %r after page %s",
                        search_term,
                        page_number,
                    )
                    finished = page_number >= _MIN_PAGES_TO_TRUST_END
                    break

                if is_login_page(page):
                    raise SessionExpiredError(
                        "Shine redirected to login while paginating "
                        f"{search_term!r} (page {page_number + 1}) — saved "
                        "session has expired."
                    )

                page_number += 1

            logger.info(
                "Finished %r: %s pages, %s new candidates queued",
                search_term,
                page_number,
                total_saved,
            )
            if finished:
                _mark_term_done(session_id, search_term)
                _record_slice_finished(search_term)

    except SessionExpiredError:
        # Deliberately not retried: retrying against an expired login
        # wall would just burn CPU all night for nothing. Explicitly
        # stopping the session here is what prevents the control loop
        # from relaunching a browser against a dead login every tick:
        # with no RUNNING session left, dispatch_next_crawl and
        # tick_control_loop both become no-ops until an operator re-logs
        # in (manage.py shine_login) and starts a fresh session.
        logger.error(
            "Shine session expired during %r — stopping session #%s so it "
            "doesn't keep relaunching a browser against a dead login every "
            "tick. Re-run `manage.py shine_login` and start a new session.",
            search_term,
            session_id,
        )
        session.refresh_from_db(fields=["status"])
        if session.status == CrawlSession.Status.RUNNING:
            session.mark_completed()
        raise