import logging
import re
import time
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# --- Confirmed against real Shine search-results HTML ---------------------

# Sidebar count uses a different id ("#id_candidates_count") on some page
# variants but the same number; primary selector first, fallback second.
_RESULT_COUNT_SELECTORS = (
    "strong.candidate_paginator_count",
    "#id_candidates_count",
)

# Appears twice on the page (pagination-top and pagination-bottom), both
# with identical "Page: X of Y" text — query_selector taking the first
# match is harmless here.
_PAGINATION_BAR_SELECTOR = "div.pagination.srchp"
_PAGE_TEXT_PATTERN = re.compile(r"Page:\s*(\d+)\s*of\s*(\d+)")

# The pagination bar holds two role="button" anchors (< and >). The next
# arrow is greyed out via the "cls_noclick" class when on the last page;
# it's the last of the two anchors.
_PAGINATION_ARROW_SELECTOR = "a[role='button']"
_DISABLED_ARROW_CLASS = "cls_noclick"

# Each candidate card on the advanced-search results list has an id of
# the form "cnd_div_<hash>". The attribute-prefix selector alone would
# also match nested elements that happen to share the "cnd_div_" prefix,
# so results are filtered through the same id-shape check the extension
# itself uses.
CANDIDATE_CARD_SELECTOR = "[id^='cnd_div_']"
_CANDIDATE_CARD_ID_PATTERN = re.compile(r"^cnd_div_[a-zA-Z0-9]+$")

# The phone number is already unmasked in the DOM as a data attribute —
# no reveal click needed (per the "never click reveal buttons" rule for
# this project).
_CARD_PHONE_SELECTOR = "a.srp_action_btn--viewphone[data-full-mobile], a.srp_action_btn--viewphone[data-masked]"

# Same masking heuristic content.js's looksMasked() uses: 4+ consecutive
# mask characters, or a mix of digits and mask characters in the same
# string — either means the number wasn't actually revealed.
_MASK_RUN_PATTERN = re.compile(r"[x*•●]{4,}", re.IGNORECASE)
_HAS_DIGIT_PATTERN = re.compile(r"\d")
_HAS_MASK_CHAR_PATTERN = re.compile(r"[x*•●]", re.IGNORECASE)

# Indian mobile numbers: exactly 10 digits, starting with 6-9.
_VALID_MOBILE_PATTERN = re.compile(r"^[6-9]\d{9}$")


def _looks_masked(value: str) -> bool:
    if not value:
        return True
    if _MASK_RUN_PATTERN.search(value):
        return True
    return bool(_HAS_DIGIT_PATTERN.search(value) and _HAS_MASK_CHAR_PATTERN.search(value))


# Same fixed junk-number list content.js's isPhoneIgnored() rejects —
# "8010062222" is Shine's own support/helpdesk number (not a candidate's),
# and "2147483647" is an int32-overflow placeholder value.
_NUMBERS_TO_IGNORE = ("8010062222", "2147483647")


def _is_phone_ignored(cleaned: str) -> bool:
    return any(ignored in cleaned for ignored in _NUMBERS_TO_IGNORE)


def _clean_phone(raw: str | None) -> str | None:
    """
    Normalises a raw data-full-mobile / data-masked value
    (e.g. "+91-9452946967") to a plain 10-digit mobile number, or None if
    it is masked, malformed, or a known junk number.

    Country prefixes are stripped explicitly ("91" on 12 digits, "0" on
    11 digits) rather than by blindly taking the last 10 digits, so a
    garbage value can never be silently turned into a different,
    valid-looking number.
    """
    if not raw or _looks_masked(raw):
        return None

    digits = re.sub(r"[^0-9]", "", raw)
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]

    if not _VALID_MOBILE_PATTERN.match(digits):
        return None
    if _is_phone_ignored(digits):
        return None
    return digits


# --- Search submission ------------------------------------------------
# CONFIRMED (live test): Shine's advanced search does NOT work via a
# constructible URL. Submitting a search redirects to a server-generated
# "?suid=<hash>" results URL, so the form has to actually be submitted
# each time and the resulting suid followed.
#
# Confirmed selectors (form id="id_form_advanced"):
#   - "Any of these keywords" input: #id_any_keyword. Typing text and
#     pressing Enter converts it into a tag chip but does NOT submit.
#   - Real submit button: #id_advanced_search ("Search Candidates").
_ANY_KEYWORD_INPUT_SELECTOR = "#id_any_keyword"
_SEARCH_SUBMIT_BUTTON_SELECTOR = "#id_advanced_search"

