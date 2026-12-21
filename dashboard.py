"""
Painel Web Local do Monitor OLX + Gemini (`http://127.0.0.1:8000`).

Interface em 3 blocos (100% em português, sem consumir tokens de IA):
1. Top 10 Oportunidades (filtros rápidos + botão Abrir na OLX / Já vi - Ocultar)
2. Relatórios Rápidos de 1 clique (Noite, Última 1h, Aprovados, Quase meta, Defeitos)
3. Controle do Robô (status ao vivo, Ligar/Pausar, ajuste de PRECO_MINIMO/LUCRO_MINIMO e logs)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from config import (
    BASE_DIR,
    DB_PATH,
    TAXA_GARANTIA_OLX_FIXA,
    TAXA_GARANTIA_OLX_PCT,
    TAXA_MERCADO_LIVRE_PCT,
    eh_retirada_permitida,
)
from database import definir_oculto, inicializar_banco

CONFIG_PATH: Path = BASE_DIR / "config.py"
PID_PATH: Path = BASE_DIR / "monitor.pid"
LOG_PATH: Path = BASE_DIR / "monitor.log"
PYTHON_EXE: Path = BASE_DIR / ".venv" / "Scripts" / "python.exe"
MAIN_PATH: Path = BASE_DIR / "main.py"


def _conectar_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def _ler_parametros_config() -> dict[str, float]:
    """Lê PRECO_MINIMO e LUCRO_MINIMO diretamente de config.py."""
    conteudo = CONFIG_PATH.read_text(encoding="utf-8")

    def _extrair(nome: str, padrao: float) -> float:
        m = re.search(rf"^{nome}\s*:\s*float\s*=\s*([0-9]+(?:\.[0-9]+)?)", conteudo, re.MULTILINE)
        return float(m.group(1)) if m else padrao

    return {
        "preco_minimo": _extrair("PRECO_MINIMO", 400.0),
        "lucro_minimo": _extrair("LUCRO_MINIMO", 750.0),
    }


def _atualizar_parametros_config(preco_minimo: float, lucro_minimo: float) -> None:
    """Atualiza PRECO_MINIMO e LUCRO_MINIMO em config.py de forma segura."""
    conteudo = CONFIG_PATH.read_text(encoding="utf-8")
    for chave, valor in (("PRECO_MINIMO", preco_minimo), ("LUCRO_MINIMO", lucro_minimo)):
        conteudo, n = re.subn(
            rf"^({chave}\s*:\s*float\s*=\s*)[0-9]+(?:\.[0-9]+)?",
            rf"\g<1>{valor:.1f}",
            conteudo,
            count=1,
            flags=re.MULTILINE,
        )
        if n == 0:
            raise RuntimeError(f"Não foi possível localizar {chave} em config.py.")
    CONFIG_PATH.write_text(conteudo, encoding="utf-8")


def _processo_ativo(pid: int) -> bool:
    """Verifica no Windows se o PID está ativo via tasklist."""
    try:
        res = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return str(pid) in (res.stdout or "")
    except Exception:
        return False


def _status_robo() -> dict[str, Any]:
    """Verifica monitor.pid e informa se o robô está rodando."""
    pid: int | None = None
    rodando = False
    if PID_PATH.exists():
        raw = PID_PATH.read_text(encoding="utf-8").strip()
        if raw.isdigit():
            pid_candidato = int(raw)
            if _processo_ativo(pid_candidato):
                pid = pid_candidato
                rodando = True
            else:
                try:
                    PID_PATH.unlink()
                except Exception:
                    pass
    return {"rodando": rodando, "pid": pid}


def _ler_ultimos_logs(qtd_linhas: int = 40) -> list[str]:
    if not LOG_PATH.exists():
        return []
    try:
        linhas = LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
        return linhas[-qtd_linhas:]
    except Exception:
        return []


def _iniciar_robo() -> dict[str, Any]:
    st = _status_robo()
    if st["rodando"]:
        return {"ok": True, "mensagem": "O robô já está rodando.", **st}

    py_exec = str(PYTHON_EXE if PYTHON_EXE.exists() else Path(sys.executable))
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
        subprocess, "CREATE_NEW_PROCESS_GROUP", 0
    )
    boot_log_path = BASE_DIR / "monitor_boot.log"
    boot_log_file = open(boot_log_path, "a", encoding="utf-8")
    try:
        proc = subprocess.Popen(
            [py_exec, "-u", str(MAIN_PATH)],
            cwd=str(BASE_DIR),
            stdout=subprocess.DEVNULL,
            stderr=boot_log_file,
            creationflags=creationflags,
        )
    finally:
        boot_log_file.close()

    # Aguarda até 9s para o main.py concluir imports e gravar monitor.pid
    for _ in range(45):
        time.sleep(0.2)
        if proc.poll() is not None:
            erro_tail = ""
            try:
                linhas = boot_log_path.read_text(encoding="utf-8", errors="replace").splitlines()
                erro_tail = " | ".join(linhas[-4:])
            except Exception:
                pass
            return {
                "ok": False,
                "rodando": False,
                "pid": None,
                "mensagem": f"Falha ao iniciar o robô (código {proc.returncode}): {erro_tail or 'ver monitor_boot.log'}",
            }
        st = _status_robo()
        if st["rodando"]:
            return {"ok": True, "mensagem": "Robô iniciado com sucesso.", **st}

    if not PID_PATH.exists():
        try:
            PID_PATH.write_text(str(proc.pid), encoding="utf-8")
        except Exception:
            pass
    return {"ok": True, "mensagem": "Robô iniciado em segundo plano.", "rodando": True, "pid": proc.pid}


def _parar_robo() -> dict[str, Any]:
    st = _status_robo()
    if not st["rodando"] or not st["pid"]:
        return {"ok": True, "mensagem": "O robô já estava pausado.", "rodando": False, "pid": None}

    subprocess.run(
        ["taskkill", "/PID", str(st["pid"]), "/T", "/F"],
        capture_output=True,
        text=True,
        timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        if PID_PATH.exists():
            PID_PATH.unlink()
    except Exception:
        pass
    return {"ok": True, "mensagem": "Robô pausado com sucesso.", "rodando": False, "pid": None}


def _serializar_anuncio(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    try:
        itens = json.loads(d.get("itens_identificados") or "[]")
        if not isinstance(itens, list):
            itens = [str(itens)]
    except Exception:
        itens = []
    d["itens_identificados"] = itens
    d["aceita_olx_pay"] = bool(d.get("aceita_olx_pay"))
    d["tem_defeito_ou_risco"] = bool(d.get("tem_defeito_ou_risco"))
    d["oculto"] = bool(d.get("oculto"))
    d["categoria"] = str(d.get("categoria") or "nintendo")
    preco = float(d.get("preco_anunciado") or 0.0)
    revenda = float(d.get("valor_revenda_estimado") or 0.0)
    sem_taxa_olx = (not d["aceita_olx_pay"]) and eh_retirada_permitida(
        str(d.get("localizacao") or ""), str(d.get("url") or "")
    )
    custo_garantia_olx = (
        0.0
        if sem_taxa_olx or preco <= 0
        else round(preco * TAXA_GARANTIA_OLX_PCT + TAXA_GARANTIA_OLX_FIXA, 2)
    )
    custo_ml = round(revenda * TAXA_MERCADO_LIVRE_PCT, 2) if revenda > 0 else 0.0
    total_taxas = round(custo_garantia_olx + custo_ml, 2)
    lucro = round(revenda - preco - total_taxas, 2)
    d["custo_garantia_olx"] = custo_garantia_olx
    d["custo_ml"] = custo_ml
    d["total_taxas"] = total_taxas
    d["lucro_estimado"] = lucro
    d["roi_pct"] = round((lucro / preco * 100.0), 1) if preco > 0 else 0.0
    return d


def _consultar_stats() -> dict[str, Any]:
    inicializar_banco()
    with _conectar_db() as conn:
        rows = conn.execute(
            "SELECT status, COUNT(*) as qtd FROM anuncios GROUP BY status"
        ).fetchall()
        ocultos = conn.execute(
            "SELECT COUNT(*) as qtd FROM anuncios WHERE COALESCE(oculto, 0) = 1"
        ).fetchone()["qtd"]

    contagens = {"total": 0, "aprovado": 0, "reprovado": 0, "erro": 0, "ocultos": int(ocultos)}
    for r in rows:
        st = r["status"]
        q = int(r["qtd"])
        contagens["total"] += q
        if st in contagens:
            contagens[st] = q

    params = _ler_parametros_config()
    robo = _status_robo()
    logs = _ler_ultimos_logs(40)
    ciclo_atual = None
    for linha in reversed(logs):
        m = re.search(r"Ciclo #(\d+)", linha)
        if m:
            ciclo_atual = int(m.group(1))
            break

    return {
        "stats": contagens,
        "config": params,
        "robo": {**robo, "ciclo_atual": ciclo_atual},
        "logs": logs,
    }


def _consultar_top10(params: dict[str, list[str]]) -> list[dict[str, Any]]:
    inicializar_banco()
    periodo = (params.get("periodo", ["todos"])[0] or "todos").lower()
    olx_pay = (params.get("olx_pay", ["0"])[0] or "0") in ("1", "true", "sim")
    console = (params.get("console", ["todos"])[0] or "todos").lower()
    mostrar_ocultos = (params.get("mostrar_ocultos", ["0"])[0] or "0") in ("1", "true", "sim")

    filtros = ["tem_defeito_ou_risco = 0"]
    args: list[Any] = []

    if not mostrar_ocultos:
        filtros.append("COALESCE(oculto, 0) = 0")
    if olx_pay:
        filtros.append("aceita_olx_pay = 1")

    agora = datetime.now()
    if periodo == "hoje":
        inicio_hoje = agora.replace(hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")
        filtros.append("data_processamento >= ?")
        args.append(inicio_hoje)
    elif periodo == "24h":
        limite = (agora - timedelta(hours=24)).isoformat(timespec="seconds")
        filtros.append("data_processamento >= ?")
        args.append(limite)

    if console == "wiiu":
        filtros.append("(LOWER(titulo) LIKE '%wii%' OR LOWER(itens_identificados) LIKE '%wii%')")
    elif console == "3ds":
        filtros.append("(LOWER(titulo) LIKE '%3ds%' OR LOWER(itens_identificados) LIKE '%3ds%')")
    elif console == "2ds":
        filtros.append("(LOWER(titulo) LIKE '%2ds%' OR LOWER(itens_identificados) LIKE '%2ds%')")

    where_sql = " AND ".join(filtros)
    sql = f"""
        SELECT * FROM anuncios
        WHERE {where_sql}
        ORDER BY lucro_estimado DESC, data_processamento DESC
        LIMIT 10
    """
    with _conectar_db() as conn:
        rows = conn.execute(sql, args).fetchall()
    return [_serializar_anuncio(r) for r in rows]


def _consultar_limitadas() -> dict[str, Any]:
    """Retorna todas as edições limitadas/especiais já registradas (por flag ou palavras-chave)."""
    inicializar_banco()
    termos = (
        "edição", "edicao", "limitada", "especial", "zelda", "pokémon", "pokemon",
        "galaxy", "fire emblem", "minecraft", "creeper", "pikachu", "samus",
        "snes", "super nintendo", "mario & luigi", "mario e luigi", "mario maker",
        "smash bros", "animal crossing", "dragon quest", "monster hunter",
        "disney magical", "nes edition", "persona", "hyrule", "majora", "wind waker",
    )
    clausulas_kw = " OR ".join(
        "(LOWER(titulo) LIKE ? OR LOWER(itens_identificados) LIKE ?)" for _ in termos
    )
    args: list[str] = []
    for t in termos:
        padrao = f"%{t}%"
        args.extend([padrao, padrao])

    sql = f"""
        SELECT * FROM anuncios
        WHERE COALESCE(edicao_limitada, 0) = 1
           OR ({clausulas_kw})
        ORDER BY data_processamento DESC
        LIMIT 80
    """
    with _conectar_db() as conn:
        rows = conn.execute(sql, args).fetchall()

    itens = [_serializar_anuncio(r) for r in rows]
    aprovados = sum(1 for it in itens if it["status"] == "aprovado")
    resumo = f"Edições Limitadas / Especiais encontradas: {len(itens)} anúncio(s) ({aprovados} aprovado(s))."
    return {"resumo": resumo, "total": len(itens), "itens": itens}


def _consultar_relatorio(tipo: str) -> dict[str, Any]:
    inicializar_banco()
    tipo = (tipo or "noite").lower()
    agora = datetime.now()

    with _conectar_db() as conn:
        if tipo == "noite":
            desde = (agora - timedelta(hours=12)).isoformat(timespec="seconds")
            rows = conn.execute(
                "SELECT * FROM anuncios WHERE data_processamento >= ? ORDER BY lucro_estimado DESC LIMIT 30",
                (desde,),
            ).fetchall()
            aprovados = sum(1 for r in rows if r["status"] == "aprovado")
            resumo = f"Últimas 12 horas: {len(rows)} anúncio(s) analisado(s) | {aprovados} aprovado(s)."
        elif tipo == "1h":
            desde = (agora - timedelta(hours=1)).isoformat(timespec="seconds")
            rows = conn.execute(
                "SELECT * FROM anuncios WHERE data_processamento >= ? ORDER BY data_processamento DESC LIMIT 30",
                (desde,),
            ).fetchall()
            aprovados = sum(1 for r in rows if r["status"] == "aprovado")
            resumo = f"Última 1 hora: {len(rows)} anúncio(s) analisado(s) | {aprovados} aprovado(s)."
        elif tipo == "aprovados":
            rows = conn.execute(
                "SELECT * FROM anuncios WHERE status = 'aprovado' ORDER BY lucro_estimado DESC LIMIT 50"
            ).fetchall()
            resumo = f"Todos os aprovados registrados: {len(rows)} oportunidade(s)."
        elif tipo == "quase":
            rows = conn.execute(
                """
                SELECT * FROM anuncios
                WHERE status = 'reprovado'
                  AND tem_defeito_ou_risco = 0
                  AND lucro_estimado >= 200
                ORDER BY lucro_estimado DESC
                LIMIT 30
                """
            ).fetchall()
            resumo = f"Quase bateram a meta (lucro >= R$ 200 sem defeito): {len(rows)} anúncio(s)."
        elif tipo == "defeitos":
            rows = conn.execute(
                """
                SELECT * FROM anuncios
                WHERE tem_defeito_ou_risco = 1
                ORDER BY data_processamento DESC
                LIMIT 30
                """
            ).fetchall()
            resumo = f"Barrados por defeito, risco ou pegadinha: {len(rows)} anúncio(s) recentes."
        else:
            raise ValueError(f"Tipo de relatório desconhecido: {tipo}")

    itens = [_serializar_anuncio(r) for r in rows]
    return {"tipo": tipo, "resumo": resumo, "total": len(itens), "itens": itens}


HTML_DASHBOARD = r"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Monitor OLX + Gemini • Painel Local</title>
  <style>
    :root {
      --bg: #0f1016;
      --card: #181a24;
      --card-2: #202331;
      --border: #2c3144;
      --text: #f3f4f6;
      --muted: #9ca3af;
      --purple: #7c3aed;
      --purple-olx: #6e0ad6;
      --green: #10b981;
      --green-bg: rgba(16, 185, 129, 0.14);
      --blue: #60a5fa;
      --amber: #f59e0b;
      --red: #ef4444;
      --red-bg: rgba(239, 68, 68, 0.14);
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.45;
    }
    .topbar {
      background: linear-gradient(90deg, #1b1230, #161824);
      border-bottom: 1px solid var(--border);
      padding: 14px 22px;
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      position: sticky;
      top: 0;
      z-index: 20;
    }
    .brand {
      display: flex;
      align-items: center;
      gap: 12px;
    }
    .brand h1 {
      margin: 0;
      font-size: 18px;
      font-weight: 700;
    }
    .pill {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 4px 10px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 600;
      border: 1px solid var(--border);
      background: var(--card);
    }
    .pill.on { color: var(--green); background: var(--green-bg); border-color: rgba(16,185,129,0.4); }
    .pill.off { color: var(--red); background: var(--red-bg); border-color: rgba(239,68,68,0.4); }
    .stats-strip {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      align-items: center;
    }
    .container {
      max-width: 1180px;
      margin: 0 auto;
      padding: 18px 20px 42px;
    }
    .tabs {
      display: flex;
      gap: 8px;
      flex-wrap: wrap;
      margin-bottom: 18px;
      border-bottom: 1px solid var(--border);
      padding-bottom: 12px;
    }
    .tab-btn {
      background: var(--card);
      color: var(--muted);
      border: 1px solid var(--border);
      padding: 10px 16px;
      border-radius: 10px;
      font-size: 14px;
      font-weight: 600;
      cursor: pointer;
      transition: 0.15s;
    }
    .tab-btn:hover { color: var(--text); border-color: var(--purple); }
    .tab-btn.active {
      background: var(--purple-olx);
      color: #fff;
      border-color: var(--purple);
    }
    .panel { display: none; }
    .panel.active { display: block; }

    .filters-bar {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 12px 14px;
      display: flex;
      flex-wrap: wrap;
      gap: 12px;
      align-items: center;
      margin-bottom: 16px;
    }
    .filter-group {
      display: flex;
      align-items: center;
      gap: 6px;
      font-size: 13px;
      color: var(--muted);
    }
    select, input[type="number"] {
      background: var(--card-2);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 6px 10px;
      font-size: 13px;
    }
    label.check {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      font-size: 13px;
      color: var(--text);
      cursor: pointer;
      user-select: none;
    }
    .btn {
      background: var(--card-2);
      color: var(--text);
      border: 1px solid var(--border);
      padding: 8px 14px;
      border-radius: 8px;
      font-size: 13px;
      font-weight: 600;
      cursor: pointer;
      text-decoration: none;
      display: inline-flex;
      align-items: center;
      gap: 6px;
      transition: 0.15s;
    }
    .btn:hover { border-color: var(--purple); }
    .btn-primary { background: var(--purple-olx); border-color: var(--purple); color: #fff; }
    .btn-green { background: #059669; border-color: #10b981; color: #fff; }
    .btn-red { background: #b91c1c; border-color: #ef4444; color: #fff; }
    .btn-active { background: var(--purple); border-color: #a78bfa; color: #fff; }

    .cards-grid {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(340px, 1fr));
      gap: 14px;
    }
    .ad-card {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 15px;
      display: flex;
      flex-direction: column;
      gap: 10px;
    }
    .ad-card.aprovado { border-color: rgba(16, 185, 129, 0.55); }
    .ad-card.risco { border-color: rgba(239, 68, 68, 0.45); }
    .ad-header {
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 8px;
    }
    .rank-badge {
      background: var(--purple-olx);
      color: #fff;
      font-weight: 800;
      font-size: 12px;
      padding: 3px 8px;
      border-radius: 6px;
      white-space: nowrap;
    }
    .ad-title {
      margin: 0;
      font-size: 15px;
      font-weight: 700;
      color: #fff;
      flex: 1;
    }
    .ad-meta {
      font-size: 12px;
      color: var(--muted);
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      align-items: center;
    }
    .tag {
      padding: 2px 8px;
      border-radius: 5px;
      font-size: 11px;
      font-weight: 600;
    }
    .tag-pay { background: var(--green-bg); color: var(--green); }
    .tag-nopay { background: rgba(156,163,175,0.14); color: var(--muted); }
    .tag-risco { background: var(--red-bg); color: var(--red); }
    .metrics {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 8px;
    }
    .metric-box {
      background: var(--card-2);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 8px;
      text-align: center;
    }
    .metric-box.lucro { background: var(--green-bg); border-color: rgba(16,185,129,0.4); }
    .metric-box.prejuizo { background: var(--red-bg); border-color: rgba(239,68,68,0.4); }
    .metric-label { font-size: 11px; color: var(--muted); }
    .metric-val { font-size: 14px; font-weight: 700; margin-top: 2px; }
    .metric-box.lucro .metric-val { color: var(--green); }
    .metric-box.prejuizo .metric-val { color: var(--red); }

    .itens-list {
      margin: 0;
      padding-left: 18px;
      font-size: 12.5px;
      color: #d1d5db;
    }
    .itens-list li { margin-bottom: 3px; }
    .resumo-txt {
      font-size: 12.5px;
      color: var(--muted);
      background: var(--card-2);
      border-left: 3px solid var(--purple);
      padding: 8px 10px;
      border-radius: 6px;
      margin: 0;
    }
    .ad-actions {
      display: flex;
      justify-content: space-between;
      gap: 8px;
      margin-top: auto;
      padding-top: 4px;
    }
    .ad-actions .btn { flex: 1; justify-content: center; }

    .report-buttons {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      margin-bottom: 14px;
    }
    .report-summary {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 12px 14px;
      margin-bottom: 14px;
      font-size: 14px;
      font-weight: 600;
    }

    .control-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(300px, 1fr));
      gap: 16px;
      margin-bottom: 16px;
    }
    .control-box {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 16px;
    }
    .control-box h3 { margin: 0 0 12px 0; font-size: 15px; }
    .form-row {
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 10px;
      gap: 10px;
    }
    .form-row label { font-size: 13px; color: var(--muted); }
    .form-row input { width: 140px; }
    .logs-box {
      background: #090a0f;
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 12px;
      font-family: Consolas, "Courier New", monospace;
      font-size: 12px;
      color: #d1d5db;
      max-height: 360px;
      overflow-y: auto;
      white-space: pre-wrap;
    }
    .empty {
      background: var(--card);
      border: 1px dashed var(--border);
      border-radius: 12px;
      padding: 28px;
      text-align: center;
      color: var(--muted);
    }
    .toast {
      position: fixed;
      bottom: 18px;
      right: 18px;
      background: #1f2937;
      border: 1px solid var(--purple);
      color: #fff;
      padding: 10px 14px;
      border-radius: 10px;
      font-size: 13px;
      display: none;
      z-index: 50;
    }
  </style>
</head>
<body>
  <header class="topbar">
    <div class="brand">
      <h1>🎮 Monitor OLX + Gemini</h1>
      <span id="robo-pill" class="pill off">● Verificando...</span>
    </div>
    <div class="stats-strip">
      <span class="pill" id="stat-total">Banco: --</span>
      <span class="pill" id="stat-aprov">Aprovados: --</span>
      <span class="pill" id="stat-params">Mínimo: -- | Meta: --</span>
    </div>
  </header>

  <main class="container">
    <nav class="tabs">
      <button class="tab-btn active" data-tab="top10">🏆 Top 10 Oportunidades</button>
      <button class="tab-btn" data-tab="limitadas">✨ Edições Limitadas</button>
      <button class="tab-btn" data-tab="relatorios">📊 Relatórios Rápidos</button>
      <button class="tab-btn" data-tab="controle">🎛️ Controle do Robô</button>
    </nav>

    <!-- ABA 1: TOP 10 -->
    <section id="tab-top10" class="panel active">
      <div class="filters-bar">
        <div class="filter-group">
          <span>Período:</span>
          <select id="f-periodo">
            <option value="todos">Todos</option>
            <option value="hoje">Hoje</option>
            <option value="24h">Últimas 24h</option>
          </select>
        </div>
        <div class="filter-group">
          <span>Console:</span>
          <select id="f-console">
            <option value="todos">Todos</option>
            <option value="wiiu">Wii / Wii U</option>
            <option value="3ds">3DS</option>
            <option value="2ds">2DS</option>
          </select>
        </div>
        <label class="check"><input type="checkbox" id="f-olxpay" /> Só com OLX Pay</label>
        <label class="check"><input type="checkbox" id="f-ocultos" /> Mostrar ocultos</label>
        <button class="btn" onclick="carregarTop10()">🔄 Atualizar</button>
      </div>
      <div id="top10-grid" class="cards-grid"></div>
    </section>

    <!-- ABA 2: EDIÇÕES LIMITADAS -->
    <section id="tab-limitadas" class="panel">
      <div class="report-summary" style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:10px;">
        <span id="lim-summary">Carregando edições limitadas...</span>
        <button class="btn" onclick="carregarLimitadas()">🔄 Atualizar</button>
      </div>
      <div id="lim-grid" class="cards-grid"></div>
    </section>

    <!-- ABA 3: RELATÓRIOS RÁPIDOS -->
    <section id="tab-relatorios" class="panel">
      <div class="report-buttons">
        <button class="btn btn-active" data-rel="noite" onclick="carregarRelatorio('noite', this)">🌙 Como foi a noite (12h)</button>
        <button class="btn" data-rel="1h" onclick="carregarRelatorio('1h', this)">⏱️ Última 1 hora</button>
        <button class="btn" data-rel="aprovados" onclick="carregarRelatorio('aprovados', this)">🔥 Todos os Aprovados</button>
        <button class="btn" data-rel="quase" onclick="carregarRelatorio('quase', this)">👀 Quase bateram a meta</button>
        <button class="btn" data-rel="defeitos" onclick="carregarRelatorio('defeitos', this)">🚫 Defeitos / Pegadinhas</button>
      </div>
      <div id="rel-summary" class="report-summary">Carregando relatório...</div>
      <div id="rel-grid" class="cards-grid"></div>
    </section>

    <!-- ABA 3: CONTROLE DO ROBÔ -->
    <section id="tab-controle" class="panel">
      <div class="control-grid">
        <div class="control-box">
          <h3>🤖 Estado do Monitor</h3>
          <p id="ctrl-status-txt" style="font-size:14px; color:var(--muted); margin-top:0;">Verificando...</p>
          <div style="display:flex; gap:10px; flex-wrap:wrap;">
            <button id="btn-ligar" class="btn btn-green" onclick="ligarRobo()">▶ Ligar Robô</button>
            <button id="btn-parar" class="btn btn-red" onclick="pararRobo()">⏸ Pausar Robô</button>
            <button class="btn" onclick="carregarStats()">🔄 Atualizar Status</button>
          </div>
        </div>

        <div class="control-box">
          <h3>⚙️ Filtros Rápidos (config.py)</h3>
          <div class="form-row">
            <label for="cfg-preco">PRECO_MINIMO (R$):</label>
            <input id="cfg-preco" type="number" min="0" step="10" />
          </div>
          <div class="form-row">
            <label for="cfg-lucro">LUCRO_MINIMO (R$):</label>
            <input id="cfg-lucro" type="number" min="0" step="10" />
          </div>
          <button class="btn btn-primary" onclick="salvarConfig()">💾 Salvar e Aplicar</button>
        </div>
      </div>

      <div class="control-box">
        <h3>📜 Últimos Logs ao Vivo (atualiza a cada 5s)</h3>
        <div id="logs-box" class="logs-box">Sem logs ainda...</div>
      </div>
    </section>
  </main>

  <div id="toast" class="toast"></div>

  <script>
    let relatorioAtual = 'noite';

    function fmtBRL(v) {
      return Number(v || 0).toLocaleString('pt-BR', { style: 'currency', currency: 'BRL' });
    }

    function esc(str) {
      return String(str || '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;');
    }

    function mostrarToast(msg) {
      const el = document.getElementById('toast');
      el.textContent = msg;
      el.style.display = 'block';
      setTimeout(() => { el.style.display = 'none'; }, 3200);
    }

    function renderCards(lista, containerId, mostrarRank) {
      const container = document.getElementById(containerId);
      if (!lista || lista.length === 0) {
        container.innerHTML = '<div class="empty">Nenhum anúncio encontrado para esse filtro.</div>';
        return;
      }

      container.innerHTML = lista.map((ad, idx) => {
        const clsCard = ad.status === 'aprovado' ? 'aprovado' : (ad.tem_defeito_ou_risco ? 'risco' : '');
        const clsLucro = ad.lucro_estimado >= 0 ? 'lucro' : 'prejuizo';
        const sinal = ad.lucro_estimado >= 0 ? '+' : '';
        const badgePay = ad.aceita_olx_pay
          ? '<span class="tag tag-pay">✅ OLX Pay</span>'
          : '<span class="tag tag-nopay">Sem OLX Pay</span>';
        const badgeRisco = ad.tem_defeito_ou_risco
          ? '<span class="tag tag-risco">⚠️ Defeito/Pegadinha</span>'
          : '';
        const rankHtml = mostrarRank ? `<span class="rank-badge">#${idx + 1}</span>` : '';
        const itensHtml = (ad.itens_identificados || []).map(i => `<li>${esc(i)}</li>`).join('') || '<li>Sem itens detalhados</li>';
        const btnOcultar = ad.oculto
          ? `<button class="btn" onclick="alternarOculto('${esc(ad.ad_id)}', false)">👁️ Restaurar</button>`
          : `<button class="btn" onclick="alternarOculto('${esc(ad.ad_id)}', true)">✓ Já vi / Ocultar</button>`;
        const dataFmt = (ad.data_processamento || '').replace('T', ' ').slice(0, 16);

        return `
          <article class="ad-card ${clsCard}">
            <div class="ad-header">
              ${rankHtml}
              <h2 class="ad-title">${esc(ad.titulo)}</h2>
            </div>
            <div class="ad-meta">
              <span>📍 ${esc(ad.localizacao || 'Brasil')}</span>
              <span>🕒 ${esc(dataFmt)}</span>
              ${badgePay}
              ${badgeRisco}
            </div>
            <div class="metrics">
              <div class="metric-box">
                <div class="metric-label">Pedido</div>
                <div class="metric-val">${fmtBRL(ad.preco_anunciado)}</div>
              </div>
              <div class="metric-box">
                <div class="metric-label">Revenda</div>
                <div class="metric-val" style="color:var(--blue)">${fmtBRL(ad.valor_revenda_estimado)}</div>
              </div>
              <div class="metric-box ${clsLucro}">
                <div class="metric-label">Lucro Líq. (${ad.roi_pct}%)</div>
                <div class="metric-val">${sinal}${fmtBRL(ad.lucro_estimado)}</div>
              </div>
            </div>
            <div style="font-size:12px;color:var(--muted);margin:6px 0 10px 0;">Taxas: Garantia OLX ${fmtBRL(ad.custo_garantia_olx)} + ML (9%) ${fmtBRL(ad.custo_ml)} = <strong>-${fmtBRL(ad.total_taxas)}</strong></div>
            <ul class="itens-list">${itensHtml}</ul>
            <p class="resumo-txt">${esc(ad.resumo_analise)}</p>
            <div class="ad-actions">
              <a class="btn btn-primary" href="${esc(ad.url)}" target="_blank" rel="noopener">🔗 Abrir na OLX</a>
              ${btnOcultar}
            </div>
          </article>
        `;
      }).join('');
    }

    async function carregarStats() {
      const resp = await fetch('/api/stats');
      const data = await resp.json();

      document.getElementById('stat-total').textContent = `Banco: ${data.stats.total} anúncios (${data.stats.ocultos} ocultos)`;
      document.getElementById('stat-aprov').textContent = `Aprovados: ${data.stats.aprovado}`;
      document.getElementById('stat-params').textContent = `Mínimo: ${fmtBRL(data.config.preco_minimo)} | Meta: ${fmtBRL(data.config.lucro_minimo)}`;

      const pill = document.getElementById('robo-pill');
      const cicloTxt = data.robo.ciclo_atual ? ` • Ciclo #${data.robo.ciclo_atual}` : '';
      if (data.robo.rodando) {
        pill.className = 'pill on';
        pill.textContent = `● Robô Rodando (PID ${data.robo.pid})${cicloTxt}`;
        document.getElementById('ctrl-status-txt').textContent = `Monitor ativo em segundo plano (PID ${data.robo.pid})${cicloTxt}.`;
      } else {
        pill.className = 'pill off';
        pill.textContent = '● Robô Pausado';
        document.getElementById('ctrl-status-txt').textContent = 'Monitor pausado no momento. Clique em Ligar Robô para retomar.';
      }

      const inpPreco = document.getElementById('cfg-preco');
      const inpLucro = document.getElementById('cfg-lucro');
      if (document.activeElement !== inpPreco) inpPreco.value = data.config.preco_minimo;
      if (document.activeElement !== inpLucro) inpLucro.value = data.config.lucro_minimo;

      const logsBox = document.getElementById('logs-box');
      logsBox.textContent = (data.logs || []).join('\n') || 'Sem logs gravados ainda.';
      logsBox.scrollTop = logsBox.scrollHeight;
    }

    async function carregarTop10() {
      const qs = new URLSearchParams({
        periodo: document.getElementById('f-periodo').value,
        console: document.getElementById('f-console').value,
        olx_pay: document.getElementById('f-olxpay').checked ? '1' : '0',
        mostrar_ocultos: document.getElementById('f-ocultos').checked ? '1' : '0',
      });
      const resp = await fetch(`/api/top10?${qs.toString()}`);
      const lista = await resp.json();
      renderCards(lista, 'top10-grid', true);
    }

    async function carregarLimitadas() {
      const resp = await fetch('/api/limitadas');
      const data = await resp.json();
      document.getElementById('lim-summary').textContent = data.resumo;
      renderCards(data.itens, 'lim-grid', false);
    }

    async function carregarRelatorio(tipo, btnEl) {
      relatorioAtual = tipo;
      if (btnEl) {
        document.querySelectorAll('.report-buttons .btn').forEach(b => b.classList.remove('btn-active'));
        btnEl.classList.add('btn-active');
      }
      const resp = await fetch(`/api/relatorio?tipo=${encodeURIComponent(tipo)}`);
      const data = await resp.json();
      document.getElementById('rel-summary').textContent = data.resumo;
      renderCards(data.itens, 'rel-grid', false);
    }

    async function alternarOculto(adId, oculto) {
      await fetch('/api/ocultar', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ad_id: adId, oculto }),
      });
      mostrarToast(oculto ? 'Anúncio ocultado do Top 10.' : 'Anúncio restaurado.');
      carregarStats();
      carregarTop10();
      if (document.getElementById('tab-relatorios').classList.contains('active')) {
        carregarRelatorio(relatorioAtual);
      }
    }

    async function ligarRobo() {
      const btnLigar = document.getElementById('btn-ligar');
      const btnParar = document.getElementById('btn-parar');
      btnLigar.disabled = true;
      btnParar.disabled = true;
      btnLigar.textContent = '⏳ Ligando robô...';
      try {
        const resp = await fetch('/api/robo/start', { method: 'POST' });
        const data = await resp.json();
        mostrarToast(data.mensagem || 'Robô ligado.');
      } catch (err) {
        mostrarToast('Erro ao ligar robô: ' + err);
      } finally {
        btnLigar.disabled = false;
        btnParar.disabled = false;
        btnLigar.textContent = '▶ Ligar Robô';
        await carregarStats();
      }
    }

    async function pararRobo() {
      const btnLigar = document.getElementById('btn-ligar');
      const btnParar = document.getElementById('btn-parar');
      btnLigar.disabled = true;
      btnParar.disabled = true;
      btnParar.textContent = '⏳ Pausando robô...';
      try {
        const resp = await fetch('/api/robo/stop', { method: 'POST' });
        const data = await resp.json();
        mostrarToast(data.mensagem || 'Robô pausado.');
      } catch (err) {
        mostrarToast('Erro ao pausar robô: ' + err);
      } finally {
        btnLigar.disabled = false;
        btnParar.disabled = false;
        btnParar.textContent = '⏸ Pausar Robô';
        await carregarStats();
      }
    }

    async function salvarConfig() {
      const preco_minimo = Number(document.getElementById('cfg-preco').value);
      const lucro_minimo = Number(document.getElementById('cfg-lucro').value);
      const resp = await fetch('/api/config', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ preco_minimo, lucro_minimo }),
      });
      const data = await resp.json();
      mostrarToast(data.mensagem || 'Configuração salva.');
      carregarStats();
    }

    document.querySelectorAll('.tab-btn').forEach(btn => {
      btn.addEventListener('click', () => {
        document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
        document.querySelectorAll('.panel').forEach(p => p.classList.remove('active'));
        btn.classList.add('active');
        const tab = btn.getAttribute('data-tab');
        document.getElementById(`tab-${tab}`).classList.add('active');
        if (tab === 'limitadas') carregarLimitadas();
        if (tab === 'relatorios') carregarRelatorio(relatorioAtual);
        if (tab === 'top10') carregarTop10();
        if (tab === 'controle') carregarStats();
      });
    });

    ['f-periodo', 'f-console', 'f-olxpay', 'f-ocultos'].forEach(id => {
      document.getElementById(id).addEventListener('change', carregarTop10);
    });

    carregarStats();
    carregarTop10();
    setInterval(carregarStats, 5000);
  </script>
</body>
</html>
"""


