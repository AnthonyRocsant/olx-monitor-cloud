"""
Configurações centrais do Monitor de Oportunidades OLX + Gemini.

Edite livremente:
- OLX_SEARCH_URLS: links de busca da OLX (sempre ordenados por "Mais recentes" -> sf=1).
- LUCRO_MINIMO: margem mínima bruta desejada na revenda do lote.
- TABELA_PRECOS_REFERENCIA: adicione novas categorias, consoles, controles ou jogos quando quiser.
"""

from __future__ import annotations

import os
from pathlib import Path
from dotenv import load_dotenv

# Carrega variáveis do arquivo .env na pasta do projeto
BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

# ============================================================================
# 1. CREDENCIAIS E VARIÁVEIS DE AMBIENTE (.env)
# ============================================================================
GEMINI_API_KEY: str = os.getenv("GEMINI_API_KEY", "").strip()

GMAIL_USER: str = os.getenv("GMAIL_USER", "").strip()
GMAIL_APP_PASSWORD: str = os.getenv("GMAIL_APP_PASSWORD", "").strip()
GMAIL_TO: list[str] = [
    email.strip()
    for email in os.getenv("GMAIL_TO", GMAIL_USER).split(",")
    if email.strip()
]

SMTP_HOST: str = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT: int = int(os.getenv("SMTP_PORT", "587"))

# Caminho do banco de dados SQLite
DB_PATH: Path = BASE_DIR / "historico_anuncios.db"

# ============================================================================
# 2. PARÂMETROS DE NEGÓCIO E EXECUÇÃO
# ============================================================================
# Lucro líquido mínimo estimado (já descontando Garantia OLX e taxa ML) para aprovar o alerta
LUCRO_MINIMO: float = 100.0

# Taxas de compra e revenda para cálculo do lucro líquido real
TAXA_GARANTIA_OLX_PCT: float = 0.06   # R$ 60,00 a cada R$ 1.000,00 (6%)
TAXA_GARANTIA_OLX_FIXA: float = 5.99  # Taxa fixa da Garantia OLX
TAXA_MERCADO_LIVRE_PCT: float = 0.09  # 9% de comissão sobre o valor de revenda

# Se True, só envia alerta quando o anúncio aceitar OLX Pay / Entrega
# (ou quando for retirada local permitida: estado de SP ou região de Poços de Caldas / Alfenas)
EXIGIR_OLX_PAY_PARA_ALERTA: bool = True

# Canais de alerta ativos (False = desativa envio por e-mail e usa apenas Telegram)
ENVIAR_ALERTA_EMAIL: bool = False


def eh_retirada_permitida(localizacao: str, url: str = "") -> bool:
    """Retorna True se o anúncio for no estado de SP ou região de Poços de Caldas / Alfenas."""
    loc = (localizacao or "").strip().lower()
    u = (url or "").strip().lower()
    if (
        loc.endswith("- sp")
        or loc.endswith(" sp")
        or ", sp" in loc
        or "https://sp.olx.com.br" in u
    ):
        return True
    if any(
        reg in loc or reg.replace(" ", "-") in u
        for reg in ("poços de caldas", "pocos de caldas", "alfenas")
    ):
        return True
    return False

# Preço mínimo do anúncio na OLX (ignora jogos avulsos, cabos e acessórios baratos antes da IA)
PRECO_MINIMO: float = 300.0

# Limite máximo de páginas internas abertas por ciclo (evita rajadas que acionam bloqueio da OLX)
MAX_DETALHES_POR_CICLO: int = 12

# Intervalo base entre varreduras completas (240s = 4 minutos) + variação aleatória (±30s)
INTERVALO_SEGUNDOS: int = 240
VARIACAO_SEGUNDOS: int = 30

# Quantidade máxima dos anúncios mais recentes verificados por URL em cada ciclo
# (Evita estourar a cota gratuita por minuto do Gemini na primeira execução)
MAX_ANUNCIOS_POR_BUSCA: int = 15

# Pausa (em segundos) entre chamadas seguidas para a API do Gemini (proteção de Rate Limit RPM)
PAUSA_ENTRE_ANALISES_IA: float = 4.5

# ============================================================================
# 3. CONFIGURAÇÕES DA IA (GOOGLE GEMINI)
# ============================================================================
GEMINI_MODEL: str = "gemini-3.5-flash-lite"

