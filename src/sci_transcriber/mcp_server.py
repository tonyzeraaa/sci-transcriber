"""
mcp_server.py
Hardened Pure-Stdlib JSON-RPC 2.0 Stdio MCP Server + SEP-1865 MCP App Provider:
- Isolates OS `fd 1` at startup (`os.dup(1)` + `os.dup2(2, 1)`) so C-level `libmupdf` / `OpenCV`
  or stray `print()` calls can never corrupt the MCP JSON-RPC stdout pipe.
- Declares `capabilities: {"tools": {}, "resources": {}}` and serves `ui://sci-transcriber/app.html`
  with MIME `text/html;profile=mcp-app`.
- Dispatches `tools/call` concurrently via `ThreadPoolExecutor(max_workers=8)` so long OCR or
  Chrome Headless jobs never block UI pings or state updates.
"""

from __future__ import annotations

import argparse
from concurrent.futures import Future, ThreadPoolExecutor, wait
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import traceback
from typing import Any, BinaryIO

APP_URI = "ui://sci-transcriber/app.html"
APP_MIME = "text/html;profile=mcp-app"
SUPPORTED_PROTOCOL_VERSIONS = frozenset(
    {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}
)

PANE_META = {
    "ui": {"resourceUri": APP_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {
                "type": "aux_pane",
                "title": "Sci-Transcriber",
                "hideFloatingComposer": True,
            },
            {
                "type": "global",
                "title": "Sci-Transcriber",
            },
        ]
    },
}

APP_ONLY_META = {"ui": {"visibility": ["app"]}}


