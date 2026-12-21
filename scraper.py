"""
Scraper da OLX Brasil usando Playwright.

Destaques de arquitetura e anti-bloqueio:
1. Extração híbrida resiliente: prioriza o JSON interno do Next.js (__NEXT_DATA__ / initial-data)
   e possui fallback direto via seletores DOM caso a OLX altere a hidratação.
2. Filtragem ANTES do clique: consulta o SQLite e valida preço numérico > 0 na listagem;
   só abre a página interna de anúncios realmente inéditos.
3. Coleta completa: extrai título, preço, localização, descrição completa, ficha de detalhes,
   indicador de OLX Pay / Entrega e fotos principais para visão computacional no Gemini.
"""

from __future__ import annotations

import json
import logging
import random
import re
import socket
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import requests
from playwright.sync_api import Browser, BrowserContext, Page, TimeoutError as PlaywrightTimeoutError, sync_playwright

from config import (
    ANALISAR_FOTOS_IA,
    HEADLESS,
    MAX_ANUNCIOS_POR_BUSCA,
    MAX_DETALHES_POR_CICLO,
    MAX_FOTOS_POR_ANUNCIO,
    PRECO_MINIMO,
    TIMEOUT_PAGINA_MS,
)
from database import normalizar_url

logger = logging.getLogger("olx_monitor.scraper")

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36 Edg/133.0.0.0",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36",
]

STEALTH_INIT_SCRIPT = """
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
Object.defineProperty(navigator, 'languages', { get: () => ['pt-BR', 'pt', 'en-US', 'en'] });
Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
window.chrome = { runtime: {} };
"""


@dataclass
class AnuncioOLX:
    ad_id: str
    titulo: str
    preco: float
    url: str
    localizacao: str = "Brasil"
    descricao: str = ""
    detalhes: dict[str, str] = field(default_factory=dict)
    aceita_olx_pay: bool = False
    info_envio: str = "Não informado"
    fotos_urls: list[str] = field(default_factory=list)
    fotos_bytes: list[tuple[bytes, str]] = field(default_factory=list, repr=False)
    categoria: str = "nintendo"


def converter_preco_brl(texto_preco: Any) -> float | None:
    """
    Converte textos de preço da OLX (ex: 'R$ 1.250', 'R$ 850,90', 1200) em float.
    Retorna None se o anúncio não tiver preço numérico válido ou for gratuito/zero.
    """
    if texto_preco is None:
        return None
    if isinstance(texto_preco, (int, float)):
        valor = float(texto_preco)
        return valor if valor > 0 else None

    texto = str(texto_preco).strip()
    if not texto or "R$" not in texto and not re.search(r"\d", texto):
        return None

    # Mantém apenas dígitos, pontos e vírgulas
    limpo = re.sub(r"[^\d.,]", "", texto)
    if not limpo:
        return None

    if "," in limpo:
        # Formato brasileiro com centavos: 1.250,50 -> 1250.50
        limpo = limpo.replace(".", "").replace(",", ".")
    else:
        # Formato inteiro com milhar: 1.250 -> 1250
        limpo = limpo.replace(".", "")

    try:
        valor = float(limpo)
        return valor if valor > 0 else None
    except ValueError:
        return None


def garantir_ordenacao_mais_recentes(
    url: str,
    preco_min: float = PRECO_MINIMO,
    preco_max: float | None = None,
) -> str:
    """Garante sf=1 ('Mais recentes') e aplica ps/pe conforme o perfil da busca."""
    partes = urlparse(url.strip())
    params = dict(parse_qsl(partes.query, keep_blank_values=True))
    if params.get("sf") != "1":
        params["sf"] = "1"
    if preco_min > 0:
        params["ps"] = str(int(preco_min))
    if preco_max is not None and preco_max > 0 and "pe" not in params:
        params["pe"] = str(int(preco_max))
    nova_query = urlencode(params)
    return urlunparse(partes._replace(query=nova_query))


def extrair_id_da_url(url: str) -> str:
    """Extrai o ID numérico final típico dos links da OLX (ex: ...-1357924680)."""
    url_limpa = normalizar_url(url)
    match = re.search(r"-(\d{7,15})$", url_limpa)
    if match:
        return match.group(1)
    # Fallback: usa o último segmento da URL
    return url_limpa.rsplit("/", 1)[-1] or url_limpa


