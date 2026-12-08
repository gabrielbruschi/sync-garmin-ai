# Projeto: garmin-ai-cloud

## Objetivo e Arquitetura
Construir e implantar no Google Cloud Platform (GCP) um assistente pessoal de análise esportiva conectado aos dados do Garmin Connect, otimizado para custo mínimo (escala a zero) e baixo consumo de tokens.

### Componentes
1. **Sincronização em lote (`job/` — Cloud Run Job + Cloud Scheduler):**
   - Executa 2x por dia às 14h e às 22h (`America/Sao_Paulo`), além de uma execução extra aos domingos às 22h30 para novos treinos prescritos.
   - Baixa `garmin.db` e tokens OAuth do Google Cloud Storage (GCS) para `/tmp`.
   - Faz *backfill* completo de todas as atividades na primeira execução e atualização incremental nas seguintes.
   - Atualiza uma janela móvel de 15 dias de métricas de saúde (sono, HRV, FC de repouso, Body Battery, estresse e passos) e remove registros de saúde com mais de 15 dias.
   - Faz upload atômico do `garmin.db` e dos tokens renovados de volta ao GCS.
2. **Serviço Web + Sidecar (`mcp/` + Open WebUI — Cloud Run Service):**
   - **Container 1 (`open-webui`):** Interface web HTTPS (PWA no celular), conectada à Gemini API (endpoint OpenAI-compatible) e a um banco PostgreSQL externo (Neon/Supabase) para histórico de conversas.
   - **Container 2 (`garmin-mcp`):** Servidor FastMCP rodando em `127.0.0.1:8000/mcp` (inacessível externamente), montando o bucket GCS via `gcsfuse` em modo `readOnly: true` e consultando `/data/garmin.db` com SQLite em modo `ro&immutable=1`.

---

## Regras Estritas para o Agente (Gemini CLI)
1. **Nunca peça nem manipule senhas do Garmin:** O login do Garmin deve ser feito exclusivamente pelo usuário em outra aba do terminal rodando `auth_local.py`.
2. **Nunca exiba nem grave segredos em texto plano no versionamento:** Leia `PROJECT_ID`, `BUCKET`, `DATABASE_URL` e `GEMINI_API_KEY` das variáveis de ambiente da sessão. Crie `.gitignore` ignorando `garmin_tokens/`, `service.yaml` e `.env`.
3. **Execução em 3 fases com pausa obrigatória:**
   - **Fase 1:** Criar todos os arquivos do projeto, validar pré-requisitos e **PARAR** aguardando o usuário gerar `./garmin_tokens/`.
   - **Fase 2:** Só executar após o usuário confirmar que os tokens foram gerados. Validar a existência de `./garmin_tokens/`, provisionar o GCP, rodar o backfill inicial e subir o Cloud Run. Ao final, exibir a URL do serviço e o guia rápido de configuração do Open WebUI.
   - **Fase 3:** Só executar após o usuário confirmar que criou a conta admin no Open WebUI. Alterar `ENABLE_SIGNUP` para `"false"` e atualizar o serviço no Cloud Run.
4. **Região padrão:** `southamerica-east1`.

---

## Estrutura de Pastas Esperada

```text
garmin-ai-cloud/
├── GEMINI.md
├── .gitignore
├── auth_local.py
├── service.yaml.template
├── job/
│   ├── sync_garmin.py
│   ├── requirements.txt
│   └── Dockerfile
└── mcp/
    ├── server.py
    ├── requirements.txt
    └── Dockerfile
```

---

## Especificação dos Arquivos

### `.gitignore`
```text
garmin_tokens/
service.yaml
.env
__pycache__/
*.db
```

### `auth_local.py`
```python
import getpass
from garminconnect import Garmin

TOKEN_DIR = "./garmin_tokens"

email = input("Email Garmin Connect: ")
password = getpass.getpass("Senha Garmin Connect: ")


def prompt_mfa():
    return input("Código MFA (se solicitado): ")


client = Garmin(email=email, password=password, prompt_mfa=prompt_mfa)
client.login()
client.garth.dump(TOKEN_DIR)
print(f"Tokens salvos com sucesso em {TOKEN_DIR}")
```

