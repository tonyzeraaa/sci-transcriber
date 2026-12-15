"""
analyzer.py
Dual-Mode Local CPU Preprocessor + Motor Camaleao (Automatic Genre & Geometry Profiling):
1. `<0.15s` `inspect_pdf()` X-Ray: classifies genre (`ieee-2col`, `paper-2col`, `paper-1col`,
   `book`, `prose`, `manual`, `datasheet`, `report`, `slides`), measures physical page geometry,
   true color presence, dominant typography (serif vs. sans), math/table cues, and TOC tree.
2. Cross-platform OCR dispatcher:
   - Windows: parallel WinRT `Windows.Media.Ocr` in a single PowerShell batch (~0.05s/page)
   - macOS / Linux: `tesseract` TSV bounding-box OCR when available
   - Graceful fallback: `SCANNED_MULTIMODAL_ONLY` (zero crash; crops 300 DPI figures via OpenCV
     + emits 150 DPI 2x2 contact sheets for multimodal reading).
3. Spatial multi-line caption matching on `DIGITAL_NATIVO` figures as well as `OCR_ESCANEADO`.
4. Mode-aware pre-filtering (`formulas`, `bibliography`) + automatic Two-Tier Glossary injection
   at the top of `draft_skeleton.md`.
5. Thread/process-safe `checkpoint.json` batch planner keeping scratch files inside the workspace
   at `<output_dir>/.temp/<batch_id>/`.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import cv2
import numpy as np

try:
    import pymupdf
except ImportError:
    pymupdf = None

from .cropper import crop_figures_from_page, save_pixmap_png_with_dpi
from .utils import (
    atomic_write_json,
    configure_pymupdf_quiet,
    file_lock,
    format_glossary_for_skeleton,
    load_two_tier_glossary,
    locked_update_json,
    parse_page_selection,
    read_json_safe,
    resolve_default_output_dir,
)

configure_pymupdf_quiet(pymupdf)

MATH_FONT_RE = re.compile(
    r"(?:CambriaMath|CMMI|CMSY|CMEX|CMR\d|Symbol|MTExtra|STIX|Euclid|Mathematical|Asana|LatinModernMath|TeXGyre.*Math)",
    re.IGNORECASE,
)
SERIF_FONT_RE = re.compile(
    r"(?:Times|NimbusRom|CMR|CMTI|CMBX|Cambria(?!Math)|Georgia|Garamond|Palatino|BookAntiqua|Minion|Baskerville|LiberationSerif|DejaVuSerif|Century|Serif)",
    re.IGNORECASE,
)
SANS_FONT_RE = re.compile(
    r"(?:Arial|Helvetica|Segoe|Calibri|Roboto|Inter|Verdana|Tahoma|OpenSans|Lato|SourceSans|LiberationSans|DejaVuSans|NimbusSan|CMSS|Futura|GillSans|Sans)",
    re.IGNORECASE,
)
UNICODE_MATH_RE = re.compile(r"[∫∑∏√±≈≃≠≤≥×÷→←↔⇒⇔∂∇∞∈∉⊂⊃∪∩∀∃λμπνθϕφψωαβγδϵεΔΣΩ]")
CAPTION_FIG_RE = re.compile(
    r"^\s*(?i:(?:(?:Supplementary|Supp\.?|Extended\s+Data|Extended|Appendix|Additional|Online)\s+)?"
    r"(?:Fig\.?|Figure|Figura|Diagrama|Diagram|Esquema|Scheme|Abb\.?|Abbildung)"
    r"(?:\s+(?:Suplementar|Complementar|Adicional))?"
    r"\s*(?:S|E|A)?\s*[0-9IVXLC]+[A-Za-z]?)"
    r"(?:\s*(?:[|:.\-–—()]|$)|\s+(?!(?i:show|shows|showing|is|are|was|were|has|have|had|can|will|may|and|or|in|on|at|of|for|to|with|from|by|illustrat|demonstrat|present|depict|compar|plot|display|indicat|represen|reveal|confirm|summariz|mostra|mostram|ilustra|apresenta|exibe)\b)[A-ZÁÉÍÓÚÂÊÔÃÕÇÄÖÜ0-9(])"
)
CAPTION_TABLE_RE = re.compile(
    r"^\s*(?:(?:Supplementary|Supp\.?|Extended\s+Data|Appendix)\s+)?(?:Table|Tabela|Quadro|Tab\.?)"
    r"(?:\s+Suplementar)?\s*(?:S|A)?\s*[0-9IVXLC]",
    re.IGNORECASE,
)
CAPTION_LISTING_RE = re.compile(r"^\s*(?:Listing|Listagem|Algorithm|Algoritmo)\b", re.IGNORECASE)

GENRE_LABELS: dict[str, tuple[str, str]] = {
    "ieee-2col": ("Artigo Científico IEEE (2 Colunas)", "IEEE Scientific Paper (2-Column)"),
    "paper-2col": ("Artigo Científico (2 Colunas)", "Scientific Paper (2-Column)"),
    "paper-1col": ("Artigo / Preprint Acadêmico (1 Coluna)", "Academic Paper / Preprint (1-Column)"),
    "book": ("Livro Técnico / Capítulo Didático", "Technical Book / Textbook Chapter"),
    "prose": ("Texto Corrido / Ensaio", "Continuous Prose / Essay"),
    "manual": ("Manual Técnico / Guia do Operador", "Technical Manual / Operator Guide"),
    "datasheet": ("Datasheet / Norma Técnica", "Technical Datasheet / Specification"),
    "report": ("Relatório Técnico / Lista de Exercícios", "Technical Report / Problem Set"),
    "slides": ("Apresentação de Slides (Paisagem)", "Slide Presentation (Landscape)"),
    "slides-handout": ("Apostila de Estudo (de Slides)", "Study Handout (from Slides)"),
}


def _require_pymupdf() -> Any:
    if pymupdf is None:
        raise RuntimeError(
            "PyMuPDF (pymupdf) is not installed. Run: py -m pip install pymupdf opencv-python-headless numpy pillow markdown"
        )
    return pymupdf


def _is_white_color(color: Any) -> bool:
    if color is None:
        return True
    if isinstance(color, (int, float)):
        return float(color) >= 0.97
    if isinstance(color, (tuple, list)):
        if len(color) == 1:
            return float(color[0]) >= 0.97
        if len(color) == 3:
            return all(float(c) >= 0.97 for c in color)
        if len(color) == 4:
            return all(float(c) <= 0.03 for c in color)
    return False


def _is_page_monochrome(page: Any) -> bool:
    """Fast vector/image-header check for purely monochrome pages."""
    try:
        for im in page.get_image_info(xrefs=True):
            cs = im.get("colorspace")
            if isinstance(cs, int) and cs >= 3:
                return False
            if isinstance(cs, str) and ("RGB" in cs.upper() or "CMYK" in cs.upper()):
                return False
        for d in page.get_drawings():
            for key in ("color", "fill"):
                c = d.get(key)
                if isinstance(c, (tuple, list)) and len(c) == 3:
                    if max(abs(c[0] - c[1]), abs(c[0] - c[2]), abs(c[1] - c[2])) > 0.05:
                        return False
                elif isinstance(c, (tuple, list)) and len(c) == 4:
                    if max(c[0], c[1], c[2]) > 0.05:
                        return False
    except Exception:
        return False
    return True


def _detect_page_true_color(page: Any) -> bool:
    """
    Detects whether a page visually contains real color (ignoring grayscale scans
    stored inside RGB JPEG streams with minor YCbCr chroma noise <= 8).
    Renders a tiny 36 DPI thumbnail (~2ms) to inspect actual pixel chroma.
    """
    try:
        for d in page.get_drawings():
            for key in ("color", "fill"):
                c = d.get(key)
                if isinstance(c, (tuple, list)) and len(c) == 3:
                    if max(abs(c[0] - c[1]), abs(c[0] - c[2]), abs(c[1] - c[2])) > 0.10:
                        return True
        pix = page.get_pixmap(dpi=36, colorspace=pymupdf.csRGB, alpha=False)
        arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, 3)
        max_c = np.max(arr, axis=2).astype(np.int16)
        min_c = np.min(arr, axis=2).astype(np.int16)
        chroma = max_c - min_c
        # Real colored text, curves, callouts, or photos have chroma >= 24 on >= 0.15% of pixels
        colored_ratio = float(np.mean(chroma >= 24))
        if colored_ratio >= 0.0015:
            return True
        if int(np.percentile(chroma, 99.9)) >= 38:
            return True
    except Exception:
        return False
    return False


def _classify_page_digital_vs_scanned(page: Any, native_text: str) -> bool:
    """Distinguishes DIGITAL_NATIVO (True) from OCR_ESCANEADO (False), handling hybrid scans."""
    pw = max(1.0, float(page.rect.width))
    ph = max(1.0, float(page.rect.height))
    page_area = pw * ph

    imgs = page.get_image_info(xrefs=True)
    has_fullpage_image = False
    for im in imgs:
        x0, y0, x1, y1 = im["bbox"]
        x0 = max(0.0, min(pw, x0))
        y0 = max(0.0, min(ph, y0))
        x1 = max(0.0, min(pw, x1))
        y1 = max(0.0, min(ph, y1))
        bw = max(0.0, x1 - x0)
        bh = max(0.0, y1 - y0)
        if (bw * bh) / page_area > 0.85 or (bw > pw * 0.88 and bh > ph * 0.88):
            has_fullpage_image = True
            break

    text_len = len(native_text)
    if has_fullpage_image:
        return text_len >= 250
    return text_len >= 40 or (text_len >= 15 and len(imgs) > 0)


# =============================================================================
# Cross-Platform OCR Dispatcher (Windows.Media.Ocr -> Tesseract TSV -> Fallback)
# =============================================================================
def run_windows_native_ocr(
    image_paths: list[str],
    lang_prefix: str = "en",
    batch_size: int = 16,
) -> dict[str, list[dict[str, Any]]]:
    """Parallel WinRT `Windows.Media.Ocr` in a single PowerShell batch (~0.05s/page)."""
    if not image_paths or sys.platform != "win32":
        return {}

    ps_bin = shutil.which("powershell") or shutil.which("pwsh")
    if not ps_bin:
        return {}

    safe_lang = re.sub(r"[^A-Za-z0-9_-]", "", (lang_prefix or "en").strip()) or "en"
    resolved_paths = [str(Path(p).resolve()) for p in image_paths]
    paths_json = json.dumps(resolved_paths)

    ps_script = f"""
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [System.Text.Encoding]::UTF8
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Globalization.Language, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
$null = [Windows.Storage.Streams.IRandomAccessStream, Windows.Storage, ContentType = WindowsRuntime]

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {{
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
}})[0]

function ToTask($WinRtTask, $ResultType) {{
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    return $asTask.Invoke($null, @($WinRtTask))
}}

function Await($WinRtTask, $ResultType) {{
    $netTask = ToTask $WinRtTask $ResultType
    $netTask.Wait(-1) | Out-Null
    return $netTask.Result
}}

$langs = @([Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages)
if ($langs.Count -eq 0) {{
    throw "No Windows.Media.Ocr language packs installed."
}}

$matched = @($langs | Where-Object {{ $_.LanguageTag -like '{safe_lang}*' }})
if ($matched.Count -gt 0) {{
    $selectedLang = $matched[0]
}} else {{
    $enMatch = @($langs | Where-Object {{ $_.LanguageTag -like 'en*' }})
    if ($enMatch.Count -gt 0) {{ $selectedLang = $enMatch[0] }} else {{ $selectedLang = $langs[0] }}
}}

$langObj = New-Object Windows.Globalization.Language($selectedLang.LanguageTag)
$pathsJson = [Console]::In.ReadToEnd()
$rawPaths = ConvertFrom-Json $pathsJson
if ($rawPaths -is [string]) {{
    $paths = @($rawPaths)
}} else {{
    $paths = @([string[]]$rawPaths)
}}
$output = @{{}}
$chunkSize = {max(1, int(batch_size))}

for ($offset = 0; $offset -lt $paths.Count; $offset += $chunkSize) {{
    $endIdx = [Math]::Min($offset + $chunkSize, $paths.Count) - 1
    $jobs = New-Object System.Collections.ArrayList
    try {{
        for ($i = $offset; $i -le $endIdx; $i++) {{
            $p = $paths[$i]
            $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($p)) ([Windows.Storage.StorageFile])
            $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
            $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
            $bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
            $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($langObj)
            if ($null -eq $engine) {{
                throw "Failed to create OcrEngine for '$($selectedLang.LanguageTag)'."
            }}
            $ocrTask = ToTask ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
            [void]$jobs.Add([PSCustomObject]@{{
                Path = $p
                Stream = $stream
                Bitmap = $bitmap
                Task = $ocrTask
            }})
        }}

        $taskArr = [System.Threading.Tasks.Task[]]@($jobs | ForEach-Object {{ $_.Task }})
        if ($taskArr.Count -gt 0) {{
            [System.Threading.Tasks.Task]::WaitAll($taskArr)
        }}

        foreach ($job in $jobs) {{
            $res = $job.Task.Result
            $linesList = @()
            foreach ($line in $res.Lines) {{
                $rects = @($line.Words | ForEach-Object {{ $_.BoundingRect }})
                if ($rects.Count -gt 0) {{
                    $r0 = $rects[0]
                    $rLast = $rects[$rects.Count - 1]
                    $minY = ($rects | Measure-Object -Property Y -Minimum).Minimum
                    $maxB = ($rects | ForEach-Object {{ $_.Y + $_.Height }} | Measure-Object -Maximum).Maximum
                    $linesList += @{{
                        text = $line.Text
                        x = [int]$r0.X
                        y = [int]$minY
                        w = [int][Math]::Max(1, (($rLast.X + $rLast.Width) - $r0.X))
                        h = [int][Math]::Max(1, ($maxB - $minY))
                    }}
                }}
            }}
            $output[$job.Path] = $linesList
        }}
    }} finally {{
        foreach ($job in $jobs) {{
            if ($null -ne $job.Bitmap) {{ $job.Bitmap.Dispose() }}
            if ($null -ne $job.Stream) {{ $job.Stream.Dispose() }}
        }}
    }}
}}

