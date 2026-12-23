"""
PersonalAgent - usage module (step 9.5)

What this file does:
    - SQLite-databasje (usage.db, pad aanpasbaar via env var USAGE_DB) met een
      tabel `usage` (ts, date, model, input_tokens, output_tokens, euros)
    - Elke Mistral-call wordt weggeschreven met de ECHTE usage-cijfers uit de
      API-response (server.py en digest.py roepen record() na elke call)
    - Tool-calls komen in `tool_calls` met status/latency en zonder URL's of queries
    - Euros berekend met PRICES (per miljoen tokens, input/output)
    - Drempel: zodra er sinds de laatste alert weer 1 euro is verbruikt, geeft
      record() een Telegram-waarschuwing terug (breakdown per model + maandtotaal)
    - cost_summary(): tekstuele stand voor het /cost-commando in server.py

Prijzen (november 2026, docs.mistral.ai/inference/pricing): let op, de officiële
    tabel geeft USD; de console rekent in EUR. De bedragen hieronder zijn de
    USD-tarieven als conservatieve benadering; mistral-medium-latest staat
    NIET in de publieke tabel (regionaal model), dus die twee tarieven zijn een
    schatting (Medium 3.5: gauw even tegen de console-check Billing prijzen).

Setup:
    1. Sla op als utils/usage.py (layout sinds 21-11: modules in utils/)
    2. In server.py: from utils import usage, en na elke model-call usage.record(...)
       (zie de agent-server canvas), plus het /cost-commando
    3. In utils/digest.py: de classify-call logt ook mee
"""

import json
import os
import sqlite3
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Amsterdam")
DB_PATH = os.environ.get("USAGE_DB", "usage.db")
ALERT_DREMPEL = 1.0  # euro verbruik sinds de vorige alert

# (input, output) per 1 miljoen tokens - zie docstring voor de bron en caveats
PRICES = {
    "mistral-medium-latest": (1.50, 7.50),   # SCHATTING: check even in de console
    "mistral-large-4": (0.70, 2.10),
    "mistral-large-2512": (0.70, 2.10),
    "mistral-small-4": (0.15, 0.60),
    "ministral-3-8b": (0.15, 0.15),
    "ministral-3-14b": (0.20, 0.20),
    "ministral-3-3b": (0.10, 0.10),
    "ministral-8b-2512": (0.15, 0.15),
    "ministral-14b-2512": (0.20, 0.20),
    "codestral-2508": (0.30, 0.90),
    "glm-5-3": (1.40, 4.40),
    "glm-5-3-flash": (0.15, 0.50),
    "deepseek-v4-1-flash-1017": (0.30, 1.20),
    "default": (1.50, 7.50),  # onbekend model: zwaarste schatting aanhouden
}

_lock = threading.Lock()


def _connect() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH)
    con.execute(
        """CREATE TABLE IF NOT EXISTS usage (
               ts TEXT NOT NULL,
               date TEXT NOT NULL,
               model TEXT NOT NULL,
               input_tokens INTEGER NOT NULL,
               output_tokens INTEGER NOT NULL,
               euros REAL NOT NULL)"""
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)"
    )
    con.execute(
        """CREATE TABLE IF NOT EXISTS tool_calls (
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               ts TEXT NOT NULL,
               chat_id TEXT,
               name TEXT NOT NULL,
               status TEXT NOT NULL,
               latency_ms REAL NOT NULL,
               metadata TEXT NOT NULL DEFAULT '{}')"""
    )
    return con


def record(model: str, input_tokens: int, output_tokens: int) -> str | None:
    """Schrijf 1 model-call weg. Geeft een Telegram-waarschuwing terug zodra
    de drempel (1 euro sinds de laatste alert) is gehaald, anders None."""
    pin, pout = PRICES.get(model, PRICES["default"])
    euros = input_tokens / 1e6 * pin + output_tokens / 1e6 * pout
    now = datetime.now(TZ)

    with _lock:
        con = _connect()
        try:
            con.execute(
                "INSERT INTO usage VALUES (?,?,?,?,?,?)",
                (now.isoformat(), now.strftime("%Y-%m-%d"),
                 model, input_tokens, output_tokens, euros),
            )
            con.commit()
            alert = _threshold_check(con)
            con.commit()
        finally:
            con.close()
    return alert


