import html as _html
import logging
import smtplib
from datetime import datetime
from email.message import EmailMessage
from typing import Any

from app.config import get_settings
from app.services.storage import get_storage

logger = logging.getLogger("ama.emailer")


class EmailDeliveryError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Message delivery
# ---------------------------------------------------------------------------


def _build_message(
    subject: str,
    body_text: str,
    body_html: str,
    recipients: list[str],
) -> EmailMessage:
    settings = get_settings()
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = settings.smtp_from
    msg["To"] = ", ".join(recipients)
    msg.set_content(body_text)
    msg.add_alternative(body_html, subtype="html")
    return msg


def send_email(
    meeting_id: str,
    subject: str,
    body_text: str,
    body_html: str,
    recipients: list[str],
) -> dict[str, str]:
    if not recipients:
        raise EmailDeliveryError("No recipients provided")

    settings = get_settings()
    msg = _build_message(subject, body_text, body_html, recipients)

    if settings.smtp_host:
        try:
            with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=10) as smtp:
                smtp.ehlo()
                try:
                    smtp.starttls()
                    smtp.ehlo()
                except smtplib.SMTPException:
                    pass
                if settings.smtp_user:
                    smtp.login(settings.smtp_user, settings.smtp_password)
                smtp.send_message(msg)
            logger.info("email.sent", extra={"meeting_id": meeting_id})
            return {"status": "sent", "delivered_via": "smtp", "path": ""}
        except Exception as exc:
            logger.warning(
                "email.smtp_failed", extra={"meeting_id": meeting_id, "error": str(exc)}
            )

    storage = get_storage()
    target = storage.absolute_path(f"emails/{meeting_id}.eml")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(msg.as_string())
    return {"status": "saved", "delivered_via": "disk", "path": str(target)}


# ---------------------------------------------------------------------------
# Rendering helpers
# ---------------------------------------------------------------------------

_FONT = "'Segoe UI', Arial, Helvetica, sans-serif"


def _esc(value: Any) -> str:
    """HTML-escape a value (None → empty string)."""
    return _html.escape(str(value) if value is not None else "")


def _avatar_initials(name: str | None) -> str:
    parts = [p for p in str(name or "").replace(".", " ").split() if p]
    if len(parts) >= 2:
        return (parts[0][0] + parts[-1][0]).upper()
    if parts:
        return parts[0][0].upper()
    return "?"


_AVATAR_COLORS = [
    "#6366f1", "#0ea5e9", "#10b981", "#f59e0b",
    "#ef4444", "#8b5cf6", "#14b8a6", "#ec4899",
]


def _avatar_color(name: str | None) -> str:
    return _AVATAR_COLORS[sum(ord(c) for c in str(name or "?")) % len(_AVATAR_COLORS)]


def _avatar_circle(name: str | None, size: int = 34) -> str:
    color = _avatar_color(name)
    return (
        f"<td style='padding:10px 0 10px 14px;width:{size + 12}px;'>"
        f"<span style='display:inline-block;width:{size}px;height:{size}px;"
        f"border-radius:50%;background:{color};color:#ffffff;text-align:center;"
        f"line-height:{size}px;font-size:{size // 2}px;font-weight:700;"
        f"font-family:{_FONT};'>{_esc(_avatar_initials(name))}</span></td>"
    )


# Status → (text color, background color) pills.
_STATUS_STYLES: dict[str, tuple[str, str]] = {
    "OPEN": ("#b45309", "#fef3c7"),
    "IN_PROGRESS": ("#1d4ed8", "#dbeafe"),
    "DONE": ("#047857", "#d1fae5"),
    "COMPLETED": ("#047857", "#d1fae5"),
    "CLOSED": ("#475569", "#e2e8f0"),
    "BLOCKED": ("#b91c1c", "#fee2e2"),
}


def _status_badge(status: str | None) -> str:
    key = (status or "").upper()
    fg, bg = _STATUS_STYLES.get(key, ("#475569", "#e2e8f0"))
    label = _esc((status or "—").replace("_", " ").title())
    return (
        f"<span style='display:inline-block;padding:3px 10px;border-radius:999px;"
        f"background:{bg};color:{fg};font-size:11px;font-weight:700;"
        f"text-transform:uppercase;letter-spacing:0.4px;font-family:{_FONT};'>{label}</span>"
    )


