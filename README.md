# PersonalAgent

A personal AI assistant that lives in Telegram. It answers questions, manages your Google Calendar, books appointments via chat, and sends you a morning digest with your agenda and unread email.

Built with FastAPI, the Mistral AI API, Google Calendar/Gmail APIs, and deployed on Fly.io.

## Features

- **Telegram chatbot** — chat with the agent in Dutch or English via a Telegram bot
- **Calendar management** — ask "what's on my agenda today?" or book appointments by text ("book dinner with Anna on Friday at 7pm"); conflicts are detected and you get a confirmation prompt
- **Morning digest** — every Mon/Wed/Sat at 08:00 (Europe/Amsterdam) you get your agenda and unread mail, with newsletters flagged as skippable and a Monday cleanup block listing subscriptions to kill
- **Cost tracking** — every Mistral API call is logged to SQLite; you get a Telegram alert at each €1 spent, and `/cost` shows the current spend
- **Multi-model** — switch between Mistral small/medium/large live with `/model`
- **Tools** — safe AST-based calculations and optional web search/page opening with source citations; web tools are feature-flagged off by default
- **Siri shortcut endpoint** — `POST /agent` accepts plain text and returns an answer (for iOS Shortcuts integration)

## Architecture

```
Telegram ──webhook──▶ server.py (FastAPI)
                          │
                          ├──▶ Mistral API (chat, classification)
                          ├──▶ utils/google.py  (Calendar + Gmail)
                          ├──▶ utils/digest.py  (morning digest builder)
                          ├──▶ utils/calc.py    (safe arithmetic)
                          ├──▶ utils/web.py     (search + safe page opening)
                          └──▶ utils/usage.py   (SQLite cost/tool tracker)
                          ▲
cron-job.org ──POST /digest──┘   (Mon/Wed/Sat 08:00 Europe/Amsterdam)
```

| File | Purpose |
|---|---|
| `server.py` | FastAPI app: webhook, agent logic, booking flow, endpoints |
| `utils/google.py` | Google OAuth token refresh, Calendar events, Gmail reads/writes |
| `utils/digest.py` | Builds the daily digest text (agenda + classified mail) |
| `utils/calc.py` | AST-whitelist arithmetic evaluator without `eval()` |
| `utils/web.py` | Provider-independent search, safe URL fetching, extraction, and references |
| `utils/usage.py` | SQLite cost and tool-call tracker with €1 alert threshold |
| `fly.toml` | Fly.io deployment config (region `ams`, 256MB, `/data` volume) |
| `Dockerfile` | Container image for Fly.io (uv + Python 3.12) |

## API Endpoints

| Method | Path | Description |
|---|---|---|
| GET | `/` | Health check → `{"status": "ok"}` |
| POST | `/telegram/webhook` | Telegram webhook (requires `X-Telegram-Bot-Api-Secret-Token` header) |
| POST | `/agent` | Ask a question: body `{"text": "..."}` → `{"answer": "..."}`. Requires the `X-Telegram-Bot-Api-Secret-Token` header; Q&A is also copied to Telegram |
| POST | `/digest` | Trigger the digest now (requires the same secret header; used by cron-job.org) |

## Telegram Commands

| Command | What it does |
|---|---|
| `/cost` | Show current API spend (today / this month / all time, per model) |
| `/model` | Show active model and available options |
| `/model small\|medium\|large` | Switch the active Mistral model |

## Setup

### Prerequisites