$output | ConvertTo-Json -Depth 5 -Compress
"""
    try:
        proc = subprocess.run(
            [ps_bin, "-NoProfile", "-Command", ps_script],
            input=paths_json,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(60, len(image_paths) * 4),
        )
    except Exception as exc:
        print(f"[sci_transcriber] Windows OCR invocation warning: {exc}", file=sys.stderr)
        return {}

    if proc.returncode != 0 or not proc.stdout.strip():
        return {}

    try:
        parsed = json.loads(proc.stdout.strip(), strict=False)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


_TESS_LANG_MAP = {
    "en": "eng",
    "pt": "por",
    "pt-br": "por",
    "es": "spa",
    "fr": "fra",
    "de": "deu",
    "it": "ita",
}


def run_tesseract_tsv_ocr(
    image_paths: list[str],
    lang_prefix: str = "en",
) -> dict[str, list[dict[str, Any]]]:
    """
    Cross-platform OCR fallback for macOS/Linux using `tesseract <img> stdout -l <lang> tsv`,
    producing identical `{text, x, y, w, h}` line boxes for OpenCV & 2-column sorting.
    """
    tess_bin = shutil.which("tesseract")
    if not tess_bin or not image_paths:
        return {}

    norm_lang = (lang_prefix or "en").strip().lower().replace("_", "-")
    tess_lang = _TESS_LANG_MAP.get(norm_lang) or _TESS_LANG_MAP.get(norm_lang.split("-")[0], "eng")
    output: dict[str, list[dict[str, Any]]] = {}

    for raw_p in image_paths:
        resolved = str(Path(raw_p).resolve())
        try:
            proc = subprocess.run(
                [tess_bin, resolved, "stdout", "-l", tess_lang, "tsv"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            if proc.returncode != 0 and tess_lang != "eng":
                proc = subprocess.run(
                    [tess_bin, resolved, "stdout", "-l", "eng", "tsv"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                )
            if proc.returncode != 0 or not proc.stdout:
                output[resolved] = []
                continue

            grouped: dict[tuple[int, int, int], list[tuple[str, int, int, int, int]]] = {}
            for row_idx, row in enumerate(proc.stdout.splitlines()):
                if row_idx == 0 or not row.strip():
                    continue
                cols = row.split("\t")
                if len(cols) < 12:
                    continue
                try:
                    level = int(cols[0])
                    blk_n, par_n, line_n = int(cols[2]), int(cols[3]), int(cols[4])
                    left, top, width, height = int(cols[6]), int(cols[7]), int(cols[8]), int(cols[9])
                    conf = float(cols[10])
                    word = cols[11].strip()
                except ValueError:
                    continue
                if level == 5 and word and conf >= 0:
                    grouped.setdefault((blk_n, par_n, line_n), []).append(
                        (word, left, top, width, height)
                    )

            page_lines: list[dict[str, Any]] = []
            for words in grouped.values():
                text = " ".join(w[0] for w in words)
                min_x = min(w[1] for w in words)
                min_y = min(w[2] for w in words)
                max_x = max(w[1] + w[3] for w in words)
                max_y = max(w[2] + w[4] for w in words)
                page_lines.append(
                    {
                        "text": text,
                        "x": int(min_x),
                        "y": int(min_y),
                        "w": max(1, int(max_x - min_x)),
                        "h": max(1, int(max_y - min_y)),
                    }
                )
            output[resolved] = page_lines
        except Exception:
            output[resolved] = []

    return output


def run_platform_ocr(
    image_paths: list[str],
    lang_prefix: str = "en",
) -> tuple[dict[str, list[dict[str, Any]]], str]:
    """
    Dispatches OCR across platforms without ever crashing on missing engines.
    Returns `(ocr_map, engine_used)` where `engine_used` is `"winrt"`, `"tesseract"`,
    or `"multimodal_only"`.
    """
    if not image_paths:
        return {}, "none"
    if sys.platform == "win32":
        res = run_windows_native_ocr(image_paths, lang_prefix=lang_prefix)
        if res:
            return res, "winrt"
    if shutil.which("tesseract"):
        res = run_tesseract_tsv_ocr(image_paths, lang_prefix=lang_prefix)
        if res:
            return res, "tesseract"
    return {}, "multimodal_only"


# =============================================================================
# OpenCV Gutter, Two-Column OCR Split & Refined Figure Detection
# =============================================================================
def _detect_vertical_gutter_x(img_gray: np.ndarray) -> tuple[int, int] | None:
    h, w = img_gray.shape[:2]
    if w < 280 or h < 280 or w > h * 1.05:
        return None
    body = img_gray[int(h * 0.22) : int(h * 0.82), :]
    dark = body < 210
    col_density = np.mean(dark, axis=0)

    x_start = int(w * 0.44)
    x_end = int(w * 0.56)
    band = col_density[x_start:x_end]
    white_cols = band < 0.015

    best_len = 0
    best_run: tuple[int, int] | None = None
    cur_start: int | None = None
    for idx, is_w in enumerate(white_cols):
        if is_w:
            if cur_start is None:
                cur_start = idx
        else:
            if cur_start is not None:
                run_len = idx - cur_start
                if run_len > best_len:
                    best_len = run_len
                    best_run = (x_start + cur_start, x_start + idx)
                cur_start = None
    if cur_start is not None:
        run_len = len(white_cols) - cur_start
        if run_len > best_len:
            best_len = run_len
            best_run = (x_start + cur_start, x_start + len(white_cols))

    if best_run is None or best_len < max(6, int(w * 0.010)):
        return None

    left_ink = float(np.mean(col_density[int(w * 0.10) : best_run[0]]))
    right_ink = float(np.mean(col_density[best_run[1] : int(w * 0.90)]))
    if left_ink < 0.02 or right_ink < 0.02:
        return None
    return best_run


def _resplit_merged_two_col_ocr(
    scanned_entries: list[dict[str, Any]],
    ocr_map: dict[str, list[dict[str, Any]]],
    out_temp: Path,
    ocr_lang: str,
) -> None:
    split_jobs: list[dict[str, Any]] = []
    temp_strip_paths: list[str] = []

    for entry in scanned_entries:
        hi_path_str = entry["high_res_path"]
        lines = ocr_map.get(hi_path_str, [])
        if len(lines) < 10:
            continue
        img_bytes = np.fromfile(hi_path_str, dtype=np.uint8)
        img_gray = cv2.imdecode(img_bytes, cv2.IMREAD_GRAYSCALE)
        if img_gray is None:
            continue
        h, w = img_gray.shape[:2]
        gutter = _detect_vertical_gutter_x(img_gray)
        if gutter is None:
            continue

        gx0, gx1 = gutter
        gmid = (gx0 + gx1) // 2
        body_y0, body_y1 = int(h * 0.18), int(h * 0.90)
        crossing = [
            ln
            for ln in lines
            if body_y0 <= ln["y"] <= body_y1 and ln["x"] < gx0 - 15 and (ln["x"] + ln["w"]) > gx1 + 15
        ]
        if len(crossing) < 3:
            continue

        col_y0 = body_y0
        for y in range(int(h * 0.08), int(h * 0.45)):
            if np.mean(img_gray[y : y + 30, gx0:gx1] < 210) < 0.01:
                col_y0 = y
                break
        col_y1 = int(h * 0.95)

        left_strip = img_gray[col_y0:col_y1, 0:gmid]
        right_strip = img_gray[col_y0:col_y1, gmid:w]
        pnum = entry["page"]
        left_path = (out_temp / f"_col_p{pnum}_L.png").resolve()
        right_path = (out_temp / f"_col_p{pnum}_R.png").resolve()

        ok_l, buf_l = cv2.imencode(".png", left_strip)
        ok_r, buf_r = cv2.imencode(".png", right_strip)
        if ok_l and ok_r:
            buf_l.tofile(str(left_path))
            buf_r.tofile(str(right_path))
            temp_strip_paths.extend([str(left_path), str(right_path)])
            split_jobs.append(
                {
                    "hi_path": hi_path_str,
                    "left_path": str(left_path),
                    "right_path": str(right_path),
                    "col_y0": col_y0,
                    "col_y1": col_y1,
                    "gmid": gmid,
                }
            )

    if not split_jobs:
        return

    try:
        strip_ocr, _ = run_platform_ocr(temp_strip_paths, lang_prefix=ocr_lang)
        for job in split_jobs:
            orig_lines = ocr_map.get(job["hi_path"], [])
            kept = [ln for ln in orig_lines if ln["y"] < job["col_y0"] or ln["y"] >= job["col_y1"]]
            for ln in strip_ocr.get(job["left_path"], []):
                kept.append(
                    {
                        "text": ln["text"],
                        "x": ln["x"],
                        "y": ln["y"] + job["col_y0"],
                        "w": ln["w"],
                        "h": ln["h"],
                    }
                )
            for ln in strip_ocr.get(job["right_path"], []):
                kept.append(
                    {
                        "text": ln["text"],
                        "x": ln["x"] + job["gmid"],
                        "y": ln["y"] + job["col_y0"],
                        "w": ln["w"],
                        "h": ln["h"],
                    }
                )
            ocr_map[job["hi_path"]] = kept
    finally:
        for tp in temp_strip_paths:
            p = Path(tp)
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass


def _count_contiguous_runs(mask: np.ndarray) -> int:
    runs = 0
    in_run = False
    for val in mask:
        if val and not in_run:
            runs += 1
            in_run = True
        elif not val:
            in_run = False
    return runs


def _is_likely_table_frame(
    ymin: int,
    xmin: int,
    ymax: int,
    xmax: int,
    roi_closed: np.ndarray,
    ocr_lines: list[dict[str, Any]],
    nearby_captions_below: list[dict[str, Any]],
    nearby_captions_above: list[dict[str, Any]],
) -> bool:
    below_txt = " ".join(c.get("text", "") for c in nearby_captions_below)
    above_txt = " ".join(c.get("text", "") for c in nearby_captions_above)
    has_fig_cap = bool(CAPTION_FIG_RE.search(below_txt) or CAPTION_FIG_RE.search(above_txt))
    has_table_cap = bool(CAPTION_TABLE_RE.search(above_txt) or CAPTION_TABLE_RE.search(below_txt))
    has_listing_cap = bool(CAPTION_LISTING_RE.search(below_txt) or CAPTION_LISTING_RE.search(above_txt))

    inside_lines = []
    box_area = max(1, (xmax - xmin) * (ymax - ymin))
    text_area = 0
    top_band_y = ymin + int((ymax - ymin) * 0.35)
    has_internal_table_title = False
    for ln in ocr_lines:
        cx = ln["x"] + ln["w"] / 2.0
        cy = ln["y"] + ln["h"] / 2.0
        if xmin <= cx <= xmax and ymin <= cy <= ymax:
            inside_lines.append(ln)
            text_area += ln["w"] * ln["h"]
            if ln["y"] <= top_band_y and CAPTION_TABLE_RE.search(ln.get("text", "").strip()):
                has_internal_table_title = True

    if has_listing_cap:
        return False
    if has_internal_table_title and not CAPTION_FIG_RE.search(below_txt):
        return True
    if has_table_cap and not has_fig_cap:
        return True
    if has_fig_cap:
        return False

    ch, cw = roi_closed.shape[:2]
    row_ratios = np.sum(roi_closed > 0, axis=1) / float(max(1, cw))
    horiz_rule_mask = row_ratios > 0.75
    horiz_rule_rows = int(np.sum(horiz_rule_mask))
    h_rule_clusters = _count_contiguous_runs(horiz_rule_mask)
    text_ratio = text_area / float(box_area)

    if len(inside_lines) >= 6 and text_ratio > 0.10 and h_rule_clusters >= 3:
        return True
    if len(inside_lines) >= 4 and text_ratio > 0.18 and horiz_rule_rows >= 2:
        return True
    if len(inside_lines) >= 5 and text_ratio > 0.25:
        return True
    return False


def _expand_plot_axis_margins(
    ymin: int,
    xmin: int,
    ymax: int,
    xmax: int,
    h: int,
    w: int,
    ocr_lines: list[dict[str, Any]],
    img_gray: np.ndarray | None = None,
    gutter: tuple[int, int] | None = None,
    cap_below_y: int | None = None,
) -> tuple[int, int, int, int]:
    new_xmin, new_ymax = xmin, ymax
    max_left_reach = int(w * 0.095)
    max_bot_reach = int(h * 0.065)

    col_left_bound = ((gutter[0] + gutter[1]) // 2) if (gutter is not None and xmin >= gutter[0] - 5) else 0
    min_allowed_xmin = max(col_left_bound, xmin - max_left_reach)
    max_allowed_ymax = min(h, cap_below_y - 4) if cap_below_y is not None else h

    for ln in ocr_lines:
        txt = ln.get("text", "").strip()
        if not txt or len(txt) > 36:
            continue
        if CAPTION_FIG_RE.search(txt) or CAPTION_TABLE_RE.search(txt) or CAPTION_LISTING_RE.search(txt):
            continue
        lx0, ly0 = ln["x"], ln["y"]
        lx1, ly1 = lx0 + ln["w"], ly0 + ln["h"]

        if (
            lx1 >= min_allowed_xmin
            and lx0 >= col_left_bound
            and lx0 < xmin
            and lx1 <= xmin + 12
            and ly1 >= ymin - 12
            and ly0 <= ymax + 16
            and ln["w"] <= int(w * 0.12)
        ):
            new_xmin = min(new_xmin, max(col_left_bound, lx0 - 4))

        if (
            ly0 >= ymax - 8
            and ly1 <= min(ymax + max_bot_reach, max_allowed_ymax)
            and lx1 >= xmin - int(w * 0.05)
            and lx0 <= xmax + int(w * 0.05)
            and ln["h"] <= int(h * 0.04)
        ):
            words = txt.split()
            is_prose = len(words) >= 6 and not any(ch.isdigit() for ch in txt)
            if not is_prose:
                new_ymax = max(new_ymax, min(max_allowed_ymax, ly1 + 4))

    if img_gray is not None and new_xmin > min_allowed_xmin + 4 and (ymax - ymin) >= 40:
        strip_x0 = min_allowed_xmin
        strip_x1 = new_xmin
        strip = img_gray[ymin:ymax, strip_x0:strip_x1] < 210
        if strip.size > 0:
            col_ink = np.mean(strip, axis=0)
            max_gap = max(20, int(w * 0.025))
            max_band_w = max(40, int(w * 0.055))
            cur_rel = len(col_ink) - 1
            best_left_x = new_xmin

            for _band_pass in range(3):
                gap = 0
                while cur_rel >= 0 and col_ink[cur_rel] <= 0.008:
                    cur_rel -= 1
                    gap += 1
                    if gap > max_gap:
                        break
                if cur_rel < 0 or gap > max_gap:
                    break
                if col_ink[cur_rel] >= 0.80:
                    break

                band_right_rel = cur_rel
                band_left_rel = cur_rel
                intra_gap = 0
                while cur_rel >= 0:
                    if col_ink[cur_rel] >= 0.80:
                        break
                    if col_ink[cur_rel] > 0.008:
                        band_left_rel = cur_rel
                        intra_gap = 0
                    else:
                        intra_gap += 1
                        if intra_gap > 6:
                            break
                    cur_rel -= 1

                cand_x0 = strip_x0 + band_left_rel
                cand_x1 = strip_x0 + band_right_rel + 1
                if (cand_x1 - cand_x0) > max_band_w:
                    break
                overlaps_side_prose = any(
                    ln["w"] > w * 0.14
                    and (ln["y"] + ln["h"]) > ymin + 6
                    and ln["y"] < ymax - 6
                    and (ln["x"] + ln["w"]) > cand_x0
                    and ln["x"] < cand_x1
                    for ln in ocr_lines
                )
                if not overlaps_side_prose:
                    best_left_x = min(best_left_x, max(col_left_bound, cand_x0 - 4))
                else:
                    break

            new_xmin = min(new_xmin, best_left_x)

    return ymin, new_xmin, new_ymax, xmax


def _detect_listing_blocks(
    img_gray: np.ndarray,
    ocr_lines: list[dict[str, Any]],
    existing_boxes_px: list[tuple[int, int, int, int]],
) -> list[dict[str, Any]]:
    h, w = img_gray.shape[:2]
    listing_caps = [ln for ln in ocr_lines if CAPTION_LISTING_RE.search(ln.get("text", "").strip())]
    if not listing_caps:
        return []

    found_listings: list[dict[str, Any]] = []
    sorted_lines = sorted(ocr_lines, key=lambda ln: (ln["y"], ln["x"]))

    for cap in listing_caps:
        cap_y = cap["y"]
        already_covered = any(
            ey1 <= cap_y + 20 and cap_y - ey1 <= int(h * 0.08)
            for _ey0, _ex0, ey1, _ex1 in existing_boxes_px
        )
        if already_covered:
            continue

        above = [ln for ln in sorted_lines if (ln["y"] + ln["h"]) <= cap_y + 4]
        above.sort(key=lambda ln: ln["y"], reverse=True)

        block_lines: list[dict[str, Any]] = []
        last_top = cap_y
        max_gap = max(24, int(h * 0.025))
        for ln in above:
            txt = ln.get("text", "").strip()
            if CAPTION_FIG_RE.search(txt) or CAPTION_LISTING_RE.search(txt):
                break
            gap = last_top - (ln["y"] + ln["h"])
            if block_lines and gap > max_gap:
                break
            if not block_lines and gap > int(h * 0.06):
                break
            if len(txt) > 55 and txt.endswith(".") and not re.search(
                r"\d+\.\d{2,}|SURF|OPER|EFFL|AXCL|ZEMAX", txt, re.I
            ):
                if len(block_lines) >= 3:
                    break
            block_lines.append(ln)
            last_top = min(last_top, ln["y"])

        if len(block_lines) >= 3:
            by0 = max(0, min(ln["y"] for ln in block_lines) - 8)
            bx0 = max(0, min(ln["x"] for ln in block_lines) - 10)
            by1 = min(h, max(ln["y"] + ln["h"] for ln in block_lines) + 6)
            bx1 = min(w, max(ln["x"] + ln["w"] for ln in block_lines) + 10)
            if (by1 - by0) >= int(h * 0.06) and (bx1 - bx0) >= int(w * 0.25):
                found_listings.append(
                    {
                        "box_2d": [
                            round(by0 * 1000.0 / h, 1),
                            round(bx0 * 1000.0 / w, 1),
                            round(by1 * 1000.0 / h, 1),
                            round(bx1 * 1000.0 / w, 1),
                        ],
                        "caption_hint": cap.get("text", "").strip(),
                        "is_listing": True,
                    }
                )

    return found_listings


def _collect_multiline_caption(
    anchor_cap: dict[str, Any],
    all_lines: list[dict[str, Any]],
    col_min_x: float,
    col_max_x: float,
    img_h: int,
) -> str:
    """
    Expands a single-line caption anchor (`Fig. 1. ...`) to include immediate multi-line
    continuations in the same column band (up to 5 lines), avoiding truncated captions.
    """
    sorted_below = sorted(
        [
            ln
            for ln in all_lines
            if ln is not anchor_cap
            and ln["y"] >= anchor_cap["y"] + max(2, int(anchor_cap["h"] * 0.45))
            and (ln["x"] + ln["w"]) >= col_min_x
            and ln["x"] <= col_max_x
        ],
        key=lambda ln: (ln["y"], ln["x"]),
    )
    parts = [anchor_cap.get("text", "").strip()]
    prev_bot = anchor_cap["y"] + anchor_cap["h"]
    prev_h = max(8, anchor_cap["h"])
    max_gap = max(14, int(prev_h * 0.90), int(img_h * 0.012))

    for ln in sorted_below:
        if len(parts) >= 5:
            break
        gap = ln["y"] - prev_bot
        if gap > max_gap:
            break
        txt = ln.get("text", "").strip()
        if not txt:
            break
        if CAPTION_FIG_RE.search(txt) or CAPTION_TABLE_RE.search(txt) or CAPTION_LISTING_RE.search(txt):
            break
        # Stop if font height jumps significantly (heading or larger body paragraph)
        if ln["h"] > prev_h * 1.28:
            break
        parts.append(txt)
        prev_bot = ln["y"] + ln["h"]

    return re.sub(r"\s+", " ", " ".join(parts)).strip()


def detect_figures_opencv_and_captions(
    image_path: Path,
    ocr_lines: list[dict[str, Any]],
    is_two_col_hint: bool = False,
) -> list[dict[str, Any]]:
    img_bytes = np.fromfile(str(image_path), dtype=np.uint8)
    img = cv2.imdecode(img_bytes, cv2.IMREAD_GRAYSCALE)
    if img is None:
        return []

    h, w = img.shape
    gutter = _detect_vertical_gutter_x(img)
    if not is_two_col_hint:
        is_two_col_hint = gutter is not None

    _, thresh = cv2.threshold(img, 200, 255, cv2.THRESH_BINARY_INV)
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5))
    closed = cv2.morphologyEx(thresh, cv2.MORPH_CLOSE, kernel)
    contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    caption_lines = [
        ln
        for ln in ocr_lines
        if CAPTION_FIG_RE.search(ln.get("text", "").strip())
        or CAPTION_TABLE_RE.search(ln.get("text", "").strip())
        or CAPTION_LISTING_RE.search(ln.get("text", "").strip())
    ]

    min_w_ratio = 0.22 if is_two_col_hint else 0.35
    min_h_ratio = 0.07 if is_two_col_hint else 0.08

    raw_frames: list[tuple[int, int, int, int]] = []
    for c in contours:
        x, y, cw, ch = cv2.boundingRect(c)
        if cw > w * min_w_ratio and ch > h * min_h_ratio:
            if cw > w * 0.94 and ch > h * 0.94:
                continue
            raw_frames.append((y, x, y + ch, x + cw))

    raw_frames.sort(key=lambda b: (b[0], b[1]))

    final_figures: list[dict[str, Any]] = []
    accepted_px_boxes: list[tuple[int, int, int, int]] = []
    claimed_below_cap_ids: set[int] = set()

    for ymin, xmin, ymax, xmax in raw_frames:
        cw = xmax - xmin
        ch = ymax - ymin
        roi = closed[ymin:ymax, xmin:xmax]

        nearby_below_raw = [
            cap
            for cap in caption_lines
            if ymax - 25 <= cap["y"] <= ymax + int(h * 0.08)
            and (cap["x"] + cap["w"]) >= xmin - int(w * 0.08)
            and cap["x"] <= xmax + int(w * 0.08)
        ]
        nearby_below: list[dict[str, Any]] = []
        for cap in nearby_below_raw:
            has_intervening_prose = False
            for ln in ocr_lines:
                if ln is cap:
                    continue
                if ln["y"] >= ymax + 4 and (ln["y"] + ln["h"]) < cap["y"] - 2:
                    if (ln["x"] + ln["w"]) >= xmin and ln["x"] <= xmax and ln["w"] > w * 0.35:
                        ltxt = ln.get("text", "").strip()
                        if not (
                            CAPTION_FIG_RE.search(ltxt)
                            or CAPTION_TABLE_RE.search(ltxt)
                            or CAPTION_LISTING_RE.search(ltxt)
                        ):
                            has_intervening_prose = True
                            break
            if not has_intervening_prose:
                nearby_below.append(cap)

        nearby_above = [
            cap
            for cap in caption_lines
            if id(cap) not in claimed_below_cap_ids
            and ymin - int(h * 0.07) <= (cap["y"] + cap["h"]) <= ymin + 20
            and (cap["x"] + cap["w"]) >= xmin - int(w * 0.08)
            and cap["x"] <= xmax + int(w * 0.08)
        ]

        if _is_likely_table_frame(ymin, xmin, ymax, xmax, roi, ocr_lines, nearby_below, nearby_above):
            continue

        for cap in nearby_below:
            claimed_below_cap_ids.add(id(cap))

        cap_below_y = min((c["y"] for c in nearby_below), default=None)
        ymin_e, xmin_e, ymax_e, xmax_e = _expand_plot_axis_margins(
            ymin, xmin, ymax, xmax, h, w, ocr_lines, img_gray=img, gutter=gutter, cap_below_y=cap_below_y
        )

        nearby_below.sort(key=lambda c: (round(c["y"] / 18.0), c["x"]))
        fig_below = [
            c
            for c in nearby_below
            if CAPTION_FIG_RE.search(c.get("text", "")) or CAPTION_LISTING_RE.search(c.get("text", ""))
        ]

        col_min_x = max(0.0, xmin_e - w * 0.08)
        col_max_x = min(float(w), xmax_e + w * 0.08)
        if len(fig_below) == 1:
            combined_caption_text = _collect_multiline_caption(
                fig_below[0], ocr_lines, col_min_x, col_max_x, h
            )
        else:
            combined_caption_text = " ".join(c["text"] for c in (fig_below or nearby_below))

        raw_fig_mentions = re.findall(
            r"(?<!for\s)(?<!in\s)(?<!of\s)(?<!from\s)(?<!see\s)(?<!para\s)(?<!na\s)(?<!da\s)\b(?:Fig\.?|Figure|Figura)\s*([0-9]+(?:\.[0-9]+)?)",
            combined_caption_text,
            re.IGNORECASE,
        )
        fig_mentions = list(dict.fromkeys(raw_fig_mentions))

        roi_raw = thresh[ymin:ymax, xmin:xmax]
        roi_v = cv2.dilate(roi, cv2.getStructuringElement(cv2.MORPH_RECT, (5, 1)))
        mid_start, mid_end = int(cw * 0.38), int(cw * 0.62)
        bar_start, bar_end = int(cw * 0.40), int(cw * 0.60)
        should_split = False
        split_offset = cw // 2

        if mid_end > mid_start + 6 and cw > w * 0.50:
            inner_y0, inner_y1 = int(ch * 0.12), int(ch * 0.88)
            col_sums = np.sum(roi_v[:, bar_start:bar_end] > 0, axis=0) / float(max(1, ch))
            max_col_ratio = float(np.max(col_sums)) if col_sums.size else 0.0
            bar_offset = bar_start + int(np.argmax(col_sums)) if col_sums.size else cw // 2

            touches_top = bool(np.any(roi_v[:20, max(0, bar_offset - 3) : bar_offset + 4] > 0))
            touches_bot = bool(np.any(roi_v[-20:, max(0, bar_offset - 3) : bar_offset + 4] > 0))

            left_band = roi_raw[inner_y0:inner_y1, max(0, bar_offset - 12) : max(1, bar_offset - 4)]
            right_band = roi_raw[inner_y0:inner_y1, min(cw - 1, bar_offset + 4) : min(cw, bar_offset + 12)]
            left_white = (float(np.mean(left_band > 0)) < 0.08) if left_band.size else False
            right_white = (float(np.mean(right_band > 0)) < 0.08) if right_band.size else False
            has_clean_gutter = left_white and right_white

            has_two_side_by_side_caps = (
                len(fig_below) >= 2 and (fig_below[1]["x"] - fig_below[0]["x"]) > cw * 0.20
            )
            if max_col_ratio > 0.90 and touches_top and touches_bot and has_clean_gutter:
                should_split = True
                split_offset = bar_offset
            elif len(fig_mentions) >= 2 or has_two_side_by_side_caps:
                raw_col_density = np.mean(roi_raw[inner_y0:inner_y1, mid_start:mid_end] > 0, axis=0)
                white_runs: list[tuple[int, int, int]] = []
                w_start: int | None = None
                for k, dens in enumerate(raw_col_density):
                    if dens < 0.015:
                        if w_start is None:
                            w_start = k
                    else:
                        if w_start is not None:
                            if k - w_start >= 4:
                                white_runs.append((mid_start + w_start, mid_start + k, k - w_start))
                            w_start = None
                if w_start is not None and len(raw_col_density) - w_start >= 4:
                    white_runs.append(
                        (mid_start + w_start, mid_start + len(raw_col_density), len(raw_col_density) - w_start)
                    )

                cap_target_x: float | None = None
                if len(fig_below) >= 2 and (fig_below[1]["x"] - fig_below[0]["x"]) > cw * 0.20:
                    left_cap_end_rel = (fig_below[0]["x"] + fig_below[0]["w"]) - xmin
                    right_cap_start_rel = fig_below[1]["x"] - xmin
                    cap_target_x = (left_cap_end_rel + right_cap_start_rel) / 2.0

                if white_runs:
                    if cap_target_x is not None:
                        best_run = max(
                            white_runs,
                            key=lambda r: (r[2] - 0.15 * abs(((r[0] + r[1]) / 2.0) - cap_target_x), r[2]),
                        )
                    else:
                        best_run = max(white_runs, key=lambda r: r[2])
                    split_offset = (best_run[0] + best_run[1]) // 2
                    should_split = True
                elif max_col_ratio > 0.85 and has_clean_gutter:
                    split_offset = bar_offset
                    should_split = True
                elif raw_col_density.size and float(np.min(raw_col_density)) < 0.01:
                    split_offset = mid_start + int(np.argmin(raw_col_density))
                    should_split = True

        if should_split:
            x_mid = xmin + split_offset
            if len(fig_below) >= 2 and (fig_below[1]["x"] - fig_below[0]["x"]) > cw * 0.20:
                cap_left = _collect_multiline_caption(fig_below[0], ocr_lines, col_min_x, float(x_mid + 12), h)
                cap_right = _collect_multiline_caption(fig_below[1], ocr_lines, float(x_mid - 12), col_max_x, h)
            else:
                parts = re.split(r"(?=\b(?:Fig\.?|Figure|Figura)\b)", combined_caption_text, flags=re.IGNORECASE)
                parts = [p.strip() for p in parts if p.strip()]
                cap_left = parts[0] if len(parts) >= 1 else combined_caption_text
                cap_right = parts[1] if len(parts) >= 2 else ""

            accepted_px_boxes.append((ymin_e, xmin_e, ymax_e, x_mid))
            accepted_px_boxes.append((ymin_e, x_mid, ymax_e, xmax_e))
            final_figures.append(
                {
                    "box_2d": [
                        round(ymin_e * 1000.0 / h, 1),
                        round(xmin_e * 1000.0 / w, 1),
                        round(ymax_e * 1000.0 / h, 1),
                        round(x_mid * 1000.0 / w, 1),
                    ],
                    "caption_hint": cap_left,
                }
            )
            final_figures.append(
                {
                    "box_2d": [
                        round(ymin_e * 1000.0 / h, 1),
                        round(x_mid * 1000.0 / w, 1),
                        round(ymax_e * 1000.0 / h, 1),
                        round(xmax_e * 1000.0 / w, 1),
                    ],
                    "caption_hint": cap_right,
                }
            )
        else:
            accepted_px_boxes.append((ymin_e, xmin_e, ymax_e, xmax_e))
            final_figures.append(
                {
                    "box_2d": [
                        round(ymin_e * 1000.0 / h, 1),
                        round(xmin_e * 1000.0 / w, 1),
                        round(ymax_e * 1000.0 / h, 1),
                        round(xmax_e * 1000.0 / w, 1),
                    ],
                    "caption_hint": combined_caption_text,
                }
            )

    listing_figs = _detect_listing_blocks(img, ocr_lines, accepted_px_boxes)
    if listing_figs:
        final_figures.extend(listing_figs)
        final_figures.sort(key=lambda f: (f["box_2d"][0], f["box_2d"][1]))

    return final_figures


# =============================================================================
# Digital Page Extraction + Spatial Multi-Line Caption Matching
# =============================================================================
def _rect_iou(a: Any, b: Any) -> float:
    inter = a & b
    if inter.is_empty:
        return 0.0
    inter_area = inter.get_area()
    union_area = a.get_area() + b.get_area() - inter_area
    return inter_area / max(1e-6, union_area)


def _collect_caption_block_lines(
    anchor_cap: dict[str, Any],
    all_lines: list[dict[str, Any]],
    col_min_x: float,
    col_max_x: float,
    img_h: int,
    max_lines: int = 24,
) -> list[dict[str, Any]]:
    """Returns all consecutive lines belonging to a multi-line caption block."""
    sorted_below = sorted(
        [
            ln
            for ln in all_lines
            if ln is not anchor_cap
            and ln["y"] >= anchor_cap["y"] + max(2, int(anchor_cap["h"] * 0.45))
            and (ln["x"] + ln["w"]) >= col_min_x
            and ln["x"] <= col_max_x
        ],
        key=lambda ln: (ln["y"], ln["x"]),
    )
    collected = [anchor_cap]
    prev_bot = anchor_cap["y"] + anchor_cap["h"]
    prev_h = max(8, anchor_cap["h"])
    max_gap = max(14, int(prev_h * 0.95), int(img_h * 0.013))

    for ln in sorted_below:
        if len(collected) >= max_lines:
            break
        gap = ln["y"] - prev_bot
        if gap > max_gap:
            break
        txt = ln.get("text", "").strip()
        if not txt:
            break
        if CAPTION_FIG_RE.search(txt) or CAPTION_TABLE_RE.search(txt) or CAPTION_LISTING_RE.search(txt):
            break
        if ln["h"] > prev_h * 1.28:
            break
        collected.append(ln)
        prev_bot = max(prev_bot, ln["y"] + ln["h"])

    return collected


def _merge_composite_digital_figures(
    dedup_figs: list[dict[str, Any]],
    native_lines: list[dict[str, Any]],
    visible_drawings: list[Any],
    pw: float,
    ph: float,
    img_w: int,
    img_h: int,
) -> list[dict[str, Any]]:
    """
    Fuses fragmented multi-panel sub-figures (`a, b, c...`, colorbars, inset plots) belonging
    to the same figure caption (or forming a tight multi-panel grid without intervening prose)
    and expands plot bounds to capture adjacent panel letters, tick numbers, and axis titles
    while strictly respecting caption and prose boundaries.
    """
    if not dedup_figs:
        return dedup_figs

    inline_figs = [f for f in dedup_figs if f.get("is_inline_icon")]
    main_figs = [f for f in dedup_figs if not f.get("is_inline_icon")]
    if not main_figs:
        return dedup_figs

    inv_w = 1000.0 / max(1.0, float(img_w))
    inv_h = 1000.0 / max(1.0, float(img_h))

    norm_lines: list[dict[str, Any]] = []
    for ln in native_lines:
        txt = ln.get("text", "").strip()
        if not txt:
            continue
        x0 = ln["x"] * inv_w
        y0 = ln["y"] * inv_h
        x1 = (ln["x"] + ln["w"]) * inv_w
        y1 = (ln["y"] + ln["h"]) * inv_h
        norm_lines.append(
            {
                "raw": ln,
                "id": id(ln),
                "text": txt,
                "x0": x0,
                "y0": y0,
                "x1": x1,
                "y1": y1,
                "w": x1 - x0,
                "h": y1 - y0,
            }
        )

    # 1. Build multi-line figure caption blocks and table caption barriers
    cap_blocks: list[dict[str, Any]] = []
    cap_line_ids: set[int] = set()
    table_barriers_y: list[tuple[float, float, float, float]] = []

    for nl in norm_lines:
        txt = nl["text"]
        if nl["id"] in cap_line_ids:
            continue
        if CAPTION_TABLE_RE.search(txt):
            table_barriers_y.append((nl["y0"], nl["y1"], nl["x0"], nl["x1"]))
            continue
        if CAPTION_FIG_RE.search(txt) or CAPTION_LISTING_RE.search(txt):
            is_wide = nl["w"] > 460.0 or (nl["x0"] < 465.0 and nl["x1"] > 535.0)
            if is_wide:
                c_min_x, c_max_x = 0.0, float(img_w)
            elif (nl["x0"] + nl["x1"]) / 2.0 < 500.0:
                c_min_x, c_max_x = 0.0, img_w * 0.52
            else:
                c_min_x, c_max_x = img_w * 0.48, float(img_w)
            blk_raw = _collect_caption_block_lines(nl["raw"], native_lines, c_min_x, c_max_x, img_h)
            blk_ids = {id(r) for r in blk_raw}
            cap_line_ids.update(blk_ids)
            bx0 = min(r["x"] * inv_w for r in blk_raw)
            by0 = min(r["y"] * inv_h for r in blk_raw)
            bx1 = max((r["x"] + r["w"]) * inv_w for r in blk_raw)
            by1 = max((r["y"] + r["h"]) * inv_h for r in blk_raw)
            full_w = (bx1 - bx0) > 460.0 or (bx0 < 465.0 and bx1 > 535.0)
            cap_hint = _collect_multiline_caption(nl["raw"], native_lines, c_min_x, c_max_x, img_h)
            cap_blocks.append(
                {
                    "anchor_id": nl["id"],
                    "y0": by0,
                    "y1": by1,
                    "x0": bx0,
                    "x1": bx1,
                    "is_full_width": full_w,
                    "caption_hint": cap_hint,
                }
            )

    # 2. Classify margin noise vs. real body prose / section headings vs. plot annotations
    heading_re = re.compile(
        r"^(?:(?:Supplementary\s+Note|Nota\s+Suplementar|Chapter|Cap[ií]tulo|Section|Se[cç][aã]o|Appendix|Ap[eê]ndice)\b"
        r"|(?:Abstract|Resumo|Introduction|Introdu[cç][aã]o|Methods|M[eé]todos|Results|Resultados|Discussion|Discuss[aã]o|References|Refer[eê]ncias|Bibliography)\s*$)",
        re.IGNORECASE,
    )
    word_re = re.compile(r"[A-Za-zÀ-ÿ]{2,}")

    def _inside_any_fig(nl: dict[str, Any]) -> bool:
        cx = (nl["x0"] + nl["x1"]) / 2.0
        cy = (nl["y0"] + nl["y1"]) / 2.0
        for mf in main_figs:
            fy0, fx0, fy1, fx1 = mf["box_2d"]
            if (fy0 - 4.0) <= cy <= (fy1 + 4.0) and (fx0 - 4.0) <= cx <= (fx1 + 4.0):
                return True
        return False

    prose_lines: list[dict[str, Any]] = []
    plot_label_lines: list[dict[str, Any]] = []
    for nl in norm_lines:
        if nl["id"] in cap_line_ids:
            continue
        if any(abs(nl["y0"] - ty0) < 2.0 and abs(nl["x0"] - tx0) < 2.0 for ty0, _ty1, tx0, _tx1 in table_barriers_y):
            continue
        is_margin = nl["y1"] <= 50.0 or (nl["y0"] >= 885.0 and len(nl["text"]) <= 10)
        if is_margin:
            continue
        if _inside_any_fig(nl):
            plot_label_lines.append(nl)
            continue
        alpha_words = len(word_re.findall(nl["text"]))
        is_prose = (nl["w"] >= 225.0 and len(nl["text"]) >= 32 and alpha_words >= 4) or bool(
            heading_re.search(nl["text"])
        )
        if is_prose:
            prose_lines.append(nl)
        else:
            plot_label_lines.append(nl)

    def _horiz_overlap(ax0: float, ax1: float, bx0: float, bx1: float) -> float:
        inter = min(ax1, bx1) - max(ax0, bx0)
        if inter <= 0.0:
            return 0.0
        return inter / max(1.0, min(ax1 - ax0, bx1 - bx0))

    def _vert_overlap(ay0: float, ay1: float, by0: float, by1: float) -> float:
        inter = min(ay1, by1) - max(ay0, by0)
        if inter <= 0.0:
            return 0.0
        return inter / max(1.0, min(ay1 - ay0, by1 - by0))

    def _has_barrier_between(y_top: float, y_bot: float, x_left: float, x_right: float, ignore_cb: Any = None) -> bool:
        if y_bot <= y_top + 2.0:
            return False
        for pl in prose_lines:
            cy = (pl["y0"] + pl["y1"]) / 2.0
            if (y_top + 2.0) < cy < (y_bot - 2.0) and _horiz_overlap(x_left, x_right, pl["x0"], pl["x1"]) > 0.15:
                return True
        for cb in cap_blocks:
            if cb is ignore_cb:
                continue
            if (y_top + 2.0) < cb["y0"] < (y_bot - 2.0) and _horiz_overlap(x_left, x_right, cb["x0"], cb["x1"]) > 0.15:
                return True
        for ty0, _ty1, tx0, tx1 in table_barriers_y:
            if (y_top + 2.0) < ty0 < (y_bot - 2.0) and _horiz_overlap(x_left, x_right, tx0, tx1) > 0.15:
                return True
        return False

    # 3. Assign each non-inline figure to its nearest compatible caption block (below preferred)
    fig_to_cb: dict[int, int] = {}
    for idx, fig in enumerate(main_figs):
        fy0, fx0, fy1, fx1 = fig["box_2d"]
        best_cb_idx: int | None = None
        best_dist = 1e9
        for cb_idx, cb in enumerate(cap_blocks):
            if not cb["is_full_width"]:
                cb_cx = (cb["x0"] + cb["x1"]) / 2.0
                if cb_cx < 500.0 and fx1 > 535.0:
                    continue
                if cb_cx >= 500.0 and fx0 < 465.0:
                    continue
            if fy1 <= cb["y0"] + 16.0 and (cb["y0"] - fy1) <= 480.0:
                span_x0 = min(fx0, cb["x0"])
                span_x1 = max(fx1, cb["x1"])
                if not _has_barrier_between(fy1, cb["y0"], span_x0, span_x1, ignore_cb=cb):
                    dist = max(0.0, cb["y0"] - fy1)
                    if dist < best_dist:
                        best_dist = dist
                        best_cb_idx = cb_idx
        if best_cb_idx is not None:
            fig_to_cb[idx] = best_cb_idx

    # 4. Build union-find clusters of sub-figures belonging to the same composite figure
    n_figs = len(main_figs)
    parent = list(range(n_figs))

    def _find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def _union(i: int, j: int) -> None:
        ri, rj = _find(i), _find(j)
        if ri != rj:
            parent[rj] = ri

    by_cb: dict[int, list[int]] = {}
    for f_idx, cb_idx in fig_to_cb.items():
        by_cb.setdefault(cb_idx, []).append(f_idx)

    for cb_idx, f_indices in by_cb.items():
        if len(f_indices) < 2:
            continue
        cb = cap_blocks[cb_idx]
        for a_pos in range(len(f_indices)):
            for b_pos in range(a_pos + 1, len(f_indices)):
                ia, ib = f_indices[a_pos], f_indices[b_pos]
                ay0, ax0, ay1, ax1 = main_figs[ia]["box_2d"]
                by0, bx0, by1, bx1 = main_figs[ib]["box_2d"]
                if not _has_barrier_between(min(ay1, by1), max(ay0, by0), min(ax0, bx0), max(ax1, bx1), ignore_cb=cb):
                    _union(ia, ib)

    for i in range(n_figs):
        for j in range(i + 1, n_figs):
            cbi = fig_to_cb.get(i)
            cbj = fig_to_cb.get(j)
            if cbi is not None and cbj is not None and cbi != cbj:
                continue
            ay0, ax0, ay1, ax1 = main_figs[i]["box_2d"]
            by0, bx0, by1, bx1 = main_figs[j]["box_2d"]
            h_gap = max(0.0, max(ax0, bx0) - min(ax1, bx1))
            v_gap = max(0.0, max(ay0, by0) - min(ay1, by1))
            v_ov = _vert_overlap(ay0, ay1, by0, by1)
            h_ov = _horiz_overlap(ax0, ax1, bx0, bx1)
            close_grid = (
                (h_gap <= 75.0 and v_ov >= 0.35)
                or (v_gap <= 52.0 and h_ov >= 0.35)
                or (h_gap <= 18.0 and v_gap <= 18.0)
            )
            if not close_grid:
                continue
            shared_cb = cap_blocks[cbi] if (cbi is not None and cbi == cbj) else None
            if shared_cb is None and prose_lines:
                a_left, b_right = ax1 <= 505.0, bx0 >= 495.0
                b_left, a_right = bx1 <= 505.0, ax0 >= 495.0
                if (a_left and b_right) or (b_left and a_right):
                    continue
            if not _has_barrier_between(min(ay1, by1), max(ay0, by0), min(ax0, bx0), max(ax1, bx1), ignore_cb=shared_cb):
                _union(i, j)

    groups_map: dict[int, list[int]] = {}
    for idx in range(n_figs):
        groups_map.setdefault(_find(idx), []).append(idx)

    norm_drawings: list[tuple[float, float, float, float]] = []
    for dr in visible_drawings:
        dy0 = dr.y0 * 1000.0 / ph
        dx0 = dr.x0 * 1000.0 / pw
        dy1 = dr.y1 * 1000.0 / ph
        dx1 = dr.x1 * 1000.0 / pw
        if (dx1 - dx0) > 700.0 and (dy1 - dy0) < 3.5:
            continue
        norm_drawings.append((dy0, dx0, dy1, dx1))

    prelim_groups: list[dict[str, Any]] = []
    for member_indices in groups_map.values():
        gy0 = min(main_figs[i]["box_2d"][0] for i in member_indices)
        gx0 = min(main_figs[i]["box_2d"][1] for i in member_indices)
        gy1 = max(main_figs[i]["box_2d"][2] for i in member_indices)
        gx1 = max(main_figs[i]["box_2d"][3] for i in member_indices)
        cb_candidates = [fig_to_cb[i] for i in member_indices if i in fig_to_cb]
        cb_idx = cb_candidates[0] if cb_candidates else None
        prelim_groups.append(
            {
                "members": member_indices,
                "box": [gy0, gx0, gy1, gx1],
                "cb_idx": cb_idx,
            }
        )

    merged_main_figs: list[dict[str, Any]] = []
    for g_idx, grp in enumerate(prelim_groups):
        members = grp["members"]
        gy0, gx0, gy1, gx1 = grp["box"]
        cb_idx = grp["cb_idx"]
        cb = cap_blocks[cb_idx] if cb_idx is not None else None

        is_multi = len(members) > 1
        has_vector = any(main_figs[i].get("extract_mode") != "native_pixmap" for i in members)

        is_col_fig = (gx1 - gx0) <= 485.0 and (cb is None or not cb["is_full_width"])
        if is_col_fig:
            if (gx0 + gx1) / 2.0 < 500.0:
                fence_x0 = max(35.0, min(gx0, cb["x0"] if cb else gx0) - 25.0)
                fence_x1 = min(498.0, max(gx1, cb["x1"] if cb else gx1) + 25.0)
            else:
                fence_x0 = max(502.0, min(gx0, cb["x0"] if cb else gx0) - 25.0)
                fence_x1 = min(965.0, max(gx1, cb["x1"] if cb else gx1) + 25.0)
        else:
            fence_x0 = max(35.0, min(gx0 - 65.0, (cb["x0"] - 16.0) if cb else gx0 - 65.0))
            fence_x1 = min(965.0, max(gx1 + 65.0, (cb["x1"] + 16.0) if cb else gx1 + 65.0))

        upper_limit = max(42.0, gy0 - 48.0)
        lower_limit = min(955.0, (cb["y0"] - 2.5) if (cb and cb["y0"] >= gy1 - 12.0) else (gy1 + 46.0))

        for pl in prose_lines:
            if _horiz_overlap(fence_x0, fence_x1, pl["x0"], pl["x1"]) > 0.12:
                if pl["y1"] <= gy0 + 4.0:
                    upper_limit = max(upper_limit, pl["y1"] + 4.0)
                elif pl["y0"] >= gy1 - 4.0:
                    lower_limit = min(lower_limit, pl["y0"] - 4.0)

        for o_cb in cap_blocks:
            if _horiz_overlap(fence_x0, fence_x1, o_cb["x0"], o_cb["x1"]) > 0.12:
                if o_cb["y1"] <= gy0 + 6.0:
                    upper_limit = max(upper_limit, o_cb["y1"] + 4.0)
                elif o_cb["y0"] >= gy1 - 12.0:
                    lower_limit = min(lower_limit, o_cb["y0"] - 2.5)

        for ty0, ty1, tx0, tx1 in table_barriers_y:
            if _horiz_overlap(fence_x0, fence_x1, tx0, tx1) > 0.12:
                if ty1 <= gy0 + 6.0:
                    upper_limit = max(upper_limit, ty1 + 4.0)
                elif ty0 >= gy1 - 6.0:
                    lower_limit = min(lower_limit, ty0 - 3.5)

        for o_idx, o_grp in enumerate(prelim_groups):
            if o_idx == g_idx:
                continue
            oy0, ox0, oy1, ox1 = o_grp["box"]
            if _horiz_overlap(fence_x0, fence_x1, ox0, ox1) > 0.15:
                if oy1 <= gy0 + 4.0:
                    upper_limit = max(upper_limit, oy1 + 4.0)
                elif oy0 >= gy1 - 4.0:
                    lower_limit = min(lower_limit, oy0 - 4.0)

        ny0, nx0, ny1, nx1 = gy0, gx0, gy1, gx1
        absorbed_extra = False

        if is_multi or has_vector or cb is not None:
            drw_y_min = max(upper_limit, gy0 - 25.0)
            for dy0, dx0, dy1, dx1 in norm_drawings:
                if dy0 >= drw_y_min and dy1 <= lower_limit and dx0 >= fence_x0 and dx1 <= fence_x1:
                    if dy0 < ny0 or dx0 < nx0 or dy1 > ny1 or dx1 > nx1:
                        ny0 = min(ny0, dy0)
                        nx0 = min(nx0, dx0)
                        ny1 = max(ny1, dy1)
                        nx1 = max(nx1, dx1)
                        absorbed_extra = True

            for lbl in plot_label_lines:
                if (
                    lbl["y0"] >= upper_limit
                    and lbl["y1"] <= lower_limit
                    and lbl["x0"] >= fence_x0
                    and lbl["x1"] <= fence_x1
                ):
                    if lbl["y0"] < ny0 or lbl["x0"] < nx0 or lbl["y1"] > ny1 or lbl["x1"] > nx1:
                        ny0 = min(ny0, lbl["y0"])
                        nx0 = min(nx0, lbl["x0"])
                        ny1 = max(ny1, lbl["y1"])
                        nx1 = max(nx1, lbl["x1"])
                        absorbed_extra = True

        if is_multi or absorbed_extra:
            pad = 2.8
            ny0 = round(min(gy0, max(upper_limit, ny0 - pad)), 1)
            nx0 = round(max(12.0, nx0 - pad), 1)
            hard_bot = (cb["y0"] - 2.2) if (cb and cb["y0"] >= gy1 - 12.0) else min(985.0, lower_limit)
            if hard_bot >= ny0 + 15.0:
                ny1 = round(min(hard_bot, ny1 + pad), 1)
            else:
                ny1 = round(min(985.0, ny1 + pad), 1)
            nx1 = round(min(988.0, nx1 + pad), 1)

            clip_r = pymupdf.Rect(
                round(nx0 * pw / 1000.0, 2),
                round(ny0 * ph / 1000.0, 2),
                round(nx1 * pw / 1000.0, 2),
                round(ny1 * ph / 1000.0, 2),
            )
            merged_main_figs.append(
                {
                    "box_2d": [ny0, nx0, ny1, nx1],
                    "pdf_rect": [clip_r.x0, clip_r.y0, clip_r.x1, clip_r.y1],
                    "caption_hint": cb["caption_hint"] if cb else "",
                    "is_inline_icon": False,
                    "extract_mode": "vector_composite",
                    "xref": 0,
                    "smask": 0,
                    "transform": [],
                }
            )
        else:
            single = dict(main_figs[members[0]])
            if cb and not single.get("caption_hint"):
                single["caption_hint"] = cb["caption_hint"]
            merged_main_figs.append(single)

    surviving_inline: list[dict[str, Any]] = []
    for inf in inline_figs:
        iy0, ix0, iy1, ix1 = inf["box_2d"]
        icx = (ix0 + ix1) / 2.0
        icy = (iy0 + iy1) / 2.0
        if any(
            (mf["box_2d"][0] - 6.0) <= icy <= (mf["box_2d"][2] + 6.0)
            and (mf["box_2d"][1] - 6.0) <= icx <= (mf["box_2d"][3] + 6.0)
            for mf in merged_main_figs
        ):
            continue
        surviving_inline.append(inf)

    combined = merged_main_figs + surviving_inline
    combined.sort(key=lambda f: (f["box_2d"][0], f["box_2d"][1]))
    return combined


def _attach_digital_spatial_captions(
    dedup_figs: list[dict[str, Any]],
    native_lines: list[dict[str, Any]],
    img_w: int,
    img_h: int,
) -> None:
    """
    Matches multi-line captions (`Fig. X...`, `Figure X...`, `Figura X...`) spatially
    below (or above) digital figures while respecting 2-column boundaries.
    """
    if not dedup_figs or not native_lines:
        return

    cap_anchors = [
        ln
        for ln in native_lines
        if CAPTION_FIG_RE.search(ln.get("text", "").strip())
        or CAPTION_LISTING_RE.search(ln.get("text", "").strip())
    ]
    if not cap_anchors:
        return

    claimed_ids: set[int] = set()
    for fig in dedup_figs:
        if fig.get("is_inline_icon"):
            continue
        ymin, xmin, ymax, xmax = fig["box_2d"]
        fx0 = (xmin / 1000.0) * img_w
        fx1 = (xmax / 1000.0) * img_w
        fy0 = (ymin / 1000.0) * img_h
        fy1 = (ymax / 1000.0) * img_h
        fw = max(1.0, fx1 - fx0)

        # Keep column isolation when figure sits inside left or right column
        is_col_fig = (xmax - xmin) <= 520
        fig_cx_pm = (xmin + xmax) / 2.0
        col_min_x = 0.0
        col_max_x = float(img_w)
        if is_col_fig:
            if fig_cx_pm < 495:
                col_max_x = img_w * 0.52
            elif fig_cx_pm > 505:
                col_min_x = img_w * 0.48

        x_tol = max(24.0, fw * 0.18)
        search_min_x = max(col_min_x, fx0 - x_tol)
        search_max_x = min(col_max_x, fx1 + x_tol)

        candidates_below = [
            cap
            for cap in cap_anchors
            if id(cap) not in claimed_ids
            and (fy1 - 14.0) <= cap["y"] <= (fy1 + img_h * 0.09)
            and (cap["x"] + cap["w"]) >= search_min_x
            and cap["x"] <= search_max_x
        ]
        candidates_below.sort(key=lambda c: (c["y"], abs(c["x"] - fx0)))

        chosen: dict[str, Any] | None = candidates_below[0] if candidates_below else None
        if chosen is None:
            candidates_above = [
                cap
                for cap in cap_anchors
                if id(cap) not in claimed_ids
                and (fy0 - img_h * 0.07) <= (cap["y"] + cap["h"]) <= (fy0 + 12.0)
                and (cap["x"] + cap["w"]) >= search_min_x
                and cap["x"] <= search_max_x
            ]
            candidates_above.sort(key=lambda c: (fy0 - (c["y"] + c["h"]), abs(c["x"] - fx0)))
            if candidates_above:
                chosen = candidates_above[0]

        if chosen is not None:
            claimed_ids.add(id(chosen))
            fig["caption_hint"] = _collect_multiline_caption(
                chosen, native_lines, search_min_x, search_max_x, img_h
            )


def extract_digital_page_data(
    page: Any,
    img_w: int,
    img_h: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Extracts vector text lines (with sup/sub & math font detection), native embedded bitmaps
    (`smask` + vector overlay `union_rect`), purely vector figures (`cluster_drawings`),
    and spatial multi-line captions.
    """
    rect = page.rect
    pw = max(1.0, float(rect.width))
    ph = max(1.0, float(rect.height))
    sx = img_w / pw
    sy = img_h / ph

    native_lines: list[dict[str, Any]] = []
    text_dict = page.get_text("dict")
    for blk in text_dict.get("blocks", []):
        if blk.get("type") != 0:
            continue
        for ln in blk.get("lines", []):
            spans = [s for s in ln.get("spans", []) if s.get("text", "")]
            if not spans:
                continue

            weighted_sizes = [
                (float(s.get("size", 10.0)), len(s.get("text", "").strip()))
                for s in spans
                if s.get("text", "").strip()
            ]
            if weighted_sizes:
                dom_size = max(weighted_sizes, key=lambda pair: pair[1])[0]
                dom_origins = [
                    float(s["origin"][1])
                    for s in spans
                    if s.get("text", "").strip() and abs(float(s.get("size", 10.0)) - dom_size) <= 1.2
                ]
                dom_base_y = float(np.median(dom_origins)) if dom_origins else float(spans[0]["origin"][1])
            else:
                dom_size = 10.0
                dom_base_y = float(spans[0]["origin"][1])

            parts: list[str] = []
            has_math_font = False
            for s in spans:
                stxt = s.get("text", "")
                font_name = str(s.get("font", ""))
                if MATH_FONT_RE.search(font_name):
                    has_math_font = True
                ssize = float(s.get("size", dom_size))
                sflags = int(s.get("flags", 0))
                sbase = float(s["origin"][1])
                stripped = stxt.strip()

                is_smaller = ssize <= dom_size * 0.84
                is_sup = bool(stripped) and (
                    (bool(sflags & 1) and is_smaller)
                    or (is_smaller and (dom_base_y - sbase) >= dom_size * 0.22)
                )
                is_sub = bool(stripped) and not is_sup and (
                    is_smaller and (sbase - dom_base_y) >= dom_size * 0.16
                )

                if is_sup and len(stripped) <= 12:
                    parts.append(f"^{{{stripped}}}")
                elif is_sub and len(stripped) <= 12:
                    parts.append(f"_{{{stripped}}}")
                else:
                    parts.append(stxt)

            txt = "".join(parts).strip()
            if not txt:
                continue
            x0, y0, x1, y1 = ln["bbox"]
            native_lines.append(
                {
                    "text": txt,
                    "x": int(round(x0 * sx)),
                    "y": int(round(y0 * sy)),
                    "w": int(round(max(1.0, (x1 - x0) * sx))),
                    "h": int(round(max(1.0, (y1 - y0) * sy))),
                    "has_math_font": has_math_font,
                }
            )

    visible_drawings: list[Any] = []
    for d in page.get_drawings():
        c = d.get("color")
        f = d.get("fill")
        if _is_white_color(c) and _is_white_color(f):
            continue
        dr = pymupdf.Rect(d["rect"]) & rect
        if dr.is_empty:
            continue
        if dr.width > pw * 0.90 and dr.height > ph * 0.90:
            continue
        visible_drawings.append(dr)

    smask_map: dict[int, int] = {}
    for img_tuple in page.get_images(full=True):
        if len(img_tuple) >= 2:
            smask_map[int(img_tuple[0])] = int(img_tuple[1])

    raw_imgs = page.get_image_info(xrefs=True)
    raw_candidates: list[dict[str, Any]] = []
    for im in raw_imgs:
        r = pymupdf.Rect(im["bbox"]) & rect
        if r.is_empty or r.width < 12 or r.height < 12:
            continue
        if r.width > pw * 0.92 and r.height > ph * 0.92:
            continue

        xref = int(im.get("xref") or 0)
        smask = smask_map.get(xref, 0)

        probe = pymupdf.Rect(r.x0 - 4.0, r.y0 - 4.0, r.x1 + 4.0, r.y1 + 4.0)
        overlapping_drws = [
            dr
            for dr in visible_drawings
            if dr.intersects(probe) and dr.width < pw * 0.88 and dr.height < ph * 0.88
        ]

        if overlapping_drws:
            union_r = pymupdf.Rect(r)
            for dr in overlapping_drws:
                union_r |= dr
            union_r = pymupdf.Rect(
                max(0.0, union_r.x0 - 1.5),
                max(0.0, union_r.y0 - 1.5),
                min(pw, union_r.x1 + 1.5),
                min(ph, union_r.y1 + 1.5),
            )
            extract_mode = "vector_composite"
            final_rect = union_r
        else:
            extract_mode = "native_pixmap" if xref > 0 else "pdf_clip"
            final_rect = r

        raw_candidates.append(
            {
                "rect": final_rect,
                "box_2d": [
                    round(final_rect.y0 * 1000.0 / ph, 1),
                    round(final_rect.x0 * 1000.0 / pw, 1),
                    round(final_rect.y1 * 1000.0 / ph, 1),
                    round(final_rect.x1 * 1000.0 / pw, 1),
                ],
                "xref": xref,
                "smask": smask,
                "transform": list(im.get("transform", ())) if im.get("transform") else [],
                "extract_mode": extract_mode,
            }
        )

    raw_candidates.sort(key=lambda c: (-c["rect"].get_area(), c["box_2d"][0], c["box_2d"][1]))
    dedup_figs: list[dict[str, Any]] = []
    accepted_rects: list[Any] = []
    page_area_pt = pw * ph
    for cand in raw_candidates:
        b = cand["box_2d"]
        cr = cand["rect"]
        h_pm = b[2] - b[0]
        w_pm = b[3] - b[1]
        is_inline = h_pm <= 42 and w_pm <= 180
        cand_area = max(1e-6, cr.get_area())
        is_dup = False
        for existing, ar in zip(dedup_figs, accepted_rects, strict=True):
            eb = existing["box_2d"]
            if (
                abs(b[0] - eb[0]) < 8
                and abs(b[1] - eb[1]) < 8
                and abs(b[2] - eb[2]) < 8
                and abs(b[3] - eb[3]) < 8
            ):
                is_dup = True
                break
            ar_area = ar.get_area()
            if ar_area < page_area_pt * 0.50 and not (is_inline and ar_area > cand_area * 8.0):
                inter_area = (cr & ar).get_area()
                if (inter_area / cand_area) >= 0.90:
                    is_dup = True
                    break
        if not is_dup:
            dedup_figs.append(
                {
                    "box_2d": b,
                    "pdf_rect": [round(cr.x0, 2), round(cr.y0, 2), round(cr.x1, 2), round(cr.y1, 2)],
                    "caption_hint": "",
                    "is_inline_icon": is_inline,
                    "extract_mode": cand["extract_mode"],
                    "xref": cand["xref"],
                    "smask": cand["smask"],
                    "transform": cand["transform"],
                }
            )
            accepted_rects.append(cr)

    try:
        clusters = page.cluster_drawings()
    except Exception:
        clusters = []

    for cl in clusters:
        cr = pymupdf.Rect(cl) & rect
        if cr.is_empty or cr.width < 45.0 or cr.height < 35.0:
            continue
        if cr.width > pw * 0.90 and cr.height > ph * 0.90:
            continue
        if any(_rect_iou(cr, ar) > 0.15 or cr.intersects(ar) for ar in accepted_rects):
            continue

        cl_drws = [dr for dr in visible_drawings if dr.intersects(cr)]
        if not cl_drws:
            continue
        inside_txt_lines = [
            ln
            for ln in native_lines
            if cr.x0 <= (ln["x"] / sx + (ln["w"] / sx) / 2.0) <= cr.x1
            and cr.y0 <= (ln["y"] / sy + (ln["h"] / sy) / 2.0) <= cr.y1
        ]
        if len(cl_drws) <= 4 and len(inside_txt_lines) >= 3:
            continue

        padded = pymupdf.Rect(
            max(0.0, cr.x0 - 2.0),
            max(0.0, cr.y0 - 2.0),
            min(pw, cr.x1 + 2.0),
            min(ph, cr.y1 + 2.0),
        )
        b = [
            round(padded.y0 * 1000.0 / ph, 1),
            round(padded.x0 * 1000.0 / pw, 1),
            round(padded.y1 * 1000.0 / ph, 1),
            round(padded.x1 * 1000.0 / pw, 1),
        ]
        dedup_figs.append(
            {
                "box_2d": b,
                "pdf_rect": [round(padded.x0, 2), round(padded.y0, 2), round(padded.x1, 2), round(padded.y1, 2)],
                "caption_hint": "",
                "is_inline_icon": False,
                "extract_mode": "vector_cluster",
                "xref": 0,
                "smask": 0,
                "transform": [],
            }
        )
        accepted_rects.append(padded)

    dedup_figs = _merge_composite_digital_figures(
        dedup_figs=dedup_figs,
        native_lines=native_lines,
        visible_drawings=visible_drawings,
        pw=pw,
        ph=ph,
        img_w=img_w,
        img_h=img_h,
    )
    dedup_figs.sort(key=lambda f: (f["box_2d"][0], f["box_2d"][1]))
    _attach_digital_spatial_captions(dedup_figs, native_lines, img_w, img_h)
    return native_lines, dedup_figs


