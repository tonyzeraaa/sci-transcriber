<p align="center">
  <img src="assets/logo.svg" width="76" height="76" alt="Sci-Transcriber logo" />
</p>

<h1 align="center">Sci-Transcriber</h1>

<p align="center">
  <strong>Plugin científico multimodal (MCP + Painel Visual Studio + Motor Camaleão)</strong><br/>
  Transcreve, traduz e extrai figuras, fórmulas em LaTeX, tabelas em CSV, fichamentos e BibTeX de PDFs digitais ou escaneados — rodando leve na CPU local, sem nenhuma chave de API embutida.
</p>

---

## O que você precisa fazer para começar (Passo a Passo)

> **Tempo estimado:** ~3 minutos (feito apenas 1 vez no computador).  
> **Custo:** zero chaves de API extras — o plugin usa o modelo de IA que você já tem no **Antigravity**, **Claude**, **Codex** ou **Cursor**.

### Passo 1 — Verificar se você tem Python 3.10+
Abra o terminal (**PowerShell** no Windows ou **Terminal** no macOS/Linux) e teste:
- **Windows:** `py --version`
- **macOS / Linux:** `python3 --version`

Se aparecer Python **3.10 ou superior**, vá direto ao Passo 2.  
Se não tiver Python instalado, baixe em https://www.python.org/downloads/ *(no instalador do Windows, marque a caixa **"Add Python to PATH"**)*.

> **Navegador para gerar PDF:** no Windows 10/11 o **Microsoft Edge** já vem instalado e funciona automaticamente (Google Chrome/Chromium também funcionam).

---

### Passo 2 — Instalar as bibliotecas locais (1 único comando)
Essas bibliotecas fazem todo o trabalho pesado na sua CPU (leitura do PDF, recorte de figuras em 300 DPI, detecção de tabelas e montagem do PDF final):

**Windows (PowerShell):**
```powershell
py -m pip install pymupdf opencv-python-headless numpy pillow markdown
```

**macOS / Linux:**
```bash
python3 -m pip install pymupdf opencv-python-headless numpy pillow markdown
```

*(Opcional apenas para PDFs escaneados no macOS/Linux: instale `tesseract` via `brew install tesseract` ou `sudo apt install tesseract-ocr`. No Windows, o OCR nativo do sistema já funciona sem instalar nada!)*

---

### Passo 3 — Instalar o Plugin no seu aplicativo de IA

#### Opção A — Antigravity *(Recomendado — inclui o Painel Visual Sci-Transcriber Studio)*

**Com Git (recomendado — facilita atualizar depois):**
- **Windows (PowerShell):**
  ```powershell
  git clone https://github.com/tonyzeraaa/sci-transcriber.git "$env:USERPROFILE\.gemini\config\plugins\sci-transcriber"
  ```
- **macOS / Linux:**
  ```bash
  git clone https://github.com/tonyzeraaa/sci-transcriber.git ~/.gemini/config/plugins/sci-transcriber
  ```

**Sem Git (baixando ZIP pelo navegador):**
1. Clique no botão verde **`<> Code`** aqui no topo do GitHub → **`Download ZIP`**.
2. Extraia o ZIP e renomeie a pasta extraída de `sci-transcriber-main` para **`sci-transcriber`**.
3. Mova essa pasta para:
   - **Windows:** `C:\Users\<SeuUsuario>\.gemini\config\plugins\sci-transcriber`
   - **macOS / Linux:** `~/.gemini/config/plugins/sci-transcriber`

> **Pronto!** O Antigravity reconhece o plugin automaticamente (não precisa instalar Node.js nem reiniciar).

#### Opção B — Outras ferramentas (Claude Code, Claude Desktop, Codex CLI, Cursor)
> *Observação:* nessas ferramentas é necessário ter o **Node.js** instalado (`https://nodejs.org/`).