def _buscar_chave_recursiva(dados: Any, nome_chave: str, profundidade_max: int = 6) -> Any:
    """Busca recursivamente uma chave dentro de dicionários aninhados do Next.js."""
    if profundidade_max < 0 or not isinstance(dados, (dict, list)):
        return None
    if isinstance(dados, dict):
        if nome_chave in dados and dados[nome_chave] is not None:
            return dados[nome_chave]
        for valor in dados.values():
            achado = _buscar_chave_recursiva(valor, nome_chave, profundidade_max - 1)
            if achado is not None:
                return achado
    elif isinstance(dados, list):
        for item in dados:
            achado = _buscar_chave_recursiva(item, nome_chave, profundidade_max - 1)
            if achado is not None:
                return achado
    return None


def _extrair_json_hidratacao(page: Page) -> dict[str, Any] | None:
    """Tenta ler #__NEXT_DATA__ ou #initial-data da página atual."""
    try:
        loc_next = page.locator("script#__NEXT_DATA__")
        if loc_next.count() > 0:
            conteudo = loc_next.first.inner_text(timeout=3000)
            if conteudo:
                return json.loads(conteudo)
    except Exception:
        pass

    try:
        loc_init = page.locator("#initial-data")
        if loc_init.count() > 0:
            raw_json = loc_init.first.get_attribute("data-json", timeout=3000)
            if raw_json:
                return json.loads(raw_json)
    except Exception:
        pass

    return None


