from django.conf import settings
from rest_framework.response import Response
from rest_framework.views import APIView

from candidates.models import CandidateRecord
from submission.tasks import MANUAL_STATUSES, _submit_batch, submit_selected_candidates


class SubmitCandidatesView(APIView):
    """
    Manual, on-demand submission for a specific set of candidate ids —
    backs the dashboard's "Send to API" button. Candidates also get
    submitted automatically (see
    submission.tasks.auto_submit_queued_candidates), but only QUEUED
    ones; this is the only way to (re)send a FAILED row, or to send
    leftovers once the session has ended.

    A selection that fits in one batch is sent right away so the
    dashboard can show each result. A bigger one is handed to the submit
    worker (202): sending hundreds of rows inside the web request runs
    past the web server's timeout. Both use _submit_batch(), which
    atomically claims each candidate, so overlapping sends can't submit
    the same one twice.
    """

    def post(self, request):
        candidate_ids = request.data.get("candidate_ids") or []
        if not isinstance(candidate_ids, list) or not candidate_ids:
            return Response(
                {"detail": "candidate_ids must be a non-empty list."}, status=400
            )
        try:
            candidate_ids = list(dict.fromkeys(int(i) for i in candidate_ids))
        except (TypeError, ValueError):
            return Response({"detail": "candidate_ids must be integers."}, status=400)

        if len(candidate_ids) > settings.AUTO_SUBMIT_BATCH_SIZE:
            try:
                submit_selected_candidates.delay(candidate_ids)
            except Exception as exc:  # broker unreachable
                return Response(
                    {"detail": f"Could not queue the send, is Redis running? ({exc})"},
                    status=503,
                )
            return Response({"background": len(candidate_ids), "results": []}, status=202)

        if not _submit_batch(candidate_ids, MANUAL_STATUSES):
            return Response(
                {"detail": "Could not reach the ATS; nothing was changed. Try again."},
                status=502,
            )

        rows = CandidateRecord.objects.in_bulk(candidate_ids)
        results = []
        for candidate_id in candidate_ids:
            candidate = rows.get(candidate_id)
            results.append(
                {
                    "id": candidate_id,
                    "status": candidate.status if candidate else "not_found",
                    "failure_reason": candidate.failure_reason if candidate else None,
                }
            )

        return Response({"results": results})
