"""
compiler.py
100% Offline Markdown + LaTeX (KaTeX) -> Academic/Technical PDF Compiler:
- Bundled KaTeX (`vendor/katex/`) + `%27`-escaped `file:///` image resolution strictly isolated to document root.
- Cross-platform Chrome / Edge Headless discovery (Windows, macOS, Linux) with persistent profile slot locks
  stored in `${PLUGIN_DATA}/chrome_profiles/`.
- All 10 Motor Camaleao layouts: `book`, `prose`, `manual`, `datasheet`, `report`, `paper-1col`,
  `paper-2col`, `ieee-2col`, `slides` (with `<section class="slide-page">`), and `slides-handout`.
- Dynamic page geometry (`layout_profile.json`) + dynamic figure width thresholds (`max_fig_width_mm`, `col_fig_threshold_mm`).
- Pre-compilation `validate_markdown()` + live Chrome CDP `.katex-error` inspection.
- JPEG-noise-tolerant & colored-curve-safe `DeviceGray` lossless compression (`color_mode`).
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import html
import json
import mimetypes
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import urllib.request
import zlib
from pathlib import Path
from typing import Any, Iterator

import markdown
import numpy as np
from PIL import Image

try:
    import pymupdf
except ImportError:
    pymupdf = None

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from .utils import configure_pymupdf_quiet, get_package_root, get_plugin_data_dir, read_json_safe

configure_pymupdf_quiet(pymupdf)

VALID_LAYOUT_MODES = (
    "book",
    "prose",
    "manual",
    "datasheet",
    "report",
    "paper-2col",
    "paper-1col",
    "ieee-2col",
    "slides",
    "slides-handout",
)


def _path_to_file_uri(path: Path) -> str:
    """Converts Path to `file:///` URI escaping apostrophes (e.g. `PDF's`)."""
    return path.resolve().as_uri().replace("'", "%27")


def _get_vendor_katex_dir() -> Path:
    return get_package_root() / "vendor" / "katex"


def _build_katex_head_tags() -> str:
    vdir = _get_vendor_katex_dir()
    css_f = vdir / "katex.min.css"
    js_f = vdir / "katex.min.js"
    ar_f = vdir / "contrib" / "auto-render.min.js"

    if css_f.is_file() and js_f.is_file() and ar_f.is_file():
        return (
            f'<link rel="stylesheet" href="{_path_to_file_uri(css_f)}">\n'
            f'<script defer src="{_path_to_file_uri(js_f)}"></script>\n'
            f'<script defer src="{_path_to_file_uri(ar_f)}"></script>'
        )
    return (
        '<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/katex@0.16.8/dist/katex.min.css">\n'
        '<script defer src="https://cdn.jsdelivr.net/npm/katex@0.16.8/dist/katex.min.js"></script>\n'
        '<script defer src="https://cdn.jsdelivr.net/npm/katex@0.16.8/dist/contrib/auto-render.min.js"></script>'
    )


HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{title}</title>
{katex_head}
<style>
  :root {{
    --cam-col-gap: {col_gap_mm}mm;
    --cam-base-font: {base_font_pt}pt;
  }}

  {page_css}

  *, *:before, *:after {{
    box-sizing: border-box;
  }}

  body {{
    font-family: "Times New Roman", "Nimbus Roman No9 L", "Liberation Serif", Times, serif;
    font-size: 11pt;
    line-height: 1.45;
    color: #050505;
    margin: 0;
    padding: 0;
    text-rendering: optimizeLegibility;
    -webkit-font-smoothing: antialiased;
  }}

  h1, h2, h3, h4 {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    color: #000;
    font-weight: 700;
    page-break-after: avoid;
    break-after: avoid;
  }}

  h1 {{
    font-size: 20pt;
    margin-top: 0.5rem;
    margin-bottom: 1.4rem;
    line-height: 1.2;
  }}

  h2 {{
    font-size: 13pt;
    margin-top: 1.8rem;
    margin-bottom: 0.75rem;
    line-height: 1.25;
  }}

  h3 {{
    font-size: 11.5pt;
    margin-top: 1.3rem;
    margin-bottom: 0.45rem;
  }}

  p {{
    margin: 0 0 0.85rem 0;
    text-align: justify;
    text-indent: 1.75em;
    font-size: 11pt;
  }}

  h1 + p, h2 + p, h3 + p, figure + p, .no-indent {{
    text-indent: 0 !important;
  }}

  figure.book-fig {{
    margin: 1.4rem auto 1.1rem auto;
    text-align: center;
    page-break-inside: avoid;
    break-inside: avoid;
  }}

  figure.book-fig img {{
    display: block;
    margin: 0 auto;
    height: auto;
    max-width: 100%;
    border: none;
    box-shadow: none;
  }}

  figure.book-fig figcaption {{
    font-family: "Times New Roman", Times, serif;
    font-size: 10pt;
    font-style: italic;
    color: #111;
    margin-top: 0.45rem;
    text-align: center;
    line-height: 1.35;
  }}

  figure.book-fig figcaption em,
  figure.book-fig figcaption code {{
    font-style: normal;
  }}

  .equation-container {{
    margin: 1.05rem 0;
    text-align: center;
    page-break-inside: avoid;
    break-inside: avoid;
  }}

  .katex-display {{
    margin: 0.55rem 0 !important;
    text-align: center;
  }}

  .katex {{
    font-size: 1.06em !important;
  }}

  .footnote {{
    font-size: 9.5pt;
    color: #333;
    border-top: 0.75px solid #777;
    margin-top: 2rem;
    padding-top: 0.4rem;
  }}

  .footnote p {{
    text-indent: 0;
    font-size: 9.5pt;
    margin-bottom: 0.4rem;
  }}

  blockquote {{
    border-left: 2px solid #555;
    margin: 1rem 1.4rem;
    padding-left: 0.8rem;
    color: #333;
    font-style: italic;
  }}

  ul, ol {{
    margin-top: 0.4rem;
    margin-bottom: 0.8rem;
    padding-left: 1.9rem;
  }}

  li {{
    margin-bottom: 0.28rem;
    text-align: justify;
  }}

  table {{
    border-collapse: collapse;
    margin: 1.3rem auto;
    font-family: "Times New Roman", Times, serif;
    font-size: 10pt;
    line-height: 1.35;
    page-break-inside: avoid;
    break-inside: avoid;
    width: auto;
    max-width: 100%;
  }}

  table thead tr th, table tr:first-child th {{
    border-top: 1.5pt solid #111;
    border-bottom: 1pt solid #111;
    padding: 6px 11px;
    font-weight: bold;
    text-align: center;
    background-color: #fcfcfc;
  }}

  table th, table td {{
    padding: 5px 10px;
    text-align: left;
    vertical-align: middle;
  }}

  table td {{
    border-bottom: 0.5pt solid #e0e0e0;
  }}

  table tbody tr:last-child td, table tr:last-child td {{
    border-bottom: 1.5pt solid #111;
  }}

  table tr:nth-child(even) td {{
    background-color: #fbfbfb;
  }}

  .table-title, p:has(+ table) {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    font-size: 10.2pt;
    font-weight: 700;
    margin-top: 1.1rem;
    margin-bottom: 0.3rem;
    text-align: left;
    text-indent: 0 !important;
    page-break-after: avoid;
    break-after: avoid;
  }}

  pre {{
    background-color: #f7f9fa;
    border: 1pt solid #d0d7de;
    border-radius: 4px;
    padding: 9px 13px;
    font-family: "Consolas", "Courier New", monospace;
    font-size: 8pt;
    line-height: 1.35;
    overflow-x: auto;
    margin: 0.9rem 0;
    page-break-inside: avoid;
    break-inside: avoid;
    white-space: pre-wrap;
  }}

  code {{
    font-family: "Consolas", "Courier New", monospace;
    font-size: 0.9em;
  }}

  /* =========================================================================
     PRESET: PROSE / CONTINUOUS READING (--layout prose)
     ========================================================================= */
  body.layout-prose {{
    font-family: Georgia, "Palatino Linotype", "Book Antiqua", "Times New Roman", serif;
    font-size: 11.2pt;
    line-height: 1.58;
    color: #161616;
  }}
  body.layout-prose h1, body.layout-prose h2, body.layout-prose h3 {{
    font-family: Georgia, "Palatino Linotype", "Times New Roman", serif;
    font-weight: 700;
  }}
  body.layout-prose h1 {{
    font-size: 21pt;
    margin-bottom: 1.2rem;
  }}
  body.layout-prose p {{
    font-size: 11.2pt;
    line-height: 1.58;
    margin-bottom: 0.95rem;
    text-indent: 1.4em;
  }}

  /* =========================================================================
     PRESET: MANUAL TÉCNICO / GUIA DO OPERADOR (--layout manual)
     ========================================================================= */
  body.layout-manual {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    font-size: 9.6pt;
    line-height: 1.35;
    color: #111;
  }}
  body.layout-manual p {{
    margin: 0 0 0.45rem 0;
    line-height: 1.35;
    text-align: justify;
    text-indent: 0 !important;
    font-size: 9.6pt;
  }}
  body.layout-manual h1 {{
    font-size: 18pt;
    margin-top: 0;
    margin-bottom: 0.6rem;
    padding-bottom: 0.35rem;
    border-bottom: 1.5pt solid #111;
  }}
  body.layout-manual h2 {{
    font-size: 12.5pt;
    color: #b80000;
    margin-top: 0.9rem;
    margin-bottom: 0.35rem;
  }}
  body.layout-manual h3 {{
    font-size: 10.5pt;
    color: #111;
    margin-top: 0.65rem;
    margin-bottom: 0.25rem;
  }}
  body.layout-manual ul, body.layout-manual ol {{
    margin: 0.2rem 0 0.45rem 0;
    padding-left: 1.3rem;
    font-size: 9.6pt;
    line-height: 1.32;
  }}
  body.layout-manual figure.book-fig {{
    margin: 0.6rem auto;
  }}
  body.layout-manual figure.book-fig figcaption {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    font-size: 8.5pt;
    color: #222;
  }}
  body.layout-manual table {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    font-size: 9pt;
    margin: 0.7rem auto;
  }}

  /* =========================================================================
     PRESET: DATASHEET / SPECIFICATION (--layout datasheet)
     ========================================================================= */
  body.layout-datasheet {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    font-size: 8.8pt;
    line-height: 1.28;
    color: #111;
  }}
  body.layout-datasheet p {{
    font-size: 8.8pt;
    line-height: 1.28;
    margin: 0 0 0.35rem 0;
    text-indent: 0 !important;
  }}
  body.layout-datasheet h1 {{
    font-size: 16pt;
    background: #18293a;
    color: #fff;
    padding: 7px 11px;
    margin: 0 0 0.65rem 0;
    border-radius: 2px;
  }}
  body.layout-datasheet h2 {{
    font-size: 10.8pt;
    text-transform: uppercase;
    letter-spacing: 0.03em;
    color: #18293a;
    border-bottom: 1.2pt solid #18293a;
    padding-bottom: 2px;
    margin-top: 0.75rem;
    margin-bottom: 0.35rem;
  }}
  body.layout-datasheet h3 {{
    font-size: 9.5pt;
    color: #223;
    margin-top: 0.5rem;
    margin-bottom: 0.2rem;
  }}
  body.layout-datasheet table {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    font-size: 8.2pt;
    width: 100%;
    margin: 0.5rem 0;
  }}
  body.layout-datasheet table thead tr th {{
    background-color: #eef2f6;
    border-top: 1.2pt solid #18293a;
    border-bottom: 1pt solid #18293a;
    padding: 4px 7px;
  }}
  body.layout-datasheet table td {{
    padding: 3.5px 7px;
  }}

  /* =========================================================================
     PRESET: REPORT / HOMEWORK / EXAM (--layout report)
     ========================================================================= */
  body.layout-report {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    font-size: 10.2pt;
    line-height: 1.42;
    color: #111;
  }}
  body.layout-report p {{
    font-size: 10.2pt;
    line-height: 1.42;
    text-indent: 0 !important;
    margin: 0 0 0.6rem 0;
  }}
  body.layout-report h1 {{
    font-size: 18pt;
    border-bottom: 1.5pt solid #1f3a5f;
    padding-bottom: 0.35rem;
    margin-bottom: 0.9rem;
    color: #10243e;
  }}
  body.layout-report h2 {{
    font-size: 12.2pt;
    color: #1f3a5f;
    background: #f3f6fa;
    border-left: 3pt solid #1f3a5f;
    padding: 4px 9px;
    margin-top: 1.1rem;
    margin-bottom: 0.5rem;
  }}
  body.layout-report h3 {{
    font-size: 10.8pt;
    color: #1f3a5f;
    margin-top: 0.8rem;
    margin-bottom: 0.3rem;
  }}

  /* =========================================================================
     PRESET: SCIENTIFIC PAPER 1-COL & 2-COL (--layout paper-1col | paper-2col)
     ========================================================================= */
  body.layout-paper-2col {{
    font-size: 9.5pt;
    line-height: 1.38;
    column-count: 2;
    column-gap: var(--cam-col-gap, 6.5mm);
    column-fill: balance;
    hyphens: auto;
    -webkit-hyphens: auto;
  }}
  body.layout-paper-2col p {{
    font-size: 9.5pt;
    margin: 0 0 0.55rem 0;
    text-indent: 1.25em;
  }}
  body.layout-paper-2col h1,
  body.layout-paper-1col h1 {{
    font-family: "Times New Roman", Times, serif;
    font-size: 16.5pt;
    font-weight: 700;
    text-align: center;
    margin-top: 0;
    margin-bottom: 0.6rem;
    line-height: 1.22;
  }}
  body.layout-paper-2col h2,
  body.layout-paper-1col h2 {{
    font-family: "Times New Roman", Times, serif;
    font-size: 11pt;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.02em;
    margin-top: 1.1rem;
    margin-bottom: 0.45rem;
    border-bottom: 0.5pt solid #ccc;
    padding-bottom: 2px;
  }}
  body.layout-paper-2col h3,
  body.layout-paper-1col h3 {{
    font-family: "Times New Roman", Times, serif;
    font-size: 10pt;
    font-weight: 700;
    font-style: italic;
    margin-top: 0.85rem;
    margin-bottom: 0.35rem;
  }}
  .paper-header-span {{
    column-span: all;
    margin-bottom: 1.1rem;
    padding-bottom: 0.6rem;
    border-bottom: 0.75pt solid #222;
  }}
  .paper-header-span p {{
    text-align: center;
    text-indent: 0 !important;
    font-size: 10pt;
    color: #222;
    margin-bottom: 0.35rem;
  }}
  .abstract-box {{
    column-span: all;
    margin: 0.75rem 6mm 0.4rem 6mm;
    padding: 0.55rem 0.8rem;
    background-color: #fafafa;
    border-top: 0.75pt solid #444;
    border-bottom: 0.75pt solid #444;
    font-size: 9pt;
    line-height: 1.35;
    text-align: justify;
  }}
  .abstract-box p {{
    font-size: 9pt !important;
    text-align: justify !important;
    text-indent: 0 !important;
    margin-bottom: 0.35rem !important;
  }}
  .abstract-box h2, .abstract-box h3 {{
    font-size: 9.5pt !important;
    text-transform: uppercase;
    margin: 0 0 0.25rem 0 !important;
    border: none !important;
    text-align: center;
  }}
  .full-width-span {{
    column-span: all;
    width: 100%;
    margin: 1rem auto;
    page-break-inside: avoid;
    break-inside: avoid;
  }}
  body.layout-paper-2col figure.book-fig:not(.full-width-span) img {{
    max-width: 100% !important;
    width: auto !important;
  }}
  body.layout-paper-2col .katex {{
    font-size: 0.98em !important;
  }}
  .references-section p,
  .references-section li {{
    font-size: 8.5pt !important;
    line-height: 1.3 !important;
    text-indent: -1.6em !important;
    padding-left: 1.6em !important;
    margin-bottom: 0.28rem !important;
    text-align: justify;
  }}

  /* =========================================================================
     PRESET: IEEE TWO-COLUMN (--layout ieee-2col)
     ========================================================================= */
  body.layout-ieee-2col {{
    font-family: "Times New Roman", "Nimbus Roman No9 L", "Liberation Serif", Times, serif;
    font-size: 10pt;
    line-height: 1.20;
    color: #000;
    column-count: 2;
    column-gap: var(--cam-col-gap, 4.23mm);
    column-fill: balance;
    hyphens: auto;
    -webkit-hyphens: auto;
  }}
  body.layout-ieee-2col .paper-header-span {{
    column-span: all;
    border-bottom: none;
    padding-bottom: 0;
    margin-bottom: 14pt;
  }}
  body.layout-ieee-2col h1 {{
    font-family: "Times New Roman", Times, serif;
    font-size: 23pt;
    font-weight: 400;
    text-align: center;
    line-height: 1.17;
    margin: 0 0 10pt 0;
  }}
  body.layout-ieee-2col .paper-header-span p {{
    text-align: center;
    text-indent: 0 !important;
    font-size: 11pt;
    line-height: 1.24;
    color: #000;
    margin: 0 0 3pt 0;
  }}
  body.layout-ieee-2col .paper-header-span p + p {{
    font-size: 9pt;
    line-height: 1.20;
    margin: 2pt 0 0 0;
  }}
  body.layout-ieee-2col .ieee-abstract {{
    margin: 0 0 6pt 0;
  }}
  body.layout-ieee-2col .ieee-abstract p {{
    font-size: 9pt;
    font-weight: 700;
    line-height: 1.22;
    text-align: justify;
    text-indent: 1em !important;
    margin: 0 0 4pt 0;
  }}
  body.layout-ieee-2col h2 {{
    font-family: "Times New Roman", Times, serif;
    font-size: 10pt;
    font-weight: 400;
    font-variant: small-caps;
    text-transform: none;
    text-align: center;
    margin: 9pt 0 4pt 0;
    border-bottom: none;
    padding-bottom: 0;
  }}
  body.layout-ieee-2col h3 {{
    font-family: "Times New Roman", Times, serif;
    font-size: 10pt;
    font-weight: 400;
    font-style: italic;
    text-align: left;
    margin: 7pt 0 3pt 0;
  }}
  body.layout-ieee-2col p {{
    font-size: 10pt;
    line-height: 1.20;
    text-align: justify;
    text-indent: 1em;
    margin: 0;
  }}
  body.layout-ieee-2col h2 + p,
  body.layout-ieee-2col h3 + p,
  body.layout-ieee-2col figure + p,
  body.layout-ieee-2col table + p,
  body.layout-ieee-2col .equation-container + p,
  body.layout-ieee-2col ol + p,
  body.layout-ieee-2col ul + p {{
    text-indent: 1em !important;
  }}
  body.layout-ieee-2col p.no-indent {{
    text-indent: 0 !important;
  }}
  body.layout-ieee-2col .equation-container {{
    margin: 4.5pt 0;
  }}
  body.layout-ieee-2col .katex {{
    font-size: 0.96em !important;
  }}
  body.layout-ieee-2col figure.book-fig {{
    margin: 4pt auto 7pt auto;
  }}
  body.layout-ieee-2col figure.book-fig:not(.full-width-span) img {{
    width: 100% !important;
    max-width: 100% !important;
  }}
  body.layout-ieee-2col figure.book-fig figcaption {{
    font-family: "Times New Roman", Times, serif;
    font-size: 8pt;
    font-style: normal;
    line-height: 1.18;
    color: #000;
    margin-top: 3pt;
    text-align: justify;
  }}
  body.layout-ieee-2col table {{
    font-size: 8pt;
    line-height: 1.18;
    margin: 0 auto 7pt auto;
  }}
  body.layout-ieee-2col .references-section p,
  body.layout-ieee-2col .references-section li {{
    font-size: 8pt !important;
    line-height: 1.16 !important;
    text-indent: -1.4em !important;
    padding-left: 1.4em !important;
    margin-bottom: 1.8pt !important;
  }}

  /* =========================================================================
     PRESET: SLIDES (LANDSCAPE 16:9 / 4:3) & SLIDES-HANDOUT (VERTICAL STUDY)
     ========================================================================= */
  body.layout-slides {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    font-size: 13pt;
    line-height: 1.38;
    color: #141920;
  }}
  body.layout-slides section.slide-page {{
    display: flex;
    flex-direction: column;
    justify-content: flex-start;
    min-height: 112mm;
    padding: 2mm 3mm;
    page-break-after: always;
    break-after: page;
  }}
  body.layout-slides section.slide-page:last-child {{
    page-break-after: auto;
    break-after: auto;
  }}
  body.layout-slides h1 {{
    font-size: 21pt;
    color: #0f2942;
    border-bottom: 2pt solid #0f2942;
    padding-bottom: 4px;
    margin: 0 0 0.65rem 0;
  }}
  body.layout-slides h2 {{
    font-size: 17pt;
    color: #0f2942;
    border-bottom: 1.2pt solid #cbd5e1;
    padding-bottom: 3px;
    margin: 0 0 0.55rem 0;
  }}
  body.layout-slides p {{
    font-size: 13pt;
    text-indent: 0 !important;
    text-align: left;
    margin: 0 0 0.45rem 0;
  }}
  body.layout-slides ul, body.layout-slides ol {{
    font-size: 13pt;
    padding-left: 1.4rem;
    margin: 0.25rem 0 0.5rem 0;
  }}
  body.layout-slides li {{
    text-align: left;
    margin-bottom: 0.3rem;
  }}
  body.layout-slides figure.book-fig {{
    margin: 0.4rem auto;
  }}
  body.layout-slides figure.book-fig img {{
    max-height: 78mm;
    width: auto !important;
    max-width: 92% !important;
    object-fit: contain;
  }}
  body.layout-slides figure.book-fig figcaption {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    font-size: 10pt;
  }}

  body.layout-slides-handout {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    font-size: 10pt;
    line-height: 1.38;
    color: #141920;
  }}
  body.layout-slides-handout section.slide-page {{
    border: 1pt solid #cbd5e1;
    border-left: 3.5pt solid #0f2942;
    border-radius: 5px;
    padding: 10px 14px;
    margin-bottom: 13px;
    background: #ffffff;
    page-break-inside: avoid;
    break-inside: avoid;
  }}
  body.layout-slides-handout p {{
    font-size: 10pt;
    text-indent: 0 !important;
    text-align: left;
    margin: 0 0 0.4rem 0;
  }}
  body.layout-slides-handout h1, body.layout-slides-handout h2 {{
    font-size: 12.5pt;
    color: #0f2942;
    margin: 0 0 0.4rem 0;
  }}

  /* Utility Classes for Manuals, Side-by-Side Figures & Callouts */
  .doc-header {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 0.6rem;
    padding-bottom: 0.4rem;
    border-bottom: 1.5pt solid #111;
  }}
  .doc-title {{
    font-size: 18.5pt;
    font-weight: 700;
    color: #111;
    margin: 0;
  }}
  .doc-subtitle {{
    font-size: 11pt;
    font-style: italic;
    color: #444;
    margin: 2px 0 0 0;
    text-indent: 0 !important;
  }}
  .sec-heading {{
    color: #b80000;
    font-size: 12.5pt;
    font-weight: 700;
    margin-top: 0.6rem;
    margin-bottom: 0.35rem;
    page-break-after: avoid;
    break-after: avoid;
  }}
  .nested-list {{
    margin-top: 0.15rem;
    margin-bottom: 0.2rem;
    padding-left: 1.2rem;
  }}
  .fig-table {{
    width: 100%;
    border-collapse: collapse;
    border: none !important;
    margin: 0.5rem auto;
    page-break-inside: avoid;
    break-inside: avoid;
  }}
  .fig-table td, .fig-table tr {{
    border: none !important;
    text-align: center;
    vertical-align: bottom;
    padding: 3px 6px;
    background: transparent !important;
  }}
  .fig-caption {{
    font-size: 8.5pt;
    font-style: italic;
    color: #222;
    margin-top: 3px;
    display: block;
    line-height: 1.25;
  }}
  .inline-btn {{
    height: 16px;
    width: auto;
    vertical-align: middle;
    margin: 0 3px;
    display: inline-block;
  }}
  .alert-warning {{
    background-color: #fff9e6;
    border: 1pt solid #e6b800;
    border-radius: 4px;
    padding: 6px 10px;
    margin: 0.5rem 0;
    display: flex;
    align-items: center;
    gap: 10px;
    page-break-inside: avoid;
    break-inside: avoid;
  }}
  .alert-warning img {{
    height: 32px;
    width: auto;
    flex-shrink: 0;
  }}
  .alert-warning div {{
    font-size: 8.8pt;
    line-height: 1.35;
    color: #222;
  }}
  .alert-note {{
    background-color: #f2f7fa;
    border-left: 3pt solid #006699;
    padding: 5px 9px;
    margin: 0.45rem 0;
    font-size: 9.2pt;
    page-break-inside: avoid;
    break-inside: avoid;
  }}
</style>
</head>
<body class="{body_class}">
{body}
<script>
  window.__katexDone = false;
  document.addEventListener("DOMContentLoaded", function() {{
    if (typeof renderMathInElement === "function") {{
      renderMathInElement(document.body, {{
        delimiters: [
          {{left: "$$", right: "$$", display: true}},
          {{left: "$", right: "$", display: false}},
          {{left: "\\\\(", right: "\\\\)", display: false}},
          {{left: "\\\\[", right: "\\\\]", display: true}}
        ],
        ignoredClasses: ["literal-dollar", "no-math"],
        throwOnError: false,
        strict: false,
        trust: true
      }});
    }}
    window.__katexDone = true;
  }});
</script>
</body>
</html>
"""


