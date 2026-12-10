"""Phase 2 acceptance tests.

This file covers the four Phase 2 acceptance criteria from spec §11.2
that the builder's existing test suite (test_deadlines.py,
test_fr15_users.py, test_notifications.py) does not fully pin:

- AC #8: ``services/deadlines.py`` coverage
    The existing 25-case suite covers the *minimum* required set. We add
    edge cases and a few additional patterns the spec implies:
    Q2/Q3 quarters, "Q1" with no year, "in 2 months", "next Saturday",
    bare weekday when today IS the target weekday, whitespace input,
    multiple weekday names.

- AC #9: ``POST /api/users`` validation
    The spec says "400 on missing name/email". The existing tests
    document the 422 (Pydantic) path; we pin the 400 path (whitespace
    values) and the PATCH/DELETE edge cases that the existing suite
    does not exercise.

- AC #10: per-assignee hook
    The existing suite calls the hook but never verifies the function
    signature, never confirms it is not wired into the pipeline, and
    never documents the contract "one Notification row per attempt".

- AC #11: SMTP failure isolation
    The existing suite tests two-recipient isolation. We pin the
    behaviour with three recipients and a more explicit ordering
    assertion, and we also test the JIRA-link-in-body contract.
"""

from __future__ import annotations

import inspect
import io
from datetime import date

import pytest
from sqlalchemy import select

from app.db import get_session_factory
from app.models import (
    ActionItem,
    JiraLink,
    Meeting,
    MeetingStatus,
    NotificationKind,
    NotificationStatus,
    User,
)
from app.services import emailer as emailer_module
from app.services.deadlines import parse_deadline
from app.services.notifications import send_per_assignee_emails

# Wednesday 2026-07-22 is the canonical "today" for the deadline tests
# so weekday arithmetic is predictable.
REF = date(2026, 7, 22)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _wav_bytes() -> bytes:
    return (
        b"RIFF$\x00\x00\x00WAVEfmt "
        b"\x10\x00\x00\x00\x01\x00\x01\x00\x00\x04\x00\x00"
        b"\x00\x02\x00\x10\x00data"
        + b"\x00" * 4096
    )


async def _create_meeting_with_transcript(client) -> str:
    files = {
        "file": (
            "sample.wav",
            io.BytesIO(_wav_bytes()),
            "audio/wav",
        )
    }
    response = await client.post(
        "/api/meetings", files=files, data={"title": "Phase 2 AC test"}
    )
    assert response.status_code == 201, response.text
    meeting_id = response.json()["id"]
    factory = get_session_factory()
    async with factory() as session:
        meeting = (
            await session.execute(select(Meeting).where(Meeting.id == meeting_id))
        ).scalar_one()
        meeting.status = MeetingStatus.READY
        await session.commit()
    return meeting_id


async def _add_user(name: str, email: str) -> User:
    factory = get_session_factory()
    async with factory() as session:
        user = User(name=name, email=email)
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user


async def _add_action_item(
    meeting_id: str,
    task: str,
    owner_id: str | None,
) -> str:
    factory = get_session_factory()
    async with factory() as session:
        item = ActionItem(
            meeting_id=meeting_id,
            task=task,
            owner_id=owner_id,
            status="OPEN",
        )
        session.add(item)
        await session.commit()
        await session.refresh(item)
        return item.id


# ---------------------------------------------------------------------------
# AC #8: additional NL deadline parser cases
# (Covers cases the existing 25-case suite does not pin.)
# ---------------------------------------------------------------------------


def test_ac8_quarter_q2_2026_is_june_30():
    d, conf = parse_deadline("Q2 2026", reference_date=REF)
    assert d == date(2026, 6, 30)
    assert conf == 0.95


def test_ac8_quarter_q3_2026_is_september_30():
    d, conf = parse_deadline("Q3 2026", reference_date=REF)
    assert d == date(2026, 9, 30)
    assert conf == 0.95


def test_ac8_quarter_q1_no_year_defaults_to_current_year():
    """Q1 without a year should default to the reference year."""
    d, conf = parse_deadline("Q1", reference_date=REF)
    assert d == date(REF.year, 3, 31)
    assert conf == 0.95


def test_ac8_next_monday_when_today_is_monday_is_7_days_later():
    """Edge case: 'next Monday' when today IS Monday should be 7 days from now."""
    monday = date(2026, 7, 20)  # a Monday
    d, conf = parse_deadline("next Monday", reference_date=monday)
    assert d == date(2026, 7, 27)
    assert conf >= 0.5


