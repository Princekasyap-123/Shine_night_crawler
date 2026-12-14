import logging
import time
from dataclasses import dataclass

import requests
from django.conf import settings

logger = logging.getLogger(__name__)


class ExtensionSubmissionError(Exception):
    """
    Raised only for transport-level failures (network error, timeout,
    non-JSON response) — anything the ATS backend itself explicitly
    rejected comes back as a SubmissionResult instead, so callers can
    tell "couldn't reach the backend" apart from "backend said no".
    """


@dataclass(frozen=True)
class SubmissionResult:
    success: bool
    message: str
    already_exists: bool = False


def _ats_headers() -> dict:
    return {"x-api-key": settings.ATS_API_KEY, "Content-Type": "application/json"}


# ---------------------------------------------------------------------
# White Force "does this candidate already exist?" — BULK check
#
#   GET {WF_BULK_CHECK_API_URL}?mobiles[]=9109086539&mobiles[]=7762418568...
#   header: x-api-key
#   -> {"success": true, "total": N,
#       "data": [{"mobile": "9109086539", "exists": true}, ...]}
#
# One call covers up to WF_BULK_CHECK_CHUNK_SIZE (40) phones. Used for
#   - crawl-time dedup (crawler.tasks._plan_page): decide which cards are
#     worth extracting at all, and
#   - the success check (polling.tasks): a submitted phone that now
#     exists in the White Force DB means the submission landed.
# ---------------------------------------------------------------------


