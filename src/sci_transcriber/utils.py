"""
utils.py
Cross-platform paths, thread+process-safe file locks, atomic JSON persistence,
page selection parsing, multilingual i18n labels, workspace PDF discovery,
and two-tier technical glossary management.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator

if os.name == "nt":
    import msvcrt
else:
    import fcntl

_INPROC_LOCKS_GUARD = threading.Lock()
_INPROC_LOCKS: dict[str, threading.RLock] = {}

SKIP_WALK_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".ruff_cache",
        ".pytest_cache",
        ".cache",
        ".temp",
        "temp",
        "output",
        "sci-transcriber",
        ".agents",
        ".antigravity",
    }
)

I18N_LABELS: dict[str, dict[str, str]] = {
    "pt-br": {
        "toc_heading": "Sumário",
        "cover_bookmark": "Capa",
        "front_matter_bookmark": "Folha de Rosto",
        "edition_subtitle": "Edição Consolidada — {n} Seções",
        "figures_catalog_title": "Catálogo de Figuras e Diagramas",
        "tables_catalog_title": "Tabelas e Dados Extraídos",
        "formula_sheet_title": "Folha de Fórmulas e Equações",
        "page_label": "Página",
        "figure_label": "Figura",
        "table_label": "Tabela",
        "no_caption": "Sem legenda detectada",
    },
    "en": {
        "toc_heading": "Table of Contents",
        "cover_bookmark": "Cover",
        "front_matter_bookmark": "Title Page",
        "edition_subtitle": "Consolidated Edition — {n} Sections",
        "figures_catalog_title": "Figures & Diagrams Catalog",
        "tables_catalog_title": "Extracted Tables & Numerical Data",
        "formula_sheet_title": "Formula & Equation Sheet",
        "page_label": "Page",
        "figure_label": "Figure",
        "table_label": "Table",
        "no_caption": "No caption detected",
    },
    "es": {
        "toc_heading": "Índice",
        "cover_bookmark": "Portada",
        "front_matter_bookmark": "Página de Título",
        "edition_subtitle": "Edición Consolidada — {n} Secciones",
        "figures_catalog_title": "Catálogo de Figuras y Diagramas",
        "tables_catalog_title": "Tablas y Datos Extraídos",
        "formula_sheet_title": "Hoja de Fórmulas y Ecuaciones",
        "page_label": "Página",
        "figure_label": "Figura",
        "table_label": "Tabla",
        "no_caption": "Sin leyenda detectada",
    },
    "fr": {
        "toc_heading": "Sommaire",
        "cover_bookmark": "Couverture",
        "front_matter_bookmark": "Page de Titre",
        "edition_subtitle": "Édition Consolidée — {n} Sections",
        "figures_catalog_title": "Catalogue des Figures et Schémas",
        "tables_catalog_title": "Tableaux et Données Extraits",
        "formula_sheet_title": "Feuille de Formules et Équations",
        "page_label": "Page",
        "figure_label": "Figure",
        "table_label": "Tableau",
        "no_caption": "Aucune légende détectée",
    },
    "de": {
        "toc_heading": "Inhaltsverzeichnis",
        "cover_bookmark": "Titelseite",
        "front_matter_bookmark": "Vorsatzblatt",
        "edition_subtitle": "Konsolidierte Ausgabe — {n} Abschnitte",
        "figures_catalog_title": "Abbildungs- und Diagrammkatalog",
        "tables_catalog_title": "Extrahierte Tabellen und Daten",
        "formula_sheet_title": "Formelsammlung",
        "page_label": "Seite",
        "figure_label": "Abbildung",
        "table_label": "Tabelle",
        "no_caption": "Keine Bildunterschrift erkannt",
    },
}


def get_i18n_labels(lang: str | None) -> dict[str, str]:
    """Resolve localized UI/TOC/document labels for a target language tag."""
    raw = (lang or "pt-BR").strip().lower().replace("_", "-")
    if raw in ("", "orig", "original", "auto", "none"):
        return I18N_LABELS["en"]
    if raw in I18N_LABELS:
        return I18N_LABELS[raw]
    prefix = raw.split("-", 1)[0]
    if prefix == "pt":
        return I18N_LABELS["pt-br"]
    if prefix in I18N_LABELS:
        return I18N_LABELS[prefix]
    return I18N_LABELS["en"]


def configure_pymupdf_quiet(pymupdf_mod: Any) -> None:
    """Silence MuPDF C-level stderr/stdout syntax diagnostics."""
    if pymupdf_mod is None:
        return
    tools = getattr(pymupdf_mod, "TOOLS", None)
    if tools is not None:
        for fn_name in ("mupdf_display_errors", "mupdf_display_warnings"):
            fn = getattr(tools, fn_name, None)
            if callable(fn):
                try:
                    fn(False)
                except Exception:
                    pass


def _is_valid_env_path(val: str | None) -> bool:
    return bool(val and val.strip() and "${" not in val)


def get_plugin_data_dir(explicit_dir: str | Path | None = None) -> Path:
    """
    Returns persistent server-private data directory (for `chrome_profiles`,
    `state.json`, and `lab_glossary.json`), safely outside the plugin repo.
    """
    if explicit_dir is not None:
        s = str(explicit_dir).strip()
        if _is_valid_env_path(s):
            p = Path(s).expanduser().resolve()
            p.mkdir(parents=True, exist_ok=True)
            return p

    for env_key in ("SCI_TRANSCRIBER_DATA_DIR", "PLUGIN_DATA"):
        env_val = os.environ.get(env_key)
        if _is_valid_env_path(env_val):
            p = Path(str(env_val).strip()).expanduser().resolve()
            p.mkdir(parents=True, exist_ok=True)
            return p

    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))

    target = (base / "sci-transcriber").resolve()
    target.mkdir(parents=True, exist_ok=True)
    return target


def get_package_root() -> Path:
    """Returns `src/sci_transcriber/` directory."""
    return Path(__file__).resolve().parent


def _get_inproc_lock(key: str) -> threading.RLock:
    with _INPROC_LOCKS_GUARD:
        lk = _INPROC_LOCKS.get(key)
        if lk is None:
            lk = threading.RLock()
            _INPROC_LOCKS[key] = lk
        return lk


@contextlib.contextmanager
def file_lock(target_path: str | Path, timeout_sec: float = 30.0) -> Iterator[None]:
    """
    Acquires both an in-process RLock and an OS-level exclusive file lock
    (`msvcrt.locking` on Windows, `fcntl.flock` on POSIX) on `<target_path>.lock`.
    """
    resolved = Path(target_path).expanduser().resolve()
    lock_file = resolved.parent / f"{resolved.name}.lock"
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    inproc = _get_inproc_lock(str(lock_file).lower())

    with inproc:
        fh = open(lock_file, "a+b")
        acquired_os = False
        deadline = time.perf_counter() + max(0.5, timeout_sec)
        try:
            while True:
                try:
                    fh.seek(0)
                    if os.name == "nt":
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired_os = True
                    break
                except OSError:
                    if time.perf_counter() >= deadline:
                        raise TimeoutError(f"Timeout acquiring file lock: {lock_file}") from None
                    time.sleep(0.025)
            yield
        finally:
            if acquired_os:
                try:
                    fh.seek(0)
                    if os.name == "nt":
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            fh.close()


def read_json_safe(path: str | Path, default: Any = None) -> Any:
    """Reads UTF-8 JSON file safely, returning `default` if absent or malformed."""
    p = Path(path).expanduser()
    if not p.is_file():
        return {} if default is None else default
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {} if default is None else default


def atomic_write_json(path: str | Path, data: Any) -> Path:
    """Atomically writes JSON using a sibling temp file + `os.replace()`."""
    target = Path(path).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.parent / f".{target.name}.tmp.{os.getpid()}.{threading.get_ident()}"
    payload = json.dumps(data, indent=2, ensure_ascii=False)
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        for attempt in range(8):
            try:
                os.replace(tmp_path, target)
                break
            except PermissionError:
                if attempt == 7:
                    raise
                time.sleep(0.03 * (attempt + 1))
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return target


def locked_update_json(
    path: str | Path,
    updater: Callable[[Any], Any],
    default: Any = None,
) -> Any:
    """Performs an atomic read-modify-write cycle on a JSON file under `file_lock`."""
    target = Path(path).expanduser().resolve()
    with file_lock(target):
        current = read_json_safe(target, default=({} if default is None else default))
        updated = updater(current)
        atomic_write_json(target, updated)
        return updated


def parse_page_selection(pages_str: str | None, total_pages: int) -> list[int]:
    """
    Converts a 1-indexed page selection string ('1-5', '1,3,7-9', 'all', '*')
    into a sorted list of valid 0-indexed page numbers.
    """
    if total_pages <= 0:
        return []
    if not pages_str or pages_str.strip().lower() in ("all", "*"):
        return list(range(total_pages))

    selected: set[int] = set()
    parts = [p.strip() for p in pages_str.split(",") if p.strip()]
    for part in parts:
        if "-" in part:
            start_s, end_s = part.split("-", 1)
            start = int(start_s.strip()) if start_s.strip() else 1
            end = int(end_s.strip()) if end_s.strip() else total_pages
            if start > end:
                start, end = end, start
            for p in range(start, end + 1):
                if 1 <= p <= total_pages:
                    selected.add(p - 1)
        else:
            p = int(part)
            if 1 <= p <= total_pages:
                selected.add(p - 1)

    return sorted(selected)


def sanitize_doc_slug(name: str) -> str:
    """Produces a clean folder name from a PDF stem."""
    cleaned = "".join(ch if ch not in '<>:"/\\|?*' else "_" for ch in name.strip())
    return cleaned or "document"


def resolve_default_output_dir(pdf_path: str | Path, workspace_dir: str | Path | None = None) -> Path:
    """Resolves `<workspace>/output/<pdf_stem>` cleanly relative to workspace or PDF parent."""
    pdf_file = Path(pdf_path).expanduser().resolve()
    if workspace_dir:
        ws = Path(workspace_dir).expanduser().resolve()
    elif pdf_file.parent.name.lower() == "input":
        ws = pdf_file.parent.parent
    else:
        ws = pdf_file.parent
    return (ws / "output" / sanitize_doc_slug(pdf_file.stem)).resolve()


def discover_workspace_pdfs(
    workspace_dir: str | Path | None = None,
    max_results: int = 60,
) -> list[dict[str, Any]]:
    """
    Scans `<workspace>/input/` first, then `<workspace>/` up to 2 levels deep
    (skipping output/cache/plugin folders) for candidate input PDFs.
    """
    ws = Path(workspace_dir).expanduser().resolve() if workspace_dir else Path.cwd().resolve()
    if not ws.is_dir():
        return []

    seen: set[Path] = set()
    found: list[dict[str, Any]] = []

    def _add_pdf(p: Path) -> None:
        rp = p.resolve()
        if rp in seen or len(found) >= max_results:
            return
        try:
            st = rp.stat()
        except OSError:
            return
        if st.st_size == 0:
            return
        seen.add(rp)
        try:
            rel = rp.relative_to(ws).as_posix()
        except ValueError:
            rel = rp.name
        found.append(
            {
                "name": rp.name,
                "path": str(rp),
                "relative_path": rel,
                "size_kb": round(st.st_size / 1024.0, 1),
                "mtime": int(st.st_mtime),
            }
        )

    inp_dir = ws / "input"
    if inp_dir.is_dir():
        for f in sorted(inp_dir.rglob("*.pdf")):
            if f.is_file():
                _add_pdf(f)

    # Root & 1-level user subfolders
    for f in sorted(ws.glob("*.pdf")):
        if f.is_file():
            _add_pdf(f)

    for child in sorted(ws.iterdir()):
        if len(found) >= max_results:
            break
        if not child.is_dir() or child.name in SKIP_WALK_DIRS or child.name.startswith("."):
            continue
        if child.name.lower() == "input":
            continue
        for f in sorted(child.glob("*.pdf")):
            if f.is_file():
                _add_pdf(f)

    return found


# =============================================================================
# Two-Tier Technical Glossary (Group Lab Glossary + Per-Document Project Glossary)
# =============================================================================
def _normalize_glossary_entries(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, dict) and isinstance(raw.get("entries"), list):
        items = raw["entries"]
    elif isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict):
        items = [{"source": k, "target": v} for k, v in raw.items() if isinstance(v, str)]
    else:
        return []

    normalized: list[dict[str, Any]] = []
    seen_keys: dict[str, int] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        src = str(item.get("source") or item.get("term") or "").strip()
        if not src:
            continue
        keep_orig = bool(item.get("keep_original", False))
        tgt = str(item.get("target") or item.get("translation") or "").strip()
        if keep_orig and not tgt:
            tgt = src
        if not tgt and not keep_orig:
            continue
        entry = {
            "source": src,
            "target": tgt,
            "keep_original": keep_orig,
            "notes": str(item.get("notes") or "").strip(),
        }
        key = src.lower()
        if key in seen_keys:
            normalized[seen_keys[key]] = entry
        else:
            seen_keys[key] = len(normalized)
            normalized.append(entry)
    return normalized


def load_two_tier_glossary(
    data_dir: str | Path | None = None,
    output_dir: str | Path | None = None,
) -> dict[str, Any]:
    """
    Loads persistent group glossary (`${PLUGIN_DATA}/lab_glossary.json`) and
    per-document glossary (`<output_dir>/glossary.json`), merging them with
    per-document overrides taking precedence.
    """
    p_data = get_plugin_data_dir(data_dir)
    lab_file = p_data / "lab_glossary.json"
    lab_entries = _normalize_glossary_entries(read_json_safe(lab_file, default={"entries": []}))

    proj_file: Path | None = None
    proj_entries: list[dict[str, Any]] = []
    if output_dir:
        proj_file = Path(output_dir).expanduser().resolve() / "glossary.json"
        proj_entries = _normalize_glossary_entries(read_json_safe(proj_file, default={"entries": []}))

    merged_map: dict[str, dict[str, Any]] = {}
    for e in lab_entries:
        merged_map[e["source"].lower()] = {**e, "scope": "lab"}
    for e in proj_entries:
        merged_map[e["source"].lower()] = {**e, "scope": "project"}

    return {
        "lab_file": str(lab_file),
        "project_file": str(proj_file) if proj_file else None,
        "lab_entries": lab_entries,
        "project_entries": proj_entries,
        "merged_entries": list(merged_map.values()),
    }


def update_glossary_file(
    glossary_file: str | Path,
    entries: list[dict[str, Any]],
    action: str = "upsert",
) -> list[dict[str, Any]]:
    """
    Atomically updates a glossary JSON file:
    - `action="upsert"`: inserts or updates provided terms by case-insensitive `source`
    - `action="replace"`: replaces the entire glossary list
    - `action="delete"`: removes terms matching `source`
    """
    act = (action or "upsert").strip().lower()
    incoming = _normalize_glossary_entries(entries)

    def _mutate(curr_raw: Any) -> dict[str, Any]:
        curr = _normalize_glossary_entries(curr_raw)
        if act == "replace":
            return {"entries": incoming}
        by_key = {e["source"].lower(): e for e in curr}
        if act == "delete":
            del_keys = {
                str(item.get("source") or item.get("term") or "").strip().lower()
                for item in (entries or [])
                if isinstance(item, dict)
            }
            kept = [e for e in curr if e["source"].lower() not in del_keys]
            return {"entries": kept}
        for e in incoming:
            by_key[e["source"].lower()] = e
        return {"entries": list(by_key.values())}

    res = locked_update_json(glossary_file, _mutate, default={"entries": []})
    return _normalize_glossary_entries(res)


def format_glossary_for_skeleton(entries: list[dict[str, Any]]) -> str:
    """
    Formats active glossary terms as a concise header block injected at the top of
    `draft_skeleton.md` so main agents and `chapter-worker` subagents enforce
    consistent lab terminology with zero extra tool calls.
    """
    if not entries:
        return ""
    lines = [
        "<!-- GLOSSÁRIO TÉCNICO OBRIGATÓRIO (Aplicar consistentemente na tradução/transcrição):",
    ]
    for e in entries:
        src = e["source"]
        if e.get("keep_original"):
            rule = f'"{src}" -> MANTER NO ORIGINAL ("{src}")'
        else:
            rule = f'"{src}" -> "{e["target"]}"'
        if e.get("notes"):
            rule += f" [{e['notes']}]"
        lines.append(f"  - {rule}")
    lines.append("-->\n\n")
    return "\n".join(lines)