1. Clone ou baixe este repositório em uma pasta fixa do seu computador (ex.: `C:\ferramentas\sci-transcriber` ou `~/sci-transcriber`).
2. Adicione o servidor MCP conforme a sua ferramenta:
   - **Claude Desktop** (`claude_desktop_config.json`):
     ```json
     {
       "mcpServers": {
         "sci_transcriber_mcp": {
           "command": "node",
           "args": ["/caminho/para/sci-transcriber/bin/launch_mcp.cjs"]
         }
       }
     }
     ```
   - **Claude Code**: o repositório já traz `.mcp.json` e `skills/sci-transcriber/SKILL.md` prontos para carregar como plugin.
   - **Codex CLI** (`~/.codex/config.toml`):
     ```toml
     [mcp_servers.sci_transcriber_mcp]
     command = "node"
     args = ["/caminho/para/sci-transcriber/bin/launch_mcp.cjs"]
     ```
   - **Cursor** (`.cursor/mcp.json`):
     ```json
     {
       "mcpServers": {
         "sci_transcriber_mcp": {
           "command": "node",
           "args": ["/caminho/para/sci-transcriber/bin/launch_mcp.cjs"]
         }
       }
     }
     ```

---

### Passo 4 — Como usar no dia a dia

Coloque o(s) PDF(s) na pasta do seu projeto (por exemplo, dentro de uma pasta `input/` ou na raiz do workspace) e escolha como prefere operar:

#### 1) Pelo Painel Visual **Sci-Transcriber Studio** *(no Antigravity)*
- **Para iniciar em 1 clique (recomendado):** abra uma conversa e clique no botão **`+`** do painel lateral direito → **`Sci-Transcriber`** (ou digite no chat: *"Abra o painel Sci-Transcriber Studio"*).
- **Pela barra lateral esquerda (`Sci-Transcriber`):** também abre o painel completo; nos modos de extração local (*Só Figuras* e *Tabelas → CSV*) roda na hora com **0 tokens**, e nos modos com IA basta clicar em **Copiar Comando** e colar em **`+ New Conversation`**.
- Dentro do painel:
  1. Clique em **📁 Escolher PDF...** para selecionar qualquer arquivo PDF do seu computador (ou escolha na lista automática da pasta).
  2. Veja o **Raio-X do Motor Camaleão** e escolha o modo desejado, idioma de saída, páginas/capítulos e glossário.
  3. Clique em **▶ Iniciar Transcrição no Chat** *(ou **⚡ Extrair Agora** nos modos locais)*.

#### 2) Direto pelo Chat (exemplos prontos para copiar)
- **Traduzir artigo/manual preservando o layout original:**
  > *"Traduza `input/artigo.pdf` para português do Brasil mantendo o layout original."*
- **Traduzir livro grande por capítulos (paralelo com retomada automática):**
  > *"Planeje `input/livro.pdf` e traduza os capítulos 1 a 3 para PT-BR, gerando depois o PDF consolidado com sumário clicável."*
- **Extrair apenas figuras em alta resolução (300 DPI, zero tokens de IA):**
  > *"Extraia apenas as figuras em 300 DPI de `input/artigo.pdf` e gere o catálogo em PDF."*
- **Gerar Folha de Fórmulas em PDF e `.tex` (Overleaf):**
  > *"Extraia todas as equações de `input/artigo.pdf` em uma folha de fórmulas com explicação das variáveis e exporte também em `.tex`."*
- **Extrair tabelas para Excel / Python (`.csv`):**
  > *"Extraia as tabelas de `input/artigo.pdf` para CSV com separador ponto e vírgula."*
- **Fazer fichamento técnico rápido (*Paper Digest*):**
  > *"Faça um fichamento técnico em português de `input/artigo.pdf` incluindo as equações-chave e as figuras principais."*
- **Extrair referências em BibTeX + Glossário:**
  > *"Extraia todas as referências de `input/artigo.pdf` em BibTeX (`referencias.bib`) e monte o glossário técnico."*

---

## Onde ficam os arquivos gerados?

Tudo é salvo organizadamente em `output/<nome-do-pdf>/` dentro do seu workspace:

| Modo | Arquivos gerados |
| :--- | :--- |
| **1. Documento Completo** | `<doc>.md`, `<doc>.pdf`, `assets/` (figuras 300 DPI). Para livros: `chapters/`, `checkpoint.json`, `<livro>_completo.md` e `<livro>_completo.pdf` (com Capa, Sumário clicável e Bookmarks). |
| **2. Só Figuras (300 DPI)** | `assets/` + `figuras.md` + `figuras.pdf`. |
| **3. Folha de Fórmulas** | `formulas.md` + `formulas.pdf` + **`formulas.tex`** (pronto para Overleaf/`pdflatex`). |
| **4. Tabelas → CSV** | `tables/tabela_*.csv` (UTF-8-BOM para Excel/Python/Origin) + `tabelas.md`. |
| **5. Fichamento Técnico** | `fichamento.md` + `fichamento.pdf` (com figuras principais embutidas). |
| **6. BibTeX + Glossário** | `referencias.bib` + `glossary.json` (e glossário compartilhado do laboratório). |

