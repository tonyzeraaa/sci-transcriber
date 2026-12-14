"""
extractors.py
Selective Research Extraction Engines:
- Mode 2 (`extract_figures_catalog`): Instant zero-token 300 DPI figure extraction with
  zero-rasterization digital fast path + multi-line spatial captions + `figuras.md` / `figuras.pdf`.
- Mode 4 (`extract_tables_csv`): Dual-strategy (`lines` + `booktabs` `text`) table detector
  exporting Excel/pandas/Origin-ready `utf-8-sig` `.csv` files + `tabelas.md`.
- Mode 3 (`export_formula_sheet_tex`): Converts Markdown formula sheets into standalone,
  Overleaf/pdflatex-compilable `.tex` (`amsmath,amssymb,bm,siunitx,booktabs,hyperref`).
- Mode 6 (`save_bibtex_and_glossary`): Validates BibTeX syntax/braces/keys -> `referencias.bib`
  and updates project/lab `glossary.json`.
"""

from __future__ import annotations

import csv
import re
import shutil
import time
from pathlib import Path
from typing import Any

try:
    import pymupdf
except ImportError:
    pymupdf = None

from .analyzer import (
    CAPTION_TABLE_RE,
    _classify_page_digital_vs_scanned,
    _collect_multiline_caption,
    _is_page_monochrome,
    _rect_iou,
    _require_pymupdf,
    _resplit_merged_two_col_ocr,
    detect_figures_opencv_and_captions,
    extract_digital_figures_high_fidelity,
    extract_digital_page_data,
    run_platform_ocr,
)
from .cropper import crop_figures_from_page
from .utils import (
    atomic_write_json,
    configure_pymupdf_quiet,
    get_i18n_labels,
    get_plugin_data_dir,
    load_two_tier_glossary,
    parse_page_selection,
    resolve_default_output_dir,
    update_glossary_file,
)

configure_pymupdf_quiet(pymupdf)


