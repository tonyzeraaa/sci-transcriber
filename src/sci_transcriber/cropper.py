"""
cropper.py
High-resolution figure cropping directly from PDF pages (merging MRC layers and vector
drawings at 300+ DPI) or from rendered PNG pages, preserving exact pHYs DPI metadata.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from PIL import Image

try:
    import pymupdf
except ImportError:
    pymupdf = None

from .utils import configure_pymupdf_quiet

configure_pymupdf_quiet(pymupdf)


def _loads_powershell_safe(raw_str: str) -> Any:
    """Parses JSON strings even if PowerShell 5.1 stripped inner double quotes."""
    try:
        return json.loads(raw_str)
    except json.JSONDecodeError:
        fixed = raw_str.strip()
        fixed = re.sub(r"([{\[,]\s*)([A-Za-z_][A-Za-z0-9_]*)(\s*:)", r'\1"\2"\3', fixed)
        fixed = re.sub(
            r"(:\s*)([A-Za-z_][A-Za-z0-9_.-]*)(\s*[,}\]])",
            lambda m: m.group(0)
            if m.group(2) in ("true", "false", "null")
            else f'{m.group(1)}"{m.group(2)}"{m.group(3)}',
            fixed,
        )
        return json.loads(fixed)


def parse_boxes_payload(raw_input: str | list | dict) -> list[dict[str, Any]]:
    """
    Normalizes bounding-box input formats into:
    [{"id": "fig_1", "box": [ymin, xmin, ymax, xmax]}, ...] (0..1000 scale).
    """
    data: Any
    if isinstance(raw_input, (list, dict)):
        data = raw_input
    else:
        potential_path = Path(raw_input).expanduser()
        if potential_path.is_file():
            data = json.loads(potential_path.read_text(encoding="utf-8"))
        else:
            data = _loads_powershell_safe(raw_input)

    if isinstance(data, dict):
        for wrapper_key in ("figures", "images", "crops", "boxes", "items"):
            if wrapper_key in data and isinstance(data[wrapper_key], list):
                data = data[wrapper_key]
                break

    normalized: list[dict[str, Any]] = []

    if isinstance(data, dict):
        for fig_id, coords in data.items():
            if isinstance(coords, dict):
                box = (
                    coords.get("box")
                    or coords.get("bbox")
                    or coords.get("box_2d")
                    or coords.get("coordinates")
                    or coords.get("coords")
                )
            else:
                box = coords
            if not isinstance(box, (list, tuple)) or len(box) != 4:
                raise ValueError(
                    f"Invalid coordinates for '{fig_id}': expected [ymin, xmin, ymax, xmax], got {coords}"
                )
            normalized.append({"id": str(fig_id), "box": [float(v) for v in box]})
    elif isinstance(data, list):
        for idx, item in enumerate(data, start=1):
            if not isinstance(item, dict):
                raise ValueError(f"Invalid item #{idx}: expected dict with id and coordinates.")
            fig_id = (
                item.get("id")
                or item.get("name")
                or item.get("label")
                or item.get("tag")
                or f"fig_{idx}"
            )
            fig_id = str(fig_id).strip().strip("{}").strip()
            box = (
                item.get("box")
                or item.get("bbox")
                or item.get("box_2d")
                or item.get("coordinates")
                or item.get("coords")
                or item.get("rect")
            )
            if not isinstance(box, (list, tuple)) or len(box) != 4:
                raise ValueError(
                    f"Invalid coordinates for '{fig_id}': expected [ymin, xmin, ymax, xmax], got {box}"
                )
            normalized.append({"id": fig_id, "box": [float(v) for v in box]})
    else:
        raise ValueError("Unrecognized bounding-box payload format.")

    return normalized


def save_pixmap_png_with_dpi(pix: Any, out_path: Path, eff_dpi: float) -> tuple[int, int]:
    """Saves a `pymupdf.Pixmap` as PNG preserving exact DPI metadata (pHYs chunk)."""
    dpi_val = max(72.0, min(2400.0, float(eff_dpi)))
    if pix.n == 1 and not pix.alpha:
        mode = "L"
    elif pix.n == 2 and pix.alpha:
        mode = "LA"
    elif pix.n == 3 and not pix.alpha:
        mode = "RGB"
    elif pix.n == 4 and pix.alpha:
        mode = "RGBA"
    else:
        pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
        mode = "RGBA" if pix.alpha else "RGB"

    im = Image.frombytes(mode, (pix.width, pix.height), pix.samples)
    im.save(out_path, format="PNG", dpi=(dpi_val, dpi_val), compress_level=6)
    return im.width, im.height


def crop_figures_from_page(
    page: Any,
    boxes_input: str | list | dict,
    output_dir: str | Path,
    dpi: int = 300,
    margin_pt: float = 2.0,
    grayscale: bool = False,
) -> list[dict[str, Any]]:
    """
    Crops figures directly from a `pymupdf.Page` at `dpi` (default 300 DPI),
    fusing MRC layers (JBIG2 + JPX) and vector paths without full-page 300 DPI rasterization.
    """
    if pymupdf is None:
        raise RuntimeError("PyMuPDF (pymupdf) is not installed.")

    out_dir = Path(output_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    items = parse_boxes_payload(boxes_input)
    pw = max(1.0, float(page.rect.width))
    ph = max(1.0, float(page.rect.height))
    cs = pymupdf.csGRAY if grayscale else pymupdf.csRGB
    saved_crops: list[dict[str, Any]] = []

    for item in items:
        fig_id = item["id"]
        ymin, xmin, ymax, xmax = item["box"]
        if ymin > ymax:
            ymin, ymax = ymax, ymin
        if xmin > xmax:
            xmin, xmax = xmax, xmin

        x0 = max(0.0, (xmin / 1000.0) * pw - margin_pt)
        y0 = max(0.0, (ymin / 1000.0) * ph - margin_pt)
        x1 = min(pw, (xmax / 1000.0) * pw + margin_pt)
        y1 = min(ph, (ymax / 1000.0) * ph + margin_pt)
        if x1 <= x0 or y1 <= y0:
            raise ValueError(
                f"Empty or out-of-page bounding box for '{fig_id}': {[ymin, xmin, ymax, xmax]}"
            )

        clip_rect = pymupdf.Rect(x0, y0, x1, y1)
        pix = page.get_pixmap(clip=clip_rect, dpi=dpi, colorspace=cs, alpha=False)
        eff_dpi = pix.width / max(1e-3, clip_rect.width / 72.0)

        filename = fig_id if fig_id.lower().endswith(".png") else f"{fig_id}.png"
        out_path = out_dir / filename
        w_px, h_px = save_pixmap_png_with_dpi(pix, out_path, eff_dpi)

        saved_crops.append(
            {
                "id": fig_id.removesuffix(".png"),
                "path": str(out_path),
                "relative_path": f"assets/{filename}",
                "normalized_box": [ymin, xmin, ymax, xmax],
                "pdf_rect": [round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)],
                "width": w_px,
                "height": h_px,
                "dpi": round(eff_dpi, 1),
                "method": "pdf_clip",
            }
        )

    return saved_crops


def crop_figures_from_pdf(
    pdf_path: str | Path,
    page_num: int,
    boxes_input: str | list | dict,
    output_dir: str | Path,
    dpi: int = 300,
    margin_pt: float = 2.0,
    grayscale: bool = False,
) -> list[dict[str, Any]]:
    """Opens a PDF and crops figures from 1-indexed `page_num` directly at `dpi`."""
    if pymupdf is None:
        raise RuntimeError("PyMuPDF (pymupdf) is not installed.")
    pdf_file = Path(pdf_path).expanduser().resolve()
    if not pdf_file.is_file():
        raise FileNotFoundError(f"PDF file not found: {pdf_file}")
    with pymupdf.open(pdf_file) as doc:
        if page_num < 1 or page_num > len(doc):
            raise ValueError(f"Page {page_num} out of range 1..{len(doc)}.")
        return crop_figures_from_page(
            doc[page_num - 1],
            boxes_input=boxes_input,
            output_dir=output_dir,
            dpi=dpi,
            margin_pt=margin_pt,
            grayscale=grayscale,
        )


def crop_figures_from_image(
    image_path: str | Path,
    boxes_input: str | list | dict,
    output_dir: str | Path,
    margin: int = 8,
    dpi: float | None = None,
) -> list[dict[str, Any]]:
    """Crops figures from an existing PNG/JPEG image using normalized [0..1000] boxes."""
    img_file = Path(image_path).expanduser().resolve()
    if not img_file.is_file():
        raise FileNotFoundError(f"Page image not found: {img_file}")

    out_dir = Path(output_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    items = parse_boxes_payload(boxes_input)
    saved_crops: list[dict[str, Any]] = []

    with Image.open(img_file) as img:
        width, height = img.size
        dpi_meta = img.info.get("dpi")
        if dpi is not None and dpi >= 72:
            inferred_dpi = float(dpi)
        elif dpi_meta and isinstance(dpi_meta, (tuple, list)) and dpi_meta[0] >= 72:
            inferred_dpi = float(dpi_meta[0])
        else:
            inferred_dpi = 300.0 if height > 2600 else 150.0

        for item in items:
            fig_id = item["id"]
            ymin, xmin, ymax, xmax = item["box"]
            if ymin > ymax:
                ymin, ymax = ymax, ymin
            if xmin > xmax:
                xmin, xmax = xmax, xmin

            top_px = int(round((ymin / 1000.0) * height))
            left_px = int(round((xmin / 1000.0) * width))
            bottom_px = int(round((ymax / 1000.0) * height))
            right_px = int(round((xmax / 1000.0) * width))

            eff_margin = margin if inferred_dpi >= 250 else max(2, margin // 2)
            crop_left = max(0, left_px - eff_margin)
            crop_top = max(0, top_px - eff_margin)
            crop_right = min(width, right_px + eff_margin)
            crop_bottom = min(height, bottom_px + eff_margin)

            if crop_right <= crop_left or crop_bottom <= crop_top:
                raise ValueError(
                    f"Empty or out-of-image bounding box for '{fig_id}': {[ymin, xmin, ymax, xmax]}"
                )

            cropped = img.crop((crop_left, crop_top, crop_right, crop_bottom))
            filename = fig_id if fig_id.lower().endswith(".png") else f"{fig_id}.png"
            out_path = out_dir / filename
            cropped.save(out_path, format="PNG", dpi=(inferred_dpi, inferred_dpi), compress_level=6)

            saved_crops.append(
                {
                    "id": fig_id.removesuffix(".png"),
                    "path": str(out_path),
                    "relative_path": f"assets/{filename}",
                    "normalized_box": [ymin, xmin, ymax, xmax],
                    "pixel_box": [crop_top, crop_left, crop_bottom, crop_right],
                    "width": cropped.width,
                    "height": cropped.height,
                    "dpi": round(inferred_dpi, 1),
                    "margin_px": margin,
                }
            )

    return saved_crops
