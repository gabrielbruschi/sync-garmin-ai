# sync-garmin-ai

Assistente pessoal de análise esportiva conectado aos dados do **Garmin Connect** (atividades, métricas de saúde e treinos prescritos do Treinus via calendário Garmin), rodando no **Google Cloud Run** com escala a zero, **FastMCP**, **Open WebUI**, **Google Gemini API** e **Neon PostgreSQL**.

---

## Arquitetura

- **`job/` (`garmin-sync` — Cloud Run Job + Cloud Scheduler):**
  - Executa 2x ao dia (`14:00` e `22:00`, `America/Sao_Paulo`) e aos domingos às `22:30` (para capturar novos treinos semanais do Treinus).
  - Baixa `garmin.db` e os tokens OAuth do **Google Cloud Storage (GCS)** para `/tmp`.
  - Sincroniza atividades (`atividades`), janela móvel de 15 dias de saúde (`saude_diaria`) e treinos prescritos do calendário Garmin (`treinos_prescritos`).
  - Faz upload do `garmin.db` atualizado e dos tokens renovados de volta ao GCS.
- **`mcp/` (`garmin-mcp` — Sidecar FastMCP + Proxy Gemini):**
  - Servidor MCP (`http://127.0.0.1:8000/mcp`) montando o bucket GCS via `gcsfuse` em modo somente leitura (`/data/garmin.db`).
  - Expõe as tools `resumo_banco`, `obter_saude_15_dias`, `obter_planilha_treinos` e `consultar_historico_sql`.
  - Inclui proxy transparente em `/openai/...` para normalizar `tool_calls` em streaming e `thought_signature` nos modelos Gemini 3.x.
- **`open-webui` (Cloud Run Service):**
  - Interface web/PWA persistindo usuários, configurações e histórico no **Neon PostgreSQL** (`DATABASE_URL`).

---

## 1. Como obter o Token do Garmin Connect

Nunca coloque sua senha do Garmin em variáveis de ambiente ou arquivos versionados. O login é feito localmente uma única vez para gerar os tokens OAuth:

1. Instale a biblioteca localmente:
   ```bash
   pip install garminconnect
   ```
2. Execute o script de autenticação na raiz do projeto:
   ```bash
   python auth_local.py
   ```
3. Informe seu e-mail, senha e código MFA (se solicitado).
4. Os tokens serão salvos em `./garmin_tokens/` (pasta já ignorada pelo `.gitignore`).

---

## 2. Como obter a chave do Google AI (Gemini API Key)

1. Acesse o **Google AI Studio**: https://aistudio.google.com/apikey
2. Faça login com sua conta Google e clique em **Create API key**.
   - **Dica de custo:** Se criar a chave em um projeto **sem faturamento vinculado**, o Google AI Studio aplica o **Free Tier** (sujeito a limites de requisições por minuto/dia). Se o projeto tiver conta de faturamento vinculada, entra no **Paid Tier**.
3. Copie a chave gerada e guarde para o `.env` local (`GEMINI_API_KEY`).
4. **Modelo recomendado para baixo custo:** `models/gemini-3.5-flash-lite` (ou `models/gemini-3.1-flash-lite`).

---

## 3. Como configurar o Banco PostgreSQL (Neon)

O Open WebUI usa PostgreSQL para armazenar histórico de conversas, usuários e configurações:

1. Crie uma conta gratuita em https://console.neon.tech e crie um projeto/banco (ou use a Neon CLI: `neon init` + `neon deploy`).
2. Copie a connection string no formato:
   ```text
   postgresql://USUARIO:SENHA@HOST_NEON/neondb?sslmode=require
   ```
3. Salve em `.env.local` (ignorado pelo `.gitignore`) como `DATABASE_URL=...`.

---

## 4. Como configurar o Google Cloud Platform (GCP)