# =============================================================================
# Mode 2 — Zero-Token Fast Figure & Diagram Catalog (`extract_figures_catalog`)
# =============================================================================
def extract_figures_catalog(
    pdf_path: str | Path,
    output_dir: str | Path | None = None,
    pages: str | None = "all",
    crop_dpi: int = 300,
    include_inline_icons: bool = False,
    fig_prefix: str = "fig",
    lang: str = "pt-BR",
    ocr_lang: str = "en",
    compile_pdf: bool = True,
    workspace_dir: str | Path | None = None,
) -> dict[str, Any]:
    """
    Extracts all figures/diagrams at native or `crop_dpi` (300 DPI) in ~1-3 seconds
    with ZERO AI tokens:
    - Digital pages skip full-page 150 DPI rasterization and contact sheets completely!
    - Scanned pages render temporary 150 DPI scan sheets only for those pages, run
      platform OCR + OpenCV detection, crop directly from PDF at 300 DPI, and clean up.
    - Generates `assets/*.png`, `figuras_catalogo.json`, `figuras.md`, and `figuras.pdf`.
    """
    _require_pymupdf()
    t0 = time.perf_counter()
    pdf_file = Path(pdf_path).expanduser().resolve()
    if not pdf_file.is_file():
        raise FileNotFoundError(f"PDF file not found: {pdf_file}")

    resolved_out = (
        Path(output_dir).expanduser().resolve()
        if output_dir
        else resolve_default_output_dir(pdf_file, workspace_dir)
    )
    assets_dir = resolved_out / "assets"
    resolved_out.mkdir(parents=True, exist_ok=True)
    assets_dir.mkdir(parents=True, exist_ok=True)
    labels = get_i18n_labels(lang)

    catalog_entries: list[dict[str, Any]] = []
    scanned_temp_dir = resolved_out / ".temp" / "_fig_fast_scan"
    scanned_jobs: list[dict[str, Any]] = []

    try:
        with pymupdf.open(pdf_file) as doc:
            total_pages = len(doc)
            indices = parse_page_selection(pages, total_pages)
            if not indices:
                raise ValueError(f"No valid pages selected for '{pages}' (total={total_pages}).")

            page_plan: list[dict[str, Any]] = []
            for idx in indices:
                page_num = idx + 1
                page = doc[idx]
                native_text = page.get_text("text").strip()
                is_digital = _classify_page_digital_vs_scanned(page, native_text)

                if is_digital:
                    # Zero-rasterization fast path: compute virtual 150 DPI grid from page.rect
                    virt_w = max(1, int(round(float(page.rect.width) * 150.0 / 72.0)))
                    virt_h = max(1, int(round(float(page.rect.height) * 150.0 / 72.0)))
                    _lines, dig_figs = extract_digital_page_data(page, virt_w, virt_h)
                    if not include_inline_icons:
                        dig_figs = [f for f in dig_figs if not f.get("is_inline_icon")]
                    page_plan.append(
                        {
                            "idx": idx,
                            "page": page_num,
                            "is_digital": True,
                            "is_mono": False,
                            "figs": dig_figs,
                            "hi_path": None,
                        }
                    )
                else:
                    scanned_temp_dir.mkdir(parents=True, exist_ok=True)
                    is_mono = _is_page_monochrome(page)
                    cs = pymupdf.csGRAY if is_mono else pymupdf.csRGB
                    pix_hi = page.get_pixmap(dpi=150, colorspace=cs, alpha=False)
                    hi_path = (scanned_temp_dir / f"scan_p{page_num:04d}.png").resolve()
                    pix_hi.save(str(hi_path))
                    job = {
                        "idx": idx,
                        "page": page_num,
                        "is_digital": False,
                        "is_mono": is_mono,
                        "figs": [],
                        "hi_path": str(hi_path),
                        "high_res_path": str(hi_path),
                    }
                    page_plan.append(job)
                    scanned_jobs.append(job)

            if scanned_jobs:
                scan_paths = [j["hi_path"] for j in scanned_jobs]
                ocr_map, _ = run_platform_ocr(scan_paths, lang_prefix=ocr_lang)
                if ocr_map:
                    _resplit_merged_two_col_ocr(scanned_jobs, ocr_map, scanned_temp_dir, ocr_lang)
                for job in scanned_jobs:
                    ocr_lines = ocr_map.get(job["hi_path"], [])
                    job["figs"] = detect_figures_opencv_and_captions(Path(job["hi_path"]), ocr_lines)

            fig_counter = 1
            for item in page_plan:
                figs = item["figs"]
                if not figs:
                    continue
                page = doc[item["idx"]]
                for f in figs:
                    f["id"] = f"{fig_prefix}_p{item['page']:03d}_{fig_counter:02d}"
                    fig_counter += 1

                if item["is_digital"]:
                    saved = extract_digital_figures_high_fidelity(
                        doc=doc,
                        page=page,
                        detected_figs=figs,
                        output_dir=assets_dir,
                        crop_dpi=crop_dpi,
                    )
                else:
                    saved = crop_figures_from_page(
                        page=page,
                        boxes_input=figs,
                        output_dir=assets_dir,
                        dpi=crop_dpi,
                        margin_pt=2.0,
                        grayscale=item["is_mono"],
                    )

                for fig_meta, crop_meta in zip(figs, saved, strict=True):
                    catalog_entries.append(
                        {
                            "id": crop_meta["id"],
                            "page": item["page"],
                            "relative_path": crop_meta["relative_path"],
                            "path": crop_meta["path"],
                            "width": crop_meta["width"],
                            "height": crop_meta["height"],
                            "dpi": crop_meta["dpi"],
                            "method": crop_meta["method"],
                            "caption": fig_meta.get("caption_hint") or "",
                        }
                    )
    finally:
        if scanned_temp_dir.exists():
            shutil.rmtree(scanned_temp_dir, ignore_errors=True)

    # Build figuras.md
    md_lines = [
        "<!-- layout: manual -->",
        f"# {labels['figures_catalog_title']} — {pdf_file.stem}",
        "",
    ]
    if not catalog_entries:
        md_lines.append("*0 figuras detectadas no intervalo selecionado.*")
    else:
        for idx_f, entry in enumerate(catalog_entries, start=1):
            cap = entry["caption"].strip() or f"{labels['figure_label']} {idx_f} ({labels['page_label']} {entry['page']})"
            md_lines.append(
                f"## {labels['figure_label']} {idx_f} — {labels['page_label']} {entry['page']} "
                f"(`{entry['width']}×{entry['height']} px`, `{entry['dpi']} DPI`)"
            )
            md_lines.append("")
            md_lines.append(f"![{cap}]({entry['relative_path']})")
            if entry["caption"].strip():
                md_lines.append(f"*{entry['caption'].strip()}*")
            md_lines.append("")

    md_path = resolved_out / "figuras.md"
    md_path.write_text("\n".join(md_lines).strip() + "\n", encoding="utf-8")

    catalog_json_path = resolved_out / "figuras_catalogo.json"
    pdf_out_path: Path | None = None
    compile_error: str | None = None
    if compile_pdf:
        try:
            from .compiler import convert_md_to_pdf

            comp_res = convert_md_to_pdf(
                md_path,
                resolved_out / "figuras.pdf",
                layout="manual",
                gray_bits="0",  # Always preserve colors in Figure Catalog
                asset_base_dir=resolved_out,
            )
            pdf_out_path = Path(comp_res["pdf_path"])
        except Exception as exc:
            compile_error = str(exc)

    elapsed = round(time.perf_counter() - t0, 2)
    payload = {
        "status": "success",
        "pdf": str(pdf_file),
        "output_dir": str(resolved_out),
        "assets_dir": str(assets_dir),
        "figures_count": len(catalog_entries),
        "catalog_markdown": str(md_path),
        "catalog_pdf": str(pdf_out_path) if pdf_out_path else None,
        "catalog_json": str(catalog_json_path),
        "compile_warning": compile_error,
        "elapsed_seconds": elapsed,
        "figures": catalog_entries,
    }
    atomic_write_json(catalog_json_path, payload)
    return payload


