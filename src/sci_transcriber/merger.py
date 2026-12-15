"""
merger.py
Multilingual Chapter Merger & Book Consolidator:
1. Concatenates `chapters/*.md` into `<book>_completo.md` normalizing `../assets/...` -> `assets/...`
   and inserting a localized clickable Markdown Table of Contents (`I18N_LABELS`).
2. Merges `chapters/*.pdf` via PyMuPDF with:
   - `layout_profile`-matched Visual Cover + Paginated Table of Contents (`LINK_GOTO` clickable rows)
   - Continuous `1..N` footer page numbering matching the document's serif/sans typography
   - Hierarchical H1 / H2 / H3 PDF Bookmarks (`doc.set_toc`)
   - Lossless / color-preserving `DeviceGray` stream optimization.
"""

from __future__ import annotations

import html
import re
import shutil
import tempfile
import unicodedata
from pathlib import Path
from typing import Any

try:
    import pymupdf
except ImportError:
    pymupdf = None

from .compiler import (
    compress_pdf_grayscale_images,
    convert_md_batch_cdp,
    convert_md_to_pdf,
    resolve_gray_bits_from_color_mode,
)
from .utils import configure_pymupdf_quiet, get_i18n_labels, read_json_safe

configure_pymupdf_quiet(pymupdf)

EXCLUDED_DOC_SUFFIXES = (
    "_completo.md",
    "_consolidado.md",
    "readme.md",
    "figuras.md",
    "tabelas.md",
    "formulas.md",
)
EXCLUDED_PDF_SUFFIXES = (
    "_completo.pdf",
    "_consolidado.pdf",
    "figuras.pdf",
    "tabelas.pdf",
    "formulas.pdf",
)


def _natural_sort_key(p: Path) -> list[Any]:
    return [int(text) if text.isdigit() else text.lower() for text in re.split(r"(\d+)", p.stem)]


def _normalize_search_text(s: str) -> str:
    nfkd = unicodedata.normalize("NFKD", s)
    no_accents = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", re.sub(r"[^a-zA-Z0-9\s.]", " ", no_accents)).strip().lower()


def _strip_md_inline(text: str) -> str:
    t = re.sub(r"`([^`]+)`", r"\1", text)
    t = re.sub(r"\*\*([^*]+)\*\*", r"\1", t)
    t = re.sub(r"\*([^*]+)\*", r"\1", t)
    t = re.sub(r"(?<!\\)\\\((.+?)(?<!\\)\\\)", r"\1", t)
    t = re.sub(r"(?<!\\)\\\[(.+?)(?<!\\)\\\]", r"\1", t)
    t = re.sub(r"(?<!\\)\$((?:\\\$|[^$])+?)(?<!\\)\$", r"\1", t)
    t = t.replace(r"\$", "$").replace(r"\#", "#")
    t = re.sub(r"<[^>]+>", "", t)
    return re.sub(r"\s+", " ", t).strip()


def extract_chapter_title_from_md(md_path: Path) -> str:
    try:
        content = md_path.read_text(encoding="utf-8")
        match = re.search(r"^#\s+(.+)$", content, re.MULTILINE)
        if match:
            return _strip_md_inline(match.group(1).strip())
    except Exception:
        pass
    return md_path.stem.replace("_", " ").title()


def extract_headings_from_md(md_path: Path, max_level: int = 3) -> list[tuple[int, str]]:
    if not md_path.is_file():
        return []
    headings: list[tuple[int, str]] = []
    in_fence = False
    for raw_line in md_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = re.match(r"^(#{1,6})\s+(.+?)\s*#*$", stripped)
        if m:
            lvl = len(m.group(1))
            if lvl <= max_level:
                clean_title = _strip_md_inline(m.group(2))
                if clean_title:
                    headings.append((lvl, clean_title))
    return headings


def _normalize_md_asset_paths_to_root(md_text: str) -> str:
    out = re.sub(r"(!\[[^\]]*\]\()(?:\.\./)+assets/", r"\1assets/", md_text)
    out = re.sub(
        r'(<img\b[^>]*?\bsrc=["\'])(?:\.\./)+assets/',
        r"\1assets/",
        out,
        flags=re.IGNORECASE,
    )
    return out


def _strip_layout_comments(md_text: str) -> tuple[str, str | None]:
    m = re.search(r"<!--\s*layout:\s*([A-Za-z0-9_-]+)\s*-->", md_text)
    found = m.group(1).strip() if m else None
    cleaned = re.sub(r"<!--\s*layout:[^>]+-->\s*", "", md_text).strip()
    return cleaned, found


def _logical_chapter_group_key(md_path: Path) -> str:
    """Groups split sub-batches of the same chapter (`cap_01_part1_pt-BR`, `cap_01_part2_pt-BR` -> `cap_01_pt-BR`)."""
    return re.sub(r"_part\d+(?=(?:_[A-Za-z-]+)?$)", "", md_path.stem, flags=re.IGNORECASE)


def _discover_chapter_md_files(search_dir: Path, clean_suf: str) -> list[Path]:
    pattern = f"*{clean_suf}.md" if clean_suf else "*.md"
    md_files = sorted(
        [
            f
            for f in search_dir.glob(pattern)
            if not f.name.startswith("_") and not f.name.lower().endswith(EXCLUDED_DOC_SUFFIXES)
        ],
        key=_natural_sort_key,
    )
    if not md_files and clean_suf:
        md_files = sorted(
            [
                f
                for f in search_dir.glob("*.md")
                if not f.name.startswith("_") and not f.name.lower().endswith(EXCLUDED_DOC_SUFFIXES)
            ],
            key=_natural_sort_key,
        )
    return md_files


