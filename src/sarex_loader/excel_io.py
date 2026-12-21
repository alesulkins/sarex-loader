"""Bounded OOXML preflight and read-only workbook access; never execute external content."""

import io
import posixpath
import re
import warnings
from pathlib import PurePosixPath
from xml.etree import ElementTree as ET
from xml.parsers import expat
from zipfile import BadZipFile, ZipFile

from openpyxl import load_workbook
from openpyxl.utils.cell import coordinate_to_tuple

from sarex_loader.safety import ValidationError

NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
MAX_EXPANDED = 64 * 1024**2
MAX_MEMBER = 32 * 1024**2
MAX_MEMBERS = 256
MAX_ROWS = 50000
MAX_COLS = 64
MAX_GRID = 1000000
PREVIEW_FILE_BYTES = 64 * 1024**2
PREVIEW_EXPANDED = 160 * 1024**2
PREVIEW_MEMBER = 96 * 1024**2
PREVIEW_GRID = 4_000_000
QUERY_METADATA = re.compile(r"xl/(?:connections\.xml|queryTables/queryTable[1-9][0-9]*\.xml)")
WORKSHEET_XML = re.compile(r"xl/worksheets/[^/]+\.xml")
Q = "{" + NS + "}"


class WorkbookRejected(ValidationError):
    def __init__(self, code: str):
        self.code = code
        super().__init__("Книга отклонена проверкой безопасности или структуры.")


def _validate_xml(data: bytes, *, max_elements=1_000_000, worksheet=False):
    # Expat catches DTD also in UTF-16, where a byte substring check would fail.
    parser = expat.ParserCreate()
    depth = count = 0

    def forbidden(*args):
        raise WorkbookRejected("XML_DTD_OR_ENTITY")

    def start(name, attrs):
        nonlocal depth, count
        depth += 1
        count += 1
        if depth > 64 or count > max_elements:
            raise WorkbookRejected("XML_LIMIT")
        if worksheet and (name.rsplit(":", 1)[-1] in ACTIVE_ELEMENTS
                          or _active_attributes(attrs)):
            raise WorkbookRejected("ACTIVE_CONTENT_OR_CONNECTION")

    def end(name):
        nonlocal depth
        depth -= 1

    parser.StartDoctypeDeclHandler = forbidden
    parser.EntityDeclHandler = forbidden
    parser.ExternalEntityRefHandler = forbidden
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.Parse(data, True)


def safe_xml(data: bytes):
    _validate_xml(data)
    return ET.fromstring(data)  # noqa: S314


ACTIVE_ELEMENTS = {"externalReferences", "externalReference", "connections", "queryTable"}


def _active_attributes(attrs):
    content_type = attrs.get("ContentType", "").lower()
    return any(x in content_type for x in ("macroenabled", "vba", "macrosheet")) or (
        attrs.get("TargetMode", "").lower() == "external"
        and attrs.get("Type") != REL + "/hyperlink")


def _row_dimensions(rows):
    """Validate actual row and cell coordinates, independently of Excel's dimension tag."""
    max_row = max_col = 1
    seen_rows = set()
    hidden = []
    for row in rows:
        number = int(row.get("r", "0"))
        if not 1 <= number <= MAX_ROWS or number in seen_rows:
            raise WorkbookRejected("ROW_LIMIT_OR_DUPLICATE")
        seen_rows.add(number)
        max_row = max(max_row, number)
        if row.get("hidden") == "1":
            hidden.append(number)
        seen_columns = set()
        for cell in row.findall(Q + "c"):
            ref = cell.get("r", "")
            if not re.fullmatch(r"[A-Z]{1,3}[1-9][0-9]*", ref):
                raise WorkbookRejected("INVALID_CELL_REFERENCE")
            r, c = coordinate_to_tuple(ref)
            if r != number or c > MAX_COLS or c in seen_columns:
                raise WorkbookRejected("CELL_LIMIT_OR_DUPLICATE")
            seen_columns.add(c)
            max_col = max(max_col, c)
    return max_row, max_col, hidden


