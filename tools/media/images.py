from pathlib import Path
from typing import Any

from fastmcp import FastMCP
from PIL import Image, ImageOps

from tools.shared.safe_io import atomic_output, check_output, checked_path

_OUTPUT_FORMATS = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG", ".webp": "WEBP"}
_INPUT_FORMATS = {
    **_OUTPUT_FORMATS,
    ".bmp": "BMP",
    ".gif": "GIF",
    ".tif": "TIFF",
    ".tiff": "TIFF",
}
_MAX_PIXELS = 40_000_000


def _image_source(file_path: str) -> Path:
    source = checked_path(file_path)
    if source.suffix.lower() not in _INPUT_FORMATS:
        raise ValueError("Expected a PNG, JPEG, WebP, BMP, GIF or TIFF file.")
    if not source.is_file():
        raise FileNotFoundError(f"Image file not found: {source}")
    return source


def _open_image(path: Path) -> Image.Image:
    image = Image.open(path, formats=[_INPUT_FORMATS[path.suffix.lower()]])
    if image.width * image.height > _MAX_PIXELS:
        image.close()
        raise ValueError(f"Image exceeds the {_MAX_PIXELS}-pixel limit.")
    return image


def _has_alpha(image: Image.Image) -> bool:
    return (
        "A" in image.getbands()
        or "transparency" in image.info
        or (image.palette is not None and image.palette.mode == "RGBA")
    )


def inspect_image(file_path: str) -> dict[str, Any]:
    source = _image_source(file_path)
    with _open_image(source) as image:
        return {
            "path": str(source),
            "format": image.format,
            "mode": image.mode,
            "width": image.width,
            "height": image.height,
            "size_bytes": source.stat().st_size,
            "has_alpha": _has_alpha(image),
            "has_exif": bool(image.getexif()),
        }


def _image_destination(
    source: Path, output_path: str | None, requested_format: str | None,
) -> tuple[Path, str]:
    requested_suffix = None
    if requested_format is not None:
        requested_suffix = "." + requested_format.lower()
        if requested_suffix not in _OUTPUT_FORMATS:
            raise ValueError("format must be PNG, JPEG or WebP.")
    if output_path is None:
        suffix = requested_suffix or source.suffix.lower()
        if suffix not in _OUTPUT_FORMATS:
            suffix = ".png"
        output_path = str(source.with_name(f"{source.stem}_optimized{suffix}"))
    target = checked_path(output_path, writable=True)
    output_format = _OUTPUT_FORMATS.get(target.suffix.lower())
    if output_format is None:
        raise ValueError("Output must be a PNG, JPEG or WebP file.")
    if requested_suffix and _OUTPUT_FORMATS[requested_suffix] != output_format:
        raise ValueError("format must match the output file extension.")
    return target, output_format


def _crop(image: Image.Image, crop_box: list[int]) -> Image.Image:
    if len(crop_box) != 4 or any(type(value) is not int for value in crop_box):
        raise ValueError("crop_box must contain four integers [left, top, right, bottom].")
    left, top, right, bottom = crop_box
    if not (0 <= left < right <= image.width and 0 <= top < bottom <= image.height):
        raise ValueError("crop_box must be inside the image and have positive area.")
    return image.crop((left, top, right, bottom))


def optimize_image(
    file_path: str,
    output_path: str | None = None,
    max_width: int | None = None,
    max_height: int | None = None,
    crop_box: list[int] | None = None,
    format: str | None = None,
    quality: int = 85,
    overwrite: bool = False,
) -> dict[str, Any]:
    source = _image_source(file_path)
    target, output_format = _image_destination(source, output_path, format)
    if not isinstance(overwrite, bool):
        raise ValueError("overwrite must be a boolean.")
    check_output(target, overwrite)
    if type(quality) is not int or not 1 <= quality <= 95:
        raise ValueError("quality must be an integer between 1 and 95.")
    for bound in (max_width, max_height):
        if bound is not None and (type(bound) is not int or bound < 1):
            raise ValueError("max_width and max_height must be positive integers.")

    original_bytes = source.stat().st_size
    with _open_image(source) as image:
        width, height = image.size
        region = _crop(image, crop_box) if crop_box is not None else image
        optimized = ImageOps.exif_transpose(region)
    if _has_alpha(optimized) and optimized.mode != "RGBA":
        optimized = optimized.convert("RGBA")
    elif optimized.mode not in {"L", "RGB", "RGBA"}:
        optimized = optimized.convert("RGB")
    optimized.thumbnail(
        (max_width or optimized.width, max_height or optimized.height),
        Image.Resampling.LANCZOS,
    )
    if output_format == "JPEG" and optimized.mode == "RGBA":
        background = Image.new("RGB", optimized.size, "white")
        background.paste(optimized, mask=optimized.getchannel("A"))
        optimized = background
    optimized.info.clear()
    options = {"optimize": True} if output_format == "PNG" else {"quality": quality}
    with atomic_output(target, overwrite) as temporary:
        optimized.save(temporary, format=output_format, **options)
        optimized_bytes = temporary.stat().st_size
    return {
        "source_path": str(source),
        "output_path": str(target),
        "format": output_format,
        "original_size_bytes": original_bytes,
        "optimized_size_bytes": optimized_bytes,
        "original_width": width,
        "original_height": height,
        "width": optimized.width,
        "height": optimized.height,
        "savings_percent": round((original_bytes - optimized_bytes) * 100 / original_bytes, 2),
    }


def register_image_tools(mcp: FastMCP) -> None:
    from tools.shared.annotations import READ_ONLY_LOCAL, WRITE_LOCAL

    mcp.tool(
        description="Inspect image dimensions, format and metadata presence.",
        annotations=READ_ONLY_LOCAL,
    )(inspect_image)
    mcp.tool(
        description=(
            "Crop [left, top, right, bottom], fit within maximum dimensions and save "
            "the first frame as PNG, JPEG or WebP without EXIF metadata."
        ),
        annotations=WRITE_LOCAL,
    )(optimize_image)
