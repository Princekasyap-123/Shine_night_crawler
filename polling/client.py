from submission.client import ExtensionSubmissionError, phones_existing_in_db


class PollingRequestError(Exception):
    """Transport-level failure only — mirrors ExtensionSubmissionError."""


def existing_phones(phones) -> set:
    """
    Which of these phones the White Force DB already has (see
    submission.client.phones_existing_in_db). A phone in the result
    means its candidate landed; one missing may still be parsing, so the
    caller just tries again on the next tick. Network/429/5xx problems
    raise PollingRequestError so an outage is never mistaken for "not
    found".
    """
    try:
        return phones_existing_in_db(phones)
    except ExtensionSubmissionError as exc:
        raise PollingRequestError(str(exc)) from exc
