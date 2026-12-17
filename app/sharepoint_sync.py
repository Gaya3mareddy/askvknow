"""Scheduled SharePoint sync: document folders and HR Excel/CSV files.

What it does
  - documents: every supported file (PDF, Word, .txt, .md) in a SharePoint folder (and up to 3 levels of
    subfolders) becomes a knowledge document with the permissions chosen for that folder. Changed files are
    re-read (new version), new files are added, and files deleted from SharePoint are switched off in AskVKnow.
  - employees / leave_balances / holidays: one Excel or CSV file that HR keeps up to date in SharePoint.
    When the file changes it is re-imported with the same row checks as a manual import; if any row is wrong,
    nothing is saved and the error is shown on the admin page.

How it runs
  - cron-job.org calls POST /api/v1/jobs/sync once a night with the header X-Sync-Token: <SYNC_TOKEN>.
    The work runs in the background (Render free plan friendly) and results appear in Admin > SharePoint sync.
  - Admins can also press "Sync now".

Access
  - Uses an application token for the AskVKnow API app registration (client credentials), because nobody is
    signed in at night. Needs ENTRA_API_CLIENT_SECRET and the Microsoft Graph *application* permission
    Sites.Read.All (or Sites.Selected with the HR site granted) with admin consent.
"""
from __future__ import annotations

import base64
import logging
import threading
from dataclasses import dataclass, field

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import hr_import, knowledge
from .config import get_settings
from .models import KnowledgeSource, SyncSource, utcnow

log = logging.getLogger("askvknow.sync")
GRAPH = "https://graph.microsoft.com/v1.0"
KINDS = ("documents", "employees", "leave_balances", "holidays")
_lock = threading.Lock()


class SyncError(Exception):
    pass


# --------------------------------------------------------------------------- Graph client (patched in tests)
def configured() -> bool:
    s = get_settings()
    return bool(s.tenant_id and s.api_client_id and s.api_client_secret)


def app_token() -> str:
    if not configured():
        raise SyncError("SharePoint sync needs ENTRA_API_CLIENT_SECRET on the AskVKnow API app (see DEPLOY.md 9B)")
    from . import graph
    result = graph._client().acquire_token_for_client(scopes=["https://graph.microsoft.com/.default"])
    if "access_token" not in result:
        raise SyncError(f"Couldn't get an app token: {result.get('error_description', result.get('error', ''))[:300]}")
    return result["access_token"]


def _get(token: str, url: str, *, raw: bool = False):
    r = httpx.get(url if url.startswith("http") else GRAPH + url, headers={"Authorization": f"Bearer {token}"},
                  timeout=60, follow_redirects=True)
    if r.status_code in (401, 403):
        raise SyncError("SharePoint refused access (403). Grant the API app the Graph application permission "
                        "Sites.Read.All (admin consent) or give it access to this site.")
    if r.status_code == 404:
        raise SyncError("SharePoint item not found (moved, deleted or the link is wrong)")
    if r.status_code >= 400:
        raise SyncError(f"Graph {r.status_code}: {r.text[:200]}")
    return r.content if raw else r.json()


def resolve(token: str, share_url: str) -> dict:
    share_id = "u!" + base64.urlsafe_b64encode(share_url.strip().encode()).decode().rstrip("=")
    it = _get(token, f"/shares/{share_id}/driveItem?$select=id,name,eTag,folder,file,parentReference,webUrl")
    return {"drive_id": it["parentReference"]["driveId"], "item_id": it["id"], "name": it.get("name", ""),
            "is_folder": "folder" in it, "etag": it.get("eTag", ""), "web_url": it.get("webUrl", share_url)}


def item(token: str, drive_id: str, item_id: str) -> dict:
    it = _get(token, f"/drives/{drive_id}/items/{item_id}?$select=id,name,eTag,file,size,webUrl")
    return {"id": it["id"], "name": it.get("name", ""), "etag": it.get("eTag", ""), "size": it.get("size", 0),
            "web_url": it.get("webUrl", "")}


