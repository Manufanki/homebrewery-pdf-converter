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
    page_number: int = 0
    bbox: tuple[float, float, float, float] = ()
    nearby_text: str = ""
    preview_path: str = ""
    source_kind: str = "embedded image"

    @property
    def preview(self) -> bytes:
        if not self.preview_path or not Path(self.preview_path).is_file():
            return b""
        pixmap = fitz.Pixmap(self.preview_path)
        if pixmap.colorspace is not None and pixmap.colorspace.n > 3:
            pixmap = fitz.Pixmap(fitz.csRGB, pixmap)
        while max(pixmap.width, pixmap.height) > 512:
            pixmap.shrink(1)
        return pixmap.tobytes("png")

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
            f"suggested style: {{width:{self.recommended_width},height:{self.recommended_height}}}; "
            f"{self.source_kind}, page {self.page_number}, bbox {self.bbox} in PDF points from top-left; "
            f"nearby source text (context only, NOT a verified caption): {self.nearby_text!r})"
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
            if base_pix.colorspace is not None and base_pix.colorspace.name not in {fitz.csGRAY.name, fitz.csRGB.name}:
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
        try:
            probe_pix = fitz.Pixmap(image_data)
            has_alpha = bool(probe_pix.alpha)
        except Exception as exc:
            logger.warning("Skipping unreadable image xref=%s (%s): %s", xref, extension, exc)
            return None

    needs_conversion = extension not in {"png", "jpg", "webp", "gif", "bmp"} or has_alpha
    if not needs_conversion:
        try:
            fitz.Pixmap(image_data)
        except Exception as exc:
            logger.warning("Image xref=%s has unreadable %s bytes; using decoded PDF pixels: %s", xref, extension, exc)
            needs_conversion = True

    if needs_conversion:
        try:
            pixmap = probe_pix or fitz.Pixmap(document, xref)
            if pixmap.colorspace is not None and pixmap.colorspace.name not in {fitz.csGRAY.name, fitz.csRGB.name}:
                pixmap = fitz.Pixmap(fitz.csRGB, pixmap)
            image_data = pixmap.tobytes("png")
            extension = "png"
            width, height = pixmap.width, pixmap.height
        except Exception as exc:
            logger.warning("Could not convert image xref=%s from %s to PNG: %s", xref, extension, exc)
            return None

    return image_data, extension, has_alpha, width, height


def _nearby_text(rect: fitz.Rect, blocks: list) -> str:
    candidates = []
    for block in blocks:
        if len(block) < 7 or block[6] != 0:
            continue
        text_rect = fitz.Rect(block[:4])
        horizontal_overlap = min(rect.x1, text_rect.x1) - max(rect.x0, text_rect.x0)
        gap = max(text_rect.y0 - rect.y1, rect.y0 - text_rect.y1, 0)
        if horizontal_overlap > 0 and gap <= 48:
            candidates.append((gap, text_rect.y0, str(block[4]).strip()))
    return " | ".join(item[2] for item in sorted(candidates)[:3])[:600]


