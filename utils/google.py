"""
PersonalAgent - Google Calendar + Gmail module (step 2)

What this file does:
    - Exchanges your Google refresh token for a short-lived access token (auto, no browser)
    - Reads today's calendar events
    - Reads unread e-mail from the last 24 hours
    - Reads ALL events on one specific date (step 8: conflict-check bij boeken)
    - Creates new calendar events (step 8: boeken via de agent)
    - Turns both into one daily digest text
    - Local test: prints the digest in your terminal (no WhatsApp/Telegram needed)

Setup (one time):
    1. Save as utils/google.py (layout sinds 21-11-2026: server.py in de projectroot,
       alle modules in utils/)
    2. Add THREE variables to your .env (values from your earlier OAuth setup,
       no quotes, no spaces around =):

           GOOGLE_CLIENT_ID=from-client-secret-json (the "client_id" field)
           GOOGLE_CLIENT_SECRET=from-client-secret-json (the "client_secret" field)
           GOOGLE_REFRESH_TOKEN=from-credentials/keys.json

    3. If not already done:  uv add requests python-dotenv
    4. Run:

           uv run google.py

Expected result: a readable digest of today's agenda + unread mail in your terminal.
"""

import base64
import os
import re
import sys
from datetime import datetime, timedelta
from email.message import EmailMessage
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv

load_dotenv()

GOOGLE_CLIENT_ID = os.environ["GOOGLE_CLIENT_ID"]
GOOGLE_CLIENT_SECRET = os.environ["GOOGLE_CLIENT_SECRET"]
GOOGLE_REFRESH_TOKEN = os.environ["GOOGLE_REFRESH_TOKEN"]

TZ = ZoneInfo("Europe/Amsterdam")


def get_access_token() -> str:
    """Exchange the refresh token for a fresh access token (valid ~1 hour)."""
    response = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id": GOOGLE_CLIENT_ID,
            "client_secret": GOOGLE_CLIENT_SECRET,
            "refresh_token": GOOGLE_REFRESH_TOKEN,
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    if response.status_code != 200:
        print("Google auth error:", response.status_code)
        print(response.text)
        raise SystemExit(1)
    return response.json()["access_token"]


def _auth_headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def get_today_events(token: str) -> list:
    """Return today's events from your primary calendar (earliest first)."""
    now = datetime.now(TZ)
    start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end_of_day = start_of_day + timedelta(days=1)
    response = requests.get(
        "https://www.googleapis.com/calendar/v3/calendars/primary/events",
        params={
            "timeMin": start_of_day.isoformat(),
            "timeMax": end_of_day.isoformat(),
            "singleEvents": "true",
            "orderBy": "startTime",
            "maxResults": 25,
        },
        headers=_auth_headers(token),
        timeout=30,
    )
    if response.status_code != 200:
        print("Calendar error:", response.status_code)
        print(response.text)
        raise SystemExit(1)
    return [item for item in response.json().get("items", []) if "dateTime" in item.get("start", {})]


def get_events_for_day(token: str, date_str: str) -> list:
    """Stap 8: alle events op één specifieke datum ('YYYY-MM-DD'), inclusief
    hele-dag-events. Geannuleerde events worden eruit gefilterd."""
    day = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=TZ)
    response = requests.get(
        "https://www.googleapis.com/calendar/v3/calendars/primary/events",
        params={
            "timeMin": day.isoformat(),
            "timeMax": (day + timedelta(days=1)).isoformat(),
            "singleEvents": "true",
            "orderBy": "startTime",
            "maxResults": 50,
        },
        headers=_auth_headers(token),
        timeout=30,
    )
    if response.status_code != 200:
        print("Calendar error:", response.status_code)
        print(response.text)
        raise SystemExit(1)
    return [
        item
        for item in response.json().get("items", [])
        if item.get("status", "confirmed") != "cancelled" and ("start" in item)
    ]