# CONFIRMED (live test): Shine renders a `<div id="tooltipOverlay">`
# first-visit overlay that intercepts pointer events, so Playwright
# refuses to click the submit button. Removed via direct DOM removal
# before clicking.
_TOOLTIP_OVERLAY_SELECTOR = "#tooltipOverlay"

# --- Card snapshot tuning ---------------------------------------------
# A real card's innerText (name, experience, salary, location, company,
# education, skills) is hundreds of characters. Anything shorter than
# this means the card has not finished rendering yet.
_MIN_CARD_TEXT_LEN = 40
_SNAPSHOT_RETRIES = 8
_SNAPSHOT_RETRY_DELAY_MS = 400

# Cards carry data-pg="<page number>". Not yet verified live that this
# is updated on pages > 1, so by default a mismatch is only logged. After
# confirming in the logs ("pg=" vs the real page number) set this to True
# to make a mismatch trigger a retry as well.
_REQUIRE_CARD_PAGE_MATCH = False


def _is_suid_url(url: str) -> bool:
    return "suid=" in url


@dataclass(frozen=True)
class PageInfo:
    current_page: int
    total_pages: int

    @property
    def has_next(self) -> bool:
        return self.current_page < self.total_pages


def _pagination_bar_text(page) -> str:
    bar = page.query_selector(_PAGINATION_BAR_SELECTOR)
    if bar is None:
        raise ValueError(
            f"Pagination bar ({_PAGINATION_BAR_SELECTOR}) not found on page "
            f"{page.url!r} — Shine's markup may have changed, or this isn't "
            "a search-results page."
        )
    return bar.inner_text()


def extract_page_info(page) -> PageInfo:
    """
    Parses "Page: X of Y" directly out of Shine's own pagination text,
    rather than computing total_pages from the result count — Shine's
    own number is the source of truth and avoids off-by-one errors
    from assumptions about page size.
    """
    match = _PAGE_TEXT_PATTERN.search(_pagination_bar_text(page))
    if not match:
        raise ValueError(
            "Could not parse 'Page: X of Y' out of pagination bar text: "
            f"{_pagination_bar_text(page)!r}"
        )
    current_page, total_pages = match.groups()
    return PageInfo(current_page=int(current_page), total_pages=int(total_pages))


def extract_result_count(page) -> int | None:
    """Total candidate count for the current search, if shown on this page."""
    for selector in _RESULT_COUNT_SELECTORS:
        el = page.query_selector(selector)
        if el is not None:
            text = el.inner_text().strip()
            if text.isdigit():
                return int(text)
    return None


def has_next_page(page) -> bool:
    bar = page.query_selector(_PAGINATION_BAR_SELECTOR)
    if bar is None:
        return False
    arrows = bar.query_selector_all(_PAGINATION_ARROW_SELECTOR)
    if not arrows:
        return False
    next_arrow = arrows[-1]
    classes = next_arrow.get_attribute("class") or ""
    return _DISABLED_ARROW_CLASS not in classes


def _dismiss_tooltip_overlay(page) -> None:
    """
    Removes Shine's `#tooltipOverlay` (a first-visit hint/promo overlay
    that intercepts pointer events) if present, so a subsequent click
    on whatever it's covering actually lands. Called right before every
    click this extractor performs. A no-op if the overlay isn't present.
    """
    page.evaluate(
        "(selector) => { const el = document.querySelector(selector); "
        "if (el) el.remove(); }",
        _TOOLTIP_OVERLAY_SELECTOR,
    )


def _current_card_ids(page) -> frozenset:
    """IDs of the candidate cards currently in the DOM (tolerates nodes
    detaching mid-read while Shine re-renders the list)."""
    ids = set()
    for card in _candidate_card_elements(page):
        try:
            card_id = card.get_attribute("id")
        except Exception:
            continue
        if card_id:
            ids.add(card_id)
    return frozenset(ids)


def _wait_for_fresh_cards(page, previous_ids: frozenset, timeout_ms: int) -> bool:
    """
    After a pagination click the "Page: X of Y" text can advance BEFORE
    Shine has finished re-rendering the candidate list (the list is
    filled by a separate client-side call). Extracting at that moment
    returns the previous page's cards, or cards that are half-replaced.

    Waits until the card set is non-empty, differs from the previous
    page's set, and stays identical across consecutive polls (i.e. the
    render has settled). Returns False on timeout; the caller decides
    what to do.
    """
    deadline = time.monotonic() + (timeout_ms / 1000)
    last_ids: frozenset | None = None
    stable_polls = 0
    while time.monotonic() < deadline:
        ids = _current_card_ids(page)
        if ids and ids != previous_ids:
            stable_polls = stable_polls + 1 if ids == last_ids else 0
            last_ids = ids
            if stable_polls >= 2:
                return True
        else:
            stable_polls = 0
            last_ids = None
        page.wait_for_timeout(300)
    return False


