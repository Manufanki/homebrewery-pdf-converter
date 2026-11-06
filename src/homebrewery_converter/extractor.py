from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import pymupdf as fitz

logger = logging.getLogger("homebrewery_converter")


@dataclass(frozen=True)
class ExtractedAsset:
    path: str
    pixel_width: int
    pixel_height: int
    pdf_width_pt: float
    pdf_height_pt: float
    page_width_pct: float
    column_width_pct: float
    recommended_width: str
    has_transparency: bool

    @property
    def recommended_height(self) -> str:
        width_px = float(self.recommended_width.removesuffix("px"))
        ratio = self.pdf_height_pt / self.pdf_width_pt if self.pdf_width_pt > 0 else self.pixel_height / max(self.pixel_width, 1)
        return f"{max(1, round(width_px * ratio))}px"

    def format_for_prompt(self) -> str:
        alpha_label = "transparent PNG" if self.has_transparency else "opaque"
        return (
            f"{self.path} (PDF size: {self.pdf_width_pt:.0f}x{self.pdf_height_pt:.0f}pt, "
            f"{self.page_width_pct:.0f}% of page width / ~{self.column_width_pct:.0f}% of column, "
            f"{self.pixel_width}x{self.pixel_height}px, {alpha_label}, "
            f"suggested style: {{width:{self.recommended_width},height:{self.recommended_height}}})"
        )


@dataclass(frozen=True)
class PageContent:
    page_number: int
    text: str
    snapshot: bytes
    asset_links: tuple[str, ...]
    assets: tuple[ExtractedAsset, ...] = ()


def _compute_recommended_width(
    pdf_width_pt: float,
    page_width_pt: float,
) -> tuple[float, float, str]:
    # Detect whether the PDF page is a 2-page spread (e.g. 1224x792 instead of 612x792)
    single_page_width_pt = page_width_pt / 2.0 if page_width_pt >= 1000.0 else page_width_pt
    single_page_width_pt = max(single_page_width_pt, 1.0)
    column_width_pt = single_page_width_pt * 0.42  # Standard 2-column text width (~255pt on 612pt page)

    page_pct = min(100.0, (pdf_width_pt / single_page_width_pt) * 100.0)
    col_pct = (pdf_width_pt / column_width_pt) * 100.0

    # Homebrewery V3 renders at 96 DPI (816px wide for 8.5in page, ~340px per column)
    hb_px = max(60, round(pdf_width_pt * (96.0 / 72.0)))
    if page_pct >= 65.0:
        recommended = f"{min(680, hb_px)}px"
    else:
        recommended = f"{min(340, hb_px)}px"

    return round(page_pct, 1), round(col_pct, 1), recommended


def _extract_image_bytes_with_transparency(
    document: fitz.Document,
    xref: int,
    smask: int,
    extracted: dict,
    use_softmask: bool = True,
) -> tuple[bytes, str, bool, int, int] | None:
    width = int(extracted.get("width", 0))
    height = int(extracted.get("height", 0))

    # If the PDF image has a soft mask (SMask), combine base + mask into a transparent PNG
    if use_softmask and smask and smask > 0:
        try:
            base_pix = fitz.Pixmap(document, xref)
            if base_pix.alpha:
                base_pix = fitz.Pixmap(base_pix, 0)
            if base_pix.colorspace is not None and base_pix.colorspace.n not in (1, 3):
                base_pix = fitz.Pixmap(fitz.csRGB, base_pix)
            mask_pix = fitz.Pixmap(document, smask)
            if base_pix.width == mask_pix.width and base_pix.height == mask_pix.height:
                rgba_pix = fitz.Pixmap(base_pix, mask_pix)
                if rgba_pix.colorspace is not None and rgba_pix.colorspace.n != 3:
                    # Convert Gray+Alpha to RGBA so all browsers/tools handle it uniformly
                    rgba_pix = fitz.Pixmap(fitz.csRGB, rgba_pix)
                return rgba_pix.tobytes("png"), "png", True, rgba_pix.width, rgba_pix.height
        except Exception as exc:
            logger.debug("SMask combination failed for xref=%s smask=%s: %s", xref, smask, exc)

    image_data: bytes = extracted["image"]
    extension = str(extracted.get("ext", "png")).lower()
    if extension == "jpeg":
        extension = "jpg"

    has_alpha = False
    try:
        probe_pix = fitz.Pixmap(document, xref)
        has_alpha = bool(probe_pix.alpha)
    except Exception:
        probe_pix = None

    if extension not in {"png", "jpg", "webp", "gif", "bmp"} or has_alpha:
        try:
            pixmap = probe_pix or fitz.Pixmap(document, xref)
            if pixmap.colorspace is not None and pixmap.colorspace.n > 3:
                pixmap = fitz.Pixmap(fitz.csRGB, pixmap)
            image_data = pixmap.tobytes("png")
            extension = "png"
            width, height = pixmap.width, pixmap.height
        except Exception:
            if extension not in {"png", "jpg", "webp", "gif", "bmp"}:
                return None

    return image_data, extension, has_alpha, width, height


