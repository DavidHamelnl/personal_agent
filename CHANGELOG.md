# CHANGELOG

## 2026-12-23
- **Status:** onderstaande wijzigingen zijn lokaal getest, maar nog niet live op Fly; Fly secrets synchroniseren en deployen moeten nog gebeuren
- Stap 19: AST-gebaseerde calc-tool zonder `eval()` toegevoegd en in de agent geïntegreerd
- Stap 21: `utils/web.py` toegevoegd met Tavily `web_search`, veilig `open_url` (SSRF/DNS/redirect/robots-beveiliging, limieten, caching en rate limits), reference-citations voor Telegram/Siri en feature flags; JavaScript-rendering blijft uitgesteld
- `utils/usage.py` logt nu ook tool-calls; README en tests uitgebreid voor calc, web, citations en usage
- `fly.toml` bevat `WEB_SEARCH_PROVIDER=tavily`, `WEB_SEARCH_ENABLED=true` en `WEB_OPEN_URL_ENABLED=true`; configuratie lokaal gevalideerd
- `google_auth_check.py` toegevoegd als lokale, gitignored read-only check voor client JSON, token refresh, scopes, Gmail en Calendar
- Credentials lokaal geroteerd en read-only getest: Google re-consent + Gmail/Calendar OK; Mistral primary key + active model OK; Tavily search OK; WhatsApp metadata OK; Telegram `getMe` OK na tokenrotatie. Geen testberichten verstuurd en geen Google-data gewijzigd
- Verificatie: 67 tests + 65 subtests geslaagd. Fly secrets nog synchroniseren, Telegram-webhook opnieuw registreren en daarna pas deployen

## 2026-12-21
- APScheduler 08:00-job uit server.py verwijderd; digest loopt nu solely via cron-job.org POST /digest (geen dubbele digest meer)
- Stap 9c: unsubscribe via Gmail live — "kill afzender X" met code-level confirm-gate, mailto via gmail.send + SPAM-label vangnet (gmail.modify); OAuth re-consent gedaan
- POST /agent vereist nu de X-Telegram-Bot-Api-Secret-Token header en stuurt vraag+antwoord als kopie naar Telegram (Siri-shortcut, stap 13)
- README.md aangemaakt; .gitignore/.dockerignore op orde (o.a. .DS_Store, google_oauth_login.py)

## 2026-12-08
- send_telegram splitst teksten >4096 tekens in meerdere berichten (Telegram weigerde de maandagd digest met het opruimblok; cron zag 200 OK maar er kwam geen bericht aan)
