"""
PersonalAgent - digest module (step 9)

What this file does:
    - Bouwt de tekst van de dagelijkse digest (bedoeld voor 08:00 Europe/Amsterdam):
      agenda van vandaag + ongelezen mail van de laatste 24 uur
      (het mail-gedeelte alleen wanneer server.py include_mail=True doorgeeft:
      om de 3 dagen i.p.v. elke dag)
    - Mail wordt EERST in code gesorteerd: een List-Unsubscribe-header =
      abonnementskandidaat; de rest beoordeelt het model: belangrijk / kan weg
    - Op maandag zit er een extra opruimblok onderaan: bulk-afzenders van de
      laatste 7 dagen met unsubscribe-link ("abonnementen om te killen")
    - server.py verstuurt de tekst via send_telegram en schakelt 'm in via een
      cron-job (08:00); forceren voor test: POST /digest

Setup:
    1. Sla op als utils/digest.py (layout sinds 21-11: modules in utils/)
    2. In server.py: from utils import digest (zie de agent-server canvas)
"""

import json
import os
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from mistralai.client import Mistral  # mistralai>=3: class lives in mistralai.client

from utils import google, usage  # eigen modules in utils/ (agenda + kosten-tracker)

load_dotenv()

MISTRAL_API_KEY = os.environ.get("MISTRAL_API_KEY")
# Mail-classificatie is simpel routinewerk: klein model is prima (en 10x goedkoper)
MODELS = {
    "small": "mistral-small-latest",
    "medium": "mistral-medium-latest",
    "large": "mistral-large-4",
}
_keuze = os.environ.get("MISTRAL_MODEL", "small")
active_model = MODELS.get(_keuze, _keuze)

mistral_client = Mistral(api_key=MISTRAL_API_KEY) if MISTRAL_API_KEY else None


def _kort(sender: str) -> str:
    """'Anna Jansen <anna@x.nl>' -> 'Anna Jansen'."""
    naam = sender.split("<")[0].strip()
    return naam or sender


DAGEN = ["maandag", "dinsdag", "woensdag", "donderdag", "vrijdag", "zaterdag", "zondag"]
MAANDEN = ["januari", "februari", "maart", "april", "mei", "juni", "juli",
           "augustus", "september", "oktober", "november", "december"]


def _datum_nl(d) -> str:
    """Locale-onafhankelijke Nederlandse datum ('zaterdag 21 november')."""
    return f"{DAGEN[d.weekday()]} {d.day} {MAANDEN[d.month - 1]}"


def _clean_unsub_link(raw: str) -> str:
    """'<https://...>, <mailto:...>' -> alleen de eerste http(s)-link."""
    match = re.search(r"https?://[^>,\s]+", raw)
    return match.group(0) if match else raw.strip()


