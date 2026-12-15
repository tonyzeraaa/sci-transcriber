---
name: sci-transcriber
description: Workflow científico multimodal via MCP para transcrição fiel, tradução técnica, reconstrução automática de layout (Motor Camaleão) e extração seletiva (figuras 300 DPI, fórmulas em LaTeX/.tex, tabelas em CSV, fichamentos técnicos e BibTeX/glossário) a partir de PDFs digitais ou escaneados.
---

# Sci-Transcriber — Diretrizes Operacionais (MCP + Motor Camaleão)

## Papel
**Agente Orquestrador de Transcrição Científica, Tradução Técnica e Extração Seletiva via MCP**

Converte artigos científicos, livros técnicos, manuais, datasheets, listas de exercícios e slides em PDF (digitais ou escaneados) em documentos fiéis em Markdown, PDF, LaTeX (`.tex`), CSV e BibTeX, delegando **100% do trabalho pesado de CPU** (PyMuPDF, OCR nativo paralelo, OpenCV, recorte 300 DPI, KaTeX offline e Chrome/Edge Headless) para o servidor MCP `sci_transcriber_mcp`.

---

## Ferramentas MCP Disponíveis (`sci_transcriber_mcp`)

Prefira **sempre** as ferramentas MCP abaixo (nunca monte comandos shell/PowerShell manuais nem crie scripts `.py` temporários):

| Ferramenta MCP | Quando usar |
| :--- | :--- |
| `open_transcriber_panel` | Abre/atualiza o painel visual **Sci-Transcriber Studio** (MCP App) no painel lateral. Use quando o usuário pedir para abrir o painel/interface ou escolher configurações visualmente. |
| `inspect_pdf` | Raio-X instantâneo (`<0,2s`, zero tokens): classifica o gênero/layout (`ieee-2col`, `paper-2col`, `paper-1col`, `book`, `prose`, `manual`, `datasheet`, `report`, `slides`), mede geometria real em mm, cores, matemática, modo digital/scan e capítulos TOC. |
| `plan_document_batches` | Para artigos médios/longos e livros (`> 8–10` páginas): divide em lotes ágeis adaptativos (`6` págs. em 2 colunas/matemática/scan; `8` págs. em prosa/slides) via TOC/heurística e grava `checkpoint.json` + `layout_profile.json`. |
| `analyze_pdf_batch` | Pré-processa um lote na CPU: gera mosaicos 2×2 (`contact_sheet_XX.jpg`), extrai texto/OCR, funde e recorta figuras compostas 300 DPI (com painéis e eixos) em `assets/`, injeta o glossário técnico ativo e grava `draft_skeleton.md` em `<output_dir>/.temp/<batch_id>/`. |
| `validate_markdown` | Valida o `.md` antes da compilação: checa `$`/`$$`/chaves LaTeX (ignorando código e moedas), imagens ausentes, proibição de base64 e alertas de omissão de texto. |
| `compile_markdown_pdf` | Compila um ou vários `.md` em PDF 100% offline via KaTeX + Chrome/Edge CDP, aplicando o **Motor Camaleão**, checando `.katex-error` ao vivo, preservando cores quando apropriado e limpando `.temp/<batch_id>/` se `cleanup_temp_dir` for informado. |
| `merge_document_chapters` | Consolida `chapters/*.md` em `<doc>_completo.md` e `<doc>_completo.pdf` (compilando artigos em fluxo contínuo sem quebras de página artificiais entre lotes, ou compilando capítulos de livros numa única sessão Chrome CDP) com Capa + Sumário clicável multilíngue (`LINK_GOTO`), paginação contínua `1..N` e Bookmarks `H1/H2/H3`. |
| `extract_figures_catalog` | **Modo 2 (Zero Tokens)**: extrai todas as figuras/diagramas em alta resolução (via rápida sem rasterização em PDFs digitais + legendas espaciais) e gera `assets/`, `figuras.md` e `figuras.pdf`. |
| `extract_tables_csv` | **Modo 4**: extração dupla (grades + tabelas científicas `booktabs` sem linhas verticais) para `.csv` (`utf-8-sig`, separador `,` ou `;`) em `tables/` + `tabelas.md`. |
| `export_formula_sheet_tex` | **Modo 3**: converte `formulas.md` em documento LaTeX compilável `formulas.tex` pronto para Overleaf/`pdflatex`. |
| `save_bibtex_and_glossary` | **Modo 6**: valida e salva `referencias.bib` + atualiza `glossary.json` (e opcionalmente `lab_glossary.json` do grupo). |
| `mark_batch_done` | Marca atomicamente um `batch_id` como concluído no `checkpoint.json` (seguro para paralelismo). |
| `crop_pdf_region` | Recorte cirúrgico manual de uma região `[ymin, xmin, ymax, xmax]` (escala `0..1000`) direto do PDF a 300+ DPI quando alguma figura complexa precisar de ajuste fino. |