def go_to_next_page(page, timeout_ms: int = 30000) -> None:
    """
    Clicks the '>' pagination arrow and waits for the next page to
    actually load. Caller is responsible for checking has_next_page()
    first.

    CONFIRMED (live test): page.wait_for_load_state("networkidle") times
    out even though the page genuinely advances (most likely the aborted
    image/font/media requests in browser.py never resolve Playwright's
    "idle" heuristic). This instead polls the pagination bar's own
    "Page: X of Y" text until the page number actually advances.

    The page number advancing is NOT proof the cards have been replaced,
    so a second phase waits for the candidate list itself to change and
    settle (see _wait_for_fresh_cards).
    """
    bar = page.query_selector(_PAGINATION_BAR_SELECTOR)
    if bar is None:
        raise ValueError("Pagination bar not found; cannot go to next page.")
    arrows = bar.query_selector_all(_PAGINATION_ARROW_SELECTOR)
    if not arrows:
        raise ValueError("No pagination arrows found; cannot go to next page.")

    current_page = extract_page_info(page).current_page
    previous_ids = _current_card_ids(page)
    _dismiss_tooltip_overlay(page)
    arrows[-1].click()

    deadline = time.monotonic() + (timeout_ms / 1000)
    advanced = False
    while time.monotonic() < deadline:
        try:
            if extract_page_info(page).current_page != current_page:
                advanced = True
                break
        except ValueError:
            pass  # pagination bar momentarily detached mid-navigation
        page.wait_for_timeout(250)

    if not advanced:
        raise TimeoutError(
            f"Pagination click never advanced past page {current_page} "
            f"within {timeout_ms}ms."
        )

    if not _wait_for_fresh_cards(page, previous_ids, timeout_ms):
        logger.warning(
            "Page number advanced past %s but the candidate list did not "
            "visibly change/settle within %sms — extracting anyway; "
            "per-card checks still apply and duplicates are handled by "
            "the caller's dedup.",
            current_page,
            timeout_ms,
        )


# "Current Location" is a jQuery multiple-select widget: the real
# <select id="id_Loc_DropDownList"> is hidden and the visible list is a
# set of checkboxes inside .ms-drop. Clicking those (rather than setting
# the hidden <select>) lets Shine's own JS fill the form exactly as it
# does for a recruiter.
_LOCATION_WIDGET_SELECTOR = "li.location-tag .ms-parent.cls_location"
_LOCATION_OPENER_SELECTOR = f"{_LOCATION_WIDGET_SELECTOR} button.ms-choice"
_LOCATION_OPTION_SELECTOR = (
    f"{_LOCATION_WIDGET_SELECTOR} .ms-drop "
    "input[name='selectItemLoc_DropDownList'][value='{value}']"
)
# "Include candidates who prefer to relocate to above locations" — on by
# default. Left on, a city search also returns everyone willing to move
# there, so the city slices overlap heavily; off, each slice is only the
# candidates currently in that city.
_PREFERRED_LOCATION_CHECKBOX_SELECTOR = "#checkbox-id_prefered_location"


def _set_current_location(page, location_value: str) -> None:
    page.click(_LOCATION_OPENER_SELECTOR)
    option = page.locator(_LOCATION_OPTION_SELECTOR.format(value=location_value)).first
    option.check()
    # Close the dropdown so it does not cover the submit button.
    page.keyboard.press("Escape")
    page.click("h1", force=True)

    selected = page.evaluate(
        "() => Array.from(document.querySelectorAll('#id_Loc_DropDownList option:checked'))"
        ".map(o => o.value)"
    )
    if location_value not in selected:
        raise ValueError(
            f"Could not select location {location_value!r} in Shine's search "
            f"form (selected: {selected!r}) — the location widget may have changed."
        )

    page.evaluate(
        """(selector) => {
            const box = document.querySelector(selector);
            if (box && box.checked) {
                box.checked = false;
                box.dispatchEvent(new Event('change', {bubbles: true}));
            }
        }""",
        _PREFERRED_LOCATION_CHECKBOX_SELECTOR,
    )