def extract_digital_figures_high_fidelity(
    doc: Any,
    page: Any,
    detected_figs: list[dict[str, Any]],
    output_dir: Path,
    crop_dpi: int = 300,
) -> list[dict[str, Any]]:
    """Extracts digital figures preserving native Pixmap+smask+eff_dpi or 300 DPI vector clip."""
    output_dir.mkdir(parents=True, exist_ok=True)
    saved: list[dict[str, Any]] = []

    for fig in detected_figs:
        fig_id = fig["id"]
        filename = f"{fig_id}.png"
        out_path = output_dir / filename

        pdf_rect_coords = fig.get("pdf_rect")
        if pdf_rect_coords and len(pdf_rect_coords) == 4:
            clip_rect = pymupdf.Rect(*pdf_rect_coords)
        else:
            pw = max(1.0, float(page.rect.width))
            ph = max(1.0, float(page.rect.height))
            ymin, xmin, ymax, xmax = fig["box_2d"]
            clip_rect = pymupdf.Rect(
                (xmin / 1000.0) * pw,
                (ymin / 1000.0) * ph,
                (xmax / 1000.0) * pw,
                (ymax / 1000.0) * ph,
            )

        mode = fig.get("extract_mode", "pdf_clip")
        xref = int(fig.get("xref") or 0)
        smask = int(fig.get("smask") or 0)
        transform = fig.get("transform") or []

        used_native = False
        w_px, h_px = 0, 0
        eff_dpi = float(crop_dpi)

        if mode == "native_pixmap" and xref > 0:
            try:
                is_axis_aligned = True
                if len(transform) >= 4:
                    is_axis_aligned = abs(float(transform[1])) < 1e-2 and abs(float(transform[2])) < 1e-2

                if is_axis_aligned:
                    pix = pymupdf.Pixmap(doc, xref)
                    nat_ar = pix.width / max(1.0, float(pix.height))
                    rect_ar = clip_rect.width / max(1.0, float(clip_rect.height))
                    ar_diff = abs(nat_ar - rect_ar) / max(0.1, rect_ar)

                    if ar_diff <= 0.18:
                        if pix.n - pix.alpha >= 4:
                            pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
                        if smask > 0:
                            mask_pix = pymupdf.Pixmap(doc, smask)
                            if mask_pix.width == pix.width and mask_pix.height == pix.height:
                                if pix.alpha:
                                    pix = pymupdf.Pixmap(pix, 0)
                                pix = pymupdf.Pixmap(pix, mask_pix)
                            else:
                                pix = None
                        if pix is not None:
                            eff_dpi = pix.width / max(1e-3, clip_rect.width / 72.0)
                            w_px, h_px = save_pixmap_png_with_dpi(pix, out_path, eff_dpi)
                            used_native = True
            except Exception:
                used_native = False

        if not used_native:
            pix = page.get_pixmap(clip=clip_rect, dpi=crop_dpi, alpha=False)
            eff_dpi = pix.width / max(1e-3, clip_rect.width / 72.0)
            w_px, h_px = save_pixmap_png_with_dpi(pix, out_path, eff_dpi)
            mode = "pdf_clip_fallback" if mode == "native_pixmap" else mode

        saved.append(
            {
                "id": fig_id,
                "path": str(out_path),
                "relative_path": f"assets/{filename}",
                "normalized_box": fig["box_2d"],
                "width": w_px,
                "height": h_px,
                "dpi": round(eff_dpi, 1),
                "method": mode,
                "caption_hint": fig.get("caption_hint", ""),
            }
        )

    return saved


