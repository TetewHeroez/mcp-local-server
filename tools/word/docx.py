import re
import zipfile
import zlib
from bisect import bisect_right
from collections import Counter
from collections.abc import Callable, Iterator
from copy import deepcopy
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Annotated, Any, Literal

from docx import Document
from docx.document import Document as WordDocument
from docx.enum.section import WD_ORIENT
from docx.enum.style import WD_STYLE_TYPE
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK
from docx.image.exceptions import InvalidImageStreamError, UnexpectedEndOfFileError, UnrecognizedImageError
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import qn
from docx.section import Section
from docx.shape import InlineShape
from docx.shared import Cm, Inches, Pt, RGBColor
from docx.styles.style import ParagraphStyle
from docx.table import Table, _Cell, _Row
from docx.text.font import Font
from docx.text.paragraph import Paragraph
from docx.text.run import Run
from fastmcp import FastMCP
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

from tools.shared.safe_io import atomic_output, check_output, checked_path

_MAX_ARCHIVE_BYTES = 25 * 1024 * 1024
_MAX_ENTRIES = 2000
_MAX_UNCOMPRESSED_BYTES = 100 * 1024 * 1024
_MAX_CHANGES = 50
_DEFAULT_FONT_NAME = "Times New Roman"
_FONT_THEME_ATTRIBUTES = {
    qn(f"w:{name}") for name in ("asciiTheme", "hAnsiTheme", "cstheme", "csTheme", "eastAsiaTheme")
}
_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".tif", ".tiff"}
_ALIGNMENT = {
    "left": WD_ALIGN_PARAGRAPH.LEFT,
    "center": WD_ALIGN_PARAGRAPH.CENTER,
    "right": WD_ALIGN_PARAGRAPH.RIGHT,
    "justify": WD_ALIGN_PARAGRAPH.JUSTIFY,
}
_ALIGNMENT_NAMES = {value: name for name, value in _ALIGNMENT.items()}
_TABLE_ALIGNMENT = {
    "left": WD_TABLE_ALIGNMENT.LEFT,
    "center": WD_TABLE_ALIGNMENT.CENTER,
    "right": WD_TABLE_ALIGNMENT.RIGHT,
}
_VERTICAL_ALIGNMENT = {
    "top": WD_CELL_VERTICAL_ALIGNMENT.TOP,
    "center": WD_CELL_VERTICAL_ALIGNMENT.CENTER,
    "bottom": WD_CELL_VERTICAL_ALIGNMENT.BOTTOM,
}
_PAPER_SIZES = {"A4": (21.0, 29.7), "Letter": (21.59, 27.94)}
_MARGIN_SIDES = ("top", "bottom", "left", "right")


def _docx_path(value: str, *, writable: bool = False) -> Path:
    path = checked_path(value, writable=writable)
    if path.suffix.lower() != ".docx":
        raise ValueError("Expected a .docx file. Convert legacy .doc files to .docx first.")
    return path


def _open_document(path: Path) -> tuple[WordDocument, int]:
    if not path.is_file():
        raise FileNotFoundError(f"Document not found: {path}")
    # Parse the exact bytes checked below, even if the path is replaced concurrently.
    with path.open("rb") as stream:
        data = stream.read(_MAX_ARCHIVE_BYTES + 1)
    if len(data) > _MAX_ARCHIVE_BYTES:
        raise ValueError("DOCX exceeds the 25 MiB compressed size limit.")
    package = BytesIO(data)
    try:
        with zipfile.ZipFile(package) as archive:
            entries = archive.infolist()
            if len(entries) > _MAX_ENTRIES:
                raise ValueError("DOCX exceeds the 2,000 ZIP entry limit.")
            if sum(item.file_size for item in entries) > _MAX_UNCOMPRESSED_BYTES:
                raise ValueError("DOCX exceeds the 100 MiB uncompressed size limit.")
            if len(entries) != len(set(archive.namelist())):
                raise ValueError("Duplicate DOCX ZIP entries.")
            if any(item.flag_bits & 1 for item in entries):
                raise ValueError("Encrypted DOCX packages are unsupported.")
            if any(item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED) for item in entries):
                raise ValueError("Unsupported DOCX compression method.")
            if archive.testzip() is not None:
                raise ValueError("Corrupt DOCX ZIP entry.")
        package.seek(0)
        return Document(package), len(data)
    except (zipfile.BadZipFile, KeyError, SyntaxError, NotImplementedError, zlib.error) as exc:
        raise ValueError("Invalid .docx ZIP package or Word document.") from exc


def _save_document(document: WordDocument, target: Path, overwrite: bool) -> int:
    with atomic_output(target, overwrite) as temporary:
        document.save(str(temporary))
        size = temporary.stat().st_size
    return size


def _row_cells(row: _Row, cols: int) -> tuple[_Cell, ...]:
    # Bound expansion before python-docx repeats a horizontally merged cell.
    if not 1 <= cols <= 63 or sum(tc.grid_span for tc in row._tr.tc_lst) > cols:
        raise ValueError("Invalid Word table grid.")
    return row.cells


def _story_blocks(container):
    # python-docx omits block-level content controls from iter_inner_content().
    root = container.element.body if isinstance(container, WordDocument) else container._element

    def blocks(parent):
        for child in parent:
            if child.tag == qn("w:p"):
                yield Paragraph(child, container)
            elif child.tag == qn("w:tbl"):
                yield Table(child, container)
            elif child.tag == qn("w:sdt"):
                content = child.find(qn("w:sdtContent"))
                if content is not None:
                    yield from blocks(content)

    yield from blocks(root)


def _protected_elements(paragraph: Paragraph) -> list[str]:
    p = paragraph._p
    result = []
    if next(p.iterancestors(qn("w:sdt")), None) is not None or p.find(".//" + qn("w:sdt")) is not None:
        result.append("sdt")
    if next(p.iter(qn("w:fldChar"), qn("w:fldSimple")), None) is not None:
        result.append("field")
    if next(p.iter(qn("m:oMath"), qn("m:oMathPara")), None) is not None:
        result.append("equation")
    return result


def _story_paragraphs(container, include_tables: bool) -> Iterator[Paragraph]:
    for block in _story_blocks(container):
        if isinstance(block, Paragraph):
            yield block
        elif include_tables:
            seen = set()
            for row in block.rows:
                for cell in _row_cells(row, len(block.columns)):
                    if cell._tc not in seen:
                        seen.add(cell._tc)
                        yield from _story_paragraphs(cell, True)


def _section_stories(document: WordDocument):
    # Accessing paragraphs on an undefined header creates an empty part. Resolve
    # inheritance explicitly so reading and replacing never create new parts.
    stories = {}
    for section in document.sections:
        for name in (
            "header", "footer", "first_page_header", "first_page_footer",
            "even_page_header", "even_page_footer",
        ):
            story = getattr(section, name)
            if not story.is_linked_to_previous:
                stories[name] = story
        yield stories.copy()


class _ReadBudget:
    def __init__(self, max_chars: int):
        self.remaining = max_chars
        self.truncated = False
        # Bound structural overhead even for documents full of empty paragraphs or cells.
        self.items_left = 2000

    def take(self, text: str) -> str:
        value = text[:self.remaining]
        self.remaining -= len(value)
        self.items_left -= 1
        if len(value) < len(text):
            self.truncated = True
        return value

    def full(self) -> bool:
        if self.remaining <= 0 or self.items_left <= 0:
            self.truncated = True
            return True
        return False


def _paragraph_alignment(paragraph: Paragraph, style: ParagraphStyle | None) -> str | None:
    alignment = paragraph.alignment
    seen = set()
    while alignment is None and style is not None and style.style_id not in seen:
        seen.add(style.style_id)
        alignment = style.paragraph_format.alignment
        style = style.base_style
    return _ALIGNMENT_NAMES.get(alignment)


def _page_setup(section: Section) -> dict[str, Any]:
    def cm(value):
        return round(value.cm, 2) if value is not None else None

    width, height = cm(section.page_width), cm(section.page_height)
    paper = None
    if width is not None and height is not None:
        # Word stores dimensions in integer twips, which can round by 0.01 cm.
        short, long = sorted((width, height))
        for name, (w, h) in _PAPER_SIZES.items():
            if abs(short - w) < 0.02 and abs(long - h) < 0.02:
                paper = name
                break
    return {
        "section_index": 0,
        "paper_size": paper,
        "page_width_cm": width,
        "page_height_cm": height,
        "orientation": "landscape" if section.orientation == WD_ORIENT.LANDSCAPE else "portrait",
        **{f"margin_{side}_cm": cm(getattr(section, f"{side}_margin")) for side in _MARGIN_SIDES},
    }


def _is_outline_paragraph(paragraph: Paragraph, style: ParagraphStyle | None) -> bool:
    name = (style.name or "").casefold() if style is not None else ""
    if "heading" in name or "title" in name:  # "subtitle" also contains "title".
        return True
    properties = paragraph._p.pPr
    return properties is not None and properties.find(qn("w:outlineLvl")) is not None


