import re
import zipfile
import zlib
from collections.abc import Iterator
from io import BytesIO
from pathlib import Path
from typing import Annotated, Any, Literal

from docx import Document
from docx.document import Document as WordDocument
from docx.enum.section import WD_ORIENT
from docx.enum.style import WD_STYLE_TYPE
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.image.exceptions import InvalidImageStreamError, UnexpectedEndOfFileError, UnrecognizedImageError
from docx.oxml.ns import qn
from docx.section import Section
from docx.shared import Cm, Inches, Pt, RGBColor
from docx.styles.style import ParagraphStyle
from docx.table import Table, _Cell, _Row
from docx.text.font import Font
from docx.text.paragraph import Paragraph
from docx.text.run import Run
from fastmcp import FastMCP
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator

from tools.safe_io import atomic_output, check_output, checked_path

_MAX_ARCHIVE_BYTES = 25 * 1024 * 1024
_MAX_ENTRIES = 2000
_MAX_UNCOMPRESSED_BYTES = 100 * 1024 * 1024
_MAX_CHANGES = 50
_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".tif", ".tiff"}
_ALIGNMENT = {
    "left": WD_ALIGN_PARAGRAPH.LEFT,
    "center": WD_ALIGN_PARAGRAPH.CENTER,
    "right": WD_ALIGN_PARAGRAPH.RIGHT,
    "justify": WD_ALIGN_PARAGRAPH.JUSTIFY,
}
_ALIGNMENT_NAMES = {value: name for name, value in _ALIGNMENT.items()}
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


def _story_paragraphs(container, include_tables: bool) -> Iterator[Paragraph]:
    for block in container.iter_inner_content():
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
        return self.truncated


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


def read_docx(
    file_path: str,
    include_headers_footers: bool = False,
    max_chars: int = 25000,
) -> dict[str, Any]:
    """Read indexed paragraphs, styles, first-section layout, tables and optional section text."""
    if type(max_chars) is not int or not 1 <= max_chars <= 60000:
        raise ValueError("max_chars must be between 1 and 60000.")
    if not isinstance(include_headers_footers, bool):
        raise ValueError("include_headers_footers must be a boolean.")
    source = _docx_path(file_path)
    document, size = _open_document(source)
    paragraphs = document.paragraphs
    tables = document.tables
    result = {
        "path": str(source),
        "size_bytes": size,
        "paragraph_count": len(paragraphs),
        "table_count": len(tables),
        "available_styles": [
            style.name for style in document.styles if style.type == WD_STYLE_TYPE.PARAGRAPH
        ],
        "page_setup": _page_setup(document.sections[0]) if len(document.sections) else None,
        "paragraphs": [],
        "tables": [],
    }
    budget = _ReadBudget(max_chars)
    for index, paragraph in enumerate(paragraphs):
        if budget.full():
            break
        style = paragraph.style
        result["paragraphs"].append({
            "index": index,
            "style": style.name[:120] if style is not None else None,
            "align": _paragraph_alignment(paragraph, style),
            "text": budget.take(paragraph.text),
        })
    for index, table in enumerate(tables):
        if budget.full():
            break
        cols = len(table.columns)
        data = []
        result["tables"].append({
            "table_index": index, "rows": len(table.rows), "cols": cols, "data": data,
        })
        budget.items_left -= 1
        for row in table.rows:
            if budget.full():
                break
            values = []
            cells = _row_cells(row, cols)
            for col in range(cols):
                if budget.full():
                    break
                offset = col - row.grid_cols_before
                values.append(budget.take(cells[offset].text if 0 <= offset < len(cells) else ""))
            data.append(values)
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
                entry[name] = budget.take("\n".join(p.text for p in _story_paragraphs(story, True)))
            result["headers_footers"].append(entry)
    result["truncated"] = budget.truncated
    return result


