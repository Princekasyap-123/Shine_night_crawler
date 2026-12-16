import logging
from datetime import timedelta

from celery import shared_task
from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from candidates.models import CandidateRecord
from submission.client import ExtensionSubmissionError, phones_existing_in_db, wf_mobile

logger = logging.getLogger(__name__)

# First check happens this long after the candidate was submitted to the
# ATS (the ATS parses in the background, so it takes a few minutes for
# the candidate to appear in the White Force DB).
VERIFY_MIN_AGE = timedelta(minutes=5)
# A submitted phone not found yet is re-checked this often.
VERIFY_RECHECK_EVERY = timedelta(minutes=3)
# After this long without ever appearing in the DB, the submission is
# treated as failed (instead of sitting in SUBMITTED forever).
VERIFY_GIVE_UP_AFTER = timedelta(minutes=60)
# 25 bulk calls of 40 phones per tick at most.
VERIFY_MAX_PER_TICK = 1000


@shared_task
def poll_submitted_candidates():
    """
    Success check, run every tick by beat. Takes SUBMITTED candidates
    that are old enough and were not checked recently, asks White Force's
    bulk get-candidate-by-mobile API (40 phones per call) which of their
    phones exist now, then:

      exists=true   -> SUCCESS
      exists=false  -> last_checked_at = now, checked again in
                       VERIFY_RECHECK_EVERY; once older than
                       VERIFY_GIVE_UP_AFTER -> FAILED

    The check is strict: if the API itself fails (e.g. a 504), nothing
    is changed and the same rows are simply retried on the next tick, so
    an outage can never mark good candidates as failed.
    """
    Status = CandidateRecord.Status
    now = timezone.now()

    rows = list(
        CandidateRecord.objects.filter(
            status=Status.SUBMITTED, submitted_at__lte=now - VERIFY_MIN_AGE
        )
        .filter(
            Q(last_checked_at__isnull=True)
            | Q(last_checked_at__lte=now - VERIFY_RECHECK_EVERY)
        )
        .exclude(phone__isnull=True)
        .exclude(phone="")
        .order_by("submitted_at")[:VERIFY_MAX_PER_TICK]
    )
    if not rows:
        return

    # A number the API can't be asked about can never be confirmed.
    unusable = {r.pk for r in rows if not wf_mobile(r.phone)}
    if unusable:
        CandidateRecord.objects.filter(pk__in=unusable, status=Status.SUBMITTED).update(
            status=Status.FAILED,
            failure_reason="phone number is not a 10-digit mobile",
            resolved_at=now,
        )
        rows = [r for r in rows if r.pk not in unusable]

    # One API call at a time, each applied on its own: a call that fails
    # leaves only its own rows for the next tick instead of discarding
    # the whole tick.
    size = max(1, settings.WF_BULK_CHECK_CHUNK_SIZE)
    for i in range(0, len(rows), size):
        _check_chunk(rows[i : i + size], now)


def _check_chunk(rows, now):
    Status = CandidateRecord.Status
    try:
        landed = phones_existing_in_db([r.phone for r in rows], strict=True)
    except ExtensionSubmissionError as exc:
        logger.warning(
            "Success check failed for %s candidates, will retry: %s", len(rows), exc
        )
        return

    CandidateRecord.objects.filter(
        pk__in=[r.pk for r in rows if r.phone in landed], status=Status.SUBMITTED
    ).update(status=Status.SUCCESS, resolved_at=now)

    missing = [r for r in rows if r.phone not in landed]
    expired = [r.pk for r in missing if r.submitted_at <= now - VERIFY_GIVE_UP_AFTER]
    CandidateRecord.objects.filter(pk__in=expired, status=Status.SUBMITTED).update(
        status=Status.FAILED,
        failure_reason="not found in White Force DB 60 min after submission",
        resolved_at=now,
    )
    CandidateRecord.objects.filter(
        pk__in=[r.pk for r in missing if r.pk not in expired]
    ).update(last_checked_at=now)

    logger.info(
        "Success check: %d landed, %d still missing, %d gave up",
        len(rows) - len(missing),
        len(missing) - len(expired),
        len(expired),
    )