import math
import re
import zipfile
import zlib
from collections.abc import Iterator
from copy import deepcopy
from io import BytesIO
from pathlib import Path
from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from PIL import Image, UnidentifiedImageError
from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE, PP_PLACEHOLDER
from pptx.enum.text import MSO_AUTO_SIZE
from pptx.oxml.ns import qn
from pptx.presentation import Presentation as PptxPresentation
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

from tools.shared.safe_io import atomic_output, check_output, checked_path

_MAX_ARCHIVE_BYTES = 50 * 1024 * 1024
_MAX_ENTRIES = 3000
_MAX_UNCOMPRESSED_BYTES = 150 * 1024 * 1024
_MAX_IMAGE_BYTES = 25 * 1024 * 1024
_MAX_OPERATIONS = 100
_EMU_PER_INCH = 914400
_POINTS_PER_INCH = 72.0
_PREVIEW_CHARS = 160
_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".tif", ".tiff"}

_DEFAULT_MARGIN_LR_IN = 0.1
_DEFAULT_MARGIN_TB_IN = 0.05

_PLACEHOLDER_DEFAULT_PT = {
    PP_PLACEHOLDER.TITLE: 32.0,
    PP_PLACEHOLDER.CENTER_TITLE: 32.0,
    PP_PLACEHOLDER.VERTICAL_TITLE: 28.0,
    PP_PLACEHOLDER.SUBTITLE: 20.0,
    PP_PLACEHOLDER.FOOTER: 12.0,
    PP_PLACEHOLDER.SLIDE_NUMBER: 12.0,
    PP_PLACEHOLDER.DATE: 12.0,
    PP_PLACEHOLDER.HEADER: 12.0,
}


def _pptx_path(value: str, *, writable: bool = False) -> Path:
    path = checked_path(value, writable=writable)
    if path.suffix.lower() != ".pptx":
        raise ValueError("Expected a .pptx file. Convert legacy .ppt files to .pptx first.")
    return path


def _image_path(value: str) -> Path:
    path = checked_path(value, writable=False)
    if not path.is_file():
        raise FileNotFoundError(f"Image not found: {path}")
    if path.suffix.lower() not in _IMAGE_EXTENSIONS:
        raise ValueError(
            f"Unsupported image format '{path.suffix}'. Supported: {', '.join(sorted(_IMAGE_EXTENSIONS))}."
        )
    if path.stat().st_size > _MAX_IMAGE_BYTES:
        raise ValueError("Image exceeds the 25 MiB size limit.")
    return path


def _open_presentation(path: Path) -> tuple[PptxPresentation, int]:
    if not path.is_file():
        raise FileNotFoundError(f"Presentation not found: {path}")
    with path.open("rb") as stream:
        data = stream.read(_MAX_ARCHIVE_BYTES + 1)
    if len(data) > _MAX_ARCHIVE_BYTES:
        raise ValueError("PPTX exceeds the 50 MiB compressed size limit.")
    package = BytesIO(data)
    try:
        with zipfile.ZipFile(package) as archive:
            entries = archive.infolist()
            if len(entries) > _MAX_ENTRIES:
                raise ValueError("PPTX exceeds the 3,000 ZIP entry limit.")
            if sum(item.file_size for item in entries) > _MAX_UNCOMPRESSED_BYTES:
                raise ValueError("PPTX exceeds the 150 MiB uncompressed size limit.")
            if len(entries) != len(set(archive.namelist())):
                raise ValueError("Duplicate PPTX ZIP entries.")
            if any(item.flag_bits & 1 for item in entries):
                raise ValueError("Encrypted PPTX packages are unsupported.")
            if any(
                item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                for item in entries
            ):
                raise ValueError("Unsupported PPTX compression method.")
            if archive.testzip() is not None:
                raise ValueError("Corrupt PPTX ZIP entry.")
        package.seek(0)
        return Presentation(package), len(data)
    except (zipfile.BadZipFile, KeyError, SyntaxError, NotImplementedError, zlib.error) as exc:
        raise ValueError("Invalid .pptx ZIP package or PowerPoint presentation.") from exc


def _save_presentation(presentation: PptxPresentation, target: Path, overwrite: bool) -> int:
    with atomic_output(target, overwrite) as temporary:
        presentation.save(str(temporary))
        size = temporary.stat().st_size
    return size


def _emu_to_in(value: int | None) -> float:
    if not value:
        return 0.0
    return round(float(value) / _EMU_PER_INCH, 3)


def _format_aspect_ratio(width: int | None, height: int | None) -> str:
    if not width or not height:
        return "unknown"
    ratio = width / height
    if abs(ratio - 16 / 9) < 0.03:
        return "16:9"
    if abs(ratio - 4 / 3) < 0.03:
        return "4:3"
    if abs(ratio - 16 / 10) < 0.03:
        return "16:10"
    return f"{ratio:.2f}:1"


def _shape_type_name(shape: Any) -> str:
    try:
        return shape.shape_type.name
    except Exception:
        return str(getattr(shape, "shape_type", "UNKNOWN"))