class _Input(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


_Index = Annotated[int, Field(ge=0)]


class ReplaceText(_Input):
    op: Literal["replace_text"]
    old_text: str = Field(min_length=1)
    new_text: str
    case_sensitive: bool = True
    include_tables: bool = True
    include_headers_footers: bool = False
    replace_all: bool = True


class UpdateParagraph(_Input):
    op: Literal["update_paragraph"]
    index: _Index
    text: str
    style: str | None = None


class InsertParagraph(_Input):
    op: Literal["insert_paragraph"]
    index: _Index | Literal["end"]
    text: str
    style: str | None = None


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


class _Formatting(_Input):
    font_name: str | None = None
    font_size_pt: float | None = Field(default=None, ge=6, le=72)
    bold: bool | None = None
    italic: bool | None = None
    underline: bool | None = None
    color_hex: str | None = Field(default=None, pattern=r"^#?[0-9a-fA-F]{6}$")
    align: _Align | None = None
    line_spacing: float | None = Field(default=None, ge=0.5, le=4)
    space_before_pt: _Space | None = None
    space_after_pt: _Space | None = None
    first_line_indent_cm: float | None = Field(default=None, ge=-5, le=10)
    left_indent_cm: float | None = Field(default=None, ge=0, le=10)

    @field_validator("font_name")
    @classmethod
    def validate_font(cls, name: str | None) -> str | None:
        if name is not None and (not name.strip() or any(ord(char) < 32 for char in name)):
            raise ValueError("font_name must be a non-empty font name without control characters.")
        return name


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
    | FormatParagraphs | UpdateStyle | SetPageSetup,
    Field(discriminator="op"),
]
_Operations = Annotated[list[Operation], Field(min_length=1, max_length=100)]
_OPERATION_INPUT = TypeAdapter(_Operations)


def _cell_at(table: Table, row: int, col: int) -> _Cell:
    current = table.rows[row]
    cells = _row_cells(current, len(table.columns))
    offset = col - current.grid_cols_before
    if not 0 <= offset < len(cells):
        raise ValueError(f"No cell at row {row}, column {col}.")
    return cells[offset]


def _check_paragraph_style(document: WordDocument, name: str | None) -> None:
    if name is not None and (
        name not in document.styles or document.styles[name].type != WD_STYLE_TYPE.PARAGRAPH
    ):
        raise ValueError(f"Invalid paragraph style: {name}")


def _validate_operations(
    document: WordDocument, operations: _Operations, paragraphs: list[Paragraph], tables: list[Table],
) -> None:
    deleted = set()
    sections = list(document.sections)
    sized = set()
    row_counts = [len(table.rows) for table in tables]
    for number, operation in enumerate(operations):
        if isinstance(operation, ReplaceText):
            continue
        if isinstance(operation, SetPageSetup):
            index = operation.section_index
            if index != "all" and index >= len(sections):
                raise ValueError(f"Operation {number}: section_index {index} is out of range.")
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
        if isinstance(operation, (UpdateParagraph, DeleteParagraph, InsertParagraph)):
            index = operation.index
            if index != "end" and (index >= len(paragraphs) or index in deleted):
                raise ValueError(f"Operation {number}: paragraph index {index} is out of range or deleted.")
            if isinstance(operation, DeleteParagraph):
                deleted.add(index)
                # A paragraph can own the section break removed with it.
                props = paragraphs[index]._p.pPr
                if props is not None and props.sectPr is not None:
                    sections = [s for s in sections if s._sectPr is not props.sectPr]
            else:
                _check_paragraph_style(document, operation.style)
            continue
        index = operation.table_index
        if index >= len(tables):
            raise ValueError(f"Operation {number}: table_index {index} is out of range.")
        table = tables[index]
        cols = len(table.columns)
        if isinstance(operation, AddTableRow):
            if len(operation.cells) != cols:
                raise ValueError(f"Table {index} requires {cols} cells per row.")
            row_counts[index] += 1
        else:
            if operation.row >= row_counts[index] or operation.col >= cols:
                raise ValueError(f"Operation {number}: row or col out of range for table {index}.")
            if operation.row < len(table.rows):
                _cell_at(table, operation.row, operation.col)


