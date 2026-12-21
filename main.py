"""
Orquestrador principal do Monitor de Oportunidades OLX + Gemini.

Modos de uso:
  python main.py               -> Monitoramento contínuo em tempo real (padrão)
  python main.py --once        -> Executa apenas 1 ciclo completo de varredura e encerra
  python main.py --warmup      -> Cadastra os anúncios atuais no banco sem gastar chamadas da IA
  python main.py --test-email  -> Envia um e-mail de teste para validar sua Senha de App do Gmail
"""

from __future__ import annotations

import argparse
import atexit
import logging
import os
import random
import sys
import time
from logging.handlers import RotatingFileHandler

from analyzer import GeminiAnalyzer
from config import (
    ANALISAR_FOTOS_IA,
    BASE_DIR,
    ENVIAR_ALERTA_EMAIL,
    EXIGIR_OLX_PAY_PARA_ALERTA,
    GEMINI_MODEL,
    HEADLESS,
    INTERVALO_SEGUNDOS,
    LUCRO_MINIMO,
    MAX_ANUNCIOS_POR_BUSCA,
    OLX_SEARCH_URLS,
    PAUSA_ENTRE_ANALISES_IA,
    PRECO_MINIMO,
    VARIACAO_SEGUNDOS,
    eh_retirada_permitida,
)
from database import (
    anuncio_ja_processado,
    inicializar_banco,
    obter_estatisticas,
    salvar_anuncio,
)
from notifier import (
    credenciais_gmail_configuradas,
    credenciais_telegram_configuradas,
    enviar_alerta_gmail,
    enviar_alerta_telegram,
    enviar_email_teste,
    enviar_telegram_teste,
    formatar_moeda,
)
from scraper import coletar_anuncios_ineditos


def configurar_logs() -> logging.Logger:
    """Configura logs limpos com data/hora e suporte UTF-8 no terminal Windows."""
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    log_file = BASE_DIR / "monitor.log"
    file_handler = RotatingFileHandler(
        log_file, maxBytes=1_000_000, backupCount=2, encoding="utf-8"
    )
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-7s | %(message)s",
        datefmt="%d/%m/%Y %H:%M:%S",
        handlers=[logging.StreamHandler(sys.stdout), file_handler],
    )
    # Silencia logs verbosos internos das bibliotecas HTTP/SDK
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("google_genai").setLevel(logging.WARNING)
    return logging.getLogger("olx_monitor")


