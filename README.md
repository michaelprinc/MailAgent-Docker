# Mail Triage Docker Runtime

Tento modul pripravuje samostatny Docker runtime pro AI agenta, ktery tridi prichozi Gmail zpravy, vyhodnocuje jejich prioritu, routuje je na specializovane agenty a pripravuje akce jako koncept odpovedi, Discord/Telegram souhrn, task nebo zalogovani do Google Sheets.

MVP v tomto repozitari zamerne resi pripraveny runtime scaffold:

- self-contained adresar `mail-triage-docker/`
- operator flow `Sync -> Start -> Test`
- oddeleni non-secret workflow profilu od secret/token konfigurace
- pripravu pro lokalni Gemma 4 endpoint pres OpenAI-compatible API
- health endpoint a konfigurační skeleton pro dalsi implementaci integraci

## Struktura modulu

- `docker-compose.yml`: definice runtime sluzby
- `.env.example`: vychozi konfigurace, tokeny a integrovane parametry
- `config/workflow.profile.yaml`: ne-secret workflow profil podle navrhu procesu
- `scripts/*.ps1`: auditovane wrappery `Sync -> Start -> Test`
- `runtime/`: generovane runtime artefakty, zamerne mimo git
- `app/`: jednoducha FastAPI sluzba pro health/config summary

## Co vyplnit pred prvnim spustenim

1. Zkopirujte `mail-triage-docker/.env.example` na `mail-triage-docker/.env`.
2. Doplňte nebo upravte:
   - Gmail OAuth hodnoty: `MAIL_TRIAGE_GMAIL_CLIENT_ID`, `MAIL_TRIAGE_GMAIL_CLIENT_SECRET`, `MAIL_TRIAGE_GMAIL_REFRESH_TOKEN`
   - Google Sheets: `MAIL_TRIAGE_GOOGLE_SHEETS_*`
   - OpenAI a Gemini: `MAIL_TRIAGE_OPENAI_API_KEY`, `MAIL_TRIAGE_GEMINI_API_KEY`
   - Discord webhook: `MAIL_TRIAGE_DISCORD_ENABLED`, `MAIL_TRIAGE_DISCORD_WEBHOOK_URL`, `MAIL_TRIAGE_DISCORD_USERNAME`
   - Telegram, pokud ho chcete paralelne pouzit: `MAIL_TRIAGE_TELEGRAM_*`
   - Task provider: `MAIL_TRIAGE_TASK_*`
3. Pokud chcete pouzit lokalni Gemma 4, ponechte nebo upravte:
   - `MAIL_TRIAGE_AGENT_MODEL_MODE=Local`
   - `MAIL_TRIAGE_LOCAL_MODEL_BASE_URL=http://host.docker.internal:8014/v1`
   - `MAIL_TRIAGE_LOCAL_MODEL_ID=Gemma-4-26B-A4B-it-Q4_K_S`

## Spousteci postup krok za krokem

1. Vytvorte runtime konfiguraci:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\mail-triage-docker\scripts\Sync-MailTriageDockerConfig.ps1 -Verbose
```

2. Overte Docker Compose interpolaci:

```powershell
docker compose --env-file .\mail-triage-docker\.env -f .\mail-triage-docker\docker-compose.yml config
```

3. Spustte kontejner:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\mail-triage-docker\scripts\Start-MailTriageDockerGateway.ps1 -Verbose
```

4. Otestujte runtime:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\mail-triage-docker\scripts\Test-MailTriageDockerGateway.ps1 -Verbose
```

   Volitelne otestujte i odeslani jedne zpravy na nakonfigurovany Discord webhook:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\mail-triage-docker\scripts\Test-MailTriageDockerGateway.ps1 -SendDiscordTest -Verbose
```

   Volitelne otestujte i lokalni OpenAI-compatible model endpoint:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\mail-triage-docker\scripts\Test-MailTriageDockerGateway.ps1 -TestLocalModel -Verbose
```

   Volitelne otestujte Gmail OAuth bez cteni obsahu zprav:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\mail-triage-docker\scripts\Test-MailTriageDockerGateway.ps1 -TestGmail -Verbose
```

   Volitelne otestujte omezeny Gmail triage smoke nad `MAIL_TRIAGE_GMAIL_TEST_QUERY`:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\mail-triage-docker\scripts\Test-MailTriageDockerGateway.ps1 -TestEmailTriage -Verbose
```

   Pro ziskani Gmail refresh tokenu z lokalniho OAuth flow:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\mail-triage-docker\scripts\Get-GmailOAuthRefreshToken.ps1 -UpdateEnv -Verbose
```

   Pokud chcete vynutit PowerShell 7, pouzijte `pwsh` misto Windows PowerShellu:

```powershell
pwsh -NoProfile -ExecutionPolicy Bypass -File .\mail-triage-docker\scripts\Get-GmailOAuthRefreshToken.ps1 -UpdateEnv -Verbose
```

5. Otevrete kontrolni endpointy:

```text
http://localhost:8742/healthz
http://localhost:8742/config-summary
http://localhost:8742/workflow
http://localhost:8742/models/local/test
http://localhost:8742/integrations/gmail/test
http://localhost:8742/triage/gmail/test-email
```

## Model modes

`Configured`

- pouzije `MAIL_TRIAGE_MODEL_PROVIDER`, `MAIL_TRIAGE_MODEL_DEFAULT`, `MAIL_TRIAGE_MODEL_BASE_URL`, `MAIL_TRIAGE_MODEL_API_KEY`

`Codex`

- prepne aktivni klasifikator na OpenAI Codex-compatible profil s `MAIL_TRIAGE_CODEX_MODEL`

`Local`

- pripravi lokalni Gemma 4 endpoint pres `MAIL_TRIAGE_LOCAL_MODEL_BASE_URL`
- pouzije `MAIL_TRIAGE_LOCAL_MODEL_ID` a `MAIL_TRIAGE_LOCAL_MODEL_API_KEY`

## Poznamka k MVP

Aktualni runtime jeste neposila realne pozadavky na Gmail, Google Sheets, Telegram ani task provider. Discord ma pouze explicitni testovaci webhook endpoint pro smoke test notifikaci. Zbytek integraci pripravi konfigurovany skeleton, health checky a strukturu workflow, aby slo dalsi implementaci delat iterativne bez michani secrets, Docker runtime a business logiky.
