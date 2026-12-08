import json
import os
import sqlite3
from collections import OrderedDict
import httpx
from fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse

mcp = FastMCP("garmin-sqlite-mcp")
DB_PATH = os.environ.get("GARMIN_DB_PATH", "/data/garmin.db")
DB_URI = f"file:{DB_PATH}?mode=ro&immutable=1"
GEMINI_OPENAI_BASE = "https://generativelanguage.googleapis.com/v1beta/openai"

# Cache temporário de extra_content (thought_signature) exigido pelos modelos Gemini 3.x
THOUGHT_SIGS: OrderedDict[str, dict] = OrderedDict()
MAX_SIG_CACHE = 500


def _save_sig(tc_id: str | None, extra: dict | None) -> None:
    if not tc_id or not extra:
        return
    THOUGHT_SIGS[tc_id] = extra
    THOUGHT_SIGS.move_to_end(tc_id)
    while len(THOUGHT_SIGS) > MAX_SIG_CACHE:
        THOUGHT_SIGS.popitem(last=False)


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


@mcp.custom_route("/openai/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"])
async def gemini_openai_proxy(request: Request) -> Response:
    path = request.path_params.get("path", "").lstrip("/")
    target_url = f"{GEMINI_OPENAI_BASE}/{path}"
    if request.url.query:
        target_url = f"{target_url}?{request.url.query}"

    headers = {}
    if auth := request.headers.get("authorization"):
        headers["Authorization"] = auth
    if ct := request.headers.get("content-type"):
        headers["Content-Type"] = ct

    raw_body = await request.body()
    is_stream = False

    if request.method == "POST" and raw_body:
        try:
            payload = json.loads(raw_body)
            is_stream = bool(payload.get("stream"))
            # Re-injeta thought_signature salvo nos tool_calls do histórico (exigido pelo Gemini 3.x)
            for msg in payload.get("messages") or []:
                if msg.get("role") == "assistant" and isinstance(msg.get("tool_calls"), list):
                    for tc in msg["tool_calls"]:
                        tc_id = tc.get("id")
                        if tc_id and "extra_content" not in tc and tc_id in THOUGHT_SIGS:
                            tc["extra_content"] = THOUGHT_SIGS[tc_id]
            raw_body = json.dumps(payload).encode("utf-8")
        except Exception:
            pass

    if is_stream:
        async def event_stream():
            saw_tool_calls = False
            async with httpx.AsyncClient(timeout=120.0) as client:
                async with client.stream(
                    request.method, target_url, headers=headers, content=raw_body
                ) as upstream:
                    if upstream.status_code != 200:
                        err = await upstream.aread()
                        yield err
                        return
                    async for line in upstream.aiter_lines():
                        if not line:
                            yield b"\n"
                            continue
                        if line.startswith("data: "):
                            data_str = line[6:].strip()
                            if data_str == "[DONE]":
                                yield b"data: [DONE]\n\n"
                                continue
                            try:
                                chunk = json.loads(data_str)
                                for choice in chunk.get("choices") or []:
                                    delta = choice.get("delta") or {}
                                    tcs = delta.get("tool_calls")
                                    if isinstance(tcs, list) and tcs:
                                        saw_tool_calls = True
                                        for i, tc in enumerate(tcs):
                                            if "index" not in tc:
                                                tc["index"] = i
                                            _save_sig(tc.get("id"), tc.get("extra_content"))
                                    if saw_tool_calls and choice.get("finish_reason") == "stop":
                                        choice["finish_reason"] = "tool_calls"
                                yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n".encode("utf-8")
                            except Exception:
                                yield f"{line}\n".encode("utf-8")
                        else:
                            yield f"{line}\n".encode("utf-8")

        return StreamingResponse(event_stream(), media_type="text/event-stream")

    async with httpx.AsyncClient(timeout=120.0) as client:
        upstream = await client.request(
            request.method, target_url, headers=headers, content=raw_body
        )
        content = upstream.content
        if upstream.status_code == 200 and "application/json" in upstream.headers.get("content-type", ""):
            try:
                data = upstream.json()
                for choice in data.get("choices") or []:
                    msg = choice.get("message") or {}
                    for tc in msg.get("tool_calls") or []:
                        _save_sig(tc.get("id"), tc.get("extra_content"))
            except Exception:
                pass
        return Response(
            content=content,
            status_code=upstream.status_code,
            media_type=upstream.headers.get("content-type", "application/json"),
        )


if __name__ == "__main__":
    mcp.run(transport="streamable-http", host="127.0.0.1", port=8000, path="/mcp")