def _resolve_continuous_flow(
    bdir: Path,
    continuous_flow: str | bool = "auto",
) -> tuple[bool, dict[str, Any], dict[str, Any]]:
    prof_path = bdir / "layout_profile.json"
    ckpt_path = bdir / "checkpoint.json"
    prof = read_json_safe(prof_path, default={}) if prof_path.is_file() else {}
    ckpt = read_json_safe(ckpt_path, default={}) if ckpt_path.is_file() else {}
    if not isinstance(prof, dict):
        prof = {}
    if not isinstance(ckpt, dict):
        ckpt = {}

    if isinstance(continuous_flow, bool):
        return continuous_flow, prof, ckpt

    norm = str(continuous_flow or "auto").strip().lower()
    if norm in ("true", "1", "yes", "continuous"):
        return True, prof, ckpt
    if norm in ("false", "0", "no", "chapters"):
        return False, prof, ckpt

    if "continuous_flow_recommended" in ckpt:
        return bool(ckpt["continuous_flow_recommended"]), prof, ckpt

    det_mode = str(prof.get("detected_layout_mode", "book"))
    batches = ckpt.get("batches") if isinstance(ckpt.get("batches"), list) else []
    has_real_chapters = (
        bool(ckpt.get("has_native_toc"))
        or bool(ckpt.get("has_real_chapters"))
        or any(b.get("chapter_num") is not None for b in batches if isinstance(b, dict))
    )
    use_cont = (not has_real_chapters) and det_mode in (
        "ieee-2col",
        "paper-2col",
        "paper-1col",
        "prose",
        "report",
        "datasheet",
    )
    return use_cont, prof, ckpt


def merge_markdown_chapters(
    book_dir: str | Path,
    output_filename: str | None = None,
    lang_suffix: str = "",
    ui_lang: str = "pt-BR",
    output_path: str | Path | None = None,
    book_title: str | None = None,
    cover_image: Path | None = None,
    front_matter_md: Path | None = None,
    toc_depth: int = 1,
    continuous_flow: bool = False,
    layout_mode_hint: str | None = None,
) -> Path:
    bdir = Path(book_dir).expanduser().resolve()
    chapters_dir = bdir / "chapters"
    search_dir = chapters_dir if chapters_dir.is_dir() else bdir
    labels = get_i18n_labels(ui_lang or lang_suffix)

    clean_suf = (
        lang_suffix.strip()
        if (lang_suffix and lang_suffix.strip().lower() not in ("orig", "original", "auto", "none"))
        else ""
    )
    pattern = f"*{clean_suf}.md" if clean_suf else "*.md"
    md_files = _discover_chapter_md_files(search_dir, clean_suf)

    if not md_files:
        raise FileNotFoundError(f"No chapter Markdown files found in {search_dir} matching '{pattern}'.")

    book_name = bdir.name
    if output_path is not None:
        out_md_path = Path(output_path).expanduser().resolve()
        out_md_path.parent.mkdir(parents=True, exist_ok=True)
    else:
        if not output_filename:
            suffix = f"_{clean_suf}" if clean_suf else ""
            output_filename = f"{book_name}_completo{suffix}.md"
        out_md_path = bdir / output_filename

    display_book_title = (book_title or book_name.replace("_", " ")).strip()
    detected_layout: str | None = layout_mode_hint
    toc_entries: list[tuple[int, str, str]] = []
    chapter_contents: list[str] = []

    if continuous_flow:
        eff_depth = max(toc_depth, 2)
        anchor_idx = 0
        for idx, f in enumerate(md_files, start=1):
            raw_norm = _normalize_md_asset_paths_to_root(f.read_text(encoding="utf-8").strip())
            clean_body, found_mode = _strip_layout_comments(raw_norm)
            if detected_layout is None and found_mode:
                detected_layout = found_mode

            headings = extract_headings_from_md(f, max_level=eff_depth)
            first_anchor = None
            for lvl, h_title in headings:
                if lvl <= eff_depth:
                    anchor_idx += 1
                    anc = f"section-{anchor_idx}"
                    if first_anchor is None:
                        first_anchor = anc
                    toc_entries.append((lvl, h_title, anc))

            if first_anchor:
                chapter_contents.append(f'<div id="{first_anchor}"></div>\n\n{clean_body}')
            elif idx == 1:
                anchor_idx += 1
                anc = f"section-{anchor_idx}"
                toc_entries.append((1, display_book_title, anc))
                chapter_contents.append(f'<div id="{anc}"></div>\n\n{clean_body}')
            else:
                chapter_contents.append(clean_body)
    else:
        # Group multi-part batches (`cap_01_part1`, `cap_01_part2`) into logical chapters
        logical_groups: list[tuple[str, list[Path]]] = []
        group_index_map: dict[str, int] = {}
        for f in md_files:
            gkey = _logical_chapter_group_key(f)
            if gkey in group_index_map:
                logical_groups[group_index_map[gkey]][1].append(f)
            else:
                group_index_map[gkey] = len(logical_groups)
                logical_groups.append((gkey, [f]))

        for idx, (_gkey, parts) in enumerate(logical_groups, start=1):
            part_bodies: list[str] = []
            for pf in parts:
                raw_norm = _normalize_md_asset_paths_to_root(pf.read_text(encoding="utf-8").strip())
                clean_body, found_mode = _strip_layout_comments(raw_norm)
                if detected_layout is None and found_mode:
                    detected_layout = found_mode
                if clean_body:
                    part_bodies.append(clean_body)

            title = extract_chapter_title_from_md(parts[0])
            anchor = f"section-{idx}"
            toc_entries.append((1, title, anchor))

            if toc_depth >= 2:
                for pf in parts:
                    for lvl, h_title in extract_headings_from_md(pf, max_level=2):
                        if lvl == 2:
                            toc_entries.append((2, h_title, anchor))

            joined_chapter = "\n\n".join(part_bodies)
            page_break = '<div style="page-break-before: always;"></div>\n\n' if idx > 1 else ""
            tagged_content = f'{page_break}<div id="{anchor}"></div>\n\n{joined_chapter}'
            chapter_contents.append(tagged_content)

    toc_heading = labels["toc_heading"]
    toc_md = [f"# {toc_heading}\n"]
    for lvl, title, anchor in toc_entries:
        if lvl == 1:
            toc_md.append(f"- **[{title}](#{anchor})**")
        else:
            toc_md.append(f"  - [{title}](#{anchor})")
    toc_block = "\n".join(toc_md) + '\n\n<div style="page-break-before: always;"></div>\n\n'

    header_parts: list[str] = []
    if detected_layout:
        header_parts.append(f"<!-- layout: {detected_layout} -->\n")
    if cover_image is not None and cover_image.is_file():
        try:
            rel_cover = cover_image.resolve().relative_to(bdir.resolve()).as_posix()
        except ValueError:
            rel_cover = cover_image.name
        header_parts.append(f"![{labels['cover_bookmark']} — {display_book_title}]({rel_cover})\n")
        header_parts.append('<div style="page-break-before: always;"></div>\n')

    if not continuous_flow:
        header_parts.append(f"# {display_book_title}\n")

    if front_matter_md is not None and front_matter_md.is_file():
        fm_txt = _normalize_md_asset_paths_to_root(front_matter_md.read_text(encoding="utf-8").strip())
        fm_txt = re.sub(r"<!--\s*layout:[^>]+-->\s*", "", fm_txt)
        fm_txt = re.sub(r"<style>.*?</style>\s*", "", fm_txt, flags=re.DOTALL)
        header_parts.append(fm_txt + '\n\n<div style="page-break-before: always;"></div>\n')

    full_md = "\n".join(header_parts) + "\n" + toc_block + "\n\n".join(chapter_contents) + "\n"
    out_md_path.write_text(full_md, encoding="utf-8")
    return out_md_path


