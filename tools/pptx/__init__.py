"""PowerPoint inspection, reading, non-destructive editing, and slide rendering."""

from tools.pptx.render import render_pptx_slides

__all__ = [
    "inspect_pptx",
    "read_pptx",
    "edit_pptx",
    "render_pptx_slides",
    "register_pptx_tools",
]

_SLIDES_EXPORTS = {"inspect_pptx", "read_pptx", "edit_pptx", "register_pptx_tools"}


def __getattr__(name: str):
    if name in _SLIDES_EXPORTS:
        from tools.pptx import slides as _slides

        return getattr(_slides, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
