"""Errors shared by the backends, the limiter and the coordinator.

No Home Assistant imports.
"""


class CkwError(Exception):
    """Base class for everything this integration raises about CKW."""


class CkwAuthError(CkwError):
    """The login session is gone; the user has to sign in again."""


class CkwUnauthorizedError(CkwError):
    """A data request was answered with 401.

    The access token may simply have expired. The backend refreshes it once and
    retries before giving up with CkwAuthError.
    """


class CkwForbiddenError(CkwError):
    """CKW answered 403. The limiter opens the circuit breaker on this."""


class CkwRetryableError(CkwError):
    """A failure worth retrying later, optionally with a server-given delay."""

    def __init__(self, message: str = "", *, retry_after: float | None = None) -> None:
        """Store the delay in seconds the server asked for, if any."""
        super().__init__(message)
        self.retry_after = retry_after


class CkwRateLimitedError(CkwRetryableError):
    """CKW answered 429 (quota exceeded)."""


class CkwTransientError(CkwRetryableError):
    """Server error (5xx), 408, timeout or connection problem."""


class CkwNotSentError(CkwTransientError):
    """No connection to CKW could be made, so the request never left.

    Retried and counted as a failure like any transient error, but it does
    not use up the 24-hour budget of data requests.
    """


class CkwResponseTooBigError(CkwError):
    """CKW refused the request because the date range is too large."""


class CkwApiError(CkwError):
    """Any other unexpected answer (other 4xx, unparsable payload)."""


class CkwThrottledError(CkwError):
    """The limiter refused to send a request. Nothing went to CKW."""

    def __init__(self, message: str, *, retry_at: float) -> None:
        """Store the wall-clock time (epoch seconds) at which to try again."""
        super().__init__(message)
        self.retry_at = retry_at


class DailyCapReachedError(CkwThrottledError):
    """The rolling 24 h request budget is used up."""


class CircuitOpenError(CkwThrottledError):
    """The circuit breaker is open after a 403, a quota hit or repeated failures."""


class CkwLoginError(CkwError):
    """The interactive portal login (method B) could not go on.

    `message` is the text CKW's login page showed, if it showed one. It is
    meant for the user and contains no secret. `page_id` names the page the
    login ended on.
    """

    def __init__(
        self,
        reason: str = "",
        *,
        message: str | None = None,
        page_id: str | None = None,
    ) -> None:
        """Store what the login page said."""
        super().__init__(reason)
        self.message = message
        self.page_id = page_id


class CkwLoginRejectedError(CkwLoginError):
    """CKW showed the same step again: wrong password or wrong code."""


class CkwLoginExpiredError(CkwLoginError):
    """The login attempt timed out at CKW; it has to start from the beginning."""


class CkwLoginUnexpectedError(CkwLoginError):
    """CKW showed a page this integration does not know how to answer."""
