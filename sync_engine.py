"""
sync_engine.py -- All sync logic. Zero direct API calls.

Change detection uses two signals per row:
  Signal A (AYON changed)  : live ayon.updatedAt != stored ayon_updated_at
  Signal B (Sheet changed) : live sheet status   != stored status_snapshot

_row_decision() combines these into: ayon_to_sheet / sheet_to_ayon / noop / conflict
Conflict resolved by conflict_policy (config.yaml).

Rate-limit strategy
-------------------
push() computes an MD5 checksum of raw AYON data BEFORE merging snapshot columns.
If the checksum matches the value stored in _meta, that tab is skipped entirely.
In steady state (nothing changed in AYON) this means zero sheet writes per cycle.
"""

from __future__ import annotations
import hashlib, json, logging, time
from datetime import datetime, timezone
from typing import Any
import ayon_connector as ac
import sheets_connector as sc

log = logging.getLogger(__name__)
EDITABLE_COLS = ["status", "assignees"]


def _now_iso():
    return datetime.now(timezone.utc).isoformat()

def _normalise(val):
    v = (val or "").strip()
    try:
        f = float(v)
        if f == int(f): return str(int(f))
        return str(f)
    except (ValueError, TypeError):
        return v

def _eq(a, b):
    return _normalise(str(a)) == _normalise(str(b))