# =============================================================================
# Math, Column Sorting & Draft Skeleton Builders
# =============================================================================
def detect_math_presence(ocr_lines: list[dict[str, Any]]) -> bool:
    eq_num_re = re.compile(r"\((?!1[89]\d\d\)|20\d\d\))\d{1,3}(?:\.\d{1,3})?[a-z]?\)")
    for ln in ocr_lines:
        if ln.get("has_math_font"):
            return True
        txt = ln.get("text", "").strip()
        if "=" in txt:
            return True
        if UNICODE_MATH_RE.search(txt):
            return True
        if "^{" in txt or "_{" in txt:
            return True
        if eq_num_re.search(txt):
            return True
    return False


def analyze_page_layout_and_sort_lines(
    ocr_lines: list[dict[str, Any]],
    detected_figs: list[dict[str, Any]],
    img_w: int,
    img_h: int,
) -> dict[str, Any]:
    is_landscape = img_w > img_h * 1.05
    for fig in detected_figs:
        ymin, xmin, ymax, xmax = fig["box_2d"]
        fig_w_permil = xmax - xmin
        fig["width_ratio"] = round(fig_w_permil / 1000.0, 3)
        fig["layout_span"] = "full-width" if (is_landscape or fig_w_permil > 520) else "column"

    valid_lines: list[dict[str, Any]] = []
    for ln in ocr_lines:
        cx = (ln["x"] + ln["w"] / 2.0) * 1000.0 / max(1, img_w)
        cy = (ln["y"] + ln["h"] / 2.0) * 1000.0 / max(1, img_h)
        inside_fig = False
        for fig in detected_figs:
            if fig.get("is_inline_icon"):
                continue
            ymin, xmin, ymax, xmax = fig["box_2d"]
            if (ymin - 5) <= cy <= (ymax + 5) and (xmin - 5) <= cx <= (xmax + 5):
                inside_fig = True
                break
        if not inside_fig:
            ln_copy = dict(ln)
            ln_copy["xmin_pm"] = ln["x"] * 1000.0 / max(1, img_w)
            ln_copy["xmax_pm"] = (ln["x"] + ln["w"]) * 1000.0 / max(1, img_w)
            ln_copy["ymin_pm"] = ln["y"] * 1000.0 / max(1, img_h)
            ln_copy["ymax_pm"] = (ln["y"] + ln["h"]) * 1000.0 / max(1, img_h)
            valid_lines.append(ln_copy)

    if is_landscape:
        valid_lines.sort(key=lambda ln: (ln["y"], ln["x"]))
        return {
            "page_columns": 1,
            "is_two_column": False,
            "ordered_lines": [ln["text"] for ln in valid_lines],
            "sections": {"single": valid_lines},
        }

    left_col_lines: list[dict[str, Any]] = []
    right_col_lines: list[dict[str, Any]] = []
    spanning_lines: list[dict[str, Any]] = []

    for ln in valid_lines:
        xmin_pm = ln["xmin_pm"]
        xmax_pm = ln["xmax_pm"]
        if xmax_pm <= 510 and xmin_pm < 490:
            left_col_lines.append(ln)
        elif xmin_pm >= 490 and xmax_pm > 510:
            right_col_lines.append(ln)
        else:
            spanning_lines.append(ln)

    total_valid = len(valid_lines)
    col_lines_count = len(left_col_lines) + len(right_col_lines)
    is_two_column = (
        total_valid >= 12
        and len(left_col_lines) >= 5
        and len(right_col_lines) >= 5
        and (col_lines_count / float(max(1, total_valid))) >= 0.45
    )

    if not is_two_column:
        valid_lines.sort(key=lambda ln: (ln["y"], ln["x"]))
        return {
            "page_columns": 1,
            "is_two_column": False,
            "ordered_lines": [ln["text"] for ln in valid_lines],
            "sections": {"single": valid_lines},
        }

    col_top_y = min([ln["ymin_pm"] for ln in left_col_lines + right_col_lines], default=0.0)
    top_spanning = [ln for ln in spanning_lines if ln["ymin_pm"] <= col_top_y + 30]
    bottom_spanning = [ln for ln in spanning_lines if ln["ymin_pm"] > col_top_y + 30]

    top_spanning.sort(key=lambda ln: (ln["y"], ln["x"]))
    left_col_lines.sort(key=lambda ln: (ln["y"], ln["x"]))
    right_col_lines.sort(key=lambda ln: (ln["y"], ln["x"]))
    bottom_spanning.sort(key=lambda ln: (ln["y"], ln["x"]))

    ordered_text: list[str] = []
    if top_spanning:
        ordered_text.append("[LAYOUT: HEADER / LARGURA TOTAL]")
        ordered_text.extend(ln["text"] for ln in top_spanning)
    if left_col_lines:
        ordered_text.append("[LAYOUT: COLUNA ESQUERDA]")
        ordered_text.extend(ln["text"] for ln in left_col_lines)
    if right_col_lines:
        ordered_text.append("[LAYOUT: COLUNA DIREITA]")
        ordered_text.extend(ln["text"] for ln in right_col_lines)
    if bottom_spanning:
        ordered_text.append("[LAYOUT: RODAPÉ / LARGURA TOTAL]")
        ordered_text.extend(ln["text"] for ln in bottom_spanning)

    return {
        "page_columns": 2,
        "is_two_column": True,
        "ordered_lines": ordered_text,
        "sections": {
            "top_spanning": top_spanning,
            "left_col": left_col_lines,
            "right_col": right_col_lines,
            "bottom_spanning": bottom_spanning,
            "col_top_y": col_top_y,
        },
    }


