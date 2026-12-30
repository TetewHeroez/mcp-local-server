import math
import re
import zipfile
import zlib
from collections.abc import Iterator
from copy import deepcopy
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from PIL import Image, ImageOps, UnidentifiedImageError
from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.dml.color import RGBColor
from pptx.enum.chart import XL_CHART_TYPE, XL_LEGEND_POSITION
from pptx.enum.shapes import MSO_SHAPE_TYPE, PP_PLACEHOLDER
from pptx.enum.text import MSO_ANCHOR, MSO_AUTO_SIZE, PP_ALIGN
from pptx.oxml import parse_xml
from pptx.oxml.ns import qn
from pptx.oxml.xmlchemy import OxmlElement
from pptx.presentation import Presentation as PptxPresentation
from pptx.util import Inches, Pt
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

from tools.shared.safe_io import atomic_output, check_output, checked_path

_MAX_ARCHIVE_BYTES = 50 * 1024 * 1024
_MAX_ENTRIES = 3000
_MAX_UNCOMPRESSED_BYTES = 150 * 1024 * 1024
_MAX_IMAGE_BYTES = 25 * 1024 * 1024
_MAX_OPERATIONS = 300
_MAX_DUPLICATE_COUNT = 20
_MAX_SELECT_SLIDES = 200
_MAX_LAYOUT_ISSUES = 50
_MAX_CONTAIN_CANVAS_PX = 2400
_EMU_PER_INCH = 914400
_POINTS_PER_INCH = 72.0
_PREVIEW_CHARS = 160
_DEFAULT_MIN_FONT_PT = 9.0
_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".tif", ".tiff"}
_ALLOWED_LINK_SCHEMES = ("http://", "https://", "mailto:")

_DEFAULT_MARGIN_LR_IN = 0.1
_DEFAULT_MARGIN_TB_IN = 0.05

_ALIGN_MAP = {
    "left": PP_ALIGN.LEFT,
    "center": PP_ALIGN.CENTER,
    "right": PP_ALIGN.RIGHT,
    "justify": PP_ALIGN.JUSTIFY,
}
_ALIGN_NAMES = {value: key for key, value in _ALIGN_MAP.items()}

_VERTICAL_ANCHOR_MAP = {
    "top": MSO_ANCHOR.TOP,
    "middle": MSO_ANCHOR.MIDDLE,
    "bottom": MSO_ANCHOR.BOTTOM,
}

_CHART_TYPE_MAP = {
    "column_clustered": XL_CHART_TYPE.COLUMN_CLUSTERED,
    "column_stacked": XL_CHART_TYPE.COLUMN_STACKED,
    "bar_clustered": XL_CHART_TYPE.BAR_CLUSTERED,
    "bar_stacked": XL_CHART_TYPE.BAR_STACKED,
    "line": XL_CHART_TYPE.LINE,
    "line_markers": XL_CHART_TYPE.LINE_MARKERS,
    "pie": XL_CHART_TYPE.PIE,
    "doughnut": XL_CHART_TYPE.DOUGHNUT,
    "area": XL_CHART_TYPE.AREA,
}

_LEGEND_POSITION_MAP = {
    "bottom": XL_LEGEND_POSITION.BOTTOM,
    "top": XL_LEGEND_POSITION.TOP,
    "left": XL_LEGEND_POSITION.LEFT,
    "right": XL_LEGEND_POSITION.RIGHT,
    "corner": XL_LEGEND_POSITION.CORNER,
}

_THEME_COLOR_SLOTS = (
    "dk1",
    "lt1",
    "dk2",
    "lt2",
    "accent1",
    "accent2",
    "accent3",
    "accent4",
    "accent5",
    "accent6",
    "hlink",
    "folHlink",
)
_DEFAULT_CLR_MAP = {
    "bg1": "lt1",
    "tx1": "dk1",
    "bg2": "lt2",
    "tx2": "dk2",
    "accent1": "accent1",
    "accent2": "accent2",
    "accent3": "accent3",
    "accent4": "accent4",
    "accent5": "accent5",
    "accent6": "accent6",
    "hlink": "hlink",
    "folHlink": "folHlink",
}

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

_REL_NS_PREFIX = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_SKIP_CLONE_RELTYPES = {
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout",
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/notesSlide",
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/comments",
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/commentAuthors",
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideUpdateInfo",
}

_BOILERPLATE_PATTERNS = (
    "alternative resources",
    "you can delete this slide",
    "instructions for use",
    "use our editable graphic resources",
    "and our sets of editable icons",
    "here is where your presentation begins",
    "youremail@freepik.com",
    "mercury is the closest planet",
    "venus has a beautiful name",
    "despite being red, mars",
    "jupiter is the biggest planet",
    "saturn is a gas giant",
    "neptune is the farthest planet",
    "lorem ipsum",
    "big numbers catch your audience",
    "a picture is worth a thousand words",
    "a picture always reinforces the concept",
    "contents of this template",
    "slidesgo introduces its latest feature",
)

_HEX_COLOR_RE = re.compile(r"^#?([0-9A-Fa-f]{6})$")


@dataclass(frozen=True)
class _Transform:
    ox: float = 0.0
    oy: float = 0.0
    sx: float = 1.0
    sy: float = 1.0

    def map_bounds(
        self,
        left: int,
        top: int,
        width: int,
        height: int,
    ) -> tuple[int, int, int, int]:
        return (
            int(round(self.ox + left * self.sx)),
            int(round(self.oy + top * self.sy)),
            max(0, int(round(width * self.sx))),
            max(0, int(round(height * self.sy))),
        )

    def inverse_bounds(
        self,
        abs_left: int,
        abs_top: int,
        abs_width: int,
        abs_height: int,
    ) -> tuple[int, int, int, int]:
        sx = self.sx if abs(self.sx) > 1e-9 else 1.0
        sy = self.sy if abs(self.sy) > 1e-9 else 1.0
        return (
            int(round((abs_left - self.ox) / sx)),
            int(round((abs_top - self.oy) / sy)),
            max(1, int(round(abs_width / sx))),
            max(1, int(round(abs_height / sy))),
        )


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


def _parse_hex_color(value: str, field_name: str = "color_hex") -> RGBColor:
    match = _HEX_COLOR_RE.match(value.strip())
    if not match:
        raise ValueError(f"{field_name} must be a 6-digit hex color like '#322a23' or '322a23'.")
    return RGBColor.from_string(match.group(1).upper())


