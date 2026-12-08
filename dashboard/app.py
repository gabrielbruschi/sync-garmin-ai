import base64
import hashlib
import hmac
import os
import sqlite3
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

DB_PATH = os.environ.get("GARMIN_DB_PATH", "/data/garmin.db")
OPEN_WEBUI_URL = os.environ.get(
    "OPEN_WEBUI_URL",
    "https://garmin-ai-coach-1021218132136.southamerica-east1.run.app",
).rstrip("/")
OPEN_WEBUI_MODEL = os.environ.get("OPEN_WEBUI_MODEL", "31-gemini-garmin")
DASHBOARD_PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "")
_RAW_SECRET = os.environ.get("DASHBOARD_SECRET_KEY", "")
SECRET_KEY = (
    _RAW_SECRET.encode("utf-8")
    if _RAW_SECRET
    else hashlib.sha256(f"dev-fallback:{DASHBOARD_PASSWORD}".encode("utf-8")).digest()
)

COOKIE_NAME = "garmin_dash_session"
SESSION_TTL_SECONDS = 14 * 86400

ASFALTO_TYPES = {"running", "treadmill_running", "track_running"}
TRAIL_MONTANHA_TYPES = {
    "trail_running",
    "hiking",
    "mountaineering",
    "walking",
    "stair_climbing",
}
FORCA_ESCALADA_TYPES = {"strength_training", "indoor_climbing", "bouldering"}

GROUP_LABELS = {
    "asfalto": "Corrida Asfalto",
    "trail_montanha": "Trail & Montanha",
    "forca_escalada": "Fortalecimento & Escalada",
    "outros": "Outros",
}

PERIOD_DAYS = {
    "7d": 7,
    "30d": 30,
    "90d": 90,
    "1y": 365,
    "all": None,
}

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
app = FastAPI(title="Garmin High-Altitude Dashboard")


def classify_group(tipo: str | None) -> str:
    """Map Garmin activity type keys to training pillar groups."""
    t = (tipo or "").lower()
    if t in ASFALTO_TYPES:
        return "asfalto"
    if t in TRAIL_MONTANHA_TYPES:
        return "trail_montanha"
    if t in FORCA_ESCALADA_TYPES:
        return "forca_escalada"
    return "outros"


def _sign_session(exp_ts: int) -> str:
    payload = str(exp_ts).encode("utf-8")
    sig = hmac.new(SECRET_KEY, payload, hashlib.sha256).digest()
    token = base64.urlsafe_b64encode(payload + b"." + sig).decode("ascii")
    return token


def _verify_session(token: str | None) -> bool:
    if not token:
        return False
    try:
        raw = base64.urlsafe_b64decode(token.encode("ascii"))
        payload, sig = raw.split(b".", 1)
        expected = hmac.new(SECRET_KEY, payload, hashlib.sha256).digest()
        if not hmac.compare_digest(sig, expected):
            return False
        exp_ts = int(payload.decode("utf-8"))
        return exp_ts > int(time.time())
    except Exception:
        return False


def _is_authenticated(request: Request) -> bool:
    return _verify_session(request.cookies.get(COOKIE_NAME))


def _is_https(request: Request) -> bool:
    return (
        request.headers.get("x-forwarded-proto", "").lower() == "https"
        or request.url.scheme == "https"
    )