def _due_chip(due: str | None) -> str:
    if not due or due in ("No due date", "—", ""):
        return (
            f"<span style='color:#94a3b8;font-size:12px;font-family:{_FONT};'>—</span>"
        )
    return (
        f"<span style='display:inline-block;padding:3px 10px;border-radius:999px;"
        f"background:#eef2ff;color:#4f46e5;font-size:12px;font-weight:600;"
        f"font-family:{_FONT};'>📅 {_esc(due)}</span>"
    )


def _jira_badge(jira: dict[str, Any] | None) -> str:
    if not isinstance(jira, dict) or not jira.get("key"):
        return (
            f"<span style='color:#cbd5e1;font-size:12px;font-family:{_FONT};'>—</span>"
        )
    url = _esc(jira.get("url") or "#")
    key = _esc(str(jira.get("key")))
    return (
        f"<a href='{url}' style='display:inline-block;padding:3px 10px;"
        f"border-radius:6px;background:#f1f5f9;color:#334155;font-size:11px;"
        f"font-weight:700;text-decoration:none;font-family:{_FONT};'>🔗 {key}</a>"
    )


def render_action_items_table(items: list[dict[str, Any]]) -> str:
    """Render action items as an email-safe, badge-styled HTML table.

    Each item is a dict with optional keys ``task``, ``owner``, ``due``,
    ``status`` and ``jira`` (itself a ``{"key": ..., "url": ...}``
    dict). All values are HTML-escaped before being embedded so the
    table stays well-formed even when meeting content contains markup
    characters.
    """
    if not items:
        return (
            "<p style='color:#64748b;font-size:13px;font-family:Segoe UI, Arial, sans-serif;'>"
            "No action items were extracted from this meeting. 🎉</p>"
        )

    rows: list[str] = []
    for idx, item in enumerate(items, 1):
        due = item.get("due")
        due_text = due if due else "No due date"
        jira_cell = _jira_badge(item.get("jira"))
        stripe = "background:#fafbff;" if idx % 2 == 0 else ""
        rows.append(
            f"<tr style='border-bottom:1px solid #eef1f7;{stripe}'>"
            f"{_avatar_circle(item.get('owner'))}"
            "<td style='padding:12px 8px;vertical-align:middle;'>"
            f"<div style='font-size:13px;line-height:1.45;color:#0f172a;font-family:{_FONT};'>"
            f"<b>{idx}.</b> {_esc(item.get('task'))}</div>"
            "<div style='margin-top:4px;'>"
            f"<span style='font-size:12px;color:#475569;font-family:{_FONT};'>"
            f"👤 {_esc(item.get('owner'))}</span>"
            f"&nbsp;&nbsp;{_due_chip(due_text)}"
            "</div></td>"
            "<td style='padding:12px 8px;vertical-align:middle;text-align:right;white-space:nowrap;'>"
            f"{_status_badge(item.get('status'))}</td>"
            "<td style='padding:12px 14px 12px 8px;vertical-align:middle;text-align:right;white-space:nowrap;'>"
            f"{jira_cell}</td>"
            "</tr>"
        )
    header = (
        "<thead><tr>"
        "<th colspan='4' style='text-align:left;padding:10px 14px;background:#f8fafc;"
        "color:#94a3b8;font-size:11px;font-weight:700;text-transform:uppercase;"
        "letter-spacing:0.8px;font-family:Segoe UI, Arial, sans-serif;'>"
        "What needs to happen · who owns it · by when</th>"
        "</tr></thead>"
    )
    return (
        f"<table style='border-collapse:collapse;width:100%;font-family:{_FONT};'>"
        f"{header}<tbody>{''.join(rows)}</tbody></table>"
    )


def _render_bullets(items: list[str], icon: str, accent: str, label: str) -> str:
    if not items:
        return ""
    bullets = "".join(
        f"<li style='margin:0 0 6px 0;padding:0 0 0 4px;font-size:13px;"
        f"line-height:1.5;color:#334155;font-family:Segoe UI, Arial, sans-serif;'>"
        f"<span style='color:{accent};font-weight:700;'>{icon}</span> "
        f"{_esc(item)}</li>"
        for item in items
    )
    return (
        "<div style='padding:10px 14px 2px 14px;'>"
        f"<div style='font-size:11px;font-weight:700;text-transform:uppercase;"
        f"letter-spacing:0.8px;color:{accent};margin-bottom:6px;font-family:Segoe UI, Arial, sans-serif;'>"
        f"{icon} {_esc(label)}</div>"
        f"<ul style='margin:0;padding-left:18px;'>{bullets}</ul></div>"
    )