### `job/requirements.txt`
```text
garminconnect>=0.2.25
google-cloud-storage>=2.18.0
```

### `job/Dockerfile`
```dockerfile
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY sync_garmin.py .
CMD ["python", "sync_garmin.py"]
```

### `job/sync_garmin.py`
```python
import os
import time
import sqlite3
from datetime import date, timedelta
from pathlib import Path
from garminconnect import Garmin
from google.cloud import storage

BUCKET_NAME = os.environ["BUCKET_NAME"]
TMP_DIR = Path("/tmp/garmin_work")
TOKEN_DIR = TMP_DIR / "tokens"
DB_PATH = TMP_DIR / "garmin.db"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS atividades (
    activity_id INTEGER PRIMARY KEY,
    data_hora TEXT NOT NULL,
    nome TEXT,
    tipo TEXT,
    distancia_km REAL,
    duracao_min REAL,
    elevacao_m REAL,
    fc_media REAL,
    fc_max REAL,
    pace_min_km REAL,
    carga_treino REAL,
    te_aerobico REAL,
    te_anaerobico REAL,
    calorias REAL
);

CREATE INDEX IF NOT EXISTS idx_atividades_data ON atividades(data_hora);
CREATE INDEX IF NOT EXISTS idx_atividades_tipo ON atividades(tipo);

CREATE TABLE IF NOT EXISTS saude_diaria (
    data TEXT PRIMARY KEY,
    sono_horas REAL,
    sono_score INTEGER,
    sono_profundo_min REAL,
    sono_rem_min REAL,
    hrv_media REAL,
    hrv_semanal REAL,
    hrv_status TEXT,
    fc_repouso INTEGER,
    body_battery_max INTEGER,
    body_battery_min INTEGER,
    estresse_medio INTEGER,
    passos INTEGER
);

CREATE TABLE IF NOT EXISTS treinos_prescritos (
    workout_id INTEGER,
    data_agendada TEXT,
    titulo TEXT,
    esporte TEXT,
    descricao TEXT,
    duracao_estimada_min REAL,
    distancia_estimada_km REAL,
    PRIMARY KEY (workout_id, data_agendada)
);

CREATE INDEX IF NOT EXISTS idx_prescritos_data ON treinos_prescritos(data_agendada);
"""


def download_from_gcs(bucket):
    TOKEN_DIR.mkdir(parents=True, exist_ok=True)
    for blob in bucket.list_blobs(prefix="tokens/"):
        filename = Path(blob.name).name
        if filename:
            blob.download_to_filename(TOKEN_DIR / filename)

    db_blob = bucket.blob("garmin.db")
    if db_blob.exists():
        db_blob.download_to_filename(DB_PATH)
        print("Banco garmin.db existente baixado do GCS.")
    else:
        print("Nenhum banco existente encontrado. Será feito backfill completo.")


def upload_to_gcs(bucket):
    bucket.blob("garmin.db").upload_from_filename(DB_PATH)
    for token_file in TOKEN_DIR.iterdir():
        if token_file.is_file():
            bucket.blob(f"tokens/{token_file.name}").upload_from_filename(token_file)
    print("Banco garmin.db e tokens enviados ao GCS.")


def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.executescript(SCHEMA_SQL)
    conn.commit()
    return conn


def parse_activity(act: dict) -> tuple:
    dist_km = round((act.get("distance") or 0) / 1000.0, 3)
    dur_min = round((act.get("duration") or 0) / 60.0, 2)
    speed = act.get("averageSpeed") or 0
    pace = round((1000.0 / speed) / 60.0, 2) if speed > 0 else None

    return (
        act.get("activityId"),
        act.get("startTimeLocal"),
        act.get("activityName"),
        (act.get("activityType") or {}).get("typeKey"),
        dist_km,
        dur_min,
        round(act.get("elevationGain") or 0, 1),
        act.get("averageHR"),
        act.get("maxHR"),
        pace,
        act.get("activityTrainingLoad"),
        act.get("aerobicTrainingEffect"),
        act.get("anaerobicTrainingEffect"),
        act.get("calories"),
    )


def sync_activities(client: Garmin, conn: sqlite3.Connection):
    count = conn.execute("SELECT COUNT(*) FROM atividades").fetchone()[0]
    is_backfill = count == 0
    batch_size = 100 if is_backfill else 25
    start = 0
    total_saved = 0

    print(f"Iniciando sync de atividades (backfill={is_backfill})...")
    while True:
        activities = client.get_activities(start, batch_size)
        if not activities:
            break

        rows = [parse_activity(a) for a in activities if a.get("activityId")]
        conn.executemany(
            """
            INSERT OR REPLACE INTO atividades (
                activity_id, data_hora, nome, tipo, distancia_km, duracao_min,
                elevacao_m, fc_media, fc_max, pace_min_km, carga_treino,
                te_aerobico, te_anaerobico, calorias
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.commit()
        total_saved += len(rows)

        if not is_backfill or len(activities) < batch_size:
            break

        start += batch_size
        time.sleep(1.5)

    print(f"Atividades processadas: {total_saved}")


def sync_health_15_days(client: Garmin, conn: sqlite3.Connection):
    today = date.today()
    print("Atualizando janela móvel de 15 dias de saúde...")

    for i in range(15):
        day_str = (today - timedelta(days=i)).isoformat()
        try:
            stats = client.get_stats(day_str) or {}
        except Exception:
            stats = {}

        try:
            sleep_raw = client.get_sleep_data(day_str) or {}
            sleep_dto = sleep_raw.get("dailySleepDTO") or {}
        except Exception:
            sleep_dto = {}

        try:
            hrv_raw = client.get_hrv_data(day_str) or {}
            hrv_sum = hrv_raw.get("hrvSummary") or {}
        except Exception:
            hrv_sum = {}

        sleep_sec = sleep_dto.get("sleepTimeSeconds")
        sleep_hours = round(sleep_sec / 3600.0, 2) if sleep_sec else None
        sleep_score = ((sleep_dto.get("sleepScores") or {}).get("overall") or {}).get("value")
        deep_min = round(sleep_dto["deepSleepSeconds"] / 60.0, 1) if sleep_dto.get("deepSleepSeconds") else None
        rem_min = round(sleep_dto["remSleepSeconds"] / 60.0, 1) if sleep_dto.get("remSleepSeconds") else None

        conn.execute(
            """
            INSERT OR REPLACE INTO saude_diaria (
                data, sono_horas, sono_score, sono_profundo_min, sono_rem_min,
                hrv_media, hrv_semanal, hrv_status, fc_repouso,
                body_battery_max, body_battery_min, estresse_medio, passos
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                day_str,
                sleep_hours,
                sleep_score,
                deep_min,
                rem_min,
                hrv_sum.get("lastNightAvg"),
                hrv_sum.get("weeklyAvg"),
                hrv_sum.get("status"),
                stats.get("restingHeartRate"),
                stats.get("bodyBatteryHighestValue"),
                stats.get("bodyBatteryLowestValue"),
                stats.get("averageStressLevel"),
                stats.get("totalSteps"),
            ),
        )
        time.sleep(0.5)

    cutoff = (today - timedelta(days=15)).isoformat()
    conn.execute("DELETE FROM saude_diaria WHERE data < ?", (cutoff,))
    conn.commit()
    print("Métricas de saúde dos últimos 15 dias atualizadas.")


def main():
    gcs_client = storage.Client()
    bucket = gcs_client.bucket(BUCKET_NAME)

    download_from_gcs(bucket)

    client = Garmin()
    client.login(tokenstore=str(TOKEN_DIR))
    client.garth.dump(str(TOKEN_DIR))

    conn = init_db()
    try:
        sync_activities(client, conn)
        sync_health_15_days(client, conn)
        sync_scheduled_workouts(client, conn)
        conn.execute("VACUUM")
    finally:
        conn.close()

    upload_to_gcs(bucket)


if __name__ == "__main__":
    main()
```