def _preview_worksheet(data):
    """Keep sheet metadata, validate each row, and discard row XML as we go."""
    _validate_xml(data, max_elements=PREVIEW_GRID * 3, worksheet=True)
    events = ET.iterparse(io.BytesIO(data), events=("start", "end"))  # noqa: S314
    stack = []
    root = None

    def rows():
        nonlocal root
        for event, elem in events:
            if event == "start":
                if not stack:
                    root = elem
                stack.append(elem)
                continue
            if (len(stack) == 3 and stack[-2].tag == Q + "sheetData"
                    and elem.tag == Q + "row"):
                yield elem
                stack[-2].remove(elem)
            stack.pop()

    dimensions = _row_dimensions(rows())
    return root, dimensions


def preview_sheet_names(data: bytes):
    """List names for the chooser. Full preflight still runs on the chosen input."""
    try:
        with ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
            entries = [i for i in infos if i.filename == "xl/workbook.xml"]
            if (len(infos) > MAX_MEMBERS or len(entries) != 1
                    or entries[0].file_size > 1024**2):
                raise WorkbookRejected("INVALID_XLSX")
            with archive.open(entries[0]) as member:
                root = safe_xml(member.read(1024**2 + 1))
            names = tuple(e.attrib["name"] for e in root.findall(f"{Q}sheets/{Q}sheet"))
            if (not 1 <= len(names) <= 16 or len(set(names)) != len(names)
                    or any(not 1 <= len(name) <= 31 or not name.isprintable()
                           for name in names)):
                raise WorkbookRejected("SHEET_LIMIT")
            return names
    except WorkbookRejected:
        raise
    except (BadZipFile, KeyError, ValueError, OSError, RuntimeError,
            expat.ExpatError, ET.ParseError):
        raise WorkbookRejected("INVALID_XLSX") from None