def _validate_hyperlink(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("hyperlink must not be empty.")
    lower = cleaned.lower()
    if not any(lower.startswith(prefix) for prefix in _ALLOWED_LINK_SCHEMES):
        raise ValueError("hyperlink must start with http://, https://, or mailto:.")
    return cleaned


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


def _emu_to_in(value: int | float | None) -> float:
    if not value:
        return 0.0
    return round(float(value) / _EMU_PER_INCH, 3)


def _in_to_emu(value: float) -> int:
    return int(round(value * _EMU_PER_INCH))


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


def _compose_group_transform(group_shape: Any, parent: _Transform) -> _Transform:
    grp_sp_pr = group_shape._element.find(qn("p:grpSpPr"))
    if grp_sp_pr is None:
        return parent
    xfrm = grp_sp_pr.find(qn("a:xfrm"))
    if xfrm is None:
        return parent
    off = xfrm.find(qn("a:off"))
    ext = xfrm.find(qn("a:ext"))
    ch_off = xfrm.find(qn("a:chOff"))
    ch_ext = xfrm.find(qn("a:chExt"))
    if off is None or ext is None or ch_off is None or ch_ext is None:
        return parent
    try:
        gx = float(off.get("x", "0"))
        gy = float(off.get("y", "0"))
        gcx = float(ext.get("cx", "0"))
        gcy = float(ext.get("cy", "0"))
        chx = float(ch_off.get("x", "0"))
        chy = float(ch_off.get("y", "0"))
        chcx = float(ch_ext.get("cx", "0"))
        chcy = float(ch_ext.get("cy", "0"))
    except (TypeError, ValueError):
        return parent
    if chcx <= 0 or chcy <= 0 or gcx <= 0 or gcy <= 0:
        return parent
    new_sx = parent.sx * (gcx / chcx)
    new_sy = parent.sy * (gcy / chcy)
    new_ox = parent.ox + gx * parent.sx - chx * new_sx
    new_oy = parent.oy + gy * parent.sy - chy * new_sy
    return _Transform(ox=new_ox, oy=new_oy, sx=new_sx, sy=new_sy)


def _iter_shapes_with_bounds(
    shapes: Any,
    *,
    parent_transform: _Transform | None = None,
    in_group: bool = False,
    group_id: int | None = None,
) -> Iterator[tuple[Any, bool, int | None, tuple[int, int, int, int], _Transform]]:
    transform = parent_transform if parent_transform is not None else _Transform()
    for shape in shapes:
        left = int(getattr(shape, "left", 0) or 0)
        top = int(getattr(shape, "top", 0) or 0)
        width = int(getattr(shape, "width", 0) or 0)
        height = int(getattr(shape, "height", 0) or 0)
        bounds = transform.map_bounds(left, top, width, height)
        yield shape, in_group, group_id, bounds, transform
        if getattr(shape, "shape_type", None) == MSO_SHAPE_TYPE.GROUP:
            child_transform = _compose_group_transform(shape, transform)
            yield from _iter_shapes_with_bounds(
                shape.shapes,
                parent_transform=child_transform,
                in_group=True,
                group_id=shape.shape_id,
            )


def _iter_shapes(shapes: Any, *, in_group: bool = False) -> Iterator[tuple[Any, bool]]:
    for shape, grouped, _, _, _ in _iter_shapes_with_bounds(shapes, in_group=in_group):
        yield shape, grouped


def _extract_theme_context(presentation: PptxPresentation) -> tuple[dict[str, Any], dict[str, str]]:
    """Extract presentation theme palette/fonts and slide-master color map."""
    theme_info: dict[str, Any] = {
        "color_scheme_name": "",
        "colors": {},
        "font_scheme_name": "",
        "major_font": None,
        "minor_font": None,
    }
    clr_map = dict(_DEFAULT_CLR_MAP)

    masters = list(presentation.slide_masters)
    if not masters:
        return theme_info, clr_map
    master = masters[0]

    try:
        clr_map_el = master._element.find(qn("p:clrMap"))
        if clr_map_el is not None:
            for key in list(clr_map):
                mapped = clr_map_el.get(key)
                if mapped:
                    clr_map[key] = mapped
    except Exception:
        pass

    theme_part = None
    try:
        for rel in master.part.rels.values():
            if not rel.is_external and rel.reltype.endswith("/theme"):
                theme_part = rel.target_part
                break
    except Exception:
        theme_part = None

    if theme_part is None:
        return theme_info, clr_map

    try:
        root = parse_xml(theme_part.blob)
    except Exception:
        return theme_info, clr_map

    theme_elements = root.find(qn("a:themeElements"))
    if theme_elements is None:
        return theme_info, clr_map

    clr_scheme = theme_elements.find(qn("a:clrScheme"))
    if clr_scheme is not None:
        theme_info["color_scheme_name"] = clr_scheme.get("name", "") or ""
        colors: dict[str, str] = {}
        for slot in _THEME_COLOR_SLOTS:
            slot_el = clr_scheme.find(qn(f"a:{slot}"))
            if slot_el is None:
                continue
            srgb = slot_el.find(qn("a:srgbClr"))
            if srgb is not None and srgb.get("val"):
                val = srgb.get("val", "").strip().upper()
                if len(val) == 6:
                    colors[slot] = f"#{val}"
                    continue
            sys_clr = slot_el.find(qn("a:sysClr"))
            if sys_clr is not None:
                val = (sys_clr.get("lastClr") or "").strip().upper()
                if len(val) == 6:
                    colors[slot] = f"#{val}"
        theme_info["colors"] = colors

    font_scheme = theme_elements.find(qn("a:fontScheme"))
    if font_scheme is not None:
        theme_info["font_scheme_name"] = font_scheme.get("name", "") or ""
        major = font_scheme.find(qn("a:majorFont"))
        if major is not None:
            latin = major.find(qn("a:latin"))
            if latin is not None and latin.get("typeface"):
                theme_info["major_font"] = latin.get("typeface")
        minor = font_scheme.find(qn("a:minorFont"))
        if minor is not None:
            latin = minor.find(qn("a:latin"))
            if latin is not None and latin.get("typeface"):
                theme_info["minor_font"] = latin.get("typeface")

    return theme_info, clr_map


def _resolve_color_from_fill_el(
    solid_fill: Any,
    theme_colors: dict[str, str],
    clr_map: dict[str, str],
) -> str | None:
    if solid_fill is None:
        return None
    srgb = solid_fill.find(qn("a:srgbClr"))
    if srgb is not None and srgb.get("val"):
        val = srgb.get("val", "").strip().upper()
        if len(val) == 6:
            return f"#{val}"
    scheme = solid_fill.find(qn("a:schemeClr"))
    if scheme is not None and scheme.get("val"):
        scheme_key = scheme.get("val", "").strip()
        mapped = clr_map.get(scheme_key, scheme_key)
        if mapped in theme_colors:
            return theme_colors[mapped]
        if scheme_key in theme_colors:
            return theme_colors[scheme_key]
    return None


def _resolve_typeface(raw: str | None, theme_info: dict[str, Any]) -> str | None:
    if not raw:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if cleaned.startswith("+mj"):
        return theme_info.get("major_font") or cleaned
    if cleaned.startswith("+mn"):
        return theme_info.get("minor_font") or cleaned
    return cleaned


def _extract_rpr_font_name(rpr: Any, theme_info: dict[str, Any]) -> str | None:
    if rpr is None:
        return None
    for tag in ("a:latin", "a:ea", "a:cs"):
        el = rpr.find(qn(tag))
        if el is not None and el.get("typeface"):
            resolved = _resolve_typeface(el.get("typeface"), theme_info)
            if resolved:
                return resolved
    return None


def _extract_shape_font_name(
    shape: Any,
    theme_info: dict[str, Any],
) -> str | None:
    if not getattr(shape, "has_text_frame", False):
        return None
    for paragraph in shape.text_frame.paragraphs:
        for run in paragraph.runs:
            if run.font.name:
                return _resolve_typeface(run.font.name, theme_info)
            name = _extract_rpr_font_name(run._r.find(qn("a:rPr")), theme_info)
            if name:
                return name
        ppr = paragraph._p.find(qn("a:pPr"))
        if ppr is not None:
            name = _extract_rpr_font_name(ppr.find(qn("a:defRPr")), theme_info)
            if name:
                return name
        name = _extract_rpr_font_name(paragraph._p.find(qn("a:endParaRPr")), theme_info)
        if name:
            return name
    tx_body = shape.text_frame._txBody
    lst = tx_body.find(qn("a:lstStyle"))
    if lst is not None:
        for tag in ("a:lvl1pPr", "a:defPPr"):
            lvl = lst.find(qn(tag))
            if lvl is not None:
                name = _extract_rpr_font_name(lvl.find(qn("a:defRPr")), theme_info)
                if name:
                    return name
    _, _, ptype = _placeholder_info(shape)
    if ptype in (PP_PLACEHOLDER.TITLE, PP_PLACEHOLDER.CENTER_TITLE, PP_PLACEHOLDER.VERTICAL_TITLE):
        return theme_info.get("major_font")
    return theme_info.get("minor_font")


def _extract_shape_font_color_hex(
    shape: Any,
    theme_colors: dict[str, str],
    clr_map: dict[str, str],
) -> str | None:
    if not getattr(shape, "has_text_frame", False):
        return None
    for paragraph in shape.text_frame.paragraphs:
        for run in paragraph.runs:
            rpr = run._r.find(qn("a:rPr"))
            if rpr is not None:
                color = _resolve_color_from_fill_el(rpr.find(qn("a:solidFill")), theme_colors, clr_map)
                if color:
                    return color
        ppr = paragraph._p.find(qn("a:pPr"))
        if ppr is not None:
            def_rpr = ppr.find(qn("a:defRPr"))
            if def_rpr is not None:
                color = _resolve_color_from_fill_el(def_rpr.find(qn("a:solidFill")), theme_colors, clr_map)
                if color:
                    return color
        end_rpr = paragraph._p.find(qn("a:endParaRPr"))
        if end_rpr is not None:
            color = _resolve_color_from_fill_el(end_rpr.find(qn("a:solidFill")), theme_colors, clr_map)
            if color:
                return color
    tx_body = shape.text_frame._txBody
    lst = tx_body.find(qn("a:lstStyle"))
    if lst is not None:
        for tag in ("a:lvl1pPr", "a:defPPr"):
            lvl = lst.find(qn(tag))
            if lvl is not None:
                def_rpr = lvl.find(qn("a:defRPr"))
                if def_rpr is not None:
                    color = _resolve_color_from_fill_el(
                        def_rpr.find(qn("a:solidFill")), theme_colors, clr_map
                    )
                    if color:
                        return color
    return None


def _extract_shape_fill_color_hex(
    shape: Any,
    theme_colors: dict[str, str],
    clr_map: dict[str, str],
) -> str | None:
    sp_pr = shape._element.find(qn("p:spPr"))
    if sp_pr is None:
        return None
    if sp_pr.find(qn("a:noFill")) is not None:
        return None
    return _resolve_color_from_fill_el(sp_pr.find(qn("a:solidFill")), theme_colors, clr_map)


def _find_shape_blip_fill(shape: Any) -> tuple[Any | None, Any | None]:
    """Return (blipFill_el, blip_el) for a picture shape or a picture-filled AutoShape."""
    elem = shape._element
    p_blip_fill = elem.find(qn("p:blipFill"))
    if p_blip_fill is not None:
        blip = p_blip_fill.find(qn("a:blip"))
        if blip is not None:
            return p_blip_fill, blip
    sp_pr = elem.find(qn("p:spPr"))
    if sp_pr is not None:
        a_blip_fill = sp_pr.find(qn("a:blipFill"))
        if a_blip_fill is not None:
            blip = a_blip_fill.find(qn("a:blip"))
            if blip is not None:
                return a_blip_fill, blip
    return None, None


def _shape_has_picture(shape: Any) -> bool:
    if getattr(shape, "shape_type", None) == MSO_SHAPE_TYPE.PICTURE:
        return True
    _, blip = _find_shape_blip_fill(shape)
    return blip is not None


def _extract_chart_data(shape: Any, *, include_values: bool) -> dict[str, Any]:
    chart = shape.chart
    chart_type = chart.chart_type.name if hasattr(chart.chart_type, "name") else str(chart.chart_type)
    title = ""
    try:
        if chart.has_title and chart.chart_title.has_text_frame:
            title = (chart.chart_title.text_frame.text or "").strip()
    except Exception:
        title = ""

    categories: list[str] = []
    try:
        if len(chart.plots) > 0:
            for cat in chart.plots[0].categories:
                label = cat.label if hasattr(cat, "label") else cat
                categories.append("" if label is None else str(label))
    except Exception:
        categories = []

    series_items: list[dict[str, Any]] = []
    try:
        for ser in chart.series:
            ser_name = "" if ser.name is None else str(ser.name)
            if include_values:
                vals: list[Any] = []
                try:
                    for v in ser.values:
                        if v is None:
                            vals.append(None)
                        elif isinstance(v, (int, float)) and not isinstance(v, bool):
                            vals.append(round(float(v), 6) if isinstance(v, float) else int(v))
                        else:
                            vals.append(str(v))
                except Exception:
                    vals = []
                series_items.append({"name": ser_name, "values": vals})
            else:
                try:
                    point_count = len(ser.values)
                except Exception:
                    point_count = 0
                series_items.append({"name": ser_name, "point_count": point_count})
    except Exception:
        series_items = []

    has_legend = False
    try:
        has_legend = bool(chart.has_legend)
    except Exception:
        has_legend = False

    if include_values:
        return {
            "chart_type": chart_type,
            "title": title,
            "has_legend": has_legend,
            "categories": categories,
            "series": series_items,
        }
    return {
        "chart_type": chart_type,
        "title": title,
        "has_legend": has_legend,
        "category_count": len(categories),
        "categories_preview": categories[:12],
        "series_count": len(series_items),
        "series_names": [item["name"] for item in series_items],
    }


def _sz_attr_to_pt(element: Any) -> float | None:
    if element is None:
        return None
    raw = element.get("sz")
    if not raw:
        return None
    try:
        pt = int(raw) / 100.0
    except (TypeError, ValueError):
        return None
    return pt if pt > 0 else None


def _extract_lststyle_font_pt(tx_body_or_style: Any) -> float | None:
    if tx_body_or_style is None:
        return None
    lst = tx_body_or_style.find(qn("a:lstStyle"))
    container = lst if lst is not None else tx_body_or_style
    for tag in ("a:lvl1pPr", "a:defPPr", "a:lvl2pPr"):
        lvl = container.find(qn(tag))
        if lvl is not None:
            pt = _sz_attr_to_pt(lvl.find(qn("a:defRPr")))
            if pt is not None:
                return pt
    return None


def _resolve_master_font_pt(slide: Any, ptype: Any) -> float | None:
    if slide is None:
        return None
    try:
        master = slide.slide_layout.slide_master
        tx_styles = master._element.find(qn("p:txStyles"))
    except Exception:
        return None
    if tx_styles is None:
        return None
    if ptype in (PP_PLACEHOLDER.TITLE, PP_PLACEHOLDER.CENTER_TITLE, PP_PLACEHOLDER.VERTICAL_TITLE):
        style_tags = ("p:titleStyle", "p:otherStyle")
    elif ptype in (PP_PLACEHOLDER.BODY, PP_PLACEHOLDER.SUBTITLE, PP_PLACEHOLDER.OBJECT):
        style_tags = ("p:bodyStyle", "p:otherStyle")
    else:
        style_tags = ("p:otherStyle", "p:bodyStyle")
    for style_tag in style_tags:
        node = tx_styles.find(qn(style_tag))
        pt = _extract_lststyle_font_pt(node)
        if pt is not None:
            return pt
    return None


def _estimate_font_pt(shape: Any, slide: Any = None) -> float:
    sizes: list[float] = []
    if getattr(shape, "has_text_frame", False):
        for paragraph in shape.text_frame.paragraphs:
            for run in paragraph.runs:
                if run.font.size is not None:
                    sizes.append(float(run.font.size.pt))
                else:
                    pt = _sz_attr_to_pt(run._r.find(qn("a:rPr")))
                    if pt is not None:
                        sizes.append(pt)
            if not sizes:
                if paragraph.font.size is not None:
                    sizes.append(float(paragraph.font.size.pt))
                else:
                    ppr = paragraph._p.find(qn("a:pPr"))
                    if ppr is not None:
                        pt = _sz_attr_to_pt(ppr.find(qn("a:defRPr")))
                        if pt is not None:
                            sizes.append(pt)
                    pt = _sz_attr_to_pt(paragraph._p.find(qn("a:endParaRPr")))
                    if pt is not None:
                        sizes.append(pt)
        if not sizes:
            tx_body = shape.text_frame._txBody
            pt = _extract_lststyle_font_pt(tx_body)
            if pt is not None:
                sizes.append(pt)
    if sizes:
        return round(sum(sizes) / len(sizes), 1)

    p_idx, _, ptype = _placeholder_info(shape)
    if slide is not None and p_idx is not None:
        try:
            for layout_ph in slide.slide_layout.placeholders:
                lp_idx, _, _ = _placeholder_info(layout_ph)
                if lp_idx == p_idx and getattr(layout_ph, "has_text_frame", False):
                    pt = _extract_lststyle_font_pt(layout_ph.text_frame._txBody)
                    if pt is not None:
                        return round(pt, 1)
                    for lp in layout_ph.text_frame.paragraphs:
                        ppr = lp._p.find(qn("a:pPr"))
                        if ppr is not None:
                            pt = _sz_attr_to_pt(ppr.find(qn("a:defRPr")))
                            if pt is not None:
                                return round(pt, 1)
                        pt = _sz_attr_to_pt(lp._p.find(qn("a:endParaRPr")))
                        if pt is not None:
                            return round(pt, 1)
        except Exception:
            pass

    if ptype in _PLACEHOLDER_DEFAULT_PT:
        return _PLACEHOLDER_DEFAULT_PT[ptype]

    master_pt = _resolve_master_font_pt(slide, ptype)
    if master_pt is not None:
        return round(master_pt, 1)
    return 18.0


def _shape_has_all_caps(shape: Any) -> bool:
    if not getattr(shape, "has_text_frame", False):
        return False
    for paragraph in shape.text_frame.paragraphs:
        for run in paragraph.runs:
            rpr = run._r.find(qn("a:rPr"))
            if rpr is not None and rpr.get("cap") == "all":
                return True
        ppr = paragraph._p.find(qn("a:pPr"))
        if ppr is not None:
            def_rpr = ppr.find(qn("a:defRPr"))
            if def_rpr is not None and def_rpr.get("cap") == "all":
                return True
    return False


def _shape_is_bold(shape: Any) -> bool:
    if not getattr(shape, "has_text_frame", False):
        return False
    bold_hits = 0
    total_runs = 0
    for paragraph in shape.text_frame.paragraphs:
        for run in paragraph.runs:
            if not run.text:
                continue
            total_runs += 1
            if run.font.bold:
                bold_hits += 1
    return total_runs > 0 and bold_hits >= (total_runs / 2)


def _text_frame_margins_in(shape: Any) -> tuple[float, float, float, float]:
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
    return margin_l, margin_r, margin_t, margin_b


def _char_width_factor(text: str, *, all_caps: bool = False, bold: bool = False) -> float:
    base = 0.54
    letters = [ch for ch in text if ch.isalpha()]
    if all_caps:
        base = 0.65
    elif letters:
        upper_ratio = sum(1 for ch in letters if ch.isupper()) / len(letters)
        base = 0.54 + 0.11 * upper_ratio
    if bold:
        base += 0.03
    return base


def _count_wrapped_lines(text: str, chars_per_line: int) -> int:
    if chars_per_line <= 0:
        return 1
    stripped = text.strip()
    if not stripped:
        return 1
    words = stripped.split()
    lines = 1
    current_len = 0
    for word in words:
        wlen = len(word)
        if current_len == 0:
            if wlen <= chars_per_line:
                current_len = wlen
            else:
                extra_lines, rem = divmod(wlen, chars_per_line)
                lines += extra_lines - (1 if rem == 0 else 0)
                current_len = rem if rem > 0 else chars_per_line
        elif current_len + 1 + wlen <= chars_per_line:
            current_len += 1 + wlen
        else:
            lines += 1
            if wlen <= chars_per_line:
                current_len = wlen
            else:
                extra_lines, rem = divmod(wlen, chars_per_line)
                lines += extra_lines - (1 if rem == 0 else 0)
                current_len = rem if rem > 0 else chars_per_line
    return max(1, lines)


def _paragraph_effective_font_pt(paragraph: Any, fallback_pt: float) -> float:
    sizes: list[float] = []
    for run in paragraph.runs:
        if run.font.size is not None:
            sizes.append(float(run.font.size.pt))
        else:
            pt = _sz_attr_to_pt(run._r.find(qn("a:rPr")))
            if pt is not None:
                sizes.append(pt)
    if sizes:
        return sum(sizes) / len(sizes)
    if paragraph.font.size is not None:
        return float(paragraph.font.size.pt)
    ppr = paragraph._p.find(qn("a:pPr"))
    if ppr is not None:
        pt = _sz_attr_to_pt(ppr.find(qn("a:defRPr")))
        if pt is not None:
            return pt
    return fallback_pt


def _paragraph_spacing_info(paragraph: Any) -> tuple[float, float, float]:
    """Return (line_spacing_multiplier, space_before_pt, space_after_pt)."""
    line_mult = 1.0
    if paragraph.line_spacing is not None:
        try:
            ls = paragraph.line_spacing
            if isinstance(ls, (int, float)) and not isinstance(ls, bool):
                if 0.5 <= float(ls) <= 4.0:
                    line_mult = float(ls)
            elif hasattr(ls, "pt"):
                line_mult = max(0.9, float(ls.pt) / 18.0)
        except Exception:
            pass
    space_before = 0.0
    if paragraph.space_before is not None:
        try:
            space_before = max(0.0, float(paragraph.space_before.pt))
        except Exception:
            pass
    space_after = 0.0
    if paragraph.space_after is not None:
        try:
            space_after = max(0.0, float(paragraph.space_after.pt))
        except Exception:
            pass
    return line_mult, space_before, space_after


def _shape_capacity(
    shape: Any,
    *,
    bounds_emu: tuple[int, int, int, int] | None = None,
    slide: Any = None,
) -> tuple[float, int, int, int]:
    """Return (font_pt, chars_per_line, max_lines, estimated_max_chars)."""
    font_pt = _estimate_font_pt(shape, slide=slide)
    if bounds_emu is not None:
        width_in = float(bounds_emu[2]) / _EMU_PER_INCH
        height_in = float(bounds_emu[3]) / _EMU_PER_INCH
    else:
        width_in = float(shape.width or 0) / _EMU_PER_INCH
        height_in = float(shape.height or 0) / _EMU_PER_INCH
    margin_l, margin_r, margin_t, margin_b = _text_frame_margins_in(shape)

    usable_w_pt = max(0.2, width_in - margin_l - margin_r) * _POINTS_PER_INCH
    usable_h_pt = max(0.2, height_in - margin_t - margin_b) * _POINTS_PER_INCH
    sample_text = shape.text_frame.text if getattr(shape, "has_text_frame", False) else ""
    width_factor = _char_width_factor(
        sample_text,
        all_caps=_shape_has_all_caps(shape),
        bold=_shape_is_bold(shape),
    )
    chars_per_line = max(1, int(usable_w_pt / (width_factor * font_pt)))
    max_lines = max(1, int((usable_h_pt + 0.1 * font_pt) / (1.25 * font_pt)))
    estimated_max_chars = max(10, int(chars_per_line * max_lines * 0.85))
    return font_pt, chars_per_line, max_lines, estimated_max_chars


def _estimate_text_height_pt(
    shape: Any,
    bounds_emu: tuple[int, int, int, int],
    *,
    slide: Any = None,
    scale: float = 1.0,
) -> tuple[float, float, int, int, int, float]:
    """Return (estimated_height_pt, usable_h_pt, total_lines, max_lines, chars_per_line, scaled_font_pt)."""
    base_font_pt = _estimate_font_pt(shape, slide=slide)
    scaled_base_pt = max(4.0, base_font_pt * scale)
    width_in = float(bounds_emu[2]) / _EMU_PER_INCH
    height_in = float(bounds_emu[3]) / _EMU_PER_INCH
    margin_l, margin_r, margin_t, margin_b = _text_frame_margins_in(shape)
    usable_w_pt = max(0.2, width_in - margin_l - margin_r) * _POINTS_PER_INCH
    usable_h_pt = max(0.2, height_in - margin_t - margin_b) * _POINTS_PER_INCH

    all_caps = _shape_has_all_caps(shape)
    is_bold = _shape_is_bold(shape)
    paragraphs = list(shape.text_frame.paragraphs)
    total_lines = 0
    total_height_pt = 0.0
    rep_cpl = max(
        1,
        int(
            usable_w_pt
            / (_char_width_factor(shape.text_frame.text, all_caps=all_caps, bold=is_bold) * scaled_base_pt)
        ),
    )

    for p_idx, paragraph in enumerate(paragraphs):
        p_text = paragraph.text or ""
        p_font_pt = max(4.0, _paragraph_effective_font_pt(paragraph, base_font_pt) * scale)
        indent_pt = max(0, int(paragraph.level or 0)) * 18.0
        eff_w_pt = max(14.0, usable_w_pt - indent_pt)
        wf = _char_width_factor(p_text, all_caps=all_caps, bold=is_bold)
        cpl = max(1, int(eff_w_pt / (wf * p_font_pt)))
        lines = _count_wrapped_lines(p_text, cpl)
        line_mult, space_before, space_after = _paragraph_spacing_info(paragraph)
        line_h = p_font_pt * max(1.05, 1.25 * line_mult)
        is_last = p_idx == len(paragraphs) - 1
        if is_last and lines >= 1:
            p_height = (lines - 1) * line_h + p_font_pt * 1.15
        else:
            p_height = lines * line_h
        if p_idx > 0:
            total_height_pt += space_before * scale
        total_height_pt += p_height
        if not is_last:
            total_height_pt += space_after * scale
        total_lines += lines

    max_lines = max(1, int((usable_h_pt + 0.1 * scaled_base_pt) / (1.25 * scaled_base_pt)))
    return total_height_pt, usable_h_pt, total_lines, max_lines, rep_cpl, round(scaled_base_pt, 1)


def _apply_font_scale_to_text_frame(
    shape: Any, scale: float, base_font_pt: float, min_font_pt: float
) -> float:
    """Scale explicit run font sizes inside shape.text_frame, setting explicit sz if inherited."""
    applied_sizes: list[float] = []
    for paragraph in shape.text_frame.paragraphs:
        p_fallback = _paragraph_effective_font_pt(paragraph, base_font_pt)
        for run in paragraph.runs:
            run_pt = (
                float(run.font.size.pt)
                if run.font.size is not None
                else _sz_attr_to_pt(run._r.find(qn("a:rPr")))
            )
            orig_pt = run_pt if run_pt is not None else p_fallback
            target_pt = max(min_font_pt, math.floor((orig_pt * scale) * 2.0) / 2.0)
            run.font.size = Pt(target_pt)
            applied_sizes.append(target_pt)
        end_rpr = paragraph._p.find(qn("a:endParaRPr"))
        if end_rpr is not None and applied_sizes:
            end_rpr.set("sz", str(int(round(applied_sizes[-1] * 100))))
    if applied_sizes:
        return round(sum(applied_sizes) / len(applied_sizes), 1)
    return round(max(min_font_pt, base_font_pt * scale), 1)


def _auto_fit_text_frame(
    shape: Any,
    bounds_emu: tuple[int, int, int, int],
    *,
    slide: Any = None,
    min_font_pt: float = _DEFAULT_MIN_FONT_PT,
) -> tuple[bool, float, float]:
    """Shrink run font sizes when text overflows its box so PowerPoint/LibreOffice/Slides all render cleanly.

    Returns (was_shrunk, original_font_pt, applied_font_pt).
    """
    if not getattr(shape, "has_text_frame", False):
        return False, 0.0, 0.0
    shape.text_frame.word_wrap = True
    shape.text_frame.auto_size = MSO_AUTO_SIZE.TEXT_TO_FIT_SHAPE
    if not bounds_emu[2] or not bounds_emu[3]:
        orig = _estimate_font_pt(shape, slide=slide)
        return False, orig, orig
    if not (shape.text_frame.text or "").strip():
        orig = _estimate_font_pt(shape, slide=slide)
        return False, orig, orig

    orig_pt = _estimate_font_pt(shape, slide=slide)
    est_h, usable_h, _, _, _, _ = _estimate_text_height_pt(shape, bounds_emu, slide=slide, scale=1.0)
    if est_h <= usable_h * 1.02:
        return False, orig_pt, orig_pt

    min_scale = min(1.0, min_font_pt / max(orig_pt, 1.0))
    if min_scale >= 1.0:
        return False, orig_pt, orig_pt

    low = min_scale
    high = 1.0
    best = min_scale
    for _ in range(14):
        mid = (low + high) / 2.0
        h_mid, _, _, _, _, _ = _estimate_text_height_pt(shape, bounds_emu, slide=slide, scale=mid)
        if h_mid <= usable_h * 0.98:
            best = mid
            low = mid
        else:
            high = mid

    applied_pt = _apply_font_scale_to_text_frame(shape, best, orig_pt, min_font_pt)
    return True, orig_pt, applied_pt


def _check_overflow(
    slide_index: int,
    shape: Any,
    paragraphs: list[str],
    *,
    bounds_emu: tuple[int, int, int, int] | None = None,
    slide: Any = None,
) -> dict[str, Any] | None:
    if not getattr(shape, "has_text_frame", False):
        return None
    if bounds_emu is None:
        bounds_emu = (
            int(shape.left or 0),
            int(shape.top or 0),
            int(shape.width or 0),
            int(shape.height or 0),
        )
    if not bounds_emu[2] or not bounds_emu[3]:
        return None
    total_chars = sum(len(text) for text in paragraphs)
    if total_chars == 0:
        return None

    est_h, usable_h, est_lines, max_lines, cpl, font_pt = _estimate_text_height_pt(
        shape,
        bounds_emu,
        slide=slide,
        scale=1.0,
    )
    estimated_max_chars = max(10, int(cpl * max_lines * 0.85))
    if est_h > usable_h * 1.04 or est_lines > max_lines:
        return {
            "slide_index": slide_index,
            "shape_id": shape.shape_id,
            "shape_name": shape.name,
            "text_chars": total_chars,
            "estimated_max_chars": estimated_max_chars,
            "estimated_lines": est_lines,
            "max_lines": max_lines,
            "estimated_font_pt": font_pt,
            "estimated_height_in": round(est_h / _POINTS_PER_INCH, 2),
            "box_height_in": _emu_to_in(bounds_emu[3]),
            "message": (
                f"Slide {slide_index} shape '{shape.name}' (id={shape.shape_id}) may overflow: "
                f"{total_chars} chars (~{est_lines} lines, ~{est_h / _POINTS_PER_INCH:.2f}in) vs "
                f"box height {_emu_to_in(bounds_emu[3]):.2f}in (~{max_lines} lines at ~{font_pt}pt). "
                "Shorten text, resize shape with update_shape, or split across duplicated slides."
            ),
        }
    return None


def _detect_boilerplate_hits(slide: Any) -> list[str]:
    all_text_parts: list[str] = []
    for shape, _ in _iter_shapes(slide.shapes):
        if getattr(shape, "has_text_frame", False):
            txt = (shape.text_frame.text or "").strip()
            if txt:
                all_text_parts.append(txt)
        if getattr(shape, "has_table", False):
            for row in shape.table.rows:
                for cell in row.cells:
                    txt = (cell.text or "").strip()
                    if txt:
                        all_text_parts.append(txt)
    joined = " ".join(all_text_parts).casefold()
    if not joined:
        return []
    return [pattern for pattern in _BOILERPLATE_PATTERNS if pattern in joined]


def _audit_slide_layout(
    slide: Any,
    slide_index: int,
    slide_w_in: float,
    slide_h_in: float,
) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    content_boxes: list[dict[str, Any]] = []

    for shape, in_group, group_id, bounds, _ in _iter_shapes_with_bounds(slide.shapes):
        if getattr(shape, "shape_type", None) == MSO_SHAPE_TYPE.GROUP:
            continue
        left_in = float(bounds[0]) / _EMU_PER_INCH
        top_in = float(bounds[1]) / _EMU_PER_INCH
        width_in = float(bounds[2]) / _EMU_PER_INCH
        height_in = float(bounds[3]) / _EMU_PER_INCH
        if width_in <= 0.01 or height_in <= 0.01:
            continue
        right_in = left_in + width_in
        bottom_in = top_in + height_in

        has_text = bool(getattr(shape, "has_text_frame", False))
        has_table = bool(getattr(shape, "has_table", False))
        has_chart = bool(getattr(shape, "has_chart", False))
        is_picture = _shape_has_picture(shape)
        text_content = (shape.text_frame.text or "").strip() if has_text else ""

        if not text_content and not has_table and not has_chart and not is_picture:
            continue

        margin_tol = 0.08
        if (
            left_in < -margin_tol
            or top_in < -margin_tol
            or right_in > slide_w_in + margin_tol
            or bottom_in > slide_h_in + margin_tol
        ):
            issues.append(
                {
                    "type": "out_of_bounds",
                    "slide_index": slide_index,
                    "shape_id": shape.shape_id,
                    "shape_name": shape.name,
                    "bounds_in": {
                        "left": round(left_in, 2),
                        "top": round(top_in, 2),
                        "right": round(right_in, 2),
                        "bottom": round(bottom_in, 2),
                    },
                    "message": (
                        f"Slide {slide_index} shape '{shape.name}' (id={shape.shape_id}) extends "
                        f"outside slide bounds ({slide_w_in:.2f}x{slide_h_in:.2f}in)."
                    ),
                }
            )

        effective_bottom_in = bottom_in
        overflowed = False

        if text_content:
            est_h_pt, usable_h_pt, est_lines, max_lines, _, font_pt = _estimate_text_height_pt(
                shape,
                bounds,
                slide=slide,
                scale=1.0,
            )
            _, _, margin_t, margin_b = _text_frame_margins_in(shape)
            est_total_h_in = (est_h_pt / _POINTS_PER_INCH) + margin_t + margin_b
            if est_h_pt > usable_h_pt * 1.04:
                overflowed = True
                effective_bottom_in = max(bottom_in, top_in + est_total_h_in)
                issues.append(
                    {
                        "type": "text_overflow",
                        "slide_index": slide_index,
                        "shape_id": shape.shape_id,
                        "shape_name": shape.name,
                        "estimated_font_pt": font_pt,
                        "estimated_lines": est_lines,
                        "max_lines": max_lines,
                        "estimated_height_in": round(est_total_h_in, 2),
                        "box_height_in": round(height_in, 2),
                        "text_preview": _truncate(text_content, 80),
                        "message": (
                            f"Slide {slide_index} shape '{shape.name}' (id={shape.shape_id}) overflows "
                            f"(~{est_total_h_in:.2f}in needed vs {height_in:.2f}in box at ~{font_pt}pt)."
                        ),
                    }
                )

            content_boxes.append(
                {
                    "kind": "text",
                    "shape_id": shape.shape_id,
                    "name": shape.name,
                    "group_id": group_id,
                    "left": left_in,
                    "top": top_in,
                    "right": right_in,
                    "bottom": bottom_in,
                    "eff_bottom": effective_bottom_in,
                    "overflowed": overflowed,
                    "text_preview": _truncate(text_content, 60),
                }
            )
        elif has_table:
            content_boxes.append(
                {
                    "kind": "table",
                    "shape_id": shape.shape_id,
                    "name": shape.name,
                    "group_id": group_id,
                    "left": left_in,
                    "top": top_in,
                    "right": right_in,
                    "bottom": bottom_in,
                    "eff_bottom": bottom_in,
                    "overflowed": False,
                    "text_preview": f"[Table {len(shape.table.rows)}x{len(shape.table.columns)}]",
                }
            )
        elif has_chart:
            content_boxes.append(
                {
                    "kind": "chart",
                    "shape_id": shape.shape_id,
                    "name": shape.name,
                    "group_id": group_id,
                    "left": left_in,
                    "top": top_in,
                    "right": right_in,
                    "bottom": bottom_in,
                    "eff_bottom": bottom_in,
                    "overflowed": False,
                    "text_preview": f"[Chart {shape.name}]",
                }
            )

    for i in range(len(content_boxes)):
        a = content_boxes[i]
        for j in range(i + 1, len(content_boxes)):
            b = content_boxes[j]
            ox = min(a["right"], b["right"]) - max(a["left"], b["left"])
            oy_eff = min(a["eff_bottom"], b["eff_bottom"]) - max(a["top"], b["top"])
            if ox <= 0.12 or oy_eff <= 0.08:
                continue
            inter_area = ox * oy_eff
            area_a = max(0.01, (a["right"] - a["left"]) * (a["eff_bottom"] - a["top"]))
            area_b = max(0.01, (b["right"] - b["left"]) * (b["eff_bottom"] - b["top"]))
            min_area = min(area_a, area_b)
            if inter_area / min_area < 0.12 and inter_area < 0.05:
                continue
            oy_geo = min(a["bottom"], b["bottom"]) - max(a["top"], b["top"])
            caused_by_overflow = oy_geo <= 0.06 and oy_eff > 0.08
            issues.append(
                {
                    "type": "text_overlap",
                    "slide_index": slide_index,
                    "shape_a": {
                        "shape_id": a["shape_id"],
                        "name": a["name"],
                        "text_preview": a["text_preview"],
                    },
                    "shape_b": {
                        "shape_id": b["shape_id"],
                        "name": b["name"],
                        "text_preview": b["text_preview"],
                    },
                    "overlap_width_in": round(ox, 2),
                    "overlap_height_in": round(oy_eff, 2),
                    "caused_by_overflow": caused_by_overflow,
                    "message": (
                        f"Slide {slide_index} overlap between '{a['name']}' (id={a['shape_id']}) and "
                        f"'{b['name']}' (id={b['shape_id']}) "
                        f"({ox:.2f}x{oy_eff:.2f}in"
                        f"{', caused by text overflow' if caused_by_overflow else ''}). "
                        "Shorten text, move/resize via update_shape, or delete unused shape."
                    ),
                }
            )

    boilerplate_hits = _detect_boilerplate_hits(slide)
    if boilerplate_hits:
        issues.append(
            {
                "type": "template_leftover",
                "slide_index": slide_index,
                "matched_patterns": boilerplate_hits[:5],
                "message": (
                    f"Slide {slide_index} contains leftover template boilerplate "
                    f"({', '.join(boilerplate_hits[:3])}). Replace text or remove slide via select_slides/delete_slides."
                ),
            }
        )

    return issues


def _audit_presentation_layout(
    presentation: PptxPresentation,
    slide_indices: list[int] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int], bool]:
    slide_w_in = float(presentation.slide_width or 0) / _EMU_PER_INCH
    slide_h_in = float(presentation.slide_height or 0) / _EMU_PER_INCH
    indices = slide_indices if slide_indices is not None else list(range(1, len(presentation.slides) + 1))

    all_issues: list[dict[str, Any]] = []
    counts = {
        "total_issues": 0,
        "text_overflow": 0,
        "text_overlap": 0,
        "out_of_bounds": 0,
        "template_leftover": 0,
    }
    truncated = False

    for s_idx in indices:
        slide = presentation.slides[s_idx - 1]
        slide_issues = _audit_slide_layout(slide, s_idx, slide_w_in, slide_h_in)
        for issue in slide_issues:
            counts["total_issues"] += 1
            itype = issue["type"]
            if itype in counts:
                counts[itype] += 1
            if len(all_issues) < _MAX_LAYOUT_ISSUES:
                all_issues.append(issue)
            else:
                truncated = True

    return all_issues, counts, truncated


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