# =============================================================================
# Mode 4 — Dual-Strategy Table & Numerical Data Extractor (`.csv` + `.md`)
# =============================================================================
def _clean_cell_text(val: Any) -> str:
    if val is None:
        return ""
    s = str(val).replace("\x00", "").replace("\r", " ").replace("\n", " ")
    return re.sub(r"\s+", " ", s).strip()


def _is_plausible_scientific_table(rows: list[list[str]], has_nearby_caption: bool) -> bool:
    """Rejects 2-column prose paragraphs falsely grouped by `vertical_strategy='text'`."""
    if len(rows) < 2:
        return False
    col_count = max((len(r) for r in rows), default=0)
    if col_count < 2:
        return False

    non_empty_cells = [c for r in rows for c in r if c]
    if len(non_empty_cells) < 4:
        return False

    avg_len = sum(len(c) for c in non_empty_cells) / float(len(non_empty_cells))
    max_len = max(len(c) for c in non_empty_cells)

    # Prose paragraphs have long sentences (avg > 75 chars, max > 220 chars)
    if avg_len > 85 and not has_nearby_caption:
        return False
    if max_len > 260 and col_count == 2 and not has_nearby_caption:
        return False

    # Count cells with numbers, units, symbols, or compact tokens (<= 35 chars)
    compact_or_num = sum(
        1
        for c in non_empty_cells
        if len(c) <= 38 or bool(re.search(r"\d|[±%×=/]", c))
    )
    ratio = compact_or_num / float(len(non_empty_cells))
    if col_count == 2 and not has_nearby_caption and ratio < 0.72:
        return False
    return ratio >= 0.45 or has_nearby_caption


def _rows_to_markdown_table(rows: list[list[str]]) -> str:
    if not rows:
        return ""
    ncols = max(len(r) for r in rows)
    padded = [r + [""] * (ncols - len(r)) for r in rows]
    # Escape literal pipe characters inside cells
    esc = [[c.replace("|", "\\|") for c in r] for r in padded]
    header = "| " + " | ".join(esc[0]) + " |"
    sep = "| " + " | ".join(["---"] * ncols) + " |"
    body = ["| " + " | ".join(r) + " |" for r in esc[1:]]
    return "\n".join([header, sep, *body])