def executar_ciclo(
    analyzer: GeminiAnalyzer | None,
    modo_warmup: bool,
    logger: logging.Logger,
) -> tuple[int, int]:
    """
    Executa uma rodada completa de varredura nas URLs configuradas.
    Retorna (qtd_novos_analisados, qtd_aprovados).
    """
    anuncios_ineditos = coletar_anuncios_ineditos(
        urls_busca=OLX_SEARCH_URLS,
        ja_processado_fn=anuncio_ja_processado,
        apenas_listagem=modo_warmup,
    )

    if not anuncios_ineditos:
        logger.info("Nenhum anúncio novo encontrado neste ciclo.")
        return (0, 0)

    if modo_warmup:
        for ad in anuncios_ineditos:
            salvar_anuncio(
                ad_id=ad.ad_id,
                url=ad.url,
                titulo=ad.titulo,
                preco_anunciado=ad.preco,
                status="reprovado",
                aceita_olx_pay=ad.aceita_olx_pay,
                resumo_analise="Registrado em modo warm-up inicial (sem análise de IA).",
                localizacao=ad.localizacao,
                categoria=ad.categoria,
                edicao_limitada=False,
            )
        logger.info(
            "Aquecimento concluído: %d anúncios atuais gravados no histórico SQLite.",
            len(anuncios_ineditos),
        )
        return (len(anuncios_ineditos), 0)

    assert analyzer is not None
    logger.info(
        "Iniciando avaliação no Gemini (%s) para %d anúncio(s) inédito(s)...",
        GEMINI_MODEL,
        len(anuncios_ineditos),
    )

    aprovados_ciclo = 0
    for idx, ad in enumerate(anuncios_ineditos, start=1):
        try:
            analise = analyzer.analisar_anuncio(ad)
            status_db = "aprovado" if analise.aprovado else "reprovado"

            salvar_anuncio(
                ad_id=ad.ad_id,
                url=ad.url,
                titulo=ad.titulo,
                preco_anunciado=ad.preco,
                status=status_db,
                valor_revenda_estimado=analise.valor_revenda_estimado,
                lucro_estimado=analise.lucro_liquido_estimado,
                tem_defeito_ou_risco=analise.tem_defeito_ou_risco,
                aceita_olx_pay=ad.aceita_olx_pay,
                itens_identificados=analise.itens_identificados,
                resumo_analise=analise.resumo_analise,
                localizacao=ad.localizacao,
                categoria=ad.categoria,
                edicao_limitada=False,
            )

            if analise.aprovado:
                aprovados_ciclo += 1
                logger.info(
                    "✅ [APROVADO %d/%d] %s | Pedido: %s -> Revenda: %s (Lucro: +%s) | %s",
                    idx,
                    len(anuncios_ineditos),
                    ad.titulo[:55],
                    formatar_moeda(ad.preco),
                    formatar_moeda(analise.valor_revenda_estimado),
                    formatar_moeda(analise.lucro_liquido_estimado),
                    ad.url,
                )
                if (
                    EXIGIR_OLX_PAY_PARA_ALERTA
                    and not ad.aceita_olx_pay
                    and not eh_retirada_permitida(ad.localizacao, ad.url)
                ):
                    logger.info(
                        "   🚚 Sem OLX Pay/Entrega habilitado — alerta ignorado (salvo no painel)."
                    )
                else:
                    if ENVIAR_ALERTA_EMAIL:
                        enviar_alerta_gmail(ad, analise)
                    if credenciais_telegram_configuradas():
                        enviar_alerta_telegram(ad, analise)
            else:
                motivo_curto = (
                    "Defeito/Risco/Pegadinha"
                    if analise.tem_defeito_ou_risco
                    else f"Lucro insuficiente ({formatar_moeda(analise.lucro_liquido_estimado)})"
                )
                logger.info(
                    "❌ [REPROVADO %d/%d] %s | Pedido: %s -> Revenda: %s | %s",
                    idx,
                    len(anuncios_ineditos),
                    ad.titulo[:50],
                    formatar_moeda(ad.preco),
                    formatar_moeda(analise.valor_revenda_estimado),
                    motivo_curto,
                )

        except Exception as exc:
            logger.error(
                "⚠️ Erro ao processar anúncio %s (%s): %s",
                ad.ad_id,
                ad.titulo[:45],
                exc,
            )
            try:
                salvar_anuncio(
                    ad_id=ad.ad_id,
                    url=ad.url,
                    titulo=ad.titulo,
                    preco_anunciado=ad.preco,
                    status="erro",
                    aceita_olx_pay=ad.aceita_olx_pay,
                    resumo_analise=str(exc)[:500],
                    localizacao=ad.localizacao,
                    categoria=ad.categoria,
                )
            except Exception as db_exc:
                logger.error("Erro adicional ao registrar falha no SQLite: %s", db_exc)

        # Pausa preventiva entre chamadas da IA para respeitar o Rate Limit (RPM)
        if idx < len(anuncios_ineditos):
            time.sleep(PAUSA_ENTRE_ANALISES_IA)

    return (len(anuncios_ineditos), aprovados_ciclo)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Monitor de Oportunidades OLX com Google Gemini e Alertas via Gmail"
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Executa apenas 1 varredura completa e encerra.",
    )
    parser.add_argument(
        "--max-minutes",
        type=float,
        default=0.0,
        help="Se > 0, executa ciclos contínuos por até N minutos e encerra de forma limpa (ideal para nuvem).",
    )
    parser.add_argument(
        "--warmup",
        action="store_true",
        help="Apenas cadastra os anúncios atuais no SQLite sem chamar a API do Gemini.",
    )
    parser.add_argument(
        "--test-email",
        action="store_true",
        help="Dispara um e-mail de teste para validar as credenciais do Gmail no .env.",
    )
    parser.add_argument(
        "--test-telegram",
        action="store_true",
        help="Dispara uma mensagem de teste no Bot Oficial do Telegram.",
    )
    return parser.parse_args()