def _resolve_shape_with_context(
    slide: Any,
    slide_index: int,
    shape_id: int | None,
    placeholder_idx: int | None,
) -> tuple[Any, bool, tuple[int, int, int, int], _Transform]:
    if shape_id is None and placeholder_idx is None:
        raise ValueError("Specify either shape_id or placeholder_idx.")
    for shape, in_group, _, bounds, transform in _iter_shapes_with_bounds(slide.shapes):
        if shape_id is not None and shape.shape_id == shape_id:
            return shape, in_group, bounds, transform
        if placeholder_idx is not None:
            p_idx, _, _ = _placeholder_info(shape)
            if p_idx == placeholder_idx:
                return shape, in_group, bounds, transform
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
    # Strip template hyperlinks so they don't leak onto newly written text runs.
    for link_tag in (qn("a:hlinkClick"), qn("a:hlinkMouseOver")):
        for child in list(cloned.findall(link_tag)):
            cloned.remove(child)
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


def _set_paragraph_bullet(paragraph: Any, enabled: bool) -> None:
    ppr = paragraph._p.get_or_add_pPr()
    bullet_tags = {qn("a:buNone"), qn("a:buAutoNum"), qn("a:buChar"), qn("a:buBlip")}
    for child in list(ppr):
        if child.tag in bullet_tags:
            ppr.remove(child)
    after_tags = {qn("a:tabLst"), qn("a:defRPr"), qn("a:extLst")}
    insert_pos = len(ppr)
    for idx, child in enumerate(ppr):
        if child.tag in after_tags:
            insert_pos = idx
            break
    if enabled:
        bu_char = OxmlElement("a:buChar")
        bu_char.set("char", "•")
        ppr.insert(insert_pos, bu_char)
        if ppr.get("marL") is None:
            ppr.set("marL", "228600")
        if ppr.get("indent") is None:
            ppr.set("indent", "-171450")
    else:
        ppr.insert(insert_pos, OxmlElement("a:buNone"))


