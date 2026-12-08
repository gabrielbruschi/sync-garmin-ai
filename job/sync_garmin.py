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


def sync_scheduled_workouts(client: Garmin, conn: sqlite3.Connection):
    today = date.today()
    meses_alvo = set()
    for delta_dias in (-20, 0, 20):
        ref = today + timedelta(days=delta_dias)
        meses_alvo.add((ref.year, ref.month - 1))

    detalhes_cache = {}
    rows = []

    for year, month_zero in sorted(meses_alvo):
        try:
            cal = client.connectapi(f"/calendar-service/year/{year}/month/{month_zero}") or {}
        except Exception as e:
            print(f"Aviso ao ler calendário {year}-{month_zero + 1}: {e}")
            continue

        for item in cal.get("calendarItems", []):
            if item.get("itemType") != "workout":
                continue

            workout_id = item.get("workoutId") or item.get("id")
            data_agendada = item.get("date")
            if not workout_id or not data_agendada:
                continue

            if workout_id not in detalhes_cache:
                try:
                    detalhes_cache[workout_id] = client.get_workout_by_id(workout_id) or {}
                    time.sleep(0.3)
                except Exception:
                    detalhes_cache[workout_id] = {}

            det = detalhes_cache[workout_id]
            dur_sec = det.get("estimatedDurationInSecs") or item.get("duration")
            dist_m = det.get("estimatedDistanceInMeters") or item.get("distance")

            rows.append((
                workout_id,
                data_agendada,
                det.get("workoutName") or item.get("title"),
                item.get("sportTypeKey") or (det.get("sportType") or {}).get("sportTypeKey"),
                det.get("description"),
                round(dur_sec / 60.0, 1) if dur_sec else None,
                round(dist_m / 1000.0, 2) if dist_m else None,
            ))

    if rows:
        conn.executemany(
            """
            INSERT OR REPLACE INTO treinos_prescritos (
                workout_id, data_agendada, titulo, esporte,
                descricao, duracao_estimada_min, distancia_estimada_km
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.commit()
    print(f"Treinos prescritos sincronizados: {len(rows)}")


def main():
    gcs_client = storage.Client()
    bucket = gcs_client.bucket(BUCKET_NAME)

    download_from_gcs(bucket)

    client = Garmin()
    client.login(tokenstore=str(TOKEN_DIR))
    if hasattr(client, "client") and hasattr(client.client, "dump"):
        client.client.dump(str(TOKEN_DIR))
    else:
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