def create_event(
    token: str,
    title: str,
    date_str: str,
    start_time: str,
    end_time: str,
    tz: str = "Europe/Amsterdam",
) -> dict:
    """Stap 8: nieuw event in de primaire agenda. date_str 'YYYY-MM-DD',
    start_time/end_time 'HH:MM'."""
    start_dt = datetime.strptime(f"{date_str} {start_time}", "%Y-%m-%d %H:%M").replace(tzinfo=ZoneInfo(tz))
    end_dt = datetime.strptime(f"{date_str} {end_time}", "%Y-%m-%d %H:%M").replace(tzinfo=ZoneInfo(tz))
    response = requests.post(
        "https://www.googleapis.com/calendar/v3/calendars/primary/events",
        json={
            "summary": title,
            "start": {"dateTime": start_dt.isoformat(), "timeZone": tz},
            "end": {"dateTime": end_dt.isoformat(), "timeZone": tz},
        },
        headers=_auth_headers(token),
        timeout=30,
    )
    if response.status_code != 200:
        print("Calendar create error:", response.status_code)
        print(response.text)
        raise SystemExit(1)
    return response.json()


def _fetch_mail(token: str, query: str, max_results: int) -> list:
    """Mail zoeken en per bericht afzender/onderwerp/snippet/unsubscribe ophalen."""
    response = requests.get(
        "https://gmail.googleapis.com/gmail/v1/users/me/messages",
        params={"q": query, "maxResults": max_results},
        headers=_auth_headers(token),
        timeout=30,
    )
    if response.status_code != 200:
        print("Gmail list error:", response.status_code)
        print(response.text)
        raise SystemExit(1)

    messages = []
    for item in response.json().get("messages", []):
        detail = requests.get(
            f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{item['id']}",
            params={
                "format": "metadata",
                "metadataHeaders": ["From", "Subject", "Date", "List-Unsubscribe"],
            },
            headers=_auth_headers(token),
            timeout=30,
        )
        if detail.status_code != 200:
            continue
        detail_json = detail.json()
        headers = {h["name"]: h["value"] for h in detail_json["payload"]["headers"]}
        messages.append(
            {
                "id": item["id"],
                "from": headers.get("From", "?"),
                "subject": headers.get("Subject", "(no subject)"),
                "date": headers.get("Date", "?"),
                "snippet": detail_json.get("snippet", ""),
                "unsubscribe": headers.get("List-Unsubscribe", ""),
            }
        )
    return messages


def get_unread_mail(token: str, max_results: int = 20) -> list:
    """Stap 9: ongelezen mail laatste 3 dagen, incl. snippet en unsubscribe."""
    return _fetch_mail(token, "is:unread newer_than:3d", max_results)


def get_week_mails(token: str, max_results: int = 50) -> list:
    """Stap 9b: alle mail van de laatste 7 dagen (voor het maandagse opruimblok)."""
    return _fetch_mail(token, "newer_than:7d", max_results)


def search_mail(token: str, query: str, max_results: int = 20) -> list:
    """Publieke wrapper rond _fetch_mail, voor de list_emails-agenttool.
    Query's nooit escapen (zie AGENTS.md); de tool bouwt de query in code."""
    return _fetch_mail(token, query, max_results)


def clean_unsubscribe_link(raw: str) -> str:
    """'<https://...>, <mailto:...>' -> alleen de eerste http(s)-link."""
    match = re.search(r"https?://[^>,\s]+", raw)
    return match.group(0) if match else raw.strip()


def send_mail(token: str, to: str, subject: str, body: str) -> dict:
    """Stap 9c: verstuur een mail via Gmail (unsubscribe-mailto)."""
    msg = EmailMessage()
    msg["From"] = "me"
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    response = requests.post(
        "https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
        json={"raw": raw},
        headers=_auth_headers(token),
        timeout=30,
    )
    if response.status_code != 200:
        print("Gmail send error:", response.status_code, response.text)
        raise SystemExit(1)
    return response.json()


