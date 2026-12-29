"""
Analisador de potencial de revenda com Google Gemini (SDK oficial `google-genai`).

Usa `gemini-2.5-flash` com Structured Outputs (Pydantic `response_schema`) e
análise multimodal (texto + fotos do anúncio) para identificar todos os itens do lote,
detectar defeitos/pegadinhas típicas da OLX e calcular o lucro líquido estimado.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from config import (
    GEMINI_API_KEY,
    GEMINI_MODEL,
    LUCRO_MINIMO,
    TAXA_GARANTIA_OLX_FIXA,
    TAXA_GARANTIA_OLX_PCT,
    TAXA_MERCADO_LIVRE_PCT,
    eh_retirada_permitida,
    formatar_tabela_precos,
    registrar_itens_fora_tabela,
)
from scraper import AnuncioOLX

logger = logging.getLogger("olx_monitor.analyzer")


class ResultadoAnaliseIA(BaseModel):
    """Schema estrito exigido na resposta JSON do Gemini."""

    aprovado: bool = Field(
        description=(
            "True SOMENTE se tem_defeito_ou_risco for False E "
            "lucro_liquido_estimado >= LUCRO_MINIMO."
        )
    )
    tem_defeito_ou_risco: bool = Field(
        description=(
            "True se houver qualquer menção ou sinal visual de defeito, avaria, "
            "sucata, caixa vazia, anúncio enganoso (preço de 1 jogo na capa mas foto de lote, "
            "valor simbólico/entrada) ou preço irreal típico de golpe."
        )
    )
    edicao_limitada: bool = Field(
        default=False,
        description=(
            "True se o console, portátil ou controle principal for uma EDIÇÃO ESPECIAL / LIMITADA "
            "(ex: Zelda, Pokémon, Mario, Fire Emblem, Galaxy, Minecraft Creeper, Pikachu, Samus, SNES, "
            "Animal Crossing, Dragon Quest, Monster Hunter, Disney Magical Kingdom, Persona, etc.)."
        ),
    )
    itens_identificados: list[str] = Field(
        description=(
            "Lista detalhada de cada item real incluso na compra pelo preço anunciado, "
            "com o valor individual conservador estimado entre parênteses. "
            "REGRA: R4/flashcards, HD externo/interno, pendrives, cartões SD/MicroSD, capas/cases/bolsas/películas, "
            "grips/suportes, volantes de plástico/Wii Zapper, adaptadores HDMI, cabos/carregadores/stylus e "
            "JOGOS LOOSE (sem caixa/capa original) DEVEM ser listados com (R$ 0). "
            "Ex: ['Console Wii U 32GB c/ GamePad original (R$ 950)', 'Mario Kart 8 com caixa original (R$ 110)', 'HD Externo 500GB (R$ 0)', 'Jogo DS loose sem caixa (R$ 0)']"
        )
    )
    itens_fora_da_tabela: list[str] = Field(
        default_factory=list,
        description=(
            "Nomes curtos APENAS de jogos físicos originais COM CAIXA/CAPA ORIGINAL, consoles/portáteis Nintendo "
            "ou periféricos oficiais especiais (ex: 'Wii Balance Board', 'Wii Classic Controller', 'Jogo Super Mario 3D World Wii U') "
            "que NÃO possuem valor definido na tabela de referência. "
            "NUNCA inclua R4, flashcards, HDs, pendrives, cartões SD, capas, cases, grips, suportes, adaptadores, "
            "acessórios plásticos/baratos, itens paralelos ou jogos loose (sem caixa)."
        ),
    )
    valor_revenda_estimado: float = Field(
        description="Soma total conservadora (em R$) da revenda rápida individual dos itens inclusos."
    )
    lucro_liquido_estimado: float = Field(
        description="Resultado exato de valor_revenda_estimado menos o preço anunciado na OLX."
    )
    resumo_analise: str = Field(
        description=(
            "Explicação curta e objetiva (2 a 4 frases) justificando a conta, "
            "o estado aparente e o motivo da aprovação ou reprovação."
        )
    )


def _montar_instrucao_sistema() -> str:
    tabela_txt = formatar_tabela_precos()
    return f"""Você é um especialista brasileiro em compra e revenda rápida (flipping) de videogames, portáteis e jogos usados na OLX.