def _extract_ordered_page_text(page: fitz.Page, text_blocks: list | None = None) -> str:
    rect = page.rect
    blocks = text_blocks if text_blocks is not None else page.get_text("blocks")
    raw_blocks: list[tuple[float, float, float, float, str]] = []
    for block in blocks:
        if len(block) < 7 or block[6] != 0:
            continue
        x0, y0, x1, y1, text = (
            float(block[0]),
            float(block[1]),
            float(block[2]),
            float(block[3]),
            str(block[4]).strip(),
        )
        if not text:
            continue
        lines = [" ".join(line.split()) for line in text.splitlines() if line.strip()]
        if not lines:
            continue
        cleaned_text = "\n".join(lines)
        if y1 <= 62.0 and len(cleaned_text) < 80 and "\n" not in cleaned_text:
            continue
        if y0 >= rect.height - 65.0 and cleaned_text.isdigit() and len(cleaned_text) <= 4:
            continue
        raw_blocks.append((x0, y0, x1, y1, cleaned_text))

    if not raw_blocks:
        return page.get_text("text", sort=False).strip()

    page_w = max(float(rect.width), 1.0)
    mid_x = page_w * 0.5

    def is_spanning(item: tuple[float, float, float, float, str]) -> bool:
        x0, _, x1, _, _ = item
        return (x1 - x0) >= page_w * 0.55 or (x0 < page_w * 0.35 and x1 > page_w * 0.65)

    spanning = [item for item in raw_blocks if is_spanning(item)]
    non_spanning = [item for item in raw_blocks if not is_spanning(item)]

    def sort_column_group(
        group: list[tuple[float, float, float, float, str]],
    ) -> list[tuple[float, float, float, float, str]]:
        if not group:
            return []
        has_left = any(item[2] <= page_w * 0.42 for item in group)
        has_mid = any(
            page_w * 0.33 <= (item[0] + item[2]) * 0.5 <= page_w * 0.67
            and (item[2] - item[0]) <= page_w * 0.40
            for item in group
        )
        has_right = any(item[0] >= page_w * 0.58 for item in group)
        if has_left and has_mid and has_right:
            def col_idx(item: tuple[float, float, float, float, str]) -> int:
                center_x = (item[0] + item[2]) * 0.5
                if center_x < page_w * 0.36:
                    return 0
                if center_x < page_w * 0.66:
                    return 1
                return 2
        else:
            def col_idx(item: tuple[float, float, float, float, str]) -> int:
                return 0 if (item[0] + item[2]) * 0.5 < mid_x else 1

        return sorted(group, key=lambda item: (col_idx(item), round(item[1], 1), round(item[0], 1)))

    spanning_sorted = sorted(spanning, key=lambda item: (round(item[1], 1), round(item[0], 1)))
    ordered: list[tuple[float, float, float, float, str]] = []
    remaining = list(non_spanning)
    for span_block in spanning_sorted:
        span_y = (span_block[1] + span_block[3]) * 0.5
        above = [item for item in remaining if (item[1] + item[3]) * 0.5 < span_y]
        remaining = [item for item in remaining if (item[1] + item[3]) * 0.5 >= span_y]
        ordered.extend(sort_column_group(above))
        ordered.append(span_block)
    ordered.extend(sort_column_group(remaining))
    return "\n\n".join(item[4] for item in ordered)


def _render_image_placement(image_data: bytes, transform: fitz.Matrix, rect: fitz.Rect,
                            dpi: int, alpha: bool) -> fitz.Pixmap:
    with fitz.open() as isolated:
        target = isolated.new_page(width=rect.width, height=rect.height)
        target.insert_image(target.rect, stream=image_data)
        resource = target.get_images(full=True)[0][7]
        offset_x = transform.e - rect.x0
        offset_y = transform.f - rect.y0
        values = (transform.a, -transform.b, -transform.c, transform.d,
              transform.c + offset_x, rect.height - transform.d - offset_y)
        matrix_text = " ".join(f"{value:.9f}" for value in values)
        stream = f"q {matrix_text} cm /{resource} Do Q"
        isolated.update_stream(target.get_contents()[0], stream.encode("ascii"))
        return target.get_pixmap(matrix=fitz.Matrix(dpi / 72, dpi / 72), alpha=alpha, annots=False)