def label_messages_spam(token: str, message_ids: list) -> int:
    """Stap 9c vangnet: label berichten als SPAM. Geeft aantal gelabeld."""
    n = 0
    for mid in message_ids:
        response = requests.post(
            f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{mid}/modify",
            json={"addLabelIds": ["SPAM"]},
            headers=_auth_headers(token),
            timeout=30,
        )
        if response.status_code == 200:
            n += 1
        else:
            print("Gmail modify error:", response.status_code, response.text)
    return n


def _parse_unsubscribe_links(raw: str) -> tuple:
    """List-Unsubscribe header -> (mailto-link, http-link), elk evt. None."""
    mailto = None
    http = None
    for part in raw.split(","):
        part = part.strip().strip("<>")
        low = part.lower()
        if low.startswith("mailto:") and mailto is None:
            mailto = part
        elif low.startswith("http") and http is None:
            http = part
    return mailto, http


def unsubscribe_sender(token: str, query: str) -> str:
    """Stap 9c: unsubscribe bij een afzender uit de mail van de laatste 7 dagen.
    Verstuurt de mailto uit List-Unsubscribe (of best-effort http-GET) en labelt
    alle recente berichten van die afzender als SPAM (vangnet). Geen model-call."""
    q = query.lower().strip()
    mails = [m for m in _fetch_mail(token, "newer_than:7d", 50) if m.get("unsubscribe")]
    matches = [m for m in mails if q in m["from"].lower()]
    if not matches:
        return f"Geen afzender gevonden voor '{query}' in de mail van de laatste 7 dagen."

    naam = matches[0]["from"].split("<")[0].strip() or matches[0]["from"]
    mailto, http = _parse_unsubscribe_links(matches[0]["unsubscribe"])

    acted = []
    if mailto:
        parsed = urlparse(mailto)
        addr = parsed.path
        params = parse_qs(parsed.query)
        subject = (params.get("subject") or ["unsubscribe"])[0]
        body = (params.get("body") or [""])[0]
        try:
            send_mail(token, addr, subject, body or f"Please unsubscribe {addr}")
            acted.append(f"unsubscribe-mail verstuurd naar {addr}")
        except SystemExit:
            return f"Kon de unsubscribe-mail naar {addr} niet versturen (check de serverlogs)."
    if http:
        try:
            r = requests.get(http, timeout=15)
            acted.append(f"unsubscribe-link geopend (HTTP {r.status_code})")
        except Exception as exc:
            acted.append(f"unsubscribe-link kon niet worden geopend ({exc})")
    if not acted:
        return f"Geen geldige unsubscribe-link gevonden voor {naam}."

    spam_n = label_messages_spam(token, [m["id"] for m in matches])
    return (
        f"✅ Ge-unsubscribed bij {naam}: " + "; ".join(acted) +
        f". {spam_n} bestaand bericht(en) als SPAM gelabeld."
    )


def build_digest(events: list, mails: list) -> str:
    """Compose the daily digest text the agent will send you at 08:00."""
    lines = [f"Goedemorgen David! Overzicht van {datetime.now(TZ).strftime('%A %d %B')}.\n"]

    lines.append("AGENDA:")
    if events:
        for event in events:
            start = datetime.fromisoformat(event["start"]["dateTime"])
            end = datetime.fromisoformat(event["end"]["dateTime"])
            lines.append(f"  {start.strftime('%H:%M')}-{end.strftime('%H:%M')}  {event.get('summary', '(no title)')}")
    else:
        lines.append("  Niets gepland vandaag.")

    lines.append("\nONGELEZEN MAIL (laatste 24 uur):")
    if mails:
        for mail in mails:
            sender = mail["from"].split("<")[0].strip() or mail["from"]
            lines.append(f"  - {mail['subject']}  ({sender})")
    else:
        lines.append("  Geen ongelezen mail!")

    return "\n".join(lines)


if __name__ == "__main__":
    access_token = get_access_token()
    print("Fetching calendar and mail...")
    digest = build_digest(get_today_events(access_token), get_unread_mail(access_token))
    print()
    print(digest)