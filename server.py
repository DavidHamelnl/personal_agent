"""
PersonalAgent - agent server (steps 5 t/m 8)

What this file does:
    - FastAPI server with three routes:
        GET  /                -> health check ( {"status": "ok"} )
        POST /telegram/webhook -> receives Telegram messages, checks the secret token
        POST /agent           -> question as plain text (or {"text": ...}), answer as text;
                                  this is the endpoint the Siri shortcut will call later
    - Step 6 roundtrip: whatever you text the bot is echoed back (hardcoded)
    - Logs the chat id of your conversation: note it, it goes into .env

Setup (one time):
    1. Save as server.py next to google.py / whatsapp.py
    2. Add to .env:
           TELEGRAM_BOT_TOKEN=from BotFather
           TELEGRAM_WEBHOOK_SECRET=pick a random string yourself (e.g. agent-<random>)
    3. Install dependencies:
           uv add fastapi uvicorn
    4. Run locally:
           uv run server.py
    5. In a SECOND terminal, expose it to the internet and register the webhook:

           cloudflared tunnel --url http://127.0.0.1:8000
           # copy the trycloudflare.com URL it prints, then:
           curl "https://api.telegram.org/bot<TOKEN>/setWebhook" \
                -d "url=https://<trycloudflare-url>/telegram/webhook" \
                -d "secret_token=<same value as TELEGRAM_WEBHOOK_SECRET in .env>"

       (install cloudflared first with: brew install cloudflared)

    6. Send "hi" to your bot in Telegram -> it should answer "hi",
       and the server terminal prints your chat id.

    7. Put that chat id in .env as TELEGRAM_CHAT_ID (the scheduled digest
       needs it later, because a scheduled job has no incoming update).

Notes:
    - The secret-token check protects the webhook: Telegram adds header
      X-Telegram-Bot-Api-Secret-Token with every call. No challenge GET like
      Meta uses; registration happens via setWebhook.
    - Step 7: real answers via Mistral (no more echo).
    - Step 8: booking flow. One model call classifies the message AND answers
      (as JSON). Appointment with complete data -> books into Google Calendar
      via google.py; missing data -> counter-question; conflict -> question
      plus pending state until "gewoon boeken" / "nee, anders".
    - Step 8b: doorgestuurde berichten dragen de naam van de oorspronkelijke
      afzender mee als context, en de laatste 3 uitwisselingen per chat worden
      als geheugen meegegeven - zo kan "top, 27 december it is" tot een boeking
      leiden (evt. na een tegenvraag over het tijdstip).
    - Step 9.5: elke model-call wordt gelogd in usage.db (usage.py); bij elke
      euro sinds de laatste alert komt er automatisch een Telegram-waarschuwing,
      en /cost geeft direct de actuele stand.
    - Layout sinds 21-11-2026: server.py in de projectroot, alle modules in
      utils/ (google.py, digest.py, usage.py); imports via `from utils import ...`
    - Multi-model: MODELS-alias (small / medium / large), live wisselen met
      /model, standaard small (MISTRAL_MODEL in .env kan alias of volledig id
      zijn); de zelf-codeerfunctie (stap 17) komt straks standaard op large.
"""

import json
import os
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests
import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Request
from mistralai.client import Mistral  # mistralai>=3: class lives in mistralai.client

from utils import digest, google, usage  # eigen modules in utils/ (stap 9, 9.5, agenda)

load_dotenv()

TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_WEBHOOK_SECRET = os.environ["TELEGRAM_WEBHOOK_SECRET"]
MISTRAL_API_KEY = os.environ.get("MISTRAL_API_KEY")

# Modelkeuze sinds 21-11-2026: alias of volledig id in .env (MISTRAL_MODEL),
# default 'small'; live wisselen in Telegram met /model small|medium|large.
MODELS = {
    "small": "mistral-small-latest",
    "medium": "mistral-medium-latest",
    "large": "mistral-large-4",
}
_keuze = os.environ.get("MISTRAL_MODEL", "small")
active_model = MODELS.get(_keuze, _keuze)

