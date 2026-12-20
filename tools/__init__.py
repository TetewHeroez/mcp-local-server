from fastmcp import FastMCP

from tools.files import register_file_tools
from tools.latex import register_latex_tools
from tools.pdf import register_pdf_tools
from tools.search import register_search_tools


def register_tools(mcp: FastMCP) -> None:
    register_file_tools(mcp)
    register_search_tools(mcp)
    register_pdf_tools(mcp)
    register_latex_tools(mcp)