def _checksum(data):
    return hashlib.md5(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


# ---------------------------------------------------------------------------
# Per-row decision
# ---------------------------------------------------------------------------

def _row_decision(sheet_row, ayon_data, editable_cols, conflict_policy="ayon_wins"):
    """Return (decision, changes_dict).
    decision: ayon_to_sheet | sheet_to_ayon | noop | (conflict -> resolved internally)
    """
    ayon_changed         = not _eq(ayon_data.get("updated_at",""),  sheet_row.get("ayon_updated_at",""))
    sheet_status_changed = not _eq(sheet_row.get("status",""),       sheet_row.get("status_snapshot",""))

    if not ayon_changed and not sheet_status_changed:
        changes = {}
        for col in editable_cols:
            if col == "status": continue
            if not _eq(sheet_row.get(col,""), ayon_data.get(col,"")):
                changes[col] = sheet_row.get(col, "")
        return ("sheet_to_ayon", changes) if changes else ("noop", {})

    if ayon_changed and not sheet_status_changed:
        return "ayon_to_sheet", {}

    if sheet_status_changed and not ayon_changed:
        changes = {}
        for col in editable_cols:
            if not _eq(sheet_row.get(col,""), ayon_data.get(col,"")):
                changes[col] = sheet_row.get(col, "")
        return "sheet_to_ayon", changes

    # Conflict
    log.warning("Conflict row_key=%s policy=%s", sheet_row.get("row_key"), conflict_policy)
    if conflict_policy == "grist_wins":
        changes = {}
        for col in editable_cols:
            if not _eq(sheet_row.get(col,""), ayon_data.get(col,"")):
                changes[col] = sheet_row.get(col, "")
        return "sheet_to_ayon", changes
    elif conflict_policy == "log_only":
        return "noop", {}
    else:  # ayon_wins
        return "ayon_to_sheet", {}


def _safe_apply_protections(spreadsheet, service, ws, headers, roles_config):
    try:
        sc.apply_role_protections(spreadsheet, service, ws, headers, roles_config)
    except Exception as exc:
        err = str(exc)
        if "Invalid user" in err or "invalid_grant" in err:
            log.warning("Column protections skipped for %s: placeholder emails in config.", ws.title)
        else:
            log.warning("Column protections skipped for %s: %s", ws.title, exc)


# ---------------------------------------------------------------------------
# SETUP
# ---------------------------------------------------------------------------

def setup(con, spreadsheet, service, config, schema):
    log.info("Running setup...")
    folder_types   = config["sync"].get("folder_types") or schema["folder_types"]
    roles_config   = config.get("roles", {})
    statuses       = schema["statuses"]
    custom_attribs = schema["custom_attribs"]
    headers        = sc.build_headers(custom_attribs)
    status_col     = headers.index("status") if "status" in headers else None

    for ft in folder_types:
        ws = sc.get_or_create_sheet(spreadsheet, ft)
        ws.clear()
        ws.update("A1", [headers])
        if status_col is not None:
            sc._set_status_dropdown(ws, service, status_col, statuses, num_rows=500)
        if roles_config:
            _safe_apply_protections(spreadsheet, service, ws, headers, roles_config)
        log.info("Set up tab: %s", ft)

    sc.ensure_meta_sheet(spreadsheet)
    log.info("Setup complete: %s", folder_types)


# ---------------------------------------------------------------------------
# RESET
# ---------------------------------------------------------------------------

def reset(con, spreadsheet, service, config, schema):
    log.warning("Reset: deleting all folder-type tabs...")
    folder_types = config["sync"].get("folder_types") or schema["folder_types"]
    sc.get_or_create_sheet(spreadsheet, "_keep_anchor")
    for ft in folder_types:
        try:
            ws = spreadsheet.worksheet(ft)
            spreadsheet.del_worksheet(ws)
            log.info("Deleted tab: %s", ft)
        except Exception:
            pass
    setup(con, spreadsheet, service, config, schema)


# ---------------------------------------------------------------------------
# PUSH  (AYON -> Sheet)
# ---------------------------------------------------------------------------

def push(con, spreadsheet, service, config, schema):
    """
    Fetch AYON data and write to sheet.

    Key optimisation: before merging snapshot columns, compute an MD5 of the
    raw AYON payload for each folder type.  If it matches the value stored in
    _meta from the previous cycle, the sheet for that tab is left completely
    untouched -- zero API writes.  This keeps us well within the 60-write/min
    quota in steady state and prevents in-flight user edits from being wiped.
    """
    project_name   = config["ayon"]["project_name"]
    folder_types   = config["sync"].get("folder_types") or schema["folder_types"]
    roles_config   = config.get("roles", {})
    status_colors  = config.get("status_colors", {})
    statuses       = schema["statuses"]
    custom_attribs = schema["custom_attribs"]
    headers        = sc.build_headers(custom_attribs)

    meta_ws      = sc.ensure_meta_sheet(spreadsheet)
    meta         = sc.read_meta(meta_ws)
    hierarchical = ac.get_hierarchical_data(con, project_name, folder_types)
    summary      = {}

    for ft in folder_types:
        log.info("Checking %s...", ft)
        desired_rows = hierarchical.get(ft, [])

        # ------------------------------------------------------------------
        # Checksum of pure AYON data (before any snapshot columns are added).
        # If identical to last cycle, skip the entire sheet rewrite.
        # ------------------------------------------------------------------
        ayon_checksum = _checksum(desired_rows)
        if ayon_checksum == meta.get(f"ayon_checksum_{ft}", ""):
            log.info("Push %s: AYON data unchanged -- skipping sheet rewrite.", ft)
            summary[ft] = sum(1 for r in desired_rows if r.get("row_type") in ("Asset", "Task"))
            continue

        log.info("Push %s: AYON data changed -- rewriting sheet.", ft)
        ws = sc.get_or_create_sheet(spreadsheet, ft)

        # Preserve snapshots for rows AYON did not change
        _, existing_by_key = sc.read_rows_by_key(ws)
        for row in desired_rows:
            key      = row.get("row_key", "")
            existing = existing_by_key.get(key)
            if existing:
                if _eq(existing.get("ayon_updated_at",""), row.get("updated_at","")):
                    row["status_snapshot"]   = existing.get("status_snapshot", row["status"])
                    row["sheet_modified_at"] = existing.get("sheet_modified_at", "")
                else:
                    row["status_snapshot"]   = row["status"]
                    row["sheet_modified_at"] = existing.get("sheet_modified_at", "")
            else:
                row["status_snapshot"]   = row["status"]
                row["sheet_modified_at"] = ""
            row["ayon_updated_at"] = row.get("updated_at", "")

        sc.write_sheet(ws, service, headers, desired_rows, status_colors, statuses)
        if roles_config:
            _safe_apply_protections(spreadsheet, service, ws, headers, roles_config)

        data_rows = [r for r in desired_rows if r.get("row_type") in ("Asset", "Task")]
        meta[f"ayon_checksum_{ft}"] = ayon_checksum
        summary[ft] = len(data_rows)

    meta["last_push"] = _now_iso()
    sc.write_meta(meta_ws, meta)
    log.info("Push complete: %s", summary)
    return summary


# ---------------------------------------------------------------------------
# PULL  (Sheet -> AYON)
# ---------------------------------------------------------------------------

def pull(con, spreadsheet, config, schema):
    """Snapshot-based pull: detect sheet edits, write to AYON, update snapshots."""
    project_name    = config["ayon"]["project_name"]
    folder_types    = config["sync"].get("folder_types") or schema["folder_types"]
    custom_attribs  = schema["custom_attribs"]
    conflict_policy = config.get("conflict_policy", "ayon_wins")
    attrib_cols     = [f"attrib_{a['name']}" for a in custom_attribs]
    editable_cols   = EDITABLE_COLS + attrib_cols
    summary         = {}

    for ft in folder_types:
        try:
            ws = spreadsheet.worksheet(ft)
        except Exception:
            log.warning("Tab '%s' not found -- skipping pull.", ft)
            continue

        headers, sheet_rows = sc.read_sheet_data(ws)
        if not sheet_rows:
            summary[ft] = {"updated": 0, "errors": 0}
            continue

        # Fresh AYON data
        ayon_folders = {f["id"]: f for f in ac.get_folders_by_type(con, project_name, ft) if f.get("id")}
        tasks_by_folder = ac.get_tasks_for_folders(con, project_name, list(ayon_folders.keys()))
        ayon_tasks = {}
        for tasks in tasks_by_folder.values():
            for t in tasks:
                ayon_tasks[t["id"]] = t

        updated, errors = 0, 0
        rows_to_patch = []

        for srow in sheet_rows:
            row_type  = srow.get("row_type", "").strip()
            if row_type not in ("Asset", "Task"): continue

            folder_id = srow.get("ayon_folder_id", "").strip()
            task_id   = srow.get("ayon_task_id",   "").strip()
            ayon_data = ayon_folders.get(folder_id) if row_type == "Asset" else ayon_tasks.get(task_id)

            if not ayon_data:
                log.warning("row_key=%s not in AYON -- skipping.", srow.get("row_key"))
                continue

            decision, changes = _row_decision(srow, ayon_data, editable_cols, conflict_policy)

            if decision == "noop":
                continue

            if decision == "ayon_to_sheet":
                patched = dict(srow)
                patched["status"]          = ayon_data.get("status", "")
                patched["assignees"]       = ayon_data.get("assignees", "")
                for col in attrib_cols:
                    patched[col] = ayon_data.get(col, "")
                patched["ayon_updated_at"] = ayon_data.get("updated_at", "")
                patched["status_snapshot"] = ayon_data.get("status", "")
                rows_to_patch.append(patched)
                updated += 1

            elif decision == "sheet_to_ayon":
                ok = False
                if row_type == "Asset" and folder_id:
                    ok = ac.update_folder(con, project_name, folder_id, changes)
                elif row_type == "Task" and task_id:
                    ok = ac.update_task(con, project_name, task_id, changes)
                if ok:
                    patched = dict(srow)
                    if "status" in changes:
                        patched["status_snapshot"] = changes["status"]
                    rows_to_patch.append(patched)
                    updated += 1
                    log.info("Pulled %s %s -> AYON: %s", row_type, srow.get("row_key"), list(changes.keys()))
                else:
                    errors += 1

        if rows_to_patch:
            sc.update_rows_batch(ws, headers, rows_to_patch)

        summary[ft] = {"updated": updated, "errors": errors}
        log.info("Pull %s: %d updated, %d errors", ft, updated, errors)

    return summary


# ---------------------------------------------------------------------------
# SNAPSHOT BACKFILL
# ---------------------------------------------------------------------------

def snapshot_backfill(con, spreadsheet, config, schema):
    """Populate empty status_snapshot and ayon_updated_at for existing rows."""
    log.info("Running snapshot backfill...")
    project_name   = config["ayon"]["project_name"]
    folder_types   = config["sync"].get("folder_types") or schema["folder_types"]
    summary        = {}

    for ft in folder_types:
        try:
            ws = spreadsheet.worksheet(ft)
        except Exception:
            continue

        sheet_headers, sheet_rows = sc.read_sheet_data(ws)
        if not sheet_rows: continue

        ayon_folders = {f["id"]: f for f in ac.get_folders_by_type(con, project_name, ft) if f.get("id")}
        tasks_by_folder = ac.get_tasks_for_folders(con, project_name, list(ayon_folders.keys()))
        ayon_tasks = {}
        for tasks in tasks_by_folder.values():
            for t in tasks: ayon_tasks[t["id"]] = t

        patched, filled = [], 0
        for srow in sheet_rows:
            row_type = srow.get("row_type","").strip()
            if row_type not in ("Asset","Task"): continue
            if srow.get("status_snapshot","").strip() and srow.get("ayon_updated_at","").strip():
                continue

            folder_id = srow.get("ayon_folder_id","").strip()
            task_id   = srow.get("ayon_task_id","").strip()
            ayon_data = ayon_folders.get(folder_id) if row_type == "Asset" else ayon_tasks.get(task_id)

            p = dict(srow)
            if not srow.get("status_snapshot","").strip():
                p["status_snapshot"] = srow.get("status","")
            if not srow.get("ayon_updated_at","").strip() and ayon_data:
                p["ayon_updated_at"] = ayon_data.get("updated_at","")
            patched.append(p)
            filled += 1

        if patched:
            sc.update_rows_batch(ws, sheet_headers, patched)
        summary[ft] = filled
        log.info("Backfill %s: %d rows", ft, filled)

    log.info("Backfill complete: %s", summary)
    return summary


# ---------------------------------------------------------------------------
# SYNC / WATCH
# ---------------------------------------------------------------------------

def sync(con, spreadsheet, service, config, schema):
    log.info("=== Bidirectional sync started ===")
    pull_summary = pull(con, spreadsheet, config, schema)
    push_summary = push(con, spreadsheet, service, config, schema)
    log.info("=== Sync done -- pull: %s | push: %s ===", pull_summary, push_summary)
    return {"pull": pull_summary, "push": push_summary}


def watch(con, spreadsheet, service, config, schema, interval=None):
    interval = interval or config["sync"].get("watch_interval", 120)
    log.info("Watch: syncing every %ds. Ctrl+C to stop.", interval)
    cycle = 0
    consecutive_errors = 0

    while True:
        cycle += 1
        start = time.monotonic()
        log.info("--- Cycle #%d ---", cycle)
        try:
            result   = sync(con, spreadsheet, service, config, schema)
            elapsed  = time.monotonic() - start
            total_push = sum(result["push"].values())
            total_pull = sum(v["updated"] for v in result["pull"].values() if isinstance(v, dict))
            print(f"[{_now_iso()}] Cycle #{cycle} -- AYON->Sheet: {total_push} | Sheet->AYON: {total_pull} | {elapsed:.1f}s")
            consecutive_errors = 0

        except KeyboardInterrupt:
            log.info("Watch stopped."); break

        except Exception as exc:
            consecutive_errors += 1
            err_str = str(exc)
            if "429" in err_str or "RATE_LIMIT" in err_str:
                # Exponential backoff on rate-limit: 60, 120, 240s
                wait = min(60 * (2 ** (consecutive_errors - 1)), 300)
                log.warning("Rate limit hit (cycle #%d). Waiting %ds before next cycle...", cycle, wait)
                try:
                    time.sleep(wait)
                except KeyboardInterrupt:
                    log.info("Watch stopped."); break
                continue
            else:
                log.error("Cycle #%d failed: %s", cycle, exc, exc_info=True)

        sleep_for = max(0, interval - (time.monotonic() - start))
        try: time.sleep(sleep_for)
        except KeyboardInterrupt: log.info("Watch stopped."); break