def _apply_run_style(
    run: Any,
    *,
    font_name: str | None = None,
    font_size_pt: float | None = None,
    bold: bool | None = None,
    italic: bool | None = None,
    underline: bool | None = None,
    color_rgb: RGBColor | None = None,
    baseline: str | None = None,
    hyperlink: str | None = None,
) -> None:
    if font_name is not None:
        run.font.name = font_name
    if font_size_pt is not None:
        run.font.size = Pt(font_size_pt)
    if bold is not None:
        run.font.bold = bold
    if italic is not None:
        run.font.italic = italic
    if underline is not None:
        run.font.underline = underline
    if color_rgb is not None:
        run.font.color.rgb = color_rgb
    if baseline is not None:
        rpr = run._r.get_or_add_rPr()
        if baseline == "superscript":
            rpr.set("baseline", "30000")
        elif baseline == "subscript":
            rpr.set("baseline", "-25000")
        elif baseline == "normal":
            rpr.attrib.pop("baseline", None)
    if hyperlink is not None:
        run.hyperlink.address = hyperlink


def _apply_paragraph_style(
    paragraph: Any,
    *,
    align: str | None = None,
    line_spacing: float | None = None,
    space_before_pt: float | None = None,
    space_after_pt: float | None = None,
    bullet: bool | None = None,
) -> None:
    if align is not None:
        paragraph.alignment = _ALIGN_MAP[align]
    if line_spacing is not None:
        paragraph.line_spacing = line_spacing
    if space_before_pt is not None:
        paragraph.space_before = Pt(space_before_pt)
    if space_after_pt is not None:
        paragraph.space_after = Pt(space_after_pt)
    if bullet is not None:
        _set_paragraph_bullet(paragraph, bullet)


def _apply_text_frame_layout(
    text_frame: Any,
    *,
    vertical_anchor: str | None = None,
    margin_lr_in: float | None = None,
    margin_tb_in: float | None = None,
) -> None:
    if vertical_anchor is not None:
        text_frame.vertical_anchor = _VERTICAL_ANCHOR_MAP[vertical_anchor]
    if margin_lr_in is not None:
        emu = Inches(margin_lr_in)
        text_frame.margin_left = emu
        text_frame.margin_right = emu
    if margin_tb_in is not None:
        emu = Inches(margin_tb_in)
        text_frame.margin_top = emu
        text_frame.margin_bottom = emu


@dataclass(frozen=True)
class _NormalizedRun:
    text: str
    bold: bool | None = None
    italic: bool | None = None
    underline: bool | None = None
    font_name: str | None = None
    font_size_pt: float | None = None
    color_rgb: RGBColor | None = None
    baseline: str | None = None
    hyperlink: str | None = None


@dataclass(frozen=True)
class _NormalizedParagraph:
    runs: tuple[_NormalizedRun, ...]
    level: int | None = None
    bold: bool | None = None
    italic: bool | None = None
    underline: bool | None = None
    font_name: str | None = None
    font_size_pt: float | None = None
    color_rgb: RGBColor | None = None
    baseline: str | None = None
    hyperlink: str | None = None
    align: str | None = None
    line_spacing: float | None = None
    space_before_pt: float | None = None
    space_after_pt: float | None = None
    bullet: bool | None = None

    @property
    def text(self) -> str:
        return "".join(r.text for r in self.runs)


def _pick_style(*values: Any) -> Any:
    for val in values:
        if val is not None:
            return val
    return None


def _set_text_frame_paragraphs(
    text_frame: Any,
    items: list[_NormalizedParagraph],
    *,
    auto_fit: bool,
    default_font_name: str | None = None,
    default_font_size_pt: float | None = None,
    default_bold: bool | None = None,
    default_italic: bool | None = None,
    default_color_rgb: RGBColor | None = None,
    default_align: str | None = None,
    default_line_spacing: float | None = None,
    default_space_before_pt: float | None = None,
    default_space_after_pt: float | None = None,
    default_bullet: bool | None = None,
) -> None:
    existing_paragraphs = list(text_frame.paragraphs)
    first_p = existing_paragraphs[0]
    first_ppr = first_p._p.find(qn("a:pPr"))
    template_ppr = deepcopy(first_ppr) if first_ppr is not None else None
    template_rpr = _capture_paragraph_rpr(first_p)

    if not items:
        items = [_NormalizedParagraph(runs=(_NormalizedRun(text=""),))]

    for idx, item in enumerate(items):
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

        runs_to_write = item.runs if item.runs else (_NormalizedRun(text=""),)
        for r_spec in runs_to_write:
            run = paragraph.add_run()
            run.text = r_spec.text
            _apply_rpr(run, run_rpr)
            _apply_run_style(
                run,
                font_name=_pick_style(r_spec.font_name, item.font_name, default_font_name),
                font_size_pt=_pick_style(r_spec.font_size_pt, item.font_size_pt, default_font_size_pt),
                bold=_pick_style(r_spec.bold, item.bold, default_bold),
                italic=_pick_style(r_spec.italic, item.italic, default_italic),
                underline=_pick_style(r_spec.underline, item.underline),
                color_rgb=_pick_style(r_spec.color_rgb, item.color_rgb, default_color_rgb),
                baseline=_pick_style(r_spec.baseline, item.baseline),
                hyperlink=_pick_style(r_spec.hyperlink, item.hyperlink),
            )

        if item.level is not None:
            paragraph.level = item.level
        _apply_paragraph_style(
            paragraph,
            align=item.align if item.align is not None else default_align,
            line_spacing=item.line_spacing if item.line_spacing is not None else default_line_spacing,
            space_before_pt=(
                item.space_before_pt if item.space_before_pt is not None else default_space_before_pt
            ),
            space_after_pt=(
                item.space_after_pt if item.space_after_pt is not None else default_space_after_pt
            ),
            bullet=item.bullet if item.bullet is not None else default_bullet,
        )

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


def _duplicate_slide_obj(presentation: PptxPresentation, source_slide: Any) -> Any:
    """Deep-clone an existing slide (shapes, background, layout, rels, notes) and append it to the deck."""
    new_slide = presentation.slides.add_slide(source_slide.slide_layout)

    for attr_name in ("showMasterSp", "showMasterPhAnim"):
        val = source_slide._element.get(attr_name)
        if val is not None:
            new_slide._element.set(attr_name, val)

    rid_map: dict[str, str] = {}
    for rel in source_slide.part.rels.values():
        if rel.reltype in _SKIP_CLONE_RELTYPES:
            continue
        if rel.is_external:
            new_rid = new_slide.part.relate_to(rel.target_ref, rel.reltype, is_external=True)
        else:
            new_rid = new_slide.part.relate_to(rel.target_part, rel.reltype, is_external=False)
        rid_map[rel.rId] = new_rid

    src_csld = source_slide._element.find(qn("p:cSld"))
    if src_csld is not None:
        cloned_csld = deepcopy(src_csld)
        for elem in cloned_csld.iter():
            for attr_name, attr_val in list(elem.attrib.items()):
                if attr_name.startswith(_REL_NS_PREFIX) and attr_val in rid_map:
                    elem.attrib[attr_name] = rid_map[attr_val]
        old_csld = new_slide._element.find(qn("p:cSld"))
        if old_csld is not None:
            pos = list(new_slide._element).index(old_csld)
            new_slide._element.remove(old_csld)
            new_slide._element.insert(pos, cloned_csld)
        else:
            new_slide._element.insert(0, cloned_csld)

    src_clr = source_slide._element.find(qn("p:clrMapOvr"))
    if src_clr is not None:
        cloned_clr = deepcopy(src_clr)
        old_clr = new_slide._element.find(qn("p:clrMapOvr"))
        if old_clr is not None:
            pos = list(new_slide._element).index(old_clr)
            new_slide._element.remove(old_clr)
            new_slide._element.insert(pos, cloned_clr)
        else:
            new_slide._element.append(cloned_clr)

    src_notes = _slide_notes_text(source_slide)
    if src_notes:
        notes_tf = new_slide.notes_slide.notes_text_frame
        if notes_tf is not None:
            notes_tf.text = src_notes

    return new_slide