class _Changes:
    def __init__(self):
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
        self, operation: FormatParagraphs | UpdateStyle | SetPageSetup,
        count: int, **summary: Any,
    ) -> None:
        properties = operation.model_dump(
            exclude_none=True, exclude={"op", "indices", "style_filter", "style_name", "section_index"},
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


def _replace_text(document: WordDocument, operation: ReplaceText, changes: _Changes) -> None:
    flags = 0 if operation.case_sensitive else re.IGNORECASE
    pattern = re.compile(re.escape(operation.old_text), flags)
    added = 0
    for paragraph in _replacement_paragraphs(document, operation):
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
                _set_run_text(run, "".join(fragments))
            start = end
            if match is None:
                break
        if not operation.replace_all:
            return


def _set_font_name(font: Font, name: str) -> None:
    font.name = name
    # Word gives theme references precedence over the explicit script fonts.
    fonts = font._element.get_or_add_rPr().get_or_add_rFonts()
    for script in ("ascii", "hAnsi", "cs", "eastAsia"):
        fonts.set(qn(f"w:{script}"), name)
    for theme in ("asciiTheme", "hAnsiTheme", "cstheme", "csTheme", "eastAsiaTheme"):
        fonts.attrib.pop(qn(f"w:{theme}"), None)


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


def _apply_operations(document: WordDocument, operations: _Operations) -> _Changes:
    paragraphs = document.paragraphs
    tables = document.tables
    _validate_operations(document, operations, paragraphs, tables)
    changes = _Changes()
    for operation in operations:
        if isinstance(operation, ReplaceText):
            _replace_text(document, operation, changes)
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
            _update_paragraph(paragraph, operation.text)
            if operation.style is not None:
                paragraph.style = operation.style
        elif isinstance(operation, InsertParagraph):
            if operation.index == "end":
                document.add_paragraph(operation.text, operation.style)
            else:
                paragraphs[operation.index].insert_paragraph_before(operation.text, operation.style)
            changes.add(operation.op, "", operation.text, index=operation.index)
        elif isinstance(operation, DeleteParagraph):
            paragraph = paragraphs[operation.index]
            changes.add(operation.op, paragraph.text, "", index=operation.index)
            _remove_paragraph(paragraph)
        elif isinstance(operation, UpdateTableCell):
            cell = _cell_at(tables[operation.table_index], operation.row, operation.col)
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
    return changes


def edit_docx(
    file_path: str,
    operations: _Operations,
    output_path: str | None = None,
    confirm: bool = False,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Preview up to 100 Word edits against original zero-based indices. Repeat with confirm=true to save."""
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


def _add_table(document: WordDocument, block: TableBlock) -> None:
    rows = block.rows if block.headers is None else [block.headers, *block.rows]
    if not rows or not 1 <= len(rows[0]) <= 63:
        raise ValueError("A table needs at least one row and 1 to 63 columns.")
    columns = len(rows[0])
    if any(len(row) != columns for row in rows):
        raise ValueError("Table headers and rows must have the same number of columns.")
    table = document.add_table(rows=len(rows), cols=columns, style="Table Grid")
    for index, (row, values) in enumerate(zip(table.rows, rows, strict=True)):
        for cell, value in zip(row.cells, values, strict=True):
            run = cell.paragraphs[0].add_run(value)
            if index == 0 and block.headers is not None:
                run.bold = True


def _add_picture(document: WordDocument, block: ImageBlock) -> None:
    source = checked_path(block.path)
    if source.suffix.lower() not in _IMAGE_EXTENSIONS:
        raise ValueError("Expected a PNG, JPEG, BMP, GIF or TIFF image.")
    if not source.is_file():
        raise FileNotFoundError(f"Image not found: {source}")
    width = Inches(block.width_inches) if block.width_inches is not None else None
    try:
        with source.open("rb") as stream:
            document.add_picture(stream, width=width)
    except (InvalidImageStreamError, UnexpectedEndOfFileError, UnrecognizedImageError) as exc:
        raise ValueError(f"Invalid or unsupported image: {source.name}") from exc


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
            _add_picture(document, block)
    return {
        "created": True,
        "path": str(target),
        "size_bytes": _save_document(document, target, overwrite),
        "paragraph_count": len(document.paragraphs),
        "table_count": len(document.tables),
    }


def register_docx_tools(mcp: FastMCP) -> None:
    mcp.tool(description="Read indexed Word paragraphs, tables and optional section headers/footers")(read_docx)
    mcp.tool(
        description=(
            "Preview Word edits by original zero-based indices, then repeat with confirm=true. "
            "Omit output_path for in-place edits or supply a writable .docx copy."
        )
    )(edit_docx)
    mcp.tool(
        description="Create a .docx from styled blocks and allowed local images in a writable directory"
    )(create_docx)
