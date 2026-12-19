from fastmcp import FastMCP
from pypdf import PdfReader

from security import ensure_not_sensitive, resolve_safe_path


def read_pdf(
    file_path: str,
    start_page: int = 1,
    end_page: int | None = None,
) -> dict[str, str | int]:
    target = resolve_safe_path(file_path)
    ensure_not_sensitive(target)
    if not target.exists() or not target.is_file():
        raise FileNotFoundError(f"File not found: {target}")
    reader = PdfReader(str(target))
    total_pages = len(reader.pages)
    final_page = end_page if end_page is not None else total_pages
    if start_page < 1 or final_page < start_page or final_page > total_pages:
        raise ValueError(f"Page range must be between 1 and {total_pages}.")
    if final_page - start_page + 1 > 20:
        raise ValueError("A maximum of 20 PDF pages can be read per request.")
    content = "\n\n".join(
        reader.pages[page_number - 1].extract_text() or ""
        for page_number in range(start_page, final_page + 1)
    )
    return {
        "path": str(target),
        "total_pages": total_pages,
        "start_page": start_page,
        "end_page": final_page,
        "content": content,
    }


def register_pdf_tools(mcp: FastMCP) -> None:
    mcp.tool(description="Extract text from a specified range of PDF pages")(read_pdf)