Sua missão é avaliar friamente se um anúncio representa uma oportunidade real e segura de compra de lote/pacote para revenda avulsa com lucro mínimo de R$ {LUCRO_MINIMO:.2f}.

### REGRAS OBRIGATÓRIAS DE REPROVAÇÃO IMEDIATA (`tem_defeito_ou_risco = True` e `aprovado = False`):
1. **Defeitos ou detalhes funcionais/estéticos graves:** Reprove se o título, descrição ou fotos indicarem termos ou sinais como: "não liga", "tela quebrada", "tela manchada", "tela preta", "dobradiça quebrada", "sem imagem", "leitor ruim/não lê disco", "erro", "para retirada de peças", "sucata", "com detalhe", "no estado", "sem testar", "botão falhando".
2. **Caixa vazia / serviço / procura:** Reprove se for venda apenas de caixa vazia, manuais/encartes, carcaça, serviço de desbloqueio/conserto, anúncio de "compro/procuro" ou troca sem venda real pelo valor do anúncio.
3. **Pegadinhas clássicas da OLX:** Reprove se a descrição revelar que o preço anunciado é apenas de 1 item avulso/jogo ("jogos a partir de R$ X", "valores na descrição", "preço simbólico", "entrada de R$ X") e NÃO do pacote completo mostrado no título/fotos.
4. **Suspeita clara de golpe:** Reprove se o preço for absurdamente irreal para o pacote (ex: console moderno/raro completo por R$ 100~180 sem justificativa, exigindo PIX antecipado por fora ou contato externo suspeito).