### `mcp/requirements.txt`
```text
fastmcp>=2.3.0
```

### `mcp/Dockerfile`
```dockerfile
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py .
ENV FASTMCP_STATELESS_HTTP=true
CMD ["python", "server.py"]
```

### `mcp/server.py`
```python
import os
import sqlite3
from fastmcp import FastMCP

mcp = FastMCP("garmin-sqlite-mcp")
DB_PATH = os.environ.get("GARMIN_DB_PATH", "/data/garmin.db")
DB_URI = f"file:{DB_PATH}?mode=ro&immutable=1"


def run_query(sql: str, limit: int = 200) -> list[dict]:
    normalized = sql.strip().upper()
    if not (normalized.startswith("SELECT") or normalized.startswith("WITH")):
        raise ValueError("Apenas consultas SELECT ou WITH (CTE) são permitidas.")
    if ";" in sql.strip().rstrip(";"):
        raise ValueError("Múltiplos comandos SQL não são permitidos.")

    conn = sqlite3.connect(DB_URI, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(sql).fetchmany(limit)
        return [dict(r) for r in rows]
    finally:
        conn.close()


@mcp.tool()
def consultar_historico_sql(query: str) -> list[dict]:
    """
    Executa uma consulta SQL SELECT/WITH somente leitura no banco garmin.db.
    Use agregações (SUM, AVG, COUNT, GROUP BY) para séries longas.
    Limite máximo de retorno: 200 linhas.
    """
    return run_query(query, limit=200)


@mcp.tool()
def obter_saude_15_dias() -> list[dict]:
    """Retorna todas as métricas de sono, HRV, FC de repouso, Body Battery e estresse dos últimos 15 dias."""
    return run_query("SELECT * FROM saude_diaria ORDER BY data DESC", limit=20)


@mcp.tool()
def resumo_banco() -> dict:
    """Retorna o período disponível no banco, total de atividades e os tipos de exercícios registrados."""
    resumo = run_query(
        """
        SELECT
            COUNT(*) AS total_atividades,
            MIN(data_hora) AS primeira_atividade,
            MAX(data_hora) AS ultima_atividade
        FROM atividades
        """
    )[0]
    tipos = run_query(
        "SELECT tipo, COUNT(*) AS qtd FROM atividades GROUP BY tipo ORDER BY qtd DESC"
    )
    return {"resumo": resumo, "tipos_atividade": tipos}


@mcp.tool()
def obter_planilha_treinos(dias_atras: int = 15, dias_frente: int = 14) -> list[dict]:
    """
    Retorna os treinos prescritos (vindos do Treinus via Garmin Calendar)
    no intervalo de dias especificado, incluindo título, descrição e metas.
    """
    query = f"""
        SELECT data_agendada, titulo, esporte, descricao,
               duracao_estimada_min, distancia_estimada_km
        FROM treinos_prescritos
        WHERE data_agendada BETWEEN date('now', '-{abs(int(dias_atras))} days')
                                AND date('now', '+{abs(int(dias_frente))} days')
        ORDER BY data_agendada ASC
    """
    return run_query(query, limit=100)


if __name__ == "__main__":
    mcp.run(transport="streamable-http", host="127.0.0.1", port=8000, path="/mcp")
```

