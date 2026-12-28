"""Module selection shared by the standard-library bootstrap and the server."""

DEFAULTS = {
    "ENABLE_WORD_TOOLS": True,
    "ENABLE_PPTX_TOOLS": False,
    "ENABLE_LOCAL_AI_TOOLS": False,
    "ENABLE_LATEX_TOOLS": False,
    "ENABLE_TYPST_TOOLS": False,
    "ENABLE_MENDELEY_TOOLS": True,
}


def parse_flag(name: str, raw: str | None) -> bool:
    value = (raw or "").strip().lower()
    if not value:
        return DEFAULTS.get(name, False)
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Invalid {name}: expected 1/0, true/false, yes/no or on/off.")