def _build_tool_definitions() -> list[dict[str, Any]]:
    return [
        {
            "name": "open_transcriber_panel",
            "title": "Sci-Transcriber Studio",
            "description": (
                "Opens or updates the interactive Sci-Transcriber visual dashboard (MCP App) in the "
                "side pane to inspect PDFs (Motor Camaleao X-Ray), choose operation mode, select chapters/"
                "pages, manage technical glossary terms, and launch transcription or instant extraction."
            ),
            "_meta": PANE_META,
            "inputSchema": {
                "type": "object",
                "properties": {
                    "pdf_path": {
                        "type": "string",
                        "description": "Optional path to a PDF file to inspect immediately upon opening.",
                    },
                    "workspace_dir": {
                        "type": "string",
                        "description": "Optional workspace root directory to scan for input PDFs.",
                    },
                    "output_dir": {
                        "type": "string",
                        "description": "Optional output directory for project glossary and checkpoint state.",
                    },
                },
            },
        },
        {
            "name": "inspect_pdf",
            "title": "Inspect PDF (Camaleao X-Ray)",
            "description": (
                "Instant (<0.15s, zero tokens) structural X-Ray of a PDF. Classifies document genre/layout "
                "('ieee-2col', 'paper-2col', 'paper-1col', 'book', 'prose', 'manual', 'datasheet', 'report', "
                "'slides'), measures physical page size in mm, typography (serif vs sans), color presence, "
                "digital vs scanned mode, math/table cues, and native TOC chapters."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "pdf_path": {
                        "type": "string",
                        "description": "Path to the input PDF file.",
                    },
                    "workspace_dir": {
                        "type": "string",
                        "description": "Optional workspace root directory.",
                    },
                    "output_dir": {
                        "type": "string",
                        "description": "Optional target output directory for this document.",
                    },
                },
                "required": ["pdf_path"],
            },
        },
        {
            "name": "plan_document_batches",
            "title": "Plan Document Batches",
            "description": (
                "Plans agile parallelizable chapter/page batches (adaptive default: 6 pages for dense "
                "2-col/math/scanned PDFs, 8 pages for light prose/slides) for documents (> 10 pages) "
                "using native TOC or chapter heading heuristics. Writes locked idempotent checkpoint.json "
                "and layout_profile.json inside output_dir."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "pdf_path": {
                        "type": "string",
                        "description": "Path to the input PDF file.",
                    },
                    "output_dir": {
                        "type": "string",
                        "description": "Target output folder (default: <workspace>/output/<pdf_stem>).",
                    },
                    "max_batch_pages": {
                        "type": "integer",
                        "description": "Maximum pages per batch (omit or 0 for adaptive 6-8 pages/batch).",
                    },
                    "lang": {
                        "type": "string",
                        "description": "Target output language tag (e.g. 'orig', 'pt-BR', 'en', 'es').",
                    },
                },
                "required": ["pdf_path"],
            },
        },
        {
            "name": "analyze_pdf_batch",
            "title": "Analyze PDF Batch on Local CPU",
            "description": (
                "Runs the local CPU dual-mode preprocessor on a PDF or page range: renders 150 DPI 2x2 "
                "contact sheets, extracts vector text or runs parallel native OCR, crops high-res 300 DPI "
                "figures into <output_dir>/assets/, injects active lab/project glossary terms, pre-filters "
                "pages for 'formulas'/'bibliography' modes, and writes agent-readable draft_skeleton.md "
                "inside <output_dir>/.temp/<batch_id>/."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "pdf_path": {
                        "type": "string",
                        "description": "Path to the input PDF file.",
                    },
                    "output_dir": {
                        "type": "string",
                        "description": "Document output directory (e.g. 'output/My_Paper').",
                    },
                    "pages": {
                        "type": "string",
                        "description": "1-indexed page selection (e.g. 'all', '1-12', '18-27'). Default: 'all'.",
                    },
                    "batch_id": {
                        "type": "string",
                        "description": "Batch identifier isolating scratch under <output_dir>/.temp/<batch_id>/ (default: 'main').",
                    },
                    "fig_prefix": {
                        "type": "string",
                        "description": "Prefix for extracted figure filenames (e.g. 'fig', 'ch1_fig').",
                    },
                    "start_fig_index": {
                        "type": "integer",
                        "description": "Starting figure counter (default: 1).",
                    },
                    "ocr_lang": {
                        "type": "string",
                        "description": "Source PDF language prefix for OCR on scanned pages (e.g. 'en', 'pt').",
                    },
                    "crop_dpi": {
                        "type": "integer",
                        "description": "DPI for direct PDF figure cropping (default: 300).",
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["full", "digest", "formulas", "bibliography", "tables"],
                        "description": "Operation mode ('formulas' and 'bibliography' pre-filter pages to save tokens).",
                    },
                    "layout_override": {
                        "type": "string",
                        "description": "Optional explicit layout mode override (default: 'auto').",
                    },
                },
                "required": ["pdf_path"],
            },
        },
        {
            "name": "validate_markdown",
            "title": "Validate Markdown Before Compilation",
            "description": (
                "Validates Markdown syntax prior to PDF compilation: checks balanced LaTeX/KaTeX delimiters "
                "and braces (ignoring code blocks and currency), verifies all referenced images exist in "
                "assets/, rejects forbidden inline base64 images, and warns on large prose omissions."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "md_path": {
                        "type": "string",
                        "description": "Path to the Markdown file to validate.",
                    },
                    "draft_skeleton_path": {
                        "type": "string",
                        "description": "Optional path to draft_skeleton.md to check for unintentional omissions.",
                    },
                    "asset_base_dir": {
                        "type": "string",
                        "description": "Optional root folder for resolving relative assets/ paths.",
                    },
                },
                "required": ["md_path"],
            },
        },
        {
            "name": "compile_markdown_pdf",
            "title": "Compile Markdown to PDF (100% Offline KaTeX)",
            "description": (
                "Compiles one or multiple Markdown files to publication-grade PDF offline using bundled "
                "KaTeX and headless Chrome/Edge CDP (<0.5s/chapter in batch), applying Motor Camaleao "
                "page geometry and layout presets ('auto', 'book', 'prose', 'manual', 'datasheet', 'report', "
                "'paper-1col', 'paper-2col', 'ieee-2col', 'slides', 'slides-handout'), checking live "
                ".katex-error nodes, and applying color-safe DeviceGray optimization."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "md_paths": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of one or more .md file paths to compile.",
                    },
                    "output_pdf_path": {
                        "type": "string",
                        "description": "Optional explicit output PDF path (only when compiling a single .md file).",
                    },
                    "layout": {
                        "type": "string",
                        "enum": [
                            "auto",
                            "book",
                            "prose",
                            "manual",
                            "datasheet",
                            "report",
                            "paper-1col",
                            "paper-2col",
                            "ieee-2col",
                            "slides",
                            "slides-handout",
                        ],
                        "description": "Layout preset (default: 'auto' using <!-- layout: ... --> or layout_profile.json).",
                    },
                    "color_mode": {
                        "type": "string",
                        "enum": ["auto", "preserve", "grayscale", "grayscale-compact"],
                        "description": "Color handling: 'auto' (lossless DeviceGray on monochrome, full RGB on color), 'preserve', 'grayscale', or 'grayscale-compact'.",
                    },
                    "mirror_geometry": {
                        "type": "boolean",
                        "description": "Mirror original PDF physical page geometry from layout_profile.json (default: true; false standardizes on A4/Letter).",
                    },
                    "no_page_numbers": {
                        "type": "boolean",
                        "description": "Omit per-file footer page numbers (recommended for multi-chapter batches prior to merge_document_chapters).",
                    },
                    "asset_base_dir": {
                        "type": "string",
                        "description": "Optional base directory for resolving assets/.",
                    },
                    "cleanup_temp_dir": {
                        "type": "string",
                        "description": "Optional .temp/<batch_id> folder to delete automatically when compilation succeeds with 0 missing images.",
                    },
                },
                "required": ["md_paths"],
            },
        },
        {
            "name": "merge_document_chapters",
            "title": "Merge Multi-Chapter Document Volume",
            "description": (
                "Consolidates chapters/*.md (auto-compiling continuously without artificial mid-article "
                "page breaks for papers, or batch-compiling chapter PDFs in a single Chrome CDP session "
                "when workers skipped per-batch compilation) into <doc>_completo.md and <doc>_completo.pdf "
                "with multilingual Cover + clickable Visual Table of Contents (LINK_GOTO), continuous 1..N "
                "page numbering, hierarchical H1/H2/H3 PDF bookmarks, and DeviceGray lossless optimization."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "book_dir": {
                        "type": "string",
                        "description": "Path to the document output folder containing chapters/ and assets/.",
                    },
                    "lang": {
                        "type": "string",
                        "description": "Language code for TOC headings/bookmarks and chapter suffix (e.g. 'pt-BR', 'en', 'es', 'fr', 'de').",
                    },
                    "title": {
                        "type": "string",
                        "description": "Optional human-readable document title for Cover and TOC.",
                    },
                    "toc_depth": {
                        "type": "integer",
                        "enum": [1, 2],
                        "description": "TOC heading depth: 1 (H1 chapters) or 2 (H1 + H2 sections).",
                    },
                    "color_mode": {
                        "type": "string",
                        "enum": ["auto", "preserve", "grayscale", "grayscale-compact"],
                        "description": "Color handling on merged PDF.",
                    },
                    "continuous_flow": {
                        "type": "string",
                        "enum": ["auto", "true", "false"],
                        "description": "Compilation flow: 'auto' (continuous without page breaks between batches for papers/reports; chapter breaks for books/manuals), 'true', or 'false'.",
                    },
                    "cover_image": {
                        "type": "string",
                        "description": "Optional full-page cover image path.",
                    },
                    "front_matter_md": {
                        "type": "string",
                        "description": "Optional front-matter Markdown path inserted before the TOC.",
                    },
                    "clean_temp": {
                        "type": "boolean",
                        "description": "Clean <book_dir>/.temp/ scratch directory after successful merge (default: true).",
                    },
                },
                "required": ["book_dir"],
            },
        },
        {
            "name": "extract_figures_catalog",
            "title": "Extract All Figures & Catalog (Mode 2 — Zero Tokens)",
            "description": (
                "Mode 2 instant local extractor (~1-3s, zero AI tokens): extracts all figures and diagrams "
                "at native/300 DPI (using a zero-rasterization digital fast path + multi-line spatial captions, "
                "or parallel OCR + OpenCV on scans) and builds assets/, figuras.md, and figuras.pdf."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "pdf_path": {
                        "type": "string",
                        "description": "Path to the input PDF file.",
                    },
                    "output_dir": {
                        "type": "string",
                        "description": "Optional target output directory.",
                    },
                    "pages": {
                        "type": "string",
                        "description": "Page range (e.g. 'all', '1-15'). Default: 'all'.",
                    },
                    "crop_dpi": {
                        "type": "integer",
                        "description": "Target DPI for vector/scanned figure crops (default: 300).",
                    },
                    "include_inline_icons": {
                        "type": "boolean",
                        "description": "Include tiny inline UI button icons (default: false).",
                    },
                    "lang": {
                        "type": "string",
                        "description": "Catalog heading language ('pt-BR', 'en', 'es', 'fr', 'de').",
                    },
                    "ocr_lang": {
                        "type": "string",
                        "description": "Source PDF language for OCR on scanned pages (default: 'en').",
                    },
                    "compile_pdf": {
                        "type": "boolean",
                        "description": "Compile figuras.pdf automatically offline (default: true).",
                    },
                },
                "required": ["pdf_path"],
            },
        },
        {
            "name": "extract_tables_csv",
            "title": "Extract Tables to CSV & Markdown (Mode 4)",
            "description": (
                "Mode 4 dual-strategy table extractor (ruled grids + academic booktabs tables without "
                "vertical lines): exports UTF-8-BOM (.csv) files ready for Python/Excel/Origin into "
                "<output_dir>/tables/ plus consolidated tabelas.md."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "pdf_path": {
                        "type": "string",
                        "description": "Path to the input PDF file.",
                    },
                    "output_dir": {
                        "type": "string",
                        "description": "Optional target output directory.",
                    },
                    "pages": {
                        "type": "string",
                        "description": "Page range (default: 'all').",
                    },
                    "delimiter": {
                        "type": "string",
                        "enum": [",", ";"],
                        "description": "CSV column delimiter: ',' (standard) or ';' (Excel PT-BR/EU).",
                    },
                    "lang": {
                        "type": "string",
                        "description": "Catalog heading language (default: 'pt-BR').",
                    },
                    "compile_pdf": {
                        "type": "boolean",
                        "description": "Also compile tabelas.pdf offline (default: false).",
                    },
                },
                "required": ["pdf_path"],
            },
        },
        {
            "name": "export_formula_sheet_tex",
            "title": "Export Formula Sheet to LaTeX (.tex) (Mode 3)",
            "description": (
                "Mode 3 companion: converts a Markdown Formula Sheet (formulas.md) into a standalone, "
                "Overleaf/pdflatex-compilable LaTeX document (formulas.tex) with amsmath, amssymb, bm, "
                "siunitx, booktabs, and hyperref."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "md_path": {
                        "type": "string",
                        "description": "Path to the Markdown formula sheet (e.g. 'output/Doc/formulas.md').",
                    },
                    "output_tex_path": {
                        "type": "string",
                        "description": "Optional explicit .tex output path.",
                    },
                    "title": {
                        "type": "string",
                        "description": "Optional LaTeX document title.",
                    },
                    "lang": {
                        "type": "string",
                        "description": "Language tag (e.g. 'pt-BR', 'en').",
                    },
                },
                "required": ["md_path"],
            },
        },
        {
            "name": "save_bibtex_and_glossary",
            "title": "Validate & Save BibTeX + Technical Glossary (Mode 6)",
            "description": (
                "Mode 6 companion: validates BibTeX brace balance and citation keys, saves "
                "<output_dir>/referencias.bib, and updates <output_dir>/glossary.json (optionally "
                "merging terms into the persistent research-group lab_glossary.json)."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "output_dir": {
                        "type": "string",
                        "description": "Target document output directory.",
                    },
                    "bibtex_content": {
                        "type": "string",
                        "description": "Raw BibTeX entries (@article{...}, @book{...}) to validate and save.",
                    },
                    "glossary_entries": {
                        "type": "array",
                        "description": "List of technical glossary mappings.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "source": {"type": "string"},
                                "target": {"type": "string"},
                                "keep_original": {"type": "boolean"},
                                "notes": {"type": "string"},
                            },
                            "required": ["source"],
                        },
                    },
                    "merge_to_lab_glossary": {
                        "type": "boolean",
                        "description": "Also persist these terms into the shared group lab_glossary.json (default: false).",
                    },
                },
                "required": ["output_dir"],
            },
        },
        {
            "name": "mark_batch_done",
            "title": "Mark Batch Done in Checkpoint",
            "description": (
                "Atomically marks a batch_id as 'done' in checkpoint.json under an exclusive OS file lock "
                "(safe for concurrent chapter-worker subagents)."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "checkpoint_path": {
                        "type": "string",
                        "description": "Path to checkpoint.json.",
                    },
                    "batch_id": {
                        "type": "string",
                        "description": "Batch identifier (e.g. 'ch01', 'sec02_p1').",
                    },
                },
                "required": ["checkpoint_path", "batch_id"],
            },
        },
        {
            "name": "crop_pdf_region",
            "title": "Crop Custom PDF Region at 300 DPI",
            "description": (
                "Directly crops one or more normalized [ymin, xmin, ymax, xmax] (0..1000 scale) regions "
                "from a 1-indexed PDF page at 300+ DPI into assets/ with exact pHYs DPI metadata."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "pdf_path": {"type": "string", "description": "Path to input PDF."},
                    "page_num": {"type": "integer", "description": "1-indexed page number."},
                    "boxes": {
                        "type": "array",
                        "description": "List of {id, box: [ymin, xmin, ymax, xmax]} on 0..1000 scale.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"},
                                "box": {
                                    "type": "array",
                                    "items": {"type": "number"},
                                    "minItems": 4,
                                    "maxItems": 4,
                                },
                            },
                            "required": ["id", "box"],
                        },
                    },
                    "output_dir": {"type": "string", "description": "Destination assets/ folder."},
                    "dpi": {"type": "integer", "description": "Crop DPI (default: 300)."},
                    "grayscale": {"type": "boolean", "description": "Render crop in grayscale."},
                },
                "required": ["pdf_path", "page_num", "boxes", "output_dir"],
            },
        },
        # =====================================================================
        # App-Only Tools (Hidden from Model; used by ui://sci-transcriber/app.html)
        # =====================================================================
        {
            "name": "app_list_workspace_pdfs",
            "title": "List Workspace PDFs",
            "description": "Lists candidate PDF files in workspace input/ and project folders.",
            "_meta": APP_ONLY_META,
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace_dir": {"type": "string"},
                },
            },
        },
        {
            "name": "app_get_state",
            "title": "Get UI State & Glossaries",
            "description": "Returns persisted UI state, lab glossary, project glossary, and live checkpoint progress.",
            "_meta": APP_ONLY_META,
            "inputSchema": {
                "type": "object",
                "properties": {
                    "output_dir": {"type": "string"},
                    "workspace_dir": {"type": "string"},
                },
            },
        },
        {
            "name": "app_save_state",
            "title": "Save UI State",
            "description": "Eagerly persists UI configuration patch to state.json.",
            "_meta": APP_ONLY_META,
            "inputSchema": {
                "type": "object",
                "properties": {
                    "patch": {"type": "object"},
                },
                "required": ["patch"],
            },
        },
        {
            "name": "app_update_glossary",
            "title": "Update Lab or Project Glossary",
            "description": "Upserts, replaces, or deletes glossary entries in lab or project scope.",
            "_meta": APP_ONLY_META,
            "inputSchema": {
                "type": "object",
                "properties": {
                    "scope": {"type": "string", "enum": ["lab", "project"]},
                    "action": {"type": "string", "enum": ["upsert", "replace", "delete"]},
                    "output_dir": {"type": "string"},
                    "entries": {
                        "type": "array",
                        "items": {"type": "object"},
                    },
                },
                "required": ["scope", "entries"],
            },
        },
        {
            "name": "app_pick_pdf_file",
            "title": "Open Native OS PDF File Picker",
            "description": "Opens a native OS file chooser dialog for the user to select a PDF from anywhere on disk.",
            "_meta": APP_ONLY_META,
            "inputSchema": {
                "type": "object",
                "properties": {
                    "initial_dir": {"type": "string"},
                },
            },
        },
        {
            "name": "app_open_local_path",
            "title": "Open Local File or Folder in OS",
            "description": "Opens a generated file (PDF/MD/CSV) or output folder in the native OS file manager/viewer.",
            "_meta": APP_ONLY_META,
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                },
                "required": ["path"],
            },
        },
    ]