def _locate_headings_in_chapter_pdf(
    doc_ch: Any,
    headings: list[tuple[int, str]],
) -> list[tuple[int, str, int]]:
    if not headings or len(doc_ch) == 0:
        return []

    page_norm_texts = [_normalize_search_text(doc_ch[i].get_text("text")) for i in range(len(doc_ch))]
    located: list[tuple[int, str, int]] = []
    cursor_page = 0

    for lvl, title in headings:
        if lvl == 1 and not located:
            located.append((1, title, 1))
            continue

        needle = _normalize_search_text(title)
        short_needle = needle[:48].strip()
        found_idx: int | None = None

        if short_needle:
            for pi in range(cursor_page, len(page_norm_texts)):
                if short_needle in page_norm_texts[pi]:
                    found_idx = pi
                    break
            if found_idx is None:
                words = needle.split()
                if len(words) >= 2:
                    probe = " ".join(words[: min(4, len(words))])
                    for pi in range(cursor_page, len(page_norm_texts)):
                        if probe in page_norm_texts[pi]:
                            found_idx = pi
                            break

        if found_idx is None:
            found_idx = cursor_page
        else:
            cursor_page = found_idx

        located.append((lvl, title, found_idx + 1))
    return located


def _build_visual_toc_pdf(
    book_title: str,
    toc_rows: list[dict[str, Any]],
    pre_chapter_pages: int,
    temp_dir: Path,
    labels: dict[str, str],
    layout_profile: dict[str, Any] | None = None,
    include_cover_banner: bool = True,
    data_dir: str | Path | None = None,
) -> Path:
    prof = layout_profile if isinstance(layout_profile, dict) else {}
    toc_heading_str = labels["toc_heading"]
    is_sans = prof.get("dominant_typography") == "sans"
    row_font = (
        '-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif'
        if is_sans
        else '"Times New Roman", Times, serif'
    )
    toc_layout = "slides" if prof.get("detected_layout_mode") == "slides" else "book"

    rows_html: list[str] = []
    for row in toc_rows:
        lvl = int(row.get("level", 1))
        ch_title = html.escape(row["title"]).replace("$", "&#36;")
        real_page = int(row["rel_page"]) + pre_chapter_pages
        row_cls = "toc-row toc-row-l1" if lvl == 1 else "toc-row toc-row-l2"
        rows_html.append(
            f'<div class="{row_cls}">'
            f'<span class="toc-title">{ch_title}</span>'
            f'<span class="toc-dots"></span>'
            f'<span class="toc-page">{real_page}</span>'
            f"</div>"
        )

    safe_book_title = html.escape(book_title).replace("$", "&#36;")
    sec_count = sum(1 for r in toc_rows if int(r.get("level", 1)) == 1)
    sub_label = labels["edition_subtitle"].format(n=sec_count)
    banner_html = ""
    if include_cover_banner:
        banner_html = (
            f'<div class="book-cover-header no-math">\n'
            f'  <div class="book-cover-title">{safe_book_title}</div>\n'
            f'  <p class="book-cover-sub">{html.escape(sub_label)}</p>\n'
            f"</div>\n\n"
        )

    toc_md = f"""<!-- layout: {toc_layout} -->
<style>
  .book-cover-header {{
    text-align: center;
    padding: 1.1rem 0 0.95rem 0;
    margin-bottom: 1.3rem;
    border-bottom: 1.5pt solid #111;
  }}
  .book-cover-title {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    font-size: 21pt;
    font-weight: 700;
    color: #000;
    margin: 0 0 0.35rem 0;
    line-height: 1.2;
  }}
  .book-cover-sub {{
    font-family: {row_font};
    font-size: 10.8pt;
    font-style: italic;
    color: #444;
    margin: 0;
    text-indent: 0 !important;
    text-align: center !important;
  }}
  .toc-heading {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    font-size: 17.5pt;
    font-weight: 700;
    margin: 0.2rem 0 0.95rem 0;
    padding-bottom: 0.35rem;
    border-bottom: 1.2pt solid #111;
    color: #000;
  }}
  .toc-list {{
    width: 100%;
  }}
  .toc-row {{
    display: flex;
    align-items: flex-end;
    gap: 6px;
    font-family: {row_font};
    line-height: 1.25;
    page-break-inside: avoid;
    break-inside: avoid;
  }}
  .toc-row-l1 {{
    margin-top: 0.40rem;
    margin-bottom: 0.15rem;
    font-size: 10.2pt;
    font-weight: 700;
  }}
  .toc-row-l2 {{
    margin-bottom: 0.12rem;
    padding-left: 1.35rem;
    font-size: 9.4pt;
    font-weight: 400;
  }}
  .toc-title {{
    flex: 0 1 auto;
    color: #111;
  }}
  .toc-dots {{
    flex: 1 1 auto;
    border-bottom: 0.65pt dotted #888;
    min-width: 16px;
    transform: translateY(-2px);
  }}
  .toc-page {{
    flex: 0 0 auto;
    font-variant-numeric: tabular-nums;
    font-weight: 600;
    color: #111;
    min-width: 24px;
    text-align: right;
  }}
</style>

{banner_html}<div class="toc-heading no-math">{html.escape(toc_heading_str)}</div>
<div class="toc-list no-math">
{chr(10).join(rows_html)}
</div>
"""
    toc_md_path = temp_dir / "_visual_toc.md"
    toc_pdf_path = temp_dir / "_visual_toc.pdf"
    toc_md_path.write_text(toc_md, encoding="utf-8")
    convert_md_to_pdf(
        toc_md_path,
        toc_pdf_path,
        layout=toc_layout,
        no_page_numbers=True,
        gray_bits="0",
        layout_profile=prof,
        data_dir=data_dir,
    )
    return toc_pdf_path