def _paragraph_page(
    paragraphs: list[Paragraph], start: int, stop: int, outline_only: bool, budget: _ReadBudget,
) -> tuple[list[dict[str, Any]], int | None]:
    page = []
    styles: dict[str | None, ParagraphStyle | None] = {}
    for index in range(start, stop):
        paragraph = paragraphs[index]
        # Style lookup walks the styles part. Resolve each distinct style just once
        # when scanning a long document for headings.
        style_id = paragraph._p.style
        if style_id not in styles:
            styles[style_id] = paragraph.style
        style = styles[style_id]
        if outline_only and not _is_outline_paragraph(paragraph, style):
            continue
        if budget.full():
            break
        text = paragraph.text
        # Defer overflow to the next page. Clip only an oversized first item
        # so a caller using the same character budget always makes progress.
        if page and len(text) > budget.remaining:
            budget.truncated = True
            break
        value = budget.take(text)
        page.append({
            "index": index,
            "style": style.name[:120] if style is not None else None,
            "align": _paragraph_alignment(paragraph, style),
            "protected_elements": _protected_elements(paragraph),
            "text": value,
        })
        if len(value) < len(text):
            return page, index
    return page, None


def _table_selection(count: int, include_tables: bool, indices: list[int] | None) -> range | list[int]:
    if not include_tables:
        return []
    if indices is None:
        return range(count)
    if not isinstance(indices, list):
        raise ValueError("table_indices must be a list of zero-based integers.")
    for index in indices:
        if type(index) is not int or not 0 <= index < count:
            raise ValueError(f"Invalid table_indices entry {index!r}. The document contains {count} tables.")
    return list(dict.fromkeys(indices))


