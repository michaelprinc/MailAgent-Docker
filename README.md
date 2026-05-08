# Mail Triage Docker Runtime

Tento modul připravuje samostatný Docker runtime pro AI agenta, který třídí příchozí Gmail zprávy, vyhodnocuje jejich prioritu, routuje je na specializované agenty a připravuje akce jako koncept odpovědi, Discord/Telegram souhrn, task nebo zalogování do Google Sheets.

MVP v tomto repozitáři záměrně řeší připravený runtime scaffold:

- self-contained adresář `mail-triage-docker/`
- operator flow `Sync -> Start -> Test`
- oddělení non-secret workflow profilu od secret/token konfigurace
- přípravu pro lokální Gemma 4 endpoint přes OpenAI-compatible API
- health endpoint a konfigurační skeleton pro další implementaci integrací
- automatický Gmail polling v bezpečném approval-first režimu
- lokální zálohy e-mailů, triage výsledků a návrhů odpovědí
- editovatelné operátor instrukce načítané z Google Sheets do promptu
- volitelné Discord GUI schvalování přes bot tlačítka a modal pro úpravu draftu
- PoC finalizace schválené odpovědi uložením do Gmail drafts místo odeslání
- MemPalace ingest výstup pro analýzu pracovních nabídek

## Struktura modulu

- `docker-compose.yml`: definice runtime sluzby
- `.env.example`: výchozí konfigurace, tokeny a integrované parametry
- `config/workflow.profile.yaml`: ne-secret workflow profil podle návrhu procesu
- `scripts/*.ps1`: auditované wrappery `Sync -> Start -> Test`
- `runtime/`: generované runtime artefakty, záměrně mimo git
- `app/`: jednoduchá FastAPI služba pro health/config summary

## Automaticky rezim

Automaticke zpracovani se ridi temito hodnotami v `.env`:

- `MAIL_TRIAGE_AUTOPROCESS_ENABLED=true|false`
- `MAIL_TRIAGE_GMAIL_PROCESS_QUERY=in:inbox newer_than:14d -category:promotions -category:updates`
- `MAIL_TRIAGE_AUTOPROCESS_MAX_PER_POLL=3`
- `MAIL_TRIAGE_MIN_DAY_RATE_CZK=8000`

Runtime uklada lokalni stav zpracovanych Gmail message ID do
`runtime/state/processed-mail.json`, aby zpravy nezpracovaval opakovane.
Vedle finalne zpracovanych message ID si drzi i kratkodobe rezervace
`in_progress`, aby se stejna zprava nezpracovala dvakrat pri soubehu
background workeru a manualniho triggeru `process-once`.
Emaily a navrhy odpovedi uklada do `runtime/backups/`. Zpetna vazba operatora
se uklada do `runtime/feedback/` a prubezne se pripisuje do
`runtime/instructions/profile.md`.

Pracovni nabidky (`category=job_offer`) se navic zapisuji jako JSONL do
workspace-local MemPalace ingest cesty:

```text
infra-local/mempalace-data/palaces/job-market-analysis/import/mail-triage/job-offers.jsonl
```

Tento runtime v PoC rezimu emaily neposila. Vytvari navrh odpovedi, zada
operatora o schvaleni nebo upravu a po schvaleni ulozi odpoved jako Gmail
koncept.

## Vystupni kontrakt triage

Mail triage endpointy ted vraceji explicitni strukturovany kontrakt pripraveny
pro human-in-the-loop schvaleni. Minimalni top-level response z
`POST /triage/gmail/test-email` a polozky v `POST /triage/gmail/process-once`
obsahuji:

- `contract_version`
- `status` s hodnotami `processed`, `needs_data`, `failed`
- `email_metadata`
- `analysis`
- `action`
- `response_draft`
- `approval_status`

Priklad payloadu:

```json
{
   "contract_version": "2.0",
   "status": "processed",
   "email_metadata": {
      "original_message_id": "19dee372797fb240",
      "sender": "mp***@seznam.cz",
      "subject": "Mail triage test"
   },
   "analysis": {
      "priority": "high",
      "category": "relevant_other",
      "sentiment": "neutrální",
      "summary_cz": "Odesílatel testuje workflow a chce připravený návrh odpovědi.",
      "urgency_score": 0.9
   },
   "action": {
      "type": "reply",
      "route_to": "urgent_agent",
      "required_approval": true
   },
   "response_draft": {
      "recipient": "mp***@seznam.cz",
      "subject_line": "Re: Mail triage test",
      "body_html": "<p>Dobrý den...</p>",
      "body_plain": "Dobrý den...",
      "tone": "přátelský/profesionální"
   },
   "approval_status": {
      "status": "pending",
      "reviewed_by": null,
      "last_updated": "2026-05-05T12:00:00Z"
   }
}
```

