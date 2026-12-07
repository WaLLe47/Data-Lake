"""Structure-aware reading of Global Energy Monitor (GEM) tracker workbooks.

GEM publishes no single machine-readable schema, but every tracker workbook describes itself:
service sheets (About / README / Metadata / Data dictionary / Column Key / ...) next to the data
sheets. This module reads that self-description instead of hard-coding one layout per tracker:

1. every sheet gets a role (data, metadata, acronyms, copyright, changelog);
2. the header row of every data sheet is found from the sheet itself;
3. definitions are extracted from the metadata sheets as (name, definition) pairs, whatever the
   layout; a pair is a *field* definition only when its name matches a real column header of a
   data sheet, otherwise it is a *value* definition (for example the meaning of a status);
4. the result can be compared with a previous release (schema drift) without failing the load.

The module depends on openpyxl only, so it can be tested without Spark or Postgres.
"""

import re
from dataclasses import dataclass, field
from pathlib import Path

# ---------------------------------------------------------------------------------------------
# Sheet roles
# ---------------------------------------------------------------------------------------------

DATA, METADATA, ACRONYMS, COPYRIGHT, CHANGELOG = "data", "metadata", "acronyms", "copyright", "changelog"

_METADATA_NAME = re.compile(
    r"^(about\b.*|readme|metadata|notes|instructions|introduction\b.*|"
    r"(data |column )?dictionary|column key|field descriptions?)$", re.IGNORECASE)
_NAME_ROLES = (
    (re.compile(r"^acronyms?\b", re.IGNORECASE), ACRONYMS),
    (re.compile(r"^copyright\b", re.IGNORECASE), COPYRIGHT),
    (re.compile(r"^change ?log\b", re.IGNORECASE), CHANGELOG),
)


def norm(text):
    """Comparison key for headers and names: case, spacing and trailing punctuation are ignored."""
    text = re.sub(r"\s+", " ", str(text or "").replace("\xa0", " ")).strip().lower()
    return text.rstrip(":.*")


def loose(text):
    """Weaker key: also ignores parenthesised parts and '(s)', e.g. 'Owner(s)' ~ 'Owner'."""
    text = re.sub(r"\(s\)", "", str(text or ""), flags=re.IGNORECASE)
    return norm(re.sub(r"\([^)]*\)", " ", text))


def classify_sheet(name):
    """Role of a sheet judged by its name. Anything not recognised is treated as data."""
    stripped = str(name).strip()
    for pattern, role in _NAME_ROLES:
        if pattern.search(stripped):
            return role
    return METADATA if _METADATA_NAME.match(stripped) else DATA


# ---------------------------------------------------------------------------------------------
# Rows and header detection
# ---------------------------------------------------------------------------------------------

def _text(value):
    if value is None:
        return ""
    return str(value).replace("\xa0", " ").strip()


def _is_number(text):
    return bool(re.fullmatch(r"[+-]?\d+(?:[.,]\d+)?(?:[eE][+-]?\d+)?", text))


def detect_header_row(preview):
    """Header row number (1-based) of a data sheet from its first rows.

    GEM data sheets put the header in row 1, but some (finance) have title lines above it. The header
    is the first row that is almost as full as the fullest row and does not start with a number
    (year columns such as 2019, 2020 are legitimate header cells).
    """
    counts = [(number, [_text(v) for v in row]) for number, row in preview]
    filled = [(number, [c for c in cells if c]) for number, cells in counts]
    widest = max((len(cells) for _, cells in filled), default=0)
    if widest == 0:
        return None
    for number, cells in filled:
        if len(cells) >= max(2, 0.8 * widest) and not _is_number(cells[0]):
            return number
    return next((number for number, cells in filled if cells), None)


def _shifted(row):
    """Row cells as text with leading empty columns dropped (some tabs are shifted by merged cells)."""
    cells = [_text(v) for v in row]
    while cells and not cells[-1]:
        cells.pop()
    first = next((i for i, c in enumerate(cells) if c), None)
    return [] if first is None else cells[first:]


# ---------------------------------------------------------------------------------------------
# Definitions
# ---------------------------------------------------------------------------------------------