# Se True, baixa as fotos principais do anúncio e envia junto com o texto para o Gemini
# identificar jogos físicos, controles extras ou estado visual que o vendedor não escreveu.
ANALISAR_FOTOS_IA: bool = True
MAX_FOTOS_POR_ANUNCIO: int = 5

# ============================================================================
# 4. CONFIGURAÇÕES DO NAVEGADOR (PLAYWRIGHT)
# ============================================================================
# Em Windows:
# - True: roda em segundo plano sem abrir janela na tela (usa modo headless moderno).
# - False: abre a janela visível do Chromium (útil para depurar caso a OLX exiba bloqueio).
HEADLESS: bool = True
TIMEOUT_PAGINA_MS: int = 35_000

# ============================================================================
# 5. URLS DE BUSCA NA OLX (BRASIL TODO - ORDENADAS POR "MAIS RECENTES" -> sf=1)
# ============================================================================
# Dica: Para adicionar novas buscas, faça a pesquisa no site da OLX, mude a ordenação
# para "Mais recentes" (parâmetro sf=1 na URL) e cole o link abaixo.
OLX_SEARCH_URLS: list[str] = [
    # Linha Nintendo Wii
    "https://www.olx.com.br/brasil?q=nintendo+wii&sf=1&ps=300",
    # Linha Nintendo Wii U
    "https://www.olx.com.br/brasil?q=wii%20u&sf=1",

    # Família Nintendo 3DS / 2DS
    "https://www.olx.com.br/brasil?q=nintendo%203ds&sf=1",
    "https://www.olx.com.br/brasil?q=nintendo%202ds&sf=1",
]