def _background_placements(page: fitz.Page, occurrences: list[dict], blocks: list) -> set[int]:
    page_area = page.rect.get_area()
    large = [item for item in occurrences
             if (fitz.Rect(item["bbox"]) & page.rect).get_area() >= page_area * 0.8]
    foreground = [item for item in occurrences
                  if min(fitz.Rect(item["bbox"]).width, fitz.Rect(item["bbox"]).height) >= 72
                  and (fitz.Rect(item["bbox"]) & page.rect).get_area() < page_area * 0.5]
    prose = [fitz.Rect(block[:4]) for block in blocks if block[6] == 0 and len(str(block[4])) > 100]
    prose_area = sum(rect.get_area() for rect in prose)
    if not large or not foreground or len(prose) < 2 or prose_area < page_area * 0.12:
        return set()
    first_foreground = min(item["number"] for item in foreground)
    neighbor_digests = set()
    for neighbor in (page.number - 1, page.number + 1):
        if 0 <= neighbor < len(page.parent):
            for item in page.parent[neighbor].get_image_info(hashes=True):
                neighbor_digests.add(item["digest"])
    excluded = set()
    for item in large:
        rect = fitz.Rect(item["bbox"]) & page.rect
        covered_prose = sum((rect & text_rect).get_area() for text_rect in prose)
        repeated_or_stacked = item["digest"] in neighbor_digests or len(large) > 1
        if item["number"] < first_foreground and covered_prose >= prose_area * 0.9 and repeated_or_stacked:
            excluded.add(item["number"])
    return excluded


