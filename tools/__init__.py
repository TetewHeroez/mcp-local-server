import os

from fastmcp import FastMCP

from tools.archives import register_archive_tools
from tools.audio import register_audio_tools
from tools.files import register_file_tools
from tools.git_tools import register_git_tools
from tools.images import register_image_tools
from tools.jobs import register_job_tools
from tools.node_cmd import register_node_cmd_tools
from tools.pdf import register_pdf_tools
from tools.search import register_search_tools
from tools.system import register_system_tools
from tools.web import register_web_tools


def _enabled(name: str) -> bool:
    value = os.getenv(name, "").strip().lower()
    if value in {"", "1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Invalid {name}: expected 1/0, true/false, yes/no or on/off.")


def register_tools(mcp: FastMCP) -> None:
    word_enabled = _enabled("ENABLE_WORD_TOOLS")
    latex_enabled = _enabled("ENABLE_LATEX_TOOLS")
    if word_enabled:
        try:
            from tools.docx_tools import register_docx_tools
        except ModuleNotFoundError as exc:
            if exc.name != "docx":
                raise
            raise RuntimeError(
                "ENABLE_WORD_TOOLS requires python-docx. Run pip install -r requirements-word.txt "
                "or set ENABLE_WORD_TOOLS=false."
            ) from exc
    if latex_enabled:
        from tools.latex import register_latex_tools

    register_file_tools(mcp)
    register_search_tools(mcp)
    if word_enabled:
        register_docx_tools(mcp)
    register_pdf_tools(mcp)
    register_image_tools(mcp)
    register_archive_tools(mcp)
    register_web_tools(mcp)
    if latex_enabled:
        register_latex_tools(mcp)
    register_node_cmd_tools(mcp)
    register_git_tools(mcp)
    register_system_tools(mcp)
    register_job_tools(mcp)
    register_audio_tools(mcp)