# ============================================================================
# 6. TABELA DE PREÇOS DE REFERÊNCIA (REVENDA RÁPIDA / GIRO RÁPIDO)
# ============================================================================
# Você pode alterar valores existentes ou adicionar novas categorias e itens livremente!
# Basta manter o formato "Nome do Item": "Preço ou faixa em R$ (observação opcional)".
TABELA_PRECOS_REFERENCIA: dict[str, dict[str, str | float]] = {
    "Nintendo Wii U": {
        "Console Wii U 32GB/8GB completo com GamePad original e cabos (bloqueado ou desbloqueado)": "R$ 950",
        "Console Wii U (apenas a central/aparelho + fonte, sem GamePad)": "R$ 300 a R$ 380",
        "Console Wii U 32GB/8GB completo com GamePad original e cabos Edição Zelda (bloqueado ou desbloqueado)": "R$ 1500",
        "Console Wii U 32GB/8GB completo com GamePad original e cabos Edição Zelda (bloqueado ou desbloqueado)(Com Caixa)": "R$ 2500",
        "Wii U GamePad avulso original funcionando (tela e botões 100%)": "R$400",
        "Wii U Pro Controller original": "R$ 150",
        "Wii Motion Branco Original (sem motion plus)": "R$100",
        "Wii Motion Plus (Inside) Original": "R$170",
        "Wii Motion Plus (Inside) Mario Original (Sem Caixa)": "R$500",
        "Wii Motion Plus (Inside) Peach Original (Sem caixa)": "R$500",
        "Wii Motion Plus (Inside) Peach Original (Sem caixa)": "R$500",
        "Controle Wii Motion Plus (Inside) Original": "R$170",
        "Wii Motion Plus (Inside) Mario Original (Com Caixa)": "R$650",
        "Wii Motion Plus (Inside) Peach Original (Com caixa)": "R$650",
        "Nunchuck Wii (Original)": "R$ 60",
        "Jogos físicos originais Wii U comuns": "R$ 60 cada",
        "Exeção 1: Zelda Breath of the wild (BOTW)": "R$300 cada",
        "Exeção 2: Zelda Twilight Princess WII U ": "R$900 cada",
        "Exeção 3: Zelda Wind Waker WII U": "R$230 cada",
        "Exeção 4: Yoshi Wolly World WII U": "250 cada",
        "Adaptador Wii Motion Plus (Inside) Original": "R$50",
           },
   
    
    "Família Nintendo 2DS / 3DS": {
        "Nintendo 3DS Old (clássico) funcionando perfeitamente": "R$ 1000",
        "Nintendo 3DS XL (Old) funcionando perfeitamente": "R$ 1500",
        "New Nintendo 2DS XL funcionando perfeitamente (Com Caixa)": "R$ 2500",
        "New Nintendo 3DS XL funcionando perfeitamente ": "R$ 2250",
        "New Nintendo 3DS XL Galaxy (com Caixa e Manuais)": "R$ 3500",
        "Console Nintendo 3DS XL Edição Pokémon X & Y completo com carregador (bloqueado ou desbloqueado)": "R$ 2000",
        "Console Nintendo 3DS XL Edição Pokémon X & Y na caixa / CIB": "R$ 3000",
        "Console Nintendo 3DS XL Edição Super Smash Bros. completo com carregador (bloqueado ou desbloqueado)": "R$ 2000",
        "Console Nintendo 3DS XL Edição Super Smash Bros. na caixa / CIB": "R$ 2800",
        "Console Nintendo 3DS XL Edição Mario & Luigi Dream Team completo com carregador (bloqueado ou desbloqueado)": "R$ 1500",
        "Console Nintendo 3DS XL Edição Mario & Luigi Dream Team na caixa / CIB": "R$ 2000",
        "Console Nintendo 2DS (modelo padrão) completo com carregador (bloqueado ou desbloqueado)": "R$ 1000",
        "Console Nintendo 2DS (modelo padrão) na caixa / CIB": "R$ 900",
        "Console familia 3ds/2ds edição limitada que não esta na lista": "R$ 3000",
        "Jogos físicos originais DS/3DS franquia Pokémon (X, Y, Sun, Moon, Omega Ruby, Alpha Sapphire)": "R$ 140 a R$ 600 cada",
        "Jogos físicos originais DS Pokémon clássicos (HeartGold, SoulSilver, Platinum, Black/White 1 e 2) originais": "R$ 300 a R$ 1000 cada",
    },
    "Nintendo Wii": {
        "Wii completo": "R$ 300",
        "Controles (Wii Remote / Motion Plus / Nunchuck)": "Usar os mesmos valores da lista do Wii U",
    },
    "Itens Novos (Preencher Valor)": {
        'Assassins Creed III': "PREENCHER",
        'Lego Movie Videogame': "PREENCHER",
        'Just Dance 2014': "PREENCHER",
        'Bob Esponja Robotic Revenge': "PREENCHER",
        'Injustice Gods Among Us': "PREENCHER",
        'Minecraft Wii U Edition': "PREENCHER",
        'Pac-Man and the Ghostly Adventures 2': "PREENCHER",
        'Lego City Undercover': "PREENCHER",
        'Transformers Rise of the Dark Spark': "PREENCHER",
        'Bateria Guitar Hero': "1000",
        'Guitarra Guitar Hero': "500",
        'Wii Balance Board': "PREENCHER",
        "Jogo Kirby's Epic Yarn": "150",
        'Jogo Wii Fit Plus': "PREENCHER",
        'Jogo Wii Play': "PREENCHER",
        'Jogo EA Sports Active': "PREENCHER",
        'Jogo Ghost Recon Shadow Wars 3DS': "PREENCHER",
        'Jogos japoneses de Wii (9 unidades)': "PREENCHER",
        'Jogo Toy Story 3 mídia física': "PREENCHER",
        'Jogo Starfox 64 3D': "PREENCHER",
        'Jogo Zelda A Link Between Worlds': "PREENCHER",
        'Jogo Monster Hunter 3 Ultimate': "PREENCHER",
        'Jogo Carros 2': "PREENCHER",
        'Jogo Wii Sports': "PREENCHER",
        'Jogo Ratatouille': "PREENCHER",
        'Jogo New Super Mario Bros. 2': "PREENCHER",
        'Jogo Super Smash Bros 3DS': "PREENCHER",
        'Jogo Lego Avengers 3DS': "PREENCHER",
        'Jogo Harry Potter DS/3DS': "PREENCHER",
        'Jogo Super Mario 3D Land 3DS': "PREENCHER",
        'Jogo LEGO City Undercover 3DS': "PREENCHER",
        'Jogo Adventure Time 3DS': "PREENCHER",
        'Yokai Watch 3DS': "PREENCHER",
        'Mario Kart 7 3DS': "PREENCHER",
        'Luigis Mansion Dark Moon 3DS': "PREENCHER",
        'Batman DS': "PREENCHER",
        'Lego Star Wars Complete Saga DS': "PREENCHER",
        'Lego Battles DS': "PREENCHER",
        'Mario Kart DS': "PREENCHER",
        'New Super Mario Bros DS': "PREENCHER",
        'Lego Star Wars III DS': "PREENCHER",
        'Plants vs Zombies DS': "PREENCHER",
        'Kung Fu Panda DS': "PREENCHER",
        'Cars 2 DS': "PREENCHER",
        'Phineas and Ferb 2DS': "PREENCHER",
        'Lego Batman 2 DS': "PREENCHER",
        'Digging for Dinosaurs DS': "PREENCHER",
        'Harry Potter DS': "PREENCHER",
        "Jogo Poochy & Yoshi's Woolly World 3DS": "PREENCHER",
        'Wii Balance Board com jogo Wii Fit': "PREENCHER",
        'Nintendo DS Lite': "PREENCHER",
        'Mario Tennis Open': "PREENCHER",
        'Raving Rabbids Travel': "PREENCHER",
        'Jogo Spider-Man 2 DS': "PREENCHER",
        'Jogo Transformers Decepticons DS': "PREENCHER",
        'Jogo Lego Marvel Super Heroes Universe in Peril DS': "PREENCHER",
        'Jogo Mario Kart Wii': "PREENCHER",
        'Jogo Donkey Kong Jet Race': "PREENCHER",
        'Jogo Disney Epic Mickey': "PREENCHER",
        'Jogo Worms A Space Oddity': "PREENCHER",
        'Jogo Up': "PREENCHER",
        'Jogo Guitar Hero III Legends of Rock': "PREENCHER",
        'Dragon Quest Monsters: Joker Nintendo DS': "PREENCHER",
        'Pac-Man & Galaga Dimensions 3DS': "PREENCHER",
        'Spy Hunter 3DS': "PREENCHER",
        'Pizza Delivery Boy': "PREENCHER",
        'High School Musical 3 Dance': "PREENCHER",
        'Disney Sing It High School Musical': "PREENCHER",
        'Disney Sing It Party Hits': "PREENCHER",
        'WWE SmackDown vs Raw 2010': "PREENCHER",
        'Ultimate Party Challenge': "PREENCHER",
        'FIFA Soccer 10': "PREENCHER",
        'Just Dance': "PREENCHER",
        'Club Penguin Game Day': "PREENCHER",
        'Batman Arkham Origins Blackgate': "PREENCHER",
        'Jogo Disney Tangled Wii': "PREENCHER",
        'Jogo Just Dance 3 Wii': "PREENCHER",
        'Jogo We Sing Pop Wii': "PREENCHER",
        'Console Nintendo DSi XL': "PREENCHER",
        'Jogo Lego Indiana Jones DS': "PREENCHER",
        'Super Mario Collection Special Pack Wii': "PREENCHER",
        'Amiibo Yarn Poochy': "PREENCHER",
        'Star Fox Guard Wii U': "PREENCHER",
        'Jogo Pokémon Ranger: Guardian Signs DS': "PREENCHER",
        'Spy Hunter DS/3DS': "PREENCHER",
        'Lego City Undercover Wii U': "PREENCHER",
        'Controle Nintendo 64': "PREENCHER",
        'Wii Sports Club': "PREENCHER",
        'Console Nintendo Wii Mini avulso': "PREENCHER",
        'Nintendo 2DS Edição Zelda Ocarina of Time CIB': "PREENCHER",
        'Kirby and the Rainbow Curse': "400",
        'Cars 2 3DS': "PREENCHER",
        'Jogo Batman Arkham Origins Wii U': "PREENCHER",
        'Wii Classic Controller': "100",
        'Jogo Animal Crossing: City Folk Wii': "PREENCHER",
        'Jogo Wii Sports Resort Wii': "PREENCHER",
        'Jogo Go Vacation Wii': "PREENCHER",
        'Jogo Hello Kitty Seasons Wii': "PREENCHER",
        'Metal Gear Solid 3D': "PREENCHER",
        "Jogo Surf's Up": "PREENCHER",
        'Jogo Red Steel': "PREENCHER",
        'Jogo Need for Speed ProStreet': "PREENCHER",
        'Jogo Dragon Ball Z Budokai Tenkaichi 2': "350",
        'Jogo World Series of Poker': "PREENCHER",
        'Call of Duty DS': "PREENCHER",
        'Zumba Fitness jogo físico': "PREENCHER",
        'Zumba Fitness 2 jogo físico': "PREENCHER",
        'Jogo PES 2011 Wii': "PREENCHER",
        'Jogo Star Wars The Clone Wars Lightsaber Duels Wii': "PREENCHER",
        'The Legend of Zelda: A Link Between Worlds 3DS': "PREENCHER",
        'Jogo Donkey Kong Country Returns 3D 3DS': "PREENCHER",
        'Amiibo Ganondorf Super Smash Bros.': "PREENCHER",
        'Jogo Zelda Skyward Sword Wii': "PREENCHER",
        'Wii Classic Controller branco original': "100",
        'Wii Classic Controller preto original': "100",
        'Bayonetta 2 Wii U': "PREENCHER",
        'Pikmin 3 Wii U': "PREENCHER",
        'Splatoon Wii U': "PREENCHER",
        'ZombiU Wii U': "PREENCHER",
        'Just Dance 2014 Wii U': "PREENCHER",
        'Zumba Fitness World Party Wii U': "PREENCHER",
        'FIFA Soccer 13 Wii U': "PREENCHER",
        'Just Dance 4 Wii U': "PREENCHER",
        'Madden NFL 13 Wii U': "PREENCHER",
        "Jogo Luigi's Mansion: Dark Moon 3DS CIB": "PREENCHER",
        'Controle de Game Cube original': "PREENCHER",
        'Nintendo DSi XL': "PREENCHER",
        'Nintendogs Chihuahua & Friends DS': "PREENCHER",
        'Pokemon Black Version DS': "PREENCHER",
        'Super Paper Mario': "PREENCHER",
        'Red Steel': "PREENCHER",
        'Trauma Center Second Opinion': "PREENCHER",
        'Dragon Quest Swords': "PREENCHER",
        "Final Fantasy Fables Chocobo's Dungeon": "PREENCHER",
        'Mario Party 8': "200",
        'Nintendo Switch V2': "PREENCHER",
        'Dock Nintendo Switch': "PREENCHER",
        'Paper Mario Color Splash Wii U': "350",
        'Mario Party Island Tour': "PREENCHER",
        'Brain Age Concentration Training': "PREENCHER",
        "Luigi's Mansion Dark Moon": "PREENCHER",
        'The Legend of Zelda Twilight Princess HD': "PREENCHER",
        'The Sims 2: Castaway': "PREENCHER",
        'MySims': "PREENCHER",
        "The Legend of Zelda Link's Crossbow Training": "PREENCHER",
        'Wii Pro Controller original': "PREENCHER",
        'Jogo Mario Kart 7 3DS': "PREENCHER",
        'Jogo The Golden Compass DS': "PREENCHER",
        'Jogo Spider-Man Web of Shadows Wii': "PREENCHER",
        "Jogo Cruis'n Wii": "PREENCHER",
        'Jogo Dance Dance Revolution Hottest Party Wii': "PREENCHER",
        'Jogo Heatseeker Wii': "PREENCHER",
        'Jogo Target Terror Wii': "PREENCHER",
        'Jogo Indianapolis 500 Legends Wii': "PREENCHER",
        'Jogo Top Spin 3 Wii': "PREENCHER",
        'Jogo NBA Live Wii': "PREENCHER",
        'Wii Classic Controller original': "PREENCHER",
        'Jogo Nintendogs + Cats': "PREENCHER",
        'Jogo Wii Fit': "PREENCHER",
        'Jogo Phineas and Ferb 2D Dimension': "PREENCHER",
        'Console Nintendo DS Lite': "PREENCHER",
        'Pokémon Omega Ruby': "PREENCHER",
        'Jogo Shovel Knight Wii U': "PREENCHER",
        'Amiibo Young Link Smash Bros': "PREENCHER",
        'Amiibo Link Smash Bros': "PREENCHER",
        'Amiibo Ganondorf Smash Bros': "PREENCHER",
        'PlayStation 2 Slim com controle': "PREENCHER",
        'Wii Balance Board original': "PREENCHER",
        'Jogo Wii Sports Resort': "PREENCHER",
        'Jogo Monster Hunter 4 Wii U/3DS': "PREENCHER",
        'Jogo Hannah Montana Spotlight World Wii': "PREENCHER",
        'Jogo Chibi-Robo!: Zip Lash': "PREENCHER",
        'Nintendo DSi XL rosa': "PREENCHER",
        'New Nintendo 2DS LL Edição Dragon Quest Metal Slime': "PREENCHER",
        'The Legend of Zelda Breath of the Wild Wii U': "PREENCHER",
        # [AUTO_ITENS_NOVOS]
    },
}
_ITENS_BASICOS_IGNORAR = (
    "r4", "flashcard", "dstwo", "sky3ds",
    "hd externo", "hd interno", "hd ", "ssd", "pendrive", "pen drive",
    "cartão sd", "cartao sd", "microsd", "micro sd", "sd card",
    "cartão de memória", "cartao de memoria", "mx4sio", "sd2vita",
    "cabo", "carregador", "fonte", "stylus", "caneta", "case", "capa", "bolsa", "bag",
    "película", "pelicula", "grip", "suporte", "base suporte", "volante", "wii wheel",
    "zapper", "adaptador", "wii2hdmi", "wii 2 hdmi", "wii to hdmi",
    "barra sensor", "barra de sensor", "sensor bar", "microfone", "cinto", "tapete",
    "acessório", "acessorio", "silicone", "acrílico", "acrilico", "tpu",
    "caixa", "manual", "manuais",
    "loose", "sem caixa", "sem capa", "só o cartucho", "so o cartucho",
    "cartucho solto", "cartucho avulso", "só o disco", "so o disco",
    "paralelo", "genérico", "generico", "gravado", "pirata", "repro",
    "defeito", "não liga", "nao liga", "duplicado", "lote de jogos", "adicional",
    "teclado", "mouse", "fone", "batocera",
)