def _is_decorative_or_shadow_image(
    document: fitz.Document,
    xref: int,
    smask: int,
    rect: fitz.Rect | None,
    page_rect: fitz.Rect,
) -> tuple[bool, str]:
    if rect is not None:
        # Filter full-page or full-half-spread background parchment
        single_page_area = (page_rect.width / 2.0 if page_rect.width >= 1000.0 else page_rect.width) * page_rect.height
        rect_area = rect.width * rect.height
        if rect_area >= page_rect.width * page_rect.height * 0.85:
            return True, "full-page background"
        if page_rect.width >= 1000.0 and rect_area >= single_page_area * 0.92 and not smask:
            return True, "full-panel opaque background"
        # Filter tiny corner badges / quote avatars (< 72pt in both dimensions)
        if rect.width < 72.0 and rect.height < 72.0:
            return True, f"small icon/avatar ({rect.width:.0f}x{rect.height:.0f}pt)"

    return False, ""


def extract_page(
    document: fitz.Document,
    page_index: int,
    asset_dir: Path,
    snapshot_dir: Path,
    asset_slug: str,
    dpi: int,
    seen_assets: dict[str, Path],
    log_callback: Callable[[str], None] | None = None,
    extract_images: bool = True,
    use_softmask: bool = True,
    render_snapshot: bool = True,
) -> PageContent:
    page = document.load_page(page_index)
    page_number = page_index + 1
    asset_dir.mkdir(parents=True, exist_ok=True)
    if render_snapshot:
        snapshot_dir.mkdir(parents=True, exist_ok=True)

    page_pixel_area = (page.rect.width * dpi / 72) * (page.rect.height * dpi / 72)
    asset_links: list[str] = []
    extracted_assets: list[ExtractedAsset] = []
    seen_links_on_page: set[str] = set()

    raw_images = page.get_images(full=True) if extract_images else []
    skipped_count = 0

    for image_info in raw_images:
        xref = image_info[0]
        smask = image_info[1] if len(image_info) > 1 else 0
        if not xref:
            continue
        try:
            extracted = document.extract_image(xref)
        except (ValueError, RuntimeError):
            skipped_count += 1
            continue
        if not extracted or "image" not in extracted:
            skipped_count += 1
            continue

        width = int(extracted.get("width", 0))
        height = int(extracted.get("height", 0))
        if width < 50 or height < 50 or width * height >= page_pixel_area * 0.9:
            skipped_count += 1
            continue

        rects = page.get_image_rects(xref)
        primary_rect = rects[0] if rects else None

        is_decorative, reason = _is_decorative_or_shadow_image(
            document, xref, smask, primary_rect, page.rect
        )
        if is_decorative:
            skipped_count += 1
            logger.debug("Page %d: skipped xref=%d (%s)", page_number, xref, reason)
            continue

        processed = _extract_image_bytes_with_transparency(document, xref, smask, extracted, use_softmask=use_softmask)
        if processed is None:
            skipped_count += 1
            continue
        image_data, extension, has_transparency, width, height = processed

        digest = hashlib.sha256(image_data).hexdigest()
        image_path = seen_assets.get(digest)
        if image_path is None:
            image_path = asset_dir / f"image-{digest[:12]}.{extension}"
            image_path.write_bytes(image_data)
            seen_assets[digest] = image_path

        rel_link = f"assets/{asset_slug}/{image_path.name}"
        if rel_link in seen_links_on_page:
            continue
        seen_links_on_page.add(rel_link)
        asset_links.append(rel_link)

        if primary_rect is not None and primary_rect.width > 0 and primary_rect.height > 0:
            pdf_w, pdf_h = float(primary_rect.width), float(primary_rect.height)
        else:
            pdf_w = round(width * 72.0 / max(dpi, 72), 1)
            pdf_h = round(height * 72.0 / max(dpi, 72), 1)

        page_pct, col_pct, recommended_width = _compute_recommended_width(pdf_w, float(page.rect.width))
        asset_meta = ExtractedAsset(
            path=rel_link,
            pixel_width=width,
            pixel_height=height,
            pdf_width_pt=round(pdf_w, 1),
            pdf_height_pt=round(pdf_h, 1),
            page_width_pct=page_pct,
            column_width_pct=col_pct,
            recommended_width=recommended_width,
            has_transparency=has_transparency,
        )
        extracted_assets.append(asset_meta)
        if log_callback:
            alpha_tag = "transparent PNG" if has_transparency else extension.upper()
            log_callback(
                f"  + Artwork {image_path.name}: {width}x{height}px ({alpha_tag}), "
                f"PDF bbox {pdf_w:.0f}x{pdf_h:.0f}pt -> suggested {{width:{recommended_width},height:{asset_meta.recommended_height}}}"
            )

    snapshot = b""
    if render_snapshot:
        snapshot = page.get_pixmap(
            matrix=fitz.Matrix(dpi / 72, dpi / 72),
            alpha=False,
        ).tobytes("png")
        (snapshot_dir / f"page-{page_number:04d}.png").write_bytes(snapshot)

    text = page.get_text("text", sort=True).strip()
    if log_callback:
        image_summary = (
            f"{len(extracted_assets)} artwork image(s) (filtered {skipped_count} oversized/decorative layer(s))"
            if extract_images
            else "image extraction disabled"
        )
        log_callback(f"  Page {page_number}: extracted {len(text)} chars, {image_summary}")

    return PageContent(
        page_number=page_number,
        text=text,
        snapshot=snapshot,
        asset_links=tuple(asset_links),
        assets=tuple(extracted_assets),
    )