def _pick_pdf_via_os_dialog(initial_dir: str | Path | None = None) -> str | None:
    """Opens a native OS file picker dialog in a dedicated subprocess (thread-safe)."""
    init_path = ""
    if initial_dir:
        cand = Path(initial_dir).expanduser()
        if cand.is_dir():
            init_path = str(cand.resolve())

    if sys.platform == "win32":
        escaped_init = init_path.replace("'", "''")
        ps = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$f = New-Object System.Windows.Forms.Form; $f.TopMost = $true; $f.StartPosition = 'CenterScreen'; "
            "$d = New-Object System.Windows.Forms.OpenFileDialog; "
            "$d.Title = 'Selecionar arquivo PDF — Sci-Transcriber'; "
            "$d.Filter = 'Arquivos PDF (*.pdf)|*.pdf|Todos os arquivos (*.*)|*.*'; "
            + (f"$d.InitialDirectory = '{escaped_init}'; " if escaped_init else "")
            + "if ($d.ShowDialog($f) -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $d.FileName }"
        )
        res = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-Command", ps],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
            check=False,
        )
        chosen = (res.stdout or "").strip()
        return chosen if chosen else None

    if sys.platform == "darwin":
        script = 'POSIX path of (choose file of type {"pdf"} with prompt "Select a PDF file")'
        res = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        chosen = (res.stdout or "").strip()
        return chosen if chosen else None

    if shutil.which("zenity"):
        cmd = ["zenity", "--file-selection", "--title=Select PDF", "--file-filter=PDF files (*.pdf) | *.pdf"]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=180, check=False)
        chosen = (res.stdout or "").strip()
        return chosen if chosen else None

    # Fallback via isolated Python tkinter subprocess
    tk_code = (
        "import tkinter as tk; from tkinter import filedialog; "
        "r = tk.Tk(); r.withdraw(); r.attributes('-topmost', True); "
        "p = filedialog.askopenfilename(title='Select PDF', filetypes=[('PDF', '*.pdf')]); "
        "print(p or '')"
    )
    res = subprocess.run([sys.executable, "-c", tk_code], capture_output=True, text=True, timeout=180, check=False)
    chosen = (res.stdout or "").strip()
    return chosen if chosen else None