def extract_tables_csv(
    pdf_path: str | Path,
    output_dir: str | Path | None = None,
    pages: str | None = "all",
    delimiter: str = ",",
    lang: str = "pt-BR",
    compile_pdf: bool = False,
    workspace_dir: str | Path | None = None,
) -> dict[str, Any]:
    """
    Extracts scientific and engineering tables to `tables/*.csv` (`utf-8-sig` BOM for
    Excel, pandas, and Origin) and `tabelas.md` using a dual-strategy detector:
    1. `vertical_strategy="lines", horizontal_strategy="lines"` (ruled grids)
    2. Localized `vertical_strategy="text"` around `Table/Tabela/Quadro` captions and
       horizontal `booktabs` rule clusters (for academic tables without vertical rules).
    """
    _require_pymupdf()
    t0 = time.perf_counter()
    pdf_file = Path(pdf_path).expanduser().resolve()
    if not pdf_file.is_file():
        raise FileNotFoundError(f"PDF file not found: {pdf_file}")

    delim = ";" if delimiter == ";" else ","
    resolved_out = (
        Path(output_dir).expanduser().resolve()
        if output_dir
        else resolve_default_output_dir(pdf_file, workspace_dir)
    )
    tables_dir = resolved_out / "tables"
    resolved_out.mkdir(parents=True, exist_ok=True)
    tables_dir.mkdir(parents=True, exist_ok=True)
    labels = get_i18n_labels(lang)

    extracted_tables: list[dict[str, Any]] = []
    scanned_pages: list[int] = []

    with pymupdf.open(pdf_file) as doc:
        total_pages = len(doc)
        indices = parse_page_selection(pages, total_pages)
        if not indices:
            raise ValueError(f"No valid pages selected for '{pages}' (total={total_pages}).")

        for idx in indices:
            page_num = idx + 1
            page = doc[idx]
            pw = max(1.0, float(page.rect.width))
            ph = max(1.0, float(page.rect.height))
            native_text = page.get_text("text").strip()
            is_digital = _classify_page_digital_vs_scanned(page, native_text)

            if not is_digital:
                scanned_pages.append(page_num)
                continue

            if not hasattr(page, "find_tables"):
                continue

            # Extract text lines in PDF point coordinates for spatial Table caption matching
            pt_lines: list[dict[str, Any]] = []
            for blk in page.get_text("dict").get("blocks", []):
                if blk.get("type") != 0:
                    continue
                for ln in blk.get("lines", []):
                    txt = "".join(s.get("text", "") for s in ln.get("spans", [])).strip()
                    if not txt:
                        continue
                    x0, y0, x1, y1 = ln["bbox"]
                    pt_lines.append(
                        {"text": txt, "x": x0, "y": y0, "w": max(1.0, x1 - x0), "h": max(1.0, y1 - y0)}
                    )

            table_caps = [ln for ln in pt_lines if CAPTION_TABLE_RE.search(ln["text"])]

            # Count horizontal booktabs rules (`width >= 20% page`, `height <= 3.5pt`)
            horiz_rules: list[Any] = []
            for d in page.get_drawings():
                dr = pymupdf.Rect(d["rect"]) & page.rect
                if not dr.is_empty and dr.width >= pw * 0.18 and dr.height <= 4.0:
                    horiz_rules.append(dr)

            candidates: list[tuple[Any, list[list[str]], str]] = []
            accepted_rects: list[Any] = []

            # Strategy A: Ruled tables (`lines` + `lines`)
            try:
                tf_ruled = page.find_tables(vertical_strategy="lines", horizontal_strategy="lines")
                for tb in getattr(tf_ruled, "tables", []):
                    tr = pymupdf.Rect(tb.bbox)
                    raw_rows = tb.extract() or []
                    clean_rows = [[_clean_cell_text(c) for c in row] for row in raw_rows]
                    clean_rows = [r for r in clean_rows if any(r)]
                    if _is_plausible_scientific_table(clean_rows, has_nearby_caption=True):
                        candidates.append((tr, clean_rows, "ruled_lines"))
                        accepted_rects.append(tr)
            except Exception:
                pass

            # Strategy B: Academic `booktabs` tables (`vertical_strategy="text"`)
            # Triggered when table captions or >= 2 horizontal rules exist on the page
            need_booktabs = (len(table_caps) > len(candidates)) or (
                len(horiz_rules) >= 2 and len(candidates) == 0
            )
            if need_booktabs:
                search_clips: list[tuple[Any, bool]] = []
                for cap in table_caps:
                    # Clip below caption (standard academic Table caption sits ABOVE the table)
                    cx0 = max(0.0, cap["x"] - pw * 0.08)
                    cx1 = min(pw, cap["x"] + max(cap["w"] + pw * 0.12, pw * 0.46))
                    if cap["w"] > pw * 0.46 or (cap["x"] > pw * 0.20 and cap["x"] + cap["w"] < pw * 0.80):
                        cx0, cx1 = 0.0, pw
                    cy0 = max(0.0, cap["y"] + cap["h"] - 2.0)
                    cy1 = min(ph, cy0 + ph * 0.55)
                    if cy1 - cy0 > 30.0:
                        search_clips.append((pymupdf.Rect(cx0, cy0, cx1, cy1), True))

                if not search_clips and len(horiz_rules) >= 2:
                    # Build clip around top-to-bottom horizontal rules cluster
                    min_rx = max(0.0, min(r.x0 for r in horiz_rules) - 8.0)
                    max_rx = min(pw, max(r.x1 for r in horiz_rules) + 8.0)
                    min_ry = max(0.0, min(r.y0 for r in horiz_rules) - 6.0)
                    max_ry = min(ph, max(r.y1 for r in horiz_rules) + 6.0)
                    if max_ry - min_ry >= 22.0:
                        search_clips.append((pymupdf.Rect(min_rx, min_ry, max_rx, max_ry), False))

                for clip_r, has_cap in search_clips:
                    for h_strat in ("lines", "text"):
                        found_in_clip = False
                        try:
                            tf_bt = page.find_tables(
                                clip=clip_r,
                                vertical_strategy="text",
                                horizontal_strategy=h_strat,
                            )
                            for tb in getattr(tf_bt, "tables", []):
                                tr = pymupdf.Rect(tb.bbox)
                                if any(_rect_iou(tr, ar) > 0.25 or (tr & ar).get_area() / max(1.0, tr.get_area()) > 0.6 for ar in accepted_rects):
                                    continue
                                raw_rows = tb.extract() or []
                                clean_rows = [[_clean_cell_text(c) for c in row] for row in raw_rows]
                                clean_rows = [r for r in clean_rows if any(r)]
                                if _is_plausible_scientific_table(clean_rows, has_nearby_caption=has_cap):
                                    candidates.append((tr, clean_rows, f"booktabs_{h_strat}"))
                                    accepted_rects.append(tr)
                                    found_in_clip = True
                        except Exception:
                            pass
                        if found_in_clip:
                            break

            candidates.sort(key=lambda c: (c[0].y0, c[0].x0))
            for t_idx, (tr, rows, method) in enumerate(candidates, start=1):
                # Match nearest table caption above (or below)
                matched_cap = ""
                nearby_caps = [
                    cap
                    for cap in table_caps
                    if (tr.y0 - ph * 0.12 <= cap["y"] + cap["h"] <= tr.y0 + 18.0)
                    or (tr.y1 - 12.0 <= cap["y"] <= tr.y1 + ph * 0.08)
                ]
                if nearby_caps:
                    nearby_caps.sort(key=lambda c: abs((c["y"] + c["h"]) - tr.y0))
                    matched_cap = _collect_multiline_caption(
                        nearby_caps[0], pt_lines, max(0.0, tr.x0 - 25.0), min(pw, tr.x1 + 25.0), int(ph)
                    )

                table_id = f"table_p{page_num:03d}_{t_idx:02d}"
                csv_filename = f"{table_id}.csv"
                csv_path = tables_dir / csv_filename
                ncols = max(len(r) for r in rows)
                norm_rows = [r + [""] * (ncols - len(r)) for r in rows]

                with open(csv_path, "w", encoding="utf-8-sig", newline="") as f_csv:
                    writer = csv.writer(f_csv, delimiter=delim)
                    writer.writerows(norm_rows)

                extracted_tables.append(
                    {
                        "id": table_id,
                        "page": page_num,
                        "rows_count": len(norm_rows),
                        "cols_count": ncols,
                        "method": method,
                        "caption": matched_cap,
                        "csv_path": str(csv_path),
                        "relative_csv": f"tables/{csv_filename}",
                        "markdown": _rows_to_markdown_table(norm_rows),
                    }
                )

    # Write tabelas.md
    md_lines = [
        "<!-- layout: manual -->",
        f"# {labels['tables_catalog_title']} — {pdf_file.stem}",
        "",
    ]
    if not extracted_tables:
        if scanned_pages:
            md_lines.append(
                f"*Documento escaneado ({len(scanned_pages)} páginas): utilize transcrição multimodal para extrair tabelas de imagem.*"
            )
        else:
            md_lines.append("*0 tabelas estruturadas detectadas no intervalo selecionado.*")
    else:
        for idx_t, tb in enumerate(extracted_tables, start=1):
            heading = tb["caption"] or f"{labels['table_label']} {idx_t} ({labels['page_label']} {tb['page']})"
            md_lines.append(f"## {heading}")
            md_lines.append(
                f"*CSV: `{tb['relative_csv']}` ({tb['rows_count']}×{tb['cols_count']}, `{tb['method']}`)*"
            )
            md_lines.append("")
            md_lines.append(tb["markdown"])
            md_lines.append("")

    md_path = resolved_out / "tabelas.md"
    md_path.write_text("\n".join(md_lines).strip() + "\n", encoding="utf-8")

    pdf_out_path: Path | None = None
    if compile_pdf and extracted_tables:
        try:
            from .compiler import convert_md_to_pdf

            comp_res = convert_md_to_pdf(
                md_path,
                resolved_out / "tabelas.pdf",
                layout="manual",
                asset_base_dir=resolved_out,
            )
            pdf_out_path = Path(comp_res["pdf_path"])
        except Exception:
            pdf_out_path = None

    elapsed = round(time.perf_counter() - t0, 2)
    catalog = {
        "status": "success",
        "pdf": str(pdf_file),
        "output_dir": str(resolved_out),
        "tables_dir": str(tables_dir),
        "delimiter": delim,
        "encoding": "utf-8-sig",
        "tables_count": len(extracted_tables),
        "scanned_pages_needing_multimodal": scanned_pages,
        "tables_markdown": str(md_path),
        "tables_pdf": str(pdf_out_path) if pdf_out_path else None,
        "elapsed_seconds": elapsed,
        "tables": [
            {k: v for k, v in t.items() if k != "markdown"}
            for t in extracted_tables
        ],
    }
    atomic_write_json(resolved_out / "tabelas_catalogo.json", catalog)
    return catalog