# =============================================================================
# Cross-Platform Browser Discovery & Persistent Profile Slot Pool
# =============================================================================
def find_browser_executable() -> str:
    """Finds Chrome, Edge, Chromium, or Brave across Windows, macOS, and Linux."""
    env_bin = os.environ.get("SCI_TRANSCRIBER_BROWSER", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin

    candidates: list[str] = []
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA", "")
        prog_files = os.environ.get("PROGRAMFILES", r"C:\Program Files")
        prog_x86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
        for base in (prog_files, prog_x86, local_app):
            if not base:
                continue
            candidates.extend(
                [
                    str(Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"),
                    str(Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"),
                    str(Path(base) / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe"),
                ]
            )
    elif sys.platform == "darwin":
        candidates.extend(
            [
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                "/Applications/Chromium.app/Contents/MacOS/Chromium",
                "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
            ]
        )

    for c in candidates:
        if Path(c).is_file():
            return c

    for name in (
        "chrome.exe",
        "msedge.exe",
        "google-chrome",
        "google-chrome-stable",
        "chromium",
        "chromium-browser",
        "microsoft-edge",
        "microsoft-edge-stable",
        "brave-browser",
    ):
        found = shutil.which(name)
        if found:
            return found

    raise FileNotFoundError(
        "No Chromium-based browser (Google Chrome or Microsoft Edge) found for offline PDF rendering."
    )


@contextlib.contextmanager
def _acquire_chrome_profile_dir(
    data_dir: str | Path | None = None,
    max_slots: int = 8,
) -> Iterator[Path]:
    """
    Acquires an isolated persistent headless browser profile slot (`slot_0..slot_7`)
    stored in `${PLUGIN_DATA}/chrome_profiles/` (keeping the plugin & workspace clean).
    """
    pool_dir = get_plugin_data_dir(data_dir) / "chrome_profiles"
    pool_dir.mkdir(parents=True, exist_ok=True)
    lock_fh = None
    locked_slot_dir: Path | None = None

    for slot in range(max_slots):
        lock_path = pool_dir / f"slot_{slot}.lock"
        fh = open(lock_path, "a+b")
        try:
            fh.seek(0)
            if os.name == "nt":
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            lock_fh = fh
            locked_slot_dir = pool_dir / f"slot_{slot}"
            locked_slot_dir.mkdir(parents=True, exist_ok=True)
            break
        except OSError:
            fh.close()

    if locked_slot_dir is not None and lock_fh is not None:
        try:
            yield locked_slot_dir
        finally:
            try:
                lock_fh.seek(0)
                if os.name == "nt":
                    msvcrt.locking(lock_fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            lock_fh.close()
    else:
        tmp_dir = Path(tempfile.mkdtemp(prefix="st_chrome_prof_"))
        try:
            yield tmp_dir
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


# =============================================================================
# Math Protection, Markdown Validation & HTML Structuring
# =============================================================================
def _stash_inline_dollar_math(
    text: str,
    math_store: dict[str, str],
    counter_box: list[int],
    raw_exprs: list[str] | None = None,
) -> str:
    out: list[str] = []
    n = len(text)
    i = 0

    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n and text[i + 1] == "$":
            out.append("\\$")
            i += 2
            continue
        if ch == "$" and i + 1 < n and text[i + 1] == "$":
            out.append("$$")
            i += 2
            continue
        if ch == "$" and i + 1 < n and text[i + 1] not in (" ", "\t", "\n", "\r", "$"):
            j = i + 1
            found_close = -1
            while j < n and text[j] not in ("\n", "\r"):
                if text[j] == "\\" and j + 1 < n and text[j + 1] == "$":
                    j += 2
                    continue
                if text[j] == "$":
                    if (
                        j > i + 1
                        and text[j - 1] not in (" ", "\t")
                        and not (j + 1 < n and (text[j + 1] == "$" or text[j + 1].isdigit()))
                    ):
                        found_close = j
                    break
                j += 1

            if found_close != -1:
                content = text[i + 1 : found_close]
                is_currency_fp = False
                if re.match(r"^\d[\d.,]*(?:\s+[A-Za-zÀ-ÿ]{2,}|\s+[aeoAEO]\b|[,;:]\s)", content):
                    is_currency_fp = True
                elif re.match(r"^\d[\d.,]*\s*\(", content) and content.count("(") > content.count(")"):
                    is_currency_fp = True
                elif re.match(r"^\d[\d.,]*\s*\[", content) and content.count("[") > content.count("]"):
                    is_currency_fp = True

                if not is_currency_fp:
                    if raw_exprs is not None:
                        raw_exprs.append(content)
                    token = f"@@INLINEMATH_{counter_box[0]}@@"
                    counter_box[0] += 1
                    safe_content = re.sub(r"(?<!\\)#", r"\#", content)
                    safe_content = html.escape(safe_content, quote=False)
                    math_store[token] = f"${safe_content}$"
                    out.append(token)
                    i = found_close + 1
                    continue

        out.append(ch)
        i += 1

    return "".join(out)


def preserve_math_and_transform(
    markdown_text: str,
    collect_raw_exprs: list[str] | None = None,
) -> tuple[str, dict[str, str]]:
    code_store: dict[str, str] = {}
    tag_store: dict[str, str] = {}
    math_store: dict[str, str] = {}
    code_counter = 0
    tag_counter = 0
    math_counter_box = [0]

    def protect_code(m: re.Match) -> str:
        nonlocal code_counter
        token = f"@@CODEBLOCK_{code_counter}@@"
        code_counter += 1
        code_store[token] = m.group(0)
        return token

    def protect_html_tag(m: re.Match) -> str:
        nonlocal tag_counter
        token = f"@@HTMLTAG_{tag_counter}@@"
        tag_counter += 1
        tag_store[token] = m.group(0)
        return token

    processed = re.sub(r"(`{3,}|~{3,}).*?\1", protect_code, markdown_text, flags=re.DOTALL)
    processed = re.sub(r"(`+)(?!`)([^\n]*?)(?<!`)\1(?!`)", protect_code, processed)

    def _build_display_math_token(raw_content: str, strip_bq: bool) -> str:
        token = f"@@DISPLAYMATH_{math_counter_box[0]}@@"
        math_counter_box[0] += 1
        if strip_bq:
            raw_content = re.sub(r"^[ \t]*(?:>[ \t]?)+", "", raw_content, flags=re.MULTILINE)
        content = textwrap.dedent(raw_content).strip()
        if collect_raw_exprs is not None:
            collect_raw_exprs.append(content)
        content = re.sub(r"\\?f\s*/\s*\\?#", r"\\text{f/\\#}", content)
        content = re.sub(r"(?<!\\)#", r"\#", content)
        content = html.escape(content, quote=False)
        math_store[token] = f'<div class="equation-container">$${content}$$</div>'
        return token

    def replace_block_math(m: re.Match) -> str:
        prefix = m.group(1) or ""
        raw_content = m.group(2)
        token = _build_display_math_token(raw_content, strip_bq=(">" in prefix))
        if ">" in prefix:
            tail = m.string[m.end() :]
            has_more_bq = bool(re.match(r"^[ \t]*\r?\n[ \t]*>", tail))
            if has_more_bq:
                return f"{prefix}\n{prefix}{token}\n{prefix}"
            return f"{prefix}\n{prefix}{token}\n"
        if prefix:
            return f"{prefix}{token}"
        return f"\n\n{token}\n\n"

    def replace_inline_display_math(m: re.Match) -> str:
        return _build_display_math_token(m.group(1), strip_bq=False)

    def replace_inline_paren_math(m: re.Match) -> str:
        content = m.group(1)
        if collect_raw_exprs is not None:
            collect_raw_exprs.append(content)
        token = f"@@INLINEMATH_{math_counter_box[0]}@@"
        math_counter_box[0] += 1
        content = re.sub(r"(?<!\\)#", r"\#", content)
        content = html.escape(content, quote=False)
        math_store[token] = f"\\({content}\\)"
        return token

    block_pattern = re.compile(r"(^[ \t]*(?:>[ \t]*)+|^[ \t]*)\$\$(.*?)\$\$", re.DOTALL | re.MULTILINE)
    processed = block_pattern.sub(replace_block_math, processed)
    block_bracket_pattern = re.compile(r"(^[ \t]*(?:>[ \t]*)+|^[ \t]*)\\\[(.*?)\\\]", re.DOTALL | re.MULTILINE)
    processed = block_bracket_pattern.sub(replace_block_math, processed)
    block_inline_pattern = re.compile(r"\$\$(.*?)\$\$", re.DOTALL)
    processed = block_inline_pattern.sub(replace_inline_display_math, processed)
    block_bracket_inline_pattern = re.compile(r"\\\[(.*?)\\\]", re.DOTALL)
    processed = block_bracket_inline_pattern.sub(replace_inline_display_math, processed)

    html_tag_re = re.compile(
        r"<!--.*?-->|</[A-Za-z][A-Za-z0-9-]*\s*>|<[A-Za-z][A-Za-z0-9-]*"
        r"(?:\s+[A-Za-z_:][\w:.-]*(?:\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s\"'=<>`]+))?)*\s*/?>",
        re.DOTALL,
    )
    processed = html_tag_re.sub(protect_html_tag, processed)

    processed = _stash_inline_dollar_math(processed, math_store, math_counter_box, raw_exprs=collect_raw_exprs)
    inline_paren_pattern = re.compile(r"(?<!\\)\\\(([^\n]+?)(?<!\\)\\\)")
    processed = inline_paren_pattern.sub(replace_inline_paren_math, processed)

    processed = re.sub(r"(?<!\\)\\\$", '<span class="literal-dollar">$</span>', processed)
    processed = re.sub(r"(?<!\\)\$(?=\d)", '<span class="literal-dollar">$</span>', processed)

    for token, tag_raw in tag_store.items():
        processed = processed.replace(token, tag_raw)
    for token, code_raw in code_store.items():
        processed = processed.replace(token, code_raw)

    return processed, math_store


def _resolve_book_root(base_dir: Path) -> Path:
    resolved = base_dir.resolve()
    if resolved.name.lower() == "chapters":
        return resolved.parent
    return resolved


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _find_image_file(img_src: str, base_dir: Path) -> Path | None:
    clean_src = img_src.strip()
    if not clean_src:
        return None

    raw_p = Path(clean_src)
    if raw_p.is_absolute() and raw_p.is_file():
        return raw_p.resolve()

    book_root = _resolve_book_root(base_dir)
    filename = Path(clean_src).name

    candidates = [
        base_dir / clean_src,
        base_dir / "assets" / filename,
        book_root / clean_src,
        book_root / "assets" / filename,
    ]
    for c in candidates:
        try:
            rc = c.resolve()
            if rc.is_file() and _is_within(rc, book_root):
                return rc
        except OSError:
            continue

    assets_root = book_root / "assets"
    if assets_root.is_dir():
        matches = list(assets_root.rglob(filename))
        if matches:
            return matches[0].resolve()
    return None


def _check_latex_expr_syntax(expr: str) -> str | None:
    """Checks brace balance and `\\begin{...}` / `\\end{...}` matching inside a math expression."""
    # Strip `\left\{`, `\right\}`, and escaped braces `\{`, `\}`
    n = len(expr)
    depth = 0
    i = 0
    while i < n:
        ch = expr[i]
        if ch == "\\" and i + 1 < n:
            # Skip escaped char (including \{ and \})
            i += 2
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                return f"Unmatched closing brace '}}' in math: {expr[:60]}"
        i += 1
    if depth != 0:
        return f"Unbalanced braces (depth={depth}) in math: {expr[:60]}"

    env_stack: list[str] = []
    for m in re.finditer(r"\\(begin|end)\s*\{\s*([A-Za-z0-9*]+)\s*\}", expr):
        kind, env_name = m.group(1), m.group(2)
        if kind == "begin":
            env_stack.append(env_name)
        else:
            if not env_stack or env_stack[-1] != env_name:
                expected = env_stack[-1] if env_stack else "none"
                return f"Mismatched LaTeX environment \\end{{{env_name}}} (expected {expected}) in: {expr[:60]}"
            env_stack.pop()
    if env_stack:
        return f"Unclosed LaTeX environment \\begin{{{env_stack[-1]}}} in: {expr[:60]}"
    return None


def _count_clean_prose_words(md_text: str) -> int:
    stripped = re.sub(r"<!--.*?-->", " ", md_text, flags=re.DOTALL)
    stripped = re.sub(r"\[LAYOUT:[^\]]+\]", " ", stripped)
    stripped = re.sub(r"(`{3,}|~{3,}).*?\1", " ", stripped, flags=re.DOTALL)
    stripped = re.sub(r"!\[[^\]]*\]\([^)]+\)", " ", stripped)
    stripped = re.sub(r"<[^>]+>", " ", stripped)
    return len(re.findall(r"\b\w+\b", stripped))


def validate_markdown(
    md_path: str | Path,
    draft_skeleton_path: str | Path | None = None,
    asset_base_dir: str | Path | None = None,
) -> dict[str, Any]:
    """
    Validates a Markdown file prior to PDF compilation:
    1. Rejects embedded `data:image/...;base64` blobs.
    2. Checks all Markdown & HTML image references exist inside the document root.
    3. Protects fenced code blocks, inline code, HTML tags, and currency `$50` FIRST,
       then checks for unclosed `$` / `$$` / `\\[...\\]` delimiters and unbalanced LaTeX braces/environments.
    4. Emits a non-fatal warning if prose word count dropped sharply compared to `draft_skeleton_path`.
    """
    md_file = Path(md_path).expanduser().resolve()
    if not md_file.is_file():
        raise FileNotFoundError(f"Markdown file not found: {md_file}")

    raw_text = md_file.read_text(encoding="utf-8")
    base_dir = Path(asset_base_dir).expanduser().resolve() if asset_base_dir else md_file.parent

    errors: list[str] = []
    warnings: list[str] = []

    # Strip code blocks before checking base64 images & image paths
    no_code = re.sub(r"(`{3,}|~{3,}).*?\1", "", raw_text, flags=re.DOTALL)
    no_code = re.sub(r"(`+)(?!`)([^\n]*?)(?<!`)\1(?!`)", "", no_code)
    no_comments = re.sub(r"<!--.*?-->", "", no_code, flags=re.DOTALL)

    if re.search(r"data:image/[A-Za-z0-9.+-]+;base64,", no_comments, re.IGNORECASE):
        errors.append(
            "Embedded Base64 image data ('data:image/...;base64,') is prohibited. Use relative 'assets/...' paths."
        )

    # Check Markdown & HTML images
    missing_images: list[str] = []
    for m_img in re.finditer(r"!\[[^\]]*\]\(([^)\n]+)\)", no_comments):
        src = m_img.group(1).strip()
        if src.startswith(("http://", "https://", "data:", "file:///")):
            continue
        if _find_image_file(src, base_dir) is None:
            missing_images.append(src)

    for m_html_img in re.finditer(r'<img\b[^>]*?\bsrc=(["\'])([^"\']+)\1', no_comments, re.IGNORECASE):
        src = m_html_img.group(2).strip()
        if src.startswith(("http://", "https://", "data:", "file:///")):
            continue
        if _find_image_file(src, base_dir) is None:
            missing_images.append(src)

    missing_images = list(dict.fromkeys(missing_images))
    if missing_images:
        errors.append(f"Missing image files ({len(missing_images)}): {missing_images}")

    # Run math tokenizer after code-fence & currency protection
    raw_exprs: list[str] = []
    transformed, _math_store = preserve_math_and_transform(raw_text, collect_raw_exprs=raw_exprs)

    # Remove restored code blocks & HTML tags (including <span class="literal-dollar">$</span>)
    check_rem = re.sub(r"(`{3,}|~{3,}).*?\1", "", transformed, flags=re.DOTALL)
    check_rem = re.sub(r"(`+)(?!`)([^\n]*?)(?<!`)\1(?!`)", "", check_rem)
    check_rem = re.sub(r'<span class="literal-dollar">\$</span>', "", check_rem)
    check_rem = re.sub(r"<!--.*?-->", "", check_rem, flags=re.DOTALL)
    check_rem = re.sub(
        r"</?[A-Za-z][A-Za-z0-9-]*(?:\s+[A-Za-z_:][\w:.-]*(?:\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s\"'=<>`]+))?)*\s*/?>",
        "",
        check_rem,
    )

    if "$$" in check_rem:
        errors.append("Unclosed display math delimiter '$$' detected outside code blocks.")
    if r"\[" in check_rem or r"\]" in check_rem:
        errors.append(r"Unmatched display math delimiter '\[' or '\]' detected.")
    # Any remaining unescaped `$` not followed by space/punctuation currency edge case
    stray_dollars = re.findall(r".{0,20}(?<!\\)\$[^\s$].{0,20}", check_rem)
    if stray_dollars:
        warnings.append(f"Possible unclosed inline '$' delimiter near: {stray_dollars[:3]}")

    math_errors: list[str] = []
    for expr in raw_exprs:
        err = _check_latex_expr_syntax(expr)
        if err:
            math_errors.append(err)
    if math_errors:
        errors.extend(math_errors[:8])

    md_words = _count_clean_prose_words(raw_text)
    skel_words: int | None = None
    if draft_skeleton_path:
        skel_file = Path(draft_skeleton_path).expanduser().resolve()
        if skel_file.is_file():
            skel_words = _count_clean_prose_words(skel_file.read_text(encoding="utf-8"))
            if skel_words >= 120 and md_words < skel_words * 0.52:
                drop_pct = round((1.0 - md_words / float(skel_words)) * 100.0, 1)
                warnings.append(
                    f"Word count dropped by {drop_pct}% vs. draft_skeleton.md ({md_words} vs. {skel_words} words). "
                    "Verify no paragraphs or sections were omitted (ignore if running a selective mode like Digest/Formulas)."
                )

    return {
        "valid": len(errors) == 0,
        "md_path": str(md_file),
        "math_expressions_checked": len(raw_exprs),
        "missing_images": missing_images,
        "word_count": md_words,
        "skeleton_word_count": skel_words,
        "errors": errors,
        "warnings": warnings,
    }


def _get_image_src_and_width_mm(
    img_path: Path,
    embed_base64: bool = False,
    max_width_mm: float = 165.0,
) -> tuple[str, float]:
    w_mm = 0.0
    try:
        with Image.open(img_path) as im:
            w_px, _ = im.size
            dpi_info = im.info.get("dpi")
            if dpi_info and isinstance(dpi_info, (tuple, list)) and dpi_info[0] >= 72:
                img_dpi = float(dpi_info[0])
            else:
                img_dpi = 300.0 if w_px >= 1100 else 150.0
            w_mm = min(float(max_width_mm), round((w_px / img_dpi) * 25.4, 1))
    except Exception:
        pass

    if embed_base64:
        mime_type, _ = mimetypes.guess_type(str(img_path))
        if not mime_type:
            mime_type = "image/png"
        b64_data = base64.b64encode(img_path.read_bytes()).decode("ascii")
        return f"data:{mime_type};base64,{b64_data}", w_mm

    return _path_to_file_uri(img_path), w_mm


def _format_caption_inline_md(caption_text: str) -> str:
    math_tokens: dict[str, str] = {}
    m_idx = 0

    def _stash_math(m: re.Match) -> str:
        nonlocal m_idx
        tok = f"@@CAPMATH_{m_idx}@@"
        m_idx += 1
        math_tokens[tok] = m.group(0)
        return tok

    text = re.sub(r"(?<!\\)\$(?:\\\$|[^\n$])+?(?<!\\)\$", _stash_math, caption_text)
    text = re.sub(r"(?<!\\)\\\([^\n]+?(?<!\\)\\\)", _stash_math, text)

    code_tokens: dict[str, str] = {}
    c_idx = 0

    def _stash_code(m: re.Match) -> str:
        nonlocal c_idx
        tok = f"@@CAPCODE_{c_idx}@@"
        c_idx += 1
        code_tokens[tok] = f"<code>{html.escape(m.group(1))}</code>"
        return tok

    text = re.sub(r"`([^`\n]+)`", _stash_code, text)
    text = html.escape(text)
    text = re.sub(r"\*\*([^*]+?)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"(?<!\*)\*([^*]+?)\*(?!\*)", r"<em>\1</em>", text)

    for tok, val in code_tokens.items():
        text = text.replace(tok, val)
    for tok, val in math_tokens.items():
        text = text.replace(tok, val)
    return text


def resolve_html_img_tags(
    html_body: str,
    base_dir: Path,
    missing_images: list[str],
    embed_base64: bool = False,
    max_width_mm: float = 165.0,
) -> str:
    img_tag_re = re.compile(r'(<img\b[^>]*?\bsrc=)(["\'])([^"\']+)\2([^>]*>)', re.IGNORECASE)

    def repl_img(m: re.Match) -> str:
        prefix, src_val, suffix = m.group(1), m.group(3).strip(), m.group(4)
        if src_val.startswith(("data:", "http://", "https://", "file:///")):
            return m.group(0)
        img_path = _find_image_file(src_val, base_dir)
        if img_path and img_path.is_file():
            resolved_src, _ = _get_image_src_and_width_mm(
                img_path, embed_base64=embed_base64, max_width_mm=max_width_mm
            )
            return f'{prefix}"{resolved_src}"{suffix}'
        missing_images.append(src_val)
        return m.group(0)

    return img_tag_re.sub(repl_img, html_body)


def structure_figures_and_captions(
    markdown_text: str,
    base_dir: Path,
    layout_mode: str = "book",
    embed_base64: bool = False,
    max_fig_width_mm: float = 165.0,
    col_fig_threshold_mm: float = 92.0,
) -> tuple[str, list[str]]:
    missing_images: list[str] = []

    fig_pattern = re.compile(
        r"!\[([^\]]*)\]\(([^)\n]+)\)(\{\.full-width\}|\{\.col-fig\})?"
        r"[ \t]*\n+[ \t]*\*(?!\*)("
        r"\s*(?:Fig\.?|Figure|Figura|Tabela|Table|Listagem|Listing|Quadro|Diagrama|Diagram|Esquema|Scheme|Gr[áa]fico|Chart)\b"
        r"[^\n]+?)\*[ \t]*$",
        re.IGNORECASE | re.MULTILINE,
    )

    def _build_figure_html(
        alt_text: str,
        img_src: str,
        span_hint: str,
        caption_raw: str | None,
    ) -> str:
        img_path = _find_image_file(img_src, base_dir)
        width_style = ""
        resolved_src = img_src
        w_mm = 0.0
        if img_path and img_path.is_file():
            resolved_src, w_mm = _get_image_src_and_width_mm(
                img_path, embed_base64=embed_base64, max_width_mm=max_fig_width_mm
            )
            if w_mm > 0 and layout_mode != "slides":
                width_style = f' style="width: {w_mm}mm; max-width: 96%;"'
        else:
            missing_images.append(img_src)

        extra_class = ""
        if layout_mode in ("paper-2col", "ieee-2col"):
            if span_hint == "{.full-width}" or (
                span_hint != "{.col-fig}" and w_mm > col_fig_threshold_mm
            ):
                extra_class = " full-width-span"

        safe_alt = html.escape(alt_text, quote=True)
        safe_src = html.escape(resolved_src, quote=True)
        if caption_raw is not None:
            formatted_cap = _format_caption_inline_md(caption_raw.strip())
            return (
                f'\n\n<figure class="book-fig{extra_class}">\n'
                f'  <img src="{safe_src}" alt="{safe_alt}"{width_style} />\n'
                f"  <figcaption>{formatted_cap}</figcaption>\n"
                f"</figure>\n\n"
            )
        return (
            f'\n\n<figure class="book-fig{extra_class}">\n'
            f'  <img src="{safe_src}" alt="{safe_alt}"{width_style} />\n'
            f"</figure>\n\n"
        )

    processed = fig_pattern.sub(
        lambda m: _build_figure_html(
            m.group(1).strip(), m.group(2).strip(), (m.group(3) or "").strip(), m.group(4)
        ),
        markdown_text,
    )
    standalone_img_pattern = re.compile(r"!\[([^\]]*)\]\(([^)\n]+)\)(\{\.full-width\}|\{\.col-fig\})?")
    processed = standalone_img_pattern.sub(
        lambda m: _build_figure_html(
            m.group(1).strip(), m.group(2).strip(), (m.group(3) or "").strip(), None
        ),
        processed,
    )
    return processed, missing_images


def detect_and_resolve_layout_mode(
    markdown_text: str,
    cli_layout: str = "auto",
    layout_profile: dict[str, Any] | None = None,
) -> str:
    if cli_layout in VALID_LAYOUT_MODES:
        return cli_layout

    modes_alt = "|".join(re.escape(m) for m in VALID_LAYOUT_MODES)
    directive_match = re.search(
        rf"<!--\s*layout:\s*({modes_alt})\s*-->",
        markdown_text[:1800],
        re.IGNORECASE,
    )
    if directive_match:
        return directive_match.group(1).lower()

    if isinstance(layout_profile, dict):
        prof_mode = str(layout_profile.get("detected_layout_mode", "")).lower()
        if prof_mode in VALID_LAYOUT_MODES:
            return prof_mode

    head = markdown_text[:3500]
    has_abstract_h2 = bool(re.search(r"^##\s+(?:Abstract|Resumo)\b", head, re.IGNORECASE | re.MULTILINE))
    has_ieee_cues = bool(
        re.search(r"\*(?:Index Terms|Termos de Indexa[çc][ãa]o)\*", head, re.IGNORECASE)
        or re.search(r"^##\s+I\.\s+", head, re.MULTILINE)
    )
    if has_abstract_h2 and has_ieee_cues:
        return "ieee-2col"
    if has_abstract_h2:
        return "paper-1col"
    if re.search(r'class=["\'](?:doc-header|sec-heading|alert-warning)["\']', head, re.IGNORECASE):
        return "manual"
    return "book"


def apply_scientific_paper_structure(html_body: str, layout_mode: str) -> str:
    if layout_mode not in ("paper-2col", "paper-1col", "ieee-2col"):
        return html_body

    header_pattern = re.compile(
        r"\A((?:\s*<!--.*?-->)*\s*<h1\b.*?</h1>.*?)(?=<h2\b)",
        re.DOTALL | re.IGNORECASE,
    )
    html_body = header_pattern.sub(r'<div class="paper-header-span">\1</div>\n', html_body, count=1)

    if layout_mode == "ieee-2col":
        abstract_pattern = re.compile(
            r"<h2\b[^>]*>\s*(?:Abstract|Resumo)\s*</h2>(.*?)(?=<h2\b)",
            re.DOTALL | re.IGNORECASE,
        )
        html_body = abstract_pattern.sub(r'<div class="ieee-abstract">\1</div>\n', html_body, count=1)
        html_body = re.sub(
            r'(<div class="equation-container">(?:(?!</div>).)*?</div>\s*)<p>(?='
            r'(?:<(?:em|i|strong|b|span|code)\b[^>]*>\s*)*[a-záéíóúâêôãõàç]'
            r'|(?:(?:\$(?:\\\$|[^\n$])+?\$|\\\([^\n]+?(?<!\\)\\\))(?:\s*,\s*|\s+))+[a-záéíóúâêôãõàç]'
            r")",
            r'\1<p class="no-indent">',
            html_body,
            flags=re.DOTALL,
        )
    else:
        abstract_pattern = re.compile(
            r"(<h2\b[^>]*>\s*(?:Abstract|Resumo)\s*</h2>.*?)(?=<h2\b)",
            re.DOTALL | re.IGNORECASE,
        )
        html_body = abstract_pattern.sub(r'<div class="abstract-box">\1</div>\n', html_body, count=1)

    if layout_mode in ("paper-2col", "ieee-2col"):

        def wrap_wide_table(m: re.Match) -> str:
            tbl_html = m.group(0)
            first_row = re.search(r"<tr\b.*?</tr>", tbl_html, re.DOTALL | re.IGNORECASE)
            if first_row:
                cols = len(re.findall(r"<(?:th|td)\b", first_row.group(0), re.IGNORECASE))
                if cols >= 5:
                    return f'<div class="full-width-span">{tbl_html}</div>'
            return tbl_html

        html_body = re.sub(r"<table\b.*?</table>", wrap_wide_table, html_body, flags=re.DOTALL | re.IGNORECASE)

    refs_pattern = re.compile(
        r"(<h2\b[^>]*>\s*(?:\d+\.?\s*)?(?:References|Referências(?:\s+Bibliográficas)?|Bibliografia)\s*</h2>.*)\Z",
        re.DOTALL | re.IGNORECASE,
    )
    html_body = refs_pattern.sub(r'<div class="references-section">\1</div>', html_body, count=1)
    return html_body


def apply_slides_structure(html_body: str, layout_mode: str) -> str:
    """
    Wraps slide segments into `<section class="slide-page">...</section>` containers
    for `slides` (landscape 16:9 / 4:3) and `slides-handout` (vertical study cards),
    preventing trailing blank pages via `:last-child { break-after: auto }`.
    """
    if layout_mode not in ("slides", "slides-handout"):
        return html_body
    if '<section class="slide-page"' in html_body:
        return html_body

    if re.search(r"<hr\s*/?>", html_body, re.IGNORECASE):
        chunks = [c.strip() for c in re.split(r"<hr\s*/?>", html_body, flags=re.IGNORECASE) if c.strip()]
    else:
        # Split on H2 slide headers if multiple exist
        parts = re.split(r"(?=<h2\b)", html_body, flags=re.IGNORECASE)
        chunks = [c.strip() for c in parts if c.strip()]

    if not chunks:
        return html_body
    return "\n\n".join(f'<section class="slide-page">\n{ch}\n</section>' for ch in chunks)


def _build_page_css(
    layout_mode: str,
    no_page_numbers: bool,
    layout_profile: dict[str, Any] | None = None,
) -> str:
    prof = layout_profile if isinstance(layout_profile, dict) else {}
    mirror = bool(prof.get("mirror_geometry", True))

    if layout_mode == "slides":
        if mirror and prof.get("orientation") == "landscape" and prof.get("page_width_mm"):
            size_rule = f"{prof['page_width_mm']}mm {prof['page_height_mm']}mm"
        else:
            size_rule = "254mm 142.9mm"
        return f"""@page {{
    size: {size_rule};
    margin: 10mm 13mm 10mm 13mm;
  }}"""

    if layout_mode == "slides-handout":
        size_rule = "A4"
        margins_rule = "16mm 16mm 20mm 16mm"
    elif layout_mode == "ieee-2col":
        if mirror and prof.get("page_width_mm") and prof.get("orientation") != "landscape":
            size_rule = f"{prof['page_width_mm']}mm {prof['page_height_mm']}mm"
        else:
            size_rule = "letter"
        margins_rule = "18mm 17.3mm 24mm 17.3mm"
    elif mirror and prof.get("page_width_mm") and prof.get("page_height_mm") and prof.get("orientation") != "landscape":
        size_rule = f"{prof['page_width_mm']}mm {prof['page_height_mm']}mm"
        m = prof.get("margins_mm") or {}
        mt = m.get("top", 20.0)
        mr = m.get("right", 20.0)
        mb = m.get("bottom", 23.0)
        ml = m.get("left", 20.0)
        margins_rule = f"{mt}mm {mr}mm {mb}mm {ml}mm"
    else:
        size_rule = "A4"
        margins_rule = "22mm 22mm 25mm 22mm"

    if no_page_numbers or layout_mode == "ieee-2col":
        return f"""@page {{
    size: {size_rule};
    margin: {margins_rule};
  }}"""

    footer_font = (
        '-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif'
        if layout_mode in ("manual", "datasheet", "report", "slides-handout")
        or prof.get("dominant_typography") == "sans"
        else '"Times New Roman", Times, serif'
    )
    return f"""@page {{
    size: {size_rule};
    margin: {margins_rule};
    @bottom-center {{
      content: counter(page);
      font-family: {footer_font};
      font-size: 9.5pt;
      color: #333;
    }}
  }}"""


def _load_layout_profile_for_md(
    md_file: Path,
    asset_base_dir: str | Path | None = None,
    layout_profile: dict[str, Any] | str | Path | None = None,
) -> dict[str, Any]:
    if isinstance(layout_profile, dict):
        return layout_profile
    if isinstance(layout_profile, (str, Path)):
        p = Path(layout_profile).expanduser().resolve()
        if p.is_file():
            return read_json_safe(p, default={})
    base = Path(asset_base_dir).expanduser().resolve() if asset_base_dir else md_file.parent
    book_root = _resolve_book_root(base)
    auto_prof = book_root / "layout_profile.json"
    if auto_prof.is_file():
        return read_json_safe(auto_prof, default={})
    return {}


def _render_markdown_to_html(
    md_file: Path,
    layout: str = "auto",
    embed_base64: bool = False,
    no_page_numbers: bool = False,
    asset_base_dir: str | Path | None = None,
    layout_profile: dict[str, Any] | str | Path | None = None,
) -> tuple[str, str, list[str], int]:
    text = md_file.read_text(encoding="utf-8")
    prof = _load_layout_profile_for_md(md_file, asset_base_dir, layout_profile)
    layout_mode = detect_and_resolve_layout_mode(text, layout, layout_profile=prof)
    body_class = f"layout-{layout_mode}"
    img_base_dir = Path(asset_base_dir).resolve() if asset_base_dir is not None else md_file.parent

    mirror = bool(prof.get("mirror_geometry", True))
    max_fig_w = float(prof.get("max_fig_width_mm", 165.0)) if mirror else 165.0
    col_fig_thresh = float(prof.get("col_fig_threshold_mm", 92.0)) if mirror else 92.0
    col_gap_mm = float(prof.get("column_gap_mm", 6.5 if layout_mode != "ieee-2col" else 4.23))
    base_font_pt = float(prof.get("base_font_pt", 10.5))

    if layout_mode == "slides":
        max_fig_w = max(max_fig_w, 210.0)

    h1_match = re.search(r"^#\s+(.+)$", text, re.MULTILINE)
    raw_title = h1_match.group(1).strip() if h1_match else md_file.stem
    doc_title = html.escape(raw_title)

    text_with_figs, missing_images = structure_figures_and_captions(
        text,
        img_base_dir,
        layout_mode=layout_mode,
        embed_base64=embed_base64,
        max_fig_width_mm=max_fig_w,
        col_fig_threshold_mm=col_fig_thresh,
    )
    safe_text, math_store = preserve_math_and_transform(text_with_figs)

    md_parser = markdown.Markdown(
        extensions=["footnotes", "tables", "attr_list", "def_list", "sane_lists", "fenced_code"],
        output_format="html5",
    )
    html_body = md_parser.convert(safe_text)

    for token, math_html in math_store.items():
        html_body = html_body.replace(token, math_html)
    html_body = re.sub(
        r'<p>\s*(<div class="equation-container">(?:(?!</div>).)*?</div>)\s*</p>',
        r"\1",
        html_body,
        flags=re.DOTALL,
    )

    html_body = resolve_html_img_tags(
        html_body,
        img_base_dir,
        missing_images,
        embed_base64=embed_base64,
        max_width_mm=max_fig_w,
    )
    missing_images = list(dict.fromkeys(missing_images))

    html_body = apply_scientific_paper_structure(html_body, layout_mode)
    html_body = apply_slides_structure(html_body, layout_mode)

    page_css = _build_page_css(layout_mode, no_page_numbers=no_page_numbers, layout_profile=prof)

    full_html = HTML_TEMPLATE.format(
        title=doc_title,
        katex_head=_build_katex_head_tags(),
        body_class=body_class,
        body=html_body,
        page_css=page_css,
        col_gap_mm=col_gap_mm,
        base_font_pt=base_font_pt,
    )
    return full_html, layout_mode, missing_images, len(text)


# =============================================================================
# JPEG-Chroma-Tolerant & Colored-Curve-Safe `DeviceGray` Post-Processor
# =============================================================================
def resolve_gray_bits_from_color_mode(
    color_mode: str = "auto",
    gray_bits: str | int | None = None,
) -> str:
    if gray_bits is not None:
        return str(gray_bits)
    cm = (color_mode or "auto").strip().lower()
    if cm in ("preserve", "color", "rgb", "off", "0"):
        return "0"
    if cm in ("grayscale-compact", "compact", "adaptive", "4"):
        return "adaptive"
    # Both "grayscale" and "auto" use lossless 8-bit DeviceGray ONLY on confirmed monochrome
    # images (leaving every image that has even a tiny colored curve untouched in RGB!)
    return "8"


def _is_rgb_array_monochrome_safe(arr: np.ndarray) -> bool:
    """
    Returns True ONLY when an RGB image is genuinely monochrome (tolerating minor
    JPEG YCbCr 1-pixel chroma noise <= 6 while strictly preserving any figure that has
    even a small localized colored curve, marker, or highlight).
    """
    max_c = np.max(arr, axis=2).astype(np.int16)
    min_c = np.min(arr, axis=2).astype(np.int16)
    chroma = max_c - min_c

    # Fast exact check
    max_val = int(chroma.max())
    if max_val <= 3:
        return True
    if max_val > 22:
        return False

    # Statistical check for JPEG YCbCr chroma ringing (mean <= 1.5, p99.9 <= 6)
    if float(chroma.mean()) > 1.5 or float(np.percentile(chroma, 99.9)) > 6.0:
        return False

    # Localized 8x8 block check: ensures a thin colored line isn't washed out by global percentile
    h, w = chroma.shape
    bh = (h // 8) * 8
    bw = (w // 8) * 8
    if bh >= 8 and bw >= 8:
        blocks = chroma[:bh, :bw].reshape(bh // 8, 8, bw // 8, 8).mean(axis=(1, 3))
        if float(blocks.max()) > 4.5:
            return False
    return True


def compress_pdf_grayscale_images(
    pdf_path: str | Path,
    gray_bits: str | int = 8,
) -> dict[str, Any]:
    mode_str = str(gray_bits).strip().lower()
    if mode_str in ("0", "off", "none", "false") or pymupdf is None:
        return {"converted": 0, "skipped": True}

    target = Path(pdf_path).resolve()
    orig_size = target.stat().st_size if target.is_file() else 0
    if orig_size == 0:
        return {"converted": 0, "skipped": True}

    converted = 0
    quantized_4bit = 0
    tmp_out: Path | None = None

    with pymupdf.open(target) as doc:
        seen_xrefs: set[int] = set()
        for page in doc:
            for img_info in page.get_images(full=True):
                xref = int(img_info[0])
                smask = int(img_info[1])
                if xref in seen_xrefs or smask > 0:
                    continue
                seen_xrefs.add(xref)

                try:
                    px = pymupdf.Pixmap(doc, xref)
                except Exception:
                    continue

                if px.n != 3 or px.alpha:
                    continue

                arr = np.frombuffer(px.samples, dtype=np.uint8).reshape(px.height, px.width, 3)
                if not _is_rgb_array_monochrome_safe(arr):
                    continue

                # Luminance-preserving average of R,G,B to smooth out +/-2 JPEG noise
                gray_channel = ((arr[:, :, 0].astype(np.uint16) + arr[:, :, 1].astype(np.uint16) + arr[:, :, 2].astype(np.uint16) + 1) // 3).astype(np.uint8)
                use_4bit = False
                if mode_str == "4":
                    use_4bit = True
                elif mode_str == "adaptive":
                    extreme_ratio = float(np.mean((gray_channel < 25) | (gray_channel > 230)))
                    use_4bit = extreme_ratio >= 0.85

                if use_4bit:
                    q_arr = ((gray_channel >> 4) * 17).astype(np.uint8)
                    gray_bytes = q_arr.tobytes()
                    quantized_4bit += 1
                else:
                    gray_bytes = gray_channel.tobytes()

                doc.update_stream(xref, zlib.compress(gray_bytes, 9), compress=False)
                doc.xref_set_key(xref, "ColorSpace", "/DeviceGray")
                doc.xref_set_key(xref, "BitsPerComponent", "8")
                doc.xref_set_key(xref, "Filter", "/FlateDecode")
                doc.xref_set_key(xref, "DecodeParms", "null")
                doc.xref_set_key(xref, "Decode", "null")
                converted += 1

        if converted > 0:
            tmp_out = target.with_name(f"{target.stem}.__graytmp__.pdf")
            doc.save(str(tmp_out), garbage=4, deflate=True)

    if tmp_out is not None and tmp_out.is_file():
        os.replace(tmp_out, target)

    new_size = target.stat().st_size if target.is_file() else orig_size
    saved_pct = round((1.0 - (new_size / float(max(1, orig_size)))) * 100.0, 1)
    return {
        "converted": converted,
        "quantized_4bit": quantized_4bit,
        "orig_bytes": orig_size,
        "new_bytes": new_size,
        "saved_pct": saved_pct,
        "skipped": False,
    }


# =============================================================================
# Minimal Pure-Stdlib CDP WebSocket Client & Unified Batch/Single Compiler
# =============================================================================
class _MinimalCDPWebSocket:
    def __init__(self, ws_url: str, timeout: float = 60.0) -> None:
        m = re.match(r"^ws://([^:/]+):(\d+)(/.*)$", ws_url)
        if not m:
            raise ValueError(f"Invalid CDP WebSocket URL: {ws_url}")
        host, port, path = m.group(1), int(m.group(2)), m.group(3)
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)

        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))

        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("CDP connection closed during WebSocket handshake.")
            buf += chunk
        header_part, self._extra = buf.split(b"\r\n\r\n", 1)
        expected_accept = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        if b" 101 " not in header_part or expected_accept.encode("ascii") not in header_part:
            raise RuntimeError("CDP WebSocket handshake rejected by browser.")
        self._msg_id = 0
        self._event_queue: list[dict[str, Any]] = []

    def clear_events(self) -> None:
        self._event_queue.clear()

    def _recv_exact(self, n: int) -> bytes:
        out = bytearray()
        if self._extra:
            take = min(n, len(self._extra))
            out.extend(self._extra[:take])
            self._extra = self._extra[take:]
        while len(out) < n:
            chunk = self.sock.recv(min(65536, n - len(out)))
            if not chunk:
                raise EOFError("CDP connection closed unexpectedly.")
            out.extend(chunk)
        return bytes(out)

    def send_json(self, payload: dict[str, Any]) -> None:
        data = json.dumps(payload).encode("utf-8")
        mask = os.urandom(4)
        header = bytearray([0x81])
        length = len(data)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
        self.sock.sendall(bytes(header) + masked)

    def recv_json(self) -> dict[str, Any]:
        chunks: list[bytes] = []
        while True:
            b1, b2 = self._recv_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length)
            if masked:
                payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
            if opcode == 0x8:
                raise EOFError("Chrome CDP closed WebSocket.")
            if opcode == 0x9:
                pong_mask = os.urandom(4)
                pong_hdr = bytearray([0x8A, 0x80 | len(payload)]) + bytearray(pong_mask)
                self.sock.sendall(bytes(pong_hdr) + bytes(b ^ pong_mask[i & 3] for i, b in enumerate(payload)))
                continue
            if opcode == 0xA:
                continue
            chunks.append(payload)
            if fin:
                return json.loads(b"".join(chunks).decode("utf-8"))

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._msg_id += 1
        req_id = self._msg_id
        self.send_json({"id": req_id, "method": method, "params": params or {}})
        while True:
            msg = self.recv_json()
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP error in {method}: {msg['error']}")
                return msg.get("result", {})
            if "method" in msg and "id" not in msg:
                self._event_queue.append(msg)

    def wait_event(self, event_name: str, timeout: float = 30.0) -> dict[str, Any]:
        for idx, queued in enumerate(self._event_queue):
            if queued.get("method") == event_name:
                self._event_queue.pop(idx)
                return queued.get("params", {})

        deadline = time.perf_counter() + timeout
        old_to = self.sock.gettimeout()
        try:
            while True:
                rem = deadline - time.perf_counter()
                if rem <= 0:
                    raise TimeoutError(f"Timeout waiting for CDP event '{event_name}'.")
                self.sock.settimeout(rem)
                msg = self.recv_json()
                if msg.get("method") == event_name:
                    return msg.get("params", {})
                if "method" in msg and "id" not in msg:
                    self._event_queue.append(msg)
        finally:
            self.sock.settimeout(old_to)

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def _build_compile_report(
    md_file: Path,
    target_pdf: Path,
    layout_mode: str,
    missing_images: list[str],
    katex_errors: list[str],
    gray_stats: dict[str, Any],
) -> dict[str, Any]:
    pdf_pages = 0
    if pymupdf is not None:
        try:
            with pymupdf.open(target_pdf) as doc:
                pdf_pages = len(doc)
        except Exception:
            pass
    return {
        "status": "success",
        "md_path": str(md_file),
        "pdf_path": str(target_pdf),
        "pages": pdf_pages,
        "size_kb": round(target_pdf.stat().st_size / 1024.0, 1) if target_pdf.is_file() else 0.0,
        "layout_mode": layout_mode,
        "missing_images_count": len(missing_images),
        "missing_images": missing_images,
        "katex_errors_count": len(katex_errors),
        "katex_errors": katex_errors,
        "gray_stats": gray_stats,
    }


def _compile_single_cli_fallback(
    md_file: Path,
    target_pdf: Path,
    layout: str,
    embed_base64: bool,
    no_page_numbers: bool,
    resolved_gray: str,
    asset_base_dir: str | Path | None,
    layout_profile: dict[str, Any] | str | Path | None,
    data_dir: str | Path | None,
) -> dict[str, Any]:
    full_html, layout_mode, missing_images, text_len = _render_markdown_to_html(
        md_file,
        layout=layout,
        embed_base64=embed_base64,
        no_page_numbers=no_page_numbers,
        asset_base_dir=asset_base_dir,
        layout_profile=layout_profile,
    )
    browser_bin = find_browser_executable()
    timeout_sec = max(60, text_len // 2000 + 30)

    with tempfile.NamedTemporaryFile("w", suffix=".html", delete=False, encoding="utf-8") as tf:
        tf.write(full_html)
        temp_html_path = Path(tf.name)
    temp_pdf_path = temp_html_path.with_suffix(".pdf")

    try:
        with _acquire_chrome_profile_dir(data_dir=data_dir) as profile_dir:
            cmd = [
                browser_bin,
                "--headless=new",
                "--disable-gpu",
                "--disable-extensions",
                "--disable-background-networking",
                "--disable-sync",
                "--no-first-run",
                "--disable-default-apps",
                "--allow-file-access-from-files",
                f"--user-data-dir={str(profile_dir)}",
                "--no-pdf-header-footer",
                "--run-all-compositor-stages-before-draw",
                f"--print-to-pdf={str(temp_pdf_path)}",
                _path_to_file_uri(temp_html_path),
            ]
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout_sec,
            )
            if not temp_pdf_path.is_file() or temp_pdf_path.stat().st_size == 0:
                raise RuntimeError(
                    f"Failed to compile PDF via {browser_bin} (exit={result.returncode}): {result.stderr}"
                )
            shutil.move(str(temp_pdf_path), str(target_pdf))
    finally:
        if temp_html_path.exists():
            temp_html_path.unlink()
        if temp_pdf_path.exists():
            temp_pdf_path.unlink()

    gray_stats = compress_pdf_grayscale_images(target_pdf, gray_bits=resolved_gray)
    return _build_compile_report(md_file, target_pdf, layout_mode, missing_images, [], gray_stats)


def convert_md_batch_cdp(
    jobs: list[tuple[str | Path, str | Path | None]],
    layout: str = "auto",
    embed_base64: bool = False,
    no_page_numbers: bool = False,
    color_mode: str = "auto",
    gray_bits: str | int | None = None,
    asset_base_dir: str | Path | None = None,
    layout_profile: dict[str, Any] | str | Path | None = None,
    data_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """
    Compiles 1 or N Markdown files reusing a single headless Chrome/Edge CDP session,
    evaluating `.katex-error` DOM nodes directly in browser before `Page.printToPDF`,
    with automatic fallback to CLI `--print-to-pdf` if loopback sockets are blocked.
    """
    if not jobs:
        return []

    resolved_gray = resolve_gray_bits_from_color_mode(color_mode=color_mode, gray_bits=gray_bits)
    browser_bin = find_browser_executable()
    reports: list[dict[str, Any]] = []
    remaining_idx = 0

    try:
        with _acquire_chrome_profile_dir(data_dir=data_dir) as profile_dir:
            cmd = [
                browser_bin,
                "--headless=new",
                "--disable-gpu",
                "--disable-extensions",
                "--disable-background-networking",
                "--disable-sync",
                "--no-first-run",
                "--disable-default-apps",
                "--allow-file-access-from-files",
                f"--user-data-dir={str(profile_dir)}",
                "--remote-debugging-port=0",
                "about:blank",
            ]
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            ws_client: _MinimalCDPWebSocket | None = None
            try:
                debug_port = None
                deadline = time.perf_counter() + 15.0
                assert proc.stderr is not None
                while time.perf_counter() < deadline:
                    line = proc.stderr.readline()
                    if not line:
                        if proc.poll() is not None:
                            break
                        time.sleep(0.05)
                        continue
                    m = re.search(r"DevTools listening on ws://127\.0\.0\.1:(\d+)/", line)
                    if m:
                        debug_port = int(m.group(1))
                        break

                if debug_port is None:
                    raise RuntimeError("Could not acquire Chrome DevTools debugging port.")

                def _drain_stderr(stream: Any) -> None:
                    try:
                        for _ in stream:
                            pass
                    except Exception:
                        pass

                threading.Thread(target=_drain_stderr, args=(proc.stderr,), daemon=True).start()

                tabs_url = f"http://127.0.0.1:{debug_port}/json/list"
                page_ws_url = None
                for _ in range(25):
                    with urllib.request.urlopen(tabs_url, timeout=5) as resp:
                        tabs = json.loads(resp.read().decode("utf-8"))
                    for t in tabs:
                        if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                            page_ws_url = t["webSocketDebuggerUrl"]
                            break
                    if page_ws_url:
                        break
                    time.sleep(0.05)

                if not page_ws_url:
                    raise RuntimeError("No active CDP page target found.")

                ws_client = _MinimalCDPWebSocket(page_ws_url, timeout=90.0)
                ws_client.call("Page.enable")

                for idx, (md_p, out_p) in enumerate(jobs):
                    remaining_idx = idx
                    md_file = Path(md_p).expanduser().resolve()
                    if not md_file.is_file():
                        raise FileNotFoundError(f"Markdown file not found: {md_file}")
                    target_pdf = md_file.with_suffix(".pdf") if out_p is None else Path(out_p).expanduser().resolve()
                    target_pdf.parent.mkdir(parents=True, exist_ok=True)

                    full_html, layout_mode, missing_images, text_len = _render_markdown_to_html(
                        md_file,
                        layout=layout,
                        embed_base64=embed_base64,
                        no_page_numbers=no_page_numbers,
                        asset_base_dir=asset_base_dir,
                        layout_profile=layout_profile,
                    )
                    timeout_sec = max(60, text_len // 2000 + 30)

                    with tempfile.NamedTemporaryFile("w", suffix=".html", delete=False, encoding="utf-8") as tf:
                        tf.write(full_html)
                        temp_html_path = Path(tf.name)

                    katex_errors: list[str] = []
                    try:
                        ws_client.sock.settimeout(max(90.0, float(timeout_sec)))
                        ws_client.clear_events()
                        ws_client.call("Page.navigate", {"url": _path_to_file_uri(temp_html_path)})
                        ws_client.wait_event("Page.loadEventFired", timeout=timeout_sec)

                        eval_res = ws_client.call(
                            "Runtime.evaluate",
                            {
                                "expression": (
                                    "new Promise(r => {"
                                    "  const done = () => document.fonts.ready.then(() => {"
                                    "    const errs = Array.from(document.querySelectorAll('.katex-error'))"
                                    "      .map(e => (e.getAttribute('title') || e.textContent || '').trim())"
                                    "      .filter(Boolean).slice(0, 20);"
                                    "    r(errs);"
                                    "  });"
                                    "  if (window.__katexDone || document.readyState === 'complete') done();"
                                    "  else window.addEventListener('load', done, {once: true});"
                                    "})"
                                ),
                                "awaitPromise": True,
                                "returnByValue": True,
                            },
                        )
                        val = eval_res.get("result", {}).get("value")
                        if isinstance(val, list):
                            katex_errors = [str(x) for x in val if x]

                        pdf_res = ws_client.call(
                            "Page.printToPDF",
                            {
                                "printBackground": True,
                                "preferCSSPageSize": True,
                                "displayHeaderFooter": False,
                            },
                        )
                        target_pdf.write_bytes(base64.b64decode(pdf_res["data"]))
                    finally:
                        if temp_html_path.exists():
                            temp_html_path.unlink()

                    gray_stats = compress_pdf_grayscale_images(target_pdf, gray_bits=resolved_gray)
                    reports.append(
                        _build_compile_report(
                            md_file, target_pdf, layout_mode, missing_images, katex_errors, gray_stats
                        )
                    )
                    remaining_idx = idx + 1
            finally:
                if ws_client is not None:
                    ws_client.close()
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
    except FileNotFoundError:
        raise
    except Exception as exc:
        print(f"[sci_transcriber] CDP compile fallback ({exc})", file=sys.stderr)
        for md_p, out_p in jobs[remaining_idx:]:
            md_file = Path(md_p).expanduser().resolve()
            target_pdf = md_file.with_suffix(".pdf") if out_p is None else Path(out_p).expanduser().resolve()
            target_pdf.parent.mkdir(parents=True, exist_ok=True)
            reports.append(
                _compile_single_cli_fallback(
                    md_file=md_file,
                    target_pdf=target_pdf,
                    layout=layout,
                    embed_base64=embed_base64,
                    no_page_numbers=no_page_numbers,
                    resolved_gray=resolved_gray,
                    asset_base_dir=asset_base_dir,
                    layout_profile=layout_profile,
                    data_dir=data_dir,
                )
            )

    return reports


def convert_md_to_pdf(
    md_path: str | Path,
    output_pdf_path: str | Path | None = None,
    layout: str = "auto",
    embed_base64: bool = False,
    no_page_numbers: bool = False,
    color_mode: str = "auto",
    gray_bits: str | int | None = None,
    asset_base_dir: str | Path | None = None,
    layout_profile: dict[str, Any] | str | Path | None = None,
    data_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Compiles a single Markdown file to PDF via CDP (with KaTeX error check & CLI fallback)."""
    res_list = convert_md_batch_cdp(
        jobs=[(md_path, output_pdf_path)],
        layout=layout,
        embed_base64=embed_base64,
        no_page_numbers=no_page_numbers,
        color_mode=color_mode,
        gray_bits=gray_bits,
        asset_base_dir=asset_base_dir,
        layout_profile=layout_profile,
        data_dir=data_dir,
    )
    return res_list[0]