def _wf_bulk_check_chunk(chunk: list) -> set:
    """
    One GET for up to WF_BULK_CHECK_CHUNK_SIZE phones. Returns the subset
    that exists. Retries 429 / 5xx / network errors; raises
    ExtensionSubmissionError if it still fails, so callers decide whether
    to fail open (crawl) or retry later (polling).
    """
    last_error = "unknown error"
    for attempt in range(3):
        try:
            response = requests.get(
                settings.WF_BULK_CHECK_API_URL,
                # requests encodes a list as mobiles[]=a&mobiles[]=b&...
                params={"mobiles[]": chunk},
                headers={"x-api-key": settings.WF_API_KEY},
                timeout=settings.WF_BULK_CHECK_TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            last_error = f"request failed: {exc}"
        else:
            if response.status_code in (401, 403):
                raise ExtensionSubmissionError(
                    f"White Force API rejected the key (HTTP {response.status_code})"
                )
            if response.status_code == 429 or response.status_code >= 500:
                last_error = f"HTTP {response.status_code}"
            elif response.status_code != 200:
                raise ExtensionSubmissionError(
                    f"Bulk exists check returned HTTP {response.status_code}: "
                    f"{response.text[:150]}"
                )
            else:
                try:
                    entries = response.json()["data"]
                except (ValueError, KeyError, TypeError) as exc:
                    raise ExtensionSubmissionError(
                        "Bulk exists check returned an unreadable response: "
                        f"{response.text[:150]}"
                    ) from exc
                return {
                    str(entry.get("mobile"))
                    for entry in entries
                    if isinstance(entry, dict) and entry.get("exists")
                }
        if attempt < 2:
            time.sleep(2 * (attempt + 1))

    raise ExtensionSubmissionError(f"Bulk exists check failed after 3 attempts: {last_error}")


def wf_mobile(phone) -> str | None:
    """
    `phone` as the 10-digit mobile the bulk API accepts, or None. The API
    answers 422 for the WHOLE request if any one number has another
    length, so nothing else may ever be sent to it.
    """
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    return digits if len(digits) == 10 else None


def phones_existing_in_db(phones, strict: bool = True) -> set:
    """
    Which of `phones` already exist in the White Force candidate DB.
    Splits them into chunks of WF_BULK_CHECK_CHUNK_SIZE per API call.

    strict=True  (default; polling's success check): a failed chunk
        raises ExtensionSubmissionError, so the caller retries on the
        next tick instead of misreading an outage as "not found".
    strict=False (crawl-time dedup): a failed chunk is logged and its
        phones are treated as not-existing (fail open) — a dedup check
        that can't be answered must never block real extraction; the
        ATS still dedups on its side.
    """
    # mobile sent -> the phones (as the caller spelled them) it stands for.
    # Unusable numbers are left out: they are reported as not existing.
    spelled: dict = {}
    for phone in phones:
        mobile = wf_mobile(phone)
        if mobile:
            spelled.setdefault(mobile, set()).add(str(phone))
    unique = list(spelled)
    size = max(1, settings.WF_BULK_CHECK_CHUNK_SIZE)
    found: set = set()
    for i in range(0, len(unique), size):
        chunk = unique[i : i + size]
        try:
            found |= _wf_bulk_check_chunk(chunk)
        except ExtensionSubmissionError as exc:
            if strict:
                raise
            logger.warning(
                "Bulk exists check failed for %s phones, treating as not-existing: %s",
                len(chunk),
                exc,
            )
    return {phone for mobile in found for phone in spelled.get(mobile, ())}


def candidate_exists_in_db(phone: str) -> bool:
    return phone in phones_existing_in_db([phone])


def check_phone_exists(phone: str) -> bool:
    """
    Kept only so old imports keep working; now backed by the White Force
    bulk API (fails open). New code should call phones_existing_in_db().
    """
    if not phone:
        return False
    return phone in phones_existing_in_db([phone], strict=False)


# ---------------------------------------------------------------------
# ATS submission
# ---------------------------------------------------------------------


def _payload_for(candidate) -> dict:
    """
    {text, portal, createdBy} for one candidate. The ATS requires the
    candidate's phone number to be the first line of "text" (a resume
    with no phone on line 1 gets skipped server-side) — raw_text is the
    card's visible innerText and isn't guaranteed to start with the
    phone, so it's prepended explicitly rather than assumed.
    """
    text = candidate.raw_text
    if candidate.phone and not text.lstrip().startswith(candidate.phone):
        text = f"{candidate.phone}\n{text}"
    return {
        "text": text,
        "portal": settings.ATS_PORTAL_NAME,
        "createdBy": settings.ATS_CREATED_BY,
    }


def get_ats_queued_count() -> int | None:
    """
    GET /stats -> jobs_by_status.queued: how many jobs the ATS has
    accepted but not processed yet. Used to pace batch submission.
    Returns None when it can't be read — callers treat that as "unknown,
    don't block on it".
    """
    try:
        response = requests.get(
            settings.ATS_STATS_API_URL,
            headers=_ats_headers(),
            timeout=settings.ATS_STATS_TIMEOUT_SECONDS,
        )
        # /stats only lists statuses that currently have jobs, so an
        # empty ATS queue means the "queued" key is absent, not unknown.
        return int(response.json()["jobs_by_status"].get("queued", 0))
    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
        logger.warning("ATS /stats unreadable: %s — not pacing on it this tick", exc)
        return None


def submit_batch(candidates) -> list[SubmissionResult]:
    """
    POSTs up to 200 candidates in one call to ATS_BATCH_API_URL
    (/submit/batch) and returns one SubmissionResult per candidate, in
    the same order. Each item of the response carries its own "http"
    code and "status" (the ATS runs every item through the same intake
    as /submit): 202 queued is success, "already_parsed"/"duplicate" is
    already_exists, anything else is a per-item rejection (e.g. 422 no
    phone) and comes back as success=False.

    Raises ExtensionSubmissionError for transport-level problems (or a
    response that can't be matched to the items sent) — in which case
    the caller can't know which items were accepted.
    """
    if not candidates:
        return []
    if len(candidates) > 200:
        raise ValueError("ATS batch is capped at 200 items")

    try:
        response = requests.post(
            settings.ATS_BATCH_API_URL,
            json={"items": [_payload_for(c) for c in candidates]},
            headers=_ats_headers(),
            timeout=settings.ATS_SUBMIT_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        raise ExtensionSubmissionError(f"Batch request to ATS backend failed: {exc}") from exc

    if response.status_code == 401:
        raise ExtensionSubmissionError("ATS backend rejected the API key (401)")
    if response.status_code == 422:
        raise ExtensionSubmissionError(
            f"ATS rejected the whole batch (422, {len(candidates)} items): {response.text[:200]}"
        )

    try:
        data = response.json()
    except ValueError as exc:
        raise ExtensionSubmissionError(
            f"ATS backend returned a non-JSON response (HTTP {response.status_code})"
        ) from exc

    items = data
    if isinstance(data, dict):
        items = data.get("results", data.get("items"))
    if not isinstance(items, list) or len(items) != len(candidates):
        raise ExtensionSubmissionError(
            f"ATS batch response didn't match the {len(candidates)} items sent "
            f"(HTTP {response.status_code})"
        )

    results = []
    for candidate, item in zip(candidates, items):
        if not isinstance(item, dict):
            results.append(SubmissionResult(success=False, message="unreadable batch item"))
            continue
        http = item.get("http")
        status = item.get("status")
        if status == "queued" and http in (None, 202):
            results.append(SubmissionResult(success=True, message="queued"))
        elif status == "already_parsed" or item.get("duplicate"):
            results.append(
                SubmissionResult(success=False, message=status or "duplicate", already_exists=True)
            )
        else:
            message = str(item.get("message") or status or f"HTTP {http}")
            logger.warning("ATS backend rejected candidate %s: %s", candidate.pk, message)
            results.append(SubmissionResult(success=False, message=message))
    return results


def submit_candidate(candidate) -> SubmissionResult:
    """
    POSTs one CandidateRecord to the ATS backend (ATS_SUBMIT_API_URL —
    ats.astro-buddy.in/submit), authenticated with a plain x-api-key
    header. Payload is just {text, portal, createdBy} — the ATS does
    its own parsing from plain text server-side.

    The ATS requires the candidate's phone number to be the first line
    of "text" — _payload_for() prepends it when raw_text doesn't start
    with it.
    """
    try:
        response = requests.post(
            settings.ATS_SUBMIT_API_URL,
            json=_payload_for(candidate),
            headers=_ats_headers(),
            timeout=settings.ATS_SUBMIT_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        raise ExtensionSubmissionError(
            f"Request to ATS backend failed: {exc}"
        ) from exc

    if response.status_code == 401:
        raise ExtensionSubmissionError("ATS backend rejected the API key (401)")

    try:
        data = response.json()
    except ValueError as exc:
        raise ExtensionSubmissionError(
            f"ATS backend returned a non-JSON response (HTTP {response.status_code})"
        ) from exc

    status = data.get("status")

    # 202 {"status": "queued", "id": N} — accepted, will be parsed in
    # the background.
    if response.status_code == 202 and status == "queued":
        return SubmissionResult(success=True, message="queued")

    # 200 {"status": "already_parsed"} or {"duplicate": true, ...} —
    # the ATS has already seen this exact text/phone before. Not a
    # failure.
    if status == "already_parsed" or data.get("duplicate"):
        return SubmissionResult(success=False, message=status or "duplicate", already_exists=True)

    message = str(data.get("message") or status or f"HTTP {response.status_code}")
    logger.warning("ATS backend rejected candidate %s: %s", candidate.pk, message)
    return SubmissionResult(success=False, message=message)