# None until you add MISTRAL_API_KEY to .env -> server falls back to echo.
mistral_client = Mistral(api_key=MISTRAL_API_KEY) if MISTRAL_API_KEY else None

TELEGRAM_API = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"
TELEGRAM_CHAT_ID = int(os.environ["TELEGRAM_CHAT_ID"]) if os.environ.get("TELEGRAM_CHAT_ID") else None

app = FastAPI(title="PersonalAgent")

# De dagelijkse digest (08:00 Europe/Amsterdam) draait via cron-job.org die
# POST /digest aanroept - zie AGENTS.md. Geen in-app scheduler meer.


# --------------------------- telegram send ---------------------------

# Telegram weigert sendMessage met meer dan 4096 tekens (400 "message text is
# too long"); de maandagd digest ging daar overheen door het opruimblok.
TELEGRAM_MAX_LEN = 4096


def _split_message(text: str, max_len: int = TELEGRAM_MAX_LEN) -> list[str]:
    """Splitst een lange tekst in stukken van maximaal max_len tekens,
    het liefst op een regeleinde (anders op een spatie)."""
    if len(text) <= max_len:
        return [text]
    chunks = []
    rest = text
    while len(rest) > max_len:
        window = rest[:max_len]
        cut = window.rfind("\n")
        if cut < max_len // 2:
            cut = window.rfind(" ")
        if cut <= 0:
            cut = max_len
        chunks.append(rest[:cut])
        rest = rest[cut:].lstrip("\n")
    if rest:
        chunks.append(rest)
    return chunks


def send_telegram(chat_id: int, text: str) -> None:
    """Send a text message to a Telegram chat (step 6 core function).
    Teksten langer dan 4096 tekens worden in meerdere berichten verstuurd."""
    for chunk in _split_message(text):
        response = requests.post(
            f"{TELEGRAM_API}/sendMessage",
            json={"chat_id": chat_id, "text": chunk},
            timeout=30,
        )
        if response.status_code != 200:
            print("Telegram send error:", response.status_code, response.text)


# ------------------------- the agent brain (stap 8) ------------------

TZ = ZoneInfo("Europe/Amsterdam")

# Een afspraak die wacht op bevestiging ("gewoon boeken" / "nee, anders").
# Key = chat_id, waarde = de voorgestelde boeking. Verdwijnt bij herstart.
PENDING_BOOKING: dict = {}

# Recente gesprekscontext per chat (voor doorgestuurde bevestigingen en het
# beantwoorden van tegenvragen). Key = chat_id, waarde = lijst {role, content}.
# Verdwijnt ook bij herstart.
CHAT_HISTORY: dict = {}

# Een unsubscribe die wacht op bevestiging ("ja, kill <naam>") - stap 9c.
# Code-level confirm-gate: nooit op basis van één bericht zonder expliciete
# bevestiging. Key = chat_id, waarde = {"zoekterm": str}. Verdwijnt bij herstart.
PENDING_UNSUBSCRIBE: dict = {}


def ask_mistral(messages: list) -> tuple[str, "str | None"]:
    """Een call naar het model met de hele berichtenlijst; geeft (ruw antwoord,
    eventuele kosten-waarschuwing) terug - stap 9.5."""
    response = mistral_client.chat.complete(
        model=active_model,
        messages=messages,
    )
    # Stap 9.5: echte usage-cijfers wegschrijven (alert alleen bij drempel)
    alert = None
    usage_info = getattr(response, "usage", None)
    if usage_info:
        alert = usage.record(
            active_model,
            getattr(usage_info, "prompt_tokens", 0) or 0,
            getattr(usage_info, "completion_tokens", 0) or 0,
        )
    return response.choices[0].message.content, alert