def list_files(token: str, drive_id: str, folder_id: str, depth: int = 3) -> list[dict]:
    """Files under a folder, including subfolders up to `depth` levels."""
    out, queue = [], [(folder_id, "", 0)]
    limit = get_settings().sync_max_files
    while queue:
        fid, prefix, level = queue.pop(0)
        url = f"/drives/{drive_id}/items/{fid}/children?$select=id,name,eTag,file,folder,size,webUrl&$top=200"
        while url:
            page = _get(token, url)
            for it in page.get("value", []):
                if "folder" in it and level < depth:
                    queue.append((it["id"], f"{prefix}{it['name']}/", level + 1))
                elif "file" in it:
                    out.append({"id": it["id"], "name": it["name"], "path": prefix + it["name"],
                                "etag": it.get("eTag", ""), "size": it.get("size", 0), "web_url": it.get("webUrl", "")})
                    if len(out) >= limit:
                        return out
            url = page.get("@odata.nextLink")
    return out


def download(token: str, drive_id: str, item_id: str) -> bytes:
    return _get(token, f"/drives/{drive_id}/items/{item_id}/content", raw=True)


# --------------------------------------------------------------------------- runs
@dataclass
class RunResult:
    status: str = "ok"
    added: int = 0
    updated: int = 0
    unchanged: int = 0
    disabled: int = 0
    skipped: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    detail: str = ""

    def summary(self) -> str:
        if self.detail:
            return self.detail
        parts = [f"{self.added} added", f"{self.updated} updated", f"{self.unchanged} unchanged"]
        if self.disabled:
            parts.append(f"{self.disabled} switched off (removed from SharePoint)")
        if self.skipped:
            parts.append(f"{len(self.skipped)} skipped: " + "; ".join(self.skipped[:5]))
        if self.errors:
            parts.append(f"{len(self.errors)} failed: " + "; ".join(self.errors[:5]))
        return ", ".join(parts)


def _title(path: str) -> str:
    stem = path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    return stem.replace("_", " ").replace("-", " ").strip()[:200] or "Untitled document"


def _sync_documents(db: Session, src: SyncSource, token: str) -> RunResult:
    res = RunResult()
    files = list_files(token, src.drive_id, src.item_id)
    max_bytes = get_settings().max_upload_mb * 1024 * 1024
    existing = {k.remote_id: k for k in db.scalars(select(KnowledgeSource).where(KnowledgeSource.sync_source_id == src.id))}
    seen = set()
    for f in files:
        if not f["name"].lower().endswith(knowledge.SUPPORTED_EXTENSIONS):
            continue
        seen.add(f["id"])
        doc = existing.get(f["id"])
        if doc is not None and doc.remote_etag == f["etag"] and doc.enabled:
            res.unchanged += 1
            continue
        if f["size"] > max_bytes:
            res.skipped.append(f"{f['path']} is larger than {get_settings().max_upload_mb} MB")
            continue
        try:
            text = knowledge.extract_text(f["name"], download(token, src.drive_id, f["id"]))
            if doc is None:
                doc = knowledge.ingest(db, title=_title(f["path"]), text=text, classification=src.classification,
                                       allowed_roles=src.allowed_roles, allowed_departments=src.allowed_departments,
                                       source_type="sharepoint", uri=f["web_url"] or src.share_url,
                                       owner=f"SharePoint sync: {src.name}")
                doc.sync_source_id, doc.remote_id = src.id, f["id"]
                res.added += 1
            else:
                knowledge.ingest(db, title=doc.title, text=text, source=doc)
                doc.enabled = True
                res.updated += 1
            doc.remote_etag = f["etag"]
            db.commit()
        except Exception as exc:  # noqa: BLE001 - one bad file must not stop the folder
            db.rollback()
            res.errors.append(f"{f['path']}: {str(exc)[:150]}")
    for rid, doc in existing.items():
        if rid not in seen and doc.enabled:
            doc.enabled = False
            doc.flagged = (doc.flagged + "\n" if doc.flagged else "") + "Removed from SharePoint; switched off by sync"
            res.disabled += 1
    # documents now follow the folder's current permissions
    for doc in db.scalars(select(KnowledgeSource).where(KnowledgeSource.sync_source_id == src.id)):
        doc.classification, doc.allowed_roles = src.classification, src.allowed_roles
        doc.allowed_departments = src.allowed_departments
    db.commit()
    if res.errors and not (res.added or res.updated or res.unchanged):
        res.status = "error"
    return res


