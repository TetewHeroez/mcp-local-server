from fastmcp import FastMCP

from config import mendeley_credentials, tool_enabled
from tools.citations import register_citation_tools
from tools.filesystem.archives import register_archive_tools
from tools.filesystem.files import register_file_tools
from tools.filesystem.search import register_search_tools
from tools.git.repository import register_git_tools
from tools.media.audio import register_audio_tools
from tools.media.images import register_image_tools
from tools.pdf.reader import register_pdf_tools
from tools.system.jobs import register_job_tools
from tools.system.node_cmd import register_node_cmd_tools
from tools.system.resources import register_system_tools
from tools.web.fetch import register_web_tools


def register_tools(mcp: FastMCP) -> None:
    word_enabled = tool_enabled("ENABLE_WORD_TOOLS")
    latex_enabled = tool_enabled("ENABLE_LATEX_TOOLS")
    mendeley_enabled = word_enabled and all(mendeley_credentials())
    if word_enabled:
        try:
            from tools.word.docx import register_docx_tools
        except ModuleNotFoundError as exc:
            if exc.name != "docx":
                raise
            raise RuntimeError(
                "ENABLE_WORD_TOOLS requires python-docx. Run python install.py "
                "or set ENABLE_WORD_TOOLS=false."
            ) from exc
    if latex_enabled:
        from tools.latex.compiler import register_latex_tools

    register_file_tools(mcp)
    register_search_tools(mcp)
    if word_enabled:
        register_docx_tools(mcp)
        if mendeley_enabled:
            from tools.mendeley import register_mendeley_tools

            register_mendeley_tools(mcp)
    register_pdf_tools(mcp)
    register_image_tools(mcp)
    register_archive_tools(mcp)
    register_web_tools(mcp)
    register_citation_tools(mcp)
    if latex_enabled:
        register_latex_tools(mcp)
    register_node_cmd_tools(mcp)
    register_git_tools(mcp)
    register_system_tools(mcp)
    register_job_tools(mcp)
    register_audio_tools(mcp)