# How the first row of a definitions table labels its columns.
_HEADER_ROLES = {
    "column": "name", "column name": "name", "variablename": "name", "variable name": "name",
    "field": "name", "field name": "name", "name": "name", "metadata": "name",
    "units": "units", "unit": "units",
    "sheet": "scope",
    "shapefilefieldname": "alias",
    "full name": "value",
    "definition": "definition", "description": "definition",
    "notes": "notes", "reference": "reference",
}
_COLUMN_OPTIONS = re.compile(r'^"?(?P<field>[^"]+?)"?\s+column options:?$', re.IGNORECASE)
_TAB_MARKER = re.compile(r'^"?(?P<tab>.+?)"?\s+tab$', re.IGNORECASE)
_DEFINITIONS_TITLE = re.compile(r"^(?P<field>.+?)\s+definitions?$", re.IGNORECASE)


@dataclass
class Entry:
    name: str
    definition: str = ""
    units: str = ""
    notes: str = ""
    entry_type: str = "other"        # field | value | other
    parent_field: str = ""           # for values: the field they describe
    data_sheet: str = ""             # for fields: the data sheet that has this column
    source_sheet: str = ""
    source_row: int = 0
    inherited_from: str = ""         # another data sheet whose definition of the same column was reused


@dataclass
class SheetInfo:
    name: str
    role: str
    header_row: int | None = None
    headers: list = field(default_factory=list)


@dataclass
class WorkbookModel:
    filename: str
    tracker_slug: str
    release_hint: str
    sheets: list
    info: dict
    entries: list

    def data_sheets(self):
        return [s for s in self.sheets if s.role == DATA and s.headers]

    def fields(self):
        return [e for e in self.entries if e.entry_type == "field"]

    def coverage(self):
        """Per data sheet: columns that have a definition, and columns that do not."""
        defined = {(e.data_sheet, norm(e.name)) for e in self.fields()}
        report = {}
        for sheet in self.data_sheets():
            headers = [h for h in sheet.headers if h]
            missing = [h for h in headers if (sheet.name, norm(h)) not in defined]
            report[sheet.name] = {"columns": len(headers), "defined": len(headers) - len(missing),
                                  "missing": missing}
        return report


def _match_sheet(text, sheet_names):
    """Data sheet a marker such as 'Plumes', '"Blast furnaces" tab' or 'Dictionary (Closed mines)' points to."""
    key = norm(text)
    marker = _TAB_MARKER.match(text.strip())
    candidates = [norm(marker.group("tab"))] if marker else []
    candidates.append(key)
    paren = re.search(r"\(([^)]+)\)\s*$", text)
    if paren:
        candidates.append(norm(paren.group(1)))
    for candidate in candidates:
        for name in sheet_names:
            if norm(name) == candidate:
                return name
    for candidate in candidates:
        if len(candidate) < 4:
            continue
        close = [n for n in sheet_names if candidate in norm(n)]
        if len(close) == 1:
            return close[0]
    return None


