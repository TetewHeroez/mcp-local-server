# MCP Local Server

A Windows-focused [FastMCP](https://github.com/jlowin/fastmcp) server for managing local files through clients that support the Model Context Protocol (MCP). The project provides an HTTP MCP server and a local web UI.

MCP tools are restricted to directories listed in `ALLOWED_DIRS`. Roots listed in `READ_ONLY_DIRS` and all their descendants are read-only. Sensitive file patterns are blocked, direct write/edit/delete access to Git `.git` metadata is denied, text reads are limited to 2 MB, and `read_pdf` accepts up to 20 PDF pages per request while limiting OCR to a smaller configurable batch.

## Features

- 41 MCP tools for local files, Word documents, Git, PDFs, images, ZIP archives, public web access, system resources, controlled LaTeX workflows, async jobs, and local audio transcription.
- A local web UI for browsing and managing allowed directories.
- Cloudflare Named Tunnel and PM2 deployment for remote MCP access and process management.

## Project structure

`server.py` remains the PM2 entry point. Configuration, security, and tools are grouped by responsibility without creating a separate file for every tool:

| File | Purpose |
| --- | --- |
| `server.py` | Initializes FastMCP, registers tools, and starts the server |
| `config.py` | Loads environment settings, hot-reloads allowed and read-only directories, and defines limits |
| `security.py` | Validates paths, blocks sensitive files, and provides shared text I/O helpers |
| `tools/files.py` | File and directory operation tools |
| `tools/search.py` | Search, batch replacement and directory trees |
| `tools/pdf.py` | PDF text extraction and PNG rendering |
| `tools/docx_tools.py` | Indexed Word reads, edit previews and document creation with python-docx |
| `tools/images.py` | Image inspection and optimization with Pillow |
| `tools/archives.py` | ZIP creation and extraction |
| `tools/web.py` | Public HTTP(S) text retrieval and downloads |
| `tools/safe_io.py` | Path checks and atomic file publication for these tools |
| `tools/ocr_worker.py` | Recyclable subprocess for OCR inference |
| `tools/latex.py` | Restricted LaTeX compilation, linting, bibliography processing, and diagnostics |
| `tools/git_tools.py` | Git status, diff, log, restore and local commits |
| `tools/system.py` | System memory, disk, and OCR-worker resource reporting |
| `tools/jobs.py` | Async job queue, status, cancellation, and paginated result tools |
| `tools/audio.py` | Local audio transcription tool with caching and job integration |
| `tools/whisper_worker.py` | Isolated `faster-whisper` subprocess worker with progress streaming |
| `tools/__init__.py` | Registers tool groups |
| `ui.py`, `ui.html` | Local web UI |
| `pyproject.toml`, `uv.lock`, `requirements*.txt` | Project metadata, locked dependencies, and pip installation profiles |
| `.env.example` | Local configuration template |
| `launcher.js` | Forwards process output and signals for PM2 |
| `ecosystem.config.example.js` | PM2 and Cloudflare Tunnel process template |

Create `.env` and `ecosystem.config.js` locally from their examples; both local files are ignored by Git. `launcher.js` has no additional Node.js dependencies, but PM2 must be installed globally for deployment.

## Requirements

- Windows 10/11
- Python 3.11 through 3.13 for this project; YomiToku itself supports Python 3.10 through 3.13
- [`uv`](https://docs.astral.sh/uv/getting-started/installation/) for Python environments and dependencies
- [Node.js LTS and npm](https://nodejs.org/en/download) for PM2
- PM2 for managing the server and tunnel processes
- `cloudflared` for the Cloudflare Named Tunnel

## Clone and configure

Run these commands in PowerShell:

```powershell
git clone "https://github.com/<owner>/<repository>.git"
Set-Location "<repository>"
uv venv --seed
Copy-Item .env.example .env
npm install --global pm2
```

### Installation profiles

Activate the environment with `.venv\Scripts\Activate.ps1`. For a specific CPU or CUDA build, [install PyTorch first](#ocr-for-scanned-pdfs). Run one command below and set the two flags in `.env`. Restart the server and refresh the MCP client's tool list after a change.

| Profile | Install in the activated environment | `ENABLE_WORD_TOOLS` | `ENABLE_LATEX_TOOLS` |
| --- | --- | --- | --- |
| Word-only | `pip install -r requirements-word.txt` | `true` | `false` |
| LaTeX-only | `pip install -r requirements-base.txt` | `false` | `true` |
| Full (default) | `pip install -r requirements.txt` | `true` | `true` |

Every profile includes filesystem, PDF/OCR, image, archive, web, Git, Node, system and job tools. For base tools alone, install `requirements-base.txt` and set both flags to `false`. Disabled groups are omitted from the MCP schema. Missing or blank flags default to `true`. Values accept `1/0`, `true/false`, `yes/no` and `on/off` in any letter case. An invalid value stops startup and identifies the setting.

Word requires `python-docx`. The [LaTeX tools](#compile-latex-documents) use separately installed executables. `transcribe_audio` is registered in every profile and loads `faster-whisper` in its worker when needed. Install the Full profile for transcription.

Use `uv run --no-sync` to keep the selected pip profile and PyTorch build. The locked `uv sync` workflow installs the full dependency set.

Install Node.js/npm and `cloudflared` before deploying with PM2. Cloudflare's [Windows installation instructions](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/) cover `cloudflared`.

Edit `.env` and configure at least:

- `ALLOWED_DIRS`: one or more existing directories the server may manage, separated by `;`.
- `READ_ONLY_DIRS`: optional directories that MCP tools may read but never modify, separated by `;`. All descendants inherit read-only access. Leave empty to keep all allowed directories writable.
- `MCP_PATH`: replace the placeholder with a random, hard-to-guess path.
- `MCP_ALLOWED_HOSTS`: set the local hosts used by your MCP client. Add the public hostname only when using the tunnel.
- `OCR_DEVICE`: use `auto` to select CUDA when available and CPU otherwise, or override with `cpu`, `cuda`, or `cuda:<index>`.
- `OCR_MAX_PAGES_PER_CALL`: maximum OCR pages processed in one call; defaults to `2` and accepts values from `1` to `3`.
- `OCR_MIN_TEXT_CHARS`: in `auto` mode, OCR pages whose extracted text contains fewer non-whitespace characters than this threshold; defaults to `20`.
- `OCR_DEFAULT_DPI`: render resolution for OCR; defaults to `200` and is limited to `72`–`300`.
- `OCR_DEFAULT_LITE`: use YomiToku's lighter text-recognition model by default; defaults to `true`.
- `OCR_DEFAULT_IGNORE_RUBY`: omit detected ruby/furigana text by default; defaults to `false`.
- `OCR_TIMEOUT_SECONDS`: OCR time budget per `read_pdf` call; defaults to `90` seconds. A late out-of-memory failure can add up to `30` seconds for the fallback attempt.
- `OCR_MODE`: use `full` for YomiToku `DocumentAnalyzer` or `ocr_only` for its two-model text detector and recognizer; defaults to `full`.
- `OCR_MAX_BATCH_SIZE`: hard cap for recognizer batches; defaults to `16`, below YomiToku's default of `64`.
- `OCR_WIDTH_BUDGET`: dynamic-width recognizer batch budget; defaults to `4000`, below YomiToku's default of `8000`.
- `OCR_NUM_WORKERS`: recognizer crop-loading workers; defaults to `1`.
- `OCR_DETECTOR_LIMIT_SIZE`: optional YomiToku text detector `data.limit_size` override; leave empty to use its model default.
- `OCR_WORKER_IDLE_SECONDS`: shut down the OCR subprocess after this many idle seconds; defaults to `120`.
- `OCR_WORKER_MAX_PAGES`: recycle the OCR subprocess after this many successful pages; defaults to `5`.
- `OCR_WORKER_MAX_RSS_MB`: recycle the subprocess after a page if its resident memory reaches this limit; defaults to `2048` MB. RSS monitoring uses `psutil`.
- `OCR_CACHE_TTL_DAYS`: maximum age in days for `.ocr_cache/` entries based on last access/modification time; defaults to `30` (`0` disables age-based pruning).
- `OCR_CACHE_MAX_MB`: maximum total size in MB for `.ocr_cache/`; defaults to `100` (`0` disables size-based pruning). When exceeded, the oldest entries are evicted down to about 80% of the quota.
- `LATEX_DEFAULT_ENGINE`: default engine for `compile_latex` when `engine="auto"` and no valid TeX magic comment is present; defaults to `lualatex`.
- `LATEX_BIN_DIR`: optional directory containing the LaTeX engine binaries; leave empty to search `PATH`.
- `LATEX_DISTRO`: use `auto`, `miktex`, or `texlive` to select safe engine flags; defaults to `auto` detection from the engine version.
- `LATEX_TIMEOUT_SECONDS`: default compile timeout in seconds; defaults to `90` and is capped at `110`.
- `LATEX_MAX_RUNS`: maximum passes for `runs="auto"`; defaults to `3` and accepts values from `1` to `3`.
- `CHKTEX_IGNORE_WARNINGS`: optional comma- or space-separated `chktex` warning numbers (`1`–`99`) suppressed by `check_latex`; leave empty to use `chktex` defaults.
- `JOB_MAX_CONCURRENT`: maximum number of heavy async jobs running concurrently; defaults to `1`.
- `JOB_TTL_HOURS`: retention period in hours for finished job metadata and outputs under `.jobs/`; defaults to `24`.
- `WHISPER_DEVICE`: device selection for `faster-whisper` (`auto`, `cpu`, or `cuda`); defaults to `auto`.
- `WHISPER_COMPUTE_TYPE`: CTranslate2 quantization mode (`auto` selects `int8` on CPU and `int8_float16` on CUDA); defaults to `auto`.
- `WHISPER_MODEL`: default Whisper model (`base`, `small`, `medium`, `large-v3-turbo`, or `large-v3`); defaults to `small`.
- `WHISPER_DEFAULT_LANGUAGE`: default spoken language code or `auto` for detection; defaults to `ja`.
- `WHISPER_WORKER_IDLE_SECONDS`: idle timeout in seconds for the Whisper worker subprocess; defaults to `60`.

Restart the MCP server after changing `.env` or application code so the new settings take effect.

## OCR for scanned PDFs

`read_pdf` runs OCR in a separate Python subprocess using newline-delimited JSON over standard input/output; it does not open a network port. The worker is stopped after the configured idle period, page count, or RSS threshold, so the operating system can reclaim its model memory without restarting the MCP server. Worker timeouts, crashes, and errors also terminate the child process.

The default `OCR_MODE=full` uses YomiToku's `DocumentAnalyzer`. Set `OCR_MODE=ocr_only` to use only YomiToku's `OCR` text detector and recognizer when layout and table analysis are not needed. With `OCR_DEFAULT_LITE=true`, both modes use `parseq-tiny-dynw-v4` with dynamic-width batching and bucketing. The batch-size, width-budget, worker-count, and optional detector-limit settings map to YomiToku's structured model configuration.

If the worker reports an out-of-memory error, `read_pdf` discards it and retries that page in a fresh worker with `OCR` mode, the lite recognizer, a smaller batch and width budget, one crop worker, and a reduced detector limit. After a successful fallback, only one OCR page is processed in that `read_pdf` call; later OCR pages are reported through the existing `truncated` and `next_start_page` fields. If fallback also fails, the warning includes summaries of both profiles. The existing path validation, sensitive-file restrictions, structured response, and `.ocr_cache` behavior are unchanged.

OCR model loading is lazy: importing or starting the server does not load the model, but the first OCR request downloads or loads model files and can take longer. The tool returns text and structured page metadata only; it does not return page images.

The internal `.ocr_cache/` directory is pruned automatically at server startup and on a throttled schedule after new cache writes (removing stale `*.tmp` files, entries past `OCR_CACHE_TTL_DAYS`, and oldest entries down to ~80% of `OCR_CACHE_MAX_MB` when over quota). Cache hits refresh file modification time for LRU-style retention on Windows. Use `clear_ocr_cache(max_age_days=None, dry_run=false)` to preview or remove cached entries manually.

## Batch edits and local commits

`search_replace_batch(dir_path, pattern, replacement, file_glob="*.txt")` previews matching lines and counts in writable UTF-8 files. Repeat with `confirm=true` to apply the current matches. The tool skips Git metadata, sensitive paths, links, binary files and files over 2 MiB. It scans up to 50 eligible files by default (maximum 200). Check `truncated` before confirming. Literal matching is case-sensitive by default. Use `case_sensitive=false` to ignore case or `is_regex=true` for regular expressions with capture references. The regex engine has a one-second matching timeout per file. Writes are atomic per file.

`git_commit(repo_path, message, paths=["notes.txt"])` previews repository-relative paths. Choose either `paths` or `all_changes=true`. Review `files_to_commit` and repeat with `confirm=true` for a local commit. Configure `user.name` and `user.email` in the local repository first. Sensitive candidates and unrelated staged changes block staging. The result includes the branch, commit hash and summary. No remote push is performed.

## Word documents

The Word tools use `python-docx` locally and accept only `.docx` files. Convert older `.doc` files first. Before reading or editing, the server checks the ZIP package for corruption and limits it to 25 MiB on disk, 2,000 entries and 100 MiB uncompressed. All document and image paths follow the existing directory, sensitive-file and Git metadata rules.

1. Call `read_docx(file_path)` to locate content. For long documents, start with `outline_only=true`, then [read the relevant paragraph range](#reading-long-word-documents). Paragraph indices include empty paragraphs. Table, row and column indices also start at zero.
2. Call `edit_docx` with 1–100 operations. Review `changes_count` and the first 50 before/after samples. The default preview runs in memory. Repeat the request with `confirm=true` to apply it to the current source. Supply `output_path` to edit a writable copy of a read-only source. Omitting it edits the original in place. Replacing a different existing file requires `overwrite=true`.
3. Use `create_docx` to save a new document immediately. Set `overwrite=true` to replace an existing file. Both writing tools save to a temporary file in the destination folder and publish it atomically.

### Reading long Word documents

The default `read_docx(file_path)` still reads body paragraphs and full top-level table data, with headers and footers disabled. The original positional arguments `file_path`, `include_headers_footers` and `max_chars` keep their order.

1. **Map the document.** Call `read_docx` with `{"file_path":"thesis.docx","outline_only":true}`. This selects paragraphs whose style contains `Heading`, `Title` or `Subtitle` (case-insensitive) or whose paragraph properties contain `w:outlineLvl`. Each keeps its original `index`, `style`, `align` and `text`. Tables show `table_index`, `rows`, `cols` and `header_preview`, a shortened list of first-row cell texts.
2. **Read a chapter.** If a heading starts at index 80 and the next chapter starts at 160, request `{"file_path":"thesis.docx","start_paragraph":80,"end_paragraph":159,"include_tables":false}`. Both endpoints are inclusive. `start_paragraph` defaults to 0 and `end_paragraph` defaults to the last paragraph. The server clamps an end past the document and rejects an invalid start in a nonempty document.
3. **Continue.** Check `returned_paragraph_range` for the first and last returned indices, or `null` for an empty result. When `has_more_paragraphs` is true, pass `next_start_paragraph` as the next `start_paragraph`. Keep the same end for a bounded chapter and stop when the cursor passes it. The cursor refers to the original body, so it may point to ordinary text after a heading. A range without headings advances past that range.
4. **Inspect selected tables.** Use `{"file_path":"thesis.docx","table_indices":[2,0],"start_paragraph":80,"end_paragraph":80}` to read tables 2 and 0 in that order alongside one paragraph. Table selection is independent of the paragraph range. Omit `table_indices` for all tables, pass `[]` for none, or set `include_tables=false` to skip tables entirely. Every requested index is checked before reading table content. Use `outline_only=false` (default) for the full `data` matrix.

`paragraph_count` and `table_count` always describe the whole body. The character budget is shared by paragraph text, selected table cells and optional header/footer text (`include_headers_footers=true`). It defaults to 25,000 characters, with a maximum of 60,000. A separate 2,000-item limit bounds structural overhead. `truncated` signals that a budget cut the requested content short. An explicit end alone does not set it.

When the next paragraph cannot fit, the server defers it intact to the next call. If the first matching paragraph alone exceeds `max_chars`, the server returns its prefix and sets `truncated_paragraph_index`. Read that index again with a larger budget, up to 60,000, to retrieve more of it. The cursor advances by paragraph. Table or header truncation alone never creates another paragraph page.

### Editing text

Example edit preview:

```json
{
  "file_path": "notes.docx",
  "operations": [
    {"op": "replace_text", "old_text": "Draft", "new_text": "Reviewed"},
    {"op": "insert_paragraph", "index": "end", "text": "Next steps", "style": "Heading 2"}
  ],
  "confirm": false
}
```

Paragraph operations use the original indices throughout a call. `insert_paragraph` inserts before an index or at `"end"`. Use `update_paragraph` and `delete_paragraph` for existing paragraphs. `update_table_cell` takes `table_index`, `row`, `col` and `text`. `add_table_row` takes `table_index` and one string per column in `cells`.

`replace_text` matches literal text within a paragraph, including across styled runs. The replacement inherits the first matching run's formatting. Matching defaults to case-sensitive, all occurrences and tables included. Set `case_sensitive=false`, `replace_all=false`, `include_tables=false` or `include_headers_footers=true` to adjust scope.

`read_docx` reports `section_count` and each paragraph's `protected_elements`. The list is empty for ordinary text. It can contain `sdt` for a content control such as a citation, `field` for a Word field and `equation` for Office Math. Body paragraphs inside block content controls have their own indices. `update_paragraph` rejects protected paragraphs. `replace_text` skips them and returns their original body indices in `skipped_protected_paragraphs` in preview and on save. Set `allow_overwrite_protected=true` on an individual text operation to override this protection. A full paragraph update can remove embedded structures. Use `format_paragraphs` for formatting alone.

### Sections and page numbers

This preview creates a cover, preliminary pages and a main chapter. The source needs at least six body paragraphs.

```json
{
  "file_path": "thesis.docx",
  "operations": [
    {"op": "insert_section_break", "index": 1},
    {"op": "insert_section_break", "index": 5, "break_type": "next_page"},
    {"op": "set_page_numbers", "section_index": 0, "number_format": "none"},
    {"op": "set_page_numbers", "section_index": 1, "number_format": "lower_roman", "start_at": 1},
    {
      "op": "set_page_numbers", "section_index": 2, "number_format": "decimal", "start_at": 1,
      "different_first_page": true, "first_page_position": "bottom_center",
      "position": "top_right", "font_name": "Times New Roman", "font_size_pt": 12
    }
  ]
}
```

- `insert_section_break` copies the active page size and margins before the original paragraph or at `"end"`. Choose `next_page` (default), `continuous`, `odd_page` or `even_page`.
- `set_page_numbers` uses the current zero-based `section_index` (default 0) or `"all"`. Choose `decimal` (default), `lower_roman` or `upper_roman`. Omit `start_at` to continue numbering or supply a positive integer to restart. Set `number_format` or `position` to `"none"` to remove page numbers.
- Combine `top_` or `bottom_` with `left`, `center` or `right` for the PAGE field. The default is `bottom_center`. With `different_first_page=true`, set `first_page_position` to a separate position or `"none"` to hide the first number. The default `unlink_from_previous=true` gives the section independent headers and footers. Optional `font_size_pt` accepts 6–24.

### Inline images

Use these operations with `edit_docx` to shrink existing pictures and add a captioned figure before the same original paragraph.

```json
[
  {"op": "format_images", "indices": "all", "max_width_cm": 14, "align": "center"},
  {"op": "insert_image", "index": 5, "image_path": "diagram.png", "width_cm": 12},
  {"op": "insert_caption", "index": 5, "label": "Gambar", "text": "Arsitektur Sistem"}
]
```

`insert_image` accepts an original paragraph index or `"end"` and a readable PNG, JPEG, BMP, GIF or TIFF in an allowed directory. It defaults to natural size, centered alignment and `keep_with_next=true`. Both image operations accept `align` (left, center or right), `keep_with_next` and proportional `width_cm` (1–18). For `format_images`, choose either a fixed width or a shrink-only `max_width_cm` in the same range. Supply original paragraph `indices` or use `"all"` (default) to include inline pictures already inserted in the batch and pictures in body tables.

### Automatic contents, captions and lists

`edit_docx` inserts native Word fields. Start with `read_docx(outline_only=true)` to locate the chapter headings and use a regular paragraph read to identify caption anchors. Each `index` refers to an original zero-based body paragraph. Use `"end"` to append. Blocks sharing an anchor appear in request order.

For example, this preview places the lists before paragraph 0, a figure caption before paragraph 5 and a table caption before paragraph 10. Replace those indices with the anchors in your document.

```json
{
  "file_path": "thesis.docx",
  "output_path": "thesis-with-lists.docx",
  "confirm": false,
  "operations": [
    {"op": "insert_toc", "index": 0, "min_level": 1, "max_level": 3, "page_break_after": true},
    {"op": "insert_lof_lot", "index": 0, "label": "Gambar", "title": "DAFTAR GAMBAR", "page_break_after": true},
    {"op": "insert_lof_lot", "index": 0, "label": "Tabel", "title": "DAFTAR TABEL", "page_break_after": true},
    {
      "op": "insert_caption", "index": 5, "label": "Gambar", "text": "Arsitektur Sistem",
      "font_name": "Times New Roman", "font_size_pt": 11, "align": "center"
    },
    {
      "op": "insert_caption", "index": 10, "label": "Tabel", "text": "Hasil Pengujian",
      "include_chapter_number": true, "chapter_heading_level": 1, "chapter_separator": ".",
      "keep_with_next": true
    }
  ]
}
```

- **`insert_toc`** selects `Heading 1` through `Heading 3` by default. Both levels must be 1–9 and `max_level` must be at least `min_level`. Set `use_outline_levels=false` to omit the outline-level switch. The default title is **DAFTAR ISI**.
- **`insert_caption`** adds a numbered `SEQ` field between `label` and the caption `text`. Each label has its own sequence. Labels accept up to 40 letters, digits, spaces or hyphens and must contain a letter or digit. The default `separator` is `". "`. Set `include_chapter_number=true` to prefix the chapter number with `STYLEREF` and restart the sequence at each numbered heading of `chapter_heading_level` (1–9, default 1). Use a numbered heading style at that level in Word. The default `chapter_separator` is `"."` and accepts one to three dots, hyphens or colons.
- **Caption appearance.** Captions use the `Caption` paragraph style when available, otherwise `Normal`. Override `style`, `align` (left, center or right, default center), `font_name`, `font_size_pt` (6–72), `bold`, `italic` or `color_hex` (six RGB digits with optional `#`). Set `keep_with_next=true` to keep a caption with the following table. To create both before the same paragraph, place `insert_caption` before `insert_table` in the batch.
- **`insert_lof_lot`** creates a list of figures or tables using a `TOC` field filtered by the caption's `label`. Use the same label for both operations. The list has no title by default. Plain text that looks like a caption does not create a list entry.

Both list operations support `title` (null or empty to omit), `title_align` (left, center, right or null to inherit), `title_style`, `page_break_after` (default false), and `placeholder_text`. The default title is centered and bold in `Normal`, keeping it out of the main contents. A custom title style must be an existing paragraph style. Set `hyperlinks=false` or `hide_in_web=false` to disable links or display page numbers in Web layout.

**Review and update.** Check `detected_headings_count` or `detected_captions_count` in each list's `changes` entry. The counts reflect the final batch, including captions inserted later. A zero count includes a warning. Repeat with `confirm=true` to save. The file requests field updates on open. In Microsoft Word, approve the update so Word calculates numbering and page references from the layout. If placeholders remain, select the document with **Ctrl+A**, press **F9** and choose **Update entire table** when prompted. Repeating a confirmed insertion adds another field block.

### Academic tables

Use `read_docx` to identify body tables and paragraph anchors. Paragraph indices stay tied to the original document. **Table and row indices follow the current document order after each operation.** Deleting row 1 moves the following row to index 1. Inserting a table before the first table makes the new table index 0. The server checks the projected layout of the entire batch before applying any edits in memory.

This preview inserts a table before paragraph 2 and then formats it. It assumes the document has no tables before that paragraph. Review `changes` and repeat with `confirm=true` to save.

```json
{
  "file_path": "thesis.docx",
  "operations": [
    {
      "op": "insert_table", "index": 2,
      "headers": ["Variable", "Mean", "SD"],
      "rows": [["Study hours", "4.2", "0.8"], ["Test score", "82", "6"]],
      "border_style": "three_line", "table_align": "center"
    },
    {
      "op": "format_table", "table_index": 0,
      "font_name": "Times New Roman", "font_size_pt": 11, "color_hex": "000000",
      "line_spacing": 1, "space_before_pt": 0, "space_after_pt": 0,
      "column_widths_cm": [7, 3, 3], "cell_padding_pt": 3,
      "header_row_count": 1, "header_bold": true, "header_shading_hex": "#E6E6E6",
      "repeat_header": true, "prevent_row_split": true,
      "header_align": "center", "body_align": "left", "vertical_align": "center"
    }
  ],
  "confirm": false
}
```

- `insert_table` accepts an original paragraph `index` or `"end"`, optional `headers` and at least one data row in `rows`. Every row and the headers must have the same 1–63 columns. The defaults are `border_style="grid"` and `table_align="center"`. Without headers the first row is data.
- `delete_table_row` takes a zero-based `table_index` and `row`. For example, `{"op":"delete_table_row","table_index":0,"row":1}` removes the second row. The last remaining row is protected.
- `format_table` takes a zero-based `table_index` or `"all"` for every top-level body table. The preview lists each target with its dimensions and requested properties. Omitted or null formatting options preserve existing values. For `"all"`, header counts and width lists must fit every target.

| Formatting options | Values and effects |
| --- | --- |
| `table_align`, `border_style` | Align the table `left`, `center` or `right`. Use `grid` for all borders, `none` to clear them, or `three_line` for the top edge, a rule below the last header row and the bottom edge. |
| `column_widths_cm` | One width per grid column, 0.5–25 cm. Disables autofit. A merged cell spans the sum of its column widths. |
| `header_row_count`, `repeat_header`, `prevent_row_split` | The first 0–5 rows form the header (default 1). Use 0 for a table without headers. Set the flags to `true` to repeat header rows across pages or keep each row together, and `false` to clear them. |
| `header_shading_hex`, `header_bold` | Set a six-digit RGB header fill and enable or disable bold on header runs. |
| `font_name`, `font_size_pt`, `color_hex` | Apply an explicit font, 6–72 pt and RGB text color to existing cell runs. Both hex fields accept an optional leading `#`. |
| `line_spacing`, `space_before_pt`, `space_after_pt` | Line multiplier 0.5–4 and paragraph spacing 0–72 pt on each side. |
| `header_align`, `body_align`, `vertical_align` | Paragraphs accept `left`, `center`, `right` or `justify`. Cells accept `top`, `center` or `bottom`. |
| `cell_padding_pt` | Set all four cell margins to 0–24 pt. |

### Academic formatting

`read_docx` returns paragraph style names in `available_styles`. Each paragraph's `align` reflects direct formatting first, then its style and base styles. It is `null` when no supported alignment is defined. The first section's `page_setup` includes `page_width_cm`, `page_height_cm`, `orientation` and all four `margin_*_cm` values. `paper_size` is `A4`, `Letter` or `null` for other dimensions.

This preview sets up an A4 thesis with 4 cm top and left margins and 3 cm bottom and right margins. It updates two paragraph styles and justifies body text:

```json
{
  "file_path": "thesis.docx",
  "operations": [
    {
      "op": "set_page_setup", "paper_size": "A4", "orientation": "portrait",
      "margin_top_cm": 4, "margin_left_cm": 4, "margin_bottom_cm": 3, "margin_right_cm": 3
    },
    {
      "op": "update_style", "style_name": "Normal", "font_name": "Times New Roman",
      "font_size_pt": 12, "line_spacing": 1.5, "first_line_indent_cm": 1.25, "space_after_pt": 0
    },
    {
      "op": "update_style", "style_name": "Heading 1", "font_name": "Times New Roman",
      "font_size_pt": 14, "bold": true, "align": "center", "color_hex": "#000000"
    },
    {"op": "format_paragraphs", "indices": "all", "style_filter": "Normal", "align": "justify"}
  ],
  "confirm": false
}
```

- `update_style` changes the named paragraph style wherever it is inherited. Direct formatting on individual runs still takes precedence. Use the exact `style_name` reported in `available_styles`.
- `format_paragraphs` accepts original zero-based body paragraph indices such as `[0, 3]` or `"all"`. It uses the same paragraphs as `read_docx`, including empty paragraphs. It checks the current `style_filter` before applying an optional new `style`. Font settings apply to every run while preserving text, hyperlinks and inline images.
- `set_page_setup` accepts a zero-based `section_index` or `"all"` (default). Set `paper_size` to `"A4"` or `"Letter"` and `orientation` to `"portrait"` or `"landscape"`. Changing orientation preserves the paper size and orders the dimensions accordingly. Set each margin independently from 0.5 to 10 cm. Supply `paper_size` if the section lacks explicit dimensions and you want to rotate it.

Both paragraph and style formatting accept these optional properties. Omitted or null values preserve the existing setting.

| Properties | Accepted values |
| --- | --- |
| `font_name`, `font_size_pt` | A font name and 6–72 pt. Explicit names replace theme references for all four Word font slots. |
| `bold`, `italic`, `underline` | `true` or `false` |
| `color_hex` | Six RGB hex digits, with an optional leading `#` |
| `align` | `left`, `center`, `right`, `justify` |
| `line_spacing` | 0.5–4 times the single-line height |
| `space_before_pt`, `space_after_pt` | 0–144 pt |
| `page_break_before`, `keep_with_next` | Use `true` or `false` on `format_paragraphs` and `update_style` to start a paragraph on a new page or keep it with the next paragraph. Omit either flag to preserve its current setting. |
| `first_line_indent_cm`, `left_indent_cm` | −5 to 10 cm for the first line, 0–10 cm for the left indent. A negative first-line value creates a hanging indent. |

Each formatting preview groups the selected properties and target count in one `changes` entry. Paragraph previews sample up to 20 matching indices. `changes_count` counts targeted paragraphs, style definitions and sections across operations. Review the preview and repeat with `confirm=true` to save.

### Creating a document

Example creation:

```json
{
  "file_path": "notes.docx",
  "title": "Meeting notes",
  "blocks": [
    {"type": "heading", "level": 1, "text": "Decisions"},
    {"type": "paragraph", "text": "Draft", "bold": true, "align": "center"},
    {"type": "bullet_list", "items": ["Review the proposal", "Assign owners"]},
    {"type": "table", "headers": ["Task", "Status"], "rows": [["Review", "Open"]]}
  ]
}
```

Headings support levels 1–4. Paragraphs support bold, italic and left, center, right or justified alignment. Other block types include `numbered_list` with `items`, `page_break`, and `image` with a local `path` and optional `width_inches` from 0.5 to 7.5. Supported images are PNG, JPEG, BMP, GIF and TIFF.

## PDF, images and ZIP files

- `render_pdf_page(file_path, pages="1,3-5", output_dir=...)` uses PDFium to write or replace `<stem>_page_<N>.png` in a writable directory. The default is the source folder. It returns paths, pixel dimensions and byte counts. DPI defaults to 150 and is clamped to 72–300. The default page limit is 10 and the maximum is 20.
- `inspect_image` reports dimensions, format, mode, alpha and EXIF presence. `optimize_image` crops with `crop_box=[left, top, right, bottom]`, scales down proportionally with `max_width` or `max_height`, and saves the first frame as PNG, JPEG or WebP with EXIF removed. Quality ranges from 1 to 95 for JPEG and WebP. The default destination uses the suffix `_optimized`. Set `overwrite=true` to replace existing output.
- `archive_zip(source_paths, output_zip_path)` accepts up to 2,000 files and 250 MiB of input. Directory scans skip links, Git metadata and sensitive files. `extract_zip(zip_path, dest_dir)` previews entries and conflicts. Repeat with `confirm=true` to extract. Extraction checks paths, special files, compression ratios, a 1,000-entry limit and a 200 MiB total. Both ZIP tools require `overwrite=true` to replace files.

## Public web access

`fetch_url` and `download_file` use HTTP(S) GET with a 60-second maximum timeout. Each request and up to five redirects must resolve entirely to public unicast addresses. The client connects to a validated IP and uses the hostname for TLS verification. Requests use a fixed set of headers without local cookies or credentials.

`fetch_url(url)` reads up to 5 MiB, extracts visible HTML text by default and returns up to 20,000 characters (maximum 50,000). Use `extract_text=false` for raw HTML. Binary responses return metadata. Treat remote content as untrusted data.

`download_file(url, dest_path)` checks DNS and the writable destination during preview. Repeat with `confirm=true` to stream to a temporary file and publish the completed download atomically. The result includes the final URL, byte count and SHA-256 digest. The default limit is 20 MiB (maximum 50 MiB). Existing files require `overwrite=true`.

## Git and system tools

`git_status`, `git_diff`, `git_log`, and `git_restore` accept only a Git root or subdirectory inside `ALLOWED_DIRS`. Git runs with a reduced environment, system/global configuration disabled, hooks redirected to the platform null device, fsmonitor disabled, and pager fixed to `cat`. Diff output disables external diff drivers and textconv. Sensitive paths are omitted or rejected. `git_restore` is a dry run unless `confirm=true`, and write operations are denied for read-only roots.

Filesystem write/edit/delete tools reject direct targets inside `.git`; deleting a directory that contains Git metadata is also denied. `system_resources` reports system-wide RAM, swap, Windows committed memory when available, and free space for drives containing allowed roots. It does not expose process lists or server environment values. `inspect_pdf` uses the project's PDF text extractor only; it reports pages likely to be scans without loading YomiToku or starting the OCR worker.

## Compile LaTeX documents

By default, `compile_latex` writes `<job>.synctex.gz` alongside the PDF so you can Ctrl+click in a compatible PDF viewer to jump to the source. Set `synctex=False` to disable generation. Cleanup with `clean_aux=True` preserves both `.synctex.gz` and `.synctex` files. Results include `synctex_path` and `synctex_exists` for the compressed file.

`compile_latex` compiles a `.tex` file into a PDF only when the source and output directories are inside `ALLOWED_DIRS`, writable, and free of blacklisted sensitive filenames. It accepts an allowlisted engine, `runs="auto"` or one to three passes, an optional output directory, auxiliary-file cleanup, and a timeout. Automatic engine selection checks the first lines for `% !TeX program = ...`, then uses `LATEX_DEFAULT_ENGINE`. Automatic passes repeat only when the log requests a rerun. Results include the PDF status and size plus bounded error and warning summaries; the full log is never returned.

Install [MiKTeX](https://miktex.org/download) or [TeX Live](https://www.tug.org/texlive/) on the server computer and ensure the selected engine is on `PATH`, or set `LATEX_BIN_DIR`. The server does not require LaTeX at startup: if an engine is missing or its required safety flags are unavailable, the tool reports an `unavailable` result. Concurrent compilations are limited to one. Changing `.env` settings or application code requires restarting the MCP server.

Compilation always disables shell escape (`--disable-write18` for MiKTeX or `-no-shell-escape` for TeX Live), uses non-interactive/error-stop options, and disables the LuaLaTeX socket library when supported. This prevents `\write18` system commands, but it does not sandbox TeX file access. In particular, LuaLaTeX's `io.open` remains available because `--safer` breaks common `luaotfload`/`fontspec` workflows. Compile only trusted documents in allowed directories. Packages such as `minted` that require shell escape are not supported.

## Check LaTeX and run bibliography tools

`check_latex` runs `chktex` as a read-only check on a `.tex` file inside `ALLOWED_DIRS` (including roots listed in `READ_ONLY_DIRS`). It uses fixed safe flags (`-q`, `-v0`, `-I0` when supported, structured `-f` formatting, and optional `-n` warning numbers from `CHKTEX_IGNORE_WARNINGS`), refuses symbolic links, never accepts arbitrary CLI flags, and returns bounded structured `issues`, `issues_count`, `chktex_version`, and a Windows note when the installed `chktex` build may mishandle long lines. If `chktex` is not available in `LATEX_BIN_DIR` or `PATH`, it returns `status="unavailable"` with installation guidance.

`run_bib` runs `biber` or `bibtex` for a `.tex`, `.aux`, or `.bcf` file inside writable `ALLOWED_DIRS`. With `tool="auto"`, it selects `biber` when `<job>.bcf` exists and falls back to `bibtex` when `<job>.aux` exists; if neither auxiliary file exists yet, it returns an error indicating that `compile_latex` should be run first. Before executing, it checks `--help` on the installed binary and applies only allowlisted flags (`--onlylog` and optional `--validate-datamodel` for `biber`; `-disable-installer` / `--disable-installer` for `bibtex` when supported) without enabling external execution features. Timeouts are capped at `110` seconds and terminate the process tree on Windows. Output is summarized from the `.blg` file into bounded `errors` (max 30), `warnings` (max 30), `missing_citations`, counts, and `log_path` rather than returning the full `.blg` contents.

## Async jobs and local audio transcription

`compile_latex` and `run_node_cmd` default to `async_mode=false`. With `async_mode=true`, they validate inputs and return `job_id`, `job_type` and `status` when queued. Node commands always preview until `confirm=true`. LaTeX accepts an explicit `timeout_seconds` of up to 300 seconds in background mode and 110 seconds synchronously. Use `job_status(job_id)` to poll, `job_result(job_id)` to read the structured command output in `result`, and `job_cancel(job_id)` to cancel.

Heavy operations can run asynchronously through the internal job manager stored under `.jobs/`, outside `ALLOWED_DIRS` and `READ_ONLY_DIRS` (ignored by Git). Concurrency is capped by `JOB_MAX_CONCURRENT` (default `1`), finished jobs are pruned after `JOB_TTL_HOURS` (default `24`), and `job_cancel` terminates the tracked worker process tree on Windows. Poll progress with `job_status(job_id)` and retrieve large outputs in chunks with `job_result(job_id, offset=0, limit=15000)`.

`transcribe_audio` transcribes allowed audio files (`.mp3`, `.wav`, `.m4a`, `.flac`, `.ogg`) inside `ALLOWED_DIRS` using `faster-whisper` in an isolated subprocess communicating over stdin/stdout (no extra network ports). Results are cached under `.transcribe_cache/` (outside configured roots and ignored by Git) keyed by the file's SHA-256 hash plus `model`, `language`, `vad_filter`, and `compute_type`. On a cache miss, it queues an async job and returns `job_id` immediately to avoid long HTTP/tunnel timeouts. The worker loads the model lazily, streams segment progress into job status, reports clear profile details on out-of-memory errors, and terminates after the job completes, fails, is cancelled, or stays idle past `WHISPER_WORKER_IDLE_SECONDS`, returning CTranslate2 memory to the OS.

- **License**: `faster-whisper` is licensed under the **MIT License**.
- **Audio decoding**: `faster-whisper` decodes audio via PyAV, so a separate FFmpeg installation on Windows is not required.
- **First run**: model weights are downloaded automatically the first time a model is used.
- **GPU libraries**: cuBLAS for CUDA 12 and cuDNN 9 are required only when running with `WHISPER_DEVICE=cuda` (or `auto` on a CUDA-capable GPU).
- **Restart notice**: restart the MCP server after modifying `.env` or application code so updated `JOB_*` and `WHISPER_*` settings take effect.

| Profile | Typical target | Notes |
| --- | --- | --- |
| `small` (`int8` CPU) | CPU hosts with limited RAM | Default; lower memory footprint and faster startup on CPU |
| `large-v3-turbo` (`int8_float16` / `float16` CUDA) | CUDA GPU hosts | Higher accuracy and speed on GPU; substantially heavier on CPU/RAM |

YomiToku supports Python 3.10–3.13 and is licensed under **CC BY-NC-SA 4.0**. Its free license is for non-commercial and academic use; commercial use requires a separate license. Review the [YomiToku license and commercial-use guidance](https://github.com/KotaroKinoshita/yomitoku) before enabling OCR for your use case.

Choose the PyTorch build before installing your profile. The commands below show Full. Substitute the requirements file from [Installation profiles](#installation-profiles) for a smaller install. The default PyPI package source may install a CUDA-enabled PyTorch build. For CPU-only inference, install the CPU wheels into the project environment first:

```powershell
.venv\Scripts\python.exe -m pip install torch torchvision --index-url https://download.pytorch.org/whl/cpu
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

For CUDA inference, use the [official PyTorch installation selector](https://pytorch.org/get-started/locally/) to choose a build compatible with the installed NVIDIA driver, install that build into `.venv` first, and then install the project requirements:

```powershell
$env:PYTORCH_INDEX_URL = Read-Host "PyTorch wheel index URL from the official selector"
.venv\Scripts\python.exe -m pip install torch torchvision --index-url $env:PYTORCH_INDEX_URL
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

The requirements include `yomitoku`, `pypdfium2`, `numpy`, and `psutil`; the PDF renderer processes only requested pages, and `psutil` enables OCR-worker RSS recycling and system resource reporting. `read_pdf` accepts `use_ocr="auto"|"always"|"never"`, optional `ignore_ruby`, `dpi` (72–300), and `lite` overrides. In `auto` mode OCR runs only when a page's extracted text is below `OCR_MIN_TEXT_CHARS`. Each call processes no more than `OCR_MAX_PAGES_PER_CALL` OCR pages and reports `truncated` and `next_start_page` when more remain. OCR results are cached under the application cache directory, outside configured allowed roots.

## Run locally

To test the server directly:

```powershell
uv run --no-sync python server.py
```

By default, the server listens on `127.0.0.1:8000`. The MCP endpoint is `http://127.0.0.1:8000` followed by the value of `MCP_PATH` in `.env`. Add this URL to your MCP client as an HTTP/Streamable HTTP server.

To start the web UI in a separate terminal:

```powershell
uv run --no-sync python ui.py
```

The UI is available at `http://127.0.0.1:8001` by default. Keep it local; do not expose its port to the internet.

## MCP tools

| Tool | Purpose |
| --- | --- |
| `list_allowed_dirs` | Lists allowed root directories and their access modes |
| `list_directory` | Lists non-sensitive files and subdirectories |
| `read_file` | Reads text, optionally selecting a line range and adding line numbers |
| `write_file` | Creates or overwrites a UTF-8 text file |
| `edit_file` | Replaces text in a file |
| `read_docx` | Maps headings, pages through indexed paragraphs and reads selected Word tables |
| `edit_docx` | Previews or confirms Word edits, including automatic contents, captions and lists of figures or tables |
| `create_docx` | Creates a Word document from ordered text, list, table and image blocks |
| `search_replace_batch` | Previews or applies bounded replacements across UTF-8 files |
| `fetch_url` | Retrieves text or metadata from a public HTTP(S) URL |
| `download_file` | Previews or confirms an atomic download and returns SHA-256 |
| `archive_zip` | Creates a ZIP from allowed sources |
| `extract_zip` | Previews entries and conflicts before extraction |
| `render_pdf_page` | Renders selected pages as PNG files |
| `inspect_image` | Reports image dimensions and metadata presence |
| `optimize_image` | Crops, resizes and converts an image |
| `run_node_cmd` | Previews or runs restricted Node commands synchronously or in a job |
| `search_files` | Searches file names or contents |
| `get_tree` | Displays a directory tree with depth and entry limits |
| `get_file_info` | Returns a file's type, size, modification time, and line count |
| `read_pdf` | Extracts text from a page range and optionally OCRs scanned pages |
| `inspect_pdf` | Summarizes extracted text coverage per PDF page without OCR |
| `clear_ocr_cache` | Previews or deletes expired or all entries inside `.ocr_cache/` |
| `create_directory` | Creates a directory and missing parent directories |
| `move_file` | Moves a file between allowed directories |
| `copy_file` | Copies a file between allowed directories |
| `compile_latex` | Compiles a trusted `.tex` file with shell escape disabled |
| `check_latex` | Lints a `.tex` file with `chktex` using fixed safe flags |
| `run_bib` | Runs `biber` or `bibtex` and returns bounded `.blg` diagnostics |
| `hash_file` | Calculates a file's SHA-256 hash |
| `trash_file` | Moves a file or directory to the Windows Recycle Bin |
| `git_status` | Returns bounded staged, unstaged, and untracked changes |
| `git_diff` | Returns a bounded diff with external diff and textconv disabled |
| `git_log` | Returns recent commit metadata and optional change totals |
| `git_restore` | Previews or confirms restoring selected repository paths |
| `system_resources` | Reports memory, swap, allowed-drive space, and OCR worker status |
| `job_status` | Returns async job status, timestamps, progress, and error summary |
| `git_commit` | Previews or confirms a local commit of selected changes |
| `job_result` | Returns structured command output or paginated transcription text |
| `job_cancel` | Cancels a queued or running async job and stops its worker tree |
| `transcribe_audio` | Queues local audio transcription with `faster-whisper` and caching |

## Cloudflare Named Tunnel and PM2

The tunnel makes the server reachable from outside the computer. MCP tools can read and modify files in `ALLOWED_DIRS`, so **never publish the endpoint without authentication**. `host_origin_protection` and `MCP_ALLOWED_HOSTS` restrict hosts and origins, but they do not authenticate users. Protect the tunnel hostname with Cloudflare Access and restrict which users can connect. Never expose the web UI.

1. Install `cloudflared`, create a Named Tunnel, and configure its hostname to forward requests to `http://127.0.0.1:8000`.
2. Create and test the Cloudflare Access application described below before enabling remote access.
3. Add the public hostname and any required local hosts to `MCP_ALLOWED_HOSTS` in `.env`.
4. Ensure Node.js/npm and PM2 are installed.
5. Copy the example configuration and update the project path, Python executable path in `.venv`, and tunnel name:

   ```powershell
   Copy-Item ecosystem.config.example.js ecosystem.config.js
   ```

6. Start the server and tunnel with PM2:

   ```powershell
   pm2 start ecosystem.config.js
   pm2 status
   pm2 save
   ```

The deployment uses PM2 to keep the server and tunnel running. `ecosystem.config.js` contains machine-specific settings and is ignored by Git. Keep the MCP service bound to localhost behind the tunnel, and do not add the management UI port to the tunnel ingress.

PM2 can also restart the MCP process if its total memory exceeds a limit. This is a separate safeguard from the OCR worker's own recycling:

```javascript
{
  name: "mcp-server",
  max_memory_restart: "2G"
}
```

Set `max_memory_restart` on the server app in the PM2 ecosystem configuration and choose a limit suitable for the host. A PM2 restart interrupts active requests; normal OCR memory recovery should be handled by the worker first.

### Choose an ingress authentication method

For Gemini Web at `https://gemini.google.com/customize/connectors`, use a Cloudflare Access **Self-Hosted** application with **Managed OAuth (beta)** and **Dynamic Client Registration (DCR)** enabled. Gemini Web's custom connector runs from Google's cloud and generally cannot send custom HTTP headers such as Service Token headers or join a private network such as Tailscale or WireGuard.

For non-browser MCP clients, such as a CLI, VS Code, or a local agent, Service Tokens or a private network can be alternatives when that client supports custom HTTP headers or private network connectivity:

- A Cloudflare Access Service Token uses the `CF-Access-Client-Id` and `CF-Access-Client-Secret` headers. Store these credentials only in the client's protected secret store; do not put them in the repository or a shared configuration file.
- Tailscale or WireGuard can provide private network access for clients that can join the same private network. Keep the MCP service inaccessible from the public network except through the intended authenticated route.

These controls have different roles:

- `cert.pem` is an administrative credential for the `cloudflared` CLI to manage tunnels in an account. It is not MCP client authentication.
- A tunnel credentials `.json` file or tunnel token runs one specific tunnel. It does not authenticate MCP users.
- HTTPS/TLS encrypts traffic in transit; it does not decide which users may access the MCP endpoint.
- Cloudflare Access restricts who is allowed to reach the MCP endpoint.

### Isolate multiple devices

When running a server on more than one machine, isolate access and revocation per machine: use one tunnel, one subdomain, one `MCP_PATH`, and one Cloudflare Access application per device. Do not copy `cert.pem` to a secondary machine. Use a remotely-managed tunnel on that machine and run it using only that tunnel's token.

### Create a Cloudflare Access application with Managed OAuth

Install the Cloudflare CLI and authenticate:

```shell
npm install --global cf
cf auth login
```

Create a Self-Hosted Access application with a policy limited to the intended owner. The following JSON enables Managed OAuth and DCR for the Google redirect URI patterns used by Gemini:

```json
{
  "name": "<app-name>",
  "domain": "<subdomain>.<domain>",
  "type": "self_hosted",
  "session_duration": "24h",
  "oauth_configuration": {
    "enabled": true,
    "dynamic_client_registration": {
      "enabled": true,
      "allow_any_on_localhost": false,
      "allow_any_on_loopback": false,
      "allowed_uris": [
        "https://oauth-redirect.googleusercontent.com/r/*",
        "https://oauth-redirect-sandbox.googleusercontent.com/r/*",
        "https://oauth-redirect-test.googleusercontent.com/r/*",
        "https://oauth-redirect.googleusercontent.com/a/*",
        "https://oauth-redirect-sandbox.googleusercontent.com/a/*",
        "https://oauth-redirect-test.googleusercontent.com/a/*"
      ]
    }
  },
  "policies": [
    {
      "name": "Allow Owner Only",
      "decision": "allow",
      "precedence": 1,
      "include": [
        {
          "email": {
            "email": "<owner-email>"
          }
        }
      ]
    }
  ]
}
```

Test the payload using the CLI's `--dry-run` option before creating or updating the application. The `applications create` and `applications update` commands take JSON inline with `--body`; they do not accept `--body @file`. If you save a payload as a temporary JSON file, remove it after use and ensure it is not committed. Before using `applications update`, retrieve the current application with `applications get <app-id>`: update replaces the full application object, so retain every setting that should remain configured. The `cf tunnels list` command no longer uses a `--tun-types` flag.

Example CLI command shapes:

```shell
cf applications create --dry-run --body '<inline-json-payload>'
cf applications create --body '<inline-json-payload>'
cf applications get "<app-id>"
cf applications update "<app-id>" --body '<complete-inline-json-payload>'
```

#### Verify the OAuth endpoints

Before adding the connector, verify the resource and authorization-server metadata. A request to `https://<subdomain>.<domain>/<MCP_PATH>` without a token should return HTTP `401 Unauthorized`, not a `302` redirect, and include a `Www-Authenticate` header with `Bearer realm="OAuth"` and a `resource_metadata` URL. When `MCP_PATH` is `/mcp`, this is the `/mcp` endpoint.

```shell
curl -i "https://<subdomain>.<domain>/mcp"
curl -i "https://<subdomain>.<domain>/.well-known/cloudflare-access-protected-resource/<path>"
curl -i "https://<team-name>.cloudflareaccess.com/.well-known/oauth-authorization-server"
```

The protected-resource metadata endpoint should return HTTP `200 OK` with OAuth resource metadata. The authorization-server metadata endpoint should return OAuth server metadata, including authorization, token, and registration endpoints. Use the actual MCP path in place of `<path>` when querying the protected-resource metadata URL.

### Connect Gemini Web

1. Open `https://gemini.google.com/customize/connectors` in a browser and select `+ Custom`.
2. Enter the complete MCP URL: `https://<subdomain>.<domain>/<MCP_PATH>`.
3. Leave Client ID and Client secret blank in Additional settings to use Dynamic Client Registration.
4. Complete Google's account-linking screen, then complete Cloudflare Access One-time PIN verification using `<owner-email>`.

Cloudflare may show a neutral message for an email address not included in the Access policy; no code is sent and access remains denied. If Access is enabled after a connector was first added without authentication, reconnecting the old entry may fail. Delete the old connector and add it again using `+ Custom`.

### CLI and Windows PowerShell notes

In `cf` v1.2.0, `applications create` and `applications update` accept `--body` as inline JSON, not `--body @file`. In Git Bash, a JSON file can be passed as `--body "$(cat app.json)"`. In Windows PowerShell 5.1, passing a JSON string containing spaces through the `cf.cmd` shim may strip quotes or split the argument. As an alternative, invoke the package's Node.js entry point directly with `child_process.spawnSync`, passing arguments as an array, and ensure the JSON file is UTF-8 without a BOM. Always run a dry-run first and inspect the resulting application configuration.

### Optional Hardening

Cloudflare Access is the primary user access control. As an additional layer, configure `cloudflared` to validate the Access JWT in `Cf-Access-Jwt-Assertion` before forwarding to the origin, or implement JWT validation in the application. For `cloudflared`, add an `originRequest.access` block under the specific hostname ingress rule in `config.yml`:

```yaml
ingress:
  - hostname: <subdomain>.<domain>
    service: http://127.0.0.1:8000
    originRequest:
      access:
        required: true
        teamName: <team-name>
        audTag:
          - <app-id>
  - service: http_status:404
```

## Security and local files

- Grant access only to directories the server needs using `ALLOWED_DIRS`. Use `READ_ONLY_DIRS` for roots that should not be modified; all their descendants are read-only. The `trash_file` tool moves items to the Windows Recycle Bin instead of permanently deleting them.
- Sensitive files, including `.env`, private keys, and credential/token-like files, are blocked from file operations. Keep `.env` and other secrets outside allowed directories where practical.
- There is no shell or command-execution tool. Keep the management UI bound to localhost and never expose its port through the tunnel.
- Use a random `MCP_PATH` as an additional hard-to-guess routing layer, not as a replacement for Cloudflare Access authentication.
- `.env` and `ecosystem.config.js` may contain private configuration. Do not commit or share them.
- `.env.example` and `ecosystem.config.example.js` contain placeholders; copy and customize them on your own machine.
- Run the server under a Windows account with only the permissions it needs.
