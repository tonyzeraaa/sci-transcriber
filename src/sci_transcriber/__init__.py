"""
sci_transcriber
~~~~~~~~~~~~~~~
Portable local CPU + Multimodal MCP engine for high-fidelity scientific PDF
transcription, layout-preserving reconstruction (Motor Camaleao), technical
translation, and selective research extraction.

Uses PEP 562 lazy exports so `python -m sci_transcriber.mcp_server` can isolate
OS file descriptor 1 before any C extension (`pymupdf`, `cv2`) is imported,
while exposing a clean Python API for standalone scripts and a future BYOK `.exe`.
"""

from __future__ import annotations

from typing import Any

__version__ = "1.0.0"

__all__ = [
    "__version__",
    "analyze_pdf_batch",
    "convert_md_batch_cdp",
    "convert_md_to_pdf",
    "crop_figures_from_pdf",
    "export_formula_sheet_tex",
    "extract_figures_catalog",
    "extract_tables_csv",
    "inspect_pdf",
    "mark_checkpoint_batch_done",
    "merge_document_volume",
    "plan_pdf_batches",
    "save_bibtex_and_glossary",
    "validate_markdown",
]


def __getattr__(name: str) -> Any:
    if name in ("inspect_pdf", "plan_pdf_batches", "mark_checkpoint_batch_done", "analyze_pdf_batch"):
        from . import analyzer

        return getattr(analyzer, name)
    if name in ("convert_md_to_pdf", "convert_md_batch_cdp", "validate_markdown"):
        from . import compiler

        return getattr(compiler, name)
    if name in ("extract_figures_catalog", "extract_tables_csv", "export_formula_sheet_tex", "save_bibtex_and_glossary"):
        from . import extractors

        return getattr(extractors, name)
    if name == "merge_document_volume":
        from .merger import merge_document_volume

        return merge_document_volume
    if name == "crop_figures_from_pdf":
        from .cropper import crop_figures_from_pdf

        return crop_figures_from_pdf
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