def _move_last_slide_to(presentation: PptxPresentation, insert_at: int) -> None:
    sld_id_lst = presentation.slides._sldIdLst
    total = len(sld_id_lst)
    if insert_at < 1 or insert_at > total:
        raise ValueError(f"insert_at {insert_at} is out of range (1..{total}).")
    if insert_at == total:
        return
    last_el = sld_id_lst[-1]
    sld_id_lst.remove(last_el)
    sld_id_lst.insert(insert_at - 1, last_el)


def _delete_slide_at(presentation: PptxPresentation, slide_index: int) -> None:
    _resolve_slide(presentation, slide_index)
    sld_id_lst = presentation.slides._sldIdLst
    sld_id = sld_id_lst[slide_index - 1]
    r_id = sld_id.rId
    presentation.part.drop_rel(r_id)
    sld_id_lst.remove(sld_id)


def _positive_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{field_name} must be an integer >= 1.")
    return value


def _non_negative_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field_name} must be an integer >= 0.")
    return value


def _validate_range(
    value: float | None,
    field_name: str,
    low: float,
    high: float,
) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a number.")
    fval = float(value)
    if not low <= fval <= high:
        raise ValueError(f"{field_name} must be between {low} and {high}.")
    return fval


class RunSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str
    bold: bool | None = None
    italic: bool | None = None
    underline: bool | None = None
    font_name: str | None = None
    font_size_pt: float | None = None
    color_hex: str | None = None
    baseline: Literal["normal", "superscript", "subscript"] | None = None
    hyperlink: str | None = None

    @model_validator(mode="after")
    def _validate_run(self) -> "RunSpec":
        _validate_range(self.font_size_pt, "font_size_pt", 4.0, 200.0)
        if self.color_hex is not None:
            _parse_hex_color(self.color_hex, "color_hex")
        if self.hyperlink is not None:
            self.hyperlink = _validate_hyperlink(self.hyperlink)
        return self


class ParagraphSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str | None = None
    runs: list[RunSpec] | None = None
    level: int | None = None
    bold: bool | None = None
    italic: bool | None = None
    underline: bool | None = None
    font_name: str | None = None
    font_size_pt: float | None = None
    color_hex: str | None = None
    baseline: Literal["normal", "superscript", "subscript"] | None = None
    hyperlink: str | None = None
    align: Literal["left", "center", "right", "justify"] | None = None
    line_spacing: float | None = None
    space_before_pt: float | None = None
    space_after_pt: float | None = None
    bullet: bool | None = None

    @field_validator("level")
    @classmethod
    def _validate_level(cls, value: int | None) -> int | None:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 8:
            raise ValueError("paragraph level must be an integer between 0 and 8.")
        return value

    @model_validator(mode="after")
    def _validate_style(self) -> "ParagraphSpec":
        if self.text is None and self.runs is None:
            raise ValueError("ParagraphSpec requires either 'text' or 'runs'.")
        if self.text is not None and self.runs is not None:
            raise ValueError("Specify either 'text' or 'runs' in ParagraphSpec, not both.")
        if self.runs is not None and not self.runs:
            raise ValueError("ParagraphSpec 'runs' must not be empty.")
        _validate_range(self.font_size_pt, "font_size_pt", 4.0, 200.0)
        _validate_range(self.line_spacing, "line_spacing", 0.7, 3.0)
        _validate_range(self.space_before_pt, "space_before_pt", 0.0, 120.0)
        _validate_range(self.space_after_pt, "space_after_pt", 0.0, 120.0)
        if self.color_hex is not None:
            _parse_hex_color(self.color_hex, "color_hex")
        if self.hyperlink is not None:
            self.hyperlink = _validate_hyperlink(self.hyperlink)
        return self


class ChartSeriesSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    values: list[float | int | None]
    color_hex: str | None = None

    @model_validator(mode="after")
    def _validate_series(self) -> "ChartSeriesSpec":
        if not self.values:
            raise ValueError("Chart series 'values' must not be empty.")
        for v in self.values:
            if isinstance(v, bool):
                raise ValueError("Chart series values must be numbers or null, not booleans.")
        if self.color_hex is not None:
            _parse_hex_color(self.color_hex, "color_hex")
        return self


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