def preflight(data: bytes, *, sharepoint_preview=False) -> list[dict]:
    """Read every ZIP member without extraction; inspect actual cell coordinates."""
    try:
        with ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
            expanded = PREVIEW_EXPANDED if sharepoint_preview else MAX_EXPANDED
            max_member = PREVIEW_MEMBER if sharepoint_preview else MAX_MEMBER
            max_grid = PREVIEW_GRID if sharepoint_preview else MAX_GRID
            if len(infos) > MAX_MEMBERS or sum(x.file_size for x in infos) > expanded:
                raise WorkbookRejected("ZIP_LIMIT")
            names = [x.filename for x in infos]
            if len(set(names)) != len(names):
                raise WorkbookRejected("ZIP_DUPLICATE_MEMBER")
            roots = {}
            dimensions = {}
            for info in infos:
                name = info.filename
                parts = PurePosixPath(name).parts
                if name.startswith("/") or "\\" in name or ".." in parts or ":" in name:
                    raise WorkbookRejected("ZIP_UNSAFE_PATH")
                if info.flag_bits & 1 or info.file_size > max_member:
                    raise WorkbookRejected("ZIP_LIMIT")
                if info.file_size > max(info.compress_size, 1) * 200:
                    raise WorkbookRejected("ZIP_RATIO")
                lower = name.lower()
                inert_query = sharepoint_preview and QUERY_METADATA.fullmatch(name)
                if any(x in lower for x in (
                    "vbaproject", "externallinks/",
                    "activex/", "embeddings/", "macrosheets/", "dialogsheet", "customui/",
                )) or not inert_query and ("connections" in lower or "querytables/" in lower):
                    raise WorkbookRejected("ACTIVE_CONTENT_OR_CONNECTION")
                with archive.open(info) as member:
                    raw = member.read(max_member + 1)
                if len(raw) > max_member or len(raw) != info.file_size:
                    raise WorkbookRejected("ZIP_LIMIT")
                if lower.endswith((".xml", ".rels")):
                    if sharepoint_preview and WORKSHEET_XML.fullmatch(name):
                        root, dimensions[name] = _preview_worksheet(raw)
                    else:
                        root = safe_xml(raw)
                    roots[name] = root
                    for element in root.iter():
                        if element.tag.rsplit("}", 1)[-1] in {
                            "externalReferences", "externalReference",
                        } or (not inert_query and element.tag.rsplit("}", 1)[-1] in {
                            "connections", "queryTable",
                        }):
                            raise WorkbookRejected("ACTIVE_CONTENT_OR_CONNECTION")
                        content_type = element.get("ContentType", "").lower()
                        if any(x in content_type for x in ("macroenabled", "vba", "macrosheet")):
                            raise WorkbookRejected("ACTIVE_CONTENT_OR_CONNECTION")
                        if element.get("TargetMode", "").lower() == "external":
                            if element.get("Type") != REL + "/hyperlink":
                                raise WorkbookRejected("EXTERNAL_CONNECTION")
            workbook = roots["xl/workbook.xml"]
            relationships = {e.get("Id"): e for e in roots["xl/_rels/workbook.xml.rels"]}
            sheets = workbook.findall(f"{{{NS}}}sheets/{{{NS}}}sheet")
            if not 1 <= len(sheets) <= 16:
                raise WorkbookRejected("SHEET_LIMIT")
            result, total_grid = [], 0
            for sheet in sheets:
                relation = relationships[sheet.get(f"{{{REL}}}id")]
                if relation.get("Type") != REL + "/worksheet":
                    raise WorkbookRejected("UNSUPPORTED_SHEET")
                target = relation.get("Target", "")
                part = posixpath.normpath(posixpath.join("xl", target)).lstrip("/")
                if not part.startswith("xl/"):
                    raise WorkbookRejected("ZIP_UNSAFE_PATH")
                root = roots[part]
                if part in dimensions:
                    max_row, max_col, hidden_rows = dimensions[part]
                else:
                    max_row, max_col, hidden_rows = _row_dimensions(
                        root.findall(f"{Q}sheetData/{Q}row"))
                total_grid += max_row * max_col
                if total_grid > max_grid:
                    raise WorkbookRejected("CELL_LIMIT_OR_DUPLICATE")
                rel_path = posixpath.join(posixpath.dirname(part), "_rels",
                                         posixpath.basename(part) + ".rels")
                rels = {e.get("Id"): e for e in roots.get(rel_path, [])}
                links = {}
                for link in root.findall(f"{{{NS}}}hyperlinks/{{{NS}}}hyperlink"):
                    ref = link.get("ref", "")
                    if ":" in ref:
                        raise WorkbookRejected("UNSUPPORTED_HYPERLINK_RANGE")
                    relation = rels.get(link.get(f"{{{REL}}}id"))
                    links[ref] = (
                        relation.get("Target", "") if relation is not None
                        else "#" + link.get("location", "")
                    )
                tables = []
                for node in root.findall(f"{{{NS}}}tableParts/{{{NS}}}tablePart"):
                    target = rels[node.get(f"{{{REL}}}id")].get("Target", "")
                    table_part = posixpath.normpath(posixpath.join(
                        posixpath.dirname(part), target)).lstrip("/")
                    table = roots[table_part]
                    style = table.find(f"{{{NS}}}tableStyleInfo")
                    tables.append({**table.attrib,
                                   "style": dict(style.attrib) if style is not None else None})
                result.append({
                    "name": sheet.get("name"), "state": sheet.get("state", "visible"),
                    "max_row": max_row, "max_column": max_col, "hyperlinks": links,
                    "hidden_rows": hidden_rows,
                    "columns": [dict(c.attrib) for c in root.findall(f"{{{NS}}}cols/{{{NS}}}col")],
                    "merged": [e.get("ref") for e in root.findall(
                        f"{{{NS}}}mergeCells/{{{NS}}}mergeCell")],
                    "tables": tables,
                    "auto_filter": [dict(e.attrib) for e in root.findall(f"{{{NS}}}autoFilter")],
                    "panes": [dict(e.attrib) for e in root.findall(
                        f"{{{NS}}}sheetViews/{{{NS}}}sheetView/{{{NS}}}pane")],
                })
            return result
    except WorkbookRejected:
        raise
    except (BadZipFile, KeyError, ValueError, TypeError, OSError, expat.ExpatError, ET.ParseError):
        raise WorkbookRejected("INVALID_XLSX") from None


def open_readonly(data: bytes):
    # keep_links=False is defense in depth: external workbook links were already rejected.
    with warnings.catch_warnings(record=True):
        try:
            return load_workbook(
                io.BytesIO(data), read_only=True, data_only=False, keep_links=False
            )
        except Exception:
            raise WorkbookRejected("INVALID_XLSX") from None