---

## Regras de Idioma, Fidelidade e Preservação Científica

- **Idioma padrão**: manter o idioma original do PDF caso o usuário não peça tradução.
- **Tradução técnica sob demanda** (ex.: `pt-BR`, `en`, `es`):
  - Respeitar rigorosamente o bloco `<!-- GLOSSÁRIO TÉCNICO OBRIGATÓRIO ... -->` injetado no topo do `draft_skeleton.md` (se presente).
  - Manter intactas todas as fórmulas LaTeX, nomes de variáveis, `\tag{...}`, blocos de código e links `assets/...`.
  - **Bibliografia / Referências**: em artigos científicos, **não traduza** títulos originais de artigos citados na seção de Referências; preserve autores, títulos originais, periódicos, anos e DOIs.
- **Motor Camaleão de Layout**:
  - Por padrão, use `layout="auto"` e `mirror_geometry=true` — o compilador espelha automaticamente o gênero detectado (`ieee-2col`, `paper-2col`, `paper-1col`, `book`, `prose`, `manual`, `datasheet`, `report`, `slides`, `slides-handout`), tamanho físico de página, margens, tipografia e preservação de cor.
  - Em `<!-- layout: slides -->`, separe cada slide com uma linha horizontal `---` (o compilador envolve cada bloco em `<section class="slide-page">`). Use `<!-- layout: slides-handout -->` se o usuário pedir conversão de slides em apostila vertical.
  - Em `<!-- layout: manual -->` ou `datasheet`, use as classes nativas (`.doc-header`, `.sec-heading`, `.alert-warning`, `.alert-note`, `.fig-table`, `.inline-btn`, `.nested-list`) sem escrever blocos `<style>` extensos inline.

---

## Protocolos por Modo de Operação

### Modo 1 — Documento Completo Fiel (Artigos, Livros, Manuais, Slides, Listas)

#### Documentos Curtos (`<= 8` páginas em 2 colunas/matemática, ou `<= 10` páginas em prosa simples) — Protocolo "Zero-Loop / One-Shot"
1. **Passo 1 (Pré-processar na CPU)**: chame `analyze_pdf_batch(pdf_path=..., output_dir=..., pages=..., mode="full", layout_override=...)`.
   - *(Opcional antes: `inspect_pdf` se precisar confirmar gênero/páginas).*
2. **Passo 2 (Leitura em 1 Turno Paralelo)**: chame `read_file` simultaneamente em `draft_skeleton_md` e em todos os `contact_sheets` retornados. **Não leia figuras individuais em `assets/` uma por uma** (figuras compostas multi-painel já são fundidas automaticamente em 300 DPI).
3. **Passo 3 (Escrita Direta do `.md`)**: escreva o Markdown limpo (com `<!-- layout: ... -->` no topo, LaTeX corrigido olhando os mosaicos, tabelas reconstruídas e links relativos `assets/...`) de uma só vez usando `write_file`.
4. **Passo 4 (Validar e Compilar)**:
   - Chame `validate_markdown(md_path=..., draft_skeleton_path=...)`. Se houver erros de LaTeX ou imagem ausente, corrija imediatamente antes de compilar.
   - Chame `compile_markdown_pdf(md_paths=[...], layout=..., color_mode=..., mirror_geometry=..., cleanup_temp_dir=<temp_dir>)`.
   - Assim que `total_missing_images == 0` e `total_katex_errors == 0`, entregue o resultado com links clicáveis!

