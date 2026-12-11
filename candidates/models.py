from django.db import models
from django.utils import timezone

from sessions.models import CrawlSession


class CandidateRecord(models.Model):
    """
    One row per Shine card seen by the crawler. This is the single source
    of truth for a candidate's journey through the pipeline:

        queued -> submitted -> success / failed
        already_extracted   (phone already known: details never extracted)

    Written by crawler (insert), updated by submission (status=submitted),
    updated again by polling (status=success/failed + failure_reason).
    stats reads aggregates off this table, and control reads
    status=submitted counts to drive the backlog pause/resume decision.

    Note: ALREADY_EXTRACTED rows (and FAILED rows for cards with no usable
    phone) are created WITHOUT details, so their raw_text is empty by
    design. Only QUEUED / SUBMITTED / SUCCESS rows carry the card text.
    """

    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        SUBMITTED = "submitted", "Submitted"
        SUCCESS = "success", "Success"
        FAILED = "failed", "Failed"
        # Set at crawl time when the phone is already known locally or
        # exists in the White Force DB (bulk get-candidate-by-mobile
        # check). The candidate's details are not extracted and never
        # sent, so it needs its own terminal status to stay visible in
        # the dashboard.
        ALREADY_EXTRACTED = "already_extracted", "Already Extracted"

    session = models.ForeignKey(
        CrawlSession,
        on_delete=models.CASCADE,
        related_name="candidates",
    )

    # Dedup key: checked before insert so re-crawling the same Shine
    # page (or a page that appears again after pagination quirks)
    # doesn't create duplicate rows. Unique per session, not globally.
    # This is a per-card synthetic identifier (not a real profile link).
    shine_profile_url = models.URLField(max_length=1000)

    # The real Shine results page URL (with its live "?suid=<hash>")
    # this candidate was found on.
    results_page_url = models.URLField(max_length=1000, blank=True, null=True)

    email = models.CharField(max_length=255, blank=True, null=True)
    phone = models.CharField(max_length=50, blank=True, null=True)

    raw_text = models.TextField()

    # Structured DOM data captured at extraction time (only when
    # CRAWLER_CAPTURE_ELEMENTS is on).
    elements_json = models.JSONField(default=list, blank=True)
    images_json = models.JSONField(default=list, blank=True)
    files_json = models.JSONField(default=list, blank=True)

    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.QUEUED,
    )

    search_term = models.CharField(max_length=255)
    page_number = models.PositiveIntegerField()

    failure_reason = models.TextField(blank=True, null=True)

    extracted_at = models.DateTimeField(default=timezone.now)
    submitted_at = models.DateTimeField(null=True, blank=True)
    # Last time polling asked the White Force DB "did this one land yet?".
    # Used to space re-checks of SUBMITTED rows that were not found yet.
    last_checked_at = models.DateTimeField(null=True, blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["extracted_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["session", "shine_profile_url"],
                name="unique_candidate_per_session",
            )
        ]
        indexes = [
            # Matches the two real query patterns: control's backlog
            # count and the dashboard's ?session=&status= candidate
            # filter are both filtered by (session, status).
            models.Index(fields=["session", "status"]),
        ]

    def __str__(self):
        return f"CandidateRecord #{self.pk} ({self.status})"

    def mark_submitted(self):
        self.status = self.Status.SUBMITTED
        self.submitted_at = timezone.now()
        self.save(update_fields=["status", "submitted_at"])

    def mark_success(self):
        self.status = self.Status.SUCCESS
        self.resolved_at = timezone.now()
        self.save(update_fields=["status", "resolved_at"])

    def mark_failed(self, reason=""):
        self.status = self.Status.FAILED
        self.failure_reason = reason
        self.resolved_at = timezone.now()
        self.save(update_fields=["status", "failure_reason", "resolved_at"])