def _open_db() -> sqlite3.Connection:
    uri = f"file:{DB_PATH}?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _parse_iso_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _iso_week_label(dt: date) -> str:
    iso = dt.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def _build_dashboard_data(period: str, group: str) -> dict[str, Any]:
    days_back = PERIOD_DAYS.get(period, 90)
    today = date.today()
    cutoff_date = (today - timedelta(days=days_back)) if days_back is not None else None

    conn = _open_db()
    try:
        all_activities = [
            dict(r)
            for r in conn.execute(
                """
                SELECT activity_id, data_hora, nome, tipo, distancia_km, duracao_min,
                       elevacao_m, fc_media, fc_max, pace_min_km, carga_treino,
                       te_aerobico, te_anaerobico, calorias
                FROM atividades
                ORDER BY data_hora DESC
                """
            ).fetchall()
        ]
        health_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT data, sono_horas, sono_score, sono_profundo_min, sono_rem_min,
                       hrv_media, hrv_semanal, hrv_status, fc_repouso,
                       body_battery_max, body_battery_min, estresse_medio, passos
                FROM saude_diaria
                ORDER BY data ASC
                """
            ).fetchall()
        ]
        try:
            prescritos_rows = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT workout_id, data_agendada, titulo, esporte, descricao,
                           duracao_estimada_min, distancia_estimada_km
                    FROM treinos_prescritos
                    WHERE data_agendada BETWEEN date('now', '-15 days')
                                            AND date('now', '+14 days')
                    ORDER BY data_agendada ASC
                    """
                ).fetchall()
            ]
        except sqlite3.OperationalError:
            prescritos_rows = []
    finally:
        conn.close()

    last_activity_date = all_activities[0]["data_hora"][:10] if all_activities else None
    last_health_date = health_rows[-1]["data"] if health_rows else None

    activities_by_date: dict[str, list[dict[str, Any]]] = {}
    for act in all_activities:
        act["grupo"] = classify_group(act.get("tipo"))
        d_str = (act.get("data_hora") or "")[:10]
        if d_str:
            activities_by_date.setdefault(d_str, []).append(act)

    # Filter by period first (used for modality balance and weekly breakdown)
    period_activities: list[dict[str, Any]] = []
    for act in all_activities:
        act_date = _parse_iso_date(act.get("data_hora"))
        if cutoff_date is not None and (act_date is None or act_date < cutoff_date):
            continue
        period_activities.append(act)

    filtered_activities = (
        [a for a in period_activities if a["grupo"] == group]
        if group != "all"
        else period_activities
    )

    # Compute period span in weeks for weekly averages
    if cutoff_date is not None:
        span_days = max(days_back or 1, 7)
    elif filtered_activities:
        dates = [d for d in (_parse_iso_date(a.get("data_hora")) for a in filtered_activities) if d]
        span_days = max((max(dates) - min(dates)).days + 1, 7) if dates else 7
    else:
        span_days = 7
    span_weeks = max(span_days / 7.0, 1.0)

    # KPI aggregations on filtered_activities
    elevacao_total = 0.0
    elev_hours = 0.0
    dist_total = 0.0
    dur_total_min = 0.0
    km_asfalto = 0.0
    km_trail = 0.0
    dur_asfalto_min = 0.0
    dur_trail_min = 0.0
    sessoes_forca = 0
    dur_forca_min = 0.0

    weekly_map: dict[str, dict[str, Any]] = {}
    aerobic_eff: list[dict[str, Any]] = []
    longoes_list: list[dict[str, Any]] = []

    for act in filtered_activities:
        grp = act["grupo"]
        dist = float(act.get("distancia_km") or 0.0)
        dur_min = float(act.get("duracao_min") or 0.0)
        elev = float(act.get("elevacao_m") or 0.0)
        load = float(act.get("carga_treino") or 0.0)

        dist_total += dist
        dur_total_min += dur_min
        elevacao_total += elev
        if grp in ("asfalto", "trail_montanha") and elev > 0 and dur_min > 0:
            elev_hours += dur_min / 60.0

        if grp == "asfalto":
            km_asfalto += dist
            dur_asfalto_min += dur_min
        elif grp == "trail_montanha":
            km_trail += dist
            dur_trail_min += dur_min
        elif grp == "forca_escalada":
            sessoes_forca += 1
            dur_forca_min += dur_min

        act_dt = _parse_iso_date(act.get("data_hora"))
        if act_dt:
            wk = _iso_week_label(act_dt)
            entry = weekly_map.setdefault(
                wk,
                {
                    "week": wk,
                    "km_asfalto": 0.0,
                    "km_trail_montanha": 0.0,
                    "elevacao_m": 0.0,
                    "horas_forca": 0.0,
                    "carga_treino": 0.0,
                },
            )
            if grp == "asfalto":
                entry["km_asfalto"] += dist
            elif grp == "trail_montanha":
                entry["km_trail_montanha"] += dist
            elif grp == "forca_escalada":
                entry["horas_forca"] += dur_min / 60.0
            entry["elevacao_m"] += elev
            entry["carga_treino"] += load

        if grp in ("asfalto", "trail_montanha") and act.get("pace_min_km") and act.get("fc_media"):
            if 2.5 <= float(act["pace_min_km"]) <= 15.0:
                aerobic_eff.append(
                    {
                        "data": (act.get("data_hora") or "")[:10],
                        "nome": act.get("nome") or act.get("tipo"),
                        "tipo": act.get("tipo"),
                        "pace_min_km": round(float(act["pace_min_km"]), 2),
                        "fc_media": round(float(act["fc_media"]), 1),
                        "distancia_km": round(dist, 2),
                        "elevacao_m": round(elev, 0),
                    }
                )

        if dist >= 15.0 or elev >= 500.0 or dur_min >= 90.0:
            longoes_list.append(
                {
                    "data": (act.get("data_hora") or "")[:10],
                    "nome": act.get("nome") or act.get("tipo"),
                    "tipo": act.get("tipo"),
                    "distancia_km": round(dist, 2),
                    "elevacao_m": round(elev, 0),
                    "duracao_min": round(dur_min, 0),
                }
            )

    weekly_volume = [
        {
            "week": v["week"],
            "km_asfalto": round(v["km_asfalto"], 1),
            "km_trail_montanha": round(v["km_trail_montanha"], 1),
            "elevacao_m": round(v["elevacao_m"], 0),
            "horas_forca": round(v["horas_forca"], 1),
            "carga_treino": round(v["carga_treino"], 0),
        }
        for _, v in sorted(weekly_map.items())
    ]

    aerobic_eff.sort(key=lambda x: x["data"])
    if len(aerobic_eff) > 80:
        aerobic_eff = aerobic_eff[-80:]

    # Modality balance across ALL activities in the selected period
    balance_map: dict[str, dict[str, Any]] = {
        k: {"key": k, "label": label, "horas": 0.0, "sessoes": 0}
        for k, label in GROUP_LABELS.items()
    }
    for act in period_activities:
        grp = act["grupo"]
        balance_map[grp]["horas"] += float(act.get("duracao_min") or 0.0) / 60.0
        balance_map[grp]["sessoes"] += 1
    modality_balance = [
        {
            "key": b["key"],
            "label": b["label"],
            "horas": round(b["horas"], 1),
            "sessoes": b["sessoes"],
        }
        for b in balance_map.values()
    ]

    # ACWR (7-day acute load vs 28-day chronic weekly average across all activities)
    cutoff_7 = today - timedelta(days=7)
    cutoff_28 = today - timedelta(days=28)
    acute_7d = 0.0
    chronic_28d = 0.0
    for act in all_activities:
        act_dt = _parse_iso_date(act.get("data_hora"))
        load = float(act.get("carga_treino") or 0.0)
        if not act_dt or load <= 0:
            continue
        if act_dt >= cutoff_7:
            acute_7d += load
        if act_dt >= cutoff_28:
            chronic_28d += load
    chronic_weekly_avg = chronic_28d / 4.0 if chronic_28d > 0 else 0.0
    acwr_ratio = round(acute_7d / chronic_weekly_avg, 2) if chronic_weekly_avg > 0 else None

    # Planilha enrichment + 15d adherence
    today_iso = today.isoformat()
    planilha_enriched: list[dict[str, Any]] = []
    adherence_total = 0
    adherence_done = 0

    for item in prescritos_rows:
        d_ag = item.get("data_agendada") or ""
        day_acts = activities_by_date.get(d_ag, [])
        if day_acts:
            status = "realizado"
            best = max(day_acts, key=lambda a: float(a.get("duracao_min") or 0.0))
            realizado_resumo = (
                f"{best.get('nome') or best.get('tipo')} "
                f"({round(float(best.get('distancia_km') or 0.0), 1)} km, "
                f"{round(float(best.get('elevacao_m') or 0.0), 0):.0f} m D+)"
            )
        elif d_ag > today_iso:
            status = "agendado"
            realizado_resumo = None
        else:
            status = "pendente"
            realizado_resumo = None

        if d_ag <= today_iso:
            adherence_total += 1
            if status == "realizado":
                adherence_done += 1

        planilha_enriched.append(
            {
                **item,
                "status": status,
                "realizado_resumo": realizado_resumo,
            }
        )

    latest_health = health_rows[-1] if health_rows else {}

    return {
        "meta": {
            "last_activity_date": last_activity_date,
            "last_health_date": last_health_date,
            "period": period,
            "group": group,
            "open_webui_url": OPEN_WEBUI_URL,
            "open_webui_model": OPEN_WEBUI_MODEL,
        },
        "kpis": {
            "elevacao_total_m": round(elevacao_total, 0),
            "elevacao_por_hora": round(elevacao_total / elev_hours, 0) if elev_hours > 0 else 0,
            "meta_6000_pct": round((elevacao_total / 6000.0) * 100.0, 1),
            "distancia_total_km": round(dist_total, 1),
            "horas_totais": round(dur_total_min / 60.0, 1),
            "km_asfalto": round(km_asfalto, 1),
            "km_trail_montanha": round(km_trail, 1),
            "horas_asfalto": round(dur_asfalto_min / 60.0, 1),
            "horas_trail_montanha": round(dur_trail_min / 60.0, 1),
            "sessoes_forca": sessoes_forca,
            "sessoes_forca_por_semana": round(sessoes_forca / span_weeks, 1),
            "horas_forca_escalada": round(dur_forca_min / 60.0, 1),
            "prontidao": {
                "data": latest_health.get("data"),
                "hrv_media": latest_health.get("hrv_media"),
                "hrv_semanal": latest_health.get("hrv_semanal"),
                "hrv_status": latest_health.get("hrv_status"),
                "fc_repouso": latest_health.get("fc_repouso"),
                "sono_horas": latest_health.get("sono_horas"),
                "sono_score": latest_health.get("sono_score"),
                "body_battery_max": latest_health.get("body_battery_max"),
                "estresse_medio": latest_health.get("estresse_medio"),
            },
            "aderencia_planilha": {
                "cumpridos": adherence_done,
                "total": adherence_total,
                "pct": round((adherence_done / adherence_total) * 100.0, 0)
                if adherence_total > 0
                else None,
            },
            "acwr": {
                "acute_7d": round(acute_7d, 0),
                "chronic_weekly_avg": round(chronic_weekly_avg, 0),
                "ratio": acwr_ratio,
            },
        },
        "charts": {
            "weekly_volume": weekly_volume,
            "aerobic_efficiency": aerobic_eff,
            "health_15d": health_rows,
            "modality_balance": modality_balance,
            "longoes": {
                "count": len(longoes_list),
                "items": longoes_list[:8],
            },
        },
        "planilha": planilha_enriched,
        "atividades_recentes": filtered_activities[:40],
    }