def _add_clickable_toc_links(
    merged_doc: Any,
    toc_start_page_idx: int,
    toc_page_count: int,
    toc_rows: list[dict[str, Any]],
    toc_heading_str: str,
) -> int:
    """Adds clickable `LINK_GOTO` hotspots on every visual TOC row across all localized languages."""
    added = 0
    cursor_toc_page = toc_start_page_idx
    cursor_y = 0.0
    toc_end_page_idx = min(toc_start_page_idx + toc_page_count, len(merged_doc))

    if toc_page_count > 0 and toc_start_page_idx < len(merged_doc):
        p0 = merged_doc[toc_start_page_idx]
        heading_y1: float | None = None
        try:
            for blk in p0.get_text("dict").get("blocks", []):
                if blk.get("type") != 0:
                    continue
                for ln in blk.get("lines", []):
                    spans = ln.get("spans", [])
                    ln_txt = "".join(s.get("text", "") for s in spans).strip()
                    max_sz = max((float(s.get("size", 0.0)) for s in spans), default=0.0)
                    if ln_txt.lower() == toc_heading_str.lower() and 12.5 <= max_sz <= 22.0:
                        heading_y1 = float(ln["bbox"][3])
                        break
                if heading_y1 is not None:
                    break
        except Exception:
            heading_y1 = None
        if heading_y1 is not None:
            cursor_y = heading_y1
        else:
            hdr_rects = p0.search_for(toc_heading_str)
            if hdr_rects:
                cursor_y = hdr_rects[-1].y1

    for row in toc_rows:
        target_zero_idx = int(row["final_page"]) - 1
        if target_zero_idx < 0 or target_zero_idx >= len(merged_doc):
            continue
        title = row["title"].strip()
        if not title:
            continue
        probes = [title[:42].strip()]
        if len(title) > 28:
            probes.append(title[:28].strip())
        if len(title) > 16:
            probes.append(title[:16].strip())
        probes = [p for p in dict.fromkeys(probes) if p]
        page_label = str(row["final_page"])

        for tp_idx in range(cursor_toc_page, toc_end_page_idx):
            page = merged_doc[tp_idx]
            min_y = cursor_y if tp_idx == cursor_toc_page else 0.0
            matched_rect = None
            for probe in probes:
                rects = [r for r in page.search_for(probe) if r.y0 >= min_y - 2.0]
                if rects:
                    rects.sort(key=lambda r: (r.y0, r.x0))
                    matched_rect = rects[0]
                    break
            if matched_rect is not None:
                r = matched_rect
                row_y1 = r.y1
                try:
                    num_rects = [
                        pymupdf.Rect(wx0, wy0, wx1, wy1)
                        for wx0, wy0, wx1, wy1, wtxt, *_ in page.get_text("words")
                        if wtxt.strip() == page_label
                        and wx0 >= page.rect.width * 0.70
                        and r.y0 - 3.0 <= wy0 <= r.y0 + 48.0
                    ]
                    if num_rects:
                        num_rects.sort(key=lambda nr: nr.y0)
                        row_y1 = max(row_y1, num_rects[0].y1)
                except Exception:
                    pass

                right_pad = max(28.0, page.rect.width * 0.075)
                full_row_rect = pymupdf.Rect(
                    max(16.0, r.x0 - 2.0),
                    r.y0 - 1.2,
                    max(r.x1 + 10.0, page.rect.width - right_pad),
                    row_y1 + 1.2,
                )
                page.insert_link(
                    {
                        "kind": pymupdf.LINK_GOTO,
                        "from": full_row_rect,
                        "page": target_zero_idx,
                        "to": pymupdf.Point(0, 0),
                    }
                )
                cursor_toc_page = tp_idx
                cursor_y = row_y1
                added += 1
                break
    return added


