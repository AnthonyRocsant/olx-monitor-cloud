"""
Notificador de oportunidades em tempo real via Gmail (SMTP + Senha de App).

Envia um e-mail multipart (Texto Puro + HTML responsivo) destacando:
- Título, localização e status de OLX Pay / Envio
- Preço pedido, valor total de revenda calculado e lucro estimado
- Foto principal do anúncio (se disponível)
- Lista detalhada dos itens identificados pelo Gemini
- Resumo da análise e botão direto para abrir o anúncio na OLX
"""

from __future__ import annotations

import html
import logging
import os
import re
import smtplib
import ssl
from email.message import EmailMessage

import requests
from dotenv import load_dotenv

from analyzer import ResultadoAnaliseIA
from config import (
    BASE_DIR,
    SMTP_HOST,
    SMTP_PORT,
    TAXA_GARANTIA_OLX_FIXA,
    TAXA_GARANTIA_OLX_PCT,
    TAXA_MERCADO_LIVRE_PCT,
    eh_retirada_permitida,
)
from scraper import AnuncioOLX

logger = logging.getLogger("olx_monitor.notifier")


def formatar_moeda(valor: float) -> str:
    """Formata float em padrão monetário brasileiro (ex: R$ 1.250,00)."""
    return f"R$ {valor:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _ler_credenciais_atuais() -> tuple[str, str, list[str]]:
    """Recarrega o .env em tempo real (permite atualizar a Senha de App sem reiniciar o robô)."""
    load_dotenv(BASE_DIR / ".env", override=True)
    user = os.getenv("GMAIL_USER", "").strip()
    app_pass = os.getenv("GMAIL_APP_PASSWORD", "").strip()
    destinatarios = [
        e.strip() for e in os.getenv("GMAIL_TO", user).split(",") if e.strip()
    ]
    return user, app_pass, destinatarios


def credenciais_gmail_configuradas() -> bool:
    """Verifica se usuário, senha de app (16 letras) e destinatário estão prontos no .env."""
    user, app_pass, destinatarios = _ler_credenciais_atuais()
    if not user or "seu_email" in user:
        return False
    senha_limpa = app_pass.replace(" ", "")
    if not senha_limpa or "xxxx" in senha_limpa or len(senha_limpa) != 16:
        return False
    if not destinatarios:
        return False
    return True


def _descobrir_chat_id_telegram(bot_token: str) -> str:
    """Tenta descobrir automaticamente o chat_id da última mensagem (/start) enviada ao bot."""
    try:
        resp = requests.get(
            f"https://api.telegram.org/bot{bot_token}/getUpdates",
            timeout=10,
        )
        if resp.status_code != 200:
            return ""
        dados = resp.json()
        resultados = dados.get("result") or []
        for upd in reversed(resultados):
            msg = upd.get("message") or upd.get("edited_message") or {}
            chat = msg.get("chat") or {}
            cid = chat.get("id")
            if cid is not None:
                cid_str = str(cid).strip()
                # Persiste no .env para não precisar consultar getUpdates toda vez
                env_path = BASE_DIR / ".env"
                if env_path.exists():
                    txt = env_path.read_text(encoding="utf-8")
                    if "TELEGRAM_CHAT_ID=" in txt:
                        txt = re.sub(r"(?m)^TELEGRAM_CHAT_ID=\s*$", f"TELEGRAM_CHAT_ID={cid_str}", txt)
                        env_path.write_text(txt, encoding="utf-8")
                return cid_str
    except Exception:
        pass
    return ""


def _ler_credenciais_telegram() -> tuple[str, list[str]]:
    """Recarrega credenciais do Bot do Telegram do .env em tempo real."""
    load_dotenv(BASE_DIR / ".env", override=True)
    bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    destinatarios = [
        c.strip() for c in os.getenv("TELEGRAM_CHAT_ID", "").split(",") if c.strip()
    ]
    if bot_token and not destinatarios:
        auto_id = _descobrir_chat_id_telegram(bot_token)
        if auto_id:
            destinatarios = [auto_id]
    return bot_token, destinatarios


def credenciais_telegram_configuradas() -> bool:
    """Verifica se TELEGRAM_BOT_TOKEN (e TELEGRAM_CHAT_ID ou /start enviado) estão prontos."""
    bot_token, destinatarios = _ler_credenciais_telegram()
    return bool(bot_token and destinatarios)


