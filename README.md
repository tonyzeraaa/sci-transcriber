# Sci-Transcriber

Plugin Nível 3 (**Skill + Subagente Paralelo + Servidor MCP Local + Painel Visual MCP App**) para transcrição científica de alta fidelidade, tradução técnica, reconstrução automática de layout (**Motor Camaleão**) e extração seletiva a partir de PDFs digitais ou escaneados.

Feito para grupos de pesquisa: **custo zero de API embutida** (usa os modelos já disponíveis na ferramenta de IA do usuário), roda leve em notebooks modestos (CPU local + KaTeX offline + Chrome/Edge já instalado) e mantém toda a lógica em um núcleo Python limpo pronto também para evoluir para um futuro app desktop `.exe` (BYOK).

---

## O que o Plugin Faz

### Motor Camaleão (Identificação e Reconstrução Automática de Layout)
Antes de gastar qualquer token de IA, o `inspect_pdf` faz um Raio-X estrutural do PDF em milissegundos e configura automaticamente:
- **Gênero e layout**: `ieee-2col`, `paper-2col`, `paper-1col`, `book`, `prose`, `manual`, `datasheet`, `report`, `slides` (16:9 / 4:3 horizontal) e `slides-handout` (apostila vertical);
- **Geometria real**: tamanho físico da página (`A4`, `Letter`, formato livro, paisagem), margens, largura dinâmica de figuras e tipografia predominante (serifada vs. sem serifa);
- **Cores inteligentes**: preserva figuras/gráficos coloridos automaticamente e aplica compressão lossless `DeviceGray` em documentos monocromáticos/escaneados P&B.

### 6 Modos de Operação para Pesquisa
1. **Documento Completo Fiel**: transcrição ou tradução técnica completa (com suporte a livros inteiros em lotes paralelos via `checkpoint.json` + Capa/Sumário clicável/Bookmarks).
2. **Apenas Figuras e Diagramas (300 DPI)**: extração instantânea local (zero tokens de IA) gerando `assets/`, `figuras.md` e `figuras.pdf`.
3. **Folha de Fórmulas (*Formula Sheet*)**: extrai apenas páginas matemáticas e gera `formulas.md`, `formulas.pdf` e **`formulas.tex`** pronto para Overleaf.
4. **Tabelas e Dados Numéricos (`.csv` + `.md`)**: estratégia dupla que captura grades e tabelas acadêmicas `booktabs` (sem linhas verticais), exportando `.csv` em `UTF-8-BOM` (`,` ou `;` para Excel/Python/Origin).
5. **Fichamento Técnico (*Paper Digest*)**: resumo estruturado de 2–4 páginas com equações-chave e principais figuras embutidas.
6. **Kit Bibliográfico (`BibTeX` + Glossário)**: gera `referencias.bib` validado e mantém glossário técnico em 2 camadas (glossário global do laboratório + glossário por documento).

---

## Pré-requisitos (PC do Pesquisador)

1. **Python 3.10+** instalado no sistema (`py -3` no Windows ou `python3` no macOS/Linux).
2. **Navegador Chromium** (no Windows 10/11 o **Microsoft Edge** já vem instalado e é detectado automaticamente; Google Chrome/Chromium também funcionam).
3. **Dependências Python** (instalação única):
   ```powershell
   # Windows
   py -m pip install pymupdf opencv-python-headless numpy pillow markdown
   ```
   ```bash
   # macOS / Linux
   python3 -m pip install pymupdf opencv-python-headless numpy pillow markdown
   ```
   *(Opcional para PDFs escaneados em macOS/Linux: instale `tesseract` via `brew install tesseract` ou `apt install tesseract-ocr`. No Windows, o OCR nativo `Windows.Media.Ocr` já funciona sem instalar nada!)*

---

## Instalação por Ferramenta

### 1. Antigravity *(Experiência Completa + Painel Visual Studio)*
Clone o repositório diretamente para o diretório global de plugins do Antigravity:
- **Windows (PowerShell)**:
  ```powershell
  git clone https://github.com/tonyzeraaa/sci-transcriber.git "$env:USERPROFILE\.gemini\config\plugins\sci-transcriber"
  ```
- **macOS / Linux**:
  ```bash
  git clone https://github.com/tonyzeraaa/sci-transcriber.git ~/.gemini/config/plugins/sci-transcriber
  ```

Ou registre localmente dentro de um workspace em `.agents/plugins.json`:
```json
{
  "entries": [
    { "path": ".", "include_only": ["sci-transcriber"] }
  ]
}
```
O plugin carrega automaticamente usando `agy-node` embutido (não exige Node.js global). Você pode abrir o painel interativo pelo menu lateral **`Sci-Transcriber`** ou pedindo no chat: *"Abra o painel Sci-Transcriber Studio"*.

### 2. Claude Code / Claude Desktop
O repositório já inclui `.mcp.json` e `skills/sci-transcriber/SKILL.md`.
- No **Claude Code**, instale a pasta como plugin ou adicione o servidor MCP em `.mcp.json` apontando para `bin/launch_mcp.cjs`.
- No **Claude Desktop**, adicione em `claude_desktop_config.json`:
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

### 3. Codex CLI
Adicione em `~/.codex/config.toml`:
```toml
[mcp_servers.sci_transcriber_mcp]
command = "node"
args = ["/caminho/para/sci-transcriber/bin/launch_mcp.cjs"]
```

### 4. Cursor
Adicione em `.cursor/mcp.json`:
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

## Estrutura do Projeto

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
