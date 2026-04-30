"""
sheets_connector.py
-------------------
All Google Sheets API calls for the AYON sync tool.

Column layout
- User-facing columns (always first, in priority order):
    row_type, name, type, status, assignees,
    attrib_fps, attrib_resolutionWidth, attrib_resolutionHeight,
    attrib_frameStart, attrib_frameEnd,
    ... any other custom attribs ...
- System columns (always last):
    ayon_updated_at, status_snapshot, sheet_modified_at,
    row_key, ayon_folder_id, ayon_task_id

Visual design
- Header row   : Deep navy (#1A3A5C) background, white bold text
- Asset rows   : Soft periwinkle (#E8F0FE) background, navy bold text
- Task rows    : White (#FFFFFF), dark-gray normal text, name indented 4 spaces
- Separator    : Very light gray (#F1F3F4)
- System col headers: Slate (#546E7A)
- Status cells : Colour-coded per status value

Rate-limit handling
- _api_write() wraps any callable that triggers a Sheets/Drive write.
  On HTTP 429 it backs off exponentially (10s, 20s, 40s) before retrying.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import gspread
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

log = logging.getLogger(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

# -- Column ordering ----------------------------------------------------------
PRIORITY_COLS = [
    "row_type",
    "name",
    "type",
    "status",
    "assignees",
    "attrib_fps",
    "attrib_resolutionWidth",
    "attrib_resolutionHeight",
    "attrib_frameStart",
    "attrib_frameEnd",
]

SYSTEM_COLS = [
    "ayon_updated_at",
    "status_snapshot",
    "sheet_modified_at",
    "row_key",
    "ayon_folder_id",
    "ayon_task_id",
]

ALWAYS_LOCKED = {"row_type", "name", "type", "ayon_updated_at",
                 "row_key", "ayon_folder_id", "ayon_task_id"}

# -- Visual constants ---------------------------------------------------------
C_HEADER_USER   = "1A3A5C"
C_HEADER_SYS    = "546E7A"
C_ASSET_BG      = "E8F0FE"
C_TASK_BG       = "FFFFFF"
C_SEP_BG        = "F1F3F4"
C_ASSET_TEXT    = "1A3A5C"
C_TASK_TEXT     = "3C4043"

COL_WIDTHS: dict[str, int] = {
    "row_type":                 80,
    "name":                    240,
    "type":                    150,
    "status":                  160,
    "assignees":               200,
    "attrib_fps":              100,
    "attrib_resolutionWidth":  130,
    "attrib_resolutionHeight": 130,
    "attrib_frameStart":       120,
    "attrib_frameEnd":         120,
    "ayon_updated_at":         170,
    "status_snapshot":         140,
    "sheet_modified_at":       160,
    "row_key":                 180,
    "ayon_folder_id":          200,
    "ayon_task_id":            200,
}

HEADER_ROW     = 1
DATA_START_ROW = 2
META_SHEET     = "_meta"

# Retry settings for 429 rate-limit errors
_RETRY_DELAYS = (10, 20, 40, 80)   # seconds between attempts


# ---------------------------------------------------------------------------
# Rate-limit retry helper
# ---------------------------------------------------------------------------

def _api_write(fn, *args, **kwargs):
    """
    Call fn(*args, **kwargs).  On HTTP 429 (rate limit) retry with
    exponential back-off.  Raises on any other error, or after all retries.
    """
    for attempt, delay in enumerate((*_RETRY_DELAYS, None), start=1):
        try:
            return fn(*args, **kwargs)
        except (HttpError, gspread.exceptions.APIError) as exc:
            code = getattr(exc, "status_code", None) or getattr(exc, "resp", {})
            if isinstance(code, dict):
                code = code.get("status", "")
            if "429" in str(exc) or str(code) == "429":
                if delay is None:
                    log.error("Rate limit: giving up after %d attempts.", attempt)
                    raise
                log.warning("Rate limit hit (attempt %d/%d). Retrying in %ds...",
                            attempt, len(_RETRY_DELAYS) + 1, delay)
                time.sleep(delay)
            else:
                raise


# ---------------------------------------------------------------------------
# Connection
# ---------------------------------------------------------------------------

def connect(credentials_file: str, spreadsheet_id: str):
    """Return (gspread.Spreadsheet, raw Sheets v4 service) tuple."""
    creds       = Credentials.from_service_account_file(credentials_file, scopes=SCOPES)
    gc          = gspread.authorize(creds)
    spreadsheet = gc.open_by_key(spreadsheet_id)
    service     = build("sheets", "v4", credentials=creds)
    log.info("Connected to Google Sheets: %s", spreadsheet.title)
    return spreadsheet, service


# ---------------------------------------------------------------------------
# Tab management
# ---------------------------------------------------------------------------

def get_or_create_sheet(spreadsheet: gspread.Spreadsheet, title: str) -> gspread.Worksheet:
    try:
        return spreadsheet.worksheet(title)
    except gspread.WorksheetNotFound:
        ws = spreadsheet.add_worksheet(title=title, rows=1000, cols=30)
        log.info("Created sheet tab: %s", title)
        return ws


def ensure_meta_sheet(spreadsheet: gspread.Spreadsheet) -> gspread.Worksheet:
    return get_or_create_sheet(spreadsheet, META_SHEET)


# ---------------------------------------------------------------------------
# Column helpers
# ---------------------------------------------------------------------------

def build_headers(custom_attribs: list[dict]) -> list[str]:
    attrib_keys = [f"attrib_{a['name']}" for a in custom_attribs]
    headers: list[str] = list(PRIORITY_COLS)
    for k in attrib_keys:
        if k not in headers:
            headers.append(k)
    for col in SYSTEM_COLS:
        if col not in headers:
            headers.append(col)
    return headers


def _col_letter(n: int) -> str:
    result = ""
    while n:
        n, r = divmod(n - 1, 26)
        result = chr(65 + r) + result
    return result


def _hex_to_rgb(hex_color: str) -> dict:
    h = hex_color.lstrip("#")
    return {
        "red":   int(h[0:2], 16) / 255,
        "green": int(h[2:4], 16) / 255,
        "blue":  int(h[4:6], 16) / 255,
    }


# ---------------------------------------------------------------------------
# Read helpers
# ---------------------------------------------------------------------------

def read_sheet_data(ws: gspread.Worksheet) -> tuple[list[str], list[dict]]:
    all_values = ws.get_all_values()
    if not all_values:
        return [], []
    headers = all_values[0]
    rows = []
    for i, row in enumerate(all_values[1:], start=2):
        padded = row + [""] * (len(headers) - len(row))
        d = dict(zip(headers, padded))
        d["_row_index"] = i
        rows.append(d)
    return headers, rows


def read_rows_by_key(ws: gspread.Worksheet) -> tuple[list[str], dict[str, dict]]:
    headers, rows = read_sheet_data(ws)
    by_key: dict[str, dict] = {}
    for row in rows:
        key = row.get("row_key", "").strip()
        if key:
            by_key[key] = row
    return headers, by_key


def read_meta(ws: gspread.Worksheet) -> dict:
    try:
        records = ws.get_all_values()
        return {r[0]: r[1] for r in records if len(r) >= 2}
    except Exception:
        return {}


def write_meta(ws: gspread.Worksheet, data: dict) -> None:
    rows = [[k, v] for k, v in data.items()]
    _api_write(ws.clear)
    if rows:
        _api_write(ws.update, "A1", rows)


# ---------------------------------------------------------------------------
# Write helpers
# ---------------------------------------------------------------------------

def write_sheet(
    ws: gspread.Worksheet,
    service,
    headers: list[str],
    rows: list[dict],
    status_colors: dict[str, str],
    statuses: list[str],
) -> None:
    """Write headers + all rows, then apply all formatting in one batchUpdate."""
    all_data: list[list[str]] = [headers]
    for row in rows:
        all_data.append([str(row.get(h, "") or "") for h in headers])

    _api_write(ws.clear)
    if all_data:
        _api_write(ws.update, "A1", all_data, value_input_option="USER_ENTERED")

    if "status" in headers:
        _set_status_dropdown(ws, service, headers.index("status"),
                             statuses, num_rows=len(rows) + 200)

    _format_sheet(ws, service, all_data, headers, status_colors)
    log.debug("Wrote %d rows to '%s'", len(rows), ws.title)


def update_rows_batch(
    ws: gspread.Worksheet,
    headers: list[str],
    updates: list[dict],
) -> None:
    """Update specific rows without rewriting the whole sheet."""
    if not updates:
        return

    batch = []
    for row in updates:
        row_idx = row.get("_row_index")
        if not row_idx:
            continue
        values    = [str(row.get(h, "") or "") for h in headers]
        start_col = _col_letter(1)
        end_col   = _col_letter(len(headers))
        batch.append({
            "range":  f"{start_col}{row_idx}:{end_col}{row_idx}",
            "values": [values],
        })

    if batch:
        _api_write(ws.batch_update, batch, value_input_option="USER_ENTERED")
        log.debug("Batch-updated %d rows in '%s'", len(batch), ws.title)


# ---------------------------------------------------------------------------
# Dropdown
# ---------------------------------------------------------------------------

def _set_status_dropdown(
    ws: gspread.Worksheet,
    service,
    col_index: int,
    statuses: list[str],
    num_rows: int,
) -> None:
    condition_values = [{"userEnteredValue": s} for s in statuses]
    body = {"requests": [{
        "setDataValidation": {
            "range": {
                "sheetId":          ws.id,
                "startRowIndex":    DATA_START_ROW - 1,
                "endRowIndex":      DATA_START_ROW - 1 + max(num_rows, 500),
                "startColumnIndex": col_index,
                "endColumnIndex":   col_index + 1,
            },
            "rule": {
                "condition": {
                    "type":   "ONE_OF_LIST",
                    "values": condition_values,
                },
                "showCustomUi": True,
                "strict":       False,
            }
        }
    }]}
    _api_write(
        service.spreadsheets().batchUpdate(
            spreadsheetId=ws.spreadsheet.id, body=body
        ).execute
    )


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------

def _format_sheet(
    ws: gspread.Worksheet,
    service,
    all_data: list[list[str]],
    headers: list[str],
    status_colors: dict[str, str],
) -> None:
    spreadsheet_id = ws.spreadsheet.id
    sheet_id       = ws.id
    num_cols       = len(headers)

    requests: list[dict] = []

    # 1. Column widths
    for col_i, col_name in enumerate(headers):
        width = COL_WIDTHS.get(col_name, 140)
        requests.append({
            "updateDimensionProperties": {
                "range": {
                    "sheetId":    sheet_id,
                    "dimension":  "COLUMNS",
                    "startIndex": col_i,
                    "endIndex":   col_i + 1,
                },
                "properties": {"pixelSize": width},
                "fields":     "pixelSize",
            }
        })

    # 2. Header row styling
    user_end = len(headers) - len(SYSTEM_COLS)
    if user_end > 0:
        requests.append({
            "repeatCell": {
                "range": {
                    "sheetId":          sheet_id,
                    "startRowIndex":    0, "endRowIndex": 1,
                    "startColumnIndex": 0, "endColumnIndex": user_end,
                },
                "cell": {"userEnteredFormat": {
                    "backgroundColor": _hex_to_rgb(C_HEADER_USER),
                    "textFormat":      {"bold": True, "fontSize": 10,
                                        "foregroundColor": {"red": 1, "green": 1, "blue": 1}},
                    "horizontalAlignment": "CENTER",
                    "verticalAlignment":   "MIDDLE",
                }},
                "fields": "userEnteredFormat(backgroundColor,textFormat,horizontalAlignment,verticalAlignment)",
            }
        })

    if user_end < num_cols:
        requests.append({
            "repeatCell": {
                "range": {
                    "sheetId":          sheet_id,
                    "startRowIndex":    0, "endRowIndex": 1,
                    "startColumnIndex": user_end, "endColumnIndex": num_cols,
                },
                "cell": {"userEnteredFormat": {
                    "backgroundColor": _hex_to_rgb(C_HEADER_SYS),
                    "textFormat":      {"bold": True, "fontSize": 9, "italic": True,
                                        "foregroundColor": {"red": 1, "green": 1, "blue": 1}},
                    "horizontalAlignment": "CENTER",
                }},
                "fields": "userEnteredFormat(backgroundColor,textFormat,horizontalAlignment)",
            }
        })

    # 3. Freeze header row
    requests.append({
        "updateSheetProperties": {
            "properties": {
                "sheetId":        sheet_id,
                "gridProperties": {"frozenRowCount": 1, "frozenColumnCount": 0},
            },
            "fields": "gridProperties.frozenRowCount,gridProperties.frozenColumnCount",
        }
    })

    # 4 + 5. Per-row formatting + status cell colours
    row_type_col = headers.index("row_type") if "row_type" in headers else None
    status_col   = headers.index("status")   if "status"   in headers else None

    for row_i, row_data in enumerate(all_data[1:], start=1):
        row_type = ""
        if row_type_col is not None and row_type_col < len(row_data):
            row_type = row_data[row_type_col]

        if row_type == "Asset":
            bg_hex    = C_ASSET_BG
            text_hex  = C_ASSET_TEXT
            bold      = True
            font_size = 10
        elif row_type == "Task":
            bg_hex    = C_TASK_BG
            text_hex  = C_TASK_TEXT
            bold      = False
            font_size = 10
        else:
            bg_hex    = C_SEP_BG
            text_hex  = C_TASK_TEXT
            bold      = False
            font_size = 9

        requests.append({
            "repeatCell": {
                "range": {
                    "sheetId":          sheet_id,
                    "startRowIndex":    row_i, "endRowIndex": row_i + 1,
                    "startColumnIndex": 0,     "endColumnIndex": num_cols,
                },
                "cell": {"userEnteredFormat": {
                    "backgroundColor": _hex_to_rgb(bg_hex),
                    "textFormat": {
                        "bold":            bold,
                        "fontSize":        font_size,
                        "foregroundColor": _hex_to_rgb(text_hex),
                    },
                }},
                "fields": "userEnteredFormat(backgroundColor,textFormat)",
            }
        })

        if status_col is not None and row_type in ("Asset", "Task"):
            status_val = row_data[status_col] if status_col < len(row_data) else ""
            hex_color  = status_colors.get(status_val, "FFFFFF")
            requests.append({
                "repeatCell": {
                    "range": {
                        "sheetId":          sheet_id,
                        "startRowIndex":    row_i, "endRowIndex": row_i + 1,
                        "startColumnIndex": status_col,
                        "endColumnIndex":   status_col + 1,
                    },
                    "cell": {"userEnteredFormat": {
                        "backgroundColor": _hex_to_rgb(hex_color),
                        "textFormat": {"bold": True, "foregroundColor": _hex_to_rgb("212121")},
                    }},
                    "fields": "userEnteredFormat(backgroundColor,textFormat)",
                }
            })

    if requests:
        _api_write(
            service.spreadsheets().batchUpdate(
                spreadsheetId=spreadsheet_id,
                body={"requests": requests},
            ).execute
        )
        log.debug("Applied %d formatting requests to '%s'", len(requests), ws.title)


# ---------------------------------------------------------------------------
# Role protections (optional)
# ---------------------------------------------------------------------------

def apply_role_protections(
    spreadsheet: gspread.Spreadsheet,
    service,
    ws: gspread.Worksheet,
    headers: list[str],
    roles_config: dict,
) -> None:
    if not roles_config:
        return

    sa_email: str | None = None
    try:
        sa_email = spreadsheet.client.auth.service_account_email
    except AttributeError:
        pass

    col_editors: dict[str, set[str]] = {h: set() for h in headers}

    for role, cfg in roles_config.items():
        emails  = cfg.get("emails", [])
        columns = cfg.get("columns", [])
        if columns == "all":
            for h in headers:
                col_editors.setdefault(h, set()).update(emails)
        else:
            for col in (columns or []):
                if col in col_editors:
                    col_editors[col].update(emails)

    for locked in ALWAYS_LOCKED:
        if locked in col_editors:
            col_editors[locked] = set()

    all_emails: set[str] = set()
    for cfg in roles_config.values():
        all_emails.update(cfg.get("emails", []))

    requests = []
    for col_name, editors in col_editors.items():
        if col_name not in headers:
            continue
        if editors == all_emails:
            continue

        effective = set(editors)
        if sa_email:
            effective.add(sa_email)

        requests.append({
            "addProtectedRange": {
                "protectedRange": {
                    "range": {
                        "sheetId":          ws.id,
                        "startColumnIndex": headers.index(col_name),
                        "endColumnIndex":   headers.index(col_name) + 1,
                    },
                    "description": f"Column '{col_name}'",
                    "warningOnly": False,
                    "editors": {
                        "users":             sorted(effective),
                        "domainUsersCanEdit": False,
                    },
                }
            }
        })

    if requests:
        _api_write(
            service.spreadsheets().batchUpdate(
                spreadsheetId=ws.spreadsheet.id,
                body={"requests": requests},
            ).execute
        )
        log.info("Applied %d column protections on '%s'", len(requests), ws.title)