class DashboardHandler(BaseHTTPRequestHandler):
    """Manipulador HTTP das rotas HTML e API JSON do painel local."""

    def log_message(self, format: str, *args: Any) -> None:
        return  # Mantém console limpo

    def _enviar_json(self, dados: Any, status: int = 200) -> None:
        corpo = json.dumps(dados, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(corpo)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(corpo)

    def _enviar_html(self, html_str: str) -> None:
        corpo = html_str.encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(corpo)))
        self.end_headers()
        self.wfile.write(corpo)

    def _ler_json_body(self) -> dict[str, Any]:
        tamanho = int(self.headers.get("Content-Length") or 0)
        if tamanho <= 0:
            return {}
        raw = self.rfile.read(tamanho).decode("utf-8")
        return json.loads(raw)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        rota = parsed.path
        params = parse_qs(parsed.query)

        try:
            if rota == "/":
                self._enviar_html(HTML_DASHBOARD)
            elif rota == "/api/stats":
                self._enviar_json(_consultar_stats())
            elif rota == "/api/top10":
                self._enviar_json(_consultar_top10(params))
            elif rota == "/api/limitadas":
                self._enviar_json(_consultar_limitadas())
            elif rota == "/api/relatorio":
                tipo = params.get("tipo", ["noite"])[0]
                self._enviar_json(_consultar_relatorio(tipo))
            else:
                self._enviar_json({"erro": "Rota não encontrada"}, status=404)
        except Exception as exc:
            self._enviar_json({"erro": str(exc)}, status=500)

    def do_POST(self) -> None:
        rota = urlparse(self.path).path
        try:
            if rota == "/api/ocultar":
                body = self._ler_json_body()
                ad_id = str(body.get("ad_id") or "").strip()
                if not ad_id:
                    self._enviar_json({"erro": "ad_id obrigatório"}, status=400)
                    return
                definir_oculto(ad_id, bool(body.get("oculto", True)))
                self._enviar_json({"ok": True})
            elif rota == "/api/robo/start":
                self._enviar_json(_iniciar_robo())
            elif rota == "/api/robo/stop":
                self._enviar_json(_parar_robo())
            elif rota == "/api/config":
                body = self._ler_json_body()
                preco = float(body.get("preco_minimo", 0))
                lucro = float(body.get("lucro_minimo", 0))
                if preco < 0 or lucro < 0:
                    self._enviar_json({"erro": "Valores devem ser >= 0."}, status=400)
                    return
                _atualizar_parametros_config(preco, lucro)
                estava_rodando = _status_robo()["rodando"]
                if estava_rodando:
                    _parar_robo()
                    _iniciar_robo()
                    msg = "Parâmetros salvos e robô reiniciado automaticamente."
                else:
                    msg = "Parâmetros salvos em config.py."
                self._enviar_json({"ok": True, "mensagem": msg})
            else:
                self._enviar_json({"erro": "Rota não encontrada"}, status=404)
        except Exception as exc:
            self._enviar_json({"erro": str(exc)}, status=500)


def main() -> None:
    parser = argparse.ArgumentParser(description="Painel Web Local do Monitor OLX + Gemini")
    parser.add_argument("--port", type=int, default=8000, help="Porta HTTP local (padrão: 8000)")
    parser.add_argument("--no-browser", action="store_true", help="Não abrir o navegador automaticamente")
    args = parser.parse_args()

    inicializar_banco()
    servidor = ThreadingHTTPServer(("127.0.0.1", args.port), DashboardHandler)
    url = f"http://127.0.0.1:{args.port}"
    print(f"Painel OLX rodando em {url} (Ctrl+C para encerrar)", flush=True)

    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        print("\nPainel encerrado.")
    finally:
        servidor.server_close()


if __name__ == "__main__":
    main()