# "Sort By" in the collapsed "Additional Parameters" section: "" is
# Relevance (Shine's default), "1" is Freshness. The section is hidden, so
# the value is set directly — the select is a plain form field (name="sort").
_SORT_SELECT_SELECTOR = "select[name='sort']"
_SORT_FRESHNESS_VALUE = "1"


def _set_sort_by_freshness(page) -> None:
    value = page.evaluate(
        """([selector, value]) => {
            const select = document.querySelector(selector);
            if (!select) return null;
            select.value = value;
            select.dispatchEvent(new Event('change', {bubbles: true}));
            return select.value;
        }""",
        [_SORT_SELECT_SELECTOR, _SORT_FRESHNESS_VALUE],
    )
    if value != _SORT_FRESHNESS_VALUE:
        raise ValueError(
            f"Could not set 'Sort By: Freshness' ({_SORT_SELECT_SELECTOR}) in "
            f"Shine's search form (got {value!r}) — the form may have changed."
        )


def submit_keyword_search(
    page,
    search_term: str,
    timeout_ms: int = 30000,
    location_value: str | None = None,
    sort_by_freshness: bool = False,
) -> None:
    """
    Fills in and submits the "Any of these keywords" search, waiting
    for Shine to redirect to the resulting "?suid=<hash>" results
    page. Assumes `page` is already on the advanced-search form
    (crawler/tasks.py owns navigation + login-expiry checking).

    Confirmed two-step submission: pressing Enter in the keyword field
    only commits it as a tag chip, it does not submit the form; the
    actual submit is a click on the real #id_advanced_search button.
    Raises a clear TimeoutError if the "?suid=" redirect never happens
    within timeout_ms, rather than silently treating whatever page is
    currently loaded as search results.

    With location_value set (a Shine city id, see crawler/locations.py)
    the search is limited to candidates currently in that city. If the
    city cannot be selected this raises instead of running the search
    unfiltered.

    With sort_by_freshness the results are ordered newest/most recently
    updated first instead of by relevance. Only the first ~45 pages of a
    search are reachable, and under relevance sort those pages barely
    change from night to night; under freshness they show the people who
    joined or updated since the last crawl.
    """
    if location_value:
        _set_current_location(page, location_value)
    if sort_by_freshness:
        _set_sort_by_freshness(page)

    keyword_input = page.query_selector(_ANY_KEYWORD_INPUT_SELECTOR)
    if keyword_input is None:
        raise ValueError(
            f"Search keyword input ({_ANY_KEYWORD_INPUT_SELECTOR}) not found "
            f"on {page.url!r} — Shine's advanced search form may have changed."
        )

    keyword_input.fill(search_term)
    keyword_input.press("Enter")

    submit_button = page.query_selector(_SEARCH_SUBMIT_BUTTON_SELECTOR)
    if submit_button is None:
        raise ValueError(
            f"Search submit button ({_SEARCH_SUBMIT_BUTTON_SELECTOR}) not "
            f"found on {page.url!r} — Shine's advanced search form may have "
            "changed."
        )
    _dismiss_tooltip_overlay(page)
    submit_button.click()

    # CONFIRMED (live test): page.wait_for_url() raises TimeoutError even
    # though the navigation genuinely completes (same aborted-resources
    # issue as above). Polling page.url directly sidesteps Playwright's
    # navigation/load-state machinery.
    deadline = time.monotonic() + (timeout_ms / 1000)
    while time.monotonic() < deadline:
        if _is_suid_url(page.url):
            break
        page.wait_for_timeout(250)
    else:
        raise TimeoutError(
            f"Search for {search_term!r} never redirected to a '?suid=' "
            f"results page within {timeout_ms}ms (stuck at {page.url!r})."
        )

    # CONFIRMED (live test): the URL reaching "?suid=" only means the
    # server-side redirect happened — Shine still renders the actual
    # candidate list via a separate client-side call afterward. Wait for
    # either the pagination bar or a candidate card to actually appear.
    # A genuinely empty result set will just hit this timeout and return
    # anyway (a legitimate outcome), but it's logged.
    while time.monotonic() < deadline:
        if page.query_selector(_PAGINATION_BAR_SELECTOR) is not None or (
            page.query_selector(CANDIDATE_CARD_SELECTOR) is not None
        ):
            return
        page.wait_for_timeout(250)

    logger.warning(
        "Search for %r reached a '?suid=' results page but neither the "
        "pagination bar nor any candidate card appeared within %sms — "
        "proceeding anyway; this term may genuinely have zero results, "
        "or the results are just still loading.",
        search_term,
        timeout_ms,
    )