def render_summary_html(summary: dict[str, Any] | None) -> str:
    """Render the structured summary as stacked, color-coded blocks."""
    if not summary:
        return (
            "<p style='color:#64748b;font-size:13px;font-family:Segoe UI, Arial, sans-serif;'>"
            "No meeting summary available yet.</p>"
        )

    executive = _esc(summary.get("executive_summary") or "")
    blocks: list[str] = []
    if executive:
        blocks.append(
            "<div style='margin:14px;padding:16px 18px;border-radius:12px;"
            "background:linear-gradient(135deg,#f5f3ff,#eef2ff);"
            "border-left:4px solid #6366f1;'>"
            "<div style='font-size:11px;font-weight:700;text-transform:uppercase;"
            "letter-spacing:0.8px;color:#6366f1;margin-bottom:6px;"
            "font-family:Segoe UI, Arial, sans-serif;'>✨ Executive Summary</div>"
            f"<div style='font-size:14px;line-height:1.6;color:#1e1b4b;font-family:Segoe UI, Arial, sans-serif;'>"
            f"{executive}</div></div>"
        )

    key_points = summary.get("key_points") or []
    decisions = summary.get("decisions") or []
    risks = summary.get("risks") or []
    next_steps = summary.get("next_steps") or []

    if key_points:
        blocks.append(_render_bullets(key_points, "✅", "#059669", "Key Points"))
    if decisions:
        blocks.append(_render_bullets(decisions, "🔖", "#4f46e5", "Decisions Made"))
    if risks:
        blocks.append(_render_bullets(risks, "⚠️", "#d97706", "Risks & Concerns"))
    if next_steps:
        blocks.append(_render_bullets(next_steps, "🚀", "#7c3aed", "Next Steps"))

    if not blocks:
        return (
            "<p style='color:#64748b;font-size:13px;font-family:Segoe UI, Arial, sans-serif;'>"
            "No meeting summary available yet.</p>"
        )
    return "".join(blocks)


_SPEAKER_COLORS = [
    "#6366f1", "#0ea5e9", "#10b981", "#f59e0b",
    "#ef4444", "#8b5cf6", "#14b8a6", "#ec4899",
]


def _speaker_index(label: str | None) -> int:
    text = str(label or "SPEAKER_00")
    digits = "".join(ch for ch in text if ch.isdigit())
    try:
        return int(digits) if digits else 0
    except ValueError:
        return 0


def render_transcript_html(
    segments: list[dict[str, Any]] | None,
    max_chars: int = 25000,
) -> str:
    """Render speaker-labelled transcript rows with colored speaker chips."""
    if not segments:
        return (
            "<p style='color:#64748b;font-size:13px;font-family:Segoe UI, Arial, sans-serif;'>"
            "No transcript available yet.</p>"
        )

    rows: list[str] = []
    total_chars = 0
    truncated = False
    for seg in segments:
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        total_chars += len(text) + 1
        if total_chars > max_chars:
            truncated = True
            break
        speaker = seg.get("speaker_label") or "SPEAKER"
        color = _SPEAKER_COLORS[_speaker_index(speaker) % len(_SPEAKER_COLORS)]
        rows.append(
            "<div style='padding:8px 14px;border-bottom:1px solid #f1f5f9;'>"
            f"<span style='display:inline-block;padding:2px 9px;border-radius:999px;"
            f"background:{color}1a;color:{color};font-size:11px;font-weight:700;"
            f"letter-spacing:0.3px;font-family:Segoe UI, Arial, sans-serif;'>{_esc(speaker)}</span>"
            f"<div style='margin-top:3px;font-size:13px;line-height:1.55;color:#1e293b;"
            f"font-family:Segoe UI, Arial, sans-serif;'>{_esc(text)}</div></div>"
        )

    body = "".join(rows)
    if truncated:
        body += (
            "<div style='padding:10px 14px;font-size:12px;color:#64748b;"
            "font-family:Segoe UI, Arial, sans-serif;'>"
            "… transcript continues — open the full meeting for everything.</div>"
        )
    return (
        "<div style='background:#fbfcff;border-radius:12px;margin:14px;"
        "border:1px solid #eef1f7;overflow:hidden;'>"
        f"{body}</div>"
    )


