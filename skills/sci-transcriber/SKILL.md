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
| `plan_document_batches` | Para livros/documentos extensos (`> 16` páginas): divide em lotes seguros `<= 12` páginas via TOC/heurística e grava `checkpoint.json` + `layout_profile.json`. |
| `analyze_pdf_batch` | Pré-processa um lote na CPU: gera mosaicos 2×2 (`contact_sheet_XX.jpg`), extrai texto/OCR, recorta figuras 300 DPI em `assets/`, injeta o glossário técnico ativo e grava `draft_skeleton.md` em `<output_dir>/.temp/<batch_id>/`. |
| `validate_markdown` | Valida o `.md` antes da compilação: checa `$`/`$$`/chaves LaTeX (ignorando código e moedas), imagens ausentes, proibição de base64 e alertas de omissão de texto. |
| `compile_markdown_pdf` | Compila um ou vários `.md` em PDF 100% offline via KaTeX + Chrome/Edge CDP, aplicando o **Motor Camaleão**, checando `.katex-error` ao vivo, preservando cores quando apropriado e limpando `.temp/<batch_id>/` se `cleanup_temp_dir` for informado. |
| `merge_document_chapters` | Consolida `chapters/*.md` e `chapters/*.pdf` em `<doc>_completo.md` e `<doc>_completo.pdf` com Capa + Sumário clicável multilíngue (`LINK_GOTO`), paginação contínua `1..N` e Bookmarks `H1/H2/H3`. |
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

#### Documentos Curtos / Médios (`<= 16` páginas) — Protocolo "Zero-Loop / One-Shot"
1. **Passo 1 (Pré-processar na CPU)**: chame `analyze_pdf_batch(pdf_path=..., output_dir=..., pages=..., mode="full", layout_override=...)`.
   - *(Opcional antes: `inspect_pdf` se precisar confirmar gênero/páginas).*
2. **Passo 2 (Leitura em 1 Turno Paralelo)**: chame `read_file` simultaneamente em `draft_skeleton_md` e em todos os `contact_sheets` retornados. **Não leia figuras individuais em `assets/` uma por uma.**
3. **Passo 3 (Escrita Direta do `.md`)**: escreva o Markdown limpo (com `<!-- layout: ... -->` no topo, LaTeX corrigido olhando os mosaicos, tabelas reconstruídas e links relativos `assets/...`) de uma só vez usando `write_file`.
4. **Passo 4 (Validar e Compilar)**:
   - Chame `validate_markdown(md_path=..., draft_skeleton_path=...)`. Se houver erros de LaTeX ou imagem ausente, corrija imediatamente antes de compilar.
   - Chame `compile_markdown_pdf(md_paths=[...], layout=..., color_mode=..., mirror_geometry=..., cleanup_temp_dir=<temp_dir>)`.
   - Assim que `total_missing_images == 0` e `total_katex_errors == 0`, entregue o resultado com links clicáveis!

#### Livros e Documentos Extensos (`> 16` páginas) — Paralelismo com `chapter-worker`
1. Chame `plan_document_batches(pdf_path=..., output_dir=..., max_batch_pages=12, lang=...)` para gerar `checkpoint.json` e `layout_profile.json`.
2. Despache lotes pendentes em paralelo usando o subagente **`chapter-worker`** (via `invoke_subagent(TypeName="chapter-worker", ...)`, 2–4 lotes simultâneos por vez). Cada worker recebe: `pdf_path`, `output_dir`, `checkpoint_path`, `batch_id`, `pages`, `fig_prefix`, `target_md_path`, idioma e layout.
   - Dentro de `chapters/*.md`, use sempre links `../assets/...` (o `merge_document_chapters` normaliza para `assets/...` ao gerar o volume unificado).
   - Passe `no_page_numbers=true` ao compilar capítulos individuais que serão consolidados.
3. Ao finalizar todos os lotes pendentes, chame `merge_document_chapters(book_dir=..., lang=..., title=..., color_mode=..., clean_temp=true)`.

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
