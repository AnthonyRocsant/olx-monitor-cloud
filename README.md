# 🎮 Monitor de Oportunidades OLX + Google Gemini (Alertas via Gmail)

Sistema completo em Python para monitorar anúncios recém-publicados na OLX Brasil, inspecionar **texto + fotos** com o modelo **`gemini-2.5-flash`** (*Structured Outputs* via Pydantic) e enviar alertas em tempo real por **Gmail (HTML)** sempre que o lucro líquido estimado na revenda avulsa superar **R$ 750,00** (configurável).

---

## 📂 Estrutura do Projeto

```text
olx_monitor/
├── .env.example        # Modelo das chaves de API (Gemini e Gmail)
├── config.py           # URLs da OLX, lucro mínimo, parâmetros e TABELA_PRECOS_REFERENCIA
├── database.py         # Persistência SQLite (historico_anuncios.db) anti-duplicidade
├── scraper.py          # Raspagem Playwright otimizada (filtra antes de abrir cada anúncio)
├── analyzer.py         # Avaliação multimodal (texto + fotos) no Gemini 2.5 Flash
├── notifier.py         # Disparo de alerta HTML rico via Gmail SMTP
├── main.py             # Loop contínuo resiliente e comandos utilitários
└── requirements.txt    # Dependências oficiais
```

---

## 🚀 Passo a Passo de Instalação (Windows / PowerShell)

### 1. Criar ambiente virtual e instalar pacotes
Abra o terminal na pasta `olx_monitor` e execute:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
playwright install chromium
```

### 2. Obter a chave gratuita do Google Gemini (`GEMINI_API_KEY`)
1. Acesse o **Google AI Studio**: https://aistudio.google.com/app/apikey
2. Faça login com sua conta Google e clique em **"Create API key"**.
3. Copie a chave gerada.

### 3. Gerar a "Senha de App" do Gmail (`GMAIL_APP_PASSWORD`)
> **Importante:** O Google não aceita a sua senha comum de login em scripts SMTP. É obrigatório usar uma **Senha de App**.

1. Certifique-se de que a **Verificação em duas etapas (2FA)** está ativa na sua Conta Google: https://myaccount.google.com/security
2. Acesse diretamente a página de **Senhas de app**: https://myaccount.google.com/apppasswords
3. Crie um novo app (ex: `Monitor OLX`) e copie o código de **16 letras** gerado (ex: `abcd efgh ijkl mnop`).

### 4. Configurar o arquivo `.env`
Copie o arquivo `.env.example` para `.env` e preencha suas chaves:

```powershell
Copy-Item .env.example .env
notepad .env
```

---

## ▶️ Como Executar

### 1. Testar se o alerta no Gmail está funcionando
Antes de iniciar o robô, envie um e-mail simulado para a sua caixa de entrada:
```powershell
python main.py --test-email
```

### 2. (Opcional) Aquecer o banco na 1ª vez sem gastar cota da IA
Se quiser registrar os anúncios que já estão no ar agora e analisar apenas os que forem publicados daqui para frente:
```powershell
python main.py --warmup
```

### 3. Iniciar o monitoramento contínuo (a cada ~4 minutos)
```powershell
python main.py
```

Para rodar apenas **uma única varredura** e encerrar:
```powershell
python main.py --once
```

---

## 🛠️ Como Adicionar Novos Consoles, Jogos e Preços

Abra o arquivo `config.py`:

1. **Para adicionar uma nova busca na OLX (`OLX_SEARCH_URLS`):**
   - Pesquise o produto em `olx.com.br`, selecione a ordenação **"Mais recentes"** (confira se `sf=1` aparece na URL) e adicione o link na lista `OLX_SEARCH_URLS`.
2. **Para adicionar novos itens ou alterar valores (`TABELA_PRECOS_REFERENCIA`):**
   - Basta editar os valores atuais ou incluir novas categorias/linhas no dicionário `TABELA_PRECOS_REFERENCIA` (aceita tanto números exatos como `1200` quanto faixas em texto como `"R$ 150 a R$ 200"`):

```python
    "Nintendo Switch": {
        "Switch V2 completo na caixa": "R$ 1.200 a R$ 1.350",
        "Switch OLED completo": 1600,
        "Jogos exclusivos Switch mídia física (Mario, Zelda, Pokémon)": "R$ 170 a R$ 220 cada",
    },
```

3. **Se a OLX pedir verificação ou bloquear em segundo plano:**
   - Altere `HEADLESS: bool = False` no `config.py` para executar com janela visível do Chromium.
