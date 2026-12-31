"""Read-only document extraction. Locators refer to original pages/cells/lines.

Sparse PDF detection is a heuristic, not OCR. No native text is discarded.
Office formulas are never evaluated; cached values retain their formula context.
"""
from __future__ import annotations

import csv
import io
from pathlib import Path
import shutil
import subprocess
import tempfile
from zipfile import ZipFile


CHUNK_SIZE = 2200
TEXT_EXTENSIONS = {".txt", ".md", ".markdown", ".rst", ".log", ".srt", ".vtt", ".xml", ".json"}
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".gif", ".webp"}


def _append(chunks, locator, text):
    """Split large units without dropping characters or misassigning locators."""
    if not text or not text.strip():
        return
    start, part = 0, 1
    while start < len(text):
        end = min(start + CHUNK_SIZE, len(text))
        if end < len(text):
            split = text.rfind("\n", start + CHUNK_SIZE // 2, end)
            if split != -1:
                end = split + 1
        label = locator if start == 0 and end == len(text) else f"{locator}, part {part}"
        chunks.append({"locator": label, "text": text[start:end]})
        start, part = end, part + 1


def _lines(chunks, text, prefix=""):
    buffer, first, last = [], 1, 0
    for number, line in enumerate(text.splitlines(keepends=True), 1):
        if buffer and sum(map(len, buffer)) + len(line) > CHUNK_SIZE:
            _append(chunks, f"{prefix}line {first}-{last}", "".join(buffer))
            buffer = []
        if not buffer:
            first = number
        buffer.append(line)
        last = number
    if buffer:
        _append(chunks, f"{prefix}line {first}-{last}", "".join(buffer))


def _decode(path):
    data = path.read_bytes()
    encodings = ["utf-8-sig", "gb18030", "cp1252"]
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        encodings.insert(0, "utf-16")
    for encoding in encodings:
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            pass
    raise UnicodeError("Cannot decode document as UTF-8, UTF-16, GB18030 or Windows-1252")


def _pdf(path, chunks, warnings):
    import pymupdf
    sparse = []
    with pymupdf.open(path) as document:
        if document.needs_pass:
            raise ValueError("Encrypted PDF requires a password")
        for number, page in enumerate(document, 1):
            try:
                text = page.get_text("text", sort=True)
                _append(chunks, f"page {number}", text)
                if sum(character.isalnum() for character in text) < 40:
                    sparse.append(str(number))
            except Exception as exc:
                warnings.append(f"page {number} extraction failed: {exc}")
        if sparse:
            warnings.append("OCR review needed on sparse/empty page(s): " + ", ".join(sparse))
    return "partial" if warnings and chunks else "ocr_needed" if warnings else "parsed"


def _docx_body_recovery(path, chunks, warnings, cause):
    """Recover validated Word body XML when a referenced ZIP part is absent."""
    from lxml import etree
    namespace = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
    with ZipFile(path) as archive:
        document = etree.fromstring(archive.read("word/document.xml"), parser)
    body = document.find(namespace + "body")
    if document.tag != namespace + "document" or body is None:
        raise ValueError("DOCX recovery requires a recognized Word document body")
    warnings.append(f"Incomplete DOCX package: {type(cause).__name__}: {cause}; recovered word/document.xml body only; other package content may be unavailable")
    table_number = [0]

    def walk(element, prefix):
        paragraph_number = 0
        for child in element:
            if child.tag == namespace + "p":
                paragraph_number += 1
                text = "".join(node.text or "" if node.tag == namespace + "t" else "\t" if node.tag == namespace + "tab" else "\n" if node.tag in (namespace + "br", namespace + "cr") else "" for node in child.iter())
                _append(chunks, f"{prefix}paragraph {paragraph_number}", text)
            elif child.tag == namespace + "tbl":
                table_number[0] += 1
                number = table_number[0]
                for row_number, row in enumerate(child.findall(namespace + "tr"), 1):
                    column = 1
                    for cell in row.findall(namespace + "tc"):
                        walk(cell, f"{prefix}table {number} R{row_number}C{column}, ")
                        span = cell.find(namespace + "tcPr/" + namespace + "gridSpan")
                        column += int(span.get(namespace + "val", "1")) if span is not None else 1
            else:
                walk(child, prefix)
    walk(body, "word/document.xml body, ")
    return "partial"


def _docx(path, chunks, warnings):
    from docx import Document
    from docx.table import Table
    from docx.text.paragraph import Paragraph
    try:
        document = Document(path)
    except KeyError as exc:
        return _docx_body_recovery(path, chunks, warnings, exc)

    def walk(container, prefix="", table_counter=None):
        table_counter = table_counter if table_counter is not None else [0]
        paragraph_number = 0
        for block in container.iter_inner_content():
            if isinstance(block, Paragraph):
                paragraph_number += 1
                _append(chunks, f"{prefix}paragraph {paragraph_number}", block.text)
            elif isinstance(block, Table):
                table_counter[0] += 1
                table_number = table_counter[0]
                seen = set()
                for row_number, row in enumerate(block.rows, 1):
                    for column, cell in enumerate(row.cells, 1):
                        if cell._tc in seen:
                            continue
                        seen.add(cell._tc)
                        walk(cell, f"{prefix}table {table_number} R{row_number}C{column}, ", table_counter)
    walk(document)
    for number, section in enumerate(document.sections, 1):
        for kind in ("header", "first_page_header", "even_page_header", "footer", "first_page_footer", "even_page_footer"):
            part = getattr(section, kind)
            if not part.is_linked_to_previous:
                walk(part, f"section {number} {kind}, ")
    return "parsed"


def _pptx(path, chunks, warnings):
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE
    def shapes(items, prefix):
        for number, shape in enumerate(items, 1):
            locator = f"{prefix}, shape {number}"
            if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
                shapes(shape.shapes, locator)
            if shape.has_text_frame:
                _append(chunks, locator, shape.text_frame.text)
            if shape.has_table:
                for row_number, row in enumerate(shape.table.rows, 1):
                    for column, cell in enumerate(row.cells, 1):
                        _append(chunks, f"{locator}, table R{row_number}C{column}", cell.text)
    for number, slide in enumerate(Presentation(path).slides, 1):
        shapes(slide.shapes, f"slide {number}")
        if slide.has_notes_slide:
            frame = slide.notes_slide.notes_text_frame
            if frame is not None:
                _append(chunks, f"slide {number}, notes", frame.text)
    return "parsed"


def _xlsx(path, chunks, warnings):
    from openpyxl import load_workbook
    with path.open("rb") as values_file, path.open("rb") as formulas_file:
        values = load_workbook(values_file, read_only=True, data_only=True)
        formulas = load_workbook(formulas_file, read_only=True, data_only=False)
        missing_cache = 0
        try:
            for sheet in formulas:
                cached_sheet = values[sheet.title]
                # Some exporters write incorrect dimensions; stream the actual XML.
                sheet.reset_dimensions()
                cached_sheet.reset_dimensions()
                for formula_row, cached_row in zip(sheet.iter_rows(), cached_sheet.iter_rows()):
                    for cell, cached in zip(formula_row, cached_row):
                        if cell.value is None:
                            continue
                        text = str(cell.value)
                        if cell.data_type == "f":
                            if cached.value is None:
                                missing_cache += 1
                                text += " [formula; cached value unavailable; not evaluated]"
                            else:
                                text = f"{cached.value} [cached formula value; formula: {cell.value}; not recalculated]"
                        _append(chunks, f"sheet {sheet.title}, cell {cell.coordinate}", text)
        finally:
            values.close()
            formulas.close()
        if missing_cache:
            warnings.append(f"{missing_cache} formula cell(s) have no cached value; formulas preserved, not evaluated")
    return "partial" if warnings else "parsed"


def _xls(path, chunks, warnings):
    import xlrd
    from openpyxl.utils.cell import get_column_letter
    workbook = xlrd.open_workbook(str(path), on_demand=True, logfile=io.StringIO())
    try:
        for sheet in workbook.sheets():
            for row in range(sheet.nrows):
                for column in range(sheet.ncols):
                    cell = sheet.cell(row, column)
                    if cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
                        continue
                    value = cell.value
                    if cell.ctype == xlrd.XL_CELL_DATE:
                        value = xlrd.xldate_as_datetime(value, workbook.datemode).isoformat()
                    _append(chunks, f"sheet {sheet.name}, cell {get_column_letter(column + 1)}{row + 1} (stored value)", str(value))
    finally:
        workbook.release_resources()
    return "parsed"


def _legacy(path, chunks, warnings):
    converter = shutil.which("soffice") or shutil.which("libreoffice")
    if not converter:
        for location in (r"C:\Program Files\LibreOffice\program\soffice.exe", r"C:\Program Files (x86)\LibreOffice\program\soffice.exe"):
            if Path(location).is_file():
                converter = location
                break
    if not converter:
        warnings.append("Legacy DOC/PPT needs LibreOffice; no local converter found")
        return "unsupported"
    target = "docx" if path.suffix.lower() == ".doc" else "pptx"
    with tempfile.TemporaryDirectory(prefix="sales5-convert-") as directory:
        temporary = Path(directory)
        subprocess.run([converter, f"-env:UserInstallation={(temporary / 'profile').as_uri()}", "--headless", "--convert-to", target, "--outdir", directory, str(path.resolve())], check=True, capture_output=True, timeout=120)
        converted = temporary / (path.stem + "." + target)
        if not converted.is_file():
            raise RuntimeError("Local converter did not produce the requested Office document")
        parser = _docx if target == "docx" else _pptx
        parser(converted, chunks, warnings)
    for chunk in chunks:
        chunk["locator"] = "converted document, " + chunk["locator"]
    warnings.append("Legacy Office conversion: locators refer to converted document; original layout may differ")
    return "partial"


def extract_document(path: Path) -> dict:
    """Extract native evidence without modifying originals or hiding parser errors."""
    path = Path(path)
    chunks, warnings = [], []
    suffix = path.suffix.lower()
    parser = "none"
    status = "parsed"
    try:
        if not path.is_file():
            raise FileNotFoundError(f"Document not found or not a regular file: {path}")
        handlers = {".pdf": (_pdf, "pymupdf"), ".docx": (_docx, "python-docx"), ".pptx": (_pptx, "python-pptx"), ".xlsx": (_xlsx, "openpyxl"), ".xlsm": (_xlsx, "openpyxl"), ".xls": (_xls, "xlrd"), ".doc": (_legacy, "libreoffice"), ".ppt": (_legacy, "libreoffice")}
        if suffix in handlers:
            handler, parser = handlers[suffix]
            status = handler(path, chunks, warnings)
        elif suffix in TEXT_EXTENSIONS:
            parser = "text"
            _lines(chunks, _decode(path))
        elif suffix in {".csv", ".tsv"}:
            parser = "csv"
            content = _decode(path)
            try:
                dialect = csv.Sniffer().sniff(content[:8192], delimiters=",;\t|")
            except csv.Error:
                dialect = csv.excel_tab if suffix == ".tsv" else csv.excel
            for row_number, row in enumerate(csv.reader(io.StringIO(content, newline=""), dialect), 1):
                for column, value in enumerate(row, 1):
                    _append(chunks, f"record R{row_number}C{column}", value)
        elif suffix in {".html", ".htm"}:
            from bs4 import BeautifulSoup
            parser = "beautifulsoup4"
            document = BeautifulSoup(path.read_bytes(), "html.parser")
            for hidden in document(["script", "style"]):
                hidden.decompose()
            _lines(chunks, document.get_text("\n"), "HTML extracted text ")
        elif suffix == ".rtf":
            from striprtf.striprtf import rtf_to_text
            parser = "striprtf"
            content = _decode(path)
            try:
                text = rtf_to_text(content)
            except UnicodeDecodeError as exc:
                text = rtf_to_text(content, errors="replace")
                status = "partial"
                warnings.append(f"RTF declared encoding failed ({exc}); recovered with replacement characters; verify affected text against original document")
            _lines(chunks, text, "RTF extracted text ")
        elif suffix in IMAGE_EXTENSIONS:
            status = "ocr_needed"
            warnings.append("Image requires OCR; native text extraction not available")
        else:
            status = "unsupported"
            warnings.append(f"Unsupported document format: {suffix or '(no extension)'}")
        if status == "parsed" and not chunks:
            status = "partial"
            warnings.append("Document contains no extractable text")
    except Exception as exc:
        status = "partial" if chunks else "failed"
        warnings.append(f"{type(exc).__name__}: {exc}")
    return {"status": status, "chunks": chunks, "error": "; ".join(warnings) or None, "parser": parser}