def _sync_hr_file(db: Session, src: SyncSource, token: str, force: bool) -> RunResult:
    meta = item(token, src.drive_id, src.item_id)
    if not force and meta["etag"] and meta["etag"] == src.last_etag:
        return RunResult(status="unchanged", detail="File unchanged since the last import")
    data = download(token, src.drive_id, src.item_id)
    out = hr_import.run(db, src.kind, meta["name"], data, dry_run=False, deactivate_missing=src.deactivate_missing,
                        protect_email=src.created_by)
    if not out["valid"]:
        first = "; ".join(f"row {e['row']}: {e['error']}" for e in out["errors"][:5])
        return RunResult(status="error", detail=f"Nothing imported - {len(out['errors'])} problem(s): {first}")
    src.last_etag = meta["etag"]
    res = RunResult(added=out["created"], updated=out["updated"], disabled=out["deactivated"])
    res.detail = (f"{out['rows']} rows: {out['created']} added, {out['updated']} updated"
                  + (f", {out['deactivated']} deactivated" if out["deactivated"] else ""))
    return res


def run_one(db: Session, src: SyncSource, *, token: str | None = None, force: bool = False) -> dict:
    try:
        token = token or app_token()
        if not src.drive_id:
            info = resolve(token, src.share_url)
            if src.kind == "documents" and not info["is_folder"]:
                raise SyncError("This link is a file; document sync needs a folder link")
            if src.kind != "documents" and info["is_folder"]:
                raise SyncError("This link is a folder; HR import needs a link to one Excel or CSV file")
            src.drive_id, src.item_id = info["drive_id"], info["item_id"]
        res = _sync_documents(db, src, token) if src.kind == "documents" else _sync_hr_file(db, src, token, force)
    except Exception as exc:  # noqa: BLE001 - show any failure on the admin page
        db.rollback()
        log.warning("Sync %s failed: %s", src.name, exc)
        res = RunResult(status="error", detail=str(exc)[:500])
    src = db.merge(src)
    src.last_run_at, src.last_status, src.last_detail = utcnow(), res.status, res.summary()
    db.commit()
    from . import audit
    audit.record(db, action=f"sync.{src.kind}", decision="allow" if res.status != "error" else "error",
                 resource=f"sync:{src.id}", detail={"name": src.name, "status": res.status, "summary": src.last_detail})
    return {"id": src.id, "name": src.name, "status": res.status, "detail": src.last_detail}


def run_all(db: Session, *, force: bool = False) -> list[dict]:
    """Run every enabled source. HR files first in dependency order, then document folders."""
    if not _lock.acquire(blocking=False):
        return [{"status": "busy", "detail": "A sync is already running"}]
    try:
        order = {"employees": 0, "leave_balances": 1, "holidays": 2, "documents": 3}
        sources = sorted(db.scalars(select(SyncSource).where(SyncSource.enabled.is_(True))),
                         key=lambda s: (order.get(s.kind, 9), s.id))
        if not sources:
            return []
        try:
            token = app_token()
        except SyncError as exc:
            return [_fail(db, s, str(exc)) for s in sources]
        results = [run_one(db, s, token=token, force=force) for s in sources]
        if any(r["status"] == "ok" for r in results):
            try:
                knowledge.reindex(db)  # vectors for new documents when smart search is on
            except Exception:  # noqa: BLE001
                log.exception("Reindex after sync failed")
        return results
    finally:
        _lock.release()


def _fail(db: Session, src: SyncSource, msg: str) -> dict:
    src.last_run_at, src.last_status, src.last_detail = utcnow(), "error", msg[:500]
    db.commit()
    return {"id": src.id, "name": src.name, "status": "error", "detail": msg}


def run_in_background(force: bool = False) -> bool:
    """Start run_all in a thread (cron-job.org waits at most 30 s). Returns False if one is already running."""
    if _lock.locked():
        return False
    from .db import SessionLocal

    def work():
        with SessionLocal() as db:
            run_all(db, force=force)

    threading.Thread(target=work, name="askvknow-sync", daemon=True).start()
    return True