def _format_figure_markdown(fig: dict[str, Any], is_two_column: bool) -> str:
    cap_hint = fig.get("caption_hint") or f"Figura {fig['id']}"
    if fig.get("is_inline_icon"):
        return (
            f'<!-- ÍCONE/BOTÃO INLINE (y={fig["box_2d"][0]}): '
            f'<img class="inline-btn" src="assets/{fig["id"]}.png" alt="{cap_hint}" /> -->'
        )
    if is_two_column:
        span_attr = "{.full-width}" if fig.get("layout_span") == "full-width" else "{.col-fig}"
    else:
        span_attr = "{.full-width}" if fig.get("layout_span") == "full-width" else ""
    if fig.get("caption_hint"):
        return f"![{cap_hint}](assets/{fig['id']}.png){span_attr}\n*{cap_hint}*"
    return f"![{cap_hint}](assets/{fig['id']}.png){span_attr}"


def _build_interleaved_page_draft(
    layout_info: dict[str, Any],
    detected_figs: list[dict[str, Any]],
    fallback_text: str,
) -> str:
    sections = layout_info.get("sections", {})
    is_two_col = bool(layout_info.get("is_two_column"))

    def _merge_lines_and_figs(lines: list[dict[str, Any]], figs: list[dict[str, Any]]) -> str:
        items: list[tuple[float, int, str]] = []
        for ln in lines:
            items.append((float(ln.get("ymin_pm", 0.0)), 0, ln["text"]))
        for fig in figs:
            items.append((float(fig["box_2d"][0]), 1, "\n" + _format_figure_markdown(fig, is_two_col) + "\n"))
        items.sort(key=lambda it: (it[0], it[1]))
        return "\n".join(it[2] for it in items).strip()

    if not is_two_col:
        single_lines = sections.get("single", [])
        if not single_lines and not detected_figs:
            return fallback_text
        return _merge_lines_and_figs(single_lines, detected_figs) or fallback_text

    col_top_y = float(sections.get("col_top_y", 0.0))
    top_figs: list[dict[str, Any]] = []
    left_figs: list[dict[str, Any]] = []
    right_figs: list[dict[str, Any]] = []
    bottom_figs: list[dict[str, Any]] = []

    for fig in detected_figs:
        ymin, xmin, _ymax, xmax = fig["box_2d"]
        if fig.get("layout_span") == "full-width":
            if ymin <= col_top_y + 30:
                top_figs.append(fig)
            else:
                bottom_figs.append(fig)
        else:
            cx = (xmin + xmax) / 2.0
            if cx <= 500.0:
                left_figs.append(fig)
            else:
                right_figs.append(fig)

    blocks: list[str] = []
    top_lines = sections.get("top_spanning", [])
    if top_lines or top_figs:
        blocks.append("[LAYOUT: HEADER / LARGURA TOTAL]\n" + _merge_lines_and_figs(top_lines, top_figs))
    left_lines = sections.get("left_col", [])
    if left_lines or left_figs:
        blocks.append("[LAYOUT: COLUNA ESQUERDA]\n" + _merge_lines_and_figs(left_lines, left_figs))
    right_lines = sections.get("right_col", [])
    if right_lines or right_figs:
        blocks.append("[LAYOUT: COLUNA DIREITA]\n" + _merge_lines_and_figs(right_lines, right_figs))
    bottom_lines = sections.get("bottom_spanning", [])
    if bottom_lines or bottom_figs:
        blocks.append("[LAYOUT: RODAPÉ / LARGURA TOTAL]\n" + _merge_lines_and_figs(bottom_lines, bottom_figs))

    return "\n\n".join(blocks).strip() or fallback_text