- Python 3.12+ with [uv](https://docs.astral.sh/uv/)
- A Telegram bot token from [@BotFather](https://t.me/BotFather)
- A Mistral API key from [console.mistral.ai](https://console.mistral.ai)
- Google Cloud OAuth credentials (Gmail + Calendar scopes) — see `google_oauth_login.py`

### Local development

```bash
# Install dependencies
uv sync

# Copy .env.example to .env and fill in your secrets (see below)
cp .env.example .env

# Run the server
uv run server.py
```

The server listens on `http://127.0.0.1:8000` by default.

### Environment variables

All secrets live in `.env` (never in code or git). Required:

| Variable | Description |
|---|---|
| `TELEGRAM_BOT_TOKEN` | Bot token from BotFather |
| `TELEGRAM_WEBHOOK_SECRET` | Random string you choose; registered with `setWebhook` |
| `TELEGRAM_CHAT_ID` | Your Telegram chat ID (logged on first message) |
| `MISTRAL_API_KEY` | API key from console.mistral.ai |
| `MISTRAL_MODEL` | `small`, `medium`, `large`, or a full model ID (default: `small`) |
| `GOOGLE_CLIENT_ID` | From your Google Cloud OAuth client |
| `GOOGLE_CLIENT_SECRET` | From your Google Cloud OAuth client |
| `GOOGLE_REFRESH_TOKEN` | Obtained via `google_oauth_login.py` |
| `USAGE_DB` | Path to the SQLite usage database (default: `usage.db`) |

### Optional web research

Web tools are disabled by default. Configure `TAVILY_API_KEY` locally or through `fly secrets set`, then explicitly enable the flags you need.

| Variable | Default | Description |
|---|---|---|
| `WEB_SEARCH_ENABLED` | `false` | Enable the Tavily-backed `web_search` tool |
| `WEB_OPEN_URL_ENABLED` | `false` | Enable safe HTML/plain-text page opening |
| `WEB_SEARCH_PROVIDER` | `tavily` | Search provider behind the stable tool schema |
| `TAVILY_API_KEY` | unset | Tavily secret; never commit it |
| `WEB_CHAT_RATE_LIMIT` | `10` | Web calls per chat per rate window |
| `WEB_GLOBAL_RATE_LIMIT` | `60` | Web calls globally per rate window |
| `WEB_RATE_WINDOW_SECONDS` | `60` | Rate-limit window in seconds |

Version 1 opens at most two pages per question, returns at most five search results, and does not render JavaScript. See `PLANNING.md` steps 21–22 for the full contract and deferred rendering phase.

### Telegram webhook (local testing)

```bash
# Expose the local server
cloudflared tunnel --url http://127.0.0.1:8000

# Register the webhook (use the trycloudflare.com URL from above)
curl "https://api.telegram.org/bot<TOKEN>/setWebhook" \
  -d "url=https://<trycloudflare-url>/telegram/webhook" \
  -d "secret_token=<TELEGRAM_WEBHOOK_SECRET>"
```

## Siri shortcut (iOS)

Create a shortcut named **agent** on your iPhone:

1. **Dictate Text** (or *Ask for Input* with text) → this is your question
2. **Get Contents of URL**:
   - URL: `https://david-personalagent.fly.dev/agent`
   - Method: `POST`
   - Header: `X-Telegram-Bot-Api-Secret-Token` = your `TELEGRAM_WEBHOOK_SECRET` value
   - Request Body: JSON → `{"text": <Dictated Text>}`
3. **Get Dictionary Value**: key `answer` from the Contents of URL
4. **Speak Text**: the dictionary value (reads the answer aloud)

The server also posts a copy of the question + answer to your Telegram, so the conversation is visible there. Add the shortcut to your home screen or Siri ("Hey Siri, agent").

## Deployment (Fly.io)

```bash
# Set secrets (first time only)
fly secrets set TELEGRAM_BOT_TOKEN=... TELEGRAM_WEBHOOK_SECRET=... \
  TELEGRAM_CHAT_ID=... MISTRAL_API_KEY=... MISTRAL_MODEL=small \
  GOOGLE_CLIENT_ID=... GOOGLE_CLIENT_SECRET=... GOOGLE_REFRESH_TOKEN=...

# Deploy
fly deploy

# Verify
fly logs   # look for "Application startup complete"
fly status
```

The digest is triggered externally by [cron-job.org](https://cron-job.org) which POSTs to `/digest` on Mon/Wed/Sat at 08:00 Europe/Amsterdam with the secret token header.

## License

Personal project — not licensed for public use.