1. Crie um projeto no console do GCP (https://console.cloud.google.com) com faturamento ativado (necessário para Cloud Run / Cloud Build; com escala a zero o custo pessoal tende a ser mínimo ou zero dentro do free tier).
2. Instale a [Google Cloud CLI](https://cloud.google.com/sdk/docs/install) e autentique-se:
   ```bash
   gcloud auth login
   gcloud config set project SEU_PROJECT_ID
   ```
3. Defina as variáveis de ambiente locais em um arquivo `.env` (não versionado):
   ```env
   PROJECT_ID=seu-project-id-gcp
   BUCKET=nome-unico-do-seu-bucket
   GEMINI_API_KEY=sua-chave-gemini
   ```
4. Ative as APIs necessárias na região `southamerica-east1`:
   ```bash
   gcloud services enable \
     run.googleapis.com \
     artifactregistry.googleapis.com \
     cloudbuild.googleapis.com \
     cloudscheduler.googleapis.com \
     storage.googleapis.com
   ```
5. Crie a Service Account, o Bucket GCS e o repositório Docker no Artifact Registry:
   ```bash
   export PROJECT_ID="seu-project-id-gcp"
   export BUCKET="nome-unico-do-seu-bucket"
   export REGION="southamerica-east1"

   gcloud iam service-accounts create garmin-sa --display-name="Garmin AI Coach SA"

   gcloud storage buckets create "gs://$BUCKET" \
     --location="$REGION" \
     --uniform-bucket-level-access

   gcloud storage buckets add-iam-policy-binding "gs://$BUCKET" \
     --member="serviceAccount:garmin-sa@$PROJECT_ID.iam.gserviceaccount.com" \
     --role="roles/storage.objectAdmin"

   gcloud projects add-iam-policy-binding "$PROJECT_ID" \
     --member="serviceAccount:garmin-sa@$PROJECT_ID.iam.gserviceaccount.com" \
     --role="roles/run.invoker"

   gcloud artifacts repositories create garmin \
     --repository-format=docker \
     --location="$REGION"
   ```

---

## 5. Build, Backfill e Deploy

1. **Envie os tokens do Garmin para o bucket GCS:**
   ```bash
   gcloud storage cp ./garmin_tokens/* "gs://$BUCKET/tokens/"
   ```
2. **Compile e envie as imagens Docker (`garmin-sync` e `garmin-mcp`):**
   ```bash
   gcloud builds submit ./job --tag "$REGION-docker.pkg.dev/$PROJECT_ID/garmin/garmin-sync:latest"
   gcloud builds submit ./mcp --tag "$REGION-docker.pkg.dev/$PROJECT_ID/garmin/garmin-mcp:latest"
   ```
   *(Espelhe também `ghcr.io/open-webui/open-webui:main` para `$REGION-docker.pkg.dev/$PROJECT_ID/garmin/open-webui:main`, pois o Cloud Run não permite misturar registries no mesmo serviço multi-container.)*
3. **Crie e execute o Cloud Run Job (backfill inicial):**
   ```bash
   gcloud run jobs deploy garmin-daily-sync \
     --image "$REGION-docker.pkg.dev/$PROJECT_ID/garmin/garmin-sync:latest" \
     --region="$REGION" \
     --service-account="garmin-sa@$PROJECT_ID.iam.gserviceaccount.com" \
     --set-env-vars "BUCKET_NAME=$BUCKET" \
     --task-timeout=15m

   gcloud run jobs execute garmin-daily-sync --region="$REGION" --wait
   ```
4. **Agende a sincronização no Cloud Scheduler (14h, 22h e extra domingo às 22h30):**
   ```bash
   gcloud scheduler jobs create http garmin-daily-schedule \
     --location="$REGION" \
     --schedule="0 14,22 * * *" \
     --time-zone="America/Sao_Paulo" \
     --uri="https://$REGION-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/$PROJECT_ID/jobs/garmin-daily-sync:run" \
     --http-method=POST \
     --oauth-service-account-email="garmin-sa@$PROJECT_ID.iam.gserviceaccount.com"

   gcloud scheduler jobs create http garmin-sunday-workouts-schedule \
     --location="$REGION" \
     --schedule="30 22 * * 0" \
     --time-zone="America/Sao_Paulo" \
     --uri="https://$REGION-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/$PROJECT_ID/jobs/garmin-daily-sync:run" \
     --http-method=POST \
     --oauth-service-account-email="garmin-sa@$PROJECT_ID.iam.gserviceaccount.com"
   ```
5. **Renderize `service.yaml` a partir de `service.yaml.template` e publique no Cloud Run:**
   - Primeiro deploy com `ENABLE_SIGNUP="true"` e `WEBUI_SECRET_KEY` aleatório (`openssl rand -hex 32`).
   - Libere acesso HTTP público:
     ```bash
     gcloud run services replace service.yaml --region="$REGION"
     gcloud run services add-iam-policy-binding garmin-ai-coach \
       --region="$REGION" --member="allUsers" --role="roles/run.invoker"
     ```
   - Após criar sua conta admin no Open WebUI, altere `ENABLE_SIGNUP="false"` mantendo o mesmo `WEBUI_SECRET_KEY` e execute `gcloud run services replace service.yaml --region="$REGION"` novamente.

---

## 6. Configuração Pós-Deploy no Open WebUI

1. **Conectar o MCP:** `Admin Panel -> Settings -> External Tools -> + Add Connection`
   - **Type:** `MCP (Streamable HTTP)`
   - **URL:** `http://127.0.0.1:8000/mcp`
   - **Auth:** `None`
   - **ID:** `garmin-sqlite-mcp`
2. **Criar o Modelo Analista (`Workspace -> Models -> + New Model`):**
   - **Base Model:** `models/gemini-3.5-flash-lite`
   - **Tools:** selecione `garmin-sqlite-mcp`
   - **Advanced Params:** `Function Calling = Native` e `Stream Chat Response = True`
   - **Dica de economia:** desative `builtin_tools`, `code_interpreter`, `terminal`, `image_generation`, `video_generation` e `Auto-Tags` para evitar envio de schemas extras e chamadas desnecessárias.
   - **System Prompt recomendado:**
     ```text
     Você é meu analista de performance esportiva conectado ao meu banco SQLite do Garmin via MCP.

     Tabelas disponíveis:
     - atividades(activity_id, data_hora, nome, tipo, distancia_km, duracao_min, elevacao_m, fc_media, fc_max, pace_min_km, carga_treino, te_aerobico, te_anaerobico, calorias)
     - saude_diaria(data, sono_horas, sono_score, sono_profundo_min, sono_rem_min, hrv_media, hrv_semanal, hrv_status, fc_repouso, body_battery_max, body_battery_min, estresse_medio, passos)
     - treinos_prescritos(workout_id, data_agendada, titulo, esporte, descricao, duracao_estimada_min, distancia_estimada_km)

     Regras:
     1. Use agregações SQL via `consultar_historico_sql` para séries históricas; confirme nomes de `tipo` com `resumo_banco`.
     2. Use `obter_saude_15_dias` para avaliar fadiga, sono, HRV e recuperação.
     3. Use `obter_planilha_treinos` para consultar a planilha prescrita (vinda do Treinus via Garmin Calendar) nos dias passados e futuros.
     4. Cruze sempre `treinos_prescritos` com `atividades` (planejado vs. realizado) e `saude_diaria` (prontidão para os próximos treinos).
     5. Para gráficos, gere um bloco HTML autocontido com Chart.js via CDN, tema escuro e responsivo para celular.
     ```

---

## 7. Dashboard Web (`dashboard/` — `garmin-dashboard`)

Painel web em **FastAPI + Tailwind CSS + Chart.js** focado em longa distância (asfalto e trail), fortalecimento/escalada e preparação para alta montanha (> 6.000m), com atalhos deep-link (`?q=...&models=31-gemini-garmin`) para o Open WebUI.

1. Defina `DASHBOARD_PASSWORD` e `DASHBOARD_SECRET_KEY` no seu `.env` local (nunca versione esses valores).
2. Compile a imagem e publique o serviço `garmin-dashboard` no Cloud Run:
   ```bash
   gcloud builds submit ./dashboard --tag "$REGION-docker.pkg.dev/$PROJECT_ID/garmin/garmin-dashboard:latest"
   # Renderize dashboard-service.yaml a partir de dashboard-service.yaml.template e aplique:
   gcloud run services replace dashboard-service.yaml --region="$REGION"
   gcloud run services add-iam-policy-binding garmin-dashboard \
     --region="$REGION" --member="allUsers" --role="roles/run.invoker"
   ```
   *(O acesso à interface é protegido por login com senha e cookie `HttpOnly` assinado via HMAC-SHA256.)*

---

## Segurança

Nunca comite os seguintes arquivos/diretórios (todos já estão listados no `.gitignore`):
- `.env` e `.env.local`
- `.neon`
- `garmin_tokens/`
- `service.yaml` e `dashboard-service.yaml`
- `*.db`