### `service.yaml.template`
```yaml
apiVersion: serving.knative.dev/v1
kind: Service
metadata:
  name: garmin-ai-coach
spec:
  template:
    metadata:
      annotations:
        [run.googleapis.com/execution-environment](https://run.googleapis.com/execution-environment): gen2
    spec:
      serviceAccountName: garmin-sa@${PROJECT_ID}.iam.gserviceaccount.com
      containers:
        - name: open-webui
          image: ghcr.io/open-webui/open-webui:main
          ports:
            - containerPort: 8080
          env:
            - name: PORT
              value: "8080"
            - name: DATABASE_URL
              value: "${DATABASE_URL}"
            - name: OPENAI_API_BASE_URL
              value: "[https://generativelanguage.googleapis.com/v1beta/openai](https://generativelanguage.googleapis.com/v1beta/openai)"
            - name: OPENAI_API_KEY
              value: "${GEMINI_API_KEY}"
            - name: WEBUI_SECRET_KEY
              value: "${WEBUI_SECRET_KEY}"
            - name: ENABLE_SIGNUP
              value: "${ENABLE_SIGNUP}"
          resources:
            limits:
              memory: 1Gi
              cpu: "1"

        - name: garmin-mcp
          image: ${REGION}-docker.pkg.dev/${PROJECT_ID}/garmin/garmin-mcp:latest
          volumeMounts:
            - name: garmin-data
              mountPath: /data
          resources:
            limits:
              memory: 512Mi
              cpu: "1"

      volumes:
        - name: garmin-data
          csi:
            driver: gcsfuse.run.googleapis.com
            readOnly: true
            volumeAttributes:
              bucketName: ${BUCKET}
```