def record_tool(
    name: str,
    status: str,
    latency_ms: float,
    chat_id: int | None = None,
    metadata: dict | None = None,
) -> None:
    """Log een tool-call zonder URL's, queries of andere gevoelige argumenten."""
    now = datetime.now(TZ)
    with _lock:
        con = _connect()
        try:
            con.execute(
                """INSERT INTO tool_calls
                   (ts, chat_id, name, status, latency_ms, metadata)
                   VALUES (?,?,?,?,?,?)""",
                (
                    now.isoformat(),
                    str(chat_id) if chat_id is not None else None,
                    name,
                    status,
                    latency_ms,
                    json.dumps(metadata or {}, ensure_ascii=False),
                ),
            )
            con.commit()
        finally:
            con.close()


def _threshold_check(con: sqlite3.Connection) -> str | None:
    """Drempelcheck na elke schrijfactie (reset: alert-tijdstip bewaard in settings)."""
    row = con.execute(
        "SELECT value FROM settings WHERE key='last_alert_ts'"
    ).fetchone()
    last_ts = row[0] if row else None
    venster = last_ts or "0000-01-01T00:00:00"

    totaal = con.execute(
        "SELECT COALESCE(SUM(euros),0) FROM usage WHERE ts > ?", (venster,)
    ).fetchone()[0]
    if totaal < ALERT_DREMPEL:
        return None

    now = datetime.now(TZ)
    con.execute(
        "INSERT OR REPLACE INTO settings VALUES ('last_alert_ts', ?)",
        (now.isoformat(),),
    )

    breakdown = con.execute(
        """SELECT model, COUNT(*), SUM(euros) FROM usage
           WHERE ts > ? GROUP BY model ORDER BY SUM(euros) DESC""",
        (venster,),
    ).fetchall()
    maand_start = now.strftime("%Y-%m") + "-01"
    maandtotaal = con.execute(
        "SELECT COALESCE(SUM(euros),0) FROM usage WHERE date >= ?",
        (maand_start,),
    ).fetchone()[0]

    lines = [f"⚠️ KOSTENALERT: €{totaal:.2f} API-gebruik sinds de vorige alert."]
    lines.append("Per model:")
    for model, n, eu in breakdown:
        lines.append(f"  - {model}: {n} calls, €{eu:.3f}")
    lines.append(f"Maandtotaal ({now.strftime('%B')} tot nu): €{maandtotaal:.2f}.")
    lines.append("Volgende alert komt weer bij +1 euro.")
    return "\n".join(lines)


def cost_summary() -> str:
    """De actuele stand voor het /cost-commando (ook goede testgreep)."""
    now = datetime.now(TZ)
    vandaag = now.strftime("%Y-%m-%d")
    maand_start = now.strftime("%Y-%m") + "-01"

    con = _connect()
    try:
        v = con.execute(
            "SELECT COALESCE(SUM(euros),0), COUNT(*) FROM usage WHERE date=?",
            (vandaag,),
        ).fetchone()
        m = con.execute(
            "SELECT COALESCE(SUM(euros),0), COUNT(*) FROM usage WHERE date>=?",
            (maand_start,),
        ).fetchone()
        t = con.execute(
            "SELECT COALESCE(SUM(euros),0), COUNT(*) FROM usage"
        ).fetchone()
        per = con.execute(
            """SELECT model, COUNT(*), SUM(euros) FROM usage
               WHERE date>=? GROUP BY model ORDER BY SUM(euros) DESC""",
            (maand_start,),
        ).fetchall()
    finally:
        con.close()

    lines = [
        "💰 KOSTEN (eigen telling op basis van API-usage):",
        f"  Vandaag ({vandaag}): €{v[0]:.4f} ({v[1]} calls)",
        f"  Deze maand: €{m[0]:.4f} ({m[1]} calls)",
        f"  Totaal ooit: €{t[0]:.4f} ({t[1]} calls)",
        "Per model deze maand:",
    ]
    for model, n, eu in per:
        lines.append(f"  - {model}: €{eu:.4f} ({n} calls)")
    return "\n".join(lines)