@app.get("/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "db_exists": os.path.exists(DB_PATH)}


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    if _is_authenticated(request):
        return RedirectResponse(url="/", status_code=303)
    return templates.TemplateResponse(request, "login.html", {"error": None})


@app.post("/login", response_class=HTMLResponse)
def login_submit(request: Request, password: str = Form(...)):
    if not DASHBOARD_PASSWORD or not hmac.compare_digest(password, DASHBOARD_PASSWORD):
        return templates.TemplateResponse(
            request,
            "login.html",
            {"error": "Senha incorreta. Tente novamente."},
            status_code=401,
        )

    exp_ts = int(time.time()) + SESSION_TTL_SECONDS
    token = _sign_session(exp_ts)
    resp = RedirectResponse(url="/", status_code=303)
    resp.set_cookie(
        key=COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        secure=_is_https(request),
        max_age=SESSION_TTL_SECONDS,
    )
    return resp


@app.post("/logout")
def logout() -> RedirectResponse:
    resp = RedirectResponse(url="/login", status_code=303)
    resp.delete_cookie(COOKIE_NAME)
    return resp


@app.get("/", response_class=HTMLResponse)
def dashboard_page(request: Request):
    if not _is_authenticated(request):
        return RedirectResponse(url="/login", status_code=303)
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "open_webui_url": OPEN_WEBUI_URL,
            "open_webui_model": OPEN_WEBUI_MODEL,
        },
    )


@app.get("/api/dashboard")
def api_dashboard(
    request: Request,
    period: str = Query("90d", pattern="^(7d|30d|90d|1y|all)$"),
    group: str = Query("all", pattern="^(all|asfalto|trail_montanha|forca_escalada)$"),
) -> JSONResponse:
    if not _is_authenticated(request):
        return JSONResponse({"detail": "Unauthorized"}, status_code=401)
    if not os.path.exists(DB_PATH):
        return JSONResponse({"detail": "Database not available"}, status_code=503)
    data = _build_dashboard_data(period=period, group=group)
    return JSONResponse(data)