def parse_metadata_sheet(sheet_name, rows, data_sheets):
    """Extract entries from one metadata sheet.

    `rows` is an iterable of (row_number, cells); `data_sheets` maps data sheet name -> header list.
    """
    names = list(data_sheets)
    headers_of = {name: {norm(h) for h in headers if h} for name, headers in data_sheets.items()}
    loose_of = {name: {loose(h) for h in headers if h} for name, headers in data_sheets.items()}
    entries, info = [], {}
    scope, section, table, last_number, last_field = None, "", None, 0, ""

    for number, row in rows:
        cells = _shifted(row)
        if not cells:
            continue
        if number - last_number > 1:
            table = None
        last_number = number

        if len(cells) == 1:
            line = cells[0]
            lowered = line.lower()
            if number <= 12:
                if lowered.startswith("copyright"):
                    info.setdefault("license", line)
                elif "recommended citation" in lowered:
                    info.setdefault("citation", re.sub(r"^recommended citation:?\s*", "", line, flags=re.I))
                elif lowered.startswith("contact"):
                    info.setdefault("contact", line)
                elif "title" not in info and len(line) > 8:
                    info["title"] = line
            matched = _match_sheet(line, names)
            if matched:
                scope, table, section = matched, None, line
            else:
                section, table, scope = line, None, None
            continue

        first = norm(cells[0])
        roles = {i: _HEADER_ROLES[norm(c)] for i, c in enumerate(cells) if norm(c) in _HEADER_ROLES}
        if first in _HEADER_ROLES and len(roles) >= 2:
            table = {"roles": roles, "parent": ""}
            continue
        options = _COLUMN_OPTIONS.match(cells[0])
        if options and len(cells) >= 2:
            table = {"roles": {0: "value", 1: "definition"}, "parent": options.group("field").strip()}
            continue

        entry = Entry(name=cells[0], source_sheet=sheet_name, source_row=number)
        entry_scope = None
        if table:
            roles = table["roles"]
            picked = {role: cells[i] for i, role in roles.items() if i < len(cells)}
            if picked.get("scope"):
                entry_scope = _match_sheet(picked["scope"], names)
            if "value" in roles.values():
                # Column | Full Name | Notes  ->  field, one of its values, the meaning of that value
                entry.parent_field = picked.get("name", "") or table["parent"]
                entry.name = picked.get("value", "") or cells[0]
                entry.entry_type = "value"
            else:
                entry.name = picked.get("name", cells[0]) if "name" in roles.values() else cells[0]
                if "scope" in roles.values() and not picked.get("name"):
                    entry.name = cells[1] if len(cells) > 1 else cells[0]
                entry.parent_field = table["parent"]
            entry.definition = picked.get("definition", "") or picked.get("notes", "")
            entry.notes = picked.get("notes", "") if picked.get("definition") else ""
            entry.units = picked.get("units", "")
            if entry.entry_type == "other" and "definition" not in roles.values() and "notes" not in roles.values():
                entry.definition = " ".join(cells[1:])
        else:
            entry.definition = max(cells[1:], key=len) if len(cells) > 1 else ""

        # Cross-check with the real columns: only a name that is a column header is a field.
        if entry.entry_type != "value":
            targets = [entry_scope or scope] if (entry_scope or scope) in headers_of else names
            hits = [n for n in targets if norm(entry.name) in headers_of[n]]
            if not hits:
                hits = [n for n in targets if loose(entry.name) and loose(entry.name) in loose_of[n]]
            if hits:
                entry.entry_type = "field"
                last_field = entry.name
                for hit in hits:
                    entries.append(Entry(**{**entry.__dict__, "data_sheet": hit}))
                continue
            entry.entry_type = "value"
            if not entry.parent_field:
                titled = _DEFINITIONS_TITLE.match(section)
                entry.parent_field = titled.group("field") if titled else last_field
            if not entry.parent_field:
                entry.entry_type = "other"
        entries.append(entry)
    return entries, info


# ---------------------------------------------------------------------------------------------
# Whole workbook
# ---------------------------------------------------------------------------------------------

_MONTHS = ("january february march april may june july august september october november december "
           "jan feb mar apr jun jul aug sep sept oct nov dec").split()
_NOISE = re.compile(
    r"\b(" + "|".join(_MONTHS) + r"|v\d+(\.\d+)*|version|final|standard|copy|release|corrected|"
    r"data|global energy monitor|\d{4}|\d{2})\b", re.IGNORECASE)


def tracker_slug(filename):
    """Stable tracker identity: the file name without dates, versions and release words.

    'Global-Coal-Plant-Tracker-July-2026.xlsx' and '...-January-2025.xlsx' give the same slug, so the
    releases of one tracker can be compared with each other.
    """
    stem = Path(filename).stem
    stem = re.sub(r"\(.*?\)", " ", stem)
    stem = re.sub(r"\bfrom \d{4} to \d{4}\b", " ", stem, flags=re.IGNORECASE)
    stem = _NOISE.sub(" ", stem.replace("_", " ").replace("-", " "))
    slug = re.sub(r"[^a-z0-9]+", "_", stem.lower()).strip("_")
    return slug or "workbook"


def release_hint(filename):
    text = Path(filename).stem.replace("_", " ").replace("-", " ")
    month = re.search(r"\b(" + "|".join(_MONTHS[:12]) + r")\b\W*(\d{4})", text, re.IGNORECASE)
    if month:
        return f"{month.group(1).capitalize()} {month.group(2)}"
    iso = re.search(r"\b(\d{4}) (\d{2})\b", text)
    return f"{iso.group(1)}-{iso.group(2)}" if iso else ""