def _candidate_card_elements(page):
    cards = page.query_selector_all(CANDIDATE_CARD_SELECTOR)
    result = []
    for card in cards:
        try:
            if _CANDIDATE_CARD_ID_PATTERN.match(card.get_attribute("id") or ""):
                result.append(card)
        except Exception:
            continue  # node detached while Shine was re-rendering
    return result


def extract_candidate_card_id(card_element) -> str:
    """The "cnd_div_<hash>" id itself — a stable per-candidate identity."""
    return card_element.get_attribute("id")


def extract_candidate_card_phone(card_element) -> str | None:
    """
    Reads the phone number straight out of the card's own DOM
    attribute — never clicks anything. Prefers data-full-mobile; falls
    back to data-masked only if that value itself turns out not to be
    masked.

    Kept for backwards compatibility; the crawl path now uses
    peek_candidate_cards() / the atomic card snapshot instead.
    """
    phone_element = card_element.query_selector(_CARD_PHONE_SELECTOR)
    if phone_element is None:
        return None

    for attribute in ("data-full-mobile", "data-masked"):
        cleaned = _clean_phone(phone_element.get_attribute(attribute))
        if cleaned:
            return cleaned

    return None


# --- Step 1 of a page: peek (card ids + phones only, no text) ----------
# One in-page call returns every card's id and phone attributes. The
# crawler uses this to decide, BEFORE extracting any details, which
# candidates are already known (local DB / White Force DB) and which are
# new and worth extracting.
_PEEK_JS = """
(selector) => Array.from(document.querySelectorAll(selector)).map((card) => {
  const a = card.querySelector("a.srp_action_btn--viewphone");
  return {
    id: card.id,
    cid: a ? a.getAttribute("data-candidate-id") : null,
    full: a ? a.getAttribute("data-full-mobile") : null,
    masked: a ? a.getAttribute("data-masked") : null,
  };
})
"""


def _peek_rows(page) -> list:
    raw = page.evaluate(_PEEK_JS, CANDIDATE_CARD_SELECTOR)
    return [r for r in raw if _CANDIDATE_CARD_ID_PATTERN.match(r.get("id") or "")]


def peek_candidate_cards(page, settle_timeout_ms: int = 4000) -> list[tuple[str, str | None]]:
    """
    Returns (card_id, phone) for every candidate card on the current
    page, in DOM order, WITHOUT reading card text.

    Waits briefly until the list has settled (same card ids on two
    consecutive polls and each phone anchor belonging to its own card).
    Cards that still have no phone anchor after that are scrolled into
    view once and re-read, in case Shine renders them lazily; whatever
    still has no usable phone is reported with phone=None.
    """
    deadline = time.monotonic() + settle_timeout_ms / 1000
    last_ids = None
    stable = 0
    rows: list = []
    while True:
        rows = _peek_rows(page)
        ids = tuple(r["id"] for r in rows)
        stable = stable + 1 if ids == last_ids else 0
        last_ids = ids
        ready = all(r["cid"] and r["id"] == f"cnd_div_{r['cid']}" for r in rows)
        if rows and stable >= 1 and (ready or stable >= 3):
            break
        if time.monotonic() >= deadline:
            break
        page.wait_for_timeout(300)

    missing = [r["id"] for r in rows if not r["cid"]]
    if missing:
        for card_id in missing:
            try:
                el = page.query_selector(f"[id='{card_id}']")
                if el is not None:
                    el.scroll_into_view_if_needed(timeout=2000)
            except Exception:
                continue
        page.wait_for_timeout(500)
        rows = _peek_rows(page)

    return [
        (r["id"], _clean_phone(r["full"]) or _clean_phone(r["masked"])) for r in rows
    ]


# --- Step 2 of a page: extract details for the wanted cards ------------
# One round trip that reads everything about a card at the same instant.
# Previously the id, the phone and the text were separate Playwright
# calls; if Shine re-rendered the card in between, a record could end up
# with one candidate's text and another's phone, or with empty text.
# "cid" is the phone anchor's own data-candidate-id, which must equal the
# card's id hash — a cheap integrity check that the DOM was not
# mid-update when it was read.
_CARD_SNAPSHOT_JS = """
(card) => {
  const a = card.querySelector("a.srp_action_btn--viewphone");
  return {
    id: card.id,
    pg: parseInt(card.getAttribute("data-pg") || "0", 10),
    text: card.innerText || "",
    full: a ? a.getAttribute("data-full-mobile") : null,
    masked: a ? a.getAttribute("data-masked") : null,
    cid: a ? a.getAttribute("data-candidate-id") : null,
  };
}
"""