def _extract_json(raw: str) -> dict | None:
    """ Stap 8: model-uitvoer parsen, ook als er code-fences omheen staan."""
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-z]*\s*|\s*```$", "", text).strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            return None
        try:
            data = json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            return None
    return data if isinstance(data, dict) else None


def _validate_appointment(data: dict) -> tuple[dict, list[str]]:
    """Controleer de verplichte velden. Geeft (boeking, ontbrekende-info)."""
    title = (data.get("title") or "").strip()
    date = (data.get("date") or "").strip()
    start = (data.get("start_time") or "").strip()
    end = (data.get("end_time") or "").strip()

    booking = {"title": title, "date": date, "start": start, "end": end}
    missing = []

    if not title:
        missing.append("waar gaat de afspraak over (een titel)?")
    try:
        datetime.strptime(date, "%Y-%m-%d")
    except ValueError:
        missing.append("op welke datum? (bijv. 'morgen' of 'maandag 30 november')")
    if start and end:
        try:
            s = datetime.strptime(start, "%H:%M")
            e = datetime.strptime(end, "%H:%M")
            if e <= s:
                missing.append("de eindtijd moet na de begintijd liggen")
        except ValueError:
            missing.append("van hoe laat tot hoe laat? (bijv. '4 uur tot half 6')")
    else:
        missing.append("van hoe laat tot hoe laat? (bijv. '4 uur tot half 6')")
    return booking, missing


def _book_event(booking: dict) -> tuple[str, str]:
    """Stap 8: Calendar is de bron van waarheid, geen lokale database.
    Geeft ("booked", "") of ("conflict", melding-over-het-conflict)."""
    token = google.get_access_token()
    events = google.get_events_for_day(token, booking["date"])

    new_start = datetime.strptime(
        f"{booking['date']} {booking['start']}", "%Y-%m-%d %H:%M"
    ).replace(tzinfo=TZ)
    new_end = datetime.strptime(
        f"{booking['date']} {booking['end']}", "%Y-%m-%d %H:%M"
    ).replace(tzinfo=TZ)

    for event in events:
        if "dateTime" in event.get("start", {}):
            e_start = datetime.fromisoformat(event["start"]["dateTime"])
            e_end = datetime.fromisoformat(event["end"]["dateTime"])
            window = f"{e_start.strftime('%H:%M')}-{e_end.strftime('%H:%M')}"
        else:  # hele dag (start met 'date' i.p.v. 'dateTime'): hele dag bezet
            e_start = new_start.replace(hour=0, minute=0, second=0, microsecond=0)
            e_end = e_start + timedelta(days=1)
            window = "de hele dag"

        if new_start < e_end and new_end > e_start:  # overlap met bestaande
            return (
                "conflict",
                f"⚠️ Pas op: op dat moment heb je al "
                f"'{event.get('summary', '(zonder titel)')}' ({window}). "
                "Zullen we het gewoon boeken, of liever een ander moment?",
            )

    google.create_event(
        token, booking["title"], booking["date"], booking["start"], booking["end"]
    )
    return "booked", ""


def handle_message(
    text: str, chat_id: int | None = None, sender_note: str | None = None
) -> str:
    """Stap 8: 1 model-call die het bericht classificeert EN beantwoordt
    (JSON). Afspraak met volledige data boekt meteen; ontbrekende data
    geeft een tegenvraag; een conflict start een bevestigings-flow."""
    # ---- stap 9c: unsubscribe via Gmail, met code-level confirm-gate ----
    if chat_id is not None:
        low = text.lower().strip()
        if chat_id in PENDING_UNSUBSCRIBE:
            z = PENDING_UNSUBSCRIBE.pop(chat_id)["zoekterm"]
            if low == "ja" or f"kill {z}" in low or "ja, kill" in low or "doe maar" in low or "ga je gang" in low:
                try:
                    token = google.get_access_token()
                    return google.unsubscribe_sender(token, z)
                except SystemExit:
                    return "Sorry, Gmail liet het afweten tijdens het unsubscriben (check de serverlogs)."
            if low in ("nee", "nop") or "annuleer" in low or "liever niet" in low or "cancel" in low:
                return "Oké, niks verstuurd."
            # iets anders: pending laten vallen, bericht normaal afhandelen
        else:
            m = re.match(r"(?:kill afzender|unsubscribe|uitschrijven)\s+(.+)", low)
            if m:
                z = m.group(1).strip()
                PENDING_BOOKING.pop(chat_id, None)
                PENDING_UNSUBSCRIBE[chat_id] = {"zoekterm": z}
                return (f"Je wilt '{z}' unsubscriben: ik verstuur dan de unsubscribe-mail "
                        f"via Gmail en label recente berichten van die afzender als SPAM. "
                        f"Bevestig met: 'ja, kill {z}'")

    if mistral_client is None:
        return text  # nog geen API key: step 6 echo-gedrag

    # Lag er al een boeking op antwoord te wachten?
    if chat_id is not None and chat_id in PENDING_BOOKING:
        low = text.lower().strip()
        if any(w in low for w in ("gewoon boeken", "boek maar", "doe maar", "ja hoor", "ga je gang")):
            booking = PENDING_BOOKING.pop(chat_id)
            try:
                token = google.get_access_token()
                google.create_event(
                    token, booking["title"], booking["date"],
                    booking["start"], booking["end"],
                )
            except SystemExit:
                return "Sorry, de agenda liet het afweten tijdens het boeken (check de serverlogs)."
            return (f"✅ Toch geboekt: {booking['title']}, "
                    f"{booking['date']} {booking['start']}-{booking['end']}.")
        if any(w in low for w in ("ander", "anders", "liever niet", "cancel")) or low in ("nee", "nop"):
            PENDING_BOOKING.pop(chat_id)
            return "Oké, er is nog niks geboekt. Wanneer moet het dan worden?"
        # Iets anders: vergeten die pending, gewoon als nieuw bericht behandelen
        PENDING_BOOKING.pop(chat_id)

    now = datetime.now(TZ)
    system_prompt = (
        "You are PersonalAgent, David's personal assistant (Amsterdam). "
        f"Today is {now.strftime('%A %d %B %Y')}, the time is {now.strftime('%H:%M')}, "
        "timezone Europe/Amsterdam. "
        "You ALWAYS answer with ONE JSON object, no text before or after, no markdown, "
        "with exactly these keys: "
        '{"type": "chat", "agenda" or "appointment", "reply": string or null, '
        '"title": string or null, "date": "YYYY-MM-DD" or null, '
        '"start_time": "HH:MM" or null, "end_time": "HH:MM" or null}\n'
        "Rules:\n"
        "- If the message asks to schedule, book or add something to the calendar: "
        '"type" = "appointment". Fill in only what the message or the earlier '
        "conversation context clearly gives; null for anything else. Convert "
        "relative dates like 'tomorrow' or 'next week' to a real YYYY-MM-DD date. "
        "If there is no end time but an obvious default duration exists "
        "(drinks/dinner 1.5 hours, sport 1 hour, a meeting 1 hour), you may "
        "fill it in.\n"
        '- If the message asks what is on the calendar/agenda for today, tomorrow '
        'or a specific day ("wat staat er op de agenda", "hoe ziet mijn dag eruit", '
        '"ben ik vrij op vrijdag?"): "type" = "agenda". Then fill "date" with the '
        'YYYY-MM-DD being asked about (calculated from today; no day mentioned = '
        'today, so "date" null). "reply" and all other keys null.\n'
        "- The current message may confirm an appointment ('top, 27 december it "
        "is') or answer the assistant's earlier counter-question ('van 3 uur'). "
        "Then combine it with the earlier context (including a name from a "
        "[Doorgetstuurd bericht van ...] note) to fill in the appointment "
        "fields.\n"
        '- Any other message: "type" = "chat" and put your brief, normal answer in '
        '"reply" (in David\'s language, usually Dutch). All other keys null.\n'
        "- CRITICAL: in a chat reply you must NEVER claim that you scheduled, booked, "
        "added or changed anything in the calendar. If the user wants anything booked "
        'or planned, the type MUST be "appointment". Never confirm an action you '
        "did not perform."
    )

    # Context meegeven: doorgestuurde afzender + recente gespreksregels
    user_content = text
    if sender_note:
        user_content = f"[Doorgestuurd bericht van {sender_note}]\n{text}"
    history = CHAT_HISTORY.get(chat_id, []) if chat_id is not None else []

    try:
        raw, cost_alert = ask_mistral(
            [{"role": "system", "content": system_prompt}, *history,
             {"role": "user", "content": user_content}]
        )
    except Exception as exc:  # stap 10 maakt dit netter
        print("Mistral error:", exc)
        return "Sorry, er ging iets mis bij het antwoorden (check de serverlogs)."

    # Stap 9.5: kostenwaarschuwing meteen sturen (komt maar 1x per euro voor)
    if cost_alert:
        doel = chat_id if chat_id is not None else TELEGRAM_CHAT_ID
        if doel:
            send_telegram(doel, cost_alert)
        else:
            print("[cost-alert]", cost_alert)

    data = _extract_json(raw)
    if not data or data.get("type") not in ("chat", "agenda", "appointment"):
        print("[agent] geen geldige JSON, ruw antwoord:", raw[:200])
        return raw  # geen geldige JSON: behandel de hele tekst als antwoord

    print(f"[agent] type={data.get('type')!r} title={data.get('title')!r} "
          f"date={data.get('date')!r} {data.get('start_time')!r}-{data.get('end_time')!r}")

    if data["type"] == "chat":
        return data.get("reply") or "(leeg antwoord)"
        # agenda: echte events ophalen en als leesbare lijst antwoorden
        
    if data["type"] == "agenda":
        dag = data.get("date")
        try:
            token = google.get_access_token()
            events = (google.get_events_for_day(token, dag)
                      if dag else google.get_today_events(token))
        except SystemExit:
            return "Sorry, de Google-agenda liet het afweten (check de serverlogs)."
        if not events:
            return (f"Geen afspraken op {dag}." if dag
                    else "Geen afspraken vandaag.")

        def _hhmm(s):
            s = s or ""
            return s[11:16] if "T" in s else s[:5]

        regels = [f"📅 Agenda voor {dag or 'vandaag'}:"]
        for ev in events:
            titel = ev.get("summary") or ev.get("title") or "(zonder titel)"
            start = (ev.get("start") or {}).get("dateTime") if isinstance(ev.get("start"), dict) else ev.get("start_time")
            eind = (ev.get("end") or {}).get("dateTime") if isinstance(ev.get("end"), dict) else ev.get("end_time")
            if start and eind:
                regels.append(f"- {_hhmm(start)}-{_hhmm(eind)} {titel}")
            else:
                regels.append(f"- {titel} (hele dag)")
        return "\n".join(regels)

    # appointment: valideren in code, nooit gokken
    booking, missing = _validate_appointment(data)
    if missing:
        return "Zeker! Ik mis alleen nog: " + " En ook: ".join(missing)

    try:
        status, info = _book_event(booking)
    except SystemExit:
        return "Sorry, de Google-agenda liet het afweten (check de serverlogs)."

    if status == "booked":
        return (f"✅ Geboekt: {booking['title']}, {booking['date']} "
                f"van {booking['start']} tot {booking['end']}.")
    # conflict: onthouden en aan David vragen wat-ie wil
    if chat_id is not None:
        PENDING_BOOKING[chat_id] = booking
    return info


# ------------------------------ routes -------------------------------

@app.get("/")
def health() -> dict:
    return {"status": "ok"}


@app.post("/telegram/webhook")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str = Header(default=""),
) -> dict:
    # Only accept calls that carry our secret (set at setWebhook time).
    if x_telegram_bot_api_secret_token != TELEGRAM_WEBHOOK_SECRET:
        raise HTTPException(status_code=403, detail="forbidden")

    update = await request.json()
    message = update.get("message") or update.get("edited_message")
    if not message or "text" not in message:
        return {"ok": True}  # stickers, photos etc: ignore for now

    chat_id = message["chat"]["id"]
    text = message["text"]

    # Log line: this is where you find your chat id (put it in .env later).
    print(f"[telegram] chat_id={chat_id} from={message['chat'].get('first_name')} text={text!r}")

    # Stap 9.5: /cost-commando: huidige token-spend zonder model-call
    if text.strip() == "/cost":
        send_telegram(chat_id, usage.cost_summary())
        return {"ok": True}

    # Multi-model: /model wisselt het actieve chatmodel
    if text.strip().startswith("/model"):
        global active_model
        parts = text.split()
        if len(parts) == 1:
            opties = "\n".join(f"  /model {k} -> {v}" for k, v in MODELS.items())
            send_telegram(chat_id, f"Actief: {MODELS.get(active_model, active_model)}\n{opties}")
        elif parts[1] in MODELS:
            active_model = MODELS[parts[1]]
            send_telegram(chat_id, f"✅ Ik antwoord nu met {active_model}.")
        else:
            send_telegram(chat_id, "Onbekend model; kies small, medium of large.")
        return {"ok": True}

    # Stap 8b: doorgestuurde berichten (met de naam van de oorspronkelijke
    # afzender als context) plus gespreksgeheugen per chat
    origin = message.get("forward_origin") or {}
    sender_note = (
        origin.get("sender_user_name")
        or (origin.get("sender_user") or {}).get("first_name")
        or (origin.get("sender_user") or {}).get("username")
        or (origin.get("chat") or {}).get("title")
    )
    reply = handle_message(text, chat_id, sender_note)
    send_telegram(chat_id, reply)

    # Gespreksgeheugen bijhouden: laatste 3 uitwisselingen per chat
    history = CHAT_HISTORY.setdefault(chat_id, [])
    history.append({"role": "user", "content": text})
    history.append({"role": "assistant", "content": reply})
    del history[:-6]  # houd maximaal de laatste 6 regels (3 uitwisselingen) over

    return {"ok": True}


@app.post("/agent")
async def agent_endpoint(
    request: Request,
    x_telegram_bot_api_secret_token: str = Header(default=""),
) -> dict:
    """Question in, answer out. Dit is wat de Siri-shortcut aanroept.
    Vereist dezelfde secret-token header als de andere endpoints (side-effect:
    kost Mistral-credits). Vraag + antwoord gaan ook als kopie naar Telegram."""
    if x_telegram_bot_api_secret_token != TELEGRAM_WEBHOOK_SECRET:
        raise HTTPException(status_code=403, detail="forbidden")
    try:
        body = await request.json()
        question = body.get("text", "") if isinstance(body, dict) else ""
    except Exception:
        question = (await request.body()).decode("utf-8", errors="replace").strip()

    if not question:
        raise HTTPException(status_code=400, detail="no question provided")

    # Stap 8: chat of boeken (geen chat_id -> geen bevestigings-flow)
    answer = handle_message(question)
    # Stap 13: kopie naar Telegram zodat je het gesprek daar terugziet
    if TELEGRAM_CHAT_ID:
        send_telegram(TELEGRAM_CHAT_ID, f"🎙️ Via Siri: {question}\n\n{answer}")
    return {"answer": answer}


@app.post("/digest")
async def digest_endpoint(
    request: Request,
    x_telegram_bot_api_secret_token: str = Header(default=""),
) -> dict:
    """Stap 9-testgreep: forceer de digest NU (verstuurt naar TELEGRAM_CHAT_ID
    en geeft de tekst ook terug als JSON, handig zonder Telegram).
    Zelfde poortwachter als de Telegram-webhook: alleen met de juiste
    secret-token header (de cron-job stuurt die mee)."""
    if x_telegram_bot_api_secret_token != TELEGRAM_WEBHOOK_SECRET:
        raise HTTPException(status_code=403, detail="forbidden")
    if not TELEGRAM_CHAT_ID:
        raise HTTPException(status_code=400, detail="TELEGRAM_CHAT_ID niet gezet in .env")
    text = digest.build_daily_digest()
    send_telegram(TELEGRAM_CHAT_ID, text)
    return {"sent": True, "digest": text}


if __name__ == "__main__":
    # Lokaal luistert de server op 127.0.0.1:8000. Op Fly (stap 11) komt
    # HOST=0.0.0.0 en PORT via de fly.toml [env] binnen.
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))
    print(f"PersonalAgent server listening on http://{host}:{port}")
    uvicorn.run(app, host=host, port=port)