def main() -> None:
    logger = configurar_logs()
    args = parse_args()

    inicializar_banco()

    if args.test_email:
        logger.info("Disparando e-mail de teste via Gmail SMTP...")
        sucesso = enviar_email_teste()
        sys.exit(0 if sucesso else 1)

    if args.test_telegram:
        logger.info("Disparando mensagem de teste no Bot Oficial do Telegram...")
        sucesso = enviar_telegram_teste()
        sys.exit(0 if sucesso else 1)

    if args.warmup:
        logger.info("Executando modo WARM-UP (populando banco sem consumir tokens do Gemini)...")
        executar_ciclo(analyzer=None, modo_warmup=True, logger=logger)
        return

    pid_file = BASE_DIR / "monitor.pid"
    if not args.once:
        try:
            pid_file.write_text(str(os.getpid()), encoding="utf-8")
        except Exception:
            pass

        def _limpar_pid() -> None:
            try:
                if pid_file.exists() and pid_file.read_text(encoding="utf-8").strip() == str(os.getpid()):
                    pid_file.unlink()
            except Exception:
                pass

        atexit.register(_limpar_pid)

    try:
        analyzer = GeminiAnalyzer()
    except ValueError as exc:
        logger.error(str(exc))
        sys.exit(1)

    if ENVIAR_ALERTA_EMAIL and not credenciais_gmail_configuradas():
        logger.warning(
            "Atenção: GMAIL_USER / GMAIL_APP_PASSWORD ainda não estão preenchidos no .env. "
            "Os anúncios serão avaliados e salvos no SQLite, mas o envio de e-mail falhará até configurar."
        )

    stats_iniciais = obter_estatisticas()
    logger.info("=" * 72)
    logger.info("🚀 MONITOR OLX + GEMINI INICIADO")
    logger.info(
        "Configuração: Preço Mínimo = %s | Lucro Mínimo = %s | Modelo = %s | Fotos IA = %s | Email = %s | Telegram = %s",
        formatar_moeda(PRECO_MINIMO),
        formatar_moeda(LUCRO_MINIMO),
        GEMINI_MODEL,
        "ON" if ANALISAR_FOTOS_IA else "OFF",
        "ON" if ENVIAR_ALERTA_EMAIL else "OFF",
        "ON" if credenciais_telegram_configuradas() else "OFF",
    )
    logger.info(
        "Buscas ativas: %d URLs (top %d recentes/URL) | Histórico SQLite: %d anúncios (%d aprovados)",
        len(OLX_SEARCH_URLS),
        MAX_ANUNCIOS_POR_BUSCA,
        stats_iniciais["total"],
        stats_iniciais["aprovado"],
    )
    logger.info("=" * 72)

    ciclo_num = 1
    inicio_execucao = time.monotonic()
    limite_segundos = (args.max_minutes * 60.0) if args.max_minutes and args.max_minutes > 0 else 0.0
    try:
        while True:
            logger.info("--- Iniciando Ciclo #%d ---", ciclo_num)
            try:
                analisados, aprovados = executar_ciclo(
                    analyzer=analyzer,
                    modo_warmup=False,
                    logger=logger,
                )
                logger.info(
                    "--- Fim do Ciclo #%d | Novos analisados: %d | Oportunidades aprovadas: %d ---",
                    ciclo_num,
                    analisados,
                    aprovados,
                )
            except Exception as exc:
                logger.error("Erro inesperado durante o Ciclo #%d (o monitor continuará): %s", ciclo_num, exc)

            if args.once:
                break

            espera = max(30, INTERVALO_SEGUNDOS + random.randint(-VARIACAO_SEGUNDOS, VARIACAO_SEGUNDOS))
            if limite_segundos > 0:
                decorrido = time.monotonic() - inicio_execucao
                if decorrido + espera >= limite_segundos:
                    logger.info(
                        "⏱️ Janela de %.0f minutos concluída (%.1f min decorridos). Encerrando de forma limpa para salvar cache.",
                        args.max_minutes,
                        decorrido / 60.0,
                    )
                    break

            logger.info("Aguardando %d segundos até a próxima varredura (Ctrl+C para encerrar)...", espera)
            time.sleep(espera)
            ciclo_num += 1

    except KeyboardInterrupt:
        stats_finais = obter_estatisticas()
        logger.info(
            "\n🛑 Monitor encerrado pelo usuário. Histórico acumulado: %d processados | %d aprovados.",
            stats_finais["total"],
            stats_finais["aprovado"],
        )


if __name__ == "__main__":
    main()
