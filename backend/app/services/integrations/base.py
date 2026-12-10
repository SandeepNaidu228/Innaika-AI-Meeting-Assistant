"""Base types for the meeting platform integration services.

The three integration modules (``zoom``, ``teams``, ``google_meet``) all
raise :class:`IntegrationNotConfigured` from this file when their
respective credentials are missing, so callers can use a single ``except``
clause.
"""


class IntegrationNotConfigured(RuntimeError):  # noqa: N818
    """Raised when an integration's required credentials are not set.

    The HTTP layer catches this exception and returns a 503 with a
    platform-specific error code (``ZOOM_NOT_CONFIGURED``,
    ``TEAMS_NOT_CONFIGURED``, ``GOOGLE_MEET_NOT_CONFIGURED``).
    """

    def __init__(self, platform: str, missing: list[str] | None = None) -> None:
        self.platform = platform
        self.missing = missing or []
        msg = f"{platform} integration is not configured"
        if self.missing:
            msg += f" (missing: {', '.join(self.missing)})"
        super().__init__(msg)