# =============================================================================
# Mode 3 — Markdown Formula Sheet -> Standalone Compilable LaTeX (`.tex`)
# =============================================================================
def _escape_latex_prose(text: str) -> str:
    """Escapes LaTeX special chars in plain prose while keeping inline math & code untouched."""
    tokens: dict[str, str] = {}
    counter = 0

    def _stash_math(m: re.Match) -> str:
        nonlocal counter
        tok = f"@@TEXMATH{counter}@@"
        counter += 1
        tokens[tok] = m.group(0)
        return tok

    def _stash_code(m: re.Match) -> str:
        nonlocal counter
        tok = f"@@TEXCODE{counter}@@"
        counter += 1
        inner = (
            m.group(1)
            .replace("\\", r"\textbackslash{}")
            .replace("{", r"\{")
            .replace("}", r"\}")
            .replace("_", r"\_")
            .replace("%", r"\%")
            .replace("&", r"\&")
            .replace("#", r"\#")
            .replace("$", r"\$")
        )
        tokens[tok] = rf"\texttt{{{inner}}}"
        return tok

    work = re.sub(r"`([^`\n]+)`", _stash_code, text)
    work = re.sub(r"(?<!\\)\$(?:\\\$|[^\n$])+?(?<!\\)\$", _stash_math, work)
    work = re.sub(r"(?<!\\)\\\([^\n]+?(?<!\\)\\\)", _stash_math, work)

    # Escape plain prose specials
    work = work.replace("&", r"\&").replace("%", r"\%").replace("#", r"\#").replace("_", r"\_")

    # Convert **bold** and *italic*
    work = re.sub(r"\*\*([^*]+?)\*\*", r"\\textbf{\1}", work)
    work = re.sub(r"(?<!\*)\*([^*]+?)\*(?!\*)", r"\\textit{\1}", work)

    for tok, raw in tokens.items():
        work = work.replace(tok, raw)
    return work