---

## Ordem de Execução dos Comandos

### Fase 1: Scaffolding e Validação
1. Criar toda a estrutura de pastas e gravar exatamente os arquivos especificados acima.
2. Verificar no shell se `gcloud` está autenticado (`gcloud auth list`) e se as variáveis `PROJECT_ID`, `BUCKET`, `DATABASE_URL` e `GEMINI_API_KEY` estão definidas (sem imprimir seus valores).
3. **PAUSAR** e instruir o usuário a executar em outra aba do terminal:
   ```bash
   pip install garminconnect && python auth_local.py
   ```

### Fase 2: Provisionamento, Backfill e Deploy no GCP
Executar apenas após o usuário confirmar que `./garmin_tokens/` foi gerado:

```bash
set -e
export REGION="southamerica-east1"
export ENABLE_SIGNUP="true"
export WEBUI_SECRET_KEY="${WEBUI_SECRET_KEY:-$(openssl rand -hex 32)}"

# 0. Validar tokens locais
test -f ./garmin_tokens/oauth1_token.json || (echo "Tokens não encontrados!" && exit 1)

# 1. Configurar projeto e ativar APIs
gcloud config set project "$PROJECT_ID"
gcloud services enable \
  run.googleapis.com \
  artifactregistry.googleapis.com \
  cloudbuild.googleapis.com \
  cloudscheduler.googleapis.com \
  storage.googleapis.com

# 2. Criar Service Account, Bucket e permissões (idempotente)
gcloud iam service-accounts describe "garmin-sa@$PROJECT_ID.iam.gserviceaccount.com" >/dev/null 2>&1 || \
  gcloud iam service-accounts create garmin-sa --display-name="Garmin AI Coach SA"

gcloud storage buckets describe "gs://$BUCKET" >/dev/null 2>&1 || \
  gcloud storage buckets create "gs://$BUCKET" --location="$REGION" --uniform-bucket-level-access

gcloud storage buckets add-iam-policy-binding "gs://$BUCKET" \
  --member="serviceAccount:garmin-sa@$PROJECT_ID.iam.gserviceaccount.com" \
  --role="roles/storage.objectAdmin"

# 3. Subir tokens OAuth para o bucket
gcloud storage cp ./garmin_tokens/* "gs://$BUCKET/tokens/"

# 4. Criar repositório no Artifact Registry (idempotente)
gcloud artifacts repositories describe garmin --location="$REGION" >/dev/null 2>&1 || \
  gcloud artifacts repositories create garmin --repository-format=docker --location="$REGION"

# 5. Build e Push das imagens via Cloud Build
gcloud builds submit ./job --tag "$REGION-docker.pkg.dev/$PROJECT_ID/garmin/garmin-sync:latest"
gcloud builds submit ./mcp --tag "$REGION-docker.pkg.dev/$PROJECT_ID/garmin/garmin-mcp:latest"

# 6. Criar/atualizar e executar Cloud Run Job (1ª execução faz backfill completo)
gcloud run jobs deploy garmin-daily-sync \
  --image "$REGION-docker.pkg.dev/$PROJECT_ID/garmin/garmin-sync:latest" \
  --region="$REGION" \
  --service-account="garmin-sa@$PROJECT_ID.iam.gserviceaccount.com" \
  --set-env-vars "BUCKET_NAME=$BUCKET" \
  --task-timeout=15m

gcloud run jobs execute garmin-daily-sync --region="$REGION" --wait

# 7. Agendar execução diária às 14h e 22h (America/Sao_Paulo) e extra aos domingos às 22h30
gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member="serviceAccount:garmin-sa@$PROJECT_ID.iam.gserviceaccount.com" \
  --role="roles/run.invoker"

gcloud scheduler jobs describe garmin-daily-schedule --location="$REGION" >/dev/null 2>&1 || \
  gcloud scheduler jobs create http garmin-daily-schedule \
    --location="$REGION" \
    --schedule="0 14,22 * * *" \
    --time-zone="America/Sao_Paulo" \
    --uri="https://$[REGION-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/$PROJECT_ID/jobs/garmin-daily-sync:run](https://REGION-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/$PROJECT_ID/jobs/garmin-daily-sync:run)" \
    --http-method=POST \
    --oauth-service-account-email="garmin-sa@$PROJECT_ID.iam.gserviceaccount.com"

gcloud scheduler jobs describe garmin-sunday-workouts-schedule --location="$REGION" >/dev/null 2>&1 || \
  gcloud scheduler jobs create http garmin-sunday-workouts-schedule \
    --location="$REGION" \
    --schedule="30 22 * * 0" \
    --time-zone="America/Sao_Paulo" \
    --uri="https://$REGION-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/$PROJECT_ID/jobs/garmin-daily-sync:run" \
    --http-method=POST \
    --oauth-service-account-email="garmin-sa@$PROJECT_ID.iam.gserviceaccount.com"

# 8. Renderizar service.yaml e subir o Cloud Run Service
envsubst < service.yaml.template > service.yaml
gcloud run services replace service.yaml --region="$REGION"

gcloud run services add-iam-policy-binding garmin-ai-coach \
  --region="$REGION" \
  --member="allUsers" \
  --role="roles/run.invoker"

# 9. Exibir URL final
gcloud run services describe garmin-ai-coach --region="$REGION" --format="value(status.url)"
```