def test_ac8_bare_monday_when_today_is_monday_is_7_days_later():
    """Same edge case for the bare-weekday rule (no 'next' prefix)."""
    monday = date(2026, 7, 20)
    d, conf = parse_deadline("Monday", reference_date=monday)
    assert d == date(2026, 7, 27)
    assert conf >= 0.5


def test_ac8_next_saturday_from_wednesday():
    d, conf = parse_deadline("next Saturday", reference_date=REF)
    assert d == date(2026, 7, 25)
    assert conf >= 0.5


def test_ac8_in_2_months_calendar_arithmetic():
    """'in 2 months' must use calendar arithmetic, not 2*30 days."""
    d, conf = parse_deadline("in 2 months", reference_date=REF)
    assert d == date(2026, 9, 22)
    assert conf == 0.95


def test_ac8_in_2_months_across_year_boundary():
    """'in 6 months' from July 2026 must wrap to January 2027."""
    d, conf = parse_deadline("in 6 months", reference_date=REF)
    assert d == date(2027, 1, 22)
    assert conf == 0.95


def test_ac8_whitespace_only_input_returns_none():
    """Pure whitespace is unparseable → (None, 0.0)."""
    d, conf = parse_deadline("   \t  \n  ", reference_date=REF)
    assert d is None
    assert conf == 0.0


def test_ac8_all_weekday_names_parseable():
    """Every weekday name should parse to the upcoming occurrence."""
    weekday_expected = {
        "Monday": date(2026, 7, 27),  # 5 days after Wed 22nd
        "Tuesday": date(2026, 7, 28),
        "Wednesday": date(2026, 7, 29),
        "Thursday": date(2026, 7, 23),
        "Friday": date(2026, 7, 24),
        "Saturday": date(2026, 7, 25),
        "Sunday": date(2026, 7, 26),
    }
    for name, expected in weekday_expected.items():
        d, conf = parse_deadline(name, reference_date=REF)
        assert d == expected, f"weekday {name} expected {expected}, got {d}"
        assert conf >= 0.5, f"weekday {name} returned conf {conf} < 0.5"


def test_ac8_all_quarters_with_year_parseable():
    """Every quarter should resolve to the last day of that quarter."""
    expected = {
        "Q1 2026": date(2026, 3, 31),
        "Q2 2026": date(2026, 6, 30),
        "Q3 2026": date(2026, 9, 30),
        "Q4 2026": date(2026, 12, 31),
    }
    for text, want in expected.items():
        d, conf = parse_deadline(text, reference_date=REF)
        assert d == want, f"{text} expected {want}, got {d}"
        assert conf == 0.95


# ---------------------------------------------------------------------------
# AC #9: Users endpoint edge cases
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac9_create_user_whitespace_name_returns_400(client):
    """Spec §4 FR-15: '400 on missing name/email'. A whitespace-only
    name is operationally 'missing' and should be rejected with 400
    (via the application-level INVALID_USER_PAYLOAD check, not 422
    Pydantic)."""
    response = await client.post(
        "/api/users", json={"name": "   ", "email": "ws@example.com"}
    )
    assert response.status_code == 400
    body = response.json()
    assert body["error"]["code"] == "INVALID_USER_PAYLOAD"


@pytest.mark.asyncio
async def test_ac9_create_user_whitespace_email_returns_400(client):
    response = await client.post(
        "/api/users", json={"name": "Real", "email": "   "}
    )
    assert response.status_code == 400
    body = response.json()
    assert body["error"]["code"] == "INVALID_USER_PAYLOAD"


@pytest.mark.asyncio
async def test_ac9_create_user_empty_body_returns_422(client):
    """When neither name nor email is supplied at all, the Pydantic
    schema rejects with 422 (the field is missing)."""
    response = await client.post("/api/users", json={})
    assert response.status_code == 422
    body = response.json()
    assert body["error"]["code"] == "VALIDATION_ERROR"