def _montar_mensagem_telegram_html(anuncio: AnuncioOLX, analise: ResultadoAnaliseIA) -> str:
    sem_taxa_olx = (not anuncio.aceita_olx_pay) and eh_retirada_permitida(
        anuncio.localizacao, anuncio.url
    )
    custo_garantia_olx = (
        0.0
        if sem_taxa_olx
        else round(anuncio.preco * TAXA_GARANTIA_OLX_PCT + TAXA_GARANTIA_OLX_FIXA, 2)
    )
    custo_ml = round(analise.valor_revenda_estimado * TAXA_MERCADO_LIVRE_PCT, 2)
    total_taxas = round(custo_garantia_olx + custo_ml, 2)
    roi_pct = (analise.lucro_liquido_estimado / anuncio.preco * 100) if anuncio.preco > 0 else 0.0

    preco_fmt = formatar_moeda(anuncio.preco)
    revenda_fmt = formatar_moeda(analise.valor_revenda_estimado)
    lucro_fmt = formatar_moeda(analise.lucro_liquido_estimado)
    garantia_fmt = formatar_moeda(custo_garantia_olx)
    ml_fmt = formatar_moeda(custo_ml)
    taxas_fmt = formatar_moeda(total_taxas)

    itens_txt = "\n".join(
        f"• {html.escape(item)}" for item in analise.itens_identificados
    ) or "• Nenhum item detalhado"

    return (
        f"🔥 <b>OPORTUNIDADE OLX (+{html.escape(lucro_fmt)})</b>\n"
        f"<b>{html.escape(anuncio.titulo)}</b>\n"
        f"📍 {html.escape(anuncio.localizacao)}\n"
        f"🚚 {html.escape(anuncio.info_envio)}\n\n"
        f"💰 <b>Pedido:</b> {html.escape(preco_fmt)}  |  <b>Revenda:</b> {html.escape(revenda_fmt)}\n"
        f"📉 <b>Taxas:</b> OLX {html.escape(garantia_fmt)} + ML {html.escape(ml_fmt)} = -{html.escape(taxas_fmt)}\n"
        f"✅ <b>Lucro Líquido:</b> <b>+{html.escape(lucro_fmt)}</b> ({roi_pct:.0f}% ROI)\n\n"
        f"🎮 <b>Itens:</b>\n{itens_txt}\n\n"
        f"📝 <i>{html.escape(analise.resumo_analise)}</i>"
    )


def enviar_alerta_telegram(anuncio: AnuncioOLX, analise: ResultadoAnaliseIA) -> bool:
    """Envia alerta instantâneo via Bot Oficial do Telegram com foto e botão clicável."""
    bot_token, destinatarios = _ler_credenciais_telegram()
    if not bot_token:
        logger.error("TELEGRAM_BOT_TOKEN não configurado no .env.")
        return False
    if not destinatarios:
        logger.error(
            "TELEGRAM_CHAT_ID vazio e nenhuma mensagem /start encontrada no bot ainda. "
            "Abra seu bot no Telegram, toque em 'Iniciar' (/start) e tente novamente."
        )
        return False

    texto_html = _montar_mensagem_telegram_html(anuncio, analise)
    foto_principal = next(
        (u for u in (anuncio.fotos_urls or []) if isinstance(u, str) and u.startswith("http")),
        None,
    )
    teclado = {
        "inline_keyboard": [[{"text": "🔗 Abrir anúncio na OLX", "url": anuncio.url}]]
    }
    base_api = f"https://api.telegram.org/bot{bot_token}"

    enviados = 0
    for chat_id in destinatarios:
        try:
            enviado_foto = False
            if foto_principal and len(texto_html) <= 1020:
                resp_foto = requests.post(
                    f"{base_api}/sendPhoto",
                    json={
                        "chat_id": chat_id,
                        "photo": foto_principal,
                        "caption": texto_html,
                        "parse_mode": "HTML",
                        "reply_markup": teclado,
                    },
                    timeout=20,
                )
                if resp_foto.status_code == 200 and resp_foto.json().get("ok"):
                    enviado_foto = True
                    enviados += 1
                    continue

            if not enviado_foto:
                resp_txt = requests.post(
                    f"{base_api}/sendMessage",
                    json={
                        "chat_id": chat_id,
                        "text": f"{texto_html}\n\n🔗 {html.escape(anuncio.url)}",
                        "parse_mode": "HTML",
                        "reply_markup": teclado,
                    },
                    timeout=20,
                )
                if resp_txt.status_code == 200 and resp_txt.json().get("ok"):
                    enviados += 1
                else:
                    logger.error(
                        "Erro Telegram API para chat_id %s (HTTP %s): %s",
                        chat_id,
                        resp_txt.status_code,
                        resp_txt.text[:200],
                    )
        except Exception as exc:
            logger.error("Erro ao enviar alerta no Telegram para %s: %s", chat_id, exc)

    if enviados > 0:
        logger.info("✈️ Alerta enviado com sucesso via Telegram para chat_id: %s", ", ".join(destinatarios))
        return True
    return False