def _pixmap_to_thumbnail_bgr(pix: Any, max_w: int = 880, max_h: int = 1150) -> np.ndarray:
    arr = np.frombuffer(pix.samples, dtype=np.uint8)
    if pix.n == 1:
        gray = arr.reshape(pix.height, pix.width)
        bgr = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
    elif pix.n == 3:
        rgb = arr.reshape(pix.height, pix.width, 3)
        bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    else:
        pix_rgb = pymupdf.Pixmap(pymupdf.csRGB, pix)
        rgb = np.frombuffer(pix_rgb.samples, dtype=np.uint8).reshape(pix_rgb.height, pix_rgb.width, 3)
        bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)

    ih, iw = bgr.shape[:2]
    scale = min(max_w / float(max(1, iw)), max_h / float(max(1, ih)), 1.0)
    if scale < 1.0:
        nw, nh = max(1, int(iw * scale)), max(1, int(ih * scale))
        bgr = cv2.resize(bgr, (nw, nh), interpolation=cv2.INTER_AREA)
    return bgr


def generate_contact_sheets(
    preview_items: list[tuple[int, str | np.ndarray]],
    out_temp: Path,
    grid_cols: int = 2,
    grid_rows: int = 2,
) -> list[str]:
    per_sheet = grid_cols * grid_rows
    sheet_paths: list[str] = []
    if not preview_items:
        return sheet_paths

    # Adjust cell geometry automatically when rendering landscape slide contact sheets
    first_src = preview_items[0][1]
    if isinstance(first_src, np.ndarray) and first_src.shape[1] > first_src.shape[0] * 1.05:
        cell_w, cell_h = 1150, 760
    else:
        cell_w, cell_h = 900, 1200

    for i in range(0, len(preview_items), per_sheet):
        chunk = preview_items[i : i + per_sheet]
        sheet_idx = (i // per_sheet) + 1
        canvas = np.full((cell_h * grid_rows, cell_w * grid_cols, 3), 245, dtype=np.uint8)

        for j, (pnum, source) in enumerate(chunk):
            r = j // grid_cols
            c = j % grid_cols
            x0, y0 = c * cell_w, r * cell_h

            if isinstance(source, np.ndarray):
                im = source
            else:
                img_bytes = np.fromfile(str(source), dtype=np.uint8)
                im = cv2.imdecode(img_bytes, cv2.IMREAD_COLOR)
            if im is None:
                continue

            ih, iw = im.shape[:2]
            scale = min((cell_w - 20) / float(iw), (cell_h - 50) / float(ih))
            nw, nh = max(1, int(iw * scale)), max(1, int(ih * scale))
            resized = cv2.resize(im, (nw, nh), interpolation=cv2.INTER_AREA) if (nw != iw or nh != ih) else im

            cv2.rectangle(canvas, (x0, y0), (x0 + cell_w - 1, y0 + 36), (40, 40, 40), -1)
            cv2.putText(
                canvas,
                f"PAGINA {pnum}",
                (x0 + 16, y0 + 26),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.75,
                (255, 255, 255),
                2,
                cv2.LINE_AA,
            )

            px = x0 + (cell_w - nw) // 2
            py = y0 + 42 + (cell_h - 46 - nh) // 2
            canvas[py : py + nh, px : px + nw] = resized
            cv2.rectangle(canvas, (x0, y0), (x0 + cell_w - 1, y0 + cell_h - 1), (180, 180, 180), 2)

        sheet_file = (out_temp / f"contact_sheet_{sheet_idx:02d}.jpg").resolve()
        ok, buf = cv2.imencode(".jpg", canvas, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
        if ok:
            buf.tofile(str(sheet_file))
            sheet_paths.append(str(sheet_file))

    return sheet_paths


# =============================================================================
# Motor Camaleão — Instant `<0.15s` X-Ray (`inspect_pdf`) & `layout_profile`
# =============================================================================
def _clean_toc_title(raw_title: str) -> str:
    return re.sub(r"\s+", " ", (raw_title or "").replace("\x00", "")).strip()


def _classify_paper_format(width_mm: float, height_mm: float) -> tuple[str, str]:
    orientation = "landscape" if width_mm > height_mm * 1.05 else "portrait"
    ar = width_mm / max(1.0, height_mm)
    if orientation == "landscape":
        if 1.64 <= ar <= 1.88:
            return "Slides-16:9", orientation
        if 1.24 <= ar < 1.64:
            return "Slides-4:3", orientation
        if abs(width_mm - 297.0) <= 6 and abs(height_mm - 210.0) <= 6:
            return "A4-Landscape", orientation
        return "Custom-Landscape", orientation

    if abs(width_mm - 210.0) <= 5.5 and abs(height_mm - 297.0) <= 6.5:
        return "A4", orientation
    if abs(width_mm - 215.9) <= 5.5 and abs(height_mm - 279.4) <= 6.5:
        return "Letter", orientation
    if 135.0 <= width_mm <= 185.0 and 200.0 <= height_mm <= 258.0:
        return "Book-Trade", orientation
    return "Custom", orientation


def _compute_camaleao_geometry(
    layout_mode: str,
    width_mm: float,
    height_mm: float,
    paper_format: str,
    orientation: str,
) -> dict[str, Any]:
    """Derives proportional CSS page margins and dynamic figure width thresholds."""
    if layout_mode == "slides":
        m_top, m_right, m_bot, m_left = 10.0, 13.0, 10.0, 13.0
        col_gap = 6.0
    elif layout_mode == "ieee-2col":
        m_top, m_right, m_bot, m_left = 18.0, 17.3, 24.0, 17.3
        col_gap = 4.23
    elif layout_mode in ("paper-2col", "datasheet"):
        m_side = round(max(13.0, min(19.0, width_mm * 0.082)), 1)
        m_top = round(max(14.0, min(20.0, height_mm * 0.068)), 1)
        m_bot = round(max(17.0, min(23.0, height_mm * 0.080)), 1)
        m_left = m_right = m_side
        col_gap = 6.0 if layout_mode == "paper-2col" else 5.0
    elif paper_format == "Book-Trade" or width_mm < 190.0:
        m_side = round(max(13.0, width_mm * 0.095), 1)
        m_top = round(max(15.0, height_mm * 0.070), 1)
        m_bot = round(max(18.0, height_mm * 0.082), 1)
        m_left = m_right = m_side
        col_gap = 5.5
    elif layout_mode in ("manual", "report"):
        m_top, m_right, m_bot, m_left = 18.0, 18.0, 21.0, 18.0
        col_gap = 6.0
    else:
        m_side = round(max(18.0, min(22.0, width_mm * 0.102)), 1)
        m_top = round(max(18.0, min(22.0, height_mm * 0.074)), 1)
        m_bot = round(max(21.0, min(25.0, height_mm * 0.084)), 1)
        m_left = m_right = m_side
        col_gap = 6.5

    content_w = round(max(60.0, width_mm - m_left - m_right), 1)
    max_fig_w = round(content_w * 0.98, 1)
    col_fig_thresh = round((content_w - col_gap) / 2.0 + 4.5, 1)

    return {
        "page_width_mm": round(width_mm, 1),
        "page_height_mm": round(height_mm, 1),
        "paper_format": paper_format,
        "orientation": orientation,
        "margins_mm": {
            "top": m_top,
            "right": m_right,
            "bottom": m_bot,
            "left": m_left,
        },
        "content_width_mm": content_w,
        "column_gap_mm": col_gap,
        "max_fig_width_mm": max_fig_w,
        "col_fig_threshold_mm": col_fig_thresh,
    }


def inspect_pdf(
    pdf_path: str | Path,
    workspace_dir: str | Path | None = None,
    output_dir: str | Path | None = None,
) -> dict[str, Any]:
    """
    Fast `<0.15s` zero-token Camaleão X-Ray of any PDF:
    samples strategic pages to determine document nature/genre, physical geometry,
    digital vs. scanned mode, column layout, typography, math/table/color presence,
    native TOC chapters, and existing `checkpoint.json` batch status.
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

    with pymupdf.open(pdf_file) as doc:
        total_pages = len(doc)
        if total_pages == 0:
            raise ValueError(f"PDF has 0 pages: {pdf_file}")

        raw_samples = [0, 1, 2, total_pages // 4, total_pages // 2, (3 * total_pages) // 4, total_pages - 1]
        sample_indices = sorted({idx for idx in raw_samples if 0 <= idx < total_pages})[:7]

        widths_mm: list[float] = []
        heights_mm: list[float] = []
        digital_count = 0
        two_col_count = 0
        color_pages_count = 0
        math_pages_count = 0
        table_cues_count = 0
        figure_cues_count = 0
        word_counts: list[int] = []
        serif_chars = 0
        sans_chars = 0
        body_sizes: list[float] = []
        sampled_texts: list[str] = []

        for idx in sample_indices:
            page = doc[idx]
            pw_pt = float(page.rect.width)
            ph_pt = float(page.rect.height)
            widths_mm.append(pw_pt * 25.4 / 72.0)
            heights_mm.append(ph_pt * 25.4 / 72.0)

            native_txt = page.get_text("text").strip()
            is_dig = _classify_page_digital_vs_scanned(page, native_txt)
            if is_dig:
                digital_count += 1
                sampled_texts.append(native_txt)
                words = native_txt.split()
                word_counts.append(len(words))

                # Fast vector line extraction for column, font, math, and caption cues
                virt_w = max(1, int(round(pw_pt * 150.0 / 72.0)))
                virt_h = max(1, int(round(ph_pt * 150.0 / 72.0)))
                sx = virt_w / max(1.0, pw_pt)
                sy = virt_h / max(1.0, ph_pt)
                lines_min: list[dict[str, Any]] = []
                tdict = page.get_text("dict")
                for blk in tdict.get("blocks", []):
                    if blk.get("type") != 0:
                        continue
                    for ln in blk.get("lines", []):
                        spans = ln.get("spans", [])
                        if not spans:
                            continue
                        ltxt = "".join(s.get("text", "") for s in spans).strip()
                        if not ltxt:
                            continue
                        has_mf = False
                        for sp in spans:
                            st = sp.get("text", "").strip()
                            if not st:
                                continue
                            fn = str(sp.get("font", ""))
                            fl = int(sp.get("flags", 0))
                            sz = float(sp.get("size", 10.0))
                            n_ch = len(st)
                            if MATH_FONT_RE.search(fn):
                                has_mf = True
                            if SANS_FONT_RE.search(fn):
                                sans_chars += n_ch
                            elif SERIF_FONT_RE.search(fn) or bool(fl & 4):
                                serif_chars += n_ch
                            if 7.5 <= sz <= 14.0:
                                body_sizes.extend([sz] * min(8, max(1, n_ch // 10)))
                        x0, y0, x1, y1 = ln["bbox"]
                        lines_min.append(
                            {
                                "text": ltxt,
                                "x": int(round(x0 * sx)),
                                "y": int(round(y0 * sy)),
                                "w": max(1, int(round((x1 - x0) * sx))),
                                "h": max(1, int(round((y1 - y0) * sy))),
                                "has_math_font": has_mf,
                            }
                        )
                if detect_math_presence(lines_min):
                    math_pages_count += 1
                lay = analyze_page_layout_and_sort_lines(lines_min, [], virt_w, virt_h)
                if lay["is_two_column"]:
                    two_col_count += 1
                if any(CAPTION_TABLE_RE.search(ln["text"]) for ln in lines_min):
                    table_cues_count += 1
                if len(page.get_image_info()) > 0 or any(CAPTION_FIG_RE.search(ln["text"]) for ln in lines_min):
                    figure_cues_count += 1
            else:
                # Scanned page: fast 60 DPI grayscale check for 2-column gutter
                try:
                    pix_g = page.get_pixmap(dpi=60, colorspace=pymupdf.csGRAY, alpha=False)
                    arr_g = np.frombuffer(pix_g.samples, dtype=np.uint8).reshape(pix_g.height, pix_g.width)
                    if _detect_vertical_gutter_x(arr_g) is not None:
                        two_col_count += 1
                except Exception:
                    pass
                figure_cues_count += 1

            if _detect_page_true_color(page):
                color_pages_count += 1

        # TOC inspection
        raw_toc = doc.get_toc() or []
        toc_chapters: list[dict[str, Any]] = []
        if raw_toc:
            min_lvl = min(int(it[0]) for it in raw_toc)
            seen_p: set[int] = set()
            for it in raw_toc:
                lvl = int(it[0])
                title = _clean_toc_title(str(it[1]))
                pnum = max(1, min(total_pages, int(it[2])))
                if lvl == min_lvl and title and pnum not in seen_p:
                    toc_chapters.append({"title": title, "start_page": pnum})
                    seen_p.add(pnum)
            toc_chapters.sort(key=lambda c: c["start_page"])
            for i_c, ch in enumerate(toc_chapters):
                end_p = (toc_chapters[i_c + 1]["start_page"] - 1) if (i_c + 1 < len(toc_chapters)) else total_pages
                ch["end_page"] = max(ch["start_page"], end_p)

        first_pages_text = "\n".join(sampled_texts[:3])
        first_lower = first_pages_text.lower()

    n_samp = max(1, len(sample_indices))
    med_w_mm = float(np.median(widths_mm))
    med_h_mm = float(np.median(heights_mm))
    paper_format, orientation = _classify_paper_format(med_w_mm, med_h_mm)

    if digital_count == n_samp:
        doc_mode = "digital"
    elif digital_count == 0:
        doc_mode = "scanned"
    else:
        doc_mode = "hybrid"

    two_col_ratio = round(two_col_count / float(n_samp), 2)
    has_color = color_pages_count > 0
    has_math = math_pages_count > 0 or (doc_mode == "scanned" and paper_format == "Book-Trade")
    avg_words = round(float(np.mean(word_counts)), 1) if word_counts else 0.0
    dominant_typo = "sans" if (sans_chars > serif_chars * 1.15) else "serif"
    med_font_pt = round(float(np.median(body_sizes)), 1) if body_sizes else 10.5

    # Semantic cues for genre classification
    has_ieee_cues = bool(
        re.search(r"\b(index\s+terms|termos\s+de\s+indexa[çc][ãa]o|ieee)\b", first_lower)
        or re.search(r"(?:^|\n)\s*I\.\s+(?:INTRODUCTION|INTRODU[ÇC][ÃA]O)\b", first_pages_text, re.I)
    )
    has_abstract = bool(
        re.search(r"\b(abstract|resumo|keywords|palavras-chave|arxiv|doi\s*:)\b", first_lower)
    )
    has_datasheet_cues = bool(
        re.search(
            r"\b(datasheet|data\s+sheet|absolute\s+maximum\s+ratings|electrical\s+characteristics|"
            r"pin\s+configuration|ordering\s+information|technical\s+specifications)\b",
            first_lower,
        )
    )
    has_manual_cues = bool(
        re.search(
            r"\b(operator'?s?\s+guide|operator\s+manual|user'?s?\s+guide|user\s+manual|"
            r"instrument\s+and\s+software\s+user\s+guide|guia\s+do\s+operador|manual\s+do\s+usu[áa]rio|"
            r"quick\s+start|installation\s+guide|safety\s+information)\b",
            first_lower,
        )
    )
    has_report_exam_cues = bool(
        re.search(
            r"\b(homework|lista\s+de\s+exerc[íi]cios|exerc[íi]cio\s+consiste|quest[ãa]o\s+\d+|"
            r"problem\s+set|exam\b|prova\b|passo\s+1\s*:|step\s+1\s*:|relat[óo]rio\s+t[ée]cnico|"
            r"technical\s+report|lab\s+report|roteiro\s+experimental)\b",
            first_lower,
        )
    )
    has_chapter_cues = bool(
        re.search(r"(?:^|\n)\s*(?:chapter|cap[íi]tulo)\s+\d+\b", first_pages_text, re.I)
    )

    # Camada A — Genre decision tree
    if orientation == "landscape" and (paper_format.startswith("Slides") or (0 < avg_words <= 240)):
        detected_mode = "slides"
    elif has_datasheet_cues and total_pages <= 120:
        detected_mode = "datasheet"
    elif two_col_ratio >= 0.34:
        if has_ieee_cues or (paper_format == "Letter" and dominant_typo == "serif" and total_pages <= 20):
            detected_mode = "ieee-2col"
        else:
            detected_mode = "paper-2col"
    elif has_manual_cues and total_pages <= 250:
        detected_mode = "manual"
    elif has_report_exam_cues and total_pages <= 80:
        detected_mode = "report"
    elif has_abstract and total_pages <= 65:
        detected_mode = "paper-1col"
    elif (
        total_pages > 40
        or paper_format == "Book-Trade"
        or len(toc_chapters) >= 4
        or has_chapter_cues
        or has_math
    ):
        detected_mode = "book"
    elif not has_math and table_cues_count == 0 and figure_cues_count == 0:
        detected_mode = "prose"
    else:
        detected_mode = "book"

    geom = _compute_camaleao_geometry(detected_mode, med_w_mm, med_h_mm, paper_format, orientation)
    label_pt, label_en = GENRE_LABELS.get(detected_mode, ("Livro Técnico", "Technical Book"))

    layout_profile = {
        "detected_layout_mode": detected_mode,
        "genre_label_pt": label_pt,
        "genre_label_en": label_en,
        "document_mode": doc_mode,
        "two_column_ratio": two_col_ratio,
        "dominant_typography": dominant_typo,
        "base_font_pt": med_font_pt,
        "avg_words_per_page": avg_words,
        "has_color": has_color,
        "recommended_color_mode": "preserve" if has_color else "grayscale",
        "has_math": has_math,
        "has_tables": table_cues_count > 0,
        "mirror_geometry": True,
        **geom,
    }

    ckpt_file = resolved_out / "checkpoint.json"
    ckpt_data = read_json_safe(ckpt_file, default=None) if ckpt_file.is_file() else None
    ckpt_summary = None
    if isinstance(ckpt_data, dict) and ckpt_data.get("batches"):
        ckpt_summary = {
            "checkpoint_file": str(ckpt_file),
            "total_batches": ckpt_data.get("total_batches", len(ckpt_data["batches"])),
            "done_batches": ckpt_data.get("done_batches", 0),
            "pending_batches": ckpt_data.get("pending_batches", 0),
            "batches": [
                {
                    "batch_id": b.get("batch_id"),
                    "title": b.get("title"),
                    "pages": b.get("pages"),
                    "status": b.get("status"),
                }
                for b in ckpt_data["batches"][:120]
            ],
        }

    opt_batch_pages = recommend_optimal_batch_pages(layout_profile)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    return {
        "status": "success",
        "pdf_path": str(pdf_file),
        "pdf_name": pdf_file.name,
        "output_dir": str(resolved_out),
        "total_pages": total_pages,
        "sampled_pages": [i + 1 for i in sample_indices],
        "has_native_toc": len(toc_chapters) >= 2,
        "toc_chapters_count": len(toc_chapters),
        "toc_chapters": toc_chapters[:100],
        "layout_profile": layout_profile,
        "checkpoint": ckpt_summary,
        "recommend_batch_planning": total_pages > max(10, opt_batch_pages + 2),
        "recommended_max_batch_pages": opt_batch_pages,
        "elapsed_ms": elapsed_ms,
    }


# =============================================================================
# Batch Planner & Thread/Process-Safe `checkpoint.json`
# =============================================================================
def recommend_optimal_batch_pages(layout_profile: dict[str, Any] | None) -> int:
    """
    Chooses an agile parallel batch size (6-8 pages) so each worker's draft_skeleton.md
    fits in a single read_file turn (<800 lines) and write_file finishes ~2.5x faster.
    """
    prof = layout_profile if isinstance(layout_profile, dict) else {}
    mode = str(prof.get("detected_layout_mode", "book"))
    is_dense = (
        mode in ("ieee-2col", "paper-2col", "datasheet", "manual")
        or bool(prof.get("has_math"))
        or str(prof.get("document_mode", "digital")) != "digital"
        or float(prof.get("avg_words_per_page", 400.0)) >= 480.0
    )
    return 6 if is_dense else 8


def plan_pdf_batches(
    pdf_path: str | Path,
    max_batch_pages: int | None = None,
    output_dir: str | Path | None = None,
    lang: str = "orig",
    checkpoint_path: str | Path | None = None,
    workspace_dir: str | Path | None = None,
) -> dict[str, Any]:
    """
    Slices PDFs into agile `<= max_batch_pages` parallelizable batches (adaptive default: 6
    pages for dense 2-col/math/scanned PDFs, 8 pages for light prose/slides) via native TOC,
    chapter heading heuristics, or uniform chunks, keeping batch scratch inside workspace
    at `<output_dir>/.temp/<batch_id>` and writing `checkpoint.json` + `layout_profile.json`
    atomically under `file_lock`.
    """
    _require_pymupdf()
    pdf_file = Path(pdf_path).expanduser().resolve()
    if not pdf_file.is_file():
        raise FileNotFoundError(f"PDF file not found: {pdf_file}")

    bdir = (
        Path(output_dir).expanduser().resolve()
        if output_dir
        else resolve_default_output_dir(pdf_file, workspace_dir)
    )
    chapters_dir = bdir / "chapters"
    temp_root = bdir / ".temp"
    ckpt_file = (
        Path(checkpoint_path).expanduser().resolve()
        if checkpoint_path
        else (bdir / "checkpoint.json")
    )

    inspection = inspect_pdf(pdf_file, workspace_dir=workspace_dir, output_dir=bdir)
    atomic_write_json(bdir / "layout_profile.json", inspection["layout_profile"])

    if max_batch_pages is None or int(max_batch_pages) <= 0:
        max_batch_pages = recommend_optimal_batch_pages(inspection["layout_profile"])
    else:
        max_batch_pages = max(1, int(max_batch_pages))

    clean_lang = (lang or "").strip()
    suffix = (
        f"_{clean_lang}"
        if (clean_lang and clean_lang.lower() not in ("orig", "original", "none", "auto"))
        else ""
    )

    with pymupdf.open(pdf_file) as doc:
        total_pages = len(doc)
        raw_toc = doc.get_toc() or []

        toc_sections: list[tuple[str, int]] = []
        if raw_toc:
            min_lvl = min(int(item[0]) for item in raw_toc)
            seen_pages: set[int] = set()
            for item in raw_toc:
                lvl = int(item[0])
                title = _clean_toc_title(str(item[1]))
                pnum = max(1, min(total_pages, int(item[2])))
                if lvl == min_lvl and title and pnum not in seen_pages:
                    toc_sections.append((title, pnum))
                    seen_pages.add(pnum)
            toc_sections.sort(key=lambda t: t[1])

        has_toc = len(toc_sections) >= 2
        if not has_toc and total_pages > max_batch_pages:
            chapter_re = re.compile(
                r"^(?:chapter|cap[ií]tulo|part|parte|section|appendix|ap[eê]ndice)\s+[0-9IVXLC]+\b",
                re.IGNORECASE,
            )
            heuristic_secs: list[tuple[str, int]] = []
            for p_idx in range(total_pages):
                head_txt = doc[p_idx].get_text("text")[:500]
                for line in head_txt.splitlines()[:6]:
                    clean_ln = _clean_toc_title(line)
                    if chapter_re.match(clean_ln):
                        heuristic_secs.append((clean_ln, p_idx + 1))
                        break
            if len(heuristic_secs) >= 2:
                toc_sections = heuristic_secs

        ranges: list[tuple[int, str, int, int]] = []
        if toc_sections:
            if toc_sections[0][1] > 1:
                ranges.append((0, "Frontmatter", 1, toc_sections[0][1] - 1))
            for idx, (title, start_p) in enumerate(toc_sections):
                end_p = (toc_sections[idx + 1][1] - 1) if (idx + 1 < len(toc_sections)) else total_pages
                if end_p < start_p:
                    end_p = start_p
                ranges.append((idx + 1, title, start_p, end_p))
        else:
            sec_idx = 1
            for start_p in range(1, total_pages + 1, max_batch_pages):
                end_p = min(total_pages, start_p + max_batch_pages - 1)
                ranges.append((sec_idx, f"Batch {sec_idx} (pp. {start_p}-{end_p})", start_p, end_p))
                sec_idx += 1

    with file_lock(ckpt_file):
        existing_ckpt = read_json_safe(ckpt_file, default={})
        done_ids: set[str] = set()
        if isinstance(existing_ckpt, dict):
            for prev_b in existing_ckpt.get("batches", []):
                if prev_b.get("status") == "done" and prev_b.get("batch_id"):
                    done_ids.add(str(prev_b["batch_id"]))

        batches: list[dict[str, Any]] = []
        used_batch_ids: set[str] = set()
        ch_title_re = re.compile(r"^(?:chapter|cap[ií]tulo|cap\.?)\s+(\d+)\b", re.IGNORECASE)

        for sec_num, title, start_p, end_p in ranges:
            span_len = end_p - start_p + 1
            total_parts = (span_len + max_batch_pages - 1) // max_batch_pages
            ch_m = ch_title_re.match(title)
            explicit_ch = int(ch_m.group(1)) if ch_m else None

            for part_idx in range(total_parts):
                sub_start = start_p + part_idx * max_batch_pages
                sub_end = min(end_p, sub_start + max_batch_pages - 1)
                part_num = part_idx + 1

                if explicit_ch is not None:
                    base_id = f"ch{explicit_ch:02d}"
                    base_fig = f"ch{explicit_ch}"
                    base_md_stem = f"cap_{explicit_ch:02d}"
                else:
                    base_id = f"sec{sec_num:02d}"
                    base_fig = f"sec{sec_num:02d}"
                    base_md_stem = f"sec_{sec_num:02d}"

                batch_id = f"{base_id}_p{part_num}" if total_parts > 1 else base_id
                if batch_id in used_batch_ids:
                    batch_id = f"{batch_id}_s{sec_num:02d}"
                used_batch_ids.add(batch_id)

                fig_prefix = f"{base_fig}_p{part_num}_fig" if total_parts > 1 else f"{base_fig}_fig"
                target_md = chapters_dir / (
                    f"{base_md_stem}_part{part_num}{suffix}.md"
                    if total_parts > 1
                    else f"{base_md_stem}{suffix}.md"
                )
                whole_ch_md = chapters_dir / f"{base_md_stem}{suffix}.md"
                already_on_disk = (
                    (target_md.is_file() and target_md.stat().st_size > 100)
                    or (explicit_ch is not None and whole_ch_md.is_file() and whole_ch_md.stat().st_size > 100)
                )
                status = "done" if (already_on_disk or batch_id in done_ids) else "pending"

                batches.append(
                    {
                        "batch_id": batch_id,
                        "section_index": sec_num,
                        "chapter_num": explicit_ch,
                        "part": part_num,
                        "total_parts": total_parts,
                        "title": title,
                        "pages": f"{sub_start}-{sub_end}",
                        "page_count": sub_end - sub_start + 1,
                        "fig_prefix": fig_prefix,
                        "temp_dir": str((temp_root / batch_id).resolve()),
                        "target_md": str(target_md),
                        "status": status,
                    }
                )

        det_mode = inspection["layout_profile"]["detected_layout_mode"]
        has_real_chapters = has_toc or any(b.get("chapter_num") is not None for b in batches)
        continuous_flow_rec = (not has_real_chapters) and det_mode in (
            "ieee-2col",
            "paper-2col",
            "paper-1col",
            "prose",
            "report",
            "datasheet",
        )
        plan = {
            "status": "planned",
            "pdf": str(pdf_file),
            "output_dir": str(bdir),
            "total_pages": total_pages,
            "has_native_toc": has_toc,
            "has_real_chapters": has_real_chapters,
            "continuous_flow_recommended": continuous_flow_rec,
            "detected_layout_mode": det_mode,
            "max_batch_pages": max_batch_pages,
            "total_batches": len(batches),
            "done_batches": sum(1 for b in batches if b["status"] == "done"),
            "pending_batches": sum(1 for b in batches if b["status"] == "pending"),
            "checkpoint_file": str(ckpt_file),
            "layout_profile_file": str((bdir / "layout_profile.json").resolve()),
            "batches": batches,
        }
        atomic_write_json(ckpt_file, plan)

    return plan


def mark_checkpoint_batch_done(checkpoint_path: str | Path, batch_id: str) -> dict[str, Any]:
    """Thread/process-safe atomic update marking `batch_id` as 'done' in `checkpoint.json`."""
    ckpt_file = Path(checkpoint_path).expanduser().resolve()
    if not ckpt_file.is_file():
        raise FileNotFoundError(f"Checkpoint file not found: {ckpt_file}")

    def _update(data: Any) -> dict[str, Any]:
        if not isinstance(data, dict) or "batches" not in data:
            raise ValueError(f"Invalid checkpoint structure in {ckpt_file}")
        updated = False
        for b in data.get("batches", []):
            if b.get("batch_id") == batch_id:
                b["status"] = "done"
                updated = True
        if not updated:
            raise ValueError(f"batch_id '{batch_id}' not found in {ckpt_file}.")
        data["done_batches"] = sum(1 for b in data["batches"] if b.get("status") == "done")
        data["pending_batches"] = sum(1 for b in data["batches"] if b.get("status") != "done")
        return data

    return locked_update_json(ckpt_file, _update)


# =============================================================================
# Main Batch Preprocessor (`analyze_pdf_batch`)
# =============================================================================
_BIB_HEADER_RE = re.compile(
    r"(?:^|\n)\s*(?:\d+\.?\s*|[IVXLC]+\.?\s*)?(?:References|Refer[êe]ncias(?:\s+Bibliogr[áa]ficas)?|"
    r"Bibliografia|Bibliography|Literature\s+Cited)\b",
    re.IGNORECASE,
)
_BIB_ENTRY_RE = re.compile(r"(?:\[\d{1,3}\]|\b(?:19|20)\d{2}[a-z]?\b|\bdoi\s*:|\bvol\.\s*\d+|\bpp\.\s*\d+)", re.I)


def analyze_pdf_batch(
    pdf_path: str | Path,
    output_dir: str | Path | None = None,
    pages: str | None = "all",
    batch_id: str = "main",
    temp_dir: str | Path | None = None,
    assets_dir: str | Path | None = None,
    dpi_high: int = 150,
    crop_dpi: int = 300,
    start_fig_index: int = 1,
    fig_prefix: str = "fig",
    ocr_lang: str = "en",
    mode: str = "full",
    layout_override: str = "auto",
    data_dir: str | Path | None = None,
    workspace_dir: str | Path | None = None,
) -> dict[str, Any]:
    """
    Runs the full local CPU dual-mode preprocessor on a batch of pages:
    - Keeps agent-readable scratch inside workspace (`<output_dir>/.temp/<batch_id>/`)
    - Saves Motor Camaleão `layout_profile.json`
    - Pre-filters math pages (`mode="formulas"`) or reference pages (`mode="bibliography"`)
    - Injects active Two-Tier Glossary at the top of `draft_skeleton.md`
    - Extracts high-fidelity figures (native Pixmap+smask+eff_dpi / vector / 300 DPI PDF clip)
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
    resolved_out.mkdir(parents=True, exist_ok=True)

    safe_batch = re.sub(r"[^A-Za-z0-9_.-]", "_", (batch_id or "main").strip()) or "main"
    out_temp = (
        Path(temp_dir).expanduser().resolve()
        if temp_dir
        else (resolved_out / ".temp" / safe_batch).resolve()
    )
    out_temp.mkdir(parents=True, exist_ok=True)

    target_assets = (
        Path(assets_dir).expanduser().resolve()
        if assets_dir
        else (resolved_out / "assets").resolve()
    )

    # Ensure layout_profile.json exists (or load existing to avoid redundant sampling in sub-batches)
    profile_path = resolved_out / "layout_profile.json"
    if profile_path.is_file():
        layout_profile = read_json_safe(profile_path, default={})
    else:
        inspection = inspect_pdf(pdf_file, workspace_dir=workspace_dir, output_dir=resolved_out)
        layout_profile = inspection["layout_profile"]
        atomic_write_json(profile_path, layout_profile)

    op_mode = (mode or "full").strip().lower()
    extract_figs_enabled = op_mode not in ("formulas", "bibliography", "tables")

    rendered_pages: list[dict[str, Any]] = []
    scanned_entries: list[dict[str, Any]] = []
    ram_thumbnails_by_page: dict[int, np.ndarray] = {}
    ocr_engine_used = "native_digital"

    with pymupdf.open(pdf_file) as doc:
        total_pages = len(doc)
        indices = parse_page_selection(pages, total_pages)
        if not indices:
            raise ValueError(f"No valid pages selected for '{pages}' (PDF has {total_pages} pages).")
        pad_width = max(3, len(str(total_pages)))

        for idx in indices:
            page_num = idx + 1
            page = doc[idx]

            native_text = page.get_text("text").strip()
            is_digital = _classify_page_digital_vs_scanned(page, native_text)
            is_mono = (not is_digital) and _is_page_monochrome(page)
            cs = pymupdf.csGRAY if is_mono else pymupdf.csRGB

            pix_hi = page.get_pixmap(dpi=dpi_high, colorspace=cs, alpha=False)
            hi_path = (out_temp / f"page_{page_num:0{pad_width}d}.png").resolve()
            pix_hi.save(str(hi_path))

            ram_thumbnails_by_page[page_num] = _pixmap_to_thumbnail_bgr(pix_hi)

            digital_lines: list[dict[str, Any]] = []
            digital_figs: list[dict[str, Any]] = []
            if is_digital:
                digital_lines, digital_figs = extract_digital_page_data(page, pix_hi.width, pix_hi.height)

            entry = {
                "page_idx": idx,
                "page": page_num,
                "high_res_path": str(hi_path),
                "width": pix_hi.width,
                "height": pix_hi.height,
                "native_text": native_text,
                "is_digital": is_digital,
                "is_monochrome": is_mono,
                "digital_lines": digital_lines,
                "digital_figs": digital_figs,
            }
            rendered_pages.append(entry)
            if not is_digital:
                scanned_entries.append(entry)

        scanned_paths = [e["high_res_path"] for e in scanned_entries]
        if scanned_paths:
            ocr_map, ocr_engine_used = run_platform_ocr(scanned_paths, lang_prefix=ocr_lang)
            if ocr_map:
                _resplit_merged_two_col_ocr(scanned_entries, ocr_map, out_temp, ocr_lang)
        else:
            ocr_map = {}

        fig_counter = start_fig_index
        pages_report: list[dict[str, Any]] = []
        two_col_pages_count = 0
        draft_by_page: dict[int, str] = {}

        for p_info in rendered_pages:
            hi_path_str = p_info["high_res_path"]
            is_digital = p_info["is_digital"]
            page = doc[p_info["page_idx"]]

            if is_digital:
                ocr_lines = p_info["digital_lines"]
                detected_figs = p_info["digital_figs"] if extract_figs_enabled else []
            else:
                ocr_lines = ocr_map.get(hi_path_str, [])
                detected_figs = (
                    detect_figures_opencv_and_captions(Path(hi_path_str), ocr_lines)
                    if extract_figs_enabled
                    else []
                )

            for fig in detected_figs:
                fig["id"] = f"{fig_prefix}_{fig_counter}"
                fig_counter += 1

            auto_cropped: list[dict[str, Any]] = []
            if detected_figs and extract_figs_enabled:
                if is_digital:
                    auto_cropped = extract_digital_figures_high_fidelity(
                        doc=doc,
                        page=page,
                        detected_figs=detected_figs,
                        output_dir=target_assets,
                        crop_dpi=crop_dpi,
                    )
                else:
                    auto_cropped = crop_figures_from_page(
                        page=page,
                        boxes_input=detected_figs,
                        output_dir=target_assets,
                        dpi=crop_dpi,
                        margin_pt=2.0,
                        grayscale=p_info["is_monochrome"],
                    )

            has_math = detect_math_presence(ocr_lines)
            layout_info = analyze_page_layout_and_sort_lines(
                ocr_lines, detected_figs, p_info["width"], p_info["height"]
            )
            clean_ocr_lines = layout_info["ordered_lines"]
            if layout_info["is_two_column"]:
                two_col_pages_count += 1

            if not is_digital and not ocr_lines and ocr_engine_used == "multimodal_only":
                classification = "SCANNED_MULTIMODAL_ONLY"
            elif has_math:
                classification = "NEEDS_VISUAL_MATH_CHECK"
            elif detected_figs:
                classification = "AUTO_CROPPED_FIGURES_TEXT_READY"
            else:
                classification = "PURE_TEXT_READY"

            body_text = "\n".join(clean_ocr_lines) if clean_ocr_lines else p_info["native_text"]
            interleaved_body = _build_interleaved_page_draft(
                layout_info=layout_info,
                detected_figs=detected_figs,
                fallback_text=body_text,
            )

            has_bib_cues = bool(
                _BIB_HEADER_RE.search(body_text) or len(_BIB_ENTRY_RE.findall(body_text)) >= 4
            )

            page_mode_str = "DIGITAL_NATIVO" if is_digital else f"OCR_ESCANEADO ({ocr_engine_used})"
            page_header = (
                f"<!-- PÁGINA {p_info['page']} | MODO: {page_mode_str} | "
                f"CLASSIFICAÇÃO: {classification} | COLUNAS: {layout_info['page_columns']} -->"
            )
            draft_by_page[p_info["page"]] = f"{page_header}\n\n{interleaved_body}"

            pages_report.append(
                {
                    "page": p_info["page"],
                    "is_digital": is_digital,
                    "is_monochrome": p_info["is_monochrome"],
                    "classification": classification,
                    "has_math": has_math,
                    "has_bibliography_cues": has_bib_cues,
                    "page_columns": layout_info["page_columns"],
                    "is_two_column": layout_info["is_two_column"],
                    "figures_count": len(detected_figs),
                    "detected_figures": [
                        {
                            "id": f["id"],
                            "box_2d": f["box_2d"],
                            "layout_span": f.get("layout_span", "column"),
                            "width_ratio": f.get("width_ratio", 0.0),
                            "caption_hint": f.get("caption_hint", ""),
                            "is_inline_icon": f.get("is_inline_icon", False),
                            "extract_mode": f.get("extract_mode", "pdf_clip"),
                        }
                        for f in detected_figs
                    ],
                    "auto_cropped_files": [c["relative_path"] for c in auto_cropped],
                    "high_res_image": p_info["high_res_path"],
                    "word_count": len(body_text.split()),
                }
            )

    # Selective mode page pre-filtering (reduces multimodal vision tokens by 50-75%!)
    active_page_nums = [p["page"] for p in pages_report]
    filtered_note = ""
    if op_mode == "formulas" and len(pages_report) > 2:
        math_pnums = [
            p["page"]
            for p in pages_report
            if p["has_math"] or p["classification"] == "SCANNED_MULTIMODAL_ONLY"
        ]
        if math_pnums:
            active_page_nums = math_pnums
            filtered_note = (
                f"<!-- MODO FOLHA DE FÓRMULAS: Pré-filtrado localmente para {len(math_pnums)}/"
                f"{len(pages_report)} páginas com conteúdo matemático ({math_pnums}). -->\n\n"
            )
    elif op_mode == "bibliography" and len(pages_report) > 2:
        bib_pnums = [
            p["page"]
            for p in pages_report
            if p["has_bibliography_cues"] or p["classification"] == "SCANNED_MULTIMODAL_ONLY"
        ]
        if bib_pnums:
            # Also include Page 1 for paper title/authors + technical glossary context
            p1 = pages_report[0]["page"]
            active_page_nums = sorted({p1, *bib_pnums})
            filtered_note = (
                f"<!-- MODO BIBLIOGRAFIA + GLOSSÁRIO: Pré-filtrado localmente para página inicial + "
                f"páginas de referências ({active_page_nums}). -->\n\n"
            )

    selected_thumbs = [(pnum, ram_thumbnails_by_page[pnum]) for pnum in active_page_nums if pnum in ram_thumbnails_by_page]
    contact_sheets = generate_contact_sheets(selected_thumbs, out_temp)

    resolved_layout = (
        layout_override
        if (layout_override and layout_override != "auto")
        else layout_profile.get("detected_layout_mode", "book")
    )

    glossary_info = load_two_tier_glossary(data_dir=data_dir, output_dir=resolved_out)
    glossary_header = format_glossary_for_skeleton(glossary_info["merged_entries"])

    draft_parts = [draft_by_page[pnum] for pnum in active_page_nums if pnum in draft_by_page]
    draft_header = f"<!-- layout: {resolved_layout} -->\n\n{glossary_header}{filtered_note}"
    draft_path = out_temp / "draft_skeleton.md"
    draft_path.write_text(draft_header + "\n\n---\n\n".join(draft_parts), encoding="utf-8")

    elapsed = round(time.perf_counter() - t0, 2)
    full_report = {
        "status": "success",
        "pdf": str(pdf_file),
        "output_dir": str(resolved_out),
        "assets_dir": str(target_assets),
        "temp_dir": str(out_temp),
        "batch_id": safe_batch,
        "mode": op_mode,
        "ocr_engine": ocr_engine_used,
        "total_pdf_pages": total_pages,
        "processed_pages": len(pages_report),
        "active_filtered_pages": active_page_nums,
        "detected_layout_mode": resolved_layout,
        "layout_profile": layout_profile,
        "layout_profile_file": str(profile_path),
        "glossary_terms_injected": len(glossary_info["merged_entries"]),
        "two_column_pages": two_col_pages_count,
        "total_figures_auto_cropped": fig_counter - start_fig_index,
        "next_fig_index": fig_counter,
        "contact_sheets": contact_sheets,
        "draft_skeleton_md": str(draft_path),
        "elapsed_seconds": elapsed,
        "pages": pages_report,
    }

    report_path = out_temp / "local_analysis.json"
    atomic_write_json(report_path, full_report)
    full_report["report_file"] = str(report_path)
    return full_report
