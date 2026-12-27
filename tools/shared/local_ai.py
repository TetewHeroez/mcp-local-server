"""Check optional runtimes without loading native libraries in the MCP process."""

from importlib import util

from config import tool_enabled


def _runtime_error(feature: str, *modules: str) -> dict[str, str] | None:
    if not tool_enabled("ENABLE_LOCAL_AI_TOOLS"):
        status = "disabled"
        reason = f"{feature} is disabled (ENABLE_LOCAL_AI_TOOLS=false). Set ENABLE_LOCAL_AI_TOOLS=true."
    else:
        try:
            if all(util.find_spec(name) is not None for name in modules):
                return None
        except (ImportError, ValueError, OSError):
            # Incomplete installations can leave a module with no usable spec.
            pass
        status = "unavailable"
        reason = f"{feature} is unavailable because required packages are missing."
    return {
        "status": status,
        "error": rf"{reason} Run .\setup.ps1 to install the AI packages (requirements-ai.txt), then restart the server.",
    }


def ocr_error() -> dict[str, str] | None:
    problem = _runtime_error("YomiToku OCR", "yomitoku", "torch", "torchvision", "numpy")
    if problem:
        problem["error"] += " You can also use render_pdf_page to view the page."
    return problem


def audio_error() -> dict[str, str] | None:
    return _runtime_error("Audio transcription (faster-whisper)", "faster_whisper", "av", "ctranslate2")