def _open_path_in_os(target_path: str | Path) -> bool:
    """Opens a file or folder with the operating system's default handler."""
    p = Path(target_path).expanduser().resolve()
    if not p.exists():
        return False
    if sys.platform == "win32":
        os.startfile(str(p))  # type: ignore[attr-defined]
        return True
    if sys.platform == "darwin":
        subprocess.Popen(["open", str(p)])
        return True
    if shutil.which("xdg-open"):
        subprocess.Popen(["xdg-open", str(p)])
        return True
    return False


class MCPServerApp:
    """Thread-safe MCP server engine dispatching tool calls across a worker pool."""

    def __init__(self, data_dir: str | Path | None = None, workspace_dir: str | Path | None = None) -> None:
        from .utils import get_plugin_data_dir

        self.data_dir = get_plugin_data_dir(data_dir)
        self.default_workspace = (
            Path(workspace_dir).expanduser().resolve()
            if workspace_dir
            else Path.cwd().resolve()
        )
        self.state_file = self.data_dir / "state.json"
        self.tools = _build_tool_definitions()
        self.tool_map = {t["name"]: t for t in self.tools}

    def _read_app_html(self) -> str:
        env_html = os.environ.get("SCI_TRANSCRIBER_APP_HTML", "").strip()
        html_path = (
            Path(env_html).expanduser().resolve()
            if env_html
            else (Path(__file__).resolve().parent / "ui" / "app.html")
        )
        if not html_path.is_file():
            return (
                "<!doctype html><html><body style='font-family:sans-serif;padding:16px'>"
                "<h3>Sci-Transcriber UI bundle missing</h3>"
                f"<p>Expected at: <code>{html_path}</code></p></body></html>"
            )
        return html_path.read_text(encoding="utf-8")

    def _check_dependencies_health(self) -> dict[str, Any]:
        missing: list[str] = []
        for mod_name, pkg_name in (
            ("pymupdf", "pymupdf"),
            ("cv2", "opencv-python-headless"),
            ("numpy", "numpy"),
            ("PIL", "pillow"),
            ("markdown", "markdown"),
        ):
            if importlib.util.find_spec(mod_name) is None:
                missing.append(pkg_name)
        return {
            "ready": len(missing) == 0,
            "missing_packages": missing,
            "install_command": (
                f"py -m pip install {' '.join(missing)}" if missing else ""
            ),
        }

    def _resolve_ws(self, arg_ws: str | None) -> Path:
        from .utils import read_json_safe

        if arg_ws and arg_ws.strip():
            p = Path(arg_ws).expanduser().resolve()
            if p.is_dir():
                return p
        st = read_json_safe(self.state_file, default={})
        saved_ws = st.get("workspace_dir") if isinstance(st, dict) else None
        if saved_ws and Path(saved_ws).is_dir():
            cand = Path(saved_ws).resolve()
            if not (cand / "plugin.json").is_file():
                return cand
        # If cwd is the plugin directory itself (Antigravity launches MCP with cwd=PLUGIN_ROOT),
        # prefer the parent folder when it looks like a workspace (contains input/ or PDFs).
        ws = self.default_workspace
        if (ws / "plugin.json").is_file():
            parent = ws.parent
            if parent.is_dir() and ((parent / "input").is_dir() or any(parent.glob("*.pdf"))):
                return parent
            # Fallback to user's Desktop/Documents/Downloads if global plugin install
            for home_sub in ("Desktop", "Documents", "Downloads"):
                hp = Path.home() / home_sub
                if hp.is_dir():
                    return hp
        return ws

    def call_tool(self, name: str, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """Executes a tool and returns `(model_text_summary, structured_content_dict)`."""
        from .utils import (
            discover_workspace_pdfs,
            load_two_tier_glossary,
            locked_update_json,
            read_json_safe,
            resolve_default_output_dir,
            update_glossary_file,
        )

        if name == "open_transcriber_panel":
            ws = self._resolve_ws(args.get("workspace_dir"))
            pdfs = discover_workspace_pdfs(ws)
            saved_state = read_json_safe(self.state_file, default={})
            if not isinstance(saved_state, dict):
                saved_state = {}

            health = self._check_dependencies_health()
            req_pdf = (args.get("pdf_path") or "").strip()
            target_pdf = req_pdf or str(saved_state.get("selected_pdf") or "").strip()
            if not target_pdf and pdfs:
                target_pdf = pdfs[0]["path"]

            inspection: dict[str, Any] | None = None
            resolved_out = args.get("output_dir")
            if target_pdf and Path(target_pdf).expanduser().is_file() and health["ready"]:
                from .analyzer import inspect_pdf

                try:
                    inspection = inspect_pdf(target_pdf, workspace_dir=ws, output_dir=resolved_out)
                    resolved_out = inspection["output_dir"]
                    locked_update_json(
                        self.state_file,
                        lambda cur: {**(cur if isinstance(cur, dict) else {}), "selected_pdf": str(Path(target_pdf).expanduser().resolve())},
                    )
                except Exception as exc:
                    inspection = {"status": "error", "message": str(exc)}
            elif target_pdf and not resolved_out:
                resolved_out = str(resolve_default_output_dir(target_pdf, ws))

            glossary = load_two_tier_glossary(data_dir=self.data_dir, output_dir=resolved_out)
            structured = {
                "view": "studio",
                "health": health,
                "workspace_dir": str(ws),
                "pdfs": pdfs,
                "selected_pdf": target_pdf or None,
                "inspection": inspection,
                "state": read_json_safe(self.state_file, default={}),
                "glossary": glossary,
            }
            if inspection and inspection.get("status") == "success":
                prof = inspection["layout_profile"]
                summary = (
                    f"Sci-Transcriber Studio opened for '{inspection['pdf_name']}' "
                    f"({inspection['total_pages']} pages, genre={prof['detected_layout_mode']}, "
                    f"mode={prof['document_mode']}, size={prof['page_width_mm']}x{prof['page_height_mm']}mm, "
                    f"color={prof['has_color']}). Workspace PDFs found: {len(pdfs)}."
                )
            else:
                summary = f"Sci-Transcriber Studio opened. Workspace PDFs found: {len(pdfs)}."
            return summary, structured

        if name == "inspect_pdf":
            from .analyzer import inspect_pdf

            res = inspect_pdf(
                pdf_path=args["pdf_path"],
                workspace_dir=args.get("workspace_dir"),
                output_dir=args.get("output_dir"),
            )
            prof = res["layout_profile"]
            summary = (
                f"PDF X-Ray: {res['pdf_name']} | Pages: {res['total_pages']} | "
                f"Genre: {prof['detected_layout_mode']} ({prof['genre_label_pt']}) | "
                f"Mode: {prof['document_mode']} | Geometry: {prof['page_width_mm']}x{prof['page_height_mm']}mm "
                f"({prof['paper_format']}, {prof['orientation']}) | Typography: {prof['dominant_typography']} | "
                f"Color: {prof['has_color']} | Math: {prof['has_math']} | TOC chapters: {res['toc_chapters_count']} | "
                f"Output dir: {res['output_dir']} ({res['elapsed_ms']} ms)"
            )
            return summary, res

        if name == "plan_document_batches":
            from .analyzer import plan_pdf_batches

            raw_max_bp = args.get("max_batch_pages")
            max_bp = int(raw_max_bp) if (raw_max_bp is not None and int(raw_max_bp) > 0) else None
            plan = plan_pdf_batches(
                pdf_path=args["pdf_path"],
                max_batch_pages=max_bp,
                output_dir=args.get("output_dir"),
                lang=str(args.get("lang", "orig")),
            )
            flow_lbl = "continuous" if plan.get("continuous_flow_recommended") else "chapters"
            summary = (
                f"Planned {plan['total_batches']} batches (max {plan['max_batch_pages']} pp/batch, flow={flow_lbl}) for "
                f"{plan['total_pages']} pages | Done: {plan['done_batches']} | Pending: {plan['pending_batches']} | "
                f"Layout: {plan['detected_layout_mode']} | Checkpoint: {plan['checkpoint_file']}"
            )
            return summary, plan

        if name == "analyze_pdf_batch":
            from .analyzer import analyze_pdf_batch

            res = analyze_pdf_batch(
                pdf_path=args["pdf_path"],
                output_dir=args.get("output_dir"),
                pages=args.get("pages", "all"),
                batch_id=str(args.get("batch_id", "main")),
                fig_prefix=str(args.get("fig_prefix", "fig")),
                start_fig_index=int(args.get("start_fig_index", 1)),
                ocr_lang=str(args.get("ocr_lang", "en")),
                crop_dpi=int(args.get("crop_dpi", 300)),
                mode=str(args.get("mode", "full")),
                layout_override=str(args.get("layout_override", "auto")),
                data_dir=self.data_dir,
            )
            # Keep CallToolResult compact (< 20 KB) while full details live in local_analysis.json
            compact = {
                "status": res["status"],
                "pdf": res["pdf"],
                "output_dir": res["output_dir"],
                "assets_dir": res["assets_dir"],
                "temp_dir": res["temp_dir"],
                "batch_id": res["batch_id"],
                "mode": res["mode"],
                "ocr_engine": res["ocr_engine"],
                "processed_pages": res["processed_pages"],
                "active_filtered_pages": res["active_filtered_pages"],
                "detected_layout_mode": res["detected_layout_mode"],
                "glossary_terms_injected": res["glossary_terms_injected"],
                "total_figures_auto_cropped": res["total_figures_auto_cropped"],
                "next_fig_index": res["next_fig_index"],
                "draft_skeleton_md": res["draft_skeleton_md"],
                "contact_sheets": res["contact_sheets"],
                "report_file": res["report_file"],
                "layout_profile_file": res["layout_profile_file"],
                "elapsed_seconds": res["elapsed_seconds"],
                "page_classifications": [
                    {
                        "page": p["page"],
                        "classification": p["classification"],
                        "columns": p["page_columns"],
                        "figures": p["figures_count"],
                    }
                    for p in res["pages"]
                ],
            }
            summary = (
                f"Batch '{res['batch_id']}' analyzed in {res['elapsed_seconds']}s | "
                f"Pages: {res['processed_pages']} (active={len(res['active_filtered_pages'])}) | "
                f"Layout: {res['detected_layout_mode']} | Figures cropped: {res['total_figures_auto_cropped']} | "
                f"Glossary terms injected: {res['glossary_terms_injected']} | "
                f"Skeleton: {res['draft_skeleton_md']} | Contact sheets: {res['contact_sheets']}"
            )
            return summary, compact

        if name == "validate_markdown":
            from .compiler import validate_markdown

            res = validate_markdown(
                md_path=args["md_path"],
                draft_skeleton_path=args.get("draft_skeleton_path"),
                asset_base_dir=args.get("asset_base_dir"),
            )
            status_lbl = "VALID" if res["valid"] else "INVALID"
            summary = (
                f"Markdown validation [{status_lbl}]: {res['md_path']} | "
                f"Math checked: {res['math_expressions_checked']} | "
                f"Missing images: {len(res['missing_images'])} | "
                f"Errors: {res['errors']} | Warnings: {res['warnings']}"
            )
            return summary, res

        if name == "compile_markdown_pdf":
            from .compiler import _load_layout_profile_for_md, convert_md_batch_cdp

            md_paths = args.get("md_paths") or []
            if isinstance(md_paths, str):
                md_paths = [md_paths]
            if not md_paths:
                raise ValueError("'md_paths' must contain at least one Markdown file path.")

            out_pdf = args.get("output_pdf_path")
            if out_pdf and len(md_paths) > 1:
                raise ValueError("'output_pdf_path' can only be set when compiling a single Markdown file.")

            first_md = Path(md_paths[0]).expanduser().resolve()
            prof = _load_layout_profile_for_md(first_md, args.get("asset_base_dir"))
            if "mirror_geometry" in args and args["mirror_geometry"] is not None:
                prof = {**prof, "mirror_geometry": bool(args["mirror_geometry"])}

            jobs = [(p, out_pdf if len(md_paths) == 1 else None) for p in md_paths]
            reports = convert_md_batch_cdp(
                jobs=jobs,
                layout=str(args.get("layout", "auto")),
                no_page_numbers=bool(args.get("no_page_numbers", False)),
                color_mode=str(args.get("color_mode", "auto")),
                asset_base_dir=args.get("asset_base_dir"),
                layout_profile=prof if prof else None,
                data_dir=self.data_dir,
            )

            total_missing = sum(r["missing_images_count"] for r in reports)
            total_katex_errs = sum(r["katex_errors_count"] for r in reports)

            cleaned_temp = False
            cleanup_dir = args.get("cleanup_temp_dir")
            if cleanup_dir and total_missing == 0 and total_katex_errs == 0:
                cp = Path(cleanup_dir).expanduser().resolve()
                if cp.is_dir() and ".temp" in cp.parts:
                    shutil.rmtree(cp, ignore_errors=True)
                    cleaned_temp = True

            result = {
                "status": "success",
                "compiled_count": len(reports),
                "total_missing_images": total_missing,
                "total_katex_errors": total_katex_errs,
                "temp_cleaned": cleaned_temp,
                "reports": reports,
            }
            lines = [
                f"Compiled {r['pdf_path']} ({r['pages']} pp, layout={r['layout_mode']}, "
                f"missing_images={r['missing_images_count']}, katex_errors={r['katex_errors_count']}, "
                f"size={r['size_kb']} KB)"
                for r in reports
            ]
            return " | ".join(lines), result

        if name == "merge_document_chapters":
            from .merger import merge_document_volume

            res = merge_document_volume(
                book_dir=args["book_dir"],
                lang=str(args.get("lang", "pt-BR")),
                title=args.get("title"),
                toc_depth=int(args.get("toc_depth", 1)),
                color_mode=str(args.get("color_mode", "auto")),
                continuous_flow=args.get("continuous_flow", "auto"),
                cover_image=args.get("cover_image"),
                front_matter_md=args.get("front_matter_md"),
                clean_temp=bool(args.get("clean_temp", True)),
                data_dir=self.data_dir,
            )
            flow_lbl = "continuous" if res.get("continuous_flow") else "chapters"
            summary = (
                f"Merged {res['chapters_merged']} batch(es) [{flow_lbl}] -> {res['merged_pdf']} "
                f"({res['total_pages']} pages, {res['clickable_toc_links']} clickable TOC links, "
                f"{res['bookmarks_count']} bookmarks, katex_errors={res.get('total_katex_errors', 0)}, "
                f"missing_images={res.get('total_missing_images', 0)}) & {res['merged_markdown']}"
            )
            return summary, res

        if name == "extract_figures_catalog":
            from .extractors import extract_figures_catalog

            res = extract_figures_catalog(
                pdf_path=args["pdf_path"],
                output_dir=args.get("output_dir"),
                pages=args.get("pages", "all"),
                crop_dpi=int(args.get("crop_dpi", 300)),
                include_inline_icons=bool(args.get("include_inline_icons", False)),
                lang=str(args.get("lang", "pt-BR")),
                ocr_lang=str(args.get("ocr_lang", "en")),
                compile_pdf=bool(args.get("compile_pdf", True)),
            )
            summary = (
                f"Extracted {res['figures_count']} high-res figures in {res['elapsed_seconds']}s -> "
                f"Assets: {res['assets_dir']} | Markdown: {res['catalog_markdown']} | PDF: {res['catalog_pdf']}"
            )
            return summary, res

        if name == "extract_tables_csv":
            from .extractors import extract_tables_csv

            res = extract_tables_csv(
                pdf_path=args["pdf_path"],
                output_dir=args.get("output_dir"),
                pages=args.get("pages", "all"),
                delimiter=str(args.get("delimiter", ",")),
                lang=str(args.get("lang", "pt-BR")),
                compile_pdf=bool(args.get("compile_pdf", False)),
            )
            summary = (
                f"Extracted {res['tables_count']} tables ({res['encoding']}, sep='{res['delimiter']}') in "
                f"{res['elapsed_seconds']}s -> CSV folder: {res['tables_dir']} | Markdown: {res['tables_markdown']} | "
                f"Scanned pages needing multimodal: {res['scanned_pages_needing_multimodal']}"
            )
            return summary, res

        if name == "export_formula_sheet_tex":
            from .extractors import export_formula_sheet_tex

            res = export_formula_sheet_tex(
                md_path=args["md_path"],
                output_tex_path=args.get("output_tex_path"),
                title=args.get("title"),
                lang=str(args.get("lang", "pt-BR")),
            )
            summary = (
                f"Exported LaTeX formula sheet ({res['display_equations_exported']} display equations) -> "
                f"{res['tex_path']}"
            )
            return summary, res

        if name == "save_bibtex_and_glossary":
            from .extractors import save_bibtex_and_glossary

            res = save_bibtex_and_glossary(
                output_dir=args["output_dir"],
                bibtex_content=args.get("bibtex_content"),
                glossary_entries=args.get("glossary_entries"),
                merge_to_lab_glossary=bool(args.get("merge_to_lab_glossary", False)),
                data_dir=self.data_dir,
            )
            summary = (
                f"Saved BibTeX ({res['bibtex_entries']} entries -> {res['bibtex_file']}) & "
                f"Glossary (project={res['project_glossary_count']}, lab={res['lab_glossary_count']}) | "
                f"Warnings: {res['bibtex_warnings']}"
            )
            return summary, res

        if name == "mark_batch_done":
            from .analyzer import mark_checkpoint_batch_done

            updated = mark_checkpoint_batch_done(
                checkpoint_path=args["checkpoint_path"],
                batch_id=args["batch_id"],
            )
            compact = {
                "status": "updated",
                "batch_id": args["batch_id"],
                "done_batches": updated["done_batches"],
                "pending_batches": updated["pending_batches"],
                "total_batches": updated.get("total_batches", 0),
                "checkpoint_file": str(Path(args["checkpoint_path"]).expanduser().resolve()),
            }
            summary = (
                f"Batch '{args['batch_id']}' marked done ({compact['done_batches']}/"
                f"{compact['total_batches']} complete, {compact['pending_batches']} pending)."
            )
            return summary, compact

        if name == "crop_pdf_region":
            from .cropper import crop_figures_from_pdf

            crops = crop_figures_from_pdf(
                pdf_path=args["pdf_path"],
                page_num=int(args["page_num"]),
                boxes_input=args["boxes"],
                output_dir=args["output_dir"],
                dpi=int(args.get("dpi", 300)),
                grayscale=bool(args.get("grayscale", False)),
            )
            res = {"status": "success", "cropped_count": len(crops), "crops": crops}
            summary = f"Cropped {len(crops)} figure(s) from page {args['page_num']} -> {args['output_dir']}."
            return summary, res

        # App-only UI tools
        if name == "app_list_workspace_pdfs":
            ws = self._resolve_ws(args.get("workspace_dir"))
            pdfs = discover_workspace_pdfs(ws)
            res = {"workspace_dir": str(ws), "pdfs": pdfs}
            return f"Found {len(pdfs)} PDFs in {ws}", res

        if name == "app_get_state":
            ws = self._resolve_ws(args.get("workspace_dir"))
            state = read_json_safe(self.state_file, default={})
            out_dir = args.get("output_dir")
            glossary = load_two_tier_glossary(data_dir=self.data_dir, output_dir=out_dir)
            ckpt = None
            if out_dir:
                cf = Path(out_dir).expanduser().resolve() / "checkpoint.json"
                if cf.is_file():
                    ckpt = read_json_safe(cf, default=None)
            res = {
                "workspace_dir": str(ws),
                "health": self._check_dependencies_health(),
                "state": state,
                "glossary": glossary,
                "checkpoint": ckpt,
            }
            return "State loaded.", res

        if name == "app_save_state":
            patch = args.get("patch")
            if not isinstance(patch, dict):
                raise ValueError("'patch' must be a JSON object.")
            updated = locked_update_json(
                self.state_file,
                lambda cur: {**(cur if isinstance(cur, dict) else {}), **patch},
            )
            return "State saved.", {"status": "saved", "state": updated}

        if name == "app_update_glossary":
            scope = str(args.get("scope", "lab")).lower()
            action = str(args.get("action", "upsert")).lower()
            entries = args.get("entries") or []
            out_dir = args.get("output_dir")
            if scope == "project":
                if not out_dir:
                    raise ValueError("'output_dir' is required when updating project glossary.")
                target_file = Path(out_dir).expanduser().resolve() / "glossary.json"
            else:
                target_file = self.data_dir / "lab_glossary.json"
            update_glossary_file(target_file, entries, action=action)
            merged = load_two_tier_glossary(data_dir=self.data_dir, output_dir=out_dir)
            return "Glossary updated.", {"status": "updated", "glossary": merged}

        if name == "app_pick_pdf_file":
            ws = self._resolve_ws(args.get("initial_dir"))
            init_dir = (ws / "input") if (ws / "input").is_dir() else ws
            picked = _pick_pdf_via_os_dialog(init_dir)
            if not picked:
                return "File selection cancelled.", {"status": "cancelled", "pdf_path": None}
            pdf_file = Path(picked).expanduser().resolve()
            new_ws = pdf_file.parent.parent if pdf_file.parent.name.lower() == "input" else pdf_file.parent
            locked_update_json(
                self.state_file,
                lambda cur: {
                    **(cur if isinstance(cur, dict) else {}),
                    "selected_pdf": str(pdf_file),
                    "workspace_dir": str(new_ws),
                },
            )
            pdfs = discover_workspace_pdfs(new_ws)
            return f"Selected PDF: {pdf_file.name}", {
                "status": "picked",
                "pdf_path": str(pdf_file),
                "workspace_dir": str(new_ws),
                "pdfs": pdfs,
            }

        if name == "app_open_local_path":
            ok = _open_path_in_os(args["path"])
            return (
                f"Opened {args['path']}" if ok else f"Could not open {args['path']}",
                {"status": "opened" if ok else "failed", "path": args["path"]},
            )

        raise KeyError(f"Unknown tool: {name}")

    def handle_rpc_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        method = msg.get("method")
        has_id = "id" in msg
        req_id = msg.get("id")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        # Notifications (no id) never get a response
        if not has_id:
            return None

        if method == "initialize":
            client_ver = str(params.get("protocolVersion") or "2025-03-26")
            neg_ver = client_ver if client_ver in SUPPORTED_PROTOCOL_VERSIONS else "2025-03-26"
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": neg_ver,
                    "capabilities": {
                        "tools": {},
                        "resources": {},
                    },
                    "serverInfo": {
                        "name": "sci_transcriber_mcp",
                        "version": "1.0.0",
                    },
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": self.tools}}

        if method == "resources/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "resources": [
                        {
                            "uri": APP_URI,
                            "name": "Sci-Transcriber Studio",
                            "description": (
                                "Interactive visual panel for scientific PDF inspection (Motor Camaleao), "
                                "chapter selection, selective extraction modes, and lab glossary."
                            ),
                            "mimeType": APP_MIME,
                            "_meta": {"ui": {"prefersBorder": False}},
                        }
                    ]
                },
            }

        if method == "resources/templates/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"resourceTemplates": []}}

        if method == "resources/read":
            uri = str(params.get("uri") or "")
            if uri != APP_URI:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": f"Unknown resource URI: {uri}"},
                }
            html_text = self._read_app_html()
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "contents": [
                        {
                            "uri": APP_URI,
                            "mimeType": APP_MIME,
                            "text": html_text,
                            "_meta": {"ui": {"prefersBorder": False}},
                        }
                    ]
                },
            }

        if method == "prompts/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}}

        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            if tool_name not in self.tool_map:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unknown tool: {tool_name}"},
                }
            tool_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            try:
                text_summary, structured = self.call_tool(tool_name, tool_args)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": text_summary}],
                        "structuredContent": structured,
                        "isError": False,
                    },
                }
            except Exception as exc:
                tb_short = "".join(traceback.format_exception_only(type(exc), exc)).strip()
                err_payload = {"status": "error", "error": tb_short, "tool": tool_name}
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"Error in {tool_name}: {tb_short}"}],
                        "structuredContent": err_payload,
                        "isError": True,
                    },
                }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def _isolate_stdio_fd() -> BinaryIO:
    """
    Duplicates OS file descriptor 1 for exclusive JSON-RPC output and redirects
    fd 1 -> fd 2 (stderr) so C extensions (libmupdf, OpenCV) or print() calls
    can never pollute the MCP stdio transport.
    """
    rpc_fd = os.dup(1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    return os.fdopen(rpc_fd, "wb", buffering=0)


def run_stdio_server(
    data_dir: str | Path | None = None,
    workspace_dir: str | Path | None = None,
) -> None:
    rpc_out = _isolate_stdio_fd()
    write_lock = threading.Lock()

    # Pre-warm native C-extension modules on the main thread (after fd 1 isolation)
    # to avoid Windows OpenBLAS/OpenCV DLL-loader deadlocks when first imported in
    # ThreadPoolExecutor workers. Missing packages remain non-fatal so UI shows health.
    for _mod in ("pymupdf", "numpy", "cv2", "PIL", "markdown"):
        try:
            _loaded = __import__(_mod)
            if _mod == "pymupdf":
                from .utils import configure_pymupdf_quiet

                configure_pymupdf_quiet(_loaded)
        except Exception:
            pass

    server = MCPServerApp(data_dir=data_dir, workspace_dir=workspace_dir)
    pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="sci_mcp")
    pending_futures: set[Future[None]] = set()
    futures_lock = threading.Lock()

    def _send_response(resp: dict[str, Any] | None) -> None:
        if resp is None:
            return
        line_bytes = (json.dumps(resp, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        with write_lock:
            rpc_out.write(line_bytes)
            rpc_out.flush()

    def _run_async_tool_call(message: dict[str, Any]) -> None:
        try:
            resp = server.handle_rpc_message(message)
            _send_response(resp)
        except Exception as exc:
            if "id" in message:
                _send_response(
                    {
                        "jsonrpc": "2.0",
                        "id": message.get("id"),
                        "error": {"code": -32603, "message": f"Internal error: {exc}"},
                    }
                )

    def _cleanup_done(fut: Future[None]) -> None:
        with futures_lock:
            pending_futures.discard(fut)

    try:
        for raw_line in sys.stdin.buffer:
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError as exc:
                _send_response(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": f"Parse error: {exc}"},
                    }
                )
                continue

            if not isinstance(parsed, dict):
                continue

            if parsed.get("method") == "tools/call":
                fut = pool.submit(_run_async_tool_call, parsed)
                with futures_lock:
                    pending_futures.add(fut)
                fut.add_done_callback(_cleanup_done)
            else:
                _send_response(server.handle_rpc_message(parsed))
    finally:
        with futures_lock:
            remaining = list(pending_futures)
        if remaining:
            wait(remaining, timeout=60.0)
        pool.shutdown(wait=True)
        try:
            rpc_out.close()
        except OSError:
            pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Sci-Transcriber Stdio MCP Server")
    parser.add_argument("--data-dir", "--data_dir", dest="data_dir", default=None)
    parser.add_argument("--workspace-dir", dest="workspace_dir", default=None)
    args, _unknown = parser.parse_known_args()
    run_stdio_server(data_dir=args.data_dir, workspace_dir=args.workspace_dir)


if __name__ == "__main__":
    main()