@pytest.mark.asyncio
async def test_ac9_create_user_invalid_role_returns_422(client):
    """An unknown role string is rejected by the enum validator."""
    response = await client.post(
        "/api/users",
        json={"name": "X", "email": "x@example.com", "role": "GOD_MODE"},
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_ac9_patch_user_empty_body_is_idempotent_200(client):
    """A PATCH with an empty body is a no-op and returns 200."""
    created = await _create_user(client, "Stable", "stable@example.com")
    response = await client.patch(
        f"/api/users/{created['id']}", json={}
    )
    assert response.status_code == 200
    # Name and email are unchanged.
    assert response.json()["name"] == "Stable"
    assert response.json()["email"] == "stable@example.com"


@pytest.mark.asyncio
async def test_ac9_patch_user_whitespace_name_returns_400(client):
    created = await _create_user(client, "Real", "real@example.com")
    response = await client.patch(
        f"/api/users/{created['id']}", json={"name": "   "}
    )
    assert response.status_code == 400
    body = response.json()
    assert body["error"]["code"] == "INVALID_USER_PAYLOAD"


@pytest.mark.asyncio
async def test_ac9_patch_user_whitespace_email_returns_400(client):
    created = await _create_user(client, "Real", "real@example.com")
    response = await client.patch(
        f"/api/users/{created['id']}", json={"email": "   "}
    )
    assert response.status_code == 400
    body = response.json()
    assert body["error"]["code"] == "INVALID_USER_PAYLOAD"


@pytest.mark.asyncio
async def test_ac9_delete_then_recreate_same_email_succeeds(client):
    """After deleting a user, the email is freed and can be reused."""
    first = await _create_user(client, "First", "reused@example.com")
    delete_resp = await client.delete(f"/api/users/{first['id']}")
    assert delete_resp.status_code == 204

    second = await _create_user(client, "Second", "reused@example.com")
    assert second["email"] == "reused@example.com"
    assert second["id"] != first["id"]


@pytest.mark.asyncio
async def test_ac9_user_list_default_pagination(client):
    """Default limit/offset when no query params are given."""
    for i in range(3):
        await _create_user(client, f"U{i}", f"u{i}@example.com")
    response = await client.get("/api/users")
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 3
    assert body["limit"] == 20  # default
    assert body["offset"] == 0
    assert len(body["items"]) == 3


@pytest.mark.asyncio
async def test_ac9_user_list_limit_too_large_returns_422(client):
    """Per spec §5, limit max is 100. The Query validator enforces this."""
    response = await client.get("/api/users?limit=500")
    assert response.status_code == 422


async def _create_user(client, name: str, email: str) -> dict:
    response = await client.post(
        "/api/users", json={"name": name, "email": email}
    )
    assert response.status_code == 201, response.text
    return response.json()


# ---------------------------------------------------------------------------
# AC #10: per-assignee hook — signature, contract, wiring
# ---------------------------------------------------------------------------


def test_ac10_hook_is_callable_function():
    """The hook must be a real function, not a stub or method."""
    assert callable(send_per_assignee_emails)
    assert inspect.iscoroutinefunction(send_per_assignee_emails)


def test_ac10_hook_has_documented_signature():
    """The function signature must be (meeting_id, *, session=None) -> list[Notification]."""
    sig = inspect.signature(send_per_assignee_emails)
    params = list(sig.parameters.keys())
    assert params == ["meeting_id", "session"], (
        f"unexpected parameter names: {params}"
    )
    # `meeting_id` is positional-or-keyword.
    assert sig.parameters["meeting_id"].kind == inspect.Parameter.POSITIONAL_OR_KEYWORD
    # `session` is keyword-only.
    assert sig.parameters["session"].kind == inspect.Parameter.KEYWORD_ONLY
    # Default is None.
    assert sig.parameters["session"].default is None


def test_ac10_hook_return_annotation_is_list_of_notification():
    """The return type must be list[Notification] per spec FR-16."""
    sig = inspect.signature(send_per_assignee_emails)
    return_str = str(sig.return_annotation)
    # We accept either 'list[Notification]' (Python 3.9+) or
    # 'List[Notification]' (typing.List).
    assert "Notification" in return_str, (
        f"return annotation does not reference Notification: {return_str!r}"
    )
    assert "list" in return_str.lower(), (
        f"return annotation does not look like list: {return_str!r}"
    )


def test_ac10_hook_is_wired_into_action_items_pipeline_step():
    """Phase 5 wires the per-assignee email hook into the action-items
    pipeline step, NOT into the meeting pipeline.

    The regression-guard from Phase 2 asserted the hook was unwired;
    the Phase 5 build wires it into ``_run_action_items_after_summary``
    so that ``extract_action_items`` populates ``ActionItem`` rows
    and the hook is then called to dispatch per-assignee emails.

    The spec (FR-9 + FR-16) requires the hook to fire after action
    items are extracted; this test pins both the wiring (the call
    site exists in ``pipeline.py``) and the placement (it is in the
    action-items step, not the meeting pipeline itself).
    """
    import app.pipeline as pipeline_module
    src = open(pipeline_module.__file__).read()

    # The hook IS wired now — the call site is in the action-items
    # step of the pipeline.
    assert "send_per_assignee_emails" in src, (
        "send_per_assignee_emails must be wired into the action-items "
        "pipeline step (Phase 5)."
    )

    # And it is NOT called from the meeting pipeline itself (i.e.
    # outside of the action-items step). We assert the call is
    # inside ``_run_action_items_after_summary``.
    start = src.find("async def _run_action_items_after_summary")
    assert start != -1, "expected _run_action_items_after_summary helper in pipeline.py"
    # Find the next top-level definition (or end of file) so we can
    # restrict the search to the helper's body.
    after = src.find("async def ", start + 1)
    body = src[start:after] if after != -1 else src[start:]
    assert "send_per_assignee_emails(meeting_id)" in body, (
        "send_per_assignee_emails must be called inside the "
        "_run_action_items_after_summary helper (not the meeting "
        "pipeline directly)."
    )


@pytest.mark.asyncio
async def test_ac10_hook_produces_exactly_one_notification_per_attempt(
    client, monkeypatch
):
    """Spec FR-16: 'A Notification row is created for every dispatch
    attempt' — one per (action item, owner) pair. Verify the count
    matches action-item-with-owner count exactly (no duplicates, no
    drops)."""
    meeting_id = await _create_meeting_with_transcript(client)
    alice = await _add_user("Alice", "alice@example.com")
    bob = await _add_user("Bob", "bob@example.com")
    carol = await _add_user("Carol", "carol@example.com")
    # Three owned items spread across three users.
    await _add_action_item(meeting_id, "A1", alice.id)
    await _add_action_item(meeting_id, "B1", bob.id)
    await _add_action_item(meeting_id, "C1", carol.id)
    # Two unowned items must NOT produce notifications.
    await _add_action_item(meeting_id, "U1", None)
    await _add_action_item(meeting_id, "U2", None)

    def _fake_send_email(*args, **kwargs):
        return {"status": "sent", "delivered_via": "smtp", "path": ""}

    monkeypatch.setattr(emailer_module, "send_email", _fake_send_email)
    from app.services import notifications as svc

    monkeypatch.setattr(svc, "send_email", _fake_send_email)

    notifications = await send_per_assignee_emails(meeting_id)
    assert len(notifications) == 3

    # Each Notification row references one of the three users exactly once.
    user_ids = sorted(n.user_id for n in notifications)
    assert user_ids == sorted([alice.id, bob.id, carol.id])

    # Each Notification has the canonical kind and channel.
    assert all(n.kind == NotificationKind.ACTION_ITEM_ASSIGNED for n in notifications)
    assert all(n.status == NotificationStatus.SENT for n in notifications)


# ---------------------------------------------------------------------------
# AC #11: notification isolation — extra coverage
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac11_first_recipient_fails_subsequent_still_succeed(
    client, monkeypatch
):
    """AC #11: 'a SMTP failure on one recipient does not stop the
    others' — pin the spec example exactly: raises on the first send,
    succeeds on the second."""
    meeting_id = await _create_meeting_with_transcript(client)
    alice = await _add_user("Alice", "alice@example.com")
    bob = await _add_user("Bob", "bob@example.com")
    await _add_action_item(meeting_id, "A1", alice.id)
    await _add_action_item(meeting_id, "B1", bob.id)

    call_order: list[str] = []

    def _flaky_send_email(meeting_id, subject, body_text, body_html, recipients):
        # The order in which send_email is called depends on iteration
        # order of the eligible items list — capture it.
        call_order.append(recipients[0])
        if recipients[0] == "alice@example.com":
            raise RuntimeError("SMTP refused connection")
        return {"status": "sent", "delivered_via": "smtp", "path": ""}

    monkeypatch.setattr(emailer_module, "send_email", _flaky_send_email)
    from app.services import notifications as svc

    monkeypatch.setattr(svc, "send_email", _flaky_send_email)

    notifications = await send_per_assignee_emails(meeting_id)

    # Both notifications are present in the database.
    assert len(notifications) == 2
    by_email = {n.recipient_email: n for n in notifications}

    # The one whose send raised is FAILED with the error message.
    assert by_email["alice@example.com"].status == NotificationStatus.FAILED
    assert "SMTP refused connection" in (
        by_email["alice@example.com"].error_message or ""
    )

    # The other one is SENT.
    assert by_email["bob@example.com"].status == NotificationStatus.SENT

    # And send_email was actually called for both — Alice's failure
    # did not abort Bob's delivery.
    assert call_order == ["alice@example.com", "bob@example.com"]


@pytest.mark.asyncio
async def test_ac11_three_recipients_two_failures_one_success(
    client, monkeypatch
):
    """Three recipients, two SMTP failures, one success: the loop must
    attempt every recipient independently and the surviving one must
    end up SENT."""
    meeting_id = await _create_meeting_with_transcript(client)
    a = await _add_user("Alice", "alice@example.com")
    b = await _add_user("Bob", "bob@example.com")
    c = await _add_user("Carol", "carol@example.com")
    await _add_action_item(meeting_id, "A1", a.id)
    await _add_action_item(meeting_id, "B1", b.id)
    await _add_action_item(meeting_id, "C1", c.id)

    fail_for = {"alice@example.com", "bob@example.com"}

    def _flaky_send_email(meeting_id, subject, body_text, body_html, recipients):
        if recipients[0] in fail_for:
            raise RuntimeError(f"SMTP refused for {recipients[0]}")
        return {"status": "sent", "delivered_via": "smtp", "path": ""}

    monkeypatch.setattr(emailer_module, "send_email", _flaky_send_email)
    from app.services import notifications as svc

    monkeypatch.setattr(svc, "send_email", _flaky_send_email)

    notifications = await send_per_assignee_emails(meeting_id)
    by_email = {n.recipient_email: n for n in notifications}
    assert by_email["alice@example.com"].status == NotificationStatus.FAILED
    assert by_email["bob@example.com"].status == NotificationStatus.FAILED
    assert by_email["carol@example.com"].status == NotificationStatus.SENT
    assert "SMTP refused for alice" in (
        by_email["alice@example.com"].error_message or ""
    )


@pytest.mark.asyncio
async def test_ac11_jira_link_appears_in_email_body_when_present(
    client, monkeypatch
):
    """FR-16: 'the email omits the Jira link line but is still sent' is
    the no-Jira case. The complementary case — Jira link IS present —
    must include the URL in the body."""
    meeting_id = await _create_meeting_with_transcript(client)
    alice = await _add_user("Alice", "alice@example.com")
    ai_id = await _add_action_item(meeting_id, "Linked", alice.id)

    factory = get_session_factory()
    async with factory() as session:
        link = JiraLink(
            meeting_id=meeting_id,
            action_item_id=ai_id,
            jira_key="PROJ-42",
            jira_url="https://example.atlassian.net/browse/PROJ-42",
        )
        session.add(link)
        await session.commit()

    captured: list[dict] = []

    def _fake_send(meeting_id, subject, body_text, body_html, recipients):
        captured.append({"body_text": body_text, "recipients": list(recipients)})
        return {"status": "sent", "delivered_via": "smtp", "path": ""}

    monkeypatch.setattr(emailer_module, "send_email", _fake_send)
    from app.services import notifications as svc

    monkeypatch.setattr(svc, "send_email", _fake_send)

    notifications = await send_per_assignee_emails(meeting_id)
    assert len(notifications) == 1
    assert notifications[0].status == NotificationStatus.SENT
    body = captured[0]["body_text"]
    assert "PROJ-42" in body
    assert "example.atlassian.net" in body


@pytest.mark.asyncio
async def test_ac11_no_jira_link_omits_jira_line(client, monkeypatch):
    """Complement of the previous test: when there is no JiraLink for
    the action item, the body must not contain a Jira ticket line."""
    meeting_id = await _create_meeting_with_transcript(client)
    alice = await _add_user("Alice", "alice@example.com")
    await _add_action_item(meeting_id, "NoJira", alice.id)

    captured: list[dict] = []

    def _fake_send(meeting_id, subject, body_text, body_html, recipients):
        captured.append({"body_text": body_text, "recipients": list(recipients)})
        return {"status": "sent", "delivered_via": "smtp", "path": ""}

    monkeypatch.setattr(emailer_module, "send_email", _fake_send)
    from app.services import notifications as svc

    monkeypatch.setattr(svc, "send_email", _fake_send)

    await send_per_assignee_emails(meeting_id)
    body = captured[0]["body_text"]
    assert "Jira ticket" not in body
    assert "atlassian" not in body.lower()
