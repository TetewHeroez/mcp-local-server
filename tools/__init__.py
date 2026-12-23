from fastmcp import FastMCP

from tools.audio import register_audio_tools
from tools.files import register_file_tools
from tools.git_tools import register_git_tools
from tools.jobs import register_job_tools
from tools.latex import register_latex_tools
from tools.node_cmd import register_node_cmd_tools
from tools.pdf import register_pdf_tools
from tools.search import register_search_tools
from tools.system import register_system_tools


def register_tools(mcp: FastMCP) -> None:
    register_file_tools(mcp)
    register_search_tools(mcp)
    register_pdf_tools(mcp)
    register_latex_tools(mcp)
    register_node_cmd_tools(mcp)
    register_git_tools(mcp)
    register_system_tools(mcp)
    register_job_tools(mcp)
    register_audio_tools(mcp)