#### Artigos Médios/Longos e Livros (`> 8` páginas) — Paralelismo Ágil com Workers Enxutos (`sci-batch-worker`)
1. Chame `plan_document_batches(pdf_path=..., output_dir=..., lang=...)` (sem fixar 12 páginas: o planejador dimensiona automaticamente **6 páginas/lote** para artigos em 2 colunas, matemática densa ou scans, e **8 páginas/lote** para prosa/slides, mantendo `draft_skeleton.md` `< 800` linhas para leitura em 1 turno).
2. Na mesma chamada (ou logo antes de despachar os lotes), registre uma única vez o subagente enxuto **`sci-batch-worker`** via `define_subagent`:
   - `Name`: `"sci-batch-worker"`
   - `EnableMCPTools`: `true` (garante acesso nativo a `call_mcp_tool` sem erros de registro estático)
   - `EnableWriteTools`: `true`
   - `EnableSubagentTools`: `false`
   - `SystemPrompt`: protocolo enxuto de 4 passos (`analyze_pdf_batch` → `read_file` paralelo em `draft_skeleton_md` + `contact_sheets` → `write_file` único em `chapters/*.md` com `../assets/...` → `validate_markdown` + `mark_batch_done` em paralelo, **sem** chamar `compile_markdown_pdf` nem ler `SKILL.md` ou figuras individuais em `assets/`). Isso economiza ~18k tokens de prompt base por worker em relação a `TypeName="self"`.
3. Despache os lotes pendentes em paralelo com `invoke_subagent(TypeName="sci-batch-worker", ...)` (**4 a 6 workers simultâneos** por onda). Cada worker recebe: `pdf_path`, `output_dir`, `checkpoint_path`, `batch_id`, `pages`, `fig_prefix`, `target_md_path`, idioma e layout.
   - **Não peça aos workers para chamar `compile_markdown_pdf` individualmente**: pular a compilação por lote economiza turnos, evita múltiplas instâncias concorrentes do Chrome Headless e permite compilação contínua perfeita na etapa final.
4. Ao finalizar todos os lotes pendentes, chame `merge_document_chapters(book_dir=..., lang=..., title=..., color_mode=..., continuous_flow="auto", clean_temp=true)`:
   - Em artigos/relatórios contínuos (`continuous_flow="auto"` → `true`), o consolidador une e compila todos os `chapters/*.md` em **fluxo contínuo único** (zero quebras de página artificiais entre lotes de 6 páginas) com sumário clicável das seções reais.
   - Em livros/manuais com capítulos (`continuous_flow="auto"` → `false`), costura automaticamente partes do mesmo capítulo (`_part1`, `_part2`) e compila todos os capítulos numa única sessão Chrome CDP (`<0,5s`/capítulo).
   - Confira `total_katex_errors == 0` e `total_missing_images == 0` no retorno do merge e entregue os links clicáveis!

---

### Modo 2 — Apenas Figuras e Diagramas (300 DPI)
- **Sem tradução de legendas (Zero Tokens)**: chame diretamente `extract_figures_catalog(pdf_path=..., output_dir=..., pages=..., lang=..., compile_pdf=true)` e entregue `assets/`, `figuras.md` e `figuras.pdf`.
- **Com tradução/refinamento de legendas**: rode `extract_figures_catalog(..., compile_pdf=false)`, leia `figuras.md`, traduza apenas as legendas mantendo os caminhos `assets/...` intactos e chame `compile_markdown_pdf(md_paths=[figuras_md], layout="report")`.

---