def _snapshot_card(page, card, expected_page: int | None = None) -> dict | None:
    """
    Returns a consistent snapshot of one card, retrying while the card
    is still rendering. Returns None (after logging why) if it never
    became consistent — the caller must skip such a card rather than
    submit it with empty text or a mismatched phone.

    A snapshot is accepted only if:
      - the card text is long enough to be a real rendered card;
      - if a phone anchor exists, its data-candidate-id matches the
        card's own id (DOM not mid-update);
      - (optional, _REQUIRE_CARD_PAGE_MATCH) data-pg matches the page
        the pagination bar says we are on.
    A card with no phone anchor at all is accepted after a couple of
    attempts (phone simply stays None).
    """
    last_reason = "unknown"
    for attempt in range(_SNAPSHOT_RETRIES):
        try:
            card.scroll_into_view_if_needed(timeout=2000)
            snap = card.evaluate(_CARD_SNAPSHOT_JS)
        except Exception as exc:
            last_reason = f"snapshot call failed: {exc!r}"
            page.wait_for_timeout(_SNAPSHOT_RETRY_DELAY_MS)
            continue

        text_len = len((snap.get("text") or "").strip())
        cid = snap.get("cid")

        if text_len < _MIN_CARD_TEXT_LEN:
            last_reason = f"card text too short ({text_len} chars) — not rendered yet"
        elif cid and snap.get("id") != f"cnd_div_{cid}":
            last_reason = (
                f"card id {snap.get('id')!r} does not match phone anchor "
                f"candidate id {cid!r} — DOM mid-update"
            )
        elif not cid and attempt < 2:
            last_reason = "phone anchor not present yet"
        elif (
            _REQUIRE_CARD_PAGE_MATCH
            and expected_page is not None
            and snap.get("pg") != expected_page
        ):
            last_reason = (
                f"card data-pg={snap.get('pg')} but page is {expected_page} "
                "— stale card from previous page"
            )
        else:
            return snap

        page.wait_for_timeout(_SNAPSHOT_RETRY_DELAY_MS)

    try:
        card_id = card.get_attribute("id")
    except Exception:
        card_id = "?"
    logger.warning(
        "Card %s never became consistent after %s attempts: %s",
        card_id,
        _SNAPSHOT_RETRIES,
        last_reason,
    )
    return None