def _montar_badge_envio(anuncio: AnuncioOLX) -> tuple[str, str, str]:
    """Retorna (cor_fundo, cor_texto, rotulo) conforme status de OLX Pay / Envio."""
    info_lower = anuncio.info_envio.lower()
    if "somente retirada" in info_lower or "não envia" in info_lower:
        return ("#FEE2E2", "#991B1B", f"⚠️ {anuncio.info_envio}")
    if anuncio.aceita_olx_pay:
        return ("#DCFCE7", "#166534", f"✅ {anuncio.info_envio}")
    if "menciona envio" in info_lower:
        return ("#FEF9C3", "#854D0E", f"📦 {anuncio.info_envio}")
    return ("#F3F4F6", "#374151", f"ℹ️ {anuncio.info_envio}")


def _montar_corpo_html(anuncio: AnuncioOLX, analise: ResultadoAnaliseIA) -> str:
    titulo_esc = html.escape(anuncio.titulo)
    local_esc = html.escape(anuncio.localizacao)
    resumo_esc = html.escape(analise.resumo_analise)
    url_esc = html.escape(anuncio.url, quote=True)

    preco_fmt = formatar_moeda(anuncio.preco)
    revenda_fmt = formatar_moeda(analise.valor_revenda_estimado)
    lucro_fmt = formatar_moeda(analise.lucro_liquido_estimado)
    roi_pct = (analise.lucro_liquido_estimado / anuncio.preco * 100) if anuncio.preco > 0 else 0.0
    sem_taxa_olx = (not anuncio.aceita_olx_pay) and eh_retirada_permitida(anuncio.localizacao, anuncio.url)
    custo_garantia_olx = (
        0.0 if sem_taxa_olx else round(anuncio.preco * TAXA_GARANTIA_OLX_PCT + TAXA_GARANTIA_OLX_FIXA, 2)
    )
    custo_ml = round(analise.valor_revenda_estimado * TAXA_MERCADO_LIVRE_PCT, 2)
    total_taxas = round(custo_garantia_olx + custo_ml, 2)
    garantia_fmt = formatar_moeda(custo_garantia_olx)
    ml_fmt = formatar_moeda(custo_ml)
    taxas_fmt = formatar_moeda(total_taxas)

    bg_badge, txt_badge, texto_badge = _montar_badge_envio(anuncio)
    badge_esc = html.escape(texto_badge)

    itens_li = "\n".join(
        f'<li style="margin-bottom: 6px;">{html.escape(item)}</li>'
        for item in analise.itens_identificados
    ) or "<li>Nenhum item detalhado</li>"

    bloco_foto = ""
    if anuncio.fotos_urls:
        foto_principal = html.escape(anuncio.fotos_urls[0], quote=True)
        bloco_foto = f"""
        <div style="text-align: center; margin: 16px 0;">
            <a href="{url_esc}" target="_blank" style="text-decoration: none;">
                <img src="{foto_principal}" alt="Foto do anúncio"
                     style="max-width: 100%; max-height: 280px; border-radius: 8px; border: 1px solid #E5E7EB; object-fit: contain;" />
            </a>
        </div>
        """

    return f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="UTF-8" />