def _extrair_listagem_de_json(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Extrai os cards básicos de anúncios a partir do JSON da página de busca."""
    resultados: list[dict[str, Any]] = []
    ads = _buscar_chave_recursiva(payload, "ads")
    if not isinstance(ads, list):
        return resultados

    for ad in ads:
        if not isinstance(ad, dict):
            continue

        # Ignora slots publicitários que não são anúncios reais da OLX
        url = str(ad.get("url") or ad.get("friendlyUrl") or "").strip()
        if not url or "olx.com.br" not in url:
            continue

        ad_id = str(ad.get("listId") or ad.get("id") or extrair_id_da_url(url)).strip()
        titulo = str(ad.get("subject") or ad.get("title") or "").strip()
        preco = converter_preco_brl(ad.get("price") or ad.get("priceValue"))

        if not ad_id or not titulo or preco is None:
            continue

        localizacao = str(ad.get("location") or "").strip()
        if not localizacao:
            mun = ad.get("municipality") or ""
            uf = ad.get("uf") or ad.get("state") or ""
            localizacao = f"{mun} - {uf}".strip(" -") or "Brasil"

        olx_pay_obj = ad.get("olxPay") or {}
        olx_deliv_obj = ad.get("olxDelivery") or {}
        aceita_pay = bool(
            (isinstance(olx_pay_obj, dict) and olx_pay_obj.get("enabled"))
            or (isinstance(olx_deliv_obj, dict) and olx_deliv_obj.get("enabled"))
            or ad.get("olxPayEnabled")
        )

        fotos: list[str] = []
        imagens_raw = ad.get("images") or []
        if isinstance(imagens_raw, list):
            for img in imagens_raw[:MAX_FOTOS_POR_ANUNCIO]:
                if isinstance(img, dict):
                    img_url = img.get("original") or img.get("originalWebP") or img.get("url")
                    if img_url:
                        fotos.append(str(img_url))
                elif isinstance(img, str):
                    fotos.append(img)

        resultados.append(
            {
                "ad_id": ad_id,
                "titulo": titulo,
                "preco": preco,
                "url": normalizar_url(url),
                "localizacao": localizacao,
                "aceita_olx_pay": aceita_pay,
                "fotos_urls": fotos,
            }
        )

    return resultados


def _extrair_listagem_do_dom(page: Page) -> list[dict[str, Any]]:
    """Extrai os cards modernos da OLX (section.olx-adcard) já hidratados na página."""
    resultados: list[dict[str, Any]] = []
    vistos: set[str] = set()

    # Rola suavemente a página para forçar o lazy-load dos preços nos primeiros ~18 cards
    try:
        for passo_y in (750, 1100, 1100):
            page.mouse.wheel(0, passo_y)
            page.wait_for_timeout(350)
    except Exception:
        pass

    cards_raw = page.evaluate(
        """() => {
            const seletores = 'section.olx-adcard, section:has(a[data-testid="adcard-link"]), div[data-ds-component="DS-AdCard"]';
            const sections = [...document.querySelectorAll(seletores)];
            return sections.map(sec => {
                const link = sec.querySelector('a[data-testid="adcard-link"]') || sec.querySelector('a[href*="olx.com.br/"]');
                const href = link ? link.href : '';
                const titulo = (link && link.title) || sec.querySelector('h2')?.innerText || link?.innerText || '';
                const precoEl = sec.querySelector('h3.olx-adcard__price, [class*="adcard__price"]');
                const precoTxt = precoEl ? precoEl.innerText : '';
                const locEl = sec.querySelector('.olx-adcard__location, [class*="adcard__location"]');
                const locTxt = locEl ? locEl.innerText.split('\\n')[0].trim() : 'Brasil';
                const imgEl = sec.querySelector('img');
                const imgSrc = imgEl ? (imgEl.src || imgEl.getAttribute('data-src') || '') : '';
                const textoGeral = sec.innerText || '';
                return { href, titulo, precoTxt, locTxt, imgSrc, textoGeral };
            });
        }"""
    )

    if not isinstance(cards_raw, list):
        return resultados

    for card in cards_raw:
        try:
            url = normalizar_url(str(card.get("href") or ""))
            if not url or "olx.com.br" not in url or url in vistos:
                continue

            ad_id = extrair_id_da_url(url)
            titulo = str(card.get("titulo") or "").strip()
            preco_str = str(card.get("precoTxt") or "").strip()
            texto_card = str(card.get("textoGeral") or "")

            preco = converter_preco_brl(preco_str)
            if preco is None:
                match_preco = re.search(r"R\$\s*[\d.]+(?:,\d{2})?", texto_card)
                preco = converter_preco_brl(match_preco.group(0)) if match_preco else None

            if not titulo or preco is None:
                continue

            aceita_pay = any(
                termo in texto_card.lower()
                for termo in ("garantia da olx", "olx pay", "entrega fácil", "compra segura", "frete grátis", "sem juros")
            )

            fotos = [card["imgSrc"]] if card.get("imgSrc") else []
            vistos.add(url)
            resultados.append(
                {
                    "ad_id": ad_id,
                    "titulo": titulo,
                    "preco": preco,
                    "url": url,
                    "localizacao": str(card.get("locTxt") or "Brasil").strip() or "Brasil",
                    "aceita_olx_pay": aceita_pay,
                    "fotos_urls": fotos,
                }
            )
        except Exception:
            continue

    return resultados


def _selecionar_urls_fotos(urls: list[str], limite: int) -> list[str]:
    """
    Seleciona até `limite` fotos sem duplicatas; quando há mais fotos que o limite,
    mantém as primeiras `limite - 1` e garante sempre a ÚLTIMA foto (onde costumam estar os jogos/extras).
    """
    unicas: list[str] = []
    for u in urls:
        u_str = str(u or "").strip()
        if u_str and u_str not in unicas:
            unicas.append(u_str)

    if limite <= 0 or len(unicas) <= limite:
        return unicas
    if limite == 1:
        return [unicas[0]]

    selecionadas = unicas[: limite - 1]
    ultima = unicas[-1]
    if ultima not in selecionadas:
        selecionadas.append(ultima)
    return selecionadas


def _preencher_detalhes_anuncio(page: Page, anuncio: AnuncioOLX) -> AnuncioOLX:
    """Acessa a página interna de um anúncio inédito e extrai descrição, ficha, fotos e OLX Pay."""
    resp = page.goto(anuncio.url, wait_until="domcontentloaded", timeout=TIMEOUT_PAGINA_MS)
    if resp is not None and resp.status in (403, 429):
        raise RuntimeError(f"Bloqueio HTTP {resp.status} ao abrir anúncio {anuncio.ad_id}")

    # Aguarda explicitamente a hidratação dos blocos principais da página do anúncio
    try:
        page.wait_for_selector(
            "#initial-data, script#__NEXT_DATA__, .advc-ad-description",
            state="attached",
            timeout=10_000,
        )
    except Exception:
        page.wait_for_timeout(1500)
    page.wait_for_timeout(random.randint(600, 1200))

    total_fotos_disponiveis = len(anuncio.fotos_urls)
    payload = _extrair_json_hidratacao(page)
    if payload:
        ad_node = _buscar_chave_recursiva(payload, "ad")
        if isinstance(ad_node, dict):
            # Confirma preço real atual do anúncio (evita preço antigo riscado)
            preco_atual = converter_preco_brl(ad_node.get("priceValue") or ad_node.get("price"))
            if preco_atual is not None:
                anuncio.preco = preco_atual

            # Descrição completa
            body = ad_node.get("body") or ad_node.get("description") or ""
            if body:
                anuncio.descricao = re.sub(r"<br\s*/?>", "\n", str(body), flags=re.IGNORECASE).strip()

            # Localização refinada
            loc_dict = ad_node.get("location")
            if isinstance(loc_dict, dict):
                mun = loc_dict.get("municipality") or ""
                uf = loc_dict.get("uf") or ""
                bairro = loc_dict.get("neighbourhood") or ""
                partes = [p for p in (bairro, mun, uf) if p]
                if partes:
                    anuncio.localizacao = " - ".join(partes)

            # Propriedades / Ficha técnica
            props = ad_node.get("properties") or []
            if isinstance(props, list):
                for p in props:
                    if isinstance(p, dict) and p.get("label") and p.get("value"):
                        anuncio.detalhes[str(p["label"]).strip()] = str(p["value"]).strip()

            # OLX Pay / Entrega
            olx_pay = ad_node.get("olxPay") or {}
            olx_delivery = ad_node.get("olxDelivery") or {}
            if (isinstance(olx_pay, dict) and olx_pay.get("enabled")) or (
                isinstance(olx_delivery, dict) and olx_delivery.get("enabled")
            ):
                anuncio.aceita_olx_pay = True

            # Imagens em alta resolução (mantendo sempre a última foto se exceder o limite)
            imgs = ad_node.get("images") or []
            if isinstance(imgs, list):
                todas_fotos: list[str] = []
                for img in imgs:
                    if isinstance(img, dict):
                        u = img.get("original") or img.get("originalWebP") or img.get("url")
                        if u:
                            todas_fotos.append(str(u))
                    elif isinstance(img, str):
                        todas_fotos.append(img)
                if todas_fotos:
                    total_fotos_disponiveis = len(todas_fotos)
                    anuncio.fotos_urls = _selecionar_urls_fotos(todas_fotos, MAX_FOTOS_POR_ANUNCIO)

    # Fallback via JSON-LD (script[type="application/ld+json"]) caso #initial-data não tenha trazido descrição/fotos
    if not anuncio.descricao or len(anuncio.fotos_urls) <= 1:
        try:
            ld_scripts = page.locator('script[type="application/ld+json"]')
            for i in range(ld_scripts.count()):
                raw_ld = ld_scripts.nth(i).inner_text(timeout=1000)
                if not raw_ld:
                    continue
                obj_ld = json.loads(raw_ld)
                candidatos_ld = obj_ld if isinstance(obj_ld, list) else [obj_ld]
                for item_ld in candidatos_ld:
                    if not isinstance(item_ld, dict) or item_ld.get("@type") != "Product":
                        continue
                    if not anuncio.descricao and item_ld.get("description"):
                        anuncio.descricao = str(item_ld["description"]).strip()
                    if len(anuncio.fotos_urls) <= 1 and item_ld.get("image"):
                        imgs_ld = item_ld["image"]
                        if isinstance(imgs_ld, str):
                            imgs_ld = [imgs_ld]
                        if isinstance(imgs_ld, list) and imgs_ld:
                            total_fotos_disponiveis = max(total_fotos_disponiveis, len(imgs_ld))
                            anuncio.fotos_urls = _selecionar_urls_fotos(
                                [str(u) for u in imgs_ld], MAX_FOTOS_POR_ANUNCIO
                            )
        except Exception:
            pass

    # Fallback DOM para descrição se JSON e JSON-LD não trouxeram o texto completo
    if not anuncio.descricao:
        seletores_desc = [
            ".advc-ad-description",
            '[data-section="description"]',
            'span[data-ds-component="DS-Text"]',
            'div:has(> h2:has-text("Descrição"))',
            "main",
        ]
        for sel in seletores_desc:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0:
                    txt = loc.inner_text(timeout=1500).strip()
                    if len(txt) > 30:
                        anuncio.descricao = txt[:4000]
                        break
            except Exception:
                continue

    # Fallback DOM para imagens quando só temos 0 ou 1 miniatura vinda da listagem
    if len(anuncio.fotos_urls) <= 1:
        try:
            imgs_dom = page.locator('img[src*="img.olx.com.br/images/"]')
            if imgs_dom.count() == 0:
                imgs_dom = page.locator('img[src*="img.olx.com.br"]')
            fotos_dom: list[str] = []
            for i in range(imgs_dom.count()):
                src = imgs_dom.nth(i).get_attribute("src", timeout=800)
                if src:
                    fotos_dom.append(src)
            if fotos_dom:
                total_fotos_disponiveis = max(total_fotos_disponiveis, len(fotos_dom))
                anuncio.fotos_urls = _selecionar_urls_fotos(fotos_dom, MAX_FOTOS_POR_ANUNCIO)
        except Exception:
            pass

    # Evita gravar um falso reprovado no banco se a página abriu vazia ou bloqueada
    if not payload and not anuncio.descricao:
        raise RuntimeError(f"Página interna vazia/bloqueada ao abrir anúncio {anuncio.ad_id}")

    # Inspeção textual complementar para OLX Pay / Envio
    texto_geral = f"{anuncio.titulo}\n{anuncio.descricao}".lower()

    envia_mencionado = any(
        termo in texto_geral
        for termo in ("olx pay", "envio", "faço envio", "faco envio", "correios", "mercado livre", "entrega")
    )
    nao_envia = any(
        termo in texto_geral
        for termo in ("não faço envio", "nao faco envio", "não envio", "nao envio", "apenas retirada", "somente retirada")
    )

    if nao_envia:
        anuncio.aceita_olx_pay = False
        anuncio.info_envio = "Vendedor mencionou 'Somente retirada / Não envia' na descrição"
    elif anuncio.aceita_olx_pay:
        anuncio.info_envio = "Garantia da OLX (OLX Pay / Entrega) detectada no anúncio"
    elif envia_mencionado:
        anuncio.info_envio = "Menciona envio / OLX Pay na descrição"
    else:
        anuncio.info_envio = "Não especificado (confirmar envio/OLX Pay no chat)"

    # Download opcional das fotos principais para análise multimodal no Gemini
    if ANALISAR_FOTOS_IA and anuncio.fotos_urls:
        anuncio.fotos_bytes = baixar_fotos_anuncio(anuncio.fotos_urls[:MAX_FOTOS_POR_ANUNCIO])

    logger.info(
        "      -> Extração concluída: desc=%d chars | fotos=%d/%d baixadas",
        len(anuncio.descricao),
        len(anuncio.fotos_bytes),
        max(total_fotos_disponiveis, len(anuncio.fotos_urls)),
    )

    return anuncio


def baixar_fotos_anuncio(urls: list[str]) -> list[tuple[bytes, str]]:
    """Baixa até N imagens do anúncio em memória para enviar ao Gemini Vision."""
    imagens: list[tuple[bytes, str]] = []
    headers = {
        "User-Agent": random.choice(USER_AGENTS),
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        "Referer": "https://www.olx.com.br/",
    }
    for url in urls:
        try:
            resp = requests.get(url, headers=headers, timeout=10)
            if resp.status_code == 200 and resp.content:
                content_type = resp.headers.get("Content-Type", "image/jpeg").split(";")[0].strip()
                if not content_type.startswith("image/"):
                    content_type = "image/jpeg"
                imagens.append((resp.content, content_type))
        except Exception as exc:
            logger.debug("Falha ao baixar imagem %s: %s", url, exc)
    return imagens


def _criar_contexto_navegador(browser: Browser) -> tuple[BrowserContext, Page]:
    """Cria um contexto limpo com User-Agent alinhado ao SO/versão real do Chromium."""
    ver_major = (browser.version.split(".")[0] if browser.version else "134").strip() or "134"
    if sys.platform.startswith("win"):
        ua = f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{ver_major}.0.0.0 Safari/537.36"
    else:
        ua = f"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{ver_major}.0.0.0 Safari/537.36"
    context = browser.new_context(
        user_agent=ua,
        locale="pt-BR",
        timezone_id="America/Sao_Paulo",
        viewport={"width": 1366, "height": 768},
        extra_http_headers={
            "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
            "Upgrade-Insecure-Requests": "1",
        },
    )
    context.add_init_script(STEALTH_INIT_SCRIPT)
    return context, context.new_page()


def _intercalar_por_busca(grupos: list[list[dict[str, Any]]], limite_total: int) -> list[dict[str, Any]]:
    """Seleciona até `limite_total` candidatos em round-robin entre todas as buscas."""
    selecionados: list[dict[str, Any]] = []
    posicoes = [0] * len(grupos)
    while len(selecionados) < limite_total:
        avancou = False
        for idx_g, grupo in enumerate(grupos):
            pos = posicoes[idx_g]
            if pos < len(grupo):
                selecionados.append(grupo[pos])
                posicoes[idx_g] = pos + 1
                avancou = True
                if len(selecionados) >= limite_total:
                    break
        if not avancou:
            break
    return selecionados


_ERROS_REDE_TRANSITORIOS = (
    "err_name_not_resolved",
    "err_network_changed",
    "err_internet_disconnected",
    "err_connection",
    "err_timed_out",
    "timeout",
)


def _aguardar_dns(
    url_ou_host: str = "www.olx.com.br",
    tentativas: int = 4,
    espera_inicial: float = 4.0,
) -> bool:
    """Aguarda a resolução DNS (e conexão) voltar caso haja oscilação rápida da rede."""
    host = (urlparse(url_ou_host).hostname if "//" in url_ou_host else url_ou_host) or "www.olx.com.br"
    for tentativa in range(1, max(1, tentativas) + 1):
        try:
            socket.getaddrinfo(host, 443)
            if tentativa > 1:
                logger.info("   🌐 DNS/conexão restabelecida para %s.", host)
            return True
        except OSError:
            if tentativa < tentativas:
                time.sleep(espera_inicial * tentativa)
    return False


def coletar_anuncios_ineditos(
    urls_busca: list[str | dict[str, Any]],
    ja_processado_fn: Callable[[str, str], bool],
    apenas_listagem: bool = False,
) -> list[AnuncioOLX]:
    """
    Percorre todas as URLs de busca da OLX rotacionando sessões do navegador,
    filtra anúncios já existentes no banco ANTES de abrir páginas internas
    e retorna até MAX_DETALHES_POR_CICLO anúncios inéditos por ciclo para evitar bloqueio WAF.
    """
    anuncios_coletados: list[AnuncioOLX] = []
    ids_vistos_neste_ciclo: set[str] = set()

    if not _aguardar_dns("www.olx.com.br", tentativas=4, espera_inicial=5.0):
        logger.warning(
            "⚠️ Sem resolução DNS/internet para www.olx.com.br após aguardar reconexão. "
            "Ciclo adiado sem erro; tentará novamente no próximo."
        )
        return []

    args_chromium = [
        "--disable-blink-features=AutomationControlled",
        "--disable-dev-shm-usage",
        "--no-first-run",
        "--disable-features=AsyncDns",
    ]
    if HEADLESS:
        args_chromium.append("--headless=new")

    browser: Browser | None = None
    context: BrowserContext | None = None

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=HEADLESS, args=args_chromium)
            context, page = _criar_contexto_navegador(browser)

            grupos_candidatos: list[list[dict[str, Any]]] = []

            for idx_url, entrada_busca in enumerate(urls_busca, start=1):
                # Rotaciona o contexto a cada 5 buscas para manter a sessão fresca
                if idx_url > 1 and (idx_url - 1) % 5 == 0:
                    try:
                        context.close()
                    except Exception:
                        pass
                    context, page = _criar_contexto_navegador(browser)

                if isinstance(entrada_busca, dict):
                    raw_search_url = str(entrada_busca["url"])
                    categoria_busca = str(entrada_busca.get("categoria") or "nintendo")
                    preco_min_busca = float(entrada_busca.get("preco_min", PRECO_MINIMO))
                    preco_max_raw = entrada_busca.get("preco_max")
                    preco_max_busca = float(preco_max_raw) if preco_max_raw is not None else None
                    limite_anuncios_busca = int(entrada_busca.get("max_anuncios", MAX_ANUNCIOS_POR_BUSCA))
                else:
                    raw_search_url = str(entrada_busca)
                    categoria_busca = "nintendo"
                    preco_min_busca = PRECO_MINIMO
                    preco_max_busca = None
                    limite_anuncios_busca = MAX_ANUNCIOS_POR_BUSCA

                search_url = garantir_ordenacao_mais_recentes(
                    raw_search_url,
                    preco_min=preco_min_busca,
                    preco_max=preco_max_busca,
                )
                novos_nesta_busca: list[dict[str, Any]] = []
                abortar_buscas_ciclo = False
                logger.info(
                    "[Busca %d/%d] [%s] Consultando listagem: %s",
                    idx_url,
                    len(urls_busca),
                    categoria_busca,
                    search_url,
                )
                for tentativa_busca in (1, 2):
                    try:
                        resp_vitrine = page.goto(search_url, wait_until="domcontentloaded", timeout=TIMEOUT_PAGINA_MS)
                        status_vitrine = resp_vitrine.status if resp_vitrine else 0
                        page.wait_for_timeout(random.randint(1500, 2500))

                        # Se a OLX redirecionou a rota e removeu sf=1, reaplica sf=1 na URL final
                        if "sf=1" not in page.url:
                            url_corrigida = garantir_ordenacao_mais_recentes(
                                page.url,
                                preco_min=preco_min_busca,
                                preco_max=preco_max_busca,
                            )
                            logger.info("   -> Reaplicando ordenação 'Mais recentes' pós-redirect: %s", url_corrigida)
                            resp_vitrine = page.goto(url_corrigida, wait_until="domcontentloaded", timeout=TIMEOUT_PAGINA_MS)
                            status_vitrine = resp_vitrine.status if resp_vitrine else status_vitrine
                            page.wait_for_timeout(random.randint(1500, 2500))

                        payload = _extrair_json_hidratacao(page)
                        itens_brutos = _extrair_listagem_de_json(payload) if payload else []
                        if not itens_brutos:
                            itens_brutos = _extrair_listagem_do_dom(page)

                        if not itens_brutos:
                            titulo_pag = ""
                            try:
                                titulo_pag = page.title()[:80]
                            except Exception:
                                pass
                            if tentativa_busca == 1:
                                logger.warning(
                                    "   ⚠️ Vitrine retornou 0 itens (HTTP %s | título='%s'); renovando sessão e tentando novamente...",
                                    status_vitrine,
                                    titulo_pag,
                                )
                                try:
                                    context.close()
                                except Exception:
                                    pass
                                time.sleep(random.uniform(3.0, 5.0))
                                context, page = _criar_contexto_navegador(browser)
                                continue
                            else:
                                logger.warning(
                                    "   ⚠️ Vitrine vazia após 2ª tentativa (HTTP %s | título='%s').",
                                    status_vitrine,
                                    titulo_pag,
                                )

                        # Limita aos N anúncios mais recentes da página
                        itens_recentes = itens_brutos[:limite_anuncios_busca]

                        for item in itens_recentes:
                            ad_id = item["ad_id"]
                            url_item = item["url"]

                            if ad_id in ids_vistos_neste_ciclo:
                                continue
                            ids_vistos_neste_ciclo.add(ad_id)

                            # Filtra faixa de preço antes de abrir ou chamar a IA
                            if item["preco"] < preco_min_busca:
                                continue
                            if preco_max_busca is not None and item["preco"] > preco_max_busca:
                                continue

                            # OTIMIZAÇÃO ANTI-BLOQUEIO: verifica o SQLite ANTES de visitar o link individual
                            if ja_processado_fn(ad_id, url_item):
                                continue

                            item["categoria"] = categoria_busca
                            novos_nesta_busca.append(item)

                        logger.info(
                            "   -> %d anúncios lidos na vitrine | %d inéditos selecionados para inspeção.",
                            len(itens_recentes),
                            len(novos_nesta_busca),
                        )
                        break
                    except Exception as exc:
                        msg_exc = str(exc)
                        eh_rede = isinstance(exc, PlaywrightTimeoutError) or any(
                            t in msg_exc.lower() for t in _ERROS_REDE_TRANSITORIOS
                        )
                        if tentativa_busca == 1 and eh_rede:
                            logger.warning(
                                "   ⚠️ Oscilação de DNS/rede na busca %d/%d; aguardando reconexão para tentar novamente...",
                                idx_url,
                                len(urls_busca),
                            )
                            _aguardar_dns(search_url, tentativas=3, espera_inicial=5.0)
                            try:
                                context.close()
                            except Exception:
                                pass
                            context, page = _criar_contexto_navegador(browser)
                            continue
                        msg_curta = msg_exc.splitlines()[0] if msg_exc else repr(exc)
                        if eh_rede:
                            logger.warning("   ⚠️ Falha de rede ao consultar vitrine (%s): %s", search_url, msg_curta)
                            if not _aguardar_dns("www.olx.com.br", tentativas=1, espera_inicial=1.0):
                                logger.warning("   ⚠️ Internet/DNS ainda indisponível; encerrando buscas restantes deste ciclo.")
                                abortar_buscas_ciclo = True
                        else:
                            logger.error("Erro ao raspar vitrine (%s): %s", search_url, msg_curta)
                        break

                if novos_nesta_busca:
                    grupos_candidatos.append(novos_nesta_busca)

                if abortar_buscas_ciclo:
                    break

                # Pausa humana maior entre buscas para evitar bloqueio WAF
                if idx_url < len(urls_busca):
                    time.sleep(random.uniform(2.0, 3.8))

            total_ineditos_fila = sum(len(g) for g in grupos_candidatos)
            if apenas_listagem:
                for grupo in grupos_candidatos:
                    for item in grupo:
                        anuncios_coletados.append(
                            AnuncioOLX(
                                ad_id=item["ad_id"],
                                titulo=item["titulo"],
                                preco=item["preco"],
                                url=item["url"],
                                localizacao=item["localizacao"],
                                aceita_olx_pay=item["aceita_olx_pay"],
                                fotos_urls=item["fotos_urls"],
                                categoria=str(item.get("categoria") or "nintendo"),
                            )
                        )
                candidatos_para_abrir = []
            else:
                candidatos_para_abrir = _intercalar_por_busca(grupos_candidatos, MAX_DETALHES_POR_CICLO)
                if total_ineditos_fila > len(candidatos_para_abrir):
                    logger.info(
                        "   -> Fila com %d inéditos; abrindo %d neste ciclo (restante continua no próximo ciclo).",
                        total_ineditos_fila,
                        len(candidatos_para_abrir),
                    )

            # Fecha o contexto das listagens e abre um novo contexto limpo só para os anúncios individuais
            if candidatos_para_abrir:
                try:
                    context.close()
                except Exception:
                    pass
                context, page = _criar_contexto_navegador(browser)

            falhas_consecutivas = 0
            for idx_ad, item in enumerate(candidatos_para_abrir, start=1):
                # Abre um contexto limpo (sem cookies do anúncio anterior) para cada anúncio individual
                if idx_ad > 1:
                    try:
                        context.close()
                    except Exception:
                        pass
                    context, page = _criar_contexto_navegador(browser)

                anuncio = AnuncioOLX(
                    ad_id=item["ad_id"],
                    titulo=item["titulo"],
                    preco=item["preco"],
                    url=item["url"],
                    localizacao=item["localizacao"],
                    aceita_olx_pay=item["aceita_olx_pay"],
                    fotos_urls=item["fotos_urls"],
                    categoria=str(item.get("categoria") or "nintendo"),
                )
                sucesso_ad = False
                for tentativa in (1, 2):
                    try:
                        if tentativa == 1:
                            logger.info(
                                "   [Inédito %d/%d] Abrindo anúncio R$ %.2f - %s",
                                idx_ad,
                                len(candidatos_para_abrir),
                                anuncio.preco,
                                anuncio.titulo[:65],
                            )
                        anuncio = _preencher_detalhes_anuncio(page, anuncio)
                        anuncios_coletados.append(anuncio)
                        falhas_consecutivas = 0
                        sucesso_ad = True
                        break
                    except Exception as exc:
                        msg_err = str(exc)
                        eh_bloqueio = any(
                            termo in msg_err.lower()
                            for termo in ("vazia/bloqueada", "bloqueio http", *_ERROS_REDE_TRANSITORIOS)
                        )
                        if tentativa == 1 and eh_bloqueio:
                            espera_retry = random.uniform(6.0, 10.0)
                            logger.warning(
                                "   ⚠️ Sessão bloqueada/rede instável no anúncio %s; renovando contexto e tentando novamente em %.1fs...",
                                anuncio.ad_id,
                                espera_retry,
                            )
                            _aguardar_dns(anuncio.url, tentativas=3, espera_inicial=4.0)
                            try:
                                context.close()
                            except Exception:
                                pass
                            time.sleep(espera_retry)
                            context, page = _criar_contexto_navegador(browser)
                            continue
                        logger.error("Erro ao extrair detalhes do anúncio %s: %s", anuncio.ad_id, msg_err)
                        break

                if not sucesso_ad:
                    falhas_consecutivas += 1
                    if falhas_consecutivas >= 3:
                        logger.warning(
                            "   🛑 Circuit breaker ativado (3 bloqueios seguidos mesmo renovando contexto). "
                            "Encerrando abertura neste ciclo com %d anúncio(s) coletado(s); o restante será retomado depois.",
                            len(anuncios_coletados),
                        )
                        break

                if idx_ad < len(candidatos_para_abrir):
                    time.sleep(random.uniform(2.8, 5.0))

            if context is not None:
                context.close()
                context = None
            if browser is not None:
                browser.close()
                browser = None

    except Exception as exc:
        logger.error("Falha crítica na sessão do Playwright: %s", exc)
    finally:
        # Garantia extra de fechamento seguro caso ocorra exceção fora do bloco interno
        try:
            if context is not None:
                context.close()
        except Exception:
            pass
        try:
            if browser is not None:
                browser.close()
        except Exception:
            pass

    return anuncios_coletados