def _placeholder_info(shape: Any) -> tuple[int | None, str | None, Any]:
    if not getattr(shape, "is_placeholder", False):
        return None, None, None
    try:
        fmt = shape.placeholder_format
        ptype = fmt.type
        pname = ptype.name if hasattr(ptype, "name") else str(ptype)
        return int(fmt.idx), pname, ptype
    except ValueError:
        return None, None, None


def _iter_shapes(shapes: Any, *, in_group: bool = False) -> Iterator[tuple[Any, bool]]:
    for shape in shapes:
        yield shape, in_group
        if getattr(shape, "shape_type", None) == MSO_SHAPE_TYPE.GROUP:
            yield from _iter_shapes(shape.shapes, in_group=True)


def _estimate_font_pt(shape: Any) -> float:
    sizes: list[float] = []
    if getattr(shape, "has_text_frame", False):
        for paragraph in shape.text_frame.paragraphs:
            if paragraph.font.size is not None:
                sizes.append(float(paragraph.font.size.pt))
            for run in paragraph.runs:
                if run.font.size is not None:
                    sizes.append(float(run.font.size.pt))
    if sizes:
        return round(sum(sizes) / len(sizes), 1)
    _, _, ptype = _placeholder_info(shape)
    if ptype in _PLACEHOLDER_DEFAULT_PT:
        return _PLACEHOLDER_DEFAULT_PT[ptype]
    return 18.0


def _shape_capacity(shape: Any) -> tuple[float, int, int, int]:
    """Return (font_pt, chars_per_line, max_lines, estimated_max_chars)."""
    font_pt = _estimate_font_pt(shape)
    width_in = float(shape.width or 0) / _EMU_PER_INCH
    height_in = float(shape.height or 0) / _EMU_PER_INCH
    margin_l = _DEFAULT_MARGIN_LR_IN
    margin_r = _DEFAULT_MARGIN_LR_IN
    margin_t = _DEFAULT_MARGIN_TB_IN
    margin_b = _DEFAULT_MARGIN_TB_IN
    if getattr(shape, "has_text_frame", False):
        tf = shape.text_frame
        if tf.margin_left is not None:
            margin_l = float(tf.margin_left) / _EMU_PER_INCH
        if tf.margin_right is not None:
            margin_r = float(tf.margin_right) / _EMU_PER_INCH
        if tf.margin_top is not None:
            margin_t = float(tf.margin_top) / _EMU_PER_INCH
        if tf.margin_bottom is not None:
            margin_b = float(tf.margin_bottom) / _EMU_PER_INCH

    usable_w_pt = max(0.2, width_in - margin_l - margin_r) * _POINTS_PER_INCH
    usable_h_pt = max(0.2, height_in - margin_t - margin_b) * _POINTS_PER_INCH
    chars_per_line = max(1, int(usable_w_pt / (0.55 * font_pt)))
    max_lines = max(1, int(usable_h_pt / (1.35 * font_pt)))
    estimated_max_chars = max(10, int(chars_per_line * max_lines * 0.85))
    return font_pt, chars_per_line, max_lines, estimated_max_chars


def _check_overflow(
    slide_index: int,
    shape: Any,
    paragraphs: list[str],
) -> dict[str, Any] | None:
    if not getattr(shape, "has_text_frame", False):
        return None
    if not shape.width or not shape.height:
        return None
    font_pt, chars_per_line, max_lines, estimated_max_chars = _shape_capacity(shape)
    total_chars = sum(len(text) for text in paragraphs)
    if total_chars == 0:
        return None
    estimated_lines = sum(
        max(1, math.ceil(max(1, len(text)) / chars_per_line))
        for text in paragraphs
    )
    if total_chars > estimated_max_chars or estimated_lines > max_lines:
        return {
            "slide_index": slide_index,
            "shape_id": shape.shape_id,
            "shape_name": shape.name,
            "text_chars": total_chars,
            "estimated_max_chars": estimated_max_chars,
            "estimated_lines": estimated_lines,
            "max_lines": max_lines,
            "estimated_font_pt": font_pt,
            "message": (
                f"Slide {slide_index} shape '{shape.name}' (id={shape.shape_id}) may overflow: "
                f"{total_chars} chars (~{estimated_lines} lines) vs estimated capacity "
                f"{estimated_max_chars} chars ({max_lines} lines at ~{font_pt}pt)."
            ),
        }
    return None