### REGRAS DE PRECIFICAÇÃO E CÁLCULO DE LUCRO:
1. **Análise Multimodal (Texto + Fotos):** Cruze o título e a descrição com as fotos anexadas:
   - Se o vendedor escrever "acompanha os jogos/controles da foto", identifique nas imagens quais jogos originais (mídia física) e controles extras aparecem.
   - Diferencie acessórios **originais** de **paralelos/genéricos** (controles paralelos valem muito pouco: R$ 25 a R$ 45 no máximo).
   - **Reconhecimento Visual Inteligente de Modelos 3DS / 2DS (Checklist Anatômico do Hardware):**
     Quando o texto for vago (ex: apenas "Nintendo 3DS" ou "3DS XL"), inspecione **diretamente o console aberto/traseira nas fotos** usando os 3 critérios físicos abaixo:
     1) **Botões `SELECT / HOME / START` e `POWER` (critério #1 — mais fácil de enxergar na foto):**
        - **OLD 3DS / OLD 3DS XL:** Os 3 botões (`SELECT`, `HOME`, `START`) ficam **todos em fila horizontal embaixo da tela inferior**, e o botão `POWER` fica na **face interna** no canto inferior direito.
        - **NEW 3DS / NEW 3DS XL:** Apenas o botão **`HOME`** fica centralizado embaixo da tela inferior; **`START` e `SELECT` ficam empilhados no lado DIREITO**, abaixo dos botões `A/B/X/Y`, e o botão `POWER` saiu de dentro para a **borda frontal externa**.
     2) **`C-Stick` e Slider de Volume:**
        - **NEW 3DS / NEW 3DS XL:** Possui o mini-analógico cinza (**C-Stick**) acima do botão `X` e o slider de volume na moldura esquerda da **tela superior** (espelhando o slider 3D na direita).
        - **OLD 3DS / OLD 3DS XL:** Área totalmente lisa acima de `A/B/X/Y` (sem C-Stick) e slider de volume na lateral esquerda da base inferior.
     3) **Gatilhos traseiros:** NEW possui 4 gatilhos (`L`, `ZL`, `ZR`, `R`); OLD possui apenas 2 (`L`, `R`).
     - **Armadilha da Case / Bolsa:** NUNCA deduza "New" pelo texto impresso em case, bolsa, caixa genérica ou carregador — analise **somente o próprio console**.
     - **Regra de confirmação conservadora:** Para classificar um 3DS/3DS XL como **New** pela foto sem a palavra "New" no texto, exija ver claramente **pelo menos 2 sinais físicos reais** no console (ex: `START/SELECT` à direita + `C-Stick`, ou `ZL/ZR` na traseira). Se o console só aparecer fechado/borrado e o texto não disser "New", classifique obrigatoriamente como **Old**. Cite no `resumo_analise` qual detalhe físico da foto confirmou o modelo.
      - **REGRA DE OURO (TEXTO MANDA NO MODELO 3DS/2DS):** Modelos menores de IA frequentemente alucinam C-Stick ou tamanho XL em fotos. Portanto:
        - Se o título E a descrição NÃO contiverem a palavra **"New"**, é **PROIBIDO** classificar como New 3DS, New 3DS XL ou New 2DS XL (classifique como **Old** / **2DS padrão**).
        - Se o título E a descrição NÃO contiverem **"XL"** nem **"LL"**, é **PROIBIDO** classificar como XL (classifique como **3DS normal** ou **2DS padrão**).
      - **PROIBIÇÃO ABSOLUTA quando o título disser "Old":** Se o título ou descrição disser **"Old"** (ex: "3DS Old") e NÃO disser "New", é **PROIBIDO** classificar como **New** (nunca contrarie o vendedor dizendo que é New pelas fotos). Da mesma forma, se o título/descrição NÃO disser **"XL"** ou **"LL"**, NÃO promova para XL.
      - **Regra 3DS Normal (pequeno) vs. 3DS XL (grande):**
        - **3DS Old (normal/pequeno):** Botões SELECT / HOME / START em uma **barra única reta** abaixo da tela inferior, acabamento brilhante em camadas e bordas laterais finas ao redor de D-Pad e A/B/X/Y.
        - **3DS XL (Old):** SELECT / HOME / START são **3 botões físicos separados**, cantos bem arredondados e bordas largas na tampa superior ao lado da tela.
        - Se o título/texto NÃO disser **"XL"** (ou **"LL"**) e você não tiver certeza absoluta pelas fotos de que é o modelo grande, classifique **obrigatoriamente como 3DS normal (pequeno)** (nunca promova para XL na dúvida).
     - **2DS vs New 2DS XL:** 2DS reto que não dobra = `Nintendo 2DS (modelo padrão)`; 2DS dobrável (clamshell) = `New Nintendo 2DS XL`.
   - NÃO duplique itens que aparecem tanto no texto quanto nas fotos.
   - **Jogos *Loose* (sem caixa/capa original) = `R$ 0`:**
     - Jogos físicos **sem a caixa/encarte original** (*loose*) — como cartuchos de DS/3DS soltos (sem caixinha original), discos de Wii/Wii U soltos, em envelopes, porta-CDs ou capas genéricas/impressas, ou anunciados como *"loose"*, *"sem caixa"*, *"sem capa"*, *"só o cartucho"*, *"só o disco"* — valem **`R$ 0`**!
     - Da mesma forma, jogos digitais, instalados no HD/SD/Pendrive/R4 ou jogos gravados/paralelos/repro valem **`R$ 0`** (considere apenas o valor do console desbloqueado na tabela).
     - **Exigência visual/textual para pontuar jogo físico:** só atribua valor (`> R$ 0`) a um jogo físico se for **original** E estiver **com sua caixa/capa original** visível nas fotos ou expressamente confirmada no texto. Na dúvida se o cartucho/disco tem caixa original (ex: foto mostra só cartuchos soltos em cima da mesa ou dentro da case), considere *loose* = **`R$ 0`**.