`GET /triage/pending` vraci zkraceny operator-ready prehled nad backupy. Kazda
polozka nese `status`, `summary_cz`, `route_to`, `approval_status` a
`draft_subject`, aby slo rychle rozhodnout, co schvalit, upravit nebo vratit k
doplneni dat. Pokud uz operator reagoval, pending item navic vraci
`latest_feedback` se souhrnem posledniho rozhodnuti.

## Feedback schema a update flow

`POST /triage/feedback/{message_id}` uz neprijima libovolny JSON. Ocekava
stabilni feedback kontrakt:

```json
{
   "contract_version": "1.0",
   "decision": "revise_draft",
   "corrected_category": "relevant_other",
   "operator_notes": "Uprav ton a dopln dalsi krok.",
   "reviewed_by": "operator",
   "draft_edits": {
      "subject_line": "Re: Mail triage test - upraveno",
      "body_plain": "Dobrý den...",
      "tone": "profesionální"
   }
}
```

Pravidla:

- `decision` musi byt `approved`, `rejected`, `needs_data` nebo `revise_draft`
- `corrected_category` musi odpovidat podporovanym triage kategoriim
- `operator_notes` jsou povinne
- `draft_edits` jsou povinne jako objekt; pri `revise_draft` musi obsahovat
   aspon jednu neprazdnou editaci

Pri validnim feedbacku runtime:

- ulozi feedback JSON do `runtime/feedback/`
- dopise feedback do `runtime/instructions/profile.md`
- aktualizuje nejnovejsi backup dane zpravy o `latest_feedback`, `approval_status`
   a pripadne upraveny `response_draft`

Approval workflow zustava bezpecny: runtime stale nic neodesila. Pokud je
zapnuty Discord bot approval rezim, zprava v kanalu obsahuje tlacitka:

- `Schvalit a vytvorit koncept` - ulozi aktualni draft do Gmail drafts
- `Upravit` - otevre Discord modal, ulozi upraveny draft a vytvori Gmail draft
- `Zamitnout` - zapise feedback a Gmail draft nevytvori

Webhook-only Discord konfigurace zustava jako textovy fallback, ale neumoznuje
skutecne Discord GUI interakce.

## Google Sheets instrukce

Prompt pro analýzu e-mailu může před každým triage načíst editovatelné instrukce
z Google Sheets. Runtime čte list `Instructions` s hlavičkami:

```text
enabled | scope | priority | instruction | notes | updated_at
```

Aktivní jsou řádky, kde `enabled` není `false/0/no/off`. Instrukce se řadí
podle `priority` sestupně a vkládají se do promptu před obsah e-mailu. Pokud
Google Sheets není nakonfigurovaný nebo dojde k chybě, triage pokračuje bez
externích instrukcí a status se uloží do backupu.

Jazykové guardraily jsou součástí runtime promptu i výchozího Google Sheetu:

- české části analýzy a interních doporučení používají plnou diakritiku,
- `response_draft` se píše ve stejném jazyce jako doručený e-mail,
- pokud jazyk e-mailu nejde spolehlivě určit, návrh odpovědi se připraví česky,
- odpověď se stále pouze připraví ke schválení; runtime ji bez operátora neodesílá.

Výchozí cloudový soubor pro tento runtime:

```text
https://docs.google.com/spreadsheets/d/1fly1FVgq7qt-zskOkzOz1ZNhC0qAjs0iH8C6cJ7FJK4/edit
```

## Invalid JSON recovery

Lokalni model muze vratit orezany nebo jinak nevalidni JSON. Runtime proto
nejprve zkousi obnovit kompletni sekce `analysis`, `action`, `response_draft`
a `approval_status` z castecneho vystupu. Pokud nejde obnovit zadna pouzitelna
sekce, vytvori deterministicky fallback kontrakt s `status=processed`,
`approval_status.status=pending` a neprazdnym `response_draft.body_plain`.