def _parse_slide_selection(
    slides: str | list[int] | None,
    total_slides: int,
) -> list[int]:
    if slides is None:
        return list(range(1, total_slides + 1))
    selected: list[int] = []
    seen: set[int] = set()

    def add_index(idx: int) -> None:
        if idx < 1 or idx > total_slides:
            raise ValueError(f"Slide index {idx} is out of range (1..{total_slides}).")
        if idx not in seen:
            seen.add(idx)
            selected.append(idx)

    if isinstance(slides, str):
        raw = slides.strip()
        if not raw:
            raise ValueError("slides filter must not be empty.")
        for token in raw.split(","):
            part = token.strip()
            if not part:
                raise ValueError(f"Invalid slides filter token in '{slides}'.")
            if "-" in part:
                bounds = part.split("-")
                if len(bounds) != 2 or not bounds[0].strip().isdigit() or not bounds[1].strip().isdigit():
                    raise ValueError(f"Invalid slide range '{part}'. Use format like '1,3-5'.")
                start, end = int(bounds[0].strip()), int(bounds[1].strip())
                if start > end:
                    raise ValueError(f"Invalid slide range '{part}': start > end.")
                for idx in range(start, end + 1):
                    add_index(idx)
            else:
                if not part.isdigit():
                    raise ValueError(f"Invalid slide index '{part}'.")
                add_index(int(part))
        return selected

    if isinstance(slides, list):
        if not slides:
            raise ValueError("slides list must not be empty.")
        for item in slides:
            if isinstance(item, bool) or not isinstance(item, int):
                raise ValueError("Each slide index must be an integer.")
            add_index(item)
        return selected

    raise ValueError("slides must be a range string (e.g. '1,3-5'), a list of integers, or null.")


def _truncate(text: str, limit: int = _PREVIEW_CHARS) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def _slide_notes_text(slide: Any) -> str:
    if not slide.has_notes_slide:
        return ""
    tf = slide.notes_slide.notes_text_frame
    if tf is None:
        return ""
    return tf.text or ""


def _resolve_slide(presentation: PptxPresentation, slide_index: int) -> Any:
    total = len(presentation.slides)
    if slide_index < 1 or slide_index > total:
        raise ValueError(f"slide_index {slide_index} is out of range (1..{total}).")
    return presentation.slides[slide_index - 1]


def _resolve_shape(
    slide: Any,
    slide_index: int,
    shape_id: int | None,
    placeholder_idx: int | None,
) -> Any:
    if shape_id is None and placeholder_idx is None:
        raise ValueError("Specify either shape_id or placeholder_idx.")
    for shape, _ in _iter_shapes(slide.shapes):
        if shape_id is not None and shape.shape_id == shape_id:
            return shape
        if placeholder_idx is not None:
            p_idx, _, _ = _placeholder_info(shape)
            if p_idx == placeholder_idx:
                return shape
    available_ids = [shape.shape_id for shape, _ in _iter_shapes(slide.shapes)]
    available_placeholders = [
        p_idx
        for shape, _ in _iter_shapes(slide.shapes)
        for p_idx in (_placeholder_info(shape)[0],)
        if p_idx is not None
    ]
    raise ValueError(
        f"Target shape not found on slide {slide_index} "
        f"(shape_id={shape_id}, placeholder_idx={placeholder_idx}). "
        f"Available shape_ids={available_ids}, placeholder_idxs={available_placeholders}."
    )


def _as_rpr(element: Any) -> Any:
    if element is None:
        return None
    cloned = deepcopy(element)
    if cloned.tag != qn("a:rPr"):
        cloned.tag = qn("a:rPr")
    return cloned


def _capture_paragraph_rpr(paragraph: Any) -> Any:
    for run in paragraph.runs:
        rpr = run._r.find(qn("a:rPr"))
        if rpr is not None:
            return _as_rpr(rpr)
    ppr = paragraph._p.find(qn("a:pPr"))
    if ppr is not None:
        def_rpr = ppr.find(qn("a:defRPr"))
        if def_rpr is not None:
            return _as_rpr(def_rpr)
    end_rpr = paragraph._p.find(qn("a:endParaRPr"))
    if end_rpr is not None:
        return _as_rpr(end_rpr)
    return None


def _clear_paragraph_content(paragraph: Any) -> None:
    removable = {qn("a:r"), qn("a:br"), qn("a:fld")}
    for child in list(paragraph._p):
        if child.tag in removable:
            paragraph._p.remove(child)


def _apply_rpr(run: Any, template_rpr: Any) -> None:
    if template_rpr is None:
        return
    existing = run._r.find(qn("a:rPr"))
    if existing is not None:
        run._r.remove(existing)
    run._r.insert(0, deepcopy(template_rpr))


def _set_text_frame_paragraphs(
    text_frame: Any,
    items: list[tuple[str, int | None]],
    *,
    auto_fit: bool,
) -> None:
    existing_paragraphs = list(text_frame.paragraphs)
    first_p = existing_paragraphs[0]
    first_ppr = first_p._p.find(qn("a:pPr"))
    template_ppr = deepcopy(first_ppr) if first_ppr is not None else None
    template_rpr = _capture_paragraph_rpr(first_p)

    if not items:
        items = [("", None)]

    for idx, (text, level) in enumerate(items):
        if idx < len(existing_paragraphs):
            paragraph = existing_paragraphs[idx]
            captured_rpr = _capture_paragraph_rpr(paragraph)
            run_rpr = captured_rpr if captured_rpr is not None else template_rpr
            _clear_paragraph_content(paragraph)
        else:
            paragraph = text_frame.add_paragraph()
            if template_ppr is not None:
                old_ppr = paragraph._p.find(qn("a:pPr"))
                if old_ppr is not None:
                    paragraph._p.remove(old_ppr)
                paragraph._p.insert(0, deepcopy(template_ppr))
            run_rpr = template_rpr

        run = paragraph.add_run()
        run.text = text
        _apply_rpr(run, run_rpr)
        if level is not None:
            paragraph.level = level

    for extra in existing_paragraphs[len(items) :]:
        parent = extra._p.getparent()
        if parent is not None:
            parent.remove(extra._p)

    text_frame.word_wrap = True
    if auto_fit:
        text_frame.auto_size = MSO_AUTO_SIZE.TEXT_TO_FIT_SHAPE