def _stamp_continuous_page_numbers(
    merged_doc: Any,
    skip_first_pages: int = 0,
    layout_profile: dict[str, Any] | None = None,
) -> None:
    prof = layout_profile if isinstance(layout_profile, dict) else {}
    font_name = "helv" if prof.get("dominant_typography") == "sans" else "tiro"

    for idx, page in enumerate(merged_doc):
        if idx < skip_first_pages:
            continue
        pw = float(page.rect.width)
        ph = float(page.rect.height)
        band_h = max(32.0, min(48.0, ph * 0.058))
        footer_top = ph - band_h
        footer_bot = ph - max(10.0, ph * 0.018)

        needs_redact = False
        try:
            words = page.get_text("words")
            for w_idx, (x0, y0, x1, y1, wtxt, *_) in enumerate(words):
                cx = (x0 + x1) / 2.0
                if not (
                    y0 >= footer_top
                    and y1 <= footer_bot
                    and (pw * 0.44) <= cx <= (pw * 0.56)
                    and re.fullmatch(r"\d{1,4}", wtxt.strip())
                ):
                    continue
                has_sibling = any(
                    o_idx != w_idx and abs(oy0 - y0) < 6.0 and (ox1 < x0 - 2.0 or ox0 > x1 + 2.0)
                    for o_idx, (ox0, oy0, ox1, _oy1, *_rest) in enumerate(words)
                )
                if has_sibling:
                    continue
                pad_rect = pymupdf.Rect(x0 - 4.0, y0 - 2.0, x1 + 4.0, y1 + 2.0)
                page.add_redact_annot(pad_rect, fill=(1, 1, 1))
                needs_redact = True
            if needs_redact:
                page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE)
        except Exception:
            pass

        label = str(idx + 1)
        box_top = ph - max(28.0, min(42.0, ph * 0.050))
        box = pymupdf.Rect(pw * 0.35, box_top, pw * 0.65, box_top + 20.0)
        page.insert_textbox(
            box,
            label,
            fontsize=9.5,
            fontname=font_name,
            color=(0.2, 0.2, 0.2),
            align=pymupdf.TEXT_ALIGN_CENTER,
        )


def _sanitize_pdf_toc_levels(raw_toc: list[list[Any]]) -> list[list[Any]]:
    clean: list[list[Any]] = []
    prev_lvl = 0
    for item in raw_toc:
        lvl = max(1, int(item[0]))
        if prev_lvl == 0:
            lvl = 1
        elif lvl > prev_lvl + 1:
            lvl = prev_lvl + 1
        clean.append([lvl, str(item[1]), int(item[2])])
        prev_lvl = lvl
    return clean