def render_participants_html(participants: list[dict[str, Any]] | None) -> str:
    if not participants:
        return ""
    chips: list[str] = []
    for p in participants:
        name = p.get("name") or "Attendee"
        email = p.get("email")
        chips.append(
            "<tr>"
            f"{_avatar_circle(name, size=30)}"
            "<td style='padding:8px 10px;vertical-align:middle;'>"
            f"<div style='font-size:13px;font-weight:600;color:#0f172a;font-family:{_FONT};'>{_esc(name)}</div>"
            + (
                f"<div style='font-size:12px;color:#64748b;font-family:{_FONT};'>{_esc(email)}</div>"
                if email
                else ""
            )
            + "</td></tr>"
        )
    return (
        "<table style='border-collapse:collapse;width:100%;font-family:Segoe UI, Arial, sans-serif;'>"
        f"<tbody>{''.join(chips)}</tbody></table>"
    )


def _format_duration(seconds: float | None) -> str:
    if not seconds or seconds <= 0:
        return "unknown"
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


def _format_date(iso: str) -> str:
    try:
        parsed = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return parsed.strftime("%b %d, %Y · %I:%M %p")
    except Exception:  # noqa: BLE001 - best-effort formatting
        return iso


# ---------------------------------------------------------------------------
# Full email render
# ---------------------------------------------------------------------------