</head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Arial, sans-serif; background-color: #F4F5F7; margin: 0; padding: 16px; color: #111827;">
  <div style="max-width: 600px; margin: 0 auto; background-color: #FFFFFF; border-radius: 12px; overflow: hidden; box-shadow: 0 2px 8px rgba(0,0,0,0.08); border: 1px solid #E5E7EB;">
    
    <div style="background-color: #6E0AD6; color: #FFFFFF; padding: 18px 22px;">
      <div style="font-size: 12px; text-transform: uppercase; letter-spacing: 0.8px; opacity: 0.9;">
        Alerta de Oportunidade OLX • Revenda de Games
      </div>
      <h2 style="margin: 6px 0 0 0; font-size: 20px; line-height: 1.35;">
        {titulo_esc}
      </h2>
    </div>

    <div style="padding: 20px 22px;">
      <div style="margin-bottom: 12px; font-size: 14px; color: #4B5563;">
        📍 <strong>Localização:</strong> {local_esc}
      </div>

      <div style="display: inline-block; background-color: {bg_badge}; color: {txt_badge}; padding: 6px 12px; border-radius: 6px; font-size: 13px; font-weight: 600; margin-bottom: 16px;">
        {badge_esc}
      </div>

      {bloco_foto}

      <table width="100%" cellpadding="0" cellspacing="0" style="border-collapse: collapse; margin: 12px 0 18px 0;">
        <tr>
          <td width="33%" style="background-color: #F9FAFB; border: 1px solid #E5E7EB; border-radius: 8px; padding: 12px; text-align: center;">
            <div style="font-size: 12px; color: #6B7280;">Preço Pedido</div>
            <div style="font-size: 18px; font-weight: 700; color: #111827; margin-top: 4px;">{preco_fmt}</div>
          </td>
          <td width="2%"></td>
          <td width="32%" style="background-color: #F9FAFB; border: 1px solid #E5E7EB; border-radius: 8px; padding: 12px; text-align: center;">
            <div style="font-size: 12px; color: #6B7280;">Revenda Estimada</div>
            <div style="font-size: 18px; font-weight: 700; color: #1D4ED8; margin-top: 4px;">{revenda_fmt}</div>
          </td>
          <td width="2%"></td>
          <td width="31%" style="background-color: #ECFDF5; border: 1px solid #A7F3D0; border-radius: 8px; padding: 12px; text-align: center;">
            <div style="font-size: 12px; color: #065F46;">Lucro Estimado</div>
            <div style="font-size: 18px; font-weight: 800; color: #059669; margin-top: 4px;">+{lucro_fmt}</div>
            <div style="font-size: 11px; color: #047857;">({roi_pct:.0f}% ROI)</div>
          </td>
        </tr>
      </table>

      <div style="background-color: #FEF3C7; border: 1px solid #FDE68A; border-radius: 8px; padding: 10px 12px; margin: -8px 0 18px 0; font-size: 12px; color: #92400E;">
        <strong>Taxas já descontadas no lucro:</strong> Garantia OLX (6% + R$ 5,99): <strong>{garantia_fmt}</strong> • Comissão ML (9%): <strong>{ml_fmt}</strong> • Total: <strong>-{taxas_fmt}</strong>
      </div>

      <h3 style="font-size: 15px; margin: 18px 0 8px 0; color: #111827; border-bottom: 1px solid #E5E7EB; padding-bottom: 6px;">
        🎮 Itens Identificados pela IA
      </h3>
      <ul style="margin: 0 0 16px 0; padding-left: 20px; font-size: 14px; color: #374151; line-height: 1.5;">
        {itens_li}
      </ul>

      <h3 style="font-size: 15px; margin: 16px 0 8px 0; color: #111827; border-bottom: 1px solid #E5E7EB; padding-bottom: 6px;">
        🧠 Resumo da Análise (Gemini)
      </h3>
      <p style="margin: 0 0 22px 0; font-size: 14px; color: #374151; line-height: 1.55; background-color: #F9FAFB; padding: 12px; border-radius: 8px; border-left: 4px solid #6E0AD6;">
        {resumo_esc}
      </p>

      <div style="text-align: center; margin: 24px 0 12px 0;">
        <a href="{url_esc}" target="_blank"
           style="background-color: #16A34A; color: #FFFFFF; text-decoration: none; padding: 14px 28px; border-radius: 8px; font-size: 16px; font-weight: 700; display: inline-block;">
          👉 ABRIR ANÚNCIO NA OLX AGORA
        </a>
      </div>

      <div style="text-align: center; font-size: 12px; color: #6B7280; word-break: break-all; margin-top: 10px;">
        Link direto: <a href="{url_esc}" style="color: #6E0AD6;">{url_esc}</a>
      </div>
    </div>
  </div>