def merge_pdf_chapters(
    book_dir: str | Path,
    output_filename: str | None = None,
    lang_suffix: str = "",
    ui_lang: str = "pt-BR",
    output_path: str | Path | None = None,
    include_visual_toc: bool = True,
    continuous_page_numbers: bool = True,
    color_mode: str = "auto",
    gray_bits: str | int | None = None,
    book_title: str | None = None,
    cover_image: Path | None = None,
    front_matter_md: Path | None = None,
    toc_depth: int = 1,
    continuous_flow: bool = False,
    data_dir: str | Path | None = None,
) -> dict[str, Any]:
    if pymupdf is None:
        raise RuntimeError("PyMuPDF (pymupdf) is not installed.")

    bdir = Path(book_dir).expanduser().resolve()
    chapters_dir = bdir / "chapters"
    search_dir = chapters_dir if chapters_dir.is_dir() else bdir
    labels = get_i18n_labels(ui_lang or lang_suffix)

    prof_path = bdir / "layout_profile.json"
    prof = read_json_safe(prof_path, default={}) if prof_path.is_file() else {}
    if not isinstance(prof, dict):
        prof = {}

    clean_suf = (
        lang_suffix.strip()
        if (lang_suffix and lang_suffix.strip().lower() not in ("orig", "original", "auto", "none"))
        else ""
    )
    md_files = _discover_chapter_md_files(search_dir, clean_suf)

    pdf_pattern = f"*{clean_suf}.pdf" if clean_suf else "*.pdf"
    pdf_files = sorted(
        [
            f
            for f in search_dir.glob(pdf_pattern)
            if not f.name.startswith("_") and not f.name.lower().endswith(EXCLUDED_PDF_SUFFIXES)
        ],
        key=_natural_sort_key,
    )
    if not pdf_files and clean_suf:
        pdf_files = sorted(
            [
                f
                for f in search_dir.glob("*.pdf")
                if not f.name.startswith("_") and not f.name.lower().endswith(EXCLUDED_PDF_SUFFIXES)
            ],
            key=_natural_sort_key,
        )

    if not md_files and not pdf_files:
        raise FileNotFoundError(
            f"No chapter Markdown or PDF files found in {search_dir} matching suffix '{clean_suf}'."
        )

    book_name = bdir.name
    display_book_title = (book_title or book_name.replace("_", " ")).strip()
    if output_path is not None:
        out_pdf_path = Path(output_path).expanduser().resolve()
        out_pdf_path.parent.mkdir(parents=True, exist_ok=True)
    else:
        if not output_filename:
            suffix = f"_{clean_suf}" if clean_suf else ""
            output_filename = f"{book_name}_completo{suffix}.pdf"
        out_pdf_path = bdir / output_filename

    cover_pages = 1 if (cover_image is not None and cover_image.is_file()) else 0
    front_pdf_path: Path | None = None
    front_pages = 0
    toc_pdf_path: Path | None = None
    toc_page_count = 0
    clickable_links_added = 0
    total_merged_pages = 0
    bookmarks_count = 0
    total_katex_errors = 0
    total_missing_images = 0
    batches_consolidated = len(md_files) if md_files else len(pdf_files)

    tmp_ctx = tempfile.TemporaryDirectory(prefix="st_merge_toc_")
    try:
        tmp_dir = Path(tmp_ctx.name)
        chapter_infos: list[dict[str, Any]] = []
        rel_page_cursor = 1
        ref_page_rect = pymupdf.Rect(0, 0, 595.28, 841.89)
        toc_rows: list[dict[str, Any]] = []

        if continuous_flow and md_files:
            # Continuous single-pass body compilation: zero artificial page breaks between batches!
            body_chunks: list[str] = []
            detected_layout: str | None = None
            for f in md_files:
                raw_norm = _normalize_md_asset_paths_to_root(f.read_text(encoding="utf-8").strip())
                clean_body, found_mode = _strip_layout_comments(raw_norm)
                if detected_layout is None and found_mode:
                    detected_layout = found_mode
                if clean_body:
                    body_chunks.append(clean_body)

            resolved_layout = detected_layout or str(prof.get("detected_layout_mode", "paper-2col"))
            cont_md_path = tmp_dir / "_continuous_body.md"
            cont_pdf_path = tmp_dir / "_continuous_body.pdf"
            cont_md_path.write_text(
                f"<!-- layout: {resolved_layout} -->\n\n" + "\n\n".join(body_chunks) + "\n",
                encoding="utf-8",
            )

            comp_rep = convert_md_to_pdf(
                cont_md_path,
                cont_pdf_path,
                layout=resolved_layout,
                no_page_numbers=True,
                color_mode="preserve",
                asset_base_dir=bdir,
                layout_profile=prof,
                data_dir=data_dir,
            )
            total_katex_errors += int(comp_rep.get("katex_errors_count", 0))
            total_missing_images += int(comp_rep.get("missing_images_count", 0))

            md_headings = extract_headings_from_md(cont_md_path, max_level=3)
            if not md_headings:
                md_headings = [(1, display_book_title)]

            with pymupdf.open(cont_pdf_path) as doc_body:
                body_pages = len(doc_body)
                if body_pages > 0:
                    ref_page_rect = pymupdf.Rect(doc_body[0].rect)
                located_headings = _locate_headings_in_chapter_pdf(doc_body, md_headings)

            chapter_infos.append(
                {
                    "pdf_path": cont_pdf_path,
                    "title": display_book_title,
                    "pages": body_pages,
                    "start_page": 1,
                    "located_headings": located_headings,
                    "existing_sub_toc": [],
                }
            )

            eff_toc_depth = max(toc_depth, 2)
            for lvl, h_title, rel_p in located_headings:
                if lvl == 1 or (lvl == 2 and eff_toc_depth >= 2):
                    toc_rows.append({"level": lvl, "title": h_title, "rel_page": rel_p})
            if not toc_rows:
                toc_rows.append({"level": 1, "title": display_book_title, "rel_page": 1})
        else:
            # Chaptered mode: stitch multi-part chapters & batch-compile any missing PDFs in 1 CDP session
            resolved_chapters: list[tuple[Path, Path]] = []
            if md_files:
                logical_groups: list[tuple[str, list[Path]]] = []
                group_index_map: dict[str, int] = {}
                for f in md_files:
                    gkey = _logical_chapter_group_key(f)
                    if gkey in group_index_map:
                        logical_groups[group_index_map[gkey]][1].append(f)
                    else:
                        group_index_map[gkey] = len(logical_groups)
                        logical_groups.append((gkey, [f]))

                compile_jobs: list[tuple[str | Path, str | Path | None]] = []
                for gkey, parts in logical_groups:
                    if len(parts) == 1:
                        src_md = parts[0]
                        target_pdf = src_md.with_suffix(".pdf")
                        if (not target_pdf.is_file()) or (target_pdf.stat().st_mtime < src_md.stat().st_mtime):
                            compile_jobs.append((src_md, target_pdf))
                        resolved_chapters.append((src_md, target_pdf))
                    else:
                        part_bodies = []
                        first_mode: str | None = None
                        for pf in parts:
                            raw_norm = _normalize_md_asset_paths_to_root(pf.read_text(encoding="utf-8").strip())
                            clean_body, found_mode = _strip_layout_comments(raw_norm)
                            if first_mode is None and found_mode:
                                first_mode = found_mode
                            if clean_body:
                                part_bodies.append(clean_body)
                        hdr = f"<!-- layout: {first_mode} -->\n\n" if first_mode else ""
                        stitched_md = tmp_dir / f"_{gkey}.md"
                        stitched_md.write_text(hdr + "\n\n".join(part_bodies) + "\n", encoding="utf-8")
                        target_pdf = search_dir / f"{gkey}.pdf"
                        compile_jobs.append((stitched_md, target_pdf))
                        resolved_chapters.append((stitched_md, target_pdf))

                if compile_jobs:
                    batch_reps = convert_md_batch_cdp(
                        jobs=compile_jobs,
                        layout="auto",
                        no_page_numbers=True,
                        color_mode="preserve",
                        asset_base_dir=bdir,
                        layout_profile=prof,
                        data_dir=data_dir,
                    )
                    total_katex_errors += sum(int(r.get("katex_errors_count", 0)) for r in batch_reps)
                    total_missing_images += sum(int(r.get("missing_images_count", 0)) for r in batch_reps)
            else:
                for pf in pdf_files:
                    resolved_chapters.append((pf.with_suffix(".md"), pf))

            for idx_f, (corresponding_md, f) in enumerate(resolved_chapters):
                title = (
                    extract_chapter_title_from_md(corresponding_md)
                    if corresponding_md.is_file()
                    else f.stem.replace("_", " ").title()
                )
                md_headings = (
                    extract_headings_from_md(corresponding_md, max_level=3)
                    if corresponding_md.is_file()
                    else []
                )

                with pymupdf.open(f) as doc_ch:
                    ch_pages = len(doc_ch)
                    if idx_f == 0 and ch_pages > 0:
                        ref_page_rect = pymupdf.Rect(doc_ch[0].rect)
                    located_headings = _locate_headings_in_chapter_pdf(doc_ch, md_headings)
                    existing_sub_toc = doc_ch.get_toc(simple=False) or []

                chapter_infos.append(
                    {
                        "pdf_path": f,
                        "title": title,
                        "pages": ch_pages,
                        "start_page": rel_page_cursor,
                        "located_headings": located_headings,
                        "existing_sub_toc": existing_sub_toc,
                    }
                )
                rel_page_cursor += ch_pages

            for ch in chapter_infos:
                toc_rows.append({"level": 1, "title": ch["title"], "rel_page": ch["start_page"]})
                if toc_depth >= 2:
                    for lvl, h_title, rel_p in ch["located_headings"]:
                        if lvl == 2:
                            toc_rows.append(
                                {"level": 2, "title": h_title, "rel_page": ch["start_page"] + rel_p - 1}
                            )

        # Build layout_profile aligned to actual chapter PDF dimensions
        ref_w_mm = round(float(ref_page_rect.width) * 25.4 / 72.0, 1)
        ref_h_mm = round(float(ref_page_rect.height) * 25.4 / 72.0, 1)
        toc_prof = {
            **prof,
            "page_width_mm": ref_w_mm,
            "page_height_mm": ref_h_mm,
            "orientation": "landscape" if ref_w_mm > ref_h_mm * 1.05 else "portrait",
            "mirror_geometry": True,
        }

        if front_matter_md is not None and front_matter_md.is_file():
            front_pdf_path = tmp_dir / "_front_matter.pdf"
            convert_md_to_pdf(
                front_matter_md,
                front_pdf_path,
                layout="book",
                no_page_numbers=True,
                gray_bits="0",
                asset_base_dir=bdir,
                layout_profile=toc_prof,
                data_dir=data_dir,
            )
            with pymupdf.open(front_pdf_path) as fd:
                front_pages = len(fd)

        if include_visual_toc:
            est_toc_pages = max(1, (len(toc_rows) + 34) // 36)
            actual_toc_pages = est_toc_pages
            show_banner = cover_pages == 0 and front_pages == 0
            for _pass in range(4):
                pre_pages = cover_pages + front_pages + actual_toc_pages
                toc_pdf_path = _build_visual_toc_pdf(
                    display_book_title,
                    toc_rows,
                    pre_pages,
                    tmp_dir,
                    labels=labels,
                    layout_profile=toc_prof,
                    include_cover_banner=show_banner,
                    data_dir=data_dir,
                )
                with pymupdf.open(toc_pdf_path) as td:
                    new_toc_pages = len(td)
                if new_toc_pages == actual_toc_pages:
                    break
                actual_toc_pages = new_toc_pages
            toc_page_count = actual_toc_pages

        merged_doc = pymupdf.open()
        raw_toc: list[list[Any]] = []

        if cover_pages > 0 and cover_image is not None:
            cover_page = merged_doc.new_page(width=ref_page_rect.width, height=ref_page_rect.height)
            cover_page.insert_image(ref_page_rect, filename=str(cover_image.resolve()), keep_proportion=True)
            raw_toc.append([1, labels["cover_bookmark"], 1])

        if front_pdf_path is not None and front_pdf_path.is_file():
            with pymupdf.open(front_pdf_path) as fd:
                merged_doc.insert_pdf(fd)
            raw_toc.append([1, labels["front_matter_bookmark"], cover_pages + 1])

        toc_start_idx = cover_pages + front_pages
        if toc_pdf_path is not None and toc_pdf_path.is_file():
            with pymupdf.open(toc_pdf_path) as td:
                merged_doc.insert_pdf(td)
            raw_toc.append([1, labels["toc_heading"], toc_start_idx + 1])

        pre_chapter_pages = cover_pages + front_pages + toc_page_count
        for row in toc_rows:
            row["final_page"] = int(row["rel_page"]) + pre_chapter_pages

        current_page = pre_chapter_pages
        for ch in chapter_infos:
            ch["final_start_page"] = current_page + 1
            located = ch["located_headings"]
            if located:
                if located[0][0] != 1:
                    raw_toc.append([1, ch["title"], current_page + 1])
                for lvl, h_title, rel_p in located:
                    raw_toc.append([lvl, h_title, current_page + rel_p])
            else:
                raw_toc.append([1, ch["title"], current_page + 1])
                for item in ch["existing_sub_toc"]:
                    lvl, sub_title, p_num = int(item[0]), str(item[1]), int(item[2])
                    raw_toc.append([min(3, lvl + 1), sub_title, current_page + p_num])

            with pymupdf.open(ch["pdf_path"]) as doc_ch:
                merged_doc.insert_pdf(doc_ch)
            current_page += ch["pages"]

        if include_visual_toc and toc_page_count > 0:
            clickable_links_added = _add_clickable_toc_links(
                merged_doc,
                toc_start_idx,
                toc_page_count,
                toc_rows,
                toc_heading_str=labels["toc_heading"],
            )

        if continuous_page_numbers and toc_prof.get("orientation") != "landscape":
            _stamp_continuous_page_numbers(
                merged_doc,
                skip_first_pages=cover_pages + front_pages,
                layout_profile=toc_prof,
            )

        clean_toc = _sanitize_pdf_toc_levels(raw_toc)
        bookmarks_count = len(clean_toc)
        merged_doc.set_toc(clean_toc)
        total_merged_pages = len(merged_doc)
        merged_doc.save(str(out_pdf_path), garbage=4, deflate=True)
        merged_doc.close()
    finally:
        tmp_ctx.cleanup()

    resolved_gray = resolve_gray_bits_from_color_mode(color_mode=color_mode, gray_bits=gray_bits)
    gray_stats = compress_pdf_grayscale_images(out_pdf_path, gray_bits=resolved_gray)

    return {
        "merged_pdf": str(out_pdf_path),
        "chapters_merged": batches_consolidated,
        "logical_sections_compiled": len(chapter_infos),
        "continuous_flow": continuous_flow,
        "total_pages": total_merged_pages,
        "toc_pages": toc_page_count,
        "clickable_toc_links": clickable_links_added,
        "bookmarks_count": bookmarks_count,
        "total_katex_errors": total_katex_errors,
        "total_missing_images": total_missing_images,
        "gray_stats": gray_stats,
    }


def merge_document_volume(
    book_dir: str | Path,
    lang: str = "pt-BR",
    title: str | None = None,
    toc_depth: int = 1,
    color_mode: str = "auto",
    include_visual_toc: bool = True,
    continuous_page_numbers: bool = True,
    cover_image: str | Path | None = None,
    front_matter_md: str | Path | None = None,
    continuous_flow: str | bool = "auto",
    clean_temp: bool = True,
    data_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Full end-to-end consolidation producing `<doc>_completo.md` + `<doc>_completo.pdf`."""
    bdir = Path(book_dir).expanduser().resolve()
    if not bdir.is_dir():
        raise FileNotFoundError(f"Document output directory not found: {bdir}")

    use_continuous, prof, _ckpt = _resolve_continuous_flow(bdir, continuous_flow=continuous_flow)
    cover_p = Path(cover_image).expanduser().resolve() if cover_image else None
    front_p = Path(front_matter_md).expanduser().resolve() if front_matter_md else None

    merged_md = merge_markdown_chapters(
        bdir,
        lang_suffix=lang,
        ui_lang=lang,
        book_title=title,
        cover_image=cover_p,
        front_matter_md=front_p,
        toc_depth=toc_depth,
        continuous_flow=use_continuous,
        layout_mode_hint=prof.get("detected_layout_mode") if isinstance(prof, dict) else None,
    )
    pdf_report = merge_pdf_chapters(
        bdir,
        lang_suffix=lang,
        ui_lang=lang,
        include_visual_toc=include_visual_toc,
        continuous_page_numbers=continuous_page_numbers,
        color_mode=color_mode,
        book_title=title,
        cover_image=cover_p,
        front_matter_md=front_p,
        toc_depth=toc_depth,
        continuous_flow=use_continuous,
        data_dir=data_dir,
    )

    temp_cleaned = False
    temp_root = bdir / ".temp"
    if clean_temp and temp_root.is_dir():
        shutil.rmtree(temp_root, ignore_errors=True)
        temp_cleaned = True

    return {
        "status": "success",
        "book_dir": str(bdir),
        "merged_markdown": str(merged_md),
        **pdf_report,
        "temp_cleaned": temp_cleaned,
    }