def export_formula_sheet_tex(
    md_path: str | Path,
    output_tex_path: str | Path | None = None,
    title: str | None = None,
    lang: str = "pt-BR",
) -> dict[str, Any]:
    """
    Converts a Markdown Formula Sheet (`formulas.md`) into a clean, Overleaf/pdflatex-ready
    `.tex` document with `amsmath,amssymb,amsfonts,bm,siunitx,booktabs,hyperref`.
    """
    md_file = Path(md_path).expanduser().resolve()
    if not md_file.is_file():
        raise FileNotFoundError(f"Markdown formula sheet not found: {md_file}")

    tex_file = (
        Path(output_tex_path).expanduser().resolve()
        if output_tex_path
        else md_file.with_suffix(".tex")
    )
    tex_file.parent.mkdir(parents=True, exist_ok=True)

    raw_md = md_file.read_text(encoding="utf-8")
    raw_md = re.sub(r"<!--.*?-->", "", raw_md, flags=re.DOTALL).strip()

    # Extract display math blocks before line-by-line conversion
    display_blocks: dict[str, str] = {}
    d_idx = 0
    eq_count = 0

    def _stash_display(m: re.Match) -> str:
        nonlocal d_idx, eq_count
        body = m.group(1).strip()
        eq_count += 1
        tok = f"@@DISPLAYEQ_{d_idx}@@"
        d_idx += 1

        if re.search(r"\\begin\{(?:equation|align|gather| multline)\*?\}", body):
            tex_eq = body
        elif "\\tag{" in body:
            # \tag{} works inside amsmath equation / gather
            if "\\\\" in body and not re.search(r"\\begin\{(?:aligned|cases|matrix|pmatrix|bmatrix)\}", body):
                tex_eq = f"\\begin{{gather}}\n{body}\n\\end{{gather}}"
            else:
                tex_eq = f"\\begin{{equation}}\n{body}\n\\end{{equation}}"
        elif "\\\\" in body and not re.search(r"\\begin\{(?:aligned|cases|matrix|pmatrix|bmatrix)\}", body):
            env = "align*" if "&" in body else "gather*"
            tex_eq = f"\\begin{{{env}}}\n{body}\n\\end{{{env}}}"
        else:
            tex_eq = f"\\[\n{body}\n\\]"

        display_blocks[tok] = tex_eq
        return f"\n{tok}\n"

    work = re.sub(r"\$\$(.*?)\$\$", _stash_display, raw_md, flags=re.DOTALL)
    work = re.sub(r"\\\[(.*?)\\\]", _stash_display, work, flags=re.DOTALL)

    doc_title = title
    lines = work.splitlines()
    out_body: list[str] = []
    in_itemize = False
    i = 0

    def _close_itemize() -> None:
        nonlocal in_itemize
        if in_itemize:
            out_body.append(r"\end{itemize}")
            in_itemize = False

    while i < len(lines):
        raw_ln = lines[i]
        stripped = raw_ln.strip()

        if not stripped:
            _close_itemize()
            out_body.append("")
            i += 1
            continue

        if stripped in display_blocks:
            _close_itemize()
            out_body.append(display_blocks[stripped])
            i += 1
            continue

        if stripped in ("---", "***"):
            _close_itemize()
            out_body.append(r"\bigskip\hrule\bigskip")
            i += 1
            continue

        # Markdown pipe table -> booktabs tabular
        if stripped.startswith("|") and i + 1 < len(lines) and re.match(r"^\s*\|[\s:-]+\|", lines[i + 1]):
            _close_itemize()
            tbl_lines: list[str] = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                tbl_lines.append(lines[i].strip())
                i += 1
            parsed_rows: list[list[str]] = []
            for r_idx, tl in enumerate(tbl_lines):
                if r_idx == 1 and re.match(r"^\|[\s:|=-]+\|$", tl):
                    continue
                cells = [c.strip() for c in tl.strip("|").split("|")]
                parsed_rows.append([_escape_latex_prose(c) for c in cells])
            if parsed_rows:
                ncols = max(len(r) for r in parsed_rows)
                col_spec = "l" * ncols
                out_body.append(r"\begin{center}")
                out_body.append(rf"\begin{{tabular}}{{{col_spec}}}")
                out_body.append(r"\toprule")
                hdr = parsed_rows[0] + [""] * (ncols - len(parsed_rows[0]))
                out_body.append(" & ".join(hdr) + r" \\")
                out_body.append(r"\midrule")
                for row in parsed_rows[1:]:
                    prow = row + [""] * (ncols - len(row))
                    out_body.append(" & ".join(prow) + r" \\")
                out_body.append(r"\bottomrule")
                out_body.append(r"\end{tabular}")
                out_body.append(r"\end{center}")
            continue

        m_hdr = re.match(r"^(#{1,4})\s+(.+?)\s*#*$", stripped)
        if m_hdr:
            _close_itemize()
            lvl = len(m_hdr.group(1))
            htxt = _escape_latex_prose(m_hdr.group(2).strip())
            if lvl == 1 and doc_title is None:
                doc_title = htxt
            elif lvl == 1:
                out_body.append(rf"\section*{{{htxt}}}")
            elif lvl == 2:
                out_body.append(rf"\section*{{{htxt}}}")
            elif lvl == 3:
                out_body.append(rf"\subsection*{{{htxt}}}")
            else:
                out_body.append(rf"\subsubsection*{{{htxt}}}")
            i += 1
            continue

        m_li = re.match(r"^[-*+]\s+(.+)$", stripped)
        if m_li:
            if not in_itemize:
                out_body.append(r"\begin{itemize}")
                in_itemize = True
            out_body.append(rf"  \item {_escape_latex_prose(m_li.group(1).strip())}")
            i += 1
            continue

        _close_itemize()
        # Handle line that might contain a display token inline
        if "@@DISPLAYEQ_" in stripped:
            rebuilt = stripped
            for tok, tex_eq in display_blocks.items():
                rebuilt = rebuilt.replace(tok, f"\n{tex_eq}\n")
            out_body.append(rebuilt)
        else:
            out_body.append(_escape_latex_prose(stripped))
        i += 1

    _close_itemize()

    labels = get_i18n_labels(lang)
    final_title = doc_title or _escape_latex_prose(f"{labels['formula_sheet_title']} — {md_file.stem}")
    babel_pkg = (
        "\\usepackage[brazil]{babel}\n"
        if (lang or "").lower().startswith("pt")
        else ""
    )

    tex_doc = (
        "\\documentclass[11pt,a4paper]{article}\n"
        "\\usepackage[utf8]{inputenc}\n"
        "\\usepackage[T1]{fontenc}\n"
        f"{babel_pkg}"
        "\\usepackage[margin=20mm]{geometry}\n"
        "\\usepackage{amsmath,amssymb,amsfonts,bm,mathtools}\n"
        "\\usepackage{siunitx}\n"
        "\\usepackage{booktabs}\n"
        "\\usepackage[hidelinks]{hyperref}\n"
        "\\setlength{\\parindent}{0pt}\n"
        "\\setlength{\\parskip}{0.45em}\n\n"
        f"\\title{{{final_title}}}\n"
        "\\date{}\n\n"
        "\\begin{document}\n"
        "\\maketitle\n\n"
        + "\n".join(out_body).strip()
        + "\n\n\\end{document}\n"
    )
    tex_file.write_text(tex_doc, encoding="utf-8")
    return {
        "status": "success",
        "md_path": str(md_file),
        "tex_path": str(tex_file),
        "display_equations_exported": eq_count,
    }