def _replace_in_paragraph(
    paragraph: Any,
    find: str,
    replace: str,
    case_sensitive: bool,
) -> int:
    runs = list(paragraph.runs)
    if not runs:
        return 0
    full_text = "".join(run.text for run in runs)
    flags = 0 if case_sensitive else re.IGNORECASE
    matches = list(re.finditer(re.escape(find), full_text, flags))
    if not matches:
        return 0

    spans: list[tuple[int, int, Any]] = []
    cursor = 0
    for run in runs:
        length = len(run.text)
        spans.append((cursor, cursor + length, run))
        cursor += length

    for match in reversed(matches):
        m_start, m_end = match.span()
        intersecting = [
            (r_start, r_end, run)
            for r_start, r_end, run in spans
            if r_end > m_start and r_start < m_end
        ]
        if not intersecting:
            continue
        first_start, first_end, first_run = intersecting[0]
        last_start, last_end, last_run = intersecting[-1]
        prefix = first_run.text[: m_start - first_start]
        suffix = last_run.text[m_end - last_start :]
        if first_run is last_run:
            first_run.text = prefix + replace + suffix
        else:
            first_run.text = prefix + replace
            for _, _, middle_run in intersecting[1:-1]:
                middle_run.text = ""
            last_run.text = suffix

    return len(matches)


def _positive_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{field_name} must be an integer >= 1.")
    return value


def _non_negative_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field_name} must be an integer >= 0.")
    return value


class ParagraphSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str
    level: int | None = None

    @field_validator("level")
    @classmethod
    def _validate_level(cls, value: int | None) -> int | None:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 8:
            raise ValueError("paragraph level must be an integer between 0 and 8.")
        return value