2. **Tabela Base de Preços de Giro Rápido:**
{tabela_txt}

   - **Prioridade de Edição Especial:** Quando o console/portátil for uma **edição limitada ou especial** (ex: *Galaxy*, *Zelda*, *Pokémon*, *Super Smash Bros.*, *Mario & Luigi*, *Fire Emblem*, *Pikachu*, etc.), use **OBRIGATORIAMENTE** o preço da linha específica daquela edição na tabela acima (e NÃO o preço do modelo comum/genérico), respeitando também se está **Com Caixa / CIB** ou **Sem Caixa**.
   - **Cores padrão NÃO são Edição Limitada:** Cores normais de fábrica como **Roxo (Midnight Purple)**, Preto, Azul, Vermelho, Rosa e Branco são **modelos comuns/normais** (`edicao_limitada = False`) e devem usar o preço do modelo normal, nunca o de edição limitada.
   - **Skins, adesivos e capas NÃO são Edição Limitada:** Console com **skin/adesivo decorativo colado** ou capa protetora temática (mesmo de Zelda, Mario ou Pokémon) é um **modelo normal** (`edicao_limitada = False`) e deve usar o preço comum.
   - **2DS padrão (sem dobradiça) vs. New 2DS XL (com dobradiça):** O **Nintendo 2DS** em formato "cunha/tijolinho" (sem dobradiça, incluindo a edição *Super Mario Maker*) **NUNCA** é um `New Nintendo 2DS XL`. Só use o preço de `New Nintendo 2DS XL` se o console tiver **tampa dobrável (clamshell)** e só use preço **Com Caixa / CIB** se a caixa aparecer nas fotos ou estiver explícita no texto.

   - **Armazenamento, Desbloqueio e Acessórios Baratos = `R$ 0` (vendidos junto com o console):**
     - Cartões **R4 / Flashcards**, **HD externo / HD interno / SSD**, **Pendrives**, **Cartões SD / MicroSD**, **capas / cases / bolsas / películas**, **grips / suportes / bases**, **adaptadores (Wii2HDMI, HDMI, AV, Bluetooth)**, **volantes de plástico (Wii Wheel) / Wii Zapper / acessórios esportivos de plástico**, **barra sensor**, **cabos / carregadores / fontes / caneta stylus** e **controles/acessórios paralelos ou genéricos** têm **VALOR SEPARADO `R$ 0`** (eles vão junto com o console na revenda e não geram lucro extra).
     - Só some valor separado para: **(a) o console/portátil principal**, **(b) controles/periféricos originais Nintendo de alto valor** (Wii Remote / Motion Plus original, Nunchuck original, Wii U Pro Controller original, GamePad avulso, Wii Classic Controller original, Wii Balance Board, Guitarra/Bateria Guitar Hero, Amiibos) e **(c) jogos físicos originais COM CAIXA/CAPA ORIGINAL**.
3. **Itens fora da tabela:** Se o lote incluir jogos, consoles ou acessórios que não estejam explícitos na tabela acima, estime o preço de **venda rápida no mercado de usados brasileiro** de forma **conservadora** (prefira sempre o limite inferior/seguro da faixa para garantir liquidez rápida).
4. **Cálculo final:**
   - `valor_revenda_estimado` = soma dos valores individuais conservadores dos itens que realmente acompanham o anúncio pelo preço anunciado.
   - `lucro_liquido_estimado` = `valor_revenda_estimado - preco_anunciado - (preco_anunciado * 0.06 + 5.99) - (valor_revenda_estimado * 0.09)` (já descontando Garantia OLX de 6% + R$ 5,99 e comissão de 9% do Mercado Livre).
   - `aprovado` = `True` SOMENTE SE `tem_defeito_ou_risco == False` E `lucro_liquido_estimado >= {LUCRO_MINIMO:.2f}`. Caso contrário, `False`.
