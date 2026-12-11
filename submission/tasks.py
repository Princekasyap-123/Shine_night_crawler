import logging

from celery import shared_task
from django.conf import settings
from django.utils import timezone

from candidates.models import CandidateRecord
from sessions.models import CrawlSession
from submission.client import (
    ExtensionSubmissionError,
    get_ats_queued_count,
    submit_batch,
)

logger = logging.getLogger(__name__)

# A real Shine card's text is hundreds of characters. Anything shorter
# was never extracted properly and must not be sent to the ATS (the ATS
# would otherwise receive just the phone number and mark that phone as
# "already parsed" forever).
_MIN_TEXT_LEN = 40


@shared_task(time_limit=1800, soft_time_limit=1740)
def auto_submit_queued_candidates():
    """
    Scheduled automatic submission (every AUTO_SUBMIT_INTERVAL_SECONDS):
    sends ONE batch of up to AUTO_SUBMIT_BATCH_SIZE (50) oldest QUEUED
    candidates to the ATS's /submit/batch per tick, paced to the ATS's
    own throughput rather than to our crawl speed.

    Pacing: before the batch, the ATS's GET /stats is read and the tick
    is skipped while jobs_by_status.queued is above
    AUTO_SUBMIT_ATS_BACKLOG_MAX (500) — the ATS's retry delays grow
    with its queue, so piling more on only slows it down. Whatever the
    crawler extracts faster than that simply stays QUEUED locally for
    the operator to send manually from the dashboard afterwards;
    crawling is not slowed down for it (see CRAWL_PAUSE_ON_BACKLOG).

    Only QUEUED rows are picked up, never FAILED ones, so a
    permanently-broken candidate (e.g. missing phone) can't retry itself
    forever unattended. Deliberately does not check is_paused, and
    keeps running for a session whose crawling has already stopped
    (NIGHT_END_HOUR) but hasn't been completed yet
    (SUBMISSION_END_HOUR). Whether a submitted candidate actually landed
    is decided later by polling.tasks (bulk White Force exists check,
    starting 5 minutes after submission).
    """
    sessions = list(CrawlSession.objects.filter(status=CrawlSession.Status.RUNNING))
    if not sessions:
        return

    ats_queued = get_ats_queued_count()
    if ats_queued is not None and ats_queued > settings.AUTO_SUBMIT_ATS_BACKLOG_MAX:
        logger.info(
            "ATS backlog is %s (> %s), skipping this submit tick",
            ats_queued,
            settings.AUTO_SUBMIT_ATS_BACKLOG_MAX,
        )
        return

    for session in sessions:
        queued_count = session.candidates.filter(status=CandidateRecord.Status.QUEUED).count()
        if not queued_count or queued_count < settings.AUTO_SUBMIT_QUEUE_THRESHOLD:
            continue

        candidate_ids = list(
            session.candidates.filter(status=CandidateRecord.Status.QUEUED)
            .order_by("extracted_at")
            .values_list("id", flat=True)[: settings.AUTO_SUBMIT_BATCH_SIZE]
        )
        logger.info(
            "Session #%s: auto-submitting batch of %s (local queue was %s, ATS queue %s)",
            session.pk,
            len(candidate_ids),
            queued_count,
            ats_queued,
        )
        _submit_batch(candidate_ids)


def _claim(candidate_id, statuses) -> bool:
    """
    Atomically flips one candidate to SUBMITTED. A single UPDATE ...
    WHERE status IN (...) rather than a read-then-write: two overlapping
    submitters (double-click, two tabs, manual + automatic) can
    otherwise both read status=queued before either writes and both
    POST the same candidate. Only the caller whose UPDATE matches a row
    proceeds. Works on SQLite too, unlike select_for_update().
    """
    return bool(
        CandidateRecord.objects.filter(pk=candidate_id, status__in=statuses).update(
            status=CandidateRecord.Status.SUBMITTED,
            submitted_at=timezone.now(),
            failure_reason=None,
        )
    )