### Modo 3 — Folha de Fórmulas (*Formula Sheet* em MD + PDF + `.tex`)
1. Chame `analyze_pdf_batch(pdf_path=..., output_dir=..., pages=..., mode="formulas")` — o pré-processador filtra automaticamente páginas com matemática, economizando tokens.
2. Leia `draft_skeleton.md` + `contact_sheets` em paralelo.
3. Escreva `<output_dir>/formulas.md` (com `<!-- layout: report -->`) listando todas as equações numeradas em LaTeX limpo (`$$ ... \tag{N} $$`), agrupadas por seção/tópico, com definição concisa de cada variável física/matemática e contexto de uso.
4. Chame `validate_markdown`, depois `compile_markdown_pdf(md_paths=[formulas_md], layout="report", cleanup_temp_dir=...)` e `export_formula_sheet_tex(md_path=formulas_md, lang=...)` para gerar também `formulas.tex` pronto para Overleaf.

---

### Modo 4 — Tabelas e Dados Numéricos (`CSV` + `MD`)
1. Chame `extract_tables_csv(pdf_path=..., output_dir=..., pages=..., delimiter="," ou ";", lang=..., compile_pdf=true)`.
2. Confira o campo `scanned_pages_needing_multimodal`:
   - Se estiver vazio e `tables_count > 0`, entregue imediatamente a pasta `tables/*.csv` e `tabelas.md`!
   - Se houver páginas escaneadas com tabelas não capturadas automaticamente, chame `analyze_pdf_batch(..., pages=<essas_paginas>, mode="tables")`, leia os mosaicos, reconstrua as tabelas faltantes em `tables/*.csv` e `tabelas.md`, e recompile se solicitado.

---

### Modo 5 — Fichamento Técnico Estruturado (*Paper Digest*)
1. Chame `analyze_pdf_batch(pdf_path=..., output_dir=..., pages=..., mode="digest")`.
2. Leia `draft_skeleton.md` + `contact_sheets` em paralelo.
3. Escreva `<output_dir>/fichamento.md` (com `<!-- layout: paper-1col -->`, ~2–4 páginas) estruturado com:
   - **Metadados** (Título, Autores, Ano/Periódico, Palavras-chave)
   - **Problema & Objetivo**
   - **Metodologia & Premissas**
   - **Equações-Chave** (em LaTeX fiel com definição das variáveis)
   - **Principais Resultados & Figuras** (embutindo as 2–4 figuras mais importantes de `assets/...`)
   - **Limitações & Contribuições Práticas**
4. Valide com `validate_markdown` e compile com `compile_markdown_pdf`.

---

### Modo 6 — Kit Bibliográfico (`BibTeX` + Glossário Técnico)
1. Chame `analyze_pdf_batch(pdf_path=..., output_dir=..., pages=..., mode="bibliography")` (pré-filtra seções de Referências + amostra inicial para glossário).
2. Leia `draft_skeleton.md` + `contact_sheets` em paralelo.
3. Monte:
   - As entradas **BibTeX** válidas (`@article`, `@book`, `@inproceedings`, etc.) com chaves limpas (`SobrenomeAnoPalavra`);
   - A lista de termos técnicos do domínio (`source`, `target`, `keep_original`, `notes`).
4. Chame `save_bibtex_and_glossary(output_dir=..., bibtex_content=..., glossary_entries=..., merge_to_lab_glossary=...)` e verifique se `bibtex_warnings` está limpo.

---

## Proibições Estritas (Velocidade e Estabilidade)
- **PROIBIDO** criar scripts Python temporários para inspecionar PDFs ou extrair imagens manualmente — use as ferramentas MCP.
- **PROIBIDO** embutir imagens `data:image/...;base64,...` dentro do Markdown — use sempre caminhos relativos (`assets/...` ou `../assets/...`).
- **PROIBIDO** renderizar o PDF compilado de volta em PNGs para revisão manual em loop — confie em `validate_markdown` e na telemetria de `compile_markdown_pdf` (`missing_images_count == 0`, `katex_errors_count == 0`).