class DuplicateSlideOp(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["duplicate_slide"]
    slide_index: int
    insert_at: int | None = None
    count: int = 1

    @model_validator(mode="after")
    def _validate_fields(self) -> "DuplicateSlideOp":
        _positive_int(self.slide_index, "slide_index")
        if self.insert_at is not None:
            _positive_int(self.insert_at, "insert_at")
        _positive_int(self.count, "count")
        if self.count > _MAX_DUPLICATE_COUNT:
            raise ValueError(f"count must be <= {_MAX_DUPLICATE_COUNT}.")
        return self


class SelectSlidesOp(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["select_slides"]
    slides: list[int]

    @model_validator(mode="after")
    def _validate_slides(self) -> "SelectSlidesOp":
        if not self.slides:
            raise ValueError("select_slides 'slides' must not be empty.")
        if len(self.slides) > _MAX_SELECT_SLIDES:
            raise ValueError(f"select_slides exceeds the {_MAX_SELECT_SLIDES}-slide limit.")
        for item in self.slides:
            _positive_int(item, "slides item")
        return self


class SetTextOp(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["set_text"]
    slide_index: int
    shape_id: int | None = None
    placeholder_idx: int | None = None
    paragraphs: str | list[str | ParagraphSpec]
    auto_fit: bool | None = None
    min_font_pt: float | None = None
    font_name: str | None = None
    font_size_pt: float | None = None
    bold: bool | None = None
    italic: bool | None = None
    color_hex: str | None = None
    align: Literal["left", "center", "right", "justify"] | None = None
    vertical_anchor: Literal["top", "middle", "bottom"] | None = None
    line_spacing: float | None = None
    space_before_pt: float | None = None
    space_after_pt: float | None = None
    margin_lr_in: float | None = None
    margin_tb_in: float | None = None
    bullet: bool | None = None

    @model_validator(mode="after")
    def _validate_target(self) -> "SetTextOp":
        _positive_int(self.slide_index, "slide_index")
        if self.shape_id is None and self.placeholder_idx is None:
            raise ValueError("set_text requires shape_id or placeholder_idx.")
        _validate_range(self.font_size_pt, "font_size_pt", 4.0, 200.0)
        _validate_range(self.min_font_pt, "min_font_pt", 5.0, 72.0)
        _validate_range(self.line_spacing, "line_spacing", 0.7, 3.0)
        _validate_range(self.space_before_pt, "space_before_pt", 0.0, 120.0)
        _validate_range(self.space_after_pt, "space_after_pt", 0.0, 120.0)
        _validate_range(self.margin_lr_in, "margin_lr_in", 0.0, 2.0)
        _validate_range(self.margin_tb_in, "margin_tb_in", 0.0, 2.0)
        if self.color_hex is not None:
            _parse_hex_color(self.color_hex, "color_hex")
        return self


class AddTextboxOp(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["add_textbox"]
    slide_index: int
    left_in: float
    top_in: float
    width_in: float
    height_in: float
    paragraphs: str | list[str | ParagraphSpec]
    name: str | None = None
    auto_fit: bool | None = None
    min_font_pt: float | None = None
    font_name: str | None = None
    font_size_pt: float = 16.0
    bold: bool | None = None
    italic: bool | None = None
    color_hex: str | None = None
    fill_color_hex: str | None = None
    align: Literal["left", "center", "right", "justify"] | None = None
    vertical_anchor: Literal["top", "middle", "bottom"] | None = None
    line_spacing: float | None = None
    space_before_pt: float | None = None
    space_after_pt: float | None = None
    margin_lr_in: float | None = None
    margin_tb_in: float | None = None
    bullet: bool | None = None

    @model_validator(mode="after")
    def _validate_box(self) -> "AddTextboxOp":
        _positive_int(self.slide_index, "slide_index")
        if self.width_in <= 0 or self.height_in <= 0:
            raise ValueError("width_in and height_in must be > 0.")
        _validate_range(self.font_size_pt, "font_size_pt", 4.0, 200.0)
        _validate_range(self.min_font_pt, "min_font_pt", 5.0, 72.0)
        _validate_range(self.line_spacing, "line_spacing", 0.7, 3.0)
        _validate_range(self.space_before_pt, "space_before_pt", 0.0, 120.0)
        _validate_range(self.space_after_pt, "space_after_pt", 0.0, 120.0)
        _validate_range(self.margin_lr_in, "margin_lr_in", 0.0, 2.0)
        _validate_range(self.margin_tb_in, "margin_tb_in", 0.0, 2.0)
        if self.color_hex is not None:
            _parse_hex_color(self.color_hex, "color_hex")
        if self.fill_color_hex is not None:
            _parse_hex_color(self.fill_color_hex, "fill_color_hex")
        return self


class UpdateShapeOp(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["update_shape"]
    slide_index: int
    shape_id: int | None = None
    placeholder_idx: int | None = None
    left_in: float | None = None
    top_in: float | None = None
    width_in: float | None = None
    height_in: float | None = None
    fill_color_hex: str | None = None
    line_color_hex: str | None = None
    rotation: float | None = None

    @model_validator(mode="after")
    def _validate_fields(self) -> "UpdateShapeOp":
        _positive_int(self.slide_index, "slide_index")
        if self.shape_id is None and self.placeholder_idx is None:
            raise ValueError("update_shape requires shape_id or placeholder_idx.")
        if all(
            v is None
            for v in (
                self.left_in,
                self.top_in,
                self.width_in,
                self.height_in,
                self.fill_color_hex,
                self.line_color_hex,
                self.rotation,
            )
        ):
            raise ValueError("update_shape requires at least one property to change.")
        if self.width_in is not None and self.width_in <= 0:
            raise ValueError("width_in must be > 0.")
        if self.height_in is not None and self.height_in <= 0:
            raise ValueError("height_in must be > 0.")
        if self.fill_color_hex is not None:
            _parse_hex_color(self.fill_color_hex, "fill_color_hex")
        if self.line_color_hex is not None:
            _parse_hex_color(self.line_color_hex, "line_color_hex")
        _validate_range(self.rotation, "rotation", -360.0, 360.0)
        return self


class DeleteShapeOp(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["delete_shape"]
    slide_index: int
    shape_id: int | None = None
    placeholder_idx: int | None = None

    @model_validator(mode="after")
    def _validate_target(self) -> "DeleteShapeOp":
        _positive_int(self.slide_index, "slide_index")
        if self.shape_id is None and self.placeholder_idx is None:
            raise ValueError("delete_shape requires shape_id or placeholder_idx.")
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
    auto_fit: bool | None = None
    min_font_pt: float | None = None

    @model_validator(mode="after")
    def _validate_fields(self) -> "ReplaceTextOp":
        if not self.find:
            raise ValueError("replace_text 'find' must not be empty.")
        if self.slide_index is not None:
            _positive_int(self.slide_index, "slide_index")
        _validate_range(self.min_font_pt, "min_font_pt", 5.0, 72.0)
        return self


class TableCellUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    row: int
    col: int
    text: str
    font_size_pt: float | None = None
    bold: bool | None = None
    italic: bool | None = None
    color_hex: str | None = None
    align: Literal["left", "center", "right", "justify"] | None = None

    @model_validator(mode="after")
    def _validate_coords(self) -> "TableCellUpdate":
        _non_negative_int(self.row, "row")
        _non_negative_int(self.col, "col")
        _validate_range(self.font_size_pt, "font_size_pt", 4.0, 200.0)
        if self.color_hex is not None:
            _parse_hex_color(self.color_hex, "color_hex")
        return self


class SetTableOp(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["set_table"]
    slide_index: int
    shape_id: int
    cells: list[TableCellUpdate]
    font_size_pt: float | None = None
    align: Literal["left", "center", "right", "justify"] | None = None

    @model_validator(mode="after")
    def _validate_table(self) -> "SetTableOp":
        _positive_int(self.slide_index, "slide_index")
        if not self.cells:
            raise ValueError("set_table requires at least one cell update.")
        _validate_range(self.font_size_pt, "font_size_pt", 4.0, 200.0)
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
    fit_mode: Literal["contain", "cover"] = "contain"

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


class ReplaceImageOp(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["replace_image"]
    slide_index: int
    image_path: str
    shape_id: int | None = None
    placeholder_idx: int | None = None
    fit_mode: Literal["cover", "contain", "stretch"] = "cover"
    background_hex: str | None = None

    @model_validator(mode="after")
    def _validate_target(self) -> "ReplaceImageOp":
        _positive_int(self.slide_index, "slide_index")
        if self.shape_id is None and self.placeholder_idx is None:
            raise ValueError("replace_image requires shape_id or placeholder_idx.")
        if self.background_hex is not None:
            _parse_hex_color(self.background_hex, "background_hex")
        return self


class SetChartDataOp(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["set_chart_data"]
    slide_index: int
    shape_id: int
    categories: list[str]
    series: list[ChartSeriesSpec]
    title: str | None = None
    number_format: str | None = None
    has_legend: bool | None = None
    show_data_labels: bool | None = None

    @model_validator(mode="after")
    def _validate_chart(self) -> "SetChartDataOp":
        _positive_int(self.slide_index, "slide_index")
        if not self.categories:
            raise ValueError("set_chart_data 'categories' must not be empty.")
        if not self.series:
            raise ValueError("set_chart_data 'series' must not be empty.")
        expected = len(self.categories)
        for ser in self.series:
            if len(ser.values) != expected:
                raise ValueError(
                    f"Chart series '{ser.name}' has {len(ser.values)} values, expected {expected} to match categories."
                )
        return self


class AddChartOp(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["add_chart"]
    slide_index: int
    chart_type: Literal[
        "column_clustered",
        "column_stacked",
        "bar_clustered",
        "bar_stacked",
        "line",
        "line_markers",
        "pie",
        "doughnut",
        "area",
    ]
    left_in: float
    top_in: float
    width_in: float
    height_in: float
    categories: list[str]
    series: list[ChartSeriesSpec]
    name: str | None = None
    title: str | None = None
    number_format: str | None = None
    has_legend: bool = True
    legend_position: Literal["bottom", "top", "left", "right", "corner"] = "bottom"
    show_data_labels: bool = False

    @model_validator(mode="after")
    def _validate_chart(self) -> "AddChartOp":
        _positive_int(self.slide_index, "slide_index")
        if self.width_in <= 0 or self.height_in <= 0:
            raise ValueError("width_in and height_in must be > 0.")
        if not self.categories:
            raise ValueError("add_chart 'categories' must not be empty.")
        if not self.series:
            raise ValueError("add_chart 'series' must not be empty.")
        if self.chart_type in ("pie", "doughnut") and len(self.series) != 1:
            raise ValueError(f"{self.chart_type} chart requires exactly 1 data series.")
        expected = len(self.categories)
        for ser in self.series:
            if len(ser.values) != expected:
                raise ValueError(
                    f"Chart series '{ser.name}' has {len(ser.values)} values, expected {expected} to match categories."
                )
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


class DeleteSlidesOp(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["delete_slides"]
    slide_indices: list[int]

    @model_validator(mode="after")
    def _validate_slides(self) -> "DeleteSlidesOp":
        if not self.slide_indices:
            raise ValueError("delete_slides 'slide_indices' must not be empty.")
        for item in self.slide_indices:
            _positive_int(item, "slide_indices item")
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
    | DuplicateSlideOp
    | SelectSlidesOp
    | SetTextOp
    | AddTextboxOp
    | UpdateShapeOp
    | DeleteShapeOp
    | ReplaceTextOp
    | SetTableOp
    | InsertImageOp
    | ReplaceImageOp
    | SetChartDataOp
    | AddChartOp
    | SetNotesOp
    | DeleteSlideOp
    | DeleteSlidesOp
    | ReorderSlidesOp,
    Field(discriminator="op"),
]
_OPERATION_LIST = TypeAdapter(list[_Operation])


def _normalize_paragraphs(
    paragraphs: str | list[str | ParagraphSpec],
) -> list[_NormalizedParagraph]:
    if isinstance(paragraphs, str):
        lines = paragraphs.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        return [_NormalizedParagraph(runs=(_NormalizedRun(text=line),)) for line in lines]
    result: list[_NormalizedParagraph] = []
    for item in paragraphs:
        if isinstance(item, str):
            result.append(_NormalizedParagraph(runs=(_NormalizedRun(text=item),)))
        else:
            if item.runs is not None:
                norm_runs = tuple(
                    _NormalizedRun(
                        text=r.text,
                        bold=r.bold,
                        italic=r.italic,
                        underline=r.underline,
                        font_name=r.font_name,
                        font_size_pt=r.font_size_pt,
                        color_rgb=_parse_hex_color(r.color_hex) if r.color_hex is not None else None,
                        baseline=r.baseline,
                        hyperlink=r.hyperlink,
                    )
                    for r in item.runs
                )
            else:
                norm_runs = (_NormalizedRun(text=item.text or ""),)
            result.append(
                _NormalizedParagraph(
                    runs=norm_runs,
                    level=item.level,
                    bold=item.bold,
                    italic=item.italic,
                    underline=item.underline,
                    font_name=item.font_name,
                    font_size_pt=item.font_size_pt,
                    color_rgb=_parse_hex_color(item.color_hex) if item.color_hex is not None else None,
                    baseline=item.baseline,
                    hyperlink=item.hyperlink,
                    align=item.align,
                    line_spacing=item.line_spacing,
                    space_before_pt=item.space_before_pt,
                    space_after_pt=item.space_after_pt,
                    bullet=item.bullet,
                )
            )
    return result


def _prepare_image_stream(
    img_path: Path,
    *,
    fit_mode: str,
    target_w_emu: int,
    target_h_emu: int,
    background_hex: str | None = None,
) -> tuple[BytesIO, int, int]:
    """Load, EXIF-transpose, and crop/pad image to fit target_w_emu x target_h_emu.

    Returns (BytesIO positioned at 0, final_px_w, final_px_h).
    """
    try:
        with Image.open(img_path) as raw_img:
            raw_img.load()
            img = ImageOps.exif_transpose(raw_img)
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ValueError(f"Invalid or corrupt image file: {img_path}") from exc

    img_w, img_h = img.size
    if img_w <= 0 or img_h <= 0:
        raise ValueError(f"Invalid image dimensions ({img_w}x{img_h}): {img_path}")

    has_alpha = img.mode in ("RGBA", "LA") or ("transparency" in img.info)
    target_ratio = float(target_w_emu) / max(1.0, float(target_h_emu))
    img_ratio = float(img_w) / float(img_h)

    if fit_mode == "cover":
        if abs(img_ratio - target_ratio) > 1e-3:
            if img_ratio > target_ratio:
                new_w = max(1, int(round(img_h * target_ratio)))
                left = max(0, (img_w - new_w) // 2)
                img = img.crop((left, 0, left + new_w, img_h))
            else:
                new_h = max(1, int(round(img_w / target_ratio)))
                top = max(0, (img_h - new_h) // 2)
                img = img.crop((0, top, img_w, top + new_h))
    elif fit_mode == "contain":
        if abs(img_ratio - target_ratio) > 1e-3:
            if img_ratio > target_ratio:
                canvas_w = min(img_w, _MAX_CONTAIN_CANVAS_PX)
                canvas_h = max(1, int(round(canvas_w / target_ratio)))
            else:
                canvas_h = min(img_h, _MAX_CONTAIN_CANVAS_PX)
                canvas_w = max(1, int(round(canvas_h * target_ratio)))
            if max(canvas_w, canvas_h) > _MAX_CONTAIN_CANVAS_PX:
                scale = _MAX_CONTAIN_CANVAS_PX / float(max(canvas_w, canvas_h))
                canvas_w = max(1, int(round(canvas_w * scale)))
                canvas_h = max(1, int(round(canvas_h * scale)))

            fit_scale = min(canvas_w / float(img_w), canvas_h / float(img_h))
            resized_w = max(1, int(round(img_w * fit_scale)))
            resized_h = max(1, int(round(img_h * fit_scale)))
            resized = img.resize((resized_w, resized_h), Image.Resampling.LANCZOS)

            if background_hex is not None:
                rgb = _parse_hex_color(background_hex, "background_hex")
                canvas = Image.new("RGB", (canvas_w, canvas_h), (rgb[0], rgb[1], rgb[2]))
                offset = ((canvas_w - resized_w) // 2, (canvas_h - resized_h) // 2)
                if resized.mode in ("RGBA", "LA") or ("transparency" in resized.info):
                    rgba = resized.convert("RGBA")
                    canvas.paste(rgba, offset, rgba)
                else:
                    canvas.paste(resized.convert("RGB"), offset)
                img = canvas
                has_alpha = False
            else:
                canvas = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
                offset = ((canvas_w - resized_w) // 2, (canvas_h - resized_h) // 2)
                rgba = resized.convert("RGBA")
                canvas.paste(rgba, offset, rgba)
                img = canvas
                has_alpha = True

    out = BytesIO()
    if has_alpha or img_path.suffix.lower() == ".png":
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGBA" if has_alpha else "RGB")
        img.save(out, format="PNG", optimize=True)
    else:
        if img.mode != "RGB":
            img = img.convert("RGB")
        img.save(out, format="JPEG", quality=92, optimize=True)
    out.seek(0)
    return out, img.size[0], img.size[1]


def _apply_chart_series_colors(chart: Any, series_specs: list[ChartSeriesSpec], is_line: bool) -> None:
    for series_obj, spec in zip(chart.series, series_specs):
        if spec.color_hex is None:
            continue
        rgb = _parse_hex_color(spec.color_hex, "color_hex")
        if is_line:
            series_obj.format.line.color.rgb = rgb
        else:
            series_obj.format.fill.solid()
            series_obj.format.fill.fore_color.rgb = rgb


def _build_category_chart_data(
    categories: list[str],
    series_specs: list[ChartSeriesSpec],
    number_format: str | None,
) -> CategoryChartData:
    chart_data = CategoryChartData()
    chart_data.categories = categories
    for ser in series_specs:
        if number_format is not None:
            chart_data.add_series(ser.name, tuple(ser.values), number_format=number_format)
        else:
            chart_data.add_series(ser.name, tuple(ser.values))
    return chart_data


def _extract_run_details(
    run: Any,
    theme_info: dict[str, Any],
    theme_colors: dict[str, str],
    clr_map: dict[str, str],
) -> dict[str, Any]:
    rpr = run._r.find(qn("a:rPr"))
    size_pt: float | None = None
    if run.font.size is not None:
        size_pt = round(float(run.font.size.pt), 1)
    elif rpr is not None:
        size_pt = _sz_attr_to_pt(rpr)

    font_name = _resolve_typeface(run.font.name, theme_info) if run.font.name else _extract_rpr_font_name(rpr, theme_info)
    color_hex = (
        _resolve_color_from_fill_el(rpr.find(qn("a:solidFill")), theme_colors, clr_map)
        if rpr is not None
        else None
    )

    baseline = "normal"
    if rpr is not None and rpr.get("baseline"):
        try:
            b_val = int(rpr.get("baseline"))
            if b_val > 0:
                baseline = "superscript"
            elif b_val < 0:
                baseline = "subscript"
        except (TypeError, ValueError):
            pass

    hyperlink: str | None = None
    try:
        addr = run.hyperlink.address
        if addr:
            hyperlink = str(addr)
    except Exception:
        hyperlink = None

    detail: dict[str, Any] = {"text": run.text}
    if run.font.bold is not None:
        detail["bold"] = bool(run.font.bold)
    if run.font.italic is not None:
        detail["italic"] = bool(run.font.italic)
    if run.font.underline is not None:
        detail["underline"] = bool(run.font.underline)
    if font_name is not None:
        detail["font_name"] = font_name
    if size_pt is not None:
        detail["font_size_pt"] = size_pt
    if color_hex is not None:
        detail["color_hex"] = color_hex
    if baseline != "normal":
        detail["baseline"] = baseline
    if hyperlink is not None:
        detail["hyperlink"] = hyperlink
    return detail


def inspect_pptx(
    file_path: str,
    include_layouts: bool = True,
    max_slides: int = 50,
    slides: str | list[int] | None = None,
    summary_only: bool = False,
    include_layout_audit: bool = True,
) -> dict[str, Any]:
    """Inspect a PowerPoint (.pptx) template or deck: slide dimensions, theme palette/fonts, layouts, transformed shape boxes (including groups), font/color styles, charts, pictures, text capacity estimates, boilerplate flags, and layout/overlap audit."""
    if not isinstance(include_layouts, bool):
        raise ValueError("include_layouts must be a boolean.")
    if not isinstance(summary_only, bool):
        raise ValueError("summary_only must be a boolean.")
    if not isinstance(include_layout_audit, bool):
        raise ValueError("include_layout_audit must be a boolean.")
    if isinstance(max_slides, bool) or not isinstance(max_slides, int) or not 1 <= max_slides <= 500:
        raise ValueError("max_slides must be an integer between 1 and 500.")

    path = _pptx_path(file_path, writable=False)
    presentation, size_bytes = _open_presentation(path)
    theme_info, clr_map = _extract_theme_context(presentation)
    theme_colors = theme_info.get("colors", {})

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

    total_slides = len(presentation.slides)
    if slides is not None:
        selected_indices = _parse_slide_selection(slides, total_slides) if total_slides > 0 else []
        if total_slides == 0:
            raise ValueError("Presentation has 0 slides.")
        truncated = len(selected_indices) > max_slides
        target_indices = selected_indices[:max_slides]
    else:
        truncated = total_slides > max_slides
        target_indices = list(range(1, min(total_slides, max_slides) + 1))

    slide_w_in = _emu_to_in(presentation.slide_width)
    slide_h_in = _emu_to_in(presentation.slide_height)

    slides_info: list[dict[str, Any]] = []
    for slide_index in target_indices:
        slide = presentation.slides[slide_index - 1]
        shapes_info: list[dict[str, Any]] = []
        text_slot_count = 0
        table_count = 0
        picture_count = 0
        chart_count = 0
        sample_texts: list[str] = []

        for shape, in_group, group_id, bounds, _ in _iter_shapes_with_bounds(slide.shapes):
            p_idx, p_type, _ = _placeholder_info(shape)
            has_text = bool(getattr(shape, "has_text_frame", False))
            has_table = bool(getattr(shape, "has_table", False))
            has_chart = bool(getattr(shape, "has_chart", False))
            has_picture = _shape_has_picture(shape)
            if has_table:
                table_count += 1
            if has_picture:
                picture_count += 1
            if has_chart:
                chart_count += 1

            text_preview = ""
            estimated_font_pt: float | None = None
            estimated_max_chars: int | None = None
            chars_per_line: int | None = None
            max_lines: int | None = None
            current_chars: int | None = None
            estimated_lines: int | None = None
            all_caps: bool | None = None
            font_name: str | None = None
            font_color_hex: str | None = None

            if has_text:
                raw_text = shape.text_frame.text or ""
                text_preview = _truncate(raw_text)
                if raw_text.strip():
                    text_slot_count += 1
                    if len(sample_texts) < 4:
                        sample_texts.append(_truncate(raw_text, 50))
                font_pt, cpl, mlines, max_chars = _shape_capacity(
                    shape,
                    bounds_emu=bounds,
                    slide=slide,
                )
                _, _, cur_lines, _, _, _ = _estimate_text_height_pt(
                    shape,
                    bounds,
                    slide=slide,
                    scale=1.0,
                )
                estimated_font_pt = font_pt
                chars_per_line = cpl
                max_lines = mlines
                estimated_max_chars = max_chars
                current_chars = len(raw_text)
                estimated_lines = cur_lines if raw_text.strip() else 0
                all_caps = _shape_has_all_caps(shape)
                font_name = _extract_shape_font_name(shape, theme_info)
                font_color_hex = _extract_shape_font_color_hex(shape, theme_colors, clr_map)

            if summary_only:
                continue

            table_shape = None
            if has_table:
                table_shape = {
                    "rows": len(shape.table.rows),
                    "cols": len(shape.table.columns),
                }
            chart_info = _extract_chart_data(shape, include_values=False) if has_chart else None
            fill_color_hex = _extract_shape_fill_color_hex(shape, theme_colors, clr_map)

            left_in = _emu_to_in(bounds[0])
            top_in = _emu_to_in(bounds[1])
            width_in = _emu_to_in(bounds[2])
            height_in = _emu_to_in(bounds[3])
            entry: dict[str, Any] = {
                "shape_id": shape.shape_id,
                "name": shape.name,
                "shape_type": _shape_type_name(shape),
                "placeholder_idx": p_idx,
                "placeholder_type": p_type,
                "left_in": left_in,
                "top_in": top_in,
                "width_in": width_in,
                "height_in": height_in,
                "right_in": round(left_in + width_in, 3),
                "bottom_in": round(top_in + height_in, 3),
                "has_text_frame": has_text,
                "has_table": has_table,
                "has_chart": has_chart,
                "has_picture": has_picture,
                "table_shape": table_shape,
                "chart_info": chart_info,
                "fill_color_hex": fill_color_hex,
                "font_name": font_name,
                "font_color_hex": font_color_hex,
                "text_preview": text_preview,
                "current_chars": current_chars,
                "estimated_font_pt": estimated_font_pt,
                "chars_per_line": chars_per_line,
                "max_lines": max_lines,
                "estimated_lines": estimated_lines,
                "estimated_max_chars": estimated_max_chars,
                "all_caps": all_caps,
            }
            if in_group:
                entry["in_group"] = True
                entry["group_id"] = group_id
            shapes_info.append(entry)

        notes = _slide_notes_text(slide)
        boilerplate_hits = _detect_boilerplate_hits(slide)
        slide_entry: dict[str, Any] = {
            "slide_index": slide_index,
            "layout_name": slide.slide_layout.name,
            "has_notes": bool(notes.strip()),
            "notes_preview": _truncate(notes) if notes.strip() else "",
            "text_slot_count": text_slot_count,
            "table_count": table_count,
            "picture_count": picture_count,
            "chart_count": chart_count,
            "is_boilerplate": bool(boilerplate_hits),
        }
        if summary_only:
            slide_entry["sample_texts"] = sample_texts
        else:
            slide_entry["shapes"] = shapes_info
        slides_info.append(slide_entry)

    result: dict[str, Any] = {
        "path": str(path),
        "size_bytes": size_bytes,
        "slide_width_in": slide_w_in,
        "slide_height_in": slide_h_in,
        "aspect_ratio": _format_aspect_ratio(presentation.slide_width, presentation.slide_height),
        "slide_count": total_slides,
        "inspected_slides": len(slides_info),
        "truncated": truncated,
        "theme": theme_info,
        "slides": slides_info,
    }
    if include_layouts:
        result["slide_layouts"] = layouts_info
    if include_layout_audit:
        layout_issues, layout_summary, issues_truncated = _audit_presentation_layout(
            presentation,
            slide_indices=target_indices,
        )
        result["layout_summary"] = layout_summary
        result["layout_issues"] = layout_issues
        if issues_truncated:
            result["layout_issues_truncated"] = True
    return result


def read_pptx(
    file_path: str,
    slides: str | list[int] | None = None,
    include_runs: bool = False,
) -> dict[str, Any]:
    """Read text paragraphs (with indent levels and optional rich run styling/hyperlinks), tables, native charts, and speaker notes from a .pptx deck, optionally filtered by slide range (e.g. '1,3-5')."""
    if not isinstance(include_runs, bool):
        raise ValueError("include_runs must be a boolean.")
    path = _pptx_path(file_path, writable=False)
    presentation, _ = _open_presentation(path)
    theme_info, clr_map = _extract_theme_context(presentation) if include_runs else ({}, {})
    theme_colors = theme_info.get("colors", {}) if include_runs else {}

    total_slides = len(presentation.slides)
    indices = _parse_slide_selection(slides, total_slides) if total_slides > 0 else []
    if total_slides == 0 and slides is not None:
        raise ValueError("Presentation has 0 slides.")

    output_slides: list[dict[str, Any]] = []
    for slide_index in indices:
        slide = presentation.slides[slide_index - 1]
        shapes_data: list[dict[str, Any]] = []
        for shape, in_group, group_id, _, _ in _iter_shapes_with_bounds(slide.shapes):
            has_text = bool(getattr(shape, "has_text_frame", False))
            has_table = bool(getattr(shape, "has_table", False))
            has_chart = bool(getattr(shape, "has_chart", False))
            if not has_text and not has_table and not has_chart:
                continue
            p_idx, _, _ = _placeholder_info(shape)
            item: dict[str, Any] = {
                "shape_id": shape.shape_id,
                "name": shape.name,
                "placeholder_idx": p_idx,
            }
            if in_group:
                item["in_group"] = True
                item["group_id"] = group_id
            if has_text:
                para_list: list[dict[str, Any]] = []
                for p in shape.text_frame.paragraphs:
                    p_entry: dict[str, Any] = {"text": p.text, "level": int(p.level or 0)}
                    if include_runs:
                        p_entry["runs"] = [
                            _extract_run_details(r, theme_info, theme_colors, clr_map)
                            for r in p.runs
                        ]
                    para_list.append(p_entry)
                item["paragraphs"] = para_list
            if has_table:
                item["table"] = [
                    [cell.text for cell in row.cells]
                    for row in shape.table.rows
                ]
            if has_chart:
                item["chart"] = _extract_chart_data(shape, include_values=True)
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


def edit_pptx(
    source_path: str,
    output_path: str,
    operations: list[dict[str, Any]],
    overwrite: bool = False,
    auto_fit_text: bool = True,
    confirm: bool = False,
) -> dict[str, Any]:
    """Preview (confirm=false) or apply (confirm=true) non-destructive edits to a .pptx copy with slide duplication/selection, rich inline runs, typography/layout controls, smart font auto-fitting, in-place image replacement, native charts, and overlap/boilerplate layout auditing."""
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

        elif isinstance(op, DuplicateSlideOp):
            source_slide = _resolve_slide(presentation, op.slide_index)
            new_indices: list[int] = []
            for copy_i in range(op.count):
                _duplicate_slide_obj(presentation, source_slide)
                if op.insert_at is not None:
                    dest_pos = op.insert_at + copy_i
                    _move_last_slide_to(presentation, dest_pos)
                    new_indices.append(dest_pos)
                else:
                    new_indices.append(len(presentation.slides))
            operations_summary.append(
                {
                    "step": step_idx,
                    "op": op.op,
                    "source_slide_index": op.slide_index,
                    "new_slide_indices": new_indices,
                    "count": op.count,
                }
            )

        elif isinstance(op, SelectSlidesOp):
            total = len(presentation.slides)
            for idx in op.slides:
                if idx > total:
                    raise ValueError(
                        f"select_slides index {idx} is out of range (1..{total})."
                    )
            sld_id_lst = presentation.slides._sldIdLst
            orig_slides = list(presentation.slides)
            orig_sld_ids = list(sld_id_lst)

            used_originals: set[int] = set()
            final_sld_ids: list[Any] = []
            duplicated_count = 0
            for src_idx in op.slides:
                if src_idx not in used_originals:
                    used_originals.add(src_idx)
                    final_sld_ids.append(orig_sld_ids[src_idx - 1])
                else:
                    _duplicate_slide_obj(presentation, orig_slides[src_idx - 1])
                    final_sld_ids.append(sld_id_lst[-1])
                    duplicated_count += 1

            dropped_count = 0
            for idx in range(1, len(orig_sld_ids) + 1):
                if idx not in used_originals:
                    unused_el = orig_sld_ids[idx - 1]
                    presentation.part.drop_rel(unused_el.rId)
                    sld_id_lst.remove(unused_el)
                    dropped_count += 1

            for element in list(sld_id_lst):
                sld_id_lst.remove(element)
            for element in final_sld_ids:
                sld_id_lst.append(element)

            operations_summary.append(
                {
                    "step": step_idx,
                    "op": op.op,
                    "selected_slides": op.slides,
                    "duplicated_count": duplicated_count,
                    "dropped_count": dropped_count,
                    "final_slide_count": len(presentation.slides),
                }
            )

        elif isinstance(op, SetTextOp):
            slide = _resolve_slide(presentation, op.slide_index)
            shape, _, bounds, _ = _resolve_shape_with_context(
                slide, op.slide_index, op.shape_id, op.placeholder_idx
            )
            if not getattr(shape, "has_text_frame", False):
                raise ValueError(
                    f"Shape id={shape.shape_id} ('{shape.name}') on slide {op.slide_index} has no text frame."
                )
            items = _normalize_paragraphs(op.paragraphs)
            effective_autofit = auto_fit_text if op.auto_fit is None else op.auto_fit
            _apply_text_frame_layout(
                shape.text_frame,
                vertical_anchor=op.vertical_anchor,
                margin_lr_in=op.margin_lr_in,
                margin_tb_in=op.margin_tb_in,
            )
            _set_text_frame_paragraphs(
                shape.text_frame,
                items,
                auto_fit=effective_autofit,
                default_font_name=op.font_name,
                default_font_size_pt=op.font_size_pt,
                default_bold=op.bold,
                default_italic=op.italic,
                default_color_rgb=_parse_hex_color(op.color_hex) if op.color_hex is not None else None,
                default_align=op.align,
                default_line_spacing=op.line_spacing,
                default_space_before_pt=op.space_before_pt,
                default_space_after_pt=op.space_after_pt,
                default_bullet=op.bullet,
            )
            was_shrunk = False
            orig_pt = None
            applied_pt = None
            if effective_autofit:
                min_pt = op.min_font_pt if op.min_font_pt is not None else _DEFAULT_MIN_FONT_PT
                was_shrunk, orig_pt, applied_pt = _auto_fit_text_frame(
                    shape,
                    bounds,
                    slide=slide,
                    min_font_pt=min_pt,
                )
            warning = _check_overflow(
                op.slide_index,
                shape,
                [item.text for item in items],
                bounds_emu=bounds,
                slide=slide,
            )
            if warning:
                overflow_warnings.append(warning)
            summary_entry: dict[str, Any] = {
                "step": step_idx,
                "op": op.op,
                "slide_index": op.slide_index,
                "shape_id": shape.shape_id,
                "paragraph_count": len(items),
                "auto_fit": effective_autofit,
            }
            if was_shrunk:
                summary_entry["auto_fitted_from_pt"] = orig_pt
                summary_entry["auto_fitted_to_pt"] = applied_pt
            operations_summary.append(summary_entry)

        elif isinstance(op, AddTextboxOp):
            slide = _resolve_slide(presentation, op.slide_index)
            left_emu = _in_to_emu(op.left_in)
            top_emu = _in_to_emu(op.top_in)
            width_emu = _in_to_emu(op.width_in)
            height_emu = _in_to_emu(op.height_in)
            box = slide.shapes.add_textbox(left_emu, top_emu, width_emu, height_emu)
            if op.name:
                box.name = op.name
            if op.fill_color_hex is not None:
                box.fill.solid()
                box.fill.fore_color.rgb = _parse_hex_color(op.fill_color_hex, "fill_color_hex")
            items = _normalize_paragraphs(op.paragraphs)
            effective_autofit = auto_fit_text if op.auto_fit is None else op.auto_fit
            _apply_text_frame_layout(
                box.text_frame,
                vertical_anchor=op.vertical_anchor,
                margin_lr_in=op.margin_lr_in,
                margin_tb_in=op.margin_tb_in,
            )
            _set_text_frame_paragraphs(
                box.text_frame,
                items,
                auto_fit=effective_autofit,
                default_font_name=op.font_name,
                default_font_size_pt=op.font_size_pt,
                default_bold=op.bold,
                default_italic=op.italic,
                default_color_rgb=_parse_hex_color(op.color_hex) if op.color_hex is not None else None,
                default_align=op.align,
                default_line_spacing=op.line_spacing,
                default_space_before_pt=op.space_before_pt,
                default_space_after_pt=op.space_after_pt,
                default_bullet=op.bullet,
            )
            bounds = (left_emu, top_emu, width_emu, height_emu)
            was_shrunk = False
            orig_pt = None
            applied_pt = None
            if effective_autofit:
                min_pt = op.min_font_pt if op.min_font_pt is not None else _DEFAULT_MIN_FONT_PT
                was_shrunk, orig_pt, applied_pt = _auto_fit_text_frame(
                    box,
                    bounds,
                    slide=slide,
                    min_font_pt=min_pt,
                )
            warning = _check_overflow(
                op.slide_index,
                box,
                [item.text for item in items],
                bounds_emu=bounds,
                slide=slide,
            )
            if warning:
                overflow_warnings.append(warning)
            summary_entry = {
                "step": step_idx,
                "op": op.op,
                "slide_index": op.slide_index,
                "shape_id": box.shape_id,
                "paragraph_count": len(items),
                "auto_fit": effective_autofit,
            }
            if was_shrunk:
                summary_entry["auto_fitted_from_pt"] = orig_pt
                summary_entry["auto_fitted_to_pt"] = applied_pt
            operations_summary.append(summary_entry)

        elif isinstance(op, UpdateShapeOp):
            slide = _resolve_slide(presentation, op.slide_index)
            shape, _, bounds, transform = _resolve_shape_with_context(
                slide, op.slide_index, op.shape_id, op.placeholder_idx
            )
            if any(v is not None for v in (op.left_in, op.top_in, op.width_in, op.height_in)):
                target_left = _in_to_emu(op.left_in) if op.left_in is not None else bounds[0]
                target_top = _in_to_emu(op.top_in) if op.top_in is not None else bounds[1]
                target_width = _in_to_emu(op.width_in) if op.width_in is not None else bounds[2]
                target_height = _in_to_emu(op.height_in) if op.height_in is not None else bounds[3]
                local_left, local_top, local_w, local_h = transform.inverse_bounds(
                    target_left, target_top, target_width, target_height
                )
                shape.left = local_left
                shape.top = local_top
                shape.width = local_w
                shape.height = local_h
                new_bounds = (target_left, target_top, target_width, target_height)
            else:
                new_bounds = bounds

            if op.fill_color_hex is not None:
                shape.fill.solid()
                shape.fill.fore_color.rgb = _parse_hex_color(op.fill_color_hex, "fill_color_hex")
            if op.line_color_hex is not None:
                shape.line.color.rgb = _parse_hex_color(op.line_color_hex, "line_color_hex")
            if op.rotation is not None:
                shape.rotation = op.rotation

            operations_summary.append(
                {
                    "step": step_idx,
                    "op": op.op,
                    "slide_index": op.slide_index,
                    "shape_id": shape.shape_id,
                    "left_in": _emu_to_in(new_bounds[0]),
                    "top_in": _emu_to_in(new_bounds[1]),
                    "width_in": _emu_to_in(new_bounds[2]),
                    "height_in": _emu_to_in(new_bounds[3]),
                }
            )

        elif isinstance(op, DeleteShapeOp):
            slide = _resolve_slide(presentation, op.slide_index)
            shape, _, _, _ = _resolve_shape_with_context(
                slide, op.slide_index, op.shape_id, op.placeholder_idx
            )
            parent = shape._element.getparent()
            if parent is None:
                raise ValueError(
                    f"Cannot remove shape id={shape.shape_id} on slide {op.slide_index}: no parent element."
                )
            removed_id = shape.shape_id
            removed_name = shape.name
            parent.remove(shape._element)
            operations_summary.append(
                {
                    "step": step_idx,
                    "op": op.op,
                    "slide_index": op.slide_index,
                    "deleted_shape_id": removed_id,
                    "deleted_shape_name": removed_name,
                }
            )

        elif isinstance(op, ReplaceTextOp):
            slide_indices = (
                [op.slide_index]
                if op.slide_index is not None
                else list(range(1, len(presentation.slides) + 1))
            )
            effective_autofit = auto_fit_text if op.auto_fit is None else op.auto_fit
            min_pt = op.min_font_pt if op.min_font_pt is not None else _DEFAULT_MIN_FONT_PT
            replacements = 0
            for s_idx in slide_indices:
                slide = _resolve_slide(presentation, s_idx)
                for shape, _, _, bounds, _ in _iter_shapes_with_bounds(slide.shapes):
                    if getattr(shape, "has_text_frame", False):
                        shape_hits = 0
                        for paragraph in shape.text_frame.paragraphs:
                            shape_hits += _replace_in_paragraph(
                                paragraph, op.find, op.replace, op.case_sensitive
                            )
                        if shape_hits:
                            replacements += shape_hits
                            if effective_autofit:
                                _auto_fit_text_frame(
                                    shape,
                                    bounds,
                                    slide=slide,
                                    min_font_pt=min_pt,
                                )
                            warning = _check_overflow(
                                s_idx,
                                shape,
                                [p.text for p in shape.text_frame.paragraphs],
                                bounds_emu=bounds,
                                slide=slide,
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
            shape, _, _, _ = _resolve_shape_with_context(slide, op.slide_index, op.shape_id, None)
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
                _set_text_frame_paragraphs(
                    cell.text_frame,
                    items,
                    auto_fit=False,
                    default_font_size_pt=(
                        cell_update.font_size_pt
                        if cell_update.font_size_pt is not None
                        else op.font_size_pt
                    ),
                    default_bold=cell_update.bold,
                    default_italic=cell_update.italic,
                    default_color_rgb=(
                        _parse_hex_color(cell_update.color_hex)
                        if cell_update.color_hex is not None
                        else None
                    ),
                    default_align=(
                        cell_update.align if cell_update.align is not None else op.align
                    ),
                )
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
            target_shape = None
            if op.shape_id is not None or op.placeholder_idx is not None:
                target_shape, _, bounds, _ = _resolve_shape_with_context(
                    slide, op.slide_index, op.shape_id, op.placeholder_idx
                )
                box_left, box_top, box_w, box_h = bounds
            else:
                box_left = _in_to_emu(op.left_in)
                box_top = _in_to_emu(op.top_in)
                box_w = _in_to_emu(op.width_in)
                box_h = _in_to_emu(op.height_in)
            if box_w <= 0 or box_h <= 0:
                raise ValueError(f"Target image box on slide {op.slide_index} has zero area.")

            if op.fit_mode == "cover":
                img_stream, img_w, img_h = _prepare_image_stream(
                    img_path,
                    fit_mode="cover",
                    target_w_emu=box_w,
                    target_h_emu=box_h,
                )
                final_w = box_w
                final_h = box_h
                final_left = box_left
                final_top = box_top
                picture = slide.shapes.add_picture(
                    img_stream,
                    final_left,
                    final_top,
                    width=final_w,
                    height=final_h,
                )
            else:
                img_stream, img_w, img_h = _prepare_image_stream(
                    img_path,
                    fit_mode="stretch",
                    target_w_emu=box_w,
                    target_h_emu=box_h,
                )
                scale = min(box_w / img_w, box_h / img_h)
                final_w = max(1, int(round(img_w * scale)))
                final_h = max(1, int(round(img_h * scale)))
                final_left = int(box_left + (box_w - final_w) // 2)
                final_top = int(box_top + (box_h - final_h) // 2)
                picture = slide.shapes.add_picture(
                    img_stream,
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
                    "fit_mode": op.fit_mode,
                    "picture_shape_id": picture.shape_id,
                    "left_in": _emu_to_in(final_left),
                    "top_in": _emu_to_in(final_top),
                    "width_in": _emu_to_in(final_w),
                    "height_in": _emu_to_in(final_h),
                }
            )

        elif isinstance(op, ReplaceImageOp):
            slide = _resolve_slide(presentation, op.slide_index)
            shape, _, bounds, _ = _resolve_shape_with_context(
                slide, op.slide_index, op.shape_id, op.placeholder_idx
            )
            blip_fill, blip = _find_shape_blip_fill(shape)
            if blip_fill is None or blip is None:
                raise ValueError(
                    f"Shape id={shape.shape_id} ('{shape.name}') on slide {op.slide_index} "
                    "does not contain an image fill to replace in-place. Use insert_image instead."
                )
            box_w, box_h = bounds[2], bounds[3]
            if box_w <= 0 or box_h <= 0:
                raise ValueError(f"Target image shape id={shape.shape_id} on slide {op.slide_index} has zero area.")

            img_path = _image_path(op.image_path)
            img_stream, out_w, out_h = _prepare_image_stream(
                img_path,
                fit_mode=op.fit_mode,
                target_w_emu=box_w,
                target_h_emu=box_h,
                background_hex=op.background_hex,
            )
            _, new_rid = slide.part.get_or_add_image_part(img_stream)
            blip.set(qn("r:embed"), new_rid)
            blip.attrib.pop(qn("r:link"), None)

            # Remove stale template crop rect so our cropped/fitted image renders cleanly inside the mask/frame.
            for src_rect in list(blip_fill.findall(qn("a:srcRect"))):
                blip_fill.remove(src_rect)
            if blip_fill.find(qn("a:stretch")) is None and blip_fill.find(qn("a:tile")) is None:
                stretch = OxmlElement("a:stretch")
                stretch.append(OxmlElement("a:fillRect"))
                blip_fill.append(stretch)

            operations_summary.append(
                {
                    "step": step_idx,
                    "op": op.op,
                    "slide_index": op.slide_index,
                    "shape_id": shape.shape_id,
                    "shape_name": shape.name,
                    "image_path": str(img_path),
                    "fit_mode": op.fit_mode,
                    "output_px": [out_w, out_h],
                }
            )

        elif isinstance(op, SetChartDataOp):
            slide = _resolve_slide(presentation, op.slide_index)
            shape, _, _, _ = _resolve_shape_with_context(slide, op.slide_index, op.shape_id, None)
            if not getattr(shape, "has_chart", False):
                raise ValueError(
                    f"Shape id={shape.shape_id} ('{shape.name}') on slide {op.slide_index} is not a chart."
                )
            chart = shape.chart
            chart_data = _build_category_chart_data(op.categories, op.series, op.number_format)
            chart.replace_data(chart_data)

            if op.title is not None:
                if op.title == "":
                    chart.has_title = False
                else:
                    chart.has_title = True
                    _set_text_frame_paragraphs(
                        chart.chart_title.text_frame,
                        _normalize_paragraphs(op.title),
                        auto_fit=False,
                    )
            if op.has_legend is not None:
                chart.has_legend = op.has_legend
            if op.show_data_labels is not None:
                for plot in chart.plots:
                    plot.has_data_labels = op.show_data_labels

            ctype_name = chart.chart_type.name if hasattr(chart.chart_type, "name") else ""
            _apply_chart_series_colors(chart, op.series, is_line="LINE" in ctype_name)

            operations_summary.append(
                {
                    "step": step_idx,
                    "op": op.op,
                    "slide_index": op.slide_index,
                    "shape_id": shape.shape_id,
                    "category_count": len(op.categories),
                    "series_count": len(op.series),
                }
            )

        elif isinstance(op, AddChartOp):
            slide = _resolve_slide(presentation, op.slide_index)
            chart_data = _build_category_chart_data(op.categories, op.series, op.number_format)
            graphic_frame = slide.shapes.add_chart(
                _CHART_TYPE_MAP[op.chart_type],
                _in_to_emu(op.left_in),
                _in_to_emu(op.top_in),
                _in_to_emu(op.width_in),
                _in_to_emu(op.height_in),
                chart_data,
            )
            if op.name:
                graphic_frame.name = op.name
            chart = graphic_frame.chart
            if op.title:
                chart.has_title = True
                chart.chart_title.text_frame.text = op.title
            else:
                chart.has_title = False
            chart.has_legend = op.has_legend
            if op.has_legend:
                chart.legend.position = _LEGEND_POSITION_MAP[op.legend_position]
                chart.legend.include_in_layout = False
            if op.show_data_labels:
                for plot in chart.plots:
                    plot.has_data_labels = True
            _apply_chart_series_colors(
                chart,
                op.series,
                is_line=op.chart_type in ("line", "line_markers"),
            )

            operations_summary.append(
                {
                    "step": step_idx,
                    "op": op.op,
                    "slide_index": op.slide_index,
                    "shape_id": graphic_frame.shape_id,
                    "chart_type": op.chart_type,
                    "category_count": len(op.categories),
                    "series_count": len(op.series),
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
            _delete_slide_at(presentation, op.slide_index)
            operations_summary.append(
                {
                    "step": step_idx,
                    "op": op.op,
                    "deleted_slide_index": op.slide_index,
                }
            )

        elif isinstance(op, DeleteSlidesOp):
            total = len(presentation.slides)
            unique_desc = sorted(set(op.slide_indices), reverse=True)
            for idx in unique_desc:
                if idx > total:
                    raise ValueError(f"slide_index {idx} is out of range (1..{total}).")
            for idx in unique_desc:
                _delete_slide_at(presentation, idx)
            operations_summary.append(
                {
                    "step": step_idx,
                    "op": op.op,
                    "deleted_slide_indices": sorted(unique_desc),
                    "deleted_count": len(unique_desc),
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

    layout_issues, layout_summary, issues_truncated = _audit_presentation_layout(presentation)

    if not confirm:
        preview_res: dict[str, Any] = {
            "applied": False,
            "preview": True,
            "source_path": str(source),
            "output_path": str(target),
            "initial_slide_count": initial_count,
            "final_slide_count": len(presentation.slides),
            "operations_summary": operations_summary,
            "overflow_warnings": overflow_warnings,
            "layout_summary": layout_summary,
            "layout_issues": layout_issues,
            "next_step": (
                "Fix any layout_issues (text_overflow, text_overlap, out_of_bounds, template_leftover), "
                "then repeat edit_pptx with confirm=true to write the output file."
                if layout_summary["total_issues"] > 0
                else "Layout audit clean. Repeat edit_pptx with confirm=true to write the output file."
            ),
        }
        if issues_truncated:
            preview_res["layout_issues_truncated"] = True
        return preview_res

    size_bytes = _save_presentation(presentation, target, overwrite)
    applied_res: dict[str, Any] = {
        "applied": True,
        "preview": False,
        "source_path": str(source),
        "output_path": str(target),
        "size_bytes": size_bytes,
        "initial_slide_count": initial_count,
        "final_slide_count": len(presentation.slides),
        "operations_summary": operations_summary,
        "overflow_warnings": overflow_warnings,
        "layout_summary": layout_summary,
        "layout_issues": layout_issues,
    }
    if issues_truncated:
        applied_res["layout_issues_truncated"] = True
    return applied_res


def register_pptx_tools(mcp: FastMCP) -> None:
    from tools.pptx.render import render_pptx_slides
    from tools.shared.annotations import (
        READ_ONLY_LOCAL,
        WRITE_DESTRUCTIVE_LOCAL,
        WRITE_LOCAL_IDEMPOTENT,
    )

    mcp.tool(description=inspect_pptx.__doc__, annotations=READ_ONLY_LOCAL)(inspect_pptx)
    mcp.tool(description=read_pptx.__doc__, annotations=READ_ONLY_LOCAL)(read_pptx)
    mcp.tool(
        description=(
            "Preview (confirm=false) or apply (confirm=true) structured edits to a .pptx copy. "
            "Recommended template workflow: inspect_pptx(summary_only=true) to browse slides and theme palette, "
            "select_slides/duplicate_slide to duplicate layouts and drop unused template/resource slides, "
            "then edit content and fix any layout_issues before confirm=true. "
            "Supported ops: select_slides, duplicate_slide, add_slide, delete_slide, delete_slides, "
            "reorder_slides, set_text (supports inline rich runs with bold/italic/underline/color/superscript/"
            "subscript/hyperlink + smart auto-fit font scaling), add_textbox, update_shape, delete_shape, "
            "replace_text, set_table, insert_image (contain/cover), replace_image (in-place keeping mask/Z-order "
            "with cover/contain/stretch), set_chart_data, add_chart, and set_notes."
        ),
        annotations=WRITE_DESTRUCTIVE_LOCAL,
    )(edit_pptx)
    mcp.tool(
        description=(
            "Render PowerPoint (.pptx) slides (e.g. '1,3-5') as PNG files in a writable folder "
            "via headless LibreOffice and PDFium, replacing previous renders of the same name and "
            "returning metadata (with optional keep_pdf=true)."
        ),
        annotations=WRITE_LOCAL_IDEMPOTENT,
    )(render_pptx_slides)
