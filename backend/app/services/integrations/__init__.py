"""Meeting platform integrations (Phase 3: Zoom, Teams, Google Meet).

Public submodules
-----------------
- ``zoom``: Zoom Cloud Recording API integration.
- ``teams``: Microsoft Graph (Teams) integration.
- ``google_meet``: Google Drive / Meet Recordings integration.

Each module exposes the same shape:

- ``is_configured() -> bool``
- ``list_recordings() -> list[dict]``
- ``import_recording(recording_id, meeting_title, session) -> Meeting``
- ``verify_webhook_signature(headers, body) -> bool``

All three raise :class:`IntegrationNotConfigured` from this package when
their platform-specific credentials are absent.
"""

from app.services.integrations.base import IntegrationNotConfigured

__all__ = ["IntegrationNotConfigured"]