def registrar_itens_fora_tabela(itens: list[str]) -> list[str]:
    """Adiciona em config.py itens relevantes sem valor na tabela para o usuário preencher."""
    if not itens:
        return []
    existentes: set[str] = set()
    for sub in TABELA_PRECOS_REFERENCIA.values():
        if isinstance(sub, dict):
            for k in sub.keys():
                existentes.add(k.strip().lower())

    novos: list[str] = []
    for raw in itens:
        nome = " ".join(str(raw or "").split()).strip(" -•:")
        if not nome or len(nome) < 3:
            continue
        low = nome.lower()
        if any(b in low for b in _ITENS_BASICOS_IGNORAR):
            continue
        if low in existentes:
            continue
        existentes.add(low)
        novos.append(nome[:90])

    if not novos:
        return []

    cfg_path = BASE_DIR / "config.py"
    try:
        conteudo = cfg_path.read_text(encoding="utf-8")
        marcador = "        # [AUTO_ITENS_NOVOS]"
        if marcador not in conteudo:
            return []
        linhas_novas = "".join(f'        {nome!r}: "PREENCHER",\n' for nome in novos)
        novo_conteudo = conteudo.replace(marcador, f"{linhas_novas}{marcador}", 1)
        compile(novo_conteudo, str(cfg_path), "exec")
        cfg_path.write_text(novo_conteudo, encoding="utf-8")
        destino = TABELA_PRECOS_REFERENCIA.setdefault("Itens Novos (Preencher Valor)", {})
        if isinstance(destino, dict):
            for nome in novos:
                destino[nome] = "PREENCHER"
        return novos
    except Exception:
        return []

def formatar_tabela_precos() -> str:
    """Converte o dicionário TABELA_PRECOS_REFERENCIA em texto legível para o prompt da IA."""
    linhas: list[str] = []
    for subcategoria, itens in TABELA_PRECOS_REFERENCIA.items():
        linhas.append(f"### {subcategoria}")
        if isinstance(itens, dict):
            for item, valor in itens.items():
                if isinstance(valor, str) and (not valor.strip() or valor.strip().upper().startswith("PREENCHER")):
                    continue
                if isinstance(valor, (int, float)):
                    linhas.append(f"- {item}: R$ {valor:,.2f}".replace(",", "X").replace(".", ",").replace("X", "."))
                else:
                    linhas.append(f"- {item}: {valor}")
        else:
            linhas.append(f"- {itens}")
        linhas.append("")
    return "\n".join(linhas).strip()