def _artwork_regions(page: fitz.Page, occurrences: list[dict], blocks: list,
                    use_softmask: bool) -> list[dict]:
    groups: list[tuple[fitz.Rect, list[dict]]] = []
    backgrounds = []
    page_area = page.rect.get_area()
    background_numbers = _background_placements(page, occurrences, blocks)
    for occurrence in occurrences:
        if occurrence["number"] in background_numbers:
            continue
        rect = fitz.Rect(occurrence["bbox"]) & page.rect
        if rect.is_empty:
            continue
        if rect.get_area() >= page_area * 0.8 or min(rect.width, rect.height) < 4 or not use_softmask:
            backgrounds.append(occurrence)
        else:
            groups.append((rect, [occurrence]))
    changed = True
    while changed:
        changed = False
        for first_index, (first, first_items) in enumerate(groups):
            for second_index in range(first_index + 1, len(groups)):
                second, second_items = groups[second_index]
                overlap_x = min(first.x1, second.x1) - max(first.x0, second.x0)
                overlap_y = min(first.y1, second.y1) - max(first.y0, second.y0)
                gap_x = max(first.x0 - second.x1, second.x0 - first.x1, 0)
                gap_y = max(first.y0 - second.y1, second.y0 - first.y1, 0)
                adjacent = ((0 <= gap_y <= 3 and overlap_y <= 0 and overlap_x >= max(first.width, second.width) * 0.8)
                            or (0 <= gap_x <= 3 and overlap_x <= 0 and overlap_y >= max(first.height, second.height) * 0.8))
                union = first | second
                contains_prose = any(block[6] == 0 and len(str(block[4])) > 200
                                     and union.intersects(fitz.Rect(block[:4])) for block in blocks)
                if adjacent and union.get_area() < page_area * 0.8 and not contains_prose:
                    groups[first_index] = (union, first_items + second_items)
                    del groups[second_index]
                    changed = True
                    break
            if changed:
                break
    result = backgrounds + [items[0] if len(items) == 1 else
                            {"xref": -1, "bbox": tuple(rect), "kind": "composite artwork crop"}
                            for rect, items in groups]
    drawings = page.get_drawings()
    for cluster in page.cluster_drawings(drawings=drawings):
        rect = cluster & page.rect
        if min(rect.width, rect.height) < 36 or rect.get_area() >= page_area * 0.8:
            continue
        paths = [drawing for drawing in drawings if rect.intersects(drawing["rect"])]
        if sum(len(drawing["items"]) for drawing in paths) < 8:
            continue
        image_regions = [fitz.Rect(item["bbox"]) for item in occurrences]
        covered_by_image = any(region.get_area() < page_area * 0.8
                               and (rect & region).get_area() > rect.get_area() * 0.2
                               for region in image_regions)
        if covered_by_image:
            continue
        if any(block[6] == 0 and len(str(block[4])) > 200
               and rect.intersects(fitz.Rect(block[:4])) for block in blocks):
            continue
        if paths and all(all(item[0] in {"l", "re"} for item in drawing["items"]) for drawing in paths):
            continue
        result.append({"xref": -1, "bbox": tuple(rect), "kind": "vector artwork crop"})
    return result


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

    asset_links: list[str] = []
    extracted_assets: list[ExtractedAsset] = []
    seen_links_on_page: set[str] = set()

    raw_images = page.get_images(full=True) if extract_images else []
    masks = {info[0]: info[1] for info in raw_images}
    occurrences = page.get_image_info(xrefs=True) if extract_images else []
    text_blocks = page.get_text("blocks")
    if extract_images:
        occurrences = _artwork_regions(page, occurrences, text_blocks, use_softmask)
    inline_blocks = None
    skipped_count = 0

    for image_info in sorted(occurrences, key=lambda info: (info["bbox"][1], info["bbox"][0])):
        xref = image_info["xref"]
        smask = masks.get(xref, 0)
        source_rect = fitz.Rect(image_info["bbox"])
        primary_rect = source_rect & page.rect
        if primary_rect.is_empty or primary_rect.is_infinite:
            skipped_count += 1
            continue
        try:
            if xref == -1:
                rendered = page.get_pixmap(matrix=fitz.Matrix(dpi / 72, dpi / 72), clip=primary_rect,
                                           alpha=False, annots=False)
                extracted = {"image": rendered.tobytes("png"), "ext": "png",
                             "width": rendered.width, "height": rendered.height}
            elif xref:
                extracted = document.extract_image(xref)
            else:
                if inline_blocks is None:
                    inline_blocks = page.get_text("dict")["blocks"]
                extracted = next((block for block in inline_blocks
                                  if block["type"] == 1 and fitz.Rect(block["bbox"]) == source_rect), None)
        except (ValueError, RuntimeError):
            skipped_count += 1
            continue
        if not extracted or "image" not in extracted:
            skipped_count += 1
            continue

        width = int(extracted.get("width", 0))
        height = int(extracted.get("height", 0))
        if width <= 0 or height <= 0:
            skipped_count += 1
            continue

        processed = (_extract_image_bytes_with_transparency(document, xref, smask, extracted, use_softmask=use_softmask)
                     if xref > 0 else (extracted["image"], extracted.get("ext", "png"), False, width, height))
        if processed is None:
            skipped_count += 1
            if log_callback:
                log_callback(f"  [!] Page {page_number}: skipping unreadable artwork xref={xref}; continuing extraction.")
            continue
        image_data, extension, has_transparency, width, height = processed
        transform = fitz.Matrix(image_info.get("transform", (1, 0, 0, 1, 0, 0)))
        if xref != -1 and (source_rect != primary_rect or transform.b or transform.c or transform.a < 0 or transform.d < 0):
            rendered = _render_image_placement(image_data, transform, primary_rect, dpi,
                                               alpha=use_softmask and has_transparency)
            image_data, extension = rendered.tobytes("png"), "png"
            width, height, has_transparency = rendered.width, rendered.height, bool(rendered.alpha)

        digest = hashlib.sha256(image_data).hexdigest()
        image_path = seen_assets.get(digest)
        if image_path is None:
            image_path = asset_dir / f"image-{digest[:12]}.{extension}"
            image_path.write_bytes(image_data)
            seen_assets[digest] = image_path

        rel_link = f"assets/{asset_slug}/{image_path.name}"
        if rel_link not in seen_links_on_page:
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
            page_number=page_number,
            bbox=tuple(round(value, 1) for value in primary_rect),
            nearby_text=_nearby_text(primary_rect, text_blocks),
            preview_path=str(image_path.resolve()),
            source_kind=image_info.get("kind", "embedded image"),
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

    text = _extract_ordered_page_text(page, text_blocks)
    if log_callback:
        image_summary = (
            f"{len(extracted_assets)} visible image placement(s) (skipped {skipped_count} invalid/off-page image(s))"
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