class AddSlideOp(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["add_slide"]
    layout_index: int | None = None
    layout_name: str | None = None

    @model_validator(mode="after")
    def _validate_layout_selector(self) -> "AddSlideOp":
        if self.layout_index is None and not (self.layout_name and self.layout_name.strip()):
            raise ValueError("add_slide requires layout_index or layout_name.")
        if self.layout_index is not None:
            _non_negative_int(self.layout_index, "layout_index")
        return self


class SetTextOp(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["set_text"]
    slide_index: int
    shape_id: int | None = None
    placeholder_idx: int | None = None
    paragraphs: str | list[str | ParagraphSpec]
    auto_fit: bool | None = None

    @model_validator(mode="after")
    def _validate_target(self) -> "SetTextOp":
        _positive_int(self.slide_index, "slide_index")
        if self.shape_id is None and self.placeholder_idx is None:
            raise ValueError("set_text requires shape_id or placeholder_idx.")
        return self


class ReplaceTextOp(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["replace_text"]
    find: str
    replace: str
    slide_index: int | None = None
    case_sensitive: bool = True
    include_tables: bool = True
    include_notes: bool = False

    @model_validator(mode="after")
    def _validate_fields(self) -> "ReplaceTextOp":
        if not self.find:
            raise ValueError("replace_text 'find' must not be empty.")
        if self.slide_index is not None:
            _positive_int(self.slide_index, "slide_index")
        return self


class TableCellUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    row: int
    col: int
    text: str

    @model_validator(mode="after")
    def _validate_coords(self) -> "TableCellUpdate":
        _non_negative_int(self.row, "row")
        _non_negative_int(self.col, "col")
        return self


class SetTableOp(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["set_table"]
    slide_index: int
    shape_id: int
    cells: list[TableCellUpdate]

    @model_validator(mode="after")
    def _validate_table(self) -> "SetTableOp":
        _positive_int(self.slide_index, "slide_index")
        if not self.cells:
            raise ValueError("set_table requires at least one cell update.")
        return self


class InsertImageOp(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["insert_image"]
    slide_index: int
    image_path: str
    shape_id: int | None = None
    placeholder_idx: int | None = None
    left_in: float | None = None
    top_in: float | None = None
    width_in: float | None = None
    height_in: float | None = None
    replace_shape: bool = False

    @model_validator(mode="after")
    def _validate_box(self) -> "InsertImageOp":
        _positive_int(self.slide_index, "slide_index")
        has_shape = self.shape_id is not None or self.placeholder_idx is not None
        coords = (self.left_in, self.top_in, self.width_in, self.height_in)
        has_any_coord = any(value is not None for value in coords)
        has_all_coords = all(value is not None for value in coords)
        if not has_shape and not has_all_coords:
            raise ValueError(
                "insert_image requires either shape_id/placeholder_idx or all of "
                "left_in, top_in, width_in, height_in."
            )
        if has_any_coord and not has_all_coords:
            raise ValueError("Provide all four coordinates (left_in, top_in, width_in, height_in) together.")
        if has_all_coords and (self.width_in <= 0 or self.height_in <= 0):
            raise ValueError("width_in and height_in must be > 0.")
        return self


class SetNotesOp(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["set_notes"]
    slide_index: int
    text: str

    @model_validator(mode="after")
    def _validate_slide(self) -> "SetNotesOp":
        _positive_int(self.slide_index, "slide_index")
        return self


class DeleteSlideOp(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["delete_slide"]
    slide_index: int

    @model_validator(mode="after")
    def _validate_slide(self) -> "DeleteSlideOp":
        _positive_int(self.slide_index, "slide_index")
        return self


class ReorderSlidesOp(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["reorder_slides"]
    order: list[int]

    @model_validator(mode="after")
    def _validate_order(self) -> "ReorderSlidesOp":
        if not self.order:
            raise ValueError("reorder_slides order must not be empty.")
        for item in self.order:
            _positive_int(item, "order item")
        return self


_Operation = Annotated[
    AddSlideOp
    | SetTextOp
    | ReplaceTextOp
    | SetTableOp
    | InsertImageOp
    | SetNotesOp
    | DeleteSlideOp
    | ReorderSlidesOp,
    Field(discriminator="op"),
]
_OPERATION_LIST = TypeAdapter(list[_Operation])


def _normalize_paragraphs(paragraphs: str | list[str | ParagraphSpec]) -> list[tuple[str, int | None]]:
    if isinstance(paragraphs, str):
        lines = paragraphs.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        return [(line, None) for line in lines]
    result: list[tuple[str, int | None]] = []
    for item in paragraphs:
        if isinstance(item, str):
            result.append((item, None))
        else:
            result.append((item.text, item.level))
    return result


def inspect_pptx(
    file_path: str,
    include_layouts: bool = True,
    max_slides: int = 50,
) -> dict[str, Any]:
    """Inspect a PowerPoint (.pptx) template or deck: slide dimensions, layouts, placeholders, shape boxes and capacity estimates."""
    if not isinstance(include_layouts, bool):
        raise ValueError("include_layouts must be a boolean.")
    if isinstance(max_slides, bool) or not isinstance(max_slides, int) or not 1 <= max_slides <= 500:
        raise ValueError("max_slides must be an integer between 1 and 500.")

    path = _pptx_path(file_path, writable=False)
    presentation, size_bytes = _open_presentation(path)

    layouts_info: list[dict[str, Any]] = []
    if include_layouts:
        for idx, layout in enumerate(presentation.slide_layouts):
            placeholders = []
            for ph in layout.placeholders:
                p_idx, p_type, _ = _placeholder_info(ph)
                placeholders.append(
                    {
                        "placeholder_idx": p_idx,
                        "placeholder_type": p_type,
                        "name": ph.name,
                        "left_in": _emu_to_in(ph.left),
                        "top_in": _emu_to_in(ph.top),
                        "width_in": _emu_to_in(ph.width),
                        "height_in": _emu_to_in(ph.height),
                    }
                )
            layouts_info.append(
                {
                    "layout_index": idx,
                    "name": layout.name,
                    "placeholders": placeholders,
                }
            )

    slides_info: list[dict[str, Any]] = []
    total_slides = len(presentation.slides)
    for slide_index, slide in enumerate(presentation.slides, start=1):
        if slide_index > max_slides:
            break
        shapes_info: list[dict[str, Any]] = []
        for shape, in_group in _iter_shapes(slide.shapes):
            p_idx, p_type, _ = _placeholder_info(shape)
            has_text = bool(getattr(shape, "has_text_frame", False))
            has_table = bool(getattr(shape, "has_table", False))
            text_preview = ""
            estimated_font_pt: float | None = None
            estimated_max_chars: int | None = None
            if has_text:
                text_preview = _truncate(shape.text_frame.text)
                font_pt, _, _, max_chars = _shape_capacity(shape)
                estimated_font_pt = font_pt
                estimated_max_chars = max_chars
            table_shape = None
            if has_table:
                table_shape = {
                    "rows": len(shape.table.rows),
                    "cols": len(shape.table.columns),
                }
            entry: dict[str, Any] = {
                "shape_id": shape.shape_id,
                "name": shape.name,
                "shape_type": _shape_type_name(shape),
                "placeholder_idx": p_idx,
                "placeholder_type": p_type,
                "left_in": _emu_to_in(shape.left),
                "top_in": _emu_to_in(shape.top),
                "width_in": _emu_to_in(shape.width),
                "height_in": _emu_to_in(shape.height),
                "has_text_frame": has_text,
                "has_table": has_table,
                "table_shape": table_shape,
                "text_preview": text_preview,
                "estimated_font_pt": estimated_font_pt,
                "estimated_max_chars": estimated_max_chars,
            }
            if in_group:
                entry["in_group"] = True
            shapes_info.append(entry)

        notes = _slide_notes_text(slide)
        slides_info.append(
            {
                "slide_index": slide_index,
                "layout_name": slide.slide_layout.name,
                "has_notes": bool(notes.strip()),
                "notes_preview": _truncate(notes) if notes.strip() else "",
                "shapes": shapes_info,
            }
        )

    result: dict[str, Any] = {
        "path": str(path),
        "size_bytes": size_bytes,
        "slide_width_in": _emu_to_in(presentation.slide_width),
        "slide_height_in": _emu_to_in(presentation.slide_height),
        "aspect_ratio": _format_aspect_ratio(presentation.slide_width, presentation.slide_height),
        "slide_count": total_slides,
        "inspected_slides": len(slides_info),
        "truncated": total_slides > max_slides,
        "slides": slides_info,
    }
    if include_layouts:
        result["slide_layouts"] = layouts_info
    return result


def read_pptx(
    file_path: str,
    slides: str | list[int] | None = None,
) -> dict[str, Any]:
    """Read text paragraphs (with indent levels), tables, and speaker notes from a .pptx deck, optionally filtered by slide range (e.g. '1,3-5')."""
    path = _pptx_path(file_path, writable=False)
    presentation, _ = _open_presentation(path)
    total_slides = len(presentation.slides)
    indices = _parse_slide_selection(slides, total_slides) if total_slides > 0 else []
    if total_slides == 0 and slides is not None:
        raise ValueError("Presentation has 0 slides.")

    output_slides: list[dict[str, Any]] = []
    for slide_index in indices:
        slide = presentation.slides[slide_index - 1]
        shapes_data: list[dict[str, Any]] = []
        for shape, in_group in _iter_shapes(slide.shapes):
            has_text = bool(getattr(shape, "has_text_frame", False))
            has_table = bool(getattr(shape, "has_table", False))
            if not has_text and not has_table:
                continue
            p_idx, _, _ = _placeholder_info(shape)
            item: dict[str, Any] = {
                "shape_id": shape.shape_id,
                "name": shape.name,
                "placeholder_idx": p_idx,
            }
            if in_group:
                item["in_group"] = True
            if has_text:
                item["paragraphs"] = [
                    {"text": p.text, "level": int(p.level or 0)}
                    for p in shape.text_frame.paragraphs
                ]
            if has_table:
                item["table"] = [
                    [cell.text for cell in row.cells]
                    for row in shape.table.rows
                ]
            shapes_data.append(item)

        output_slides.append(
            {
                "slide_index": slide_index,
                "layout_name": slide.slide_layout.name,
                "shapes": shapes_data,
                "speaker_notes": _slide_notes_text(slide),
            }
        )

    return {
        "path": str(path),
        "slide_count": total_slides,
        "read_slides": len(output_slides),
        "slides": output_slides,
    }


def _resolve_layout(presentation: PptxPresentation, op: AddSlideOp) -> Any:
    layouts = presentation.slide_layouts
    if op.layout_index is not None:
        if op.layout_index >= len(layouts):
            raise ValueError(
                f"layout_index {op.layout_index} is out of range (0..{len(layouts) - 1})."
            )
        return layouts[op.layout_index]
    wanted = (op.layout_name or "").strip().casefold()
    for layout in layouts:
        if layout.name.strip().casefold() == wanted:
            return layout
    available = [layout.name for layout in layouts]
    raise ValueError(f"Slide layout '{op.layout_name}' not found. Available layouts: {available}")


def _read_image_size(path: Path) -> tuple[int, int]:
    try:
        with Image.open(path) as img:
            width, height = img.size
            img.verify()
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ValueError(f"Invalid or corrupt image file: {path}") from exc
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid image dimensions ({width}x{height}): {path}")
    return width, height


def edit_pptx(
    source_path: str,
    output_path: str,
    operations: list[dict[str, Any]],
    overwrite: bool = False,
    auto_fit_text: bool = True,
    confirm: bool = False,
) -> dict[str, Any]:
    """Preview (confirm=false) or apply (confirm=true) non-destructive edits to a .pptx copy while preserving template styles, fitting images proportionally, and checking for text overflow."""
    if not isinstance(confirm, bool):
        raise ValueError("confirm must be a boolean.")
    if not isinstance(auto_fit_text, bool):
        raise ValueError("auto_fit_text must be a boolean.")
    if not isinstance(operations, list) or not operations:
        raise ValueError("operations must be a non-empty list.")
    if len(operations) > _MAX_OPERATIONS:
        raise ValueError(f"operations exceeds the {_MAX_OPERATIONS}-operation limit.")

    source = _pptx_path(source_path, writable=False)
    target = _pptx_path(output_path, writable=True)
    check_output(target, overwrite)

    validated = _OPERATION_LIST.validate_python(operations)
    presentation, _ = _open_presentation(source)
    initial_count = len(presentation.slides)

    operations_summary: list[dict[str, Any]] = []
    overflow_warnings: list[dict[str, Any]] = []

    for step_idx, op in enumerate(validated, start=1):
        if isinstance(op, AddSlideOp):
            layout = _resolve_layout(presentation, op)
            presentation.slides.add_slide(layout)
            new_index = len(presentation.slides)
            operations_summary.append(
                {
                    "step": step_idx,
                    "op": op.op,
                    "slide_index": new_index,
                    "layout_name": layout.name,
                }
            )

        elif isinstance(op, SetTextOp):
            slide = _resolve_slide(presentation, op.slide_index)
            shape = _resolve_shape(slide, op.slide_index, op.shape_id, op.placeholder_idx)
            if not getattr(shape, "has_text_frame", False):
                raise ValueError(
                    f"Shape id={shape.shape_id} ('{shape.name}') on slide {op.slide_index} has no text frame."
                )
            items = _normalize_paragraphs(op.paragraphs)
            effective_autofit = auto_fit_text if op.auto_fit is None else op.auto_fit
            _set_text_frame_paragraphs(shape.text_frame, items, auto_fit=effective_autofit)
            warning = _check_overflow(op.slide_index, shape, [text for text, _ in items])
            if warning:
                overflow_warnings.append(warning)
            operations_summary.append(
                {
                    "step": step_idx,
                    "op": op.op,
                    "slide_index": op.slide_index,
                    "shape_id": shape.shape_id,
                    "paragraph_count": len(items),
                    "auto_fit": effective_autofit,
                }
            )

        elif isinstance(op, ReplaceTextOp):
            slide_indices = (
                [op.slide_index]
                if op.slide_index is not None
                else list(range(1, len(presentation.slides) + 1))
            )
            replacements = 0
            for s_idx in slide_indices:
                slide = _resolve_slide(presentation, s_idx)
                for shape, _ in _iter_shapes(slide.shapes):
                    if getattr(shape, "has_text_frame", False):
                        shape_hits = 0
                        for paragraph in shape.text_frame.paragraphs:
                            shape_hits += _replace_in_paragraph(
                                paragraph, op.find, op.replace, op.case_sensitive
                            )
                        if shape_hits:
                            replacements += shape_hits
                            warning = _check_overflow(
                                s_idx,
                                shape,
                                [p.text for p in shape.text_frame.paragraphs],
                            )
                            if warning:
                                overflow_warnings.append(warning)
                    if op.include_tables and getattr(shape, "has_table", False):
                        for row in shape.table.rows:
                            for cell in row.cells:
                                for paragraph in cell.text_frame.paragraphs:
                                    replacements += _replace_in_paragraph(
                                        paragraph, op.find, op.replace, op.case_sensitive
                                    )
                if op.include_notes and slide.has_notes_slide:
                    notes_tf = slide.notes_slide.notes_text_frame
                    if notes_tf is not None:
                        for paragraph in notes_tf.paragraphs:
                            replacements += _replace_in_paragraph(
                                paragraph, op.find, op.replace, op.case_sensitive
                            )
            operations_summary.append(
                {
                    "step": step_idx,
                    "op": op.op,
                    "find": op.find,
                    "replacements": replacements,
                }
            )

        elif isinstance(op, SetTableOp):
            slide = _resolve_slide(presentation, op.slide_index)
            shape = _resolve_shape(slide, op.slide_index, op.shape_id, None)
            if not getattr(shape, "has_table", False):
                raise ValueError(
                    f"Shape id={shape.shape_id} ('{shape.name}') on slide {op.slide_index} is not a table."
                )
            table = shape.table
            row_count = len(table.rows)
            col_count = len(table.columns)
            for cell_update in op.cells:
                if cell_update.row >= row_count or cell_update.col >= col_count:
                    raise ValueError(
                        f"Cell ({cell_update.row}, {cell_update.col}) out of bounds for "
                        f"{row_count}x{col_count} table on slide {op.slide_index}."
                    )
                cell = table.cell(cell_update.row, cell_update.col)
                items = _normalize_paragraphs(cell_update.text)
                _set_text_frame_paragraphs(cell.text_frame, items, auto_fit=False)
            operations_summary.append(
                {
                    "step": step_idx,
                    "op": op.op,
                    "slide_index": op.slide_index,
                    "shape_id": shape.shape_id,
                    "updated_cells": len(op.cells),
                }
            )

        elif isinstance(op, InsertImageOp):
            slide = _resolve_slide(presentation, op.slide_index)
            img_path = _image_path(op.image_path)
            img_w, img_h = _read_image_size(img_path)
            target_shape = None
            if op.shape_id is not None or op.placeholder_idx is not None:
                target_shape = _resolve_shape(slide, op.slide_index, op.shape_id, op.placeholder_idx)
                box_left = int(target_shape.left)
                box_top = int(target_shape.top)
                box_w = int(target_shape.width)
                box_h = int(target_shape.height)
            else:
                box_left = int(round(op.left_in * _EMU_PER_INCH))
                box_top = int(round(op.top_in * _EMU_PER_INCH))
                box_w = int(round(op.width_in * _EMU_PER_INCH))
                box_h = int(round(op.height_in * _EMU_PER_INCH))
            if box_w <= 0 or box_h <= 0:
                raise ValueError(f"Target image box on slide {op.slide_index} has zero area.")

            scale = min(box_w / img_w, box_h / img_h)
            final_w = max(1, int(round(img_w * scale)))
            final_h = max(1, int(round(img_h * scale)))
            final_left = int(box_left + (box_w - final_w) // 2)
            final_top = int(box_top + (box_h - final_h) // 2)

            picture = slide.shapes.add_picture(
                str(img_path),
                final_left,
                final_top,
                width=final_w,
                height=final_h,
            )
            if op.replace_shape and target_shape is not None:
                parent = target_shape._element.getparent()
                if parent is not None:
                    parent.remove(target_shape._element)
            operations_summary.append(
                {
                    "step": step_idx,
                    "op": op.op,
                    "slide_index": op.slide_index,
                    "image_path": str(img_path),
                    "picture_shape_id": picture.shape_id,
                    "left_in": _emu_to_in(final_left),
                    "top_in": _emu_to_in(final_top),
                    "width_in": _emu_to_in(final_w),
                    "height_in": _emu_to_in(final_h),
                }
            )

        elif isinstance(op, SetNotesOp):
            slide = _resolve_slide(presentation, op.slide_index)
            notes_tf = slide.notes_slide.notes_text_frame
            if notes_tf is None:
                raise ValueError(f"Notes text frame unavailable on slide {op.slide_index}.")
            items = _normalize_paragraphs(op.text)
            _set_text_frame_paragraphs(notes_tf, items, auto_fit=False)
            operations_summary.append(
                {
                    "step": step_idx,
                    "op": op.op,
                    "slide_index": op.slide_index,
                    "notes_chars": len(op.text),
                }
            )

        elif isinstance(op, DeleteSlideOp):
            _resolve_slide(presentation, op.slide_index)
            sld_id_lst = presentation.slides._sldIdLst
            sld_id = sld_id_lst[op.slide_index - 1]
            r_id = sld_id.rId
            presentation.part.drop_rel(r_id)
            sld_id_lst.remove(sld_id)
            operations_summary.append(
                {
                    "step": step_idx,
                    "op": op.op,
                    "deleted_slide_index": op.slide_index,
                }
            )

        elif isinstance(op, ReorderSlidesOp):
            total = len(presentation.slides)
            if sorted(op.order) != list(range(1, total + 1)):
                raise ValueError(
                    f"reorder_slides order must be a permutation of 1..{total}, got {op.order}."
                )
            sld_id_lst = presentation.slides._sldIdLst
            elements = list(sld_id_lst)
            reordered = [elements[idx - 1] for idx in op.order]
            for element in elements:
                sld_id_lst.remove(element)
            for element in reordered:
                sld_id_lst.append(element)
            operations_summary.append(
                {
                    "step": step_idx,
                    "op": op.op,
                    "order": op.order,
                }
            )

    if not confirm:
        return {
            "applied": False,
            "preview": True,
            "source_path": str(source),
            "output_path": str(target),
            "initial_slide_count": initial_count,
            "final_slide_count": len(presentation.slides),
            "operations_summary": operations_summary,
            "overflow_warnings": overflow_warnings,
            "next_step": "Repeat edit_pptx with confirm=true to write the output file.",
        }

    size_bytes = _save_presentation(presentation, target, overwrite)
    return {
        "applied": True,
        "preview": False,
        "source_path": str(source),
        "output_path": str(target),
        "size_bytes": size_bytes,
        "initial_slide_count": initial_count,
        "final_slide_count": len(presentation.slides),
        "operations_summary": operations_summary,
        "overflow_warnings": overflow_warnings,
    }


def register_pptx_tools(mcp: FastMCP) -> None:
    from tools.shared.annotations import READ_ONLY_LOCAL, WRITE_DESTRUCTIVE_LOCAL

    mcp.tool(description=inspect_pptx.__doc__, annotations=READ_ONLY_LOCAL)(inspect_pptx)
    mcp.tool(description=read_pptx.__doc__, annotations=READ_ONLY_LOCAL)(read_pptx)
    mcp.tool(
        description=(
            "Preview (confirm=false) or apply (confirm=true) structured edits to a .pptx copy: "
            "add_slide, set_text (preserves template run styles + normAutofit), replace_text "
            "(handles cross-run placeholders), set_table, insert_image (fits proportionally), "
            "set_notes, delete_slide, and reorder_slides."
        ),
        annotations=WRITE_DESTRUCTIVE_LOCAL,
    )(edit_pptx)