# CONFIRMED (live test against the real extension backend's own server
# logs): the backend's structuring is built around the "elements" array
# (a structured per-element DOM walk) as its real signal. This is
# content.js's buildPageElementsArray() / buildImagesArray() /
# buildFilesArray() logic, ported verbatim and run live in-page via
# Playwright's evaluate() so the output is byte-for-byte what the real
# extension would have produced. Only used when capture_structured is on.
_BUILD_STRUCTURED_DATA_JS = """
(cardElement) => {
    function isElementActuallyVisible(el) {
        if (el.offsetWidth === 0 && el.offsetHeight === 0) return false;
        const cs = window.getComputedStyle(el);
        if (cs.display === "none" || cs.visibility === "hidden" || cs.opacity === "0") return false;
        return true;
    }

    function isInsideBlockedContainer(el) {
        const blockedContainerSelectors = ["header", "nav", "footer", "#wf-status-panel", ".react-pdf__Page__textContent"];
        return blockedContainerSelectors.some(function (selector) {
            return el.closest(selector) !== null;
        });
    }

    function buildElementTreePath(pageElement) {
        const pathNodes = [];
        let current = pageElement;
        while (current && current.tagName && current.tagName.toLowerCase() !== "body") {
            const tagName = current.tagName.toLowerCase();
            const classValue = current.getAttribute("class");
            const classes = classValue ? classValue.split(" ").map(function (c) { return c.trim(); }).filter(function (c) { return c !== ""; }) : [];
            const stableClass = classes.filter(function (c) { return !/\\d/.test(c) && c.length >= 6; }).reduce(function (longest, c) { return c.length > longest.length ? c : longest; }, "");
            let nodeKey;
            if (stableClass) {
                nodeKey = tagName + "." + stableClass;
            } else {
                const parent = current.parentElement;
                const siblings = parent ? Array.from(parent.children).filter(function (c) { return c.tagName === current.tagName; }) : [];
                const index = siblings.indexOf(current);
                nodeKey = siblings.length > 1 ? tagName + "[" + index + "]" : tagName;
            }
            pathNodes.unshift(nodeKey);
            current = current.parentElement;
        }
        return pathNodes.join(" > ");
    }

    function buildElementSiblings(pageElement) {
        const parent = pageElement.parentElement;
        if (!parent) return { prev: null, next: null };
        const children = Array.from(parent.children);
        const selfIndex = children.indexOf(pageElement);
        const prevElement = selfIndex > 0 ? children[selfIndex - 1] : null;
        const nextElement = selfIndex < children.length - 1 ? children[selfIndex + 1] : null;
        function describeSibling(sibling) {
            if (!sibling) return null;
            const tagName = sibling.tagName.toLowerCase();
            const classValue = sibling.getAttribute("class");
            const classes = classValue ? classValue.split(" ").map(function (c) { return c.trim(); }).filter(function (c) { return c !== ""; }) : [];
            const id = sibling.getAttribute("id") || null;
            const directText = Array.from(sibling.childNodes)
                .filter(function (n) { return n.nodeType === Node.TEXT_NODE; })
                .map(function (n) { return n.textContent.trim(); })
                .filter(function (t) { return t !== ""; })
                .join(" ") || null;
            return { tag: tagName, classes: classes, id: id, text: directText };
        }
        return { prev: describeSibling(prevElement), next: describeSibling(nextElement) };
    }

    function collectAriaValues() {
        const allElements = document.querySelectorAll("*");
        const ariaAttributeNames = ["aria-label", "aria-describedby", "aria-labelledby", "aria-placeholder", "aria-roledescription", "aria-valuetext"];
        const allAriaValues = [];
        allElements.forEach(function (pageElement) {
            ariaAttributeNames.forEach(function (ariaAttributeName) {
                const ariaValue = pageElement.getAttribute(ariaAttributeName);
                if (ariaValue) allAriaValues.push(ariaValue.trim().toLowerCase());
            });
        });
        return allAriaValues;
    }

    function isAriaValueUnique(ariaValue, allAriaValues) {
        const normalizedValue = ariaValue.trim().toLowerCase();
        return allAriaValues.filter(function (value) { return value === normalizedValue; }).length === 1;
    }

    function buildElementAttributes(pageElement, allAriaValues) {
        const attributesArray = [];
        const rawAttributes = pageElement.attributes;
        for (let i = 0; i < rawAttributes.length; i++) {
            const currentAttribute = rawAttributes[i];
            const attributeName = currentAttribute.name;
            let attributeValue = currentAttribute.value;
            if (attributeName === "class") {
                attributeValue = currentAttribute.value.split(" ").filter(function (c) { return c.trim() !== ""; });
            }
            const attributeObject = { attributeName: attributeName, value: attributeValue };
            if (attributeName.startsWith("aria-")) {
                attributeObject.isUnique = isAriaValueUnique(currentAttribute.value, allAriaValues);
            }
            attributesArray.push(attributeObject);
        }
        return attributesArray;
    }

    function buildPageElementsArray(rootElement) {
        const allPageElements = rootElement ? rootElement.querySelectorAll("*") : document.querySelectorAll("*");
        const allAriaValues = collectAriaValues();
        const extractedElementsArray = [];
        const treePathCounters = {};
        const blockedTagTypes = new Set(["script", "style", "noscript", "head", "html", "body", "meta", "link", "svg", "path", "br", "hr", "iframe", "canvas", "header", "nav", "footer", "mark", "title"]);
        let globalElementIndex = 0;
        allPageElements.forEach(function (pageElement) {
            if (!blockedTagTypes.has(pageElement.tagName.toLowerCase()) && !isInsideBlockedContainer(pageElement) && isElementActuallyVisible(pageElement)) {
                const directTextContent = Array.from(pageElement.childNodes)
                    .filter(function (n) { return n.nodeType === Node.TEXT_NODE; })
                    .map(function (n) { return n.textContent.trim(); })
                    .filter(function (t) { return t !== ""; })
                    .join(" ");
                if (directTextContent !== "") {
                    const treePath = buildElementTreePath(pageElement);
                    const occurrenceIndex = treePathCounters[treePath] || 0;
                    treePathCounters[treePath] = occurrenceIndex + 1;
                    extractedElementsArray.push({
                        globalIndex: globalElementIndex,
                        tagType: pageElement.tagName.toLowerCase(),
                        text: directTextContent,
                        attributes: buildElementAttributes(pageElement, allAriaValues),
                        treePath: treePath,
                        occurrenceIndex: occurrenceIndex,
                        siblings: buildElementSiblings(pageElement)
                    });
                    globalElementIndex++;
                }
            }
        });
        return extractedElementsArray;
    }

    function buildImagesArray(rootElement) {
        const allImages = rootElement ? rootElement.querySelectorAll("img") : document.querySelectorAll("img");
        const imagesResult = [];
        allImages.forEach(function (imgElement) {
            if (isInsideBlockedContainer(imgElement)) return;
            if (!isElementActuallyVisible(imgElement)) return;
            const src = imgElement.getAttribute("src") || imgElement.getAttribute("data-src") || null;
            if (!src) return;
            imagesResult.push({ src: src, alt: imgElement.getAttribute("alt") || null, treePath: buildElementTreePath(imgElement) });
        });
        return imagesResult;
    }

    function buildFilesArray(rootElement) {
        const allAnchors = rootElement ? rootElement.querySelectorAll("a[href]") : document.querySelectorAll("a[href]");
        const filesResult = [];
        const fileExtensions = [".pdf", ".doc", ".docx", ".txt", ".rtf"];
        const fileKeywords = ["resume", "cv", "download", "attachment"];
        allAnchors.forEach(function (anchorElement) {
            if (isInsideBlockedContainer(anchorElement)) return;
            if (!isElementActuallyVisible(anchorElement)) return;
            const href = anchorElement.getAttribute("href") || "";
            const text = (anchorElement.innerText || "").trim().toLowerCase();
            const isFileExtension = fileExtensions.some(function (ext) { return href.toLowerCase().includes(ext); });
            const isFileKeyword = fileKeywords.some(function (kw) { return text.includes(kw) || href.toLowerCase().includes(kw); });
            if (!isFileExtension && !isFileKeyword) return;
            filesResult.push({ href: href, text: anchorElement.innerText.trim() || null, treePath: buildElementTreePath(anchorElement) });
        });
        return filesResult;
    }

    return {
        elements: buildPageElementsArray(cardElement),
        images: buildImagesArray(cardElement),
        files: buildFilesArray(cardElement)
    };
}
"""