def analyze_workbook(path, preview_rows=40, metadata_rows=400):
    """Read only what is needed to understand a workbook: sheet roles, headers, definitions."""
    from openpyxl import load_workbook

    path = Path(path)
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        sheets, previews, metadata_rows_by_sheet = [], {}, {}
        for worksheet in workbook.worksheets:
            role = classify_sheet(worksheet.title)
            limit = metadata_rows if role in (METADATA, COPYRIGHT) else preview_rows
            rows = [(n, list(r)) for n, r in enumerate(worksheet.iter_rows(max_row=limit, values_only=True), 1)]
            sheet = SheetInfo(worksheet.title, role)
            if role in (DATA, ACRONYMS, CHANGELOG):
                sheet.header_row = detect_header_row(rows)
                if sheet.header_row:
                    sheet.headers = [_text(v) for v in rows[sheet.header_row - 1][1]]
                    while sheet.headers and not sheet.headers[-1]:
                        sheet.headers.pop()
            elif role in (METADATA, COPYRIGHT):
                metadata_rows_by_sheet[worksheet.title] = rows
            sheets.append(sheet)
    finally:
        workbook.close()

    data_sheets = {s.name: s.headers for s in sheets if s.role == DATA and s.headers}
    metadata_names = [s.name for s in sheets if s.role == METADATA]
    entries, info = [], {}
    for index, sheet in enumerate(sheets):
        if sheet.role != METADATA:
            continue
        scope = data_sheets
        if len([s for s in metadata_names if re.match(r"^about\b", s, re.I)]) > 1:
            # Portal-style workbooks: each 'About X' sheet describes the data sheets that follow it.
            following = []
            for later in sheets[index + 1:]:
                if later.role == METADATA:
                    break
                if later.role == DATA and later.name in data_sheets:
                    following.append(later.name)
            scope = {n: data_sheets[n] for n in following}
        sheet_entries, sheet_info = parse_metadata_sheet(sheet.name, metadata_rows_by_sheet[sheet.name], scope)
        entries.extend(sheet_entries)
        for key, value in sheet_info.items():
            info.setdefault(key, value)

    entries.extend(_inherit_definitions(sheets, entries))

    for rows in (metadata_rows_by_sheet.get(s.name, []) for s in sheets if s.role == COPYRIGHT):
        _, copyright_info = parse_metadata_sheet("Copyright", rows, {})
        for key, value in copyright_info.items():
            info.setdefault(key, value)

    return WorkbookModel(path.name, tracker_slug(path.name), release_hint(path.name), sheets, info, entries)


def _inherit_definitions(sheets, entries):
    """Reuse a definition for the same column name in sibling sheets that have none of their own.

    Workbooks often describe a column once ('Status') and then several sheets use it (Data, Below
    Threshold). The copy is marked with `inherited_from`, so it stays distinguishable from a definition
    that the sheet's own documentation gave.
    """
    have = {(e.data_sheet, norm(e.name)) for e in entries if e.entry_type == "field"}
    by_name = {}
    for e in entries:
        if e.entry_type == "field":
            by_name.setdefault(norm(e.name), e)
    inherited = []
    for sheet in sheets:
        if sheet.role != DATA:
            continue
        for header in sheet.headers:
            key = norm(header)
            if header and (sheet.name, key) not in have and key in by_name:
                donor = by_name[key]
                inherited.append(Entry(**{**donor.__dict__, "name": header, "data_sheet": sheet.name,
                                          "inherited_from": donor.data_sheet}))
                have.add((sheet.name, key))
    return inherited


# ---------------------------------------------------------------------------------------------
# Drift between releases
# ---------------------------------------------------------------------------------------------

def schema_snapshot(model):
    """Compact comparable description of a workbook: {data sheet: [column headers]}."""
    return {s.name: [h for h in s.headers if h] for s in model.data_sheets()}


def schema_drift(current, previous):
    """Differences between two snapshots. Returns a list of findings; empty means identical."""
    findings = []
    for name in sorted(set(current) - set(previous)):
        findings.append({"kind": "sheet_added", "sheet": name})
    for name in sorted(set(previous) - set(current)):
        findings.append({"kind": "sheet_removed", "sheet": name})
    for name in sorted(set(current) & set(previous)):
        now, before = current[name], previous[name]
        added = [c for c in now if norm(c) not in {norm(b) for b in before}]
        removed = [c for c in before if norm(c) not in {norm(n) for n in now}]
        if added or removed:
            findings.append({"kind": "columns_changed", "sheet": name, "added": added, "removed": removed})
        elif [norm(c) for c in now] != [norm(c) for c in before]:
            findings.append({"kind": "columns_reordered", "sheet": name})
    return findings