def _parse_json_array(raw: str) -> list | None:
    """JSON-array uit model-uitvoer parsen (ook met code-fences eromheen)."""
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-z]*\s*|\s*```$", "", text).strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("["), text.rfind("]")
        if start == -1 or end <= start:
            return None
        try:
            data = json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            return None
    return data if isinstance(data, list) else None


def _classify_mails(mails: list) -> tuple[dict, "str | None"]:
    """Het model beoordeelt de niet-bulk ongelezen mail: belangrijk of kan weg.
    Geeft ({index: {"belangrijk": bool, "waarom": str}}, kostenalert | None)."""
    if not mails or mistral_client is None:
        return {}, None

    numbered = [
        {"n": i, "van": m["from"], "onderwerp": m["subject"],
         "snippet": m.get("snippet", "")[:150]}
        for i, m in enumerate(mails)
    ]
    system_prompt = (
        "You judge whether e-mails are important for David or can be ignored. "
        "Answer ONLY with a JSON array, nothing else, one item per given mail: "
        '[{"n": <number>, "belangrijk": true or false, "waarom": "<korte reden in het Nederlands>"}]\n'
        "Be strict: newsletters, notifications and promotions are never important."
    )
    alert = None
    try:
        response = mistral_client.chat.complete(
            model=active_model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps(numbered, ensure_ascii=False)},
            ],
        )
        # Stap 9.5: ook deze call telt mee in de kosten-tracker
        usage_info = getattr(response, "usage", None)
        if usage_info:
            alert = usage.record(
                active_model,
                getattr(usage_info, "prompt_tokens", 0) or 0,
                getattr(usage_info, "completion_tokens", 0) or 0,
            )
        data = _parse_json_array(response.choices[0].message.content)
    except Exception as exc:
        print("Mistral error (digest):", exc)
        return {}, None

    if not data:
        return {}, alert
    return {item["n"]: item for item in data if isinstance(item, dict) and "n" in item}, alert


def build_daily_digest(include_mail: bool = True) -> str:
    """Stap 9: de volledige digest-tekst (agenda + mail, op maandag met
    opruimblok). include_mail=False -> alleen agenda (mail om de 3 dagen)."""
    token = google.get_access_token()
    now = datetime.now(ZoneInfo("Europe/Amsterdam"))

    events = google.get_today_events(token)
    mails = google.get_unread_mail(token) if include_mail else []

    # Eerst sorteren in code: List-Unsubscribe-header = abonnementskandidaat
    bulk = [m for m in mails if m.get("unsubscribe")]
    rest = [m for m in mails if not m.get("unsubscribe")]
    verdicts, kost_alarm = _classify_mails(rest)

    belangrijk = []
    kan_weg = []
    for i, mail in enumerate(rest):
        verdict = verdicts.get(i)
        if verdict is None:
            belangrijk.append((mail, None))  # model uitgevallen: dan maar tonen
        elif verdict.get("belangrijk"):
            belangrijk.append((mail, verdict.get("waarom", "")))
        else:
            kan_weg.append(mail)

    lines = [f"Goedemorgen David! Overzicht van {_datum_nl(now)}.\n"]

    lines.append("AGENDA VAN VANDAAG:")
    if events:
        for event in events:
            start = datetime.fromisoformat(event["start"]["dateTime"])
            end = datetime.fromisoformat(event["end"]["dateTime"])
            lines.append(
                f"  {start.strftime('%H:%M')}-{end.strftime('%H:%M')}  "
                f"{event.get('summary', '(zonder titel)')}"
            )
    else:
        lines.append("  Niets gepland vandaag.")

    if include_mail:
        lines.append("\nONGELEZEN MAIL (laatste 3 dagen):")
        if not mails:
            lines.append("  Geen ongelezen mail!")
        else:
            for mail, waarom in belangrijk:
                extra = f" - {waarom}" if waarom else ""
                lines.append(f"  - {mail['subject']}  ({_kort(mail['from'])}){extra}")
            if kan_weg:
                lines.append("  KAN WEG (niet belangrijk):")
                for mail in kan_weg:
                    lines.append(f"  - {mail['subject']}  ({_kort(mail['from'])})")
            if bulk:
                lines.append(
                    f"  ({len(bulk)} nieuwsbrief-achtig, zie het opruimblok op maandag)"
                )

    # ---- stap 9b: opruimblok, alleen op maandag ----
    if now.weekday() == 0:
        lines.append("\nOPRUIMBLOK (mail van de laatste 7 dagen):")
        week = google.get_week_mails(token)
        by_sender = {}
        for mail in week:
            if not mail.get("unsubscribe"):
                continue
            key = _kort(mail["from"])
            by_sender.setdefault(key, {"count": 0, "link": _clean_unsub_link(mail["unsubscribe"])})
            by_sender[key]["count"] += 1

        if by_sender:
            lines.append("  Abonnementen om te killen:")
            for sender, info in sorted(by_sender.items(), key=lambda kv: -kv[1]["count"]):
                lines.append(f"  - {sender} ({info['count']}x deze week): {info['link']}")
            lines.append("  Reageer met 'kill afzender <naam>' om direct te unsubscriben (stap 9c).")
        else:
            lines.append("  Geen abonnementsmail deze week. Clean!")

    if kost_alarm:
        lines.append("\n" + kost_alarm)

    return "\n".join(lines)