Discord notifikace tak nema padat na genericky tvar `failed/unknown` se
souhrnem `Model did not return valid JSON`. Smoke test `-TestEmailTriage`
tento genericky fallback povazuje za chybu.

## Co vyplnit pred prvnim spustenim

1. Zkopirujte `mail-triage-docker/.env.example` na `mail-triage-docker/.env`.
2. Doplňte nebo upravte:
   - Gmail OAuth hodnoty: `MAIL_TRIAGE_GMAIL_CLIENT_ID`, `MAIL_TRIAGE_GMAIL_CLIENT_SECRET`, `MAIL_TRIAGE_GMAIL_REFRESH_TOKEN`
   - Google Sheets instrukce: `MAIL_TRIAGE_GOOGLE_SHEETS_INSTRUCTIONS_ENABLED=true`, `MAIL_TRIAGE_GOOGLE_SHEETS_INSTRUCTIONS_SPREADSHEET_ID`, `MAIL_TRIAGE_GOOGLE_SHEETS_INSTRUCTIONS_RANGE`
   - OpenAI a Gemini: `MAIL_TRIAGE_OPENAI_API_KEY`, `MAIL_TRIAGE_GEMINI_API_KEY`
   - Discord webhook fallback: `MAIL_TRIAGE_DISCORD_ENABLED`, `MAIL_TRIAGE_DISCORD_WEBHOOK_URL`, `MAIL_TRIAGE_DISCORD_USERNAME`
   - Discord approval GUI: `MAIL_TRIAGE_DISCORD_APPROVALS_ENABLED=true`, `MAIL_TRIAGE_DISCORD_BOT_TOKEN`, `MAIL_TRIAGE_DISCORD_CHANNEL_ID`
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

   Pokud je zapnuty bot approval rezim, stejny smoke test posle test zpravu
   pres bot token do nastaveneho kanalu misto webhooku.

   Volitelne otestujte i lokalni OpenAI-compatible model endpoint:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\mail-triage-docker\scripts\Test-MailTriageDockerGateway.ps1 -TestLocalModel -Verbose
```

   Volitelne otestujte Gmail OAuth bez cteni obsahu zprav:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\mail-triage-docker\scripts\Test-MailTriageDockerGateway.ps1 -TestGmail -Verbose
```

   Volitelne otestujte nacteni editovatelnych instrukci z Google Sheets:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\mail-triage-docker\scripts\Test-MailTriageDockerGateway.ps1 -TestGoogleSheetsInstructions -Verbose
```

   Volitelne otestujte omezeny Gmail triage smoke nad `MAIL_TRIAGE_GMAIL_TEST_QUERY`:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\mail-triage-docker\scripts\Test-MailTriageDockerGateway.ps1 -TestEmailTriage -Verbose
```

   Volitelny feedback roundtrip test je mutacni: zapisuje feedback do
   `runtime/feedback/`, aktualizuje posledni backup dane zpravy a doplnuje
   `runtime/instructions/profile.md`. Pouzivejte ho jen nad testovacim emailem:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\mail-triage-docker\scripts\Test-MailTriageDockerGateway.ps1 -TestEmailTriage -TestFeedbackUpdate -Verbose -Confirm
```

   Manualne spustte jeden autoprocessing cyklus:

```powershell
Invoke-RestMethod -Uri http://localhost:8742/triage/gmail/process-once -Method Post
```

Pro ziskani Gmail refresh tokenu z lokalniho OAuth flow:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\mail-triage-docker\scripts\Get-GmailOAuthRefreshToken.ps1 -UpdateEnv -Verbose
```

Tento OAuth helper zada i scope `https://www.googleapis.com/auth/spreadsheets.readonly`.
Pokud `.env` obsahuje starsi refresh token bez tohoto scope, znovu spustte
OAuth flow pred testem Google Sheets instrukci.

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
http://localhost:8742/integrations/google-sheets/instructions/test
http://localhost:8742/triage/gmail/test-email
http://localhost:8742/triage/gmail/process-once
http://localhost:8742/triage/status
http://localhost:8742/triage/pending
http://localhost:8742/triage/decision/{message_id}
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

Aktualni runtime neodesila emaily. V PoC rezimu po schvaleni uklada odpoved do Gmail drafts. Google Sheets uz slouzi jako editovatelny zdroj instrukci pro prompt; Sheets logovani, Telegram a task provider zustavaji jako konfigurovany skeleton pro dalsi iterace.
