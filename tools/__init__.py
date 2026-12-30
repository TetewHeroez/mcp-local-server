import logging

from fastmcp import FastMCP

from config import mendeley_credentials, tool_enabled
from tools.citations import register_citation_tools
from tools.filesystem.archives import register_archive_tools
from tools.filesystem.files import register_file_tools
from tools.filesystem.search import register_search_tools
from tools.git.repository import register_git_tools
from tools.media.images import register_image_tools
from tools.pdf.reader import register_pdf_tools
from tools.system.jobs import register_job_tools
from tools.system.node_cmd import register_node_cmd_tools
from tools.system.pytest_runner import register_pytest_tools
from tools.system.resources import register_system_tools
from tools.web.fetch import register_web_tools


def register_tools(mcp: FastMCP) -> None:
    word_enabled = tool_enabled("ENABLE_WORD_TOOLS")
    pptx_enabled = tool_enabled("ENABLE_PPTX_TOOLS")
    latex_enabled = tool_enabled("ENABLE_LATEX_TOOLS")
    typst_enabled = tool_enabled("ENABLE_TYPST_TOOLS")
    skills_enabled = tool_enabled("ENABLE_SKILLS_TOOLS")
    local_ai_enabled = tool_enabled("ENABLE_LOCAL_AI_TOOLS")
    mendeley_enabled = tool_enabled("ENABLE_MENDELEY_TOOLS") and all(mendeley_credentials())
    if word_enabled:
        try:
            from tools.word.docx import register_docx_tools
        except ModuleNotFoundError as exc:
            if exc.name != "docx":
                raise
            logging.getLogger(__name__).warning(
                r"Word tools require python-docx. Run .\setup.ps1 or set ENABLE_WORD_TOOLS=false."
            )
            word_enabled = False
    if pptx_enabled:
        try:
            from tools.pptx.slides import register_pptx_tools
        except ModuleNotFoundError as exc:
            if exc.name != "pptx":
                raise
            logging.getLogger(__name__).warning(
                r"PowerPoint tools require python-pptx. Run .\setup.ps1 or set ENABLE_PPTX_TOOLS=false."
            )
            pptx_enabled = False
    if latex_enabled:
        from tools.latex.compiler import register_latex_tools
    if typst_enabled:
        from tools.typst.compiler import register_typst_tools
    if skills_enabled:
        from tools.skills.manager import register_skills_tools

    register_file_tools(mcp)
    register_search_tools(mcp)
    if word_enabled:
        register_docx_tools(mcp)
        if mendeley_enabled:
            from tools.mendeley import register_mendeley_tools

            register_mendeley_tools(mcp)
    if pptx_enabled:
        register_pptx_tools(mcp)
    register_pdf_tools(mcp)
    register_image_tools(mcp)
    register_archive_tools(mcp)
    register_web_tools(mcp)
    register_citation_tools(mcp)
    if latex_enabled:
        register_latex_tools(mcp)
    if typst_enabled:
        register_typst_tools(mcp)
    if skills_enabled:
        register_skills_tools(mcp)
    register_node_cmd_tools(mcp)
    register_pytest_tools(mcp)
    register_git_tools(mcp)
    register_system_tools(mcp)
    register_job_tools(mcp)
    if local_ai_enabled:
        from tools.media.audio import register_audio_tools
        from tools.pdf.reader import register_ocr_tools

        register_ocr_tools(mcp)
        register_audio_tools(mcp)
