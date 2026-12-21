"""
Gerenciamento do banco de dados SQLite (historico_anuncios.db).

Armazena todos os anúncios já avaliados para evitar reprocessamento na IA,
bloqueios desnecessários na OLX e envio de alertas duplicados por e-mail.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator, Literal

from config import DB_PATH

StatusAnuncio = Literal["aprovado", "reprovado", "erro"]


@contextmanager
def _conectar(db_path: Path = DB_PATH) -> Iterator[sqlite3.Connection]:
    """Abre conexão SQLite e garante fechamento imediato do arquivo no Windows."""
    conn = sqlite3.connect(db_path, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def normalizar_url(url: str) -> str:
    """Remove parâmetros de rastreamento da URL da OLX para comparação consistente."""
    if not url:
        return ""
    return url.split("?")[0].split("#")[0].rstrip("/").strip()


def inicializar_banco(db_path: Path = DB_PATH) -> None:
    """Cria a tabela e índices caso ainda não existam."""
    with _conectar(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS anuncios (
                ad_id TEXT PRIMARY KEY,
                url TEXT NOT NULL,
                titulo TEXT,
                localizacao TEXT,
                preco_anunciado REAL,
                valor_revenda_estimado REAL,
                lucro_estimado REAL,
                status TEXT NOT NULL,
                tem_defeito_ou_risco INTEGER DEFAULT 0,
                aceita_olx_pay INTEGER DEFAULT 0,
                itens_identificados TEXT,
                resumo_analise TEXT,
                data_processamento TEXT NOT NULL,
                oculto INTEGER DEFAULT 0,
                categoria TEXT DEFAULT 'nintendo',
                edicao_limitada INTEGER DEFAULT 0
            )
            """
        )
        # Migração segura para bancos já existentes (adiciona colunas se faltarem)
        colunas = {row["name"] for row in conn.execute("PRAGMA table_info(anuncios)").fetchall()}
        if "oculto" not in colunas:
            conn.execute("ALTER TABLE anuncios ADD COLUMN oculto INTEGER DEFAULT 0")
        if "categoria" not in colunas:
            conn.execute("ALTER TABLE anuncios ADD COLUMN categoria TEXT DEFAULT 'nintendo'")
        if "edicao_limitada" not in colunas:
            conn.execute("ALTER TABLE anuncios ADD COLUMN edicao_limitada INTEGER DEFAULT 0")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_anuncios_url ON anuncios (url)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_anuncios_status ON anuncios (status)"
        )
        conn.commit()


def definir_oculto(ad_id: str, oculto: bool = True, db_path: Path = DB_PATH) -> None:
    """Marca ou desmarca um anúncio como 'Já vi / Oculto' no painel web."""
    with _conectar(db_path) as conn:
        conn.execute(
            "UPDATE anuncios SET oculto = ? WHERE ad_id = ?",
            (1 if oculto else 0, str(ad_id)),
        )
        conn.commit()


def anuncio_ja_processado(
    ad_id: str,
    url: str = "",
    ignorar_erros_anteriores: bool = True,
    db_path: Path = DB_PATH,
) -> bool:
    """
    Verifica se o anúncio (por ID ou URL limpa) já consta no histórico.

    Se `ignorar_erros_anteriores=True`, permite tentar novamente anúncios cujo
    status anterior foi 'erro' (ex: queda temporária de rede). Por padrão (False),
    qualquer registro já processado é ignorado.
    """
    url_limpa = normalizar_url(url)
    with _conectar(db_path) as conn:
        if ignorar_erros_anteriores:
            cursor = conn.execute(
                """
                SELECT 1 FROM anuncios
                WHERE (ad_id = ? OR (url != '' AND url = ?))
                  AND status IN ('aprovado', 'reprovado')
                LIMIT 1
                """,
                (str(ad_id), url_limpa),
            )
        else:
            cursor = conn.execute(
                """
                SELECT 1 FROM anuncios
                WHERE ad_id = ? OR (url != '' AND url = ?)
                LIMIT 1
                """,
                (str(ad_id), url_limpa),
            )
        return cursor.fetchone() is not None


def salvar_anuncio(
    ad_id: str,
    url: str,
    titulo: str,
    preco_anunciado: float,
    status: StatusAnuncio,
    valor_revenda_estimado: float = 0.0,
    lucro_estimado: float = 0.0,
    tem_defeito_ou_risco: bool = False,
    aceita_olx_pay: bool = False,
    itens_identificados: list[str] | None = None,
    resumo_analise: str = "",
    localizacao: str = "",
    categoria: str = "nintendo",
    edicao_limitada: bool = False,
    db_path: Path = DB_PATH,
) -> None:
    """Insere ou atualiza o resultado da análise de um anúncio no SQLite."""
    url_limpa = normalizar_url(url)
    itens_json = json.dumps(itens_identificados or [], ensure_ascii=False)
    agora = datetime.now().isoformat(timespec="seconds")

    with _conectar(db_path) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO anuncios (
                ad_id,
                url,
                titulo,
                localizacao,
                preco_anunciado,
                valor_revenda_estimado,
                lucro_estimado,
                status,
                tem_defeito_ou_risco,
                aceita_olx_pay,
                itens_identificados,
                resumo_analise,
                data_processamento,
                categoria,
                edicao_limitada
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(ad_id),
                url_limpa,
                titulo,
                localizacao,
                float(preco_anunciado),
                float(valor_revenda_estimado),
                float(lucro_estimado),
                status,
                int(bool(tem_defeito_ou_risco)),
                int(bool(aceita_olx_pay)),
                itens_json,
                resumo_analise,
                agora,
                categoria,
                int(bool(edicao_limitada)),
            ),
        )
        conn.commit()


def obter_estatisticas(db_path: Path = DB_PATH) -> dict[str, int]:
    """Retorna contagens totais do banco por status para exibição nos logs."""
    stats = {"total": 0, "aprovado": 0, "reprovado": 0, "erro": 0}
    with _conectar(db_path) as conn:
        cursor = conn.execute(
            "SELECT status, COUNT(*) as qtd FROM anuncios GROUP BY status"
        )
        for row in cursor.fetchall():
            st = row["status"]
            qtd = int(row["qtd"])
            stats["total"] += qtd
            if st in stats:
                stats[st] = qtd
    return stats