def _submit_batch(candidate_ids, statuses=(CandidateRecord.Status.QUEUED,)) -> bool:
    """
    Claims each id (only rows in one of `statuses`) and sends the claimed
    ones in a single submit_batch() call, then applies each item's own
    result.

    Candidates whose raw_text is empty / too short are marked FAILED and
    never sent.

    If the call fails as a whole (ATS down, bad key, response that can't
    be matched to the items), the claimed rows are put back to the status
    they had and False is returned, so they can be retried — marking 50
    candidates FAILED because of one blip would leave them stranded.
    """
    previous = {
        row["id"]: row
        for row in CandidateRecord.objects.filter(pk__in=candidate_ids).values(
            "id", "status", "submitted_at", "failure_reason"
        )
    }
    claimed_ids = [
        cid
        for cid in candidate_ids
        if cid in previous
        and previous[cid]["status"] in statuses
        and _claim(cid, [previous[cid]["status"]])
    ]
    if not claimed_ids:
        return True

    by_id = CandidateRecord.objects.in_bulk(claimed_ids)
    claimed = [by_id[cid] for cid in claimed_ids if cid in by_id]

    candidates = []
    for candidate in claimed:
        if len((candidate.raw_text or "").strip()) < _MIN_TEXT_LEN:
            candidate.mark_failed(reason="raw_text empty or too short; not sent to ATS")
            logger.warning("Candidate %s has no usable raw_text, not sending", candidate.pk)
        else:
            candidates.append(candidate)
    if not candidates:
        return True

    try:
        results = submit_batch(candidates)
    except ExtensionSubmissionError as exc:
        logger.warning("Batch submission failed, restoring %s candidates: %s", len(candidates), exc)
        for candidate in candidates:
            before = previous[candidate.pk]
            CandidateRecord.objects.filter(
                pk=candidate.pk, status=CandidateRecord.Status.SUBMITTED
            ).update(
                status=before["status"],
                submitted_at=before["submitted_at"],
                failure_reason=before["failure_reason"],
            )
        return False

    for candidate, result in zip(candidates, results):
        # already_exists: the ATS has seen this one before — not a
        # failure; it stays SUBMITTED and polling confirms it is in the DB.
        if not (result.success or result.already_exists):
            candidate.mark_failed(reason=result.message)
    return True


# What the dashboard's manual send may (re)send: FAILED is included so a
# transient backend hiccup doesn't strand a candidate permanently.
MANUAL_STATUSES = (CandidateRecord.Status.QUEUED, CandidateRecord.Status.FAILED)
_MANUAL_MAX_ATTEMPTS = 5


@shared_task
def submit_selected_candidates(candidate_ids, attempt=1):
    """
    Background half of the manual send, for selections bigger than one
    batch: sends one batch, then re-queues itself for the rest, so it is
    paced like auto-submit (same batch size, interval and ATS backlog
    limit) and never holds the submit worker while waiting. A batch that
    fails as a whole is retried up to _MANUAL_MAX_ATTEMPTS times; after
    that the remaining rows are left as they were, to be sent again.
    """
    size = settings.AUTO_SUBMIT_BATCH_SIZE
    delay = settings.AUTO_SUBMIT_INTERVAL_SECONDS

    ats_queued = get_ats_queued_count()
    if ats_queued is not None and ats_queued > settings.AUTO_SUBMIT_ATS_BACKLOG_MAX:
        logger.info("Manual send waiting: ATS backlog is %s", ats_queued)
        submit_selected_candidates.apply_async((candidate_ids, attempt), countdown=delay)
        return

    if _submit_batch(candidate_ids[:size], MANUAL_STATUSES):
        remaining, attempt = candidate_ids[size:], 1
    elif attempt < _MANUAL_MAX_ATTEMPTS:
        remaining, attempt = candidate_ids, attempt + 1
    else:
        logger.error(
            "Manual send gave up after %s attempts, %s candidates not sent",
            attempt,
            len(candidate_ids),
        )
        return

    if remaining:
        submit_selected_candidates.apply_async((remaining, attempt), countdown=delay)