def _read_table_row(row: _Row, cols: int, budget: _ReadBudget, preview: bool) -> list[str]:
    cells = _row_cells(row, cols)
    values = []
    # Give each column a share of the preview so one long label cannot hide the rest.
    limit = min(80, 240 // cols) if preview else None
    for col in range(cols):
        if budget.full():
            break
        offset = col - row.grid_cols_before
        text = cells[offset].text if 0 <= offset < len(cells) else ""
        if limit is not None:
            text = " ".join(text[:limit + 1].split())
            if len(text) > limit:
                text = text[:limit - 1].rstrip() + "…"
        values.append(budget.take(text))
    return values


def _read_table(table: Table, index: int, outline_only: bool, budget: _ReadBudget) -> dict[str, Any]:
    rows, cols = table.rows, len(table.columns)
    result: dict[str, Any] = {"table_index": index, "rows": len(rows), "cols": cols}
    budget.items_left -= 1
    if outline_only:
        # python-docx implements rows[0] by constructing wrappers for every row.
        first = next(iter(rows), None)
        result["header_preview"] = _read_table_row(first, cols, budget, True) if first is not None else []
    else:
        data = []
        for row in rows:
            if budget.full():
                break
            data.append(_read_table_row(row, cols, budget, False))
        result["data"] = data
    return result


def read_docx(
    file_path: str,
    include_headers_footers: bool = False,
    max_chars: int = 25000,
    start_paragraph: int = 0,
    end_paragraph: int | None = None,
    outline_only: bool = False,
    include_tables: bool = True,
    table_indices: list[int] | None = None,
) -> dict[str, Any]:
    """Start large Word files with outline_only=True for headings and table previews.

    Read inclusive zero-based start_paragraph/end_paragraph ranges with include_tables=False
    for text only. When has_more_paragraphs is true, resume at next_start_paragraph.
    Use table_indices to select tables by their original zero-based indices.
    """
    if type(max_chars) is not int or not 1 <= max_chars <= 60000:
        raise ValueError("max_chars must be between 1 and 60000.")
    if not isinstance(include_headers_footers, bool):
        raise ValueError("include_headers_footers must be a boolean.")
    if type(start_paragraph) is not int or start_paragraph < 0:
        raise ValueError("start_paragraph must be a non-negative integer.")
    if end_paragraph is not None and (type(end_paragraph) is not int or end_paragraph < start_paragraph):
        raise ValueError("end_paragraph must be an integer greater than or equal to start_paragraph.")
    if not isinstance(outline_only, bool) or not isinstance(include_tables, bool):
        raise ValueError("outline_only and include_tables must be booleans.")
    source = _docx_path(file_path)
    document, size = _open_document(source)
    paragraphs = list(_story_paragraphs(document, False))
    tables = document.tables
    if paragraphs and start_paragraph >= len(paragraphs):
        raise ValueError(
            f"start_paragraph {start_paragraph} is out of range. Last paragraph index: {len(paragraphs) - 1}."
        )
    stop = len(paragraphs) if end_paragraph is None else min(end_paragraph + 1, len(paragraphs))
    selected = _table_selection(len(tables), include_tables, table_indices)

    budget = _ReadBudget(max_chars)
    page, clipped = _paragraph_page(paragraphs, start_paragraph, stop, outline_only, budget)
    returned = [page[0]["index"], page[-1]["index"]] if page else None
    # An explicit outline window may contain only body text. Advance past it.
    cursor = returned[1] + 1 if returned else stop
    more = cursor < len(paragraphs)
    result = {
        "path": str(source),
        "size_bytes": size,
        "paragraph_count": len(paragraphs),
        "section_count": len(document.sections),
        "table_count": len(tables),
        "available_styles": [
            style.name for style in document.styles if style.type == WD_STYLE_TYPE.PARAGRAPH
        ],
        "page_setup": _page_setup(document.sections[0]) if len(document.sections) else None,
        "paragraphs": page,
        "returned_paragraph_range": returned,
        "has_more_paragraphs": more,
        "next_start_paragraph": cursor if more else None,
        "tables": [],
    }
    if clipped is not None:
        result["truncated_paragraph_index"] = clipped
    for index in selected:
        if budget.full():
            break
        result["tables"].append(_read_table(tables[index], index, outline_only, budget))
    if include_headers_footers:
        result["headers_footers"] = []
        for index, stories in enumerate(_section_stories(document)):
            if budget.full():
                break
            entry = {"section_index": index, "header": "", "footer": ""}
            budget.items_left -= 1
            for name, story in stories.items():
                if budget.full():
                    break
                parts = _story_paragraphs(story, include_tables and not outline_only)
                entry[name] = budget.take("\n".join(p.text for p in parts))
            result["headers_footers"].append(entry)
    result["truncated"] = budget.truncated
    return result


class _Input(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


_Index = Annotated[int, Field(ge=0)]


class ReplaceText(_Input):
    allow_overwrite_protected: bool = False
    op: Literal["replace_text"]
    old_text: str = Field(min_length=1)
    new_text: str
    case_sensitive: bool = True
    include_tables: bool = True
    include_headers_footers: bool = False
    replace_all: bool = True


class UpdateParagraph(_Input):
    allow_overwrite_protected: bool = False
    op: Literal["update_paragraph"]
    index: _Index
    text: str
    style: str | None = None


class InsertParagraph(_Input):
    op: Literal["insert_paragraph"]
    index: _Index | Literal["end"]
    text: str
    style: str | None = None


_TocLevel = Annotated[int, Field(ge=1, le=9)]


def _sequence_label(value: str) -> str:
    if not any(char.isalnum() for char in value) or any(
        not (char.isalnum() or char in " -") for char in value
    ):
        raise ValueError("label must contain letters or digits and may include spaces and hyphens.")
    return value.strip(" ")


_Label = Annotated[str, Field(min_length=1, max_length=40), AfterValidator(_sequence_label)]


class _ContentsField(_Input):
    index: _Index | Literal["end"]
    title: str | None = None
    title_align: Literal["left", "center", "right"] | None = "center"
    title_style: str | None = None
    hyperlinks: bool = True
    hide_in_web: bool = True
    page_break_after: bool = False


class InsertToc(_ContentsField):
    op: Literal["insert_toc"]
    title: str | None = "DAFTAR ISI"
    min_level: _TocLevel = 1
    max_level: _TocLevel = 3
    use_outline_levels: bool = True
    placeholder_text: str = "Klik kanan lalu pilih 'Update Field' di Microsoft Word untuk memperbarui Daftar Isi."

    @model_validator(mode="after")
    def check_levels(self) -> "InsertToc":
        if self.max_level < self.min_level:
            raise ValueError("max_level must be greater than or equal to min_level.")
        return self


class InsertLofLot(_ContentsField):
    op: Literal["insert_lof_lot"]
    label: _Label
    placeholder_text: str = "Klik kanan lalu pilih 'Update Field' di Microsoft Word untuk memperbarui daftar ini."


class DeleteParagraph(_Input):
    op: Literal["delete_paragraph"]
    index: _Index


class UpdateTableCell(_Input):
    op: Literal["update_table_cell"]
    table_index: _Index
    row: _Index
    col: _Index
    text: str


class AddTableRow(_Input):
    op: Literal["add_table_row"]
    table_index: _Index
    cells: list[str]


_Align = Literal["left", "center", "right", "justify"]
_Space = Annotated[float, Field(ge=0, le=144)]
_Margin = Annotated[float, Field(ge=0.5, le=10)]


_Hex = Annotated[str, Field(pattern=r"^#?[0-9a-fA-F]{6}$")]
_BorderStyle = Literal["grid", "three_line", "none"]
_TableAlign = Literal["left", "center", "right"]
_ImageWidth = Annotated[float, Field(ge=1, le=18)]


class InsertImage(_Input):
    op: Literal["insert_image"]
    index: _Index | Literal["end"]
    image_path: str = Field(min_length=1)
    width_cm: _ImageWidth | None = None
    align: _TableAlign = "center"
    keep_with_next: bool = True


class FormatImages(_Input):
    op: Literal["format_images"]
    indices: Annotated[list[_Index], Field(min_length=1)] | Literal["all"] = "all"
    align: _TableAlign | None = None
    width_cm: _ImageWidth | None = None
    max_width_cm: _ImageWidth | None = None
    keep_with_next: bool | None = None

    @model_validator(mode="after")
    def validate_width(self):
        if self.width_cm is not None and self.max_width_cm is not None:
            raise ValueError("Specify either width_cm or max_width_cm.")
        return self


_TableSpace = Annotated[float, Field(ge=0, le=72)]
_ColumnWidth = Annotated[float, Field(ge=0.5, le=25)]


class _FontSettings(_Input):
    font_name: str | None = None
    font_size_pt: float | None = Field(default=None, ge=6, le=72)

    @field_validator("font_name")
    @classmethod
    def validate_font(cls, name: str | None) -> str | None:
        if name is not None and (not name.strip() or any(ord(char) < 32 for char in name)):
            raise ValueError("font_name must be a non-empty font name without control characters.")
        return name


class _FontOptions(_FontSettings):
    color_hex: _Hex | None = None


class InsertSectionBreak(_Input):
    op: Literal["insert_section_break"]
    index: _Index | Literal["end"]
    break_type: Literal["next_page", "continuous", "odd_page", "even_page"] = "next_page"


_PagePosition = Literal["bottom_center", "bottom_right", "bottom_left", "top_right", "top_center", "top_left", "none"]


class SetPageNumbers(_FontSettings):
    op: Literal["set_page_numbers"]
    section_index: _Index | Literal["all"] = 0
    number_format: Literal["decimal", "lower_roman", "upper_roman", "none"] = "decimal"
    start_at: int | None = Field(default=None, ge=1)
    position: _PagePosition = "bottom_center"
    different_first_page: bool | None = None
    first_page_position: _PagePosition | None = None
    unlink_from_previous: bool = True
    font_size_pt: float | None = Field(default=None, ge=6, le=24)


class InsertCaption(_FontOptions):
    op: Literal["insert_caption"]
    index: _Index | Literal["end"]
    label: _Label
    text: str
    separator: str = ". "
    include_chapter_number: bool = False
    chapter_heading_level: _TocLevel = 1
    chapter_separator: str = Field(default=".", pattern=r"^[.:-]{1,3}$")
    align: Literal["left", "center", "right"] = "center"
    style: str | None = None
    bold: bool | None = None
    italic: bool | None = None
    keep_with_next: bool = False


class _TextFormatting(_FontOptions):
    line_spacing: float | None = Field(default=None, ge=0.5, le=4)


class _Formatting(_TextFormatting):
    page_break_before: bool | None = None
    keep_with_next: bool | None = None
    bold: bool | None = None
    italic: bool | None = None
    underline: bool | None = None
    align: _Align | None = None
    space_before_pt: _Space | None = None
    space_after_pt: _Space | None = None
    first_line_indent_cm: float | None = Field(default=None, ge=-5, le=10)
    left_indent_cm: float | None = Field(default=None, ge=0, le=10)


class FormatTable(_TextFormatting):
    op: Literal["format_table"]
    table_index: _Index | Literal["all"]
    table_align: _TableAlign | None = None
    border_style: _BorderStyle | None = None
    column_widths_cm: list[_ColumnWidth] | None = None
    header_row_count: int = Field(default=1, ge=0, le=5)
    repeat_header: bool | None = None
    prevent_row_split: bool | None = None
    header_shading_hex: _Hex | None = None
    space_before_pt: _TableSpace | None = None
    space_after_pt: _TableSpace | None = None
    header_bold: bool | None = None
    header_align: _Align | None = None
    body_align: _Align | None = None
    vertical_align: Literal["top", "center", "bottom"] | None = None
    cell_padding_pt: float | None = Field(default=None, ge=0, le=24)


class DeleteTableRow(_Input):
    op: Literal["delete_table_row"]
    table_index: _Index
    row: _Index


class InsertTable(_Input):
    op: Literal["insert_table"]
    index: _Index | Literal["end"]
    headers: list[str] | None = None
    rows: list[list[str]] = Field(min_length=1)
    border_style: _BorderStyle = "grid"
    table_align: _TableAlign = "center"


class FormatParagraphs(_Formatting):
    op: Literal["format_paragraphs"]
    indices: Annotated[list[_Index], Field(min_length=1)] | Literal["all"]
    style_filter: str | None = None
    style: str | None = None


class UpdateStyle(_Formatting):
    op: Literal["update_style"]
    style_name: str


class SetPageSetup(_Input):
    op: Literal["set_page_setup"]
    section_index: _Index | Literal["all"] = "all"
    paper_size: Literal["A4", "Letter"] | None = None
    orientation: Literal["portrait", "landscape"] | None = None
    margin_top_cm: _Margin | None = None
    margin_bottom_cm: _Margin | None = None
    margin_left_cm: _Margin | None = None
    margin_right_cm: _Margin | None = None


Operation = Annotated[
    ReplaceText | UpdateParagraph | InsertParagraph | DeleteParagraph | UpdateTableCell | AddTableRow
    | FormatParagraphs | UpdateStyle | SetPageSetup | FormatTable | DeleteTableRow | InsertTable
    | InsertToc | InsertCaption | InsertLofLot | InsertImage | FormatImages
    | InsertSectionBreak | SetPageNumbers,
    Field(discriminator="op"),
]
_Operations = Annotated[list[Operation], Field(min_length=1, max_length=100)]
_OPERATION_INPUT = TypeAdapter(_Operations)


def _cell_at(current: _Row, cols: int, row: int, col: int) -> _Cell:
    cells = _row_cells(current, cols)
    offset = col - current.grid_cols_before
    if not 0 <= offset < len(cells):
        raise ValueError(f"No cell at row {row}, column {col}.")
    return cells[offset]


def _check_paragraph_style(document: WordDocument, name: str | None) -> None:
    if name is not None and (
        name not in document.styles or document.styles[name].type != WD_STYLE_TYPE.PARAGRAPH
    ):
        raise ValueError(f"Invalid paragraph style: {name}")


@dataclass
class _TablePlan:
    """Projected layout before writing any XML. New rows have no original row object."""
    columns: int
    rows: list[_Row | None]


def _table_indices(index: int | Literal["all"], count: int) -> range:
    if index == "all":
        return range(count)
    if index >= count:
        raise ValueError(f"table_index {index} is out of range.")
    return range(index, index + 1)


def _validate_table_edit(
    table: _TablePlan, index: int,
    operation: FormatTable | DeleteTableRow | AddTableRow | UpdateTableCell,
) -> None:
    rows, cols = table.rows, table.columns
    if isinstance(operation, FormatTable):
        if operation.header_row_count > len(rows):
            raise ValueError(f"Table {index}: header_row_count exceeds the number of rows.")
        if operation.column_widths_cm is not None and len(operation.column_widths_cm) != cols:
            raise ValueError(f"Table {index}: column_widths_cm must contain exactly {cols} widths.")
    elif isinstance(operation, AddTableRow):
        if len(operation.cells) != cols:
            raise ValueError(f"Table {index} requires {cols} cells per row.")
        rows.append(None)
    elif operation.row >= len(rows):
        raise ValueError(f"Row {operation.row} out of range for table {index}.")
    elif isinstance(operation, DeleteTableRow):
        if len(rows) == 1:
            raise ValueError(f"Cannot delete the last remaining row of table {index}.")
        rows.pop(operation.row)
    else:
        if operation.col >= cols:
            raise ValueError(f"Column {operation.col} out of range for table {index}.")
        current = rows[operation.row]
        if current is not None:
            _cell_at(current, cols, operation.row, operation.col)


def _validate_operations(
    document: WordDocument, operations: _Operations, paragraphs: list[Paragraph], tables: list[Table],
) -> dict[int, int]:
    deleted = set()
    sections = list(document.sections)
    # Keep section boundaries in the same original paragraph coordinates as edits.
    boundaries = [
        i + 1 for i, p in enumerate(paragraphs)
        if p._p.pPr is not None and p._p.pPr.sectPr is not None
    ]
    sized = set()
    layouts = []
    if any(isinstance(op, (FormatTable, InsertTable, DeleteTableRow, UpdateTableCell, AddTableRow))
           for op in operations):
        layouts = [_TablePlan(len(table.columns), list(table.rows)) for table in tables]
    anchors: list[int] = []
    insert_positions = {}
    for number, operation in enumerate(operations):
        if isinstance(operation, ReplaceText):
            continue
        if isinstance(operation, InsertSectionBreak):
            anchor = len(paragraphs) if operation.index == "end" else operation.index
            if operation.index != "end" and (anchor >= len(paragraphs) or anchor in deleted):
                raise ValueError(f"Operation {number}: paragraph index {anchor} is out of range or deleted.")
            position = bisect_right(boundaries, anchor)
            source = sections[position]
            projected = Section(source._sectPr.clone(), document.part)
            if source in sized:
                sized.add(projected)
            sections.insert(position, projected)
            boundaries.insert(position, anchor)
            continue
        if isinstance(operation, (SetPageSetup, SetPageNumbers)):
            index = operation.section_index
            if index != "all" and index >= len(sections):
                raise ValueError(f"Operation {number}: section_index {index} is out of range.")
            if isinstance(operation, SetPageNumbers):
                continue
            targets = sections if index == "all" else [sections[index]]
            for section in targets:
                if operation.paper_size is not None:
                    sized.add(section)
                elif operation.orientation and section not in sized and (
                    section.page_width is None or section.page_height is None
                ):
                    raise ValueError(f"Operation {number}: specify paper_size for a section with missing dimensions.")
            continue
        if isinstance(operation, UpdateStyle):
            _check_paragraph_style(document, operation.style_name)
            continue
        if isinstance(operation, (FormatParagraphs, FormatImages)):
            if isinstance(operation, FormatParagraphs):
                _check_paragraph_style(document, operation.style)
                _check_paragraph_style(document, operation.style_filter)
            if operation.indices != "all":
                for index in operation.indices:
                    if index >= len(paragraphs) or index in deleted:
                        raise ValueError(
                            f"Operation {number}: paragraph index {index} is out of range or deleted."
                        )
            continue
        if isinstance(operation, (
            UpdateParagraph, DeleteParagraph, InsertParagraph, InsertCaption, InsertImage, _ContentsField,
        )):
            index = operation.index
            if index != "end" and (index >= len(paragraphs) or index in deleted):
                raise ValueError(f"Operation {number}: paragraph index {index} is out of range or deleted.")
            if isinstance(operation, UpdateParagraph) and not operation.allow_overwrite_protected:
                protected = _protected_elements(paragraphs[index])
                if protected:
                    raise ValueError(
                        f"Paragraph {index} contains protected elements: {', '.join(protected)}. "
                        "Set allow_overwrite_protected=true to overwrite."
                    )
            if isinstance(operation, InsertImage):
                _image_source(operation.image_path)
            elif isinstance(operation, DeleteParagraph):
                deleted.add(index)
                # A paragraph can own the section break removed with it.
                props = paragraphs[index]._p.pPr
                if props is not None and props.sectPr is not None:
                    position = boundaries.index(index + 1)
                    boundaries.pop(position)
                    sections.pop(position)
            elif isinstance(operation, _ContentsField):
                _check_paragraph_style(document, operation.title_style)
            else:
                _check_paragraph_style(document, operation.style)
            continue
        if isinstance(operation, InsertTable):
            anchor = len(paragraphs) if operation.index == "end" else operation.index
            if operation.index != "end" and (anchor >= len(paragraphs) or anchor in deleted):
                raise ValueError(f"Operation {number}: paragraph index {anchor} is out of range or deleted.")
            rows = _table_values(operation)
            # Original paragraph anchors stay fixed. Table indices follow document order.
            preceding_inserts = bisect_right(anchors, anchor)
            if operation.index == "end":
                position = len(layouts)
            else:
                preceding = paragraphs[anchor]._p.xpath("preceding-sibling::w:tbl")
                position = len(preceding) + preceding_inserts
            anchors.insert(preceding_inserts, anchor)
            layouts.insert(position, _TablePlan(len(rows[0]), [None] * len(rows)))
            insert_positions[number] = position
            continue
        for index in _table_indices(operation.table_index, len(layouts)):
            _validate_table_edit(layouts[index], index, operation)
    return insert_positions


class _Changes:
    def __init__(self):
        self.skipped_protected_paragraphs: set[int] = set()
        self.count = 0
        self.truncated = False
        self.items: list[dict[str, Any]] = []

    def _record(self, item: dict[str, Any], count: int) -> None:
        self.count += count
        if len(self.items) < _MAX_CHANGES:
            self.items.append(item)
        else:
            self.truncated = True

    def add(self, op: str, before: str, after: str, **location: Any) -> None:
        self._record({"op": op, **location, "before": before[:200], "after": after[:200]}, 1)

    def formatting(
        self, operation: FormatParagraphs | FormatImages | UpdateStyle | SetPageSetup | SetPageNumbers | FormatTable,
        count: int, **summary: Any,
    ) -> None:
        properties = operation.model_dump(
            exclude_none=True,
            exclude={"op", "indices", "style_filter", "style_name", "section_index", "table_index"},
        )
        self._record({"op": operation.op, **summary, "properties": properties}, count)


def _runs(paragraph: Paragraph) -> Iterator[Run]:
    for item in paragraph.iter_inner_content():
        if isinstance(item, Run):
            yield item
        else:
            yield from item.runs  # Hyperlink text has its own styled runs.


_TEXT_NODES = {qn(f"w:{name}") for name in ("t", "tab", "cr", "noBreakHyphen", "ptab")}


def _set_run_text(run: Run, text: str) -> None:
    if run.text == text:
        return
    # Run.text keeps formatting but discards drawings, field markers and page breaks.
    keep = []
    for index, child in enumerate(run._r):
        if child.tag in _TEXT_NODES or child.tag == qn("w:rPr"):
            continue
        if child.tag == qn("w:br") and child.type == "textWrapping":
            continue
        keep.append((index, child))
    run.text = text
    for index, child in keep:
        run._r.insert(index, child)


def _update_paragraph(paragraph: Paragraph, text: str) -> None:
    runs = list(_runs(paragraph))
    if not runs:
        paragraph.add_run(text)
        return
    _set_run_text(runs[0], text)
    for run in runs[1:]:
        _set_run_text(run, "")


def _remove_paragraph(paragraph: Paragraph) -> None:
    element = paragraph._p
    element.getparent().remove(element)


def _replacement_paragraphs(document: WordDocument, operation: ReplaceText) -> Iterator[Paragraph]:
    yield from _story_paragraphs(document, operation.include_tables)
    if operation.include_headers_footers:
        seen = set()
        for stories in _section_stories(document):
            for story in stories.values():
                if story.part not in seen:
                    seen.add(story.part)
                    yield from _story_paragraphs(story, operation.include_tables)


def _replace_text(
    document: WordDocument, operation: ReplaceText, changes: _Changes, original_indices: dict,
) -> None:
    flags = 0 if operation.case_sensitive else re.IGNORECASE
    pattern = re.compile(re.escape(operation.old_text), flags)
    added = 0
    for paragraph in _replacement_paragraphs(document, operation):
        protected = _protected_elements(paragraph)
        if protected and not operation.allow_overwrite_protected:
            index = original_indices.get(paragraph._p)
            if index is not None:
                changes.skipped_protected_paragraphs.add(index)
            continue
        if protected:
            runs = [(node, node.text or "") for node in paragraph._p.iter(qn("w:t"), qn("m:t"))]
        else:
            runs = [(run, run.text) for run in _runs(paragraph)]
        text = "".join(value for _, value in runs)
        matches = pattern.finditer(text)
        match = next(matches, None)
        if match is None:
            continue

        # All offsets refer to the original text. Emit each replacement exactly
        # once in the run where it starts, retaining the suffix in its own run.
        start = 0
        for run, value in runs:
            end = start + len(value)
            if value and match is not None and match.start() < end:
                fragments = []
                cursor = start
                while match is not None and match.start() < end:
                    if match.start() >= start:
                        added += max(0, len(operation.new_text) - len(match[0]))
                        if added > _MAX_UNCOMPRESSED_BYTES:
                            raise ValueError("Replacement text exceeds the document size limit.")
                        fragments.extend((text[cursor:match.start()], operation.new_text))
                        changes.add(operation.op, match[0], operation.new_text)
                    cursor = min(end, match.end())
                    if match.end() > end:
                        break
                    match = next(matches, None) if operation.replace_all else None
                fragments.append(text[cursor:end])
                replacement = "".join(fragments)
                if protected:
                    run.text = replacement
                    if replacement.strip() != replacement:
                        run.set(qn("xml:space"), "preserve")
                else:
                    _set_run_text(run, replacement)
            start = end
            if match is None:
                break
        if not operation.replace_all:
            return


def _set_font_name(font: Font, name: str) -> None:
    font.name = name
    fonts = font._element.get_or_add_rPr().get_or_add_rFonts()
    _set_script_fonts(fonts, name)


def _set_script_fonts(fonts, name: str) -> None:
    # Word gives theme references precedence over the explicit script fonts.
    for script in ("ascii", "hAnsi", "cs", "eastAsia"):
        fonts.set(qn(f"w:{script}"), name)
    for theme in _FONT_THEME_ATTRIBUTES:
        fonts.attrib.pop(theme, None)


def _format_font(font: Font, options: _Formatting) -> None:
    if options.font_name is not None:
        _set_font_name(font, options.font_name)
    if options.font_size_pt is not None:
        font.size = Pt(options.font_size_pt)
    for key in ("bold", "italic", "underline"):
        value = getattr(options, key)
        if value is not None:
            setattr(font, key, value)
    if options.color_hex is not None:
        font.color.rgb = RGBColor.from_string(options.color_hex.removeprefix("#").upper())


def _format_paragraph(target: Paragraph | ParagraphStyle, options: _Formatting) -> None:
    fmt = target.paragraph_format
    if options.page_break_before is not None:
        fmt.page_break_before = options.page_break_before
    if options.keep_with_next is not None:
        fmt.keep_with_next = options.keep_with_next
    if options.align is not None:
        fmt.alignment = _ALIGNMENT[options.align]
    if options.line_spacing is not None:
        fmt.line_spacing = options.line_spacing
    if options.space_before_pt is not None:
        fmt.space_before = Pt(options.space_before_pt)
    if options.space_after_pt is not None:
        fmt.space_after = Pt(options.space_after_pt)
    if options.first_line_indent_cm is not None:
        fmt.first_line_indent = Cm(options.first_line_indent_cm)
    if options.left_indent_cm is not None:
        fmt.left_indent = Cm(options.left_indent_cm)
    if isinstance(target, Paragraph):
        for run in _runs(target):
            _format_font(run.font, options)
    else:
        _format_font(target.font, options)


def _format_paragraphs(
    paragraphs: list[Paragraph], operation: FormatParagraphs, changes: _Changes,
) -> None:
    indices = range(len(paragraphs)) if operation.indices == "all" else dict.fromkeys(operation.indices)
    count = 0
    sample = []
    for index in indices:
        paragraph = paragraphs[index]
        if paragraph._p.getparent() is None:
            continue  # An earlier operation deleted this original paragraph.
        if operation.style_filter is not None:
            style = paragraph.style
            if style is None or style.name != operation.style_filter:
                continue
        if operation.style is not None:
            paragraph.style = operation.style
        _format_paragraph(paragraph, operation)
        count += 1
        if len(sample) < 20:
            sample.append(index)
    changes.formatting(
        operation, count, paragraphs_count=count, style_filter=operation.style_filter,
        indices=sample, indices_truncated=count > len(sample),
    )


def _set_page_setup(section: Section, operation: SetPageSetup) -> None:
    orientation = section.orientation
    if operation.orientation is not None:
        orientation = WD_ORIENT.LANDSCAPE if operation.orientation == "landscape" else WD_ORIENT.PORTRAIT
        section.orientation = orientation
    if operation.paper_size is not None or operation.orientation is not None:
        if operation.paper_size is not None:
            short, long = (Cm(value) for value in _PAPER_SIZES[operation.paper_size])
        else:
            short, long = sorted((section.page_width, section.page_height))
        if orientation == WD_ORIENT.LANDSCAPE:
            section.page_width, section.page_height = long, short
        else:
            section.page_width, section.page_height = short, long
    for side in _MARGIN_SIDES:
        value = getattr(operation, f"margin_{side}_cm")
        if value is not None:
            setattr(section, f"{side}_margin", Cm(value))


def _table_borders(table: Table, style: _BorderStyle) -> None:
    props = table._tbl.tblPr
    props.remove_all("w:tblBorders")
    borders = OxmlElement("w:tblBorders")
    for side in ("top", "left", "bottom", "right", "insideH", "insideV"):
        visible = style == "grid" or (style == "three_line" and side in ("top", "bottom"))
        _border(borders, side, visible)
    props.insert_element_before(
        borders, "w:shd", "w:tblLayout", "w:tblCellMar", "w:tblLook",
        "w:tblCaption", "w:tblDescription", "w:tblPrChange",
    )


def _border(parent, side: str, visible: bool) -> None:
    edge = OxmlElement(f"w:{side}")
    edge.set(qn("w:val"), "single" if visible else "nil")
    if visible:
        edge.set(qn("w:sz"), "4")
        edge.set(qn("w:color"), "000000")
    parent.append(edge)


def _table_padding(table: Table, points: float) -> None:
    props = table._tbl.tblPr
    props.remove_all("w:tblCellMar")
    margins = OxmlElement("w:tblCellMar")
    for side in ("top", "left", "bottom", "right"):
        margin = OxmlElement(f"w:{side}")
        margin.set(qn("w:type"), "dxa")
        margin.set(qn("w:w"), str(Pt(points).twips))
        margins.append(margin)
    props.insert_element_before(
        margins, "w:tblLook", "w:tblCaption", "w:tblDescription", "w:tblPrChange",
    )


def _row_flags(row: _Row, header: bool, options: FormatTable) -> None:
    if options.repeat_header is None and options.prevent_row_split is None:
        return
    props = row._tr.get_or_add_trPr()
    tail = ("w:tblCellSpacing", "w:jc", "w:hidden", "w:ins", "w:del", "w:trPrChange")
    if options.repeat_header is not None:
        props.remove_all("w:tblHeader")
        if header and options.repeat_header:
            props.insert_element_before(OxmlElement("w:tblHeader"), *tail)
    if options.prevent_row_split is not None:
        props.remove_all("w:cantSplit")
        if options.prevent_row_split:
            props.insert_element_before(OxmlElement("w:cantSplit"), "w:trHeight", "w:tblHeader", *tail)


def _cell_appearance(cell: _Cell, header: bool, header_end: bool, options: FormatTable) -> None:
    props = cell._tc.get_or_add_tcPr()
    tail = ("w:textDirection", "w:tcFitText", "w:vAlign", "w:hideMark", "w:headers",
            "w:cellIns", "w:cellDel", "w:cellMerge", "w:tcPrChange")
    if options.border_style is not None:
        # Direct cell borders override table borders, including a previous header rule.
        props.remove_all("w:tcBorders")
        if options.border_style == "three_line" and header_end:
            borders = OxmlElement("w:tcBorders")
            _border(borders, "bottom", True)
            props.insert_element_before(borders, "w:shd", "w:noWrap", "w:tcMar", *tail)
    if header and options.header_shading_hex is not None:
        props.remove_all("w:shd")
        shading = OxmlElement("w:shd")
        shading.set(qn("w:val"), "clear")
        shading.set(qn("w:fill"), options.header_shading_hex.removeprefix("#").upper())
        props.insert_element_before(shading, "w:noWrap", "w:tcMar", *tail)
    if options.vertical_align is not None:
        cell.vertical_alignment = _VERTICAL_ALIGNMENT[options.vertical_align]
    if options.cell_padding_pt is not None:
        props.remove_all("w:tcMar")


def _format_table(table: Table, options: FormatTable) -> None:
    if options.table_align is not None:
        table.alignment = _TABLE_ALIGNMENT[options.table_align]
    if options.border_style is not None:
        _table_borders(table, options.border_style)
    if options.cell_padding_pt is not None:
        _table_padding(table, options.cell_padding_pt)
    widths = options.column_widths_cm
    if widths is not None:
        table.autofit = False
        for column, width in zip(table.columns, widths, strict=True):
            column.width = Cm(width)

    common = options.model_dump(include={
        "font_name", "font_size_pt", "color_hex", "line_spacing", "space_before_pt", "space_after_pt",
    }, exclude_none=True)
    header_format = _Formatting(**common, align=options.header_align, bold=options.header_bold)
    body_format = _Formatting(**common, align=options.body_align)
    for index, row in enumerate(table.rows):
        header = index < options.header_row_count
        _row_flags(row, header, options)
        text_format = header_format if header else body_format
        # Iterate physical cells once, including vertical continuations. row.cells
        # repeats merged cells and resolves them back to the first row of the span.
        col = row.grid_cols_before
        for tc in row._tr.tc_lst:
            cell = _Cell(tc, table)
            if widths is not None:
                cell.width = Cm(sum(widths[col:col + tc.grid_span]))
            col += tc.grid_span
            _cell_appearance(cell, header, index + 1 == options.header_row_count, options)
            if common or text_format.align is not None or text_format.bold is not None:
                for paragraph in cell.paragraphs:
                    _format_paragraph(paragraph, text_format)


def _delete_table_row(table: Table, operation: DeleteTableRow, changes: _Changes) -> None:
    row = table.rows[operation.row]
    before = " | ".join(cell.text for cell in _row_cells(row, len(table.columns)))
    # Promote the next cell when removing the start of a vertical merge.
    for tc in row._tr.tc_lst:
        if tc.vMerge == "restart":
            below = tc._tc_below
            if below is not None and below.vMerge == "continue":
                below.vMerge = "restart"
    table._tbl.remove(row._tr)
    changes.add(
        operation.op, before, "", table_index=operation.table_index, row=operation.row,
        rows_remaining=len(table.rows),
    )


def _enable_update_fields(document: WordDocument) -> None:
    settings = document.settings.element
    existing = settings.findall(qn("w:updateFields"))
    if existing:
        update = existing[0]
        for duplicate in existing[1:]:
            settings.remove(duplicate)
    else:
        update = OxmlElement("w:updateFields")
        # CT_Settings places updateFields before compatibility and revision settings.
        settings.insert_element_before(
            update, "w:hdrShapeDefaults", "w:footnotePr", "w:endnotePr", "w:compat",
            "w:docVars", "w:rsids", "m:mathPr", "w:attachedSchema", "w:themeFontLang",
            "w:clrSchemeMapping", "w:doNotIncludeSubdocsInStats", "w:doNotAutoCompressPictures",
            "w:forceUpgrade", "w:captions", "w:readModeInkLockDown", "w:smartTagType",
            "sl:schemaLibrary", "w:shapeDefaults", "w:doNotEmbedSmartTags", "w:decimalSymbol", "w:listSeparator",
        )
    update.set(qn("w:val"), "true")


def _append_complex_field(
    paragraph: Paragraph,
    instruction_text: str,
    placeholder_text: str = "",
    dirty: bool = True,
    font_kwargs: dict[str, Any] | None = None,
) -> None:
    """Append a Word field, keeping the instruction separate from the cached result."""
    formatting = _Formatting(**font_kwargs) if font_kwargs else None

    def new_run() -> Run:
        run = paragraph.add_run()
        if formatting is not None:
            _format_font(run.font, formatting)
        return run

    def marker(kind: str) -> None:
        element = OxmlElement("w:fldChar")
        element.set(qn("w:fldCharType"), kind)
        if kind == "begin" and dirty:
            element.set(qn("w:dirty"), "true")
        new_run()._r.append(element)

    marker("begin")
    code = OxmlElement("w:instrText")
    code.set(qn("xml:space"), "preserve")
    code.text = instruction_text
    new_run()._r.append(code)
    marker("separate")
    if placeholder_text:
        new_run().add_text(placeholder_text)
    marker("end")


def _insert_list_field(
    insert: Callable[..., Paragraph], operation: InsertToc | InsertLofLot, changes: _Changes,
) -> None:
    if operation.title:
        title = insert(operation.title, style=operation.title_style or "Normal")
        if operation.title_style is None:
            title.runs[0].bold = True
        if operation.title_align is not None:
            title.alignment = _ALIGNMENT[operation.title_align]

    parts = ["TOC"]
    if isinstance(operation, InsertToc):
        parts.append(rf'\o "{operation.min_level}-{operation.max_level}"')
        target = {"min_level": operation.min_level, "max_level": operation.max_level}
    else:
        target = {"label": operation.label}
    if operation.hyperlinks:
        parts.append(r"\h")
    if operation.hide_in_web:
        parts.append(r"\z")
    if isinstance(operation, InsertLofLot):
        parts.append(rf'\c "{operation.label}"')
    elif operation.use_outline_levels:
        parts.append(r"\u")
    instruction = " ".join(parts)
    _append_complex_field(insert(style="Normal"), f" {instruction} ", operation.placeholder_text)
    if operation.page_break_after:
        insert().add_run().add_break(WD_BREAK.PAGE)
    changes.add(
        operation.op, "", operation.title or instruction, index=operation.index,
        field_code=instruction, page_break_after=operation.page_break_after, **target,
        note=(
            "Nomor halaman dihitung otomatis saat dokumen dibuka di Microsoft Word "
            "dan pengguna menyetujui pembaruan field (Update Field)."
        ),
    )


def _insert_caption(
    document: WordDocument, insert: Callable[..., Paragraph], operation: InsertCaption, changes: _Changes,
) -> None:
    style = operation.style
    if style is None:
        has_caption = "Caption" in document.styles and document.styles["Caption"].type == WD_STYLE_TYPE.PARAGRAPH
        style = "Caption" if has_caption else "Normal"
    paragraph = insert(style=style)
    paragraph.alignment = _ALIGNMENT[operation.align]
    paragraph.paragraph_format.keep_with_next = operation.keep_with_next
    font_kwargs = operation.model_dump(
        include={"font_name", "font_size_pt", "bold", "italic", "color_hex"}, exclude_none=True,
    )
    formatting = _Formatting(**font_kwargs)

    def add_text(text: str) -> None:
        _format_font(paragraph.add_run(text).font, formatting)

    add_text(operation.label + " ")
    # Quote multi-word sequence names so Word treats the label as a single identifier.
    label = f'"{operation.label}"' if " " in operation.label else operation.label
    instruction = rf"SEQ {label} \* ARABIC"
    if operation.include_chapter_number:
        level = operation.chapter_heading_level
        _append_complex_field(paragraph, rf" STYLEREF {level} \s ", "1", font_kwargs=font_kwargs)
        add_text(operation.chapter_separator)
        instruction += rf" \s {level}"
    _append_complex_field(paragraph, f" {instruction} ", "1", font_kwargs=font_kwargs)
    add_text(operation.separator + operation.text)
    changes.add(
        operation.op, "", paragraph.text, index=operation.index, label=operation.label,
        field_code=instruction, style=style, include_chapter_number=operation.include_chapter_number,
    )


def _insert_section_break(
    document: WordDocument, paragraphs: list[Paragraph], operation: InsertSectionBreak, changes: _Changes,
) -> None:
    if operation.index == "end":
        paragraph = document.add_paragraph()
    else:
        paragraph = paragraphs[operation.index].insert_paragraph_before()
    index = len(paragraph._p.xpath("preceding-sibling::w:p/w:pPr/w:sectPr"))
    active = document.sections[index]._sectPr
    # Like Document.add_section, keep the original story definitions on the
    # preceding content and let the new section inherit them until edited.
    preceding = active.clone()
    paragraph._p.get_or_add_pPr().append(preceding)
    for reference in active.xpath("./w:headerReference | ./w:footerReference"):
        active.remove(reference)
    for numbering in active.findall(qn("w:pgNumType")):
        numbering.attrib.pop(qn("w:start"), None)
    # Word stores the start type on the properties ending the new section.
    # The first section has no earlier break whose type must be preserved.
    kind = {
        "next_page": "nextPage", "continuous": "continuous", "odd_page": "oddPage", "even_page": "evenPage",
    }[operation.break_type]
    active.get_or_add_type().set(qn("w:val"), kind)
    if index == 0:
        preceding.get_or_add_type().set(qn("w:val"), kind)
    changes.add(operation.op, "", kind, index=operation.index, section_index=index + 1, break_type=operation.break_type)


def _detach_story(story) -> None:
    """Make an independent copy of inherited text, fields, images and hyperlinks."""
    if not story.is_linked_to_previous:
        return
    source = story._prior_headerfooter
    while source is not None and source.is_linked_to_previous:
        source = source._prior_headerfooter
    story.is_linked_to_previous = False
    if source is None:
        return
    part = story.part
    part.element[:] = [deepcopy(child) for child in source.part.element]
    for rel in source.part.rels.values():
        target = rel.target_ref if rel.is_external else rel.target_part
        part.rels.add_relationship(rel.reltype, target, rel.rId, rel.is_external)


def _clear_page_fields(story) -> None:
    """Remove PAGE fields and cached results, preserving other fields and text."""
    for simple in story._element.iter(qn("w:fldSimple")):
        if re.match(r"\s*PAGE\b", simple.get(qn("w:instr"), ""), re.I):
            simple.getparent().remove(simple)
    for paragraph in story._element.iter(qn("w:p")):
        # Field markers and surrounding text can share a single run.
        nodes = paragraph.xpath(".//w:r/*[not(self::w:rPr)]")
        stack = []
        remove = set()
        for index, node in enumerate(nodes):
            kind = node.get(qn("w:fldCharType"))
            if kind == "begin":
                stack.append((index, []))
            elif stack and node.tag == qn("w:instrText"):
                stack[-1][1].append(node.text or "")
            elif stack and kind == "end":
                start, instruction = stack.pop()
                if re.match(r"\s*PAGE\b", "".join(instruction), re.I):
                    remove.update(nodes[start:index + 1])
        for child in remove:
            run = child.getparent()
            run.remove(child)
            if all(item.tag == qn("w:rPr") for item in run):
                run.getparent().remove(run)


def _set_numbering_properties(section: Section, operation: SetPageNumbers, enabled: bool) -> None:
    if operation.different_first_page is not None:
        section.different_first_page_header_footer = operation.different_first_page
    props = section._sectPr
    for old in props.findall(qn("w:pgNumType")):
        props.remove(old)
    if enabled:
        numbering = OxmlElement("w:pgNumType")
        fmt = {"decimal": "decimal", "lower_roman": "lowerRoman", "upper_roman": "upperRoman"}
        numbering.set(qn("w:fmt"), fmt[operation.number_format])
        if operation.start_at is not None:
            numbering.set(qn("w:start"), str(operation.start_at))
        props.insert_element_before(
            numbering, "w:cols", "w:formProt", "w:vAlign", "w:noEndnote", "w:titlePg", "w:textDirection",
            "w:bidi", "w:rtlGutter", "w:docGrid", "w:printerSettings", "w:sectPrChange",
        )


def _set_page_numbers(document: WordDocument, operation: SetPageNumbers, changes: _Changes) -> None:
    sections = list(document.sections)
    indices = range(len(sections)) if operation.section_index == "all" else [operation.section_index]
    enabled = operation.number_format != "none" and operation.position != "none"
    font_kwargs = operation.model_dump(include={"font_name", "font_size_pt"}, exclude_none=True)
    for index in indices:
        section = sections[index]
        _set_numbering_properties(section, operation, enabled)
        positions = {"": operation.position}
        if section.different_first_page_header_footer:
            positions["first_page_"] = operation.first_page_position or operation.position
        if document.settings.odd_and_even_pages_header_footer:
            positions["even_page_"] = operation.position
        for prefix, position in positions.items():
            location, _, alignment = position.partition("_")
            for part_name, side in (("header", "top"), ("footer", "bottom")):
                name = prefix + part_name
                story = getattr(section, name)
                # Snapshot a linked successor before changing its source.
                if operation.section_index != "all" and index + 1 < len(sections):
                    _detach_story(getattr(sections[index + 1], name))
                if operation.unlink_from_previous or not enabled or position == "none":
                    _detach_story(story)
                elif index and story.is_linked_to_previous:
                    continue
                _clear_page_fields(story)
                if enabled and location == side:
                    paragraph = story.paragraphs[-1] if story.paragraphs else None
                    if paragraph is None or any(child.tag != qn("w:pPr") for child in paragraph._p):
                        paragraph = story.add_paragraph()
                    paragraph.alignment = _ALIGNMENT[alignment]
                    _append_complex_field(paragraph, " PAGE ", font_kwargs=font_kwargs)
    if enabled:
        _enable_update_fields(document)
    changes.formatting(operation, len(indices), sections_count=len(indices), section_index=operation.section_index)


def _field_instructions(root) -> Iterator[str]:
    """Word can split a single instruction across several runs, even inside a nested field."""
    marker, code, simple = (qn(f"w:{name}") for name in ("fldChar", "instrText", "fldSimple"))
    stack: list[list[str] | None] = []
    fragments = []
    for node in root.iter(qn("w:p"), marker, code, simple):
        # Some producers leave instruction runs without field markers. Join
        # adjacent pieces only within their paragraph, never across paragraphs.
        if fragments and node.tag != code:
            yield "".join(fragments)
            fragments.clear()
        if node.tag == simple:
            yield node.get(qn("w:instr"), "")
        elif node.tag == code:
            if not stack:
                fragments.append(node.text or "")
            elif stack[-1] is not None:
                stack[-1].append(node.text or "")
        elif node.tag == marker:
            kind = node.get(qn("w:fldCharType"))
            if kind == "begin":
                stack.append([])
            elif stack and kind in ("separate", "end"):
                instruction = stack.pop()
                if instruction:
                    yield "".join(instruction)
                if kind == "separate":
                    stack.append(None)
    if fragments:
        yield "".join(fragments)


def _field_stories(document: WordDocument) -> Iterator[Any]:
    """Visit each Word story once, without creating missing headers or footers."""
    yield document.element.body
    seen = set()
    for rel in document.part.rels.values():
        if rel.is_external or rel.reltype not in (RT.HEADER, RT.FOOTER, RT.FOOTNOTES, RT.ENDNOTES):
            continue
        part = rel.target_part
        if part not in seen:
            seen.add(part)
            # python-docx exposes footnotes and endnotes as generic package parts.
            yield part.element if rel.reltype in (RT.HEADER, RT.FOOTER) else parse_xml(part.blob)


def _caption_counts(document: WordDocument) -> Counter[str]:
    counts = Counter()
    for root in _field_stories(document):
        for instruction in _field_instructions(root):
            match = re.match(r'^\s*SEQ\s+(?:"([^"]+)"|([^\s"\\]+))(?=\s|\\|$)', instruction, re.IGNORECASE)
            if match:
                label = match[1] or match[2]
                counts[label.casefold()] += 1
    return counts


def _field_diagnostics(document: WordDocument, changes: _Changes) -> None:
    # Use the final document, including headings and captions inserted later in this batch.
    lists = [item for item in changes.items if item["op"] == "insert_lof_lot"]
    if lists:
        counts = _caption_counts(document)
        for item in lists:
            label = item["label"]
            count = counts[label.casefold()]
            item["detected_captions_count"] = count
            if not count:
                item["warning"] = (
                    f"Belum ada caption SEQ berlabel {label}. Daftar akan kosong "
                    "sampai caption dibuat dengan insert_caption."
                )
    summaries = [item for item in changes.items if item["op"] == "insert_toc"]
    if not summaries:
        return
    heading_styles = {}
    for style in document.styles:
        match = re.fullmatch(r"Heading ([1-9])", style.name or "", re.IGNORECASE)
        if match and style.type == WD_STYLE_TYPE.PARAGRAPH:
            heading_styles[style.style_id] = int(match[1])

    # Count each paragraph once per requested range, even if both indicators match.
    levels = Counter()
    for paragraph in document.paragraphs:
        level = heading_styles.get(paragraph._p.style)
        props = paragraph._p.pPr
        outline = props.find(qn("w:outlineLvl")) if props is not None else None
        # Word stores outline levels 1–9 as 0–8. Value 9 denotes body text.
        value = outline.get(qn("w:val")) if outline is not None else None
        direct = int(value) + 1 if value and re.fullmatch("[0-8]", value) else None
        if level or direct:
            levels[level, direct] += 1
    for item in summaries:
        selected = range(item["min_level"], item["max_level"] + 1)
        count = sum(n for (style, direct), n in levels.items() if style in selected or direct in selected)
        item["detected_headings_count"] = count
        if not count:
            item["warning"] = (
                "Belum ada Heading yang terdeteksi pada rentang ini. "
                "Daftar Isi akan kosong sampai style Heading diterapkan."
            )


def _format_images(
    document: WordDocument, paragraphs: list[Paragraph], operation: FormatImages, changes: _Changes,
) -> None:
    targets = (
        _story_paragraphs(document, True) if operation.indices == "all"
        else (paragraphs[i] for i in dict.fromkeys(operation.indices))
    )
    width = Cm(operation.width_cm) if operation.width_cm is not None else None
    maximum = Cm(operation.max_width_cm) if operation.max_width_cm is not None else None
    count = 0
    for paragraph in targets:
        pictures = paragraph._p.xpath(".//w:drawing/wp:inline[a:graphic/a:graphicData/pic:pic]")
        if not pictures:
            continue
        if operation.align is not None:
            paragraph.alignment = _ALIGNMENT[operation.align]
        if operation.keep_with_next is not None:
            paragraph.paragraph_format.keep_with_next = operation.keep_with_next
        for picture in pictures:
            shape = InlineShape(picture)
            count += 1
            if width is None and (maximum is None or shape.width <= maximum):
                continue
            if shape.width <= 0:
                raise ValueError("Cannot resize an inline image with zero width.")
            # InlineShape setters synchronize wp:extent and the picture transform.
            new_width = width or maximum
            shape.height = round(shape.height * new_width / shape.width)
            shape.width = new_width
    changes.formatting(operation, count, images_count=count)


def _apply_operations(document: WordDocument, operations: _Operations) -> _Changes:
    paragraphs = list(_story_paragraphs(document, False))
    original_indices = {p._p: i for i, p in enumerate(paragraphs)}
    tables = document.tables
    insert_positions = _validate_operations(document, operations, paragraphs, tables)
    changes = _Changes()
    for number, operation in enumerate(operations):
        if isinstance(operation, ReplaceText):
            _replace_text(document, operation, changes, original_indices)
        elif isinstance(operation, InsertSectionBreak):
            _insert_section_break(document, paragraphs, operation, changes)
        elif isinstance(operation, SetPageNumbers):
            _set_page_numbers(document, operation, changes)
        elif isinstance(operation, FormatImages):
            _format_images(document, paragraphs, operation, changes)
        elif isinstance(operation, FormatParagraphs):
            _format_paragraphs(paragraphs, operation, changes)
        elif isinstance(operation, UpdateStyle):
            _format_paragraph(document.styles[operation.style_name], operation)
            changes.formatting(operation, 1, styles_count=1, style_name=operation.style_name)
        elif isinstance(operation, SetPageSetup):
            sections = document.sections
            index = operation.section_index
            targets = sections if index == "all" else [sections[index]]
            for section in targets:
                _set_page_setup(section, operation)
            changes.formatting(operation, len(targets), sections_count=len(targets), section_index=index)
        elif isinstance(operation, UpdateParagraph):
            paragraph = paragraphs[operation.index]
            changes.add(operation.op, paragraph.text, operation.text, index=operation.index)
            if operation.allow_overwrite_protected and _protected_elements(paragraph):
                paragraph.clear()
            _update_paragraph(paragraph, operation.text)
            if operation.style is not None:
                paragraph.style = operation.style
        elif isinstance(operation, (InsertParagraph, InsertToc, InsertCaption, InsertLofLot, InsertImage)):
            # Reuse the original anchor for every paragraph so field blocks stay in order.
            insert = (
                document.add_paragraph if operation.index == "end"
                else paragraphs[operation.index].insert_paragraph_before
            )
            if isinstance(operation, InsertParagraph):
                insert(operation.text, operation.style)
                changes.add(operation.op, "", operation.text, index=operation.index)
            elif isinstance(operation, InsertImage):
                paragraph = insert()
                paragraph.alignment = _ALIGNMENT[operation.align]
                paragraph.paragraph_format.keep_with_next = operation.keep_with_next
                width = Cm(operation.width_cm) if operation.width_cm is not None else None
                source = _image_source(operation.image_path)
                _add_picture(paragraph.add_run(), source, width)
                changes.add(operation.op, "", source.name, index=operation.index, width_cm=operation.width_cm)
            elif isinstance(operation, InsertCaption):
                _insert_caption(document, insert, operation, changes)
            else:
                _insert_list_field(insert, operation, changes)
        elif isinstance(operation, DeleteParagraph):
            paragraph = paragraphs[operation.index]
            changes.add(operation.op, paragraph.text, "", index=operation.index)
            _remove_paragraph(paragraph)
        elif isinstance(operation, InsertTable):
            table = _add_table(document, operation)
            if operation.index != "end":
                paragraphs[operation.index]._p.addprevious(table._tbl)
            index = insert_positions[number]
            tables.insert(index, table)
            _format_table(table, FormatTable(
                op="format_table", table_index=index, header_row_count=int(operation.headers is not None),
                border_style=operation.border_style, table_align=operation.table_align,
            ))
            changes.add(
                operation.op, "", " | ".join(operation.headers or operation.rows[0]),
                index=operation.index, table_index=index, rows=len(table.rows), cols=len(table.columns),
                properties={"border_style": operation.border_style, "table_align": operation.table_align},
            )
        elif isinstance(operation, DeleteTableRow):
            _delete_table_row(tables[operation.table_index], operation, changes)
        elif isinstance(operation, FormatTable):
            for index in _table_indices(operation.table_index, len(tables)):
                table = tables[index]
                _format_table(table, operation)
                changes.formatting(
                    operation, 1, table_index=index, rows=len(table.rows), cols=len(table.columns),
                )
        elif isinstance(operation, UpdateTableCell):
            table = tables[operation.table_index]
            cell = _cell_at(table.rows[operation.row], len(table.columns), operation.row, operation.col)
            changes.add(
                operation.op, cell.text, operation.text,
                table_index=operation.table_index, row=operation.row, col=operation.col,
            )
            first, *others = cell.paragraphs
            _update_paragraph(first, operation.text)
            for paragraph in others:
                _remove_paragraph(paragraph)
        elif isinstance(operation, AddTableRow):
            table = tables[operation.table_index]
            row = table.add_row()
            for cell, value in zip(row.cells, operation.cells, strict=True):
                cell.text = value
            changes.add(
                operation.op, "", " | ".join(operation.cells),
                table_index=operation.table_index, row=len(table.rows) - 1,
            )
    if any(isinstance(op, (_ContentsField, InsertCaption)) for op in operations):
        _enable_update_fields(document)
        _field_diagnostics(document, changes)
    return changes


def edit_docx(
    file_path: str,
    operations: _Operations,
    output_path: str | None = None,
    confirm: bool = False,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Preview up to 100 Word edits by original paragraph and current table/row indices. Confirm to save."""
    if not isinstance(confirm, bool) or not isinstance(overwrite, bool):
        raise ValueError("confirm and overwrite must be booleans.")
    source = _docx_path(file_path, writable=output_path is None)
    target = source if output_path is None else _docx_path(output_path, writable=True)
    can_replace = overwrite or target == source
    if target != source:
        check_output(target, overwrite)
    validated = _OPERATION_INPUT.validate_python(operations, strict=True)
    document, _ = _open_document(source)
    changes = _apply_operations(document, validated)
    result = {
        "confirmed": confirm,
        "applied": confirm,
        "source_path": str(source),
        "target_path": str(target),
        "operations_count": len(validated),
        "changes_count": changes.count,
        "changes": changes.items,
        "changes_truncated": changes.truncated,
        "skipped_protected_paragraphs": sorted(changes.skipped_protected_paragraphs),
    }
    if confirm:
        result["size_bytes"] = _save_document(document, target, can_replace)
    return result


class Heading(_Input):
    type: Literal["heading"]
    text: str
    level: int = Field(default=1, ge=1, le=4)


class ParagraphBlock(_Input):
    type: Literal["paragraph"]
    text: str
    bold: bool = False
    italic: bool = False
    align: _Align | None = None


class ListBlock(_Input):
    type: Literal["bullet_list", "numbered_list"]
    items: list[str] = Field(min_length=1)


class TableBlock(_Input):
    type: Literal["table"]
    headers: list[str] | None = None
    rows: list[list[str]]


class PageBreak(_Input):
    type: Literal["page_break"]


class ImageBlock(_Input):
    type: Literal["image"]
    path: str
    width_inches: float | None = Field(default=None, ge=0.5, le=7.5)


Block = Annotated[
    Heading | ParagraphBlock | ListBlock | TableBlock | PageBreak | ImageBlock,
    Field(discriminator="type"),
]
_Blocks = Annotated[list[Block], Field(min_length=1)]
_BLOCK_INPUT = TypeAdapter(_Blocks)


def _table_values(block: TableBlock | InsertTable) -> list[list[str]]:
    rows = block.rows if block.headers is None else [block.headers, *block.rows]
    if not rows or not 1 <= len(rows[0]) <= 63:
        raise ValueError("A table needs at least one row and 1 to 63 columns.")
    columns = len(rows[0])
    if any(len(row) != columns for row in rows):
        raise ValueError("Table headers and rows must have the same number of columns.")
    return rows


def _add_table(document: WordDocument, block: TableBlock | InsertTable) -> Table:
    rows = _table_values(block)
    # An existing document may have no built-in Table Grid style. InsertTable
    # sets explicit borders, while create_docx keeps its original style.
    style = "Table Grid" if isinstance(block, TableBlock) else None
    table = document.add_table(rows=len(rows), cols=len(rows[0]), style=style)
    for index, (row, values) in enumerate(zip(table.rows, rows, strict=True)):
        for cell, value in zip(row.cells, values, strict=True):
            run = cell.paragraphs[0].add_run(value)
            if index == 0 and block.headers is not None:
                run.bold = True
    return table


def _image_source(path: str) -> Path:
    source = checked_path(path)
    if source.suffix.lower() not in _IMAGE_EXTENSIONS:
        raise ValueError("Expected a PNG, JPEG, BMP, GIF or TIFF image.")
    if not source.is_file():
        raise FileNotFoundError(f"Image not found: {source}")
    return source


def _add_picture(target: WordDocument | Run, source: Path, width: int | None) -> None:
    try:
        with source.open("rb") as stream:
            target.add_picture(stream, width=width)
    except (InvalidImageStreamError, UnexpectedEndOfFileError, UnrecognizedImageError) as exc:
        raise ValueError(f"Invalid or unsupported image: {source.name}") from exc


def _set_document_font(document: WordDocument) -> None:
    styles = document.styles
    _set_font_name(styles["Normal"].font, _DEFAULT_FONT_NAME)
    # The template defines its own theme fonts for titles and headings.
    for fonts in styles.element.iter(qn("w:rFonts")):
        if _FONT_THEME_ATTRIBUTES.intersection(fonts.attrib):
            _set_script_fonts(fonts, _DEFAULT_FONT_NAME)


def create_docx(
    file_path: str,
    blocks: _Blocks,
    title: str | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Create a Word document from ordered headings, paragraphs, lists, tables, page breaks and images."""
    target = _docx_path(file_path, writable=True)
    check_output(target, overwrite)
    validated = _BLOCK_INPUT.validate_python(blocks, strict=True)
    document = Document()
    _set_document_font(document)
    if title is not None:
        if not isinstance(title, str):
            raise ValueError("title must be a string.")
        document.add_heading(title, level=0)
        document.core_properties.title = title[:255]
    for block in validated:
        if isinstance(block, Heading):
            document.add_heading(block.text, level=block.level)
        elif isinstance(block, ParagraphBlock):
            paragraph = document.add_paragraph()
            run = paragraph.add_run(block.text)
            run.bold = block.bold
            run.italic = block.italic
            if block.align:
                paragraph.alignment = _ALIGNMENT[block.align]
        elif isinstance(block, ListBlock):
            style = "List Bullet" if block.type == "bullet_list" else "List Number"
            for item in block.items:
                document.add_paragraph(item, style=style)
        elif isinstance(block, TableBlock):
            _add_table(document, block)
        elif isinstance(block, PageBreak):
            document.add_page_break()
        elif isinstance(block, ImageBlock):
            width = Inches(block.width_inches) if block.width_inches is not None else None
            _add_picture(document, _image_source(block.path), width)
    return {
        "created": True,
        "path": str(target),
        "size_bytes": _save_document(document, target, overwrite),
        "paragraph_count": len(document.paragraphs),
        "table_count": len(document.tables),
    }


def register_docx_tools(mcp: FastMCP) -> None:
    from tools.shared.annotations import (
        READ_ONLY_LOCAL,
        WRITE_DESTRUCTIVE_LOCAL,
        WRITE_LOCAL,
    )

    mcp.tool(description=read_docx.__doc__, annotations=READ_ONLY_LOCAL)(read_docx)
    mcp.tool(
        description=(
            "Preview Word edits, including insert_toc, insert_caption and insert_lof_lot for automatic lists. "
            "Use original paragraph indices and current table/row indices. Repeat with confirm=true. "
            "Omit output_path for in-place edits or supply a writable .docx copy."
        ),
        annotations=WRITE_DESTRUCTIVE_LOCAL,
    )(edit_docx)
    mcp.tool(
        description="Create a .docx with Times New Roman by default from styled blocks and allowed local images.",
        annotations=WRITE_LOCAL,
    )(create_docx)
