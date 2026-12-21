# CHANGELOG

## 2026-12-21
- APScheduler 08:00-job uit server.py verwijderd; digest loopt nu solely via cron-job.org POST /digest (geen dubbele digest meer)
- Stap 9c: unsubscribe via Gmail live — "kill afzender X" met code-level confirm-gate, mailto via gmail.send + SPAM-label vangnet (gmail.modify); OAuth re-consent gedaan
- POST /agent vereist nu de X-Telegram-Bot-Api-Secret-Token header en stuurt vraag+antwoord als kopie naar Telegram (Siri-shortcut, stap 13)
- README.md aangemaakt; .gitignore/.dockerignore op orde (o.a. .DS_Store, google_oauth_login.py)

## 2026-12-08
- send_telegram splitst teksten >4096 tekens in meerdere berichten (Telegram weigerde de maandagd digest met het opruimblok; cron zag 200 OK maar er kwam geen bericht aan)