def extract_candidate_cards_html(
    page,
    capture_structured: bool = False,
    only_card_ids: set | None = None,
) -> list[tuple[str, str | None, str, list, list, list]]:
    """
    Returns (card_id, phone, raw_text, elements, images, files) for the
    candidate cards on the current page, in DOM order. When
    `only_card_ids` is given, only those cards are read (the crawler
    passes the ones whose phone is not already known).

    "rawText" is the card's innerText (name, experience, salary,
    location, current/previous company, education, skills) — NOT its
    outerHTML. elements/images/files are the structured DOM data
    _BUILD_STRUCTURED_DATA_JS produces, only when capture_structured is
    set (empty lists otherwise).

    Each card is read as ONE atomic snapshot (id + text + phone in a
    single in-page call) and only accepted once it is consistent: text
    fully rendered, phone anchor belonging to the same card. A card
    that never becomes consistent is skipped and logged — it is NEVER
    returned with empty text, so empty/mismatched records cannot reach
    submission from here.

    Each card is extracted independently, inside its own try/except —
    one card throwing (a detached DOM node, a JS error in the
    structured-data walk) is skipped and logged; every other card on the
    page is still returned.
    """
    try:
        expected_page = extract_page_info(page).current_page
    except Exception:
        expected_page = None

    results = []
    skipped = 0
    for card in _candidate_card_elements(page):
        if only_card_ids is not None:
            try:
                if card.get_attribute("id") not in only_card_ids:
                    continue
            except Exception:
                continue
        try:
            snap = _snapshot_card(page, card, expected_page)
            if snap is None:
                skipped += 1
                continue

            card_id = snap["id"]
            phone = _clean_phone(snap.get("full")) or _clean_phone(snap.get("masked"))
            raw_text = snap["text"]
            structured = (
                card.evaluate(_BUILD_STRUCTURED_DATA_JS)
                if capture_structured
                else {"elements": [], "images": [], "files": []}
            )
        except Exception:
            skipped += 1
            logger.warning(
                "Skipping one candidate card that failed to extract "
                "(page otherwise continues normally)",
                exc_info=True,
            )
            continue

        logger.info(
            "card=%s pg=%s text_len=%d phone=%s",
            card_id,
            snap.get("pg"),
            len(raw_text),
            phone,
        )
        results.append(
            (
                card_id,
                phone,
                raw_text,
                structured["elements"],
                structured["images"],
                structured["files"],
            )
        )

    if skipped:
        logger.warning(
            "Page %s: %d card(s) skipped (never rendered consistently), "
            "%d extracted.",
            expected_page,
            skipped,
            len(results),
        )
    return results