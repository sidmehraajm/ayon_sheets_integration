"""ayon_connector.py -- All AYON API calls for the sync tool."""
from __future__ import annotations
import logging
from datetime import datetime
from typing import Any
import ayon_api

log = logging.getLogger(__name__)

def connect(server_url, api_key):
    con = ayon_api.ServerAPI(server_url, api_key)
    if hasattr(con, "validate_server_api"):
        try: con.validate_server_api()
        except Exception as exc: log.debug("validate_server_api skipped: %s", exc)
    log.info("Connected to AYON: %s", server_url)
    return con

def get_project_schema(con, project_name):
    project = con.get_project(project_name)
    if not project:
        raise ValueError(f"Project '{project_name}' not found.")
    folder_types  = [ft["name"] for ft in project.get("folderTypes", [])]
    task_types    = [tt["name"] for tt in project.get("taskTypes", [])]
    statuses      = [s["name"]  for s in project.get("statuses", [])]
    all_attribs   = list(con.get_attributes_schema().get("attributes", []))
    custom_attribs = [
        {"name": a["name"], "type": a.get("data",{}).get("type","string"),
         "title": a.get("data",{}).get("title", a["name"]), "scope": a.get("scope",[])}
        for a in all_attribs
        if "folder" in a.get("scope",[]) or "task" in a.get("scope",[])
    ]
    log.debug("Schema: %d folder types, %d statuses, %d attribs",
              len(folder_types), len(statuses), len(custom_attribs))
    return {"folder_types": folder_types, "task_types": task_types,
            "statuses": statuses, "custom_attribs": custom_attribs}

def get_folders_by_type(con, project_name, folder_type=None):
    fields = ["id","name","path","status","folderType","parentId","attrib","updatedAt"]
    kwargs = {"project_name": project_name, "fields": fields}
    if folder_type:
        kwargs["folder_types"] = [folder_type]
    folders = []
    for f in con.get_folders(**kwargs):
        flat = {
            "id": f.get("id"), "name": f.get("name"), "path": f.get("path"),
            "status": f.get("status") or "", "folder_type": f.get("folderType"),
            "parent_id": f.get("parentId"), "updated_at": f.get("updatedAt") or "",
        }
        for k, v in (f.get("attrib") or {}).items():
            flat[f"attrib_{k}"] = _format_value(v)
        folders.append(flat)
    folders.sort(key=lambda f: (f.get("name") or "").lower())
    log.debug("Fetched %d folders (type=%s)", len(folders), folder_type or "all")
    return folders

def get_tasks_for_folders(con, project_name, folder_ids):
    if not folder_ids:
        return {}
    fields = ["id","name","status","taskType","folderId","assignees","attrib","updatedAt"]
    tasks_by_folder = {}
    for t in con.get_tasks(project_name=project_name, folder_ids=folder_ids, fields=fields):
        flat = {
            "id": t.get("id"), "name": t.get("name"),
            "status": t.get("status") or "", "task_type": t.get("taskType") or "",
            "folder_id": t.get("folderId"),
            "assignees": ", ".join(t.get("assignees") or []),
            "updated_at": t.get("updatedAt") or "",
        }
        for k, v in (t.get("attrib") or {}).items():
            flat[f"attrib_{k}"] = _format_value(v)
        fid = t.get("folderId")
        tasks_by_folder.setdefault(fid, []).append(flat)
    for tasks in tasks_by_folder.values():
        tasks.sort(key=lambda t: ((t.get("task_type") or "").lower(), (t.get("name") or "").lower()))
    return tasks_by_folder

def get_hierarchical_data(con, project_name, folder_types):
    result = {}
    for ft in folder_types:
        folders   = get_folders_by_type(con, project_name, ft)
        fids      = [f["id"] for f in folders if f.get("id")]
        tasks_map = get_tasks_for_folders(con, project_name, fids)
        rows = []
        for folder in folders:
            fid = folder["id"]
            asset_row = {
                "row_type": "Asset", "name": folder["name"],
                "type": folder.get("folder_type") or ft,
                "status": folder["status"], "assignees": "",
                "updated_at": folder["updated_at"],
                "row_key": f"folder_{fid}", "ayon_folder_id": fid, "ayon_task_id": "",
                "status_snapshot": "", "sheet_modified_at": "",
            }
            for k, v in folder.items():
                if k.startswith("attrib_"): asset_row[k] = v
            rows.append(asset_row)
            for task in tasks_map.get(fid, []):
                task_row = {
                    "row_type": "Task", "name": "    " + (task["name"] or ""),
                    "type": task["task_type"], "status": task["status"],
                    "assignees": task["assignees"], "updated_at": task["updated_at"],
                    "row_key": f"task_{task['id']}", "ayon_folder_id": fid,
                    "ayon_task_id": task["id"], "status_snapshot": "", "sheet_modified_at": "",
                }
                for k, v in task.items():
                    if k.startswith("attrib_"): task_row[k] = v
                rows.append(task_row)
            rows.append({
                "row_type": "---", "name": "", "type": "", "status": "", "assignees": "",
                "updated_at": "", "row_key": f"sep_{fid}",
                "ayon_folder_id": "", "ayon_task_id": "",
                "status_snapshot": "", "sheet_modified_at": "",
            })
        result[ft] = rows
        data_rows = sum(1 for r in rows if r["row_type"] in ("Asset","Task"))
        log.info("Hierarchical: %s -> %d entities, %d rows", ft, data_rows, len(rows))
    return result

def update_folder(con, project_name, folder_id, changes):
    try:
        payload, attrib_payload = {}, {}
        for key, value in changes.items():
            if key == "status": payload["status"] = value
            elif key == "assignees":
                payload["assignees"] = [a.strip() for a in value.split(",") if a.strip()]
            elif key.startswith("attrib_"):
                attrib_payload[key[7:]] = _parse_value(value)
        if attrib_payload: payload["attrib"] = attrib_payload
        if payload:
            con.update_folder(project_name, folder_id, **payload)
            log.info("Updated folder %s: %s", folder_id, list(payload.keys()))
        return True
    except Exception as exc:
        log.error("Failed to update folder %s: %s", folder_id, exc)
        return False

def update_task(con, project_name, task_id, changes):
    try:
        payload, attrib_payload = {}, {}
        for key, value in changes.items():
            if key == "status": payload["status"] = value
            elif key == "assignees":
                payload["assignees"] = [a.strip() for a in value.split(",") if a.strip()]
            elif key.startswith("attrib_"):
                attrib_payload[key[7:]] = _parse_value(value)
        if attrib_payload: payload["attrib"] = attrib_payload
        if payload:
            con.update_task(project_name, task_id, **payload)
            log.info("Updated task %s: %s", task_id, list(payload.keys()))
        return True
    except Exception as exc:
        log.error("Failed to update task %s: %s", task_id, exc)
        return False

def _format_value(v):
    if v is None: return ""
    if isinstance(v, list): return ", ".join(str(i) for i in v)
    if isinstance(v, datetime): return v.strftime("%Y-%m-%d")
    return str(v)

def _parse_value(v):
    if v == "": return None
    for fmt in ("%Y-%m-%d","%d/%m/%Y","%m/%d/%Y"):
        try: return datetime.strptime(v, fmt).strftime("%Y-%m-%d")
        except ValueError: pass
    try: return int(v)
    except ValueError: pass
    try: return float(v)
    except ValueError: pass
    return v