---

## Motor Camaleão — Layouts Suportados Automaticamente

O analisador local mede a geometria física, colunas, tipografia e cores do PDF original e aplica o layout correspondente:
- **`ieee-2col` / `paper-2col`**: artigos científicos em 2 colunas com *Abstract* em largura total e referências compactas;
- **`paper-1col`**: preprints, ArXiv, dissertações e teses;
- **`book`**: livros técnicos/acadêmicos com recuo de 1ª linha e tabelas `booktabs`;
- **`prose`**: texto corrido / leitura limpa;
- **`manual` / `datasheet`**: manuais técnicos, guias do operador e datasheets com caixas de alerta e ícones inline;
- **`report`**: relatórios técnicos e listas de exercícios;
- **`slides` / `slides-handout`**: apresentações em PDF paisagem (16:9 / 4:3) mantidas slide a slide ou convertidas em apostila vertical.

---

## Como atualizar o plugin no futuro

Se você instalou via `git clone`, basta rodar:
- **Windows (PowerShell):**
  ```powershell
  git -C "$env:USERPROFILE\.gemini\config\plugins\sci-transcriber" pull
  ```
- **macOS / Linux:**
  ```bash
  git -C ~/.gemini/config/plugins/sci-transcriber pull
  ```

---

## Solução Rápida de Problemas (FAQ)

- **O painel mostra "Deps Pendentes" em vermelho:** rode o comando do Passo 2 (`py -m pip install pymupdf opencv-python-headless numpy pillow markdown`) e reabra o painel.
- **"Python não encontrado" no Windows:** instale o Python em https://www.python.org/downloads/ (evite o atalho vazio da Microsoft Store) e reinicie o Antigravity.
- **Quero manter certos termos técnicos em inglês na tradução (ex.: *chief ray*, *chirp*, *backpropagation*):** cadastre esses termos na aba **Glossário** do painel (marcando *"Manter termo no original"*) — eles serão respeitados automaticamente em todos os capítulos.
- **Um livro grande parou no meio:** não precisa recomeçar! O arquivo `checkpoint.json` guarda exatamente quais lotes já terminaram; basta pedir para continuar dos lotes pendentes.

---

## Estrutura do Repositório

```text
sci-transcriber/
├── plugin.json                     # Manifesto oficial do Plugin Antigravity
├── mcp_config.json                 # Config MCP Antigravity (usa agy-node + ${PLUGIN_ROOT})
├── .mcp.json                       # Config MCP Claude Code / cross-agent
├── pyproject.toml                  # Pacote Python e dependências
├── bin/launch_mcp.cjs              # Lançador multiplataforma zero-dependências
├── assets/logo.svg                 # Logo vetorial alto-contraste
├── rules/AGENTS.md                 # Regra de roteamento quando o plugin está ativo
├── skills/sci-transcriber/SKILL.md # Playbook dos 6 modos e Motor Camaleão
├── agents/chapter-worker.md        # Subagente paralelo de lotes/capítulos
└── src/sci_transcriber/
    ├── mcp_server.py               # Servidor MCP Stdio stdlib pura + SEP-1865 MCP App
    ├── analyzer.py                 # Motor Camaleão + inspect_pdf + OCR/OpenCV + --plan
    ├── extractors.py               # Modos 2, 3 (.tex), 4 (.csv) e 6 (BibTeX + Glossário)
    ├── compiler.py                 # Compilador 100% offline KaTeX + Chrome/Edge CDP
    ├── merger.py                   # Consolidador multilíngue com Capa/TOC/Bookmarks
    ├── cropper.py                  # Recorte físico direto do PDF (300+ DPI)
    ├── utils.py                    # Locks OS, JSON atômico, i18n e glossário 2 camadas
    ├── ui/app.html                 # Painel Visual MCP App autocontido (arquivo único)
    └── vendor/katex/               # KaTeX 100% offline empacotado
```