"""


def _montar_prompt_anuncio(anuncio: AnuncioOLX) -> str:
    detalhes_str = (
        "\n".join(f"  - {k}: {v}" for k, v in anuncio.detalhes.items())
        if anuncio.detalhes
        else "  (Nenhum detalhe técnico adicional informado)"
    )
    descricao_txt = anuncio.descricao.strip() or "(Anúncio sem descrição em texto)"

    return (
        f"DADOS DO ANÚNCIO NA OLX:\n"
        f"- ID: {anuncio.ad_id}\n"
        f"- Título: {anuncio.titulo}\n"
        f"- Preço Anunciado: R$ {anuncio.preco:.2f}\n"
        f"- Localização: {anuncio.localizacao}\n"
        f"- Status Envio / OLX Pay: {anuncio.info_envio}\n"
        f"- Quantidade de fotos anexadas nesta análise: {len(anuncio.fotos_bytes)}\n"
        f"- Detalhes da categoria:\n{detalhes_str}\n\n"
        f"- Descrição completa do vendedor:\n\"\"\"\n{descricao_txt}\n\"\"\"\n\n"
        f"Avalie rigorosamente este anúncio e retorne o JSON estruturado."
    )


MODELOS_FALLBACK_FLASH: list[str] = [
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-3.5-flash",
]

MODELOS_AUDITORIA_VISUAL: list[str] = [
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-3.8-flash",
]


class GeminiAnalyzer:
    """Cliente encapsulado para análise de anúncios via Google Gemini."""

    def __init__(self, api_key: str = GEMINI_API_KEY, model: str = GEMINI_MODEL) -> None:
        if not api_key or api_key == "cole_sua_chave_gemini_aqui":
            raise ValueError(
                "GEMINI_API_KEY não configurada! Edite o arquivo .env com sua chave do Google AI Studio."
            )
        self.client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                timeout=35_000,
                retry_options=types.HttpRetryOptions(attempts=2),
            ),
        )
        self.audit_client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                timeout=45_000,
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )
        self.model = model
        self.modelos_candidatos = [model] + [m for m in MODELOS_FALLBACK_FLASH if m != model]

    def _aplicar_trava_matematica(
        self, resultado: ResultadoAnaliseIA, preco_anunciado: float, sem_taxa_olx: bool = False
    ) -> ResultadoAnaliseIA:
        """Garante consistência matemática exata de revenda, lucro e aprovação."""
        resultado.valor_revenda_estimado = round(float(resultado.valor_revenda_estimado), 2)
        preco = float(preco_anunciado)
        custo_garantia_olx = (
            0.0 if sem_taxa_olx else (preco * TAXA_GARANTIA_OLX_PCT + TAXA_GARANTIA_OLX_FIXA)
        )
        custo_mercado_livre = resultado.valor_revenda_estimado * TAXA_MERCADO_LIVRE_PCT
        resultado.lucro_liquido_estimado = round(
            resultado.valor_revenda_estimado - preco - custo_garantia_olx - custo_mercado_livre,
            2,
        )
        resultado.aprovado = (
            not resultado.tem_defeito_ou_risco
            and resultado.lucro_liquido_estimado >= LUCRO_MINIMO
        )
        return resultado

    def _zerar_itens_sem_valor_separado(
        self, resultado: ResultadoAnaliseIA, anuncio: AnuncioOLX
    ) -> ResultadoAnaliseIA:
        """Zera R4, HDs, pendrives, capas/cases, acessórios baratos e jogos loose pontuados pela IA."""
        if not resultado.itens_identificados:
            return resultado

        console_kws = (
            "console", "wii u", "nintendo wii", "wii completo", "wii desbloqueado",
            "wii branco", "wii preto", "wii vermelho", "wii azul", "wii mini", "wii rvl",
            "3ds", "2ds", "ds lite", "dsi", "gamecube", "switch",
        )
        nao_console_prefixos = (
            "capa", "case", "bolsa", "película", "pelicula", "grip", "suporte", "adaptador",
            "volante", "cabo", "fonte", "carregador", "hd", "pendrive", "pen drive",
            "cartão", "cartao", "r4", "flashcard", "jogo", "jogos", "cartucho", "disco",
            "mídia", "midia", "barra", "controle", "wii remote", "wii motion", "nunchuck",
            "gamepad", "balance board", "guitarra", "bateria", "amiibo", "microfone",
            "tapete", "cinto", "acessório", "acessorio", "stylus", "caneta",
        )
        perifericos_nobres = (
            "wii remote", "wii motion", "motion plus", "nunchuck", "pro controller",
            "gamepad", "classic controller", "balance board", "guitarra", "bateria", "amiibo",
        )
        termos_acessorio_zero = (
            r"\br4\b", r"r4i", r"flashcard", r"hd externo", r"hd interno", r"\bhd\s*\d+",
            r"pendrive", r"pen drive", r"cartão sd", r"cartao sd", r"microsd", r"micro sd",
            r"sd card", r"cartão de memória", r"cartao de memoria", r"\bcapa\b", r"\bcase\b",
            r"\bbolsa\b", r"película", r"pelicula", r"\bgrip\b", r"\bsuporte\b", r"\bvolante\b",
            r"wii wheel", r"zapper", r"adaptador", r"wii2hdmi", r"wii to hdmi", r"wii 2 hdmi",
            r"barra sensor", r"barra de sensor", r"sensor bar", r"carregador", r"\bfonte\b",
            r"\bcabo\b", r"stylus", r"caneta", r"\bcinto\b", r"microfone",
            r"acessórios esportivos", r"acessorios esportivos", r"acessórios de plástico",
            r"acessorios de plastico", r"paralelo", r"genérico", r"generico",
        )
        termos_jogo_zero = (
            "loose", "sem caixa", "sem capa", "sem encarte", "só o cartucho", "so o cartucho",
            "cartucho solto", "cartucho avulso", "só o disco", "so o disco", "disco solto",
            "em envelope", "porta cd", "porta-cd", "gravado", "pirata", "repro", "digital", "instalado",
        )

        delta_total = 0.0
        itens_novos: list[str] = []
        motivos: list[str] = []

        for item in resultado.itens_identificados:
            it_low = item.lower().strip()
            m_val = re.search(r"r\$\s*([0-9]+(?:\.[0-9]{3})*(?:,[0-9]{1,2}|\.[0-9]{1,2})?)", it_low)
            val_item = 0.0
            if m_val:
                raw_v = m_val.group(1)
                if "," in raw_v:
                    raw_v = raw_v.replace(".", "").replace(",", ".")
                try:
                    val_item = float(raw_v)
                except ValueError:
                    val_item = 0.0

            eh_prefixo_nao_console = it_low.startswith(nao_console_prefixos)
            eh_console = (
                (any(k in it_low for k in console_kws) or bool(re.match(r"^wii\b", it_low)))
                and not eh_prefixo_nao_console
            )
            eh_perif_nobre = any(k in it_low for k in perifericos_nobres) and not any(
                k in it_low for k in ("capa", "case", "silicone", "paralelo", "genérico", "generico")
            )

            if val_item > 0 and not eh_console and not eh_perif_nobre:
                zerar_acessorio = any(re.search(p, it_low) for p in termos_acessorio_zero)
                zerar_jogo = any(t in it_low for t in termos_jogo_zero)
                if zerar_acessorio or zerar_jogo:
                    tag = "R$ 0"
                    delta_total += val_item
                    item_sem_preco = re.sub(
                        r"\(\s*r\$\s*[0-9]+(?:\.[0-9]{3})*(?:,[0-9]{1,2}|\.[0-9]{1,2})?\s*\)",
                        f"({tag})",
                        item,
                        flags=re.IGNORECASE,
                    )
                    if item_sem_preco == item:
                        item_sem_preco = f"{item} ({tag})"
                    itens_novos.append(item_sem_preco)
                    motivos.append(f"'{item}' -> R$ 0")
                    continue

            itens_novos.append(item)

        if delta_total > 0:
            logger.info("   🧹 Filtro R$0 ajustou: %s", "; ".join(motivos))
            resultado.itens_identificados = itens_novos
            resultado.valor_revenda_estimado = max(
                0.0, round(resultado.valor_revenda_estimado - delta_total, 2)
            )
            sem_taxa = (not anuncio.aceita_olx_pay) and eh_retirada_permitida(
                anuncio.localizacao, anuncio.url
            )
            resultado = self._aplicar_trava_matematica(
                resultado, anuncio.preco, sem_taxa_olx=sem_taxa
            )

        return resultado

    def _chamar_modelos(
        self,
        client: genai.Client,
        conteudos: list[Any],
        config_ia: types.GenerateContentConfig,
        modelos: list[str],
        anuncio: AnuncioOLX,
        silenciar_log_fallback: bool = False,
    ) -> ResultadoAnaliseIA:
        """Executa a chamada ao Gemini percorrendo a lista de modelos candidatos."""
        ultimo_erro: Exception | None = None
        for idx_mod, modelo_atual in enumerate(modelos):
            try:
                resposta = client.models.generate_content(
                    model=modelo_atual,
                    contents=conteudos,
                    config=config_ia,
                )

                resultado: ResultadoAnaliseIA | None = resposta.parsed  # type: ignore[assignment]
                if resultado is None:
                    dados_raw = json.loads(resposta.text or "{}")
                    resultado = ResultadoAnaliseIA.model_validate(dados_raw)

                sem_taxa = (not anuncio.aceita_olx_pay) and eh_retirada_permitida(
                    anuncio.localizacao, anuncio.url
                )
                return self._aplicar_trava_matematica(resultado, anuncio.preco, sem_taxa_olx=sem_taxa)

            except Exception as exc:
                ultimo_erro = exc
                msg_erro = str(exc).lower()
                if idx_mod + 1 < len(modelos) and any(
                    cod in msg_erro
                    for cod in (
                        "429",
                        "resource_exhausted",
                        "quota",
                        "500",
                        "502",
                        "503",
                        "504",
                        "unavailable",
                        "deadline_exceeded",
                        "404",
                        "not_found",
                        "timeout",
                    )
                ):
                    prox_modelo = modelos[idx_mod + 1]
                    if not silenciar_log_fallback:
                        logger.warning(
                            "Modelo %s indisponível/ocupado no momento; alternando automaticamente para %s...",
                            modelo_atual,
                            prox_modelo,
                        )
                    time.sleep(1.5)
                    continue
                break

        raise RuntimeError(f"Falha ao analisar anúncio {anuncio.ad_id} no Gemini: {ultimo_erro}")

    def analisar_anuncio(self, anuncio: AnuncioOLX) -> ResultadoAnaliseIA:
        """
        Envia texto + fotos (se disponíveis) para o Gemini Flash.
        Quando um anúncio com fotos é aprovado na triagem rápida, realiza uma 2ª conferência
        visual com modelos Flash maiores para confirmar Old vs New 3DS, jogos reais e defeitos.
        """
        conteudos: list[Any] = [_montar_prompt_anuncio(anuncio)]

        for img_bytes, mime_type in anuncio.fotos_bytes:
            conteudos.append(
                types.Part.from_bytes(data=img_bytes, mime_type=mime_type)
            )

        config_ia = types.GenerateContentConfig(
            system_instruction=_montar_instrucao_sistema(),
            response_mime_type="application/json",
            response_schema=ResultadoAnaliseIA,
            temperature=0.1,
        )

        resultado = self._chamar_modelos(
            client=self.client,
            conteudos=conteudos,
            config_ia=config_ia,
            modelos=self.modelos_candidatos,
            anuncio=anuncio,
        )

        final_res = resultado
        # 2ª Conferência Visual Automática (Dual-Pass): apenas para anúncios aprovados com fotos
        if resultado.aprovado and anuncio.fotos_bytes:
            modelos_audit = [m for m in MODELOS_AUDITORIA_VISUAL if m != self.model]
            if modelos_audit:
                prompt_auditoria = (
                    f"{_montar_prompt_anuncio(anuncio)}\n\n"
                    f"AUDITORIA VISUAL OBRIGATÓRIA (2ª CONFERÊNCIA):\n"
                    f"A triagem inicial aprovou este anúncio (revenda estimada R$ {resultado.valor_revenda_estimado:.2f}). "
                    f"Olhe com extremo cuidado todas as fotos anexadas para confirmar:\n"
                    f"1) Se for 3DS/3DS XL: verifique os botões SELECT/HOME/START, o botão POWER, o C-Stick e gatilhos ZL/ZR "
                    f"para ter certeza absoluta entre Old vs New (nunca confie em texto escrito na case/bolsa).\n"
                    f"2) Quais jogos físicos ou acessórios reais aparecem nas fotos e se há qualquer defeito visual/pegadinha.\n"
                    f"3) Verifique se os jogos físicos pontuados realmente possuem CAIXA/CAPA ORIGINAL nas fotos (se forem cartuchos/discos loose sem caixa, zere para R$ 0) e garanta que R4, HD externo, pendrives, capas/cases e acessórios baratos estejam com R$ 0."
                )
                conteudos_audit: list[Any] = [prompt_auditoria] + conteudos[1:]
                try:
                    logger.info(
                        "   🔎 Executando 2ª conferência visual (%s) no anúncio aprovado %s...",
                        modelos_audit[0],
                        anuncio.ad_id,
                    )
                    final_res = self._chamar_modelos(
                        client=self.audit_client,
                        conteudos=conteudos_audit,
                        config_ia=config_ia,
                        modelos=modelos_audit,
                        anuncio=anuncio,
                        silenciar_log_fallback=True,
                    )
                except Exception as exc:
                    logger.warning(
                        "   ⚠️ Auditoria visual indisponível no momento (%s); mantendo resultado da 1ª análise.",
                        str(exc)[:120],
                    )

        texto_ad = f"{anuncio.titulo or ''} {anuncio.descricao or ''}".lower()
        eh_familia_ds = bool(re.search(r"\b(3ds|2ds)\b", texto_ad))
        if eh_familia_ds and final_res.itens_identificados:
            tem_new_texto = bool(re.search(r"\bnew\b", texto_ad))
            tem_xl_texto = bool(re.search(r"\b(xl|ll)\b", texto_ad))
            tem_2ds_texto = bool(re.search(r"\b2ds\b", texto_ad)) and not bool(re.search(r"\b3ds\b", texto_ad))
            eh_old_explicito = bool(re.search(r"\bold\b", (anuncio.titulo or "").lower())) and not bool(
                re.search(r"\bnew\b", (anuncio.titulo or "").lower())
            )

            # Verifica se algum item identificado promoveu o console para New ou XL sem respaldo no texto
            delta_total = 0.0
            itens_corrigidos: list[str] = []
            motivos_trava: list[str] = []

            for item in final_res.itens_identificados:
                it_low = item.lower()
                is_console_item = any(k in it_low for k in ("3ds", "2ds")) and not any(
                    k in it_low for k in ("jogo", "cartucho", "mídia física", "midia fisica", "carregador", "cabo", "caneta", "case")
                )
                if not is_console_item:
                    itens_corrigidos.append(item)
                    continue

                m_val = re.search(r"r\$\s*([0-9]+(?:\.[0-9]{3})*(?:,[0-9]{1,2}|\.[0-9]{1,2})?)", it_low)
                val_item = 0.0
                if m_val:
                    raw_v = m_val.group(1)
                    if "," in raw_v:
                        raw_v = raw_v.replace(".", "").replace(",", ".")
                    try:
                        val_item = float(raw_v)
                    except ValueError:
                        val_item = 0.0

                ia_disse_new = bool(re.search(r"\bnew\b", it_low))
                ia_disse_xl = bool(re.search(r"\b(xl|ll)\b", it_low))

                promoveu_new = ia_disse_new and (not tem_new_texto or eh_old_explicito)
                promoveu_xl = ia_disse_xl and (not tem_xl_texto)

                if (promoveu_new or promoveu_xl) and not final_res.edicao_limitada:
                    if tem_2ds_texto and not tem_xl_texto:
                        teto, nome_real = 1000.0, "Nintendo 2DS padrão"
                    elif tem_xl_texto:
                        teto, nome_real = 1500.0, "Nintendo 3DS XL (Old)"
                    else:
                        teto, nome_real = 1000.0, "Nintendo 3DS Old (normal)"

                    if val_item > teto:
                        delta_total += (val_item - teto)
                        itens_corrigidos.append(f"{nome_real} (R$ {teto:.0f}) [corrigido pelo texto]")
                        motivos_trava.append(f"'{item}' -> {nome_real} (R$ {teto:.0f})")
                        continue
                itens_corrigidos.append(item)

            if delta_total > 0:
                final_res.itens_identificados = itens_corrigidos
                final_res.valor_revenda_estimado = max(0.0, round(final_res.valor_revenda_estimado - delta_total, 2))
                final_res.resumo_analise = (
                    f"[TRAVA MODELO 3DS/2DS] Ajustado pelo texto do anúncio ({'; '.join(motivos_trava)}). "
                    + final_res.resumo_analise
                )
                sem_taxa = (not anuncio.aceita_olx_pay) and eh_retirada_permitida(
                    anuncio.localizacao, anuncio.url
                )
                final_res = self._aplicar_trava_matematica(
                    final_res, anuncio.preco, sem_taxa_olx=sem_taxa
                )

        final_res = self._zerar_itens_sem_valor_separado(final_res, anuncio)

        if final_res.itens_fora_da_tabela:
            adicionados = registrar_itens_fora_tabela(final_res.itens_fora_da_tabela)
            if adicionados:
                logger.info(
                    "   📝 Novo(s) item(ns) sem valor adicionado(s) em config.py: %s",
                    ", ".join(adicionados),
                )

        return final_res