def render_meeting_email(
    title: str,
    created_at: str,
    duration: float | None,
    language: str | None,
    transcript_excerpt: str,
    view_url: str,
    summary_text: str | None = None,
    action_items_text: str | None = None,
    action_items_html: str | None = None,
    *,
    summary: dict[str, Any] | None = None,
    action_items: list[dict[str, Any]] | None = None,
    transcript_segments: list[dict[str, Any]] | None = None,
    participants: list[dict[str, Any]] | None = None,
) -> tuple[str, str]:
    """Render the meeting digest email as (plain_text, html).

    The plain-text body keeps the stable section layout (tests assert on
    its contents). The HTML body uses the structured ``summary`` /
    ``action_items`` / ``transcript_segments`` / ``participants`` data
    when provided and falls back to the pre-formatted ``summary_text`` /
    ``action_items_html`` / ``transcript_excerpt`` strings otherwise, so
    existing callers keep working unchanged.
    """
    duration_str = _format_duration(duration)
    language_str = language or "auto"
    date_str = _format_date(created_at)
    title_esc = _esc(title)

    summary_section = summary_text if summary_text else "No meeting summary available."
    action_items_section = action_items_text if action_items_text else "No action items available."
    action_items_html_section = action_items_html or (
        f"<div style='background-color:#f8f9fa;padding:15px;border-radius:8px;'>"
        f"{_esc(action_items_section)}</div>"
    )
    if action_items_html is None and action_items:
        action_items_html_section = render_action_items_table(action_items)

    # --- Plain text version (stable layout) ---
    text = (
        f"Meeting: {title}\n"
        f"Created: {date_str}\n"
        f"Duration: {duration_str}\n"
        f"Language: {language_str}\n\n"
        f"{'='*60}\n"
        f"MEETING SUMMARY\n"
        f"{'='*60}\n"
        f"{summary_section}\n\n"
        f"{'='*60}\n"
        f"ACTION ITEMS\n"
        f"{'='*60}\n"
        f"{action_items_section}\n\n"
        f"{'='*60}\n"
        f"MEETING TRANSCRIPT\n"
        f"{'='*60}\n"
        f"{transcript_excerpt}\n\n"
        f"View full meeting: {view_url}\n"
    )

    # --- HTML version (rich, inline-styled) ---
    # Summary card
    if summary is not None:
        summary_html_body = render_summary_html(summary)
    else:
        summary_html_body = (
            f"<div style='background-color:#f8f9fa;padding:15px;border-radius:8px;"
            f"font-family:Segoe UI, Arial, sans-serif;'>{_esc(summary_section)}</div>"
        )

    # Action items card
    if action_items is not None:
        action_items_html_body = render_action_items_table(action_items)
    else:
        action_items_html_body = action_items_html_section

    # Transcript card
    if transcript_segments is not None:
        transcript_html_body = render_transcript_html(transcript_segments)
    else:
        transcript_html_body = (
            f"<div style='background-color:#f8f9fa;padding:15px;border-radius:8px;"
            f"font-family:Consolas, Menlo, monospace;font-size:12px;line-height:1.6;"
            f"white-space:pre-wrap;'>{_esc(transcript_excerpt)}</div>"
        )

    # Participants card
    participants_html_body = render_participants_html(participants)

    meta_chips = "".join(
        f"<span style='display:inline-block;padding:4px 12px;border-radius:999px;"
        f"background:rgba(255,255,255,0.18);color:#e0e7ff;font-size:12px;font-weight:600;"
        f"font-family:Segoe UI, Arial, sans-serif;margin:0 6px 6px 0;'>{_esc(chip)}</span>"
        for chip in (
            f"📅 {date_str}",
            f"⏱ {duration_str}",
            f"🌐 {language_str}",
        )
    )

    html = (
        "<html><body style='margin:0;padding:0;background-color:#eef1f8;'>"
        "<div style='max-width:680px;margin:0 auto;padding:24px 12px;'>"
        # Hero (solid fallback color first so Outlook renders it correctly)
        "<div style='background:#7c3aed;background:linear-gradient(135deg,#6366f1 0%,#8b5cf6 55%,#a855f7 100%);"
        "border-radius:18px 18px 0 0;padding:28px 26px;'>"
        "<div style='font-size:12px;font-weight:700;letter-spacing:1.6px;"
        "text-transform:uppercase;color:#c7d2fe;font-family:Segoe UI, Arial, sans-serif;'>"
        "✨ AI Meeting Assistant</div>"
        f"<h1 style='margin:10px 0 8px 0;color:#ffffff;font-size:24px;line-height:1.3;"
        f"font-family:Segoe UI, Arial, sans-serif;'>{title_esc}</h1>"
        "<div style='font-size:14px;color:#e0e7ff;line-height:1.55;margin-bottom:14px;"
        "font-family:Segoe UI, Arial, sans-serif;'>"
        "Here's your AI-generated digest — the highlights, decisions, and next steps, "
        "all in one place. No need to re-listen. 🎧</div>"
        f"<div>{meta_chips}</div>"
        "</div>"
        # Body card
        "<div style='background:#ffffff;border:1px solid #e5e9f2;border-top:none;"
        "border-radius:0 0 18px 18px;padding:0 0 8px 0;'>"
        # Summary
        "<div style='padding:16px 0 6px 0;'>"
        "<h2 style='margin:0;padding:0 14px;font-size:15px;color:#1e293b;"
        "font-family:Segoe UI, Arial, sans-serif;'>📝 Summary</h2>"
        f"{summary_html_body}</div>"
        # Action items
        "<div style='padding:12px 0 6px 0;'>"
        "<h2 style='margin:0;padding:0 14px;font-size:15px;color:#1e293b;"
        "font-family:Segoe UI, Arial, sans-serif;'>🎯 Action Items</h2>"
        "<div style='padding:10px 14px 0 14px;font-size:12px;color:#64748b;"
        "font-family:Segoe UI, Arial, sans-serif;'>Things to do, who owns them, and by when.</div>"
        f"{action_items_html_body}</div>"
        # Transcript
        "<div style='padding:12px 0 6px 0;'>"
        "<h2 style='margin:0;padding:0 14px;font-size:15px;color:#1e293b;"
        "font-family:Segoe UI, Arial, sans-serif;'>💬 Transcript</h2>"
        f"{transcript_html_body}</div>"
        # Participants
        + (
            "<div style='padding:12px 0 6px 0;'>"
            "<h2 style='margin:0;padding:0 14px;font-size:15px;color:#1e293b;"
            "font-family:Segoe UI, Arial, sans-serif;'>👥 Participants</h2>"
            f"{participants_html_body}</div>"
            if participants_html_body
            else ""
        )
        # CTA
        + "<div style='text-align:center;padding:22px 14px 26px 14px;'>"
        f"<a href='{_esc(view_url)}' style='display:inline-block;padding:13px 30px;"
        "border-radius:10px;background:#6366f1;background:linear-gradient(135deg,#6366f1,#8b5cf6);"
        "color:#ffffff;font-size:14px;font-weight:700;text-decoration:none;"
        "font-family:Segoe UI, Arial, sans-serif;'>Open Full Meeting ↗</a>"
        "</div>"
        "</div>"
        # Footer
        "<div style='text-align:center;padding:18px 10px 8px 10px;color:#94a3b8;"
        "font-size:12px;font-family:Segoe UI, Arial, sans-serif;'>"
        "Generated by <b>AI Meeting Assistant</b> · Summaries, action items, and transcripts "
        "are AI-generated and may contain errors.</div>"
        "</div></body></html>"
    )
    return text, html
