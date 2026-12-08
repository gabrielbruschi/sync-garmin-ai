# garmin-ai-cloud (`sync-garmin-ai`)

Personal sports analytics assistant and high-altitude dashboard connected to Garmin Connect data (activities, 15-day health metrics, and Treinus scheduled workouts), running serverless (scale-to-zero) on Google Cloud Run (`southamerica-east1`).

---

## Architecture

1. **`job/` (`garmin-sync` — Cloud Run Job `garmin-daily-sync` + Cloud Scheduler):**
   - **Schedules (`America/Sao_Paulo`):**
     - `garmin-daily-schedule`: `0 14,22 * * *` (daily at 14:00 and 22:00)
     - `garmin-sunday-workouts-schedule`: `30 22 * * 0` (Sunday at 22:30 for new weekly Treinus workouts)
   - Downloads `garmin.db` and OAuth tokens (`tokens/`) from GCS bucket (`BUCKET_NAME`) into `/tmp/garmin_work`.
   - Performs full activity backfill on first run and incremental sync thereafter (`atividades`), 15-day rolling health metrics (`saude_diaria`), and scheduled workouts from Garmin Calendar (`treinos_prescritos`).
   - Runs `VACUUM` and uploads updated `garmin.db` and refreshed tokens back to GCS.

2. **`mcp/` (`garmin-mcp` — FastMCP Sidecar + Gemini OpenAI Proxy):**
   - Runs inside service `garmin-ai-coach` on `127.0.0.1:8000` with GCS bucket mounted read-only via `gcsfuse` at `/data` (`file:/data/garmin.db?mode=ro&immutable=1`).
   - MCP endpoint (`POST /mcp`, Streamable HTTP) exposes:
     - `consultar_historico_sql(query)` (read-only `SELECT`/`WITH`, max 200 rows)
     - `obter_saude_15_dias()`
     - `resumo_banco()`
     - `obter_planilha_treinos(dias_atras=15, dias_frente=14)`
   - Proxy route (`/openai/{path:path}`) forwards to Gemini OpenAI-compatible API while normalizing streaming `delta.tool_calls` (`index`, `finish_reason="tool_calls"`) and preserving `thought_signature` for Gemini 3.x models.

3. **`open-webui` (Cloud Run Service `garmin-ai-coach`):**
   - Container 1 (`open-webui`) + Container 2 (`garmin-mcp` sidecar).
   - Persists users, chat history, and model configs in **Neon PostgreSQL** (`DATABASE_URL`).
   - Deep-link chat URL format: `https://garmin-ai-coach-1021218132136.southamerica-east1.run.app/?q=<URL_ENCODED_PROMPT>&models=31-gemini-garmin`.

4. **`dashboard/` (Cloud Run Service `garmin-dashboard`):**
   - Standalone **FastAPI + Tailwind CSS + Chart.js** web dashboard tailored for long-distance running (road + trail), strength/climbing, and high-altitude preparation (`> 6.000m`).
   - Mounts the same GCS bucket via `gcsfuse` read-only at `/data/garmin.db` (`mode=ro&immutable=1`).
   - Authenticated via password login (`DASHBOARD_PASSWORD`) and HMAC-SHA256 signed `HttpOnly` session cookie (`DASHBOARD_SECRET_KEY`, 14-day TTL).
   - Provides KPI cards (D+ elevation & m/h, aerobic volume, strength sessions/week, daily readiness, 15d plan adherence, ACWR), interactive charts, Treinus prescribed vs. executed table, recent activities table, and deep-link buttons to open analyses directly in Open WebUI.

---

## SQLite Schema (`garmin.db`)

- **`atividades`**: `activity_id INTEGER PRIMARY KEY`, `data_hora TEXT NOT NULL`, `nome TEXT`, `tipo TEXT`, `distancia_km REAL`, `duracao_min REAL`, `elevacao_m REAL`, `fc_media REAL`, `fc_max REAL`, `pace_min_km REAL`, `carga_treino REAL`, `te_aerobico REAL`, `te_anaerobico REAL`, `calorias REAL`
- **`saude_diaria`**: `data TEXT PRIMARY KEY`, `sono_horas REAL`, `sono_score INTEGER`, `sono_profundo_min REAL`, `sono_rem_min REAL`, `hrv_media REAL`, `hrv_semanal REAL`, `hrv_status TEXT`, `fc_repouso INTEGER`, `body_battery_max INTEGER`, `body_battery_min INTEGER`, `estresse_medio INTEGER`, `passos INTEGER`
- **`treinos_prescritos`**: `workout_id INTEGER`, `data_agendada TEXT`, `titulo TEXT`, `esporte TEXT`, `descricao TEXT`, `duracao_estimada_min REAL`, `distancia_estimada_km REAL`, `PRIMARY KEY (workout_id, data_agendada)`

---

## Environment Variables (Never Commit Secrets)

- `.env` (gitignored): `PROJECT_ID`, `BUCKET`, `GEMINI_API_KEY`, `DASHBOARD_PASSWORD`, `DASHBOARD_SECRET_KEY`
- `.env.local` (gitignored): `DATABASE_URL` (Neon PostgreSQL)
- Rendered Cloud Run files (gitignored): `service.yaml`, `dashboard-service.yaml`
- Garmin OAuth tokens (gitignored): `garmin_tokens/`

---

## Git Branching Workflow

- **`open-ai-web`**: snapshot of the Open WebUI + MCP + Sync solution prior to adding the web dashboard.
- **`integration`**: integration/staging branch where new features are built and verified before merging.
- **`main`**: production branch with the full solution (Sync + MCP + Open WebUI + High-Altitude Dashboard).
