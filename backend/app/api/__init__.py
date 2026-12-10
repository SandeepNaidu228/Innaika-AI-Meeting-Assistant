from fastapi import APIRouter

from app.api.routes import (
    action_items,
    auth,
    chat,
    email,
    health,
    integrations_google_meet,
    integrations_teams,
    integrations_zoom,
    jira,
    jobs,
    live_meetings,
    meetings,
    notifications,
    participants,
    recording,
    search,
    speakers,
    summary,
    transcript,
    users,
    webhooks,
)


def build_router() -> APIRouter:
    api_router = APIRouter()
    api_router.include_router(auth.router)
    api_router.include_router(meetings.router)
    api_router.include_router(recording.router)
    api_router.include_router(participants.router)
    api_router.include_router(speakers.router)
    api_router.include_router(transcript.router)
    api_router.include_router(summary.router)
    api_router.include_router(action_items.router)
    api_router.include_router(jira.router)
    api_router.include_router(email.router)
    api_router.include_router(search.router)
    api_router.include_router(chat.router)
    api_router.include_router(health.router)
    api_router.include_router(jobs.router)
    # Phase 2: Users (FR-15) and Notifications read API (FR-16).
    api_router.include_router(users.router)
    api_router.include_router(notifications.router)
    # Phase 3: platform integrations + webhook receivers.
    api_router.include_router(integrations_zoom.router)
    api_router.include_router(integrations_teams.router)
    api_router.include_router(integrations_google_meet.router)
    api_router.include_router(webhooks.router)
    # Phase 8: simulated live-meeting sessions (Dashboard platform buttons).
    api_router.include_router(live_meetings.router)
    return api_router