### Fase 3: Trancar Cadastro (`ENABLE_SIGNUP=false`)
Executar apenas após o usuário confirmar que criou sua conta admin no Open WebUI:
```bash
export REGION="southamerica-east1"
export ENABLE_SIGNUP="false"
# Reutilizar o mesmo WEBUI_SECRET_KEY já presente em service.yaml para não invalidar sessões
export WEBUI_SECRET_KEY=$(grep -A1 'WEBUI_SECRET_KEY' service.yaml | tail -n1 | awk -F'"' '{print $2}')
envsubst < service.yaml.template > service.yaml
gcloud run services replace service.yaml --region="$REGION"
```

---

## Referência Pós-Deploy (Para exibir ao usuário ao fim da Fase 2)
1. **Conectar MCP no Open WebUI:** `Settings -> Admin Settings -> Integrations -> External Tool Servers -> + Add Connection`
   - Tipo: `MCP (Streamable HTTP)`
   - URL: `http://127.0.0.1:8000/mcp`
   - Auth: `None`
2. **System Prompt do Modelo Analista (`Workspace -> Models -> + New Model`):**
   - Modelo base: `gemini-2.5-pro` ou `gemini-2.5-flash` com a ferramenta `garmin-sqlite-mcp` habilitada.
   - Prompt:
     > Você é meu analista de performance esportiva conectado ao meu banco SQLite do Garmin via MCP.
     > Tabelas: `atividades(activity_id, data_hora, nome, tipo, distancia_km, duracao_min, elevacao_m, fc_media, fc_max, pace_min_km, carga_treino, te_aerobico, te_anaerobico, calorias)`, `saude_diaria(data, sono_horas, sono_score, sono_profundo_min, sono_rem_min, hrv_media, hrv_semanal, hrv_status, fc_repouso, body_battery_max, body_battery_min, estresse_medio, passos)` e `treinos_prescritos(workout_id, data_agendada, titulo, esporte, descricao, duracao_estimada_min, distancia_estimada_km)`.
     > Regras: use agregações SQL via `consultar_historico_sql` para séries históricas; confirme nomes de `tipo` com `resumo_banco`; use `obter_saude_15_dias` para fadiga e recuperação; use `obter_planilha_treinos` para consultar a planilha do Treinus/Garmin Calendar e cruze `treinos_prescritos` com `atividades` (planejado vs. realizado) e `saude_diaria` (prontidão/recuperação para os próximos treinos); para gráficos, gere um bloco HTML autocontido com Chart.js via CDN, tema escuro e responsivo para celular.