</body>
</html>"""


def _montar_corpo_texto(anuncio: AnuncioOLX, analise: ResultadoAnaliseIA) -> str:
    sem_taxa_olx = (not anuncio.aceita_olx_pay) and eh_retirada_permitida(anuncio.localizacao, anuncio.url)
    custo_garantia_olx = (
        0.0 if sem_taxa_olx else round(anuncio.preco * TAXA_GARANTIA_OLX_PCT + TAXA_GARANTIA_OLX_FIXA, 2)
    )
    custo_ml = round(analise.valor_revenda_estimado * TAXA_MERCADO_LIVRE_PCT, 2)
    total_taxas = round(custo_garantia_olx + custo_ml, 2)
    itens_txt = "\n".join(f"  * {item}" for item in analise.itens_identificados)
    return (
        f"OPORTUNIDADE APROVADA NA OLX!\n"
        f"{'=' * 50}\n"
        f"Título: {anuncio.titulo}\n"
        f"Localização: {anuncio.localizacao}\n"
        f"Envio / OLX Pay: {anuncio.info_envio}\n\n"
        f"Preço Pedido:     {formatar_moeda(anuncio.preco)}\n"
        f"Revenda Estimada: {formatar_moeda(analise.valor_revenda_estimado)}\n"
        f"Garantia OLX:     -{formatar_moeda(custo_garantia_olx)} (6% + R$ 5,99)\n"
        f"Comissão ML (9%): -{formatar_moeda(custo_ml)}\n"
        f"Total de Taxas:   -{formatar_moeda(total_taxas)}\n"
        f"Lucro Líquido:    +{formatar_moeda(analise.lucro_liquido_estimado)}\n\n"
        f"Itens Identificados:\n{itens_txt}\n\n"
        f"Resumo da IA:\n{analise.resumo_analise}\n\n"
        f"Link Direto: {anuncio.url}\n"
    )


def _disparar_smtp(msg: EmailMessage, gmail_user: str, gmail_app_password: str) -> None:
    """Envia a mensagem via Gmail SMTP tentando STARTTLS (587) e SSL (465)."""
    senha_limpa = gmail_app_password.replace(" ", "")
    if len(senha_limpa) != 16:
        logger.warning(
            "Atenção: GMAIL_APP_PASSWORD tem %d caracteres (o padrão de Senha de App do Google tem exatamente 16 letras). "
            "Se você colocou sua senha comum do Gmail, gere uma Senha de App em https://myaccount.google.com/apppasswords",
            len(senha_limpa),
        )

    contexto_ssl = ssl.create_default_context()
    portas = [SMTP_PORT] + ([465] if SMTP_PORT != 465 else [587])
    ultimo_erro: Exception | None = None

    for porta in portas:
        try:
            if porta == 465:
                with smtplib.SMTP_SSL(SMTP_HOST, 465, context=contexto_ssl, timeout=20) as servidor:
                    servidor.login(gmail_user, senha_limpa)
                    servidor.send_message(msg)
                    return
            else:
                with smtplib.SMTP(SMTP_HOST, porta, timeout=20) as servidor:
                    servidor.ehlo()
                    servidor.starttls(context=contexto_ssl)
                    servidor.ehlo()
                    servidor.login(gmail_user, senha_limpa)
                    servidor.send_message(msg)
                    return
        except Exception as exc:
            ultimo_erro = exc

    if ultimo_erro is not None:
        raise ultimo_erro


def enviar_alerta_gmail(anuncio: AnuncioOLX, analise: ResultadoAnaliseIA) -> bool:
    """Formata e envia o e-mail de alerta em tempo real para um anúncio aprovado."""
    gmail_user, gmail_app_password, gmail_to = _ler_credenciais_atuais()
    if not gmail_user or "seu_email" in gmail_user or not gmail_app_password or not gmail_to:
        logger.error(
            "Credenciais do Gmail não configuradas no .env! Alerta de '%s' não pôde ser enviado.",
            anuncio.titulo,
        )
        return False

    lucro_curto = formatar_moeda(analise.lucro_liquido_estimado)
    preco_curto = formatar_moeda(anuncio.preco)

    msg = EmailMessage()
    msg["Subject"] = f"🔥 [LUCRO +{lucro_curto}] {anuncio.titulo[:55]} (Por {preco_curto})"
    msg["From"] = f"Monitor OLX Games <{gmail_user}>"
    msg["To"] = ", ".join(gmail_to)

    msg.set_content(_montar_corpo_texto(anuncio, analise))
    msg.add_alternative(_montar_corpo_html(anuncio, analise), subtype="html")

    try:
        _disparar_smtp(msg, gmail_user, gmail_app_password)
        logger.info("📧 Alerta enviado com sucesso via Gmail para: %s", ", ".join(gmail_to))
        return True
    except smtplib.SMTPAuthenticationError as exc:
        logger.error(
            "Falha de autenticação no Gmail (verifique se gerou uma 'Senha de App' de 16 letras): %s",
            exc,
        )
        return False
    except Exception as exc:
        logger.error("Erro ao enviar e-mail de alerta para o anúncio %s: %s", anuncio.ad_id, exc)
        return False


def enviar_email_teste() -> bool:
    """Dispara um e-mail de teste simulado para validar a configuração do Gmail."""
    anuncio_exemplo = AnuncioOLX(
        ad_id="TESTE-0001",
        titulo="[TESTE] Nintendo Wii U 32GB Completo + Pro Controller + 5 Jogos Originais",
        preco=750.0,
        url="https://www.olx.com.br/games/consoles-de-video-game",
        localizacao="São Paulo - SP",
        aceita_olx_pay=True,
        info_envio="Garantia da OLX (OLX Pay / Entrega) detectada no anúncio",
    )
    analise_exemplo = ResultadoAnaliseIA(
        aprovado=True,
        tem_defeito_ou_risco=False,
        itens_identificados=[
            "Console Wii U 32GB completo c/ GamePad original (R$ 980)",
            "Wii U Pro Controller original (R$ 160)",
            "Mario Kart 8 + Super Mario 3D World + Zelda Wind Waker HD (R$ 330)",
            "2 jogos físicos comuns (R$ 90)",
        ],
        valor_revenda_estimado=1560.0,
        lucro_liquido_estimado=810.0,
        resumo_analise=(
            "E-mail de teste do seu Monitor OLX! Suas credenciais SMTP do Gmail estão "
            "funcionando perfeitamente e prontas para enviar alertas em tempo real."
        ),
    )
    return enviar_alerta_gmail(anuncio_exemplo, analise_exemplo)


def enviar_telegram_teste() -> bool:
    """Dispara uma mensagem de teste no Bot Oficial do Telegram para validar o .env."""
    anuncio_exemplo = AnuncioOLX(
        ad_id="TESTE-TG-0001",
        titulo="[TESTE] Nintendo Wii U 32GB Completo + Pro Controller + 5 Jogos Originais",
        preco=750.0,
        url="https://www.olx.com.br/games/consoles-de-video-game",
        localizacao="São Paulo - SP",
        aceita_olx_pay=True,
        info_envio="Garantia da OLX (OLX Pay / Entrega) detectada no anúncio",
    )
    analise_exemplo = ResultadoAnaliseIA(
        aprovado=True,
        tem_defeito_ou_risco=False,
        itens_identificados=[
            "Console Wii U 32GB completo c/ GamePad original (R$ 980)",
            "Wii U Pro Controller original (R$ 160)",
            "Mario Kart 8 + Super Mario 3D World + Zelda Wind Waker HD (R$ 330)",
            "2 jogos físicos comuns (R$ 90)",
        ],
        valor_revenda_estimado=1560.0,
        lucro_liquido_estimado=618.61,
        resumo_analise=(
            "Mensagem de teste do seu Monitor OLX! Seu Bot Oficial do Telegram "
            "está funcionando e pronto para enviar alertas instantâneos com notificação."
        ),
    )
    return enviar_alerta_telegram(anuncio_exemplo, analise_exemplo)