# =============================================================================
# Mode 6 — BibTeX Validator/Writer (`referencias.bib`) + Two-Tier Glossary Saver
# =============================================================================
_BIB_ENTRY_START_RE = re.compile(r"@([A-Za-z]+)\s*\{\s*([^,\s]+)\s*,", re.MULTILINE)


def validate_and_parse_bibtex(bibtex_text: str) -> dict[str, Any]:
    """
    Validates BibTeX entries: checks brace balance per `@type{key, ...}`, detects
    duplicate citation keys, and checks presence of `title` and `author`/`year`.
    """
    cleaned = (bibtex_text or "").strip()
    # Strip markdown ```bibtex fences if accidentally included
    cleaned = re.sub(r"^```(?:bibtex|bib)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)

    entries: list[dict[str, Any]] = []
    warnings: list[str] = []
    errors: list[str] = []
    seen_keys: set[str] = set()

    pos = 0
    n = len(cleaned)
    while True:
        m = _BIB_ENTRY_START_RE.search(cleaned, pos)
        if not m:
            break
        entry_type = m.group(1).lower()
        cite_key = m.group(2).strip()
        brace_start = cleaned.find("{", m.start())
        depth = 0
        j = brace_start
        in_quotes = False
        while j < n:
            ch = cleaned[j]
            if ch == '"' and (j == 0 or cleaned[j - 1] != "\\"):
                in_quotes = not in_quotes
            elif not in_quotes:
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        break
            j += 1

        if depth != 0:
            errors.append(f"Unbalanced braces in BibTeX entry '@{entry_type}{{{cite_key}, ...}}'.")
            break

        entry_raw = cleaned[m.start() : j + 1]
        if cite_key in seen_keys:
            warnings.append(f"Duplicate citation key '{cite_key}'.")
        seen_keys.add(cite_key)

        if entry_type not in ("comment", "preamble", "string"):
            has_title = bool(re.search(r"\btitle\s*=", entry_raw, re.I))
            has_year = bool(re.search(r"\b(?:year|date)\s*=", entry_raw, re.I))
            if not has_title:
                warnings.append(f"Entry '{cite_key}' is missing 'title' field.")
            if not has_year:
                warnings.append(f"Entry '{cite_key}' is missing 'year'/'date' field.")
            entries.append({"type": entry_type, "key": cite_key})

        pos = j + 1

    if cleaned and not entries and not errors:
        errors.append("No valid '@type{key, ...}' BibTeX entries found.")

    return {
        "valid": len(errors) == 0,
        "cleaned_bibtex": cleaned + ("\n" if cleaned else ""),
        "entry_count": len(entries),
        "keys": [e["key"] for e in entries],
        "warnings": warnings,
        "errors": errors,
    }


def save_bibtex_and_glossary(
    output_dir: str | Path,
    bibtex_content: str | None = None,
    glossary_entries: list[dict[str, Any]] | None = None,
    merge_to_lab_glossary: bool = False,
    data_dir: str | Path | None = None,
) -> dict[str, Any]:
    """
    Validates & saves `<output_dir>/referencias.bib` and updates `<output_dir>/glossary.json`
    (optionally merging approved terms into persistent `${PLUGIN_DATA}/lab_glossary.json`).
    """
    out_dir = Path(output_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    bib_result: dict[str, Any] | None = None
    bib_path: Path | None = None
    if bibtex_content is not None and bibtex_content.strip():
        bib_result = validate_and_parse_bibtex(bibtex_content)
        if not bib_result["valid"]:
            raise ValueError("Invalid BibTeX syntax: " + "; ".join(bib_result["errors"]))
        bib_path = out_dir / "referencias.bib"
        bib_path.write_text(bib_result["cleaned_bibtex"], encoding="utf-8")

    proj_glossary_path = out_dir / "glossary.json"
    updated_proj: list[dict[str, Any]] = []
    updated_lab: list[dict[str, Any]] | None = None

    if glossary_entries is not None:
        updated_proj = update_glossary_file(proj_glossary_path, glossary_entries, action="upsert")
        if merge_to_lab_glossary:
            lab_path = get_plugin_data_dir(data_dir) / "lab_glossary.json"
            updated_lab = update_glossary_file(lab_path, glossary_entries, action="upsert")

    full_glossary = load_two_tier_glossary(data_dir=data_dir, output_dir=out_dir)

    return {
        "status": "success",
        "output_dir": str(out_dir),
        "bibtex_file": str(bib_path) if bib_path else None,
        "bibtex_entries": bib_result["entry_count"] if bib_result else 0,
        "bibtex_keys": bib_result["keys"] if bib_result else [],
        "bibtex_warnings": bib_result["warnings"] if bib_result else [],
        "project_glossary_file": str(proj_glossary_path),
        "project_glossary_count": len(full_glossary["project_entries"]),
        "lab_glossary_count": len(full_glossary["lab_entries"]),
        "merged_glossary_count": len(full_glossary["merged_entries"]),
        "merged_to_lab": bool(merge_to_lab_glossary and updated_lab is not None),
    }
