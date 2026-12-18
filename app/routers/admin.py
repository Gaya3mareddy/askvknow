"""Admin configuration API (used by admin_ui/index.html).

Access requires the Entra app role AskVKnow.Admin (configuration) or AskVKnow.HR
(escalations and audit, read-only for audit). Every change is audited.
"""
from __future__ import annotations

import base64
import csv
import io
import re

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import audit, graph, hr_import, knowledge, sharepoint_sync
from ..hr_service import dataset_label as hr_dataset_label
from ..auth import Principal, key_provider, require_role
from ..config import get_settings
from ..db import get_db
from ..models import (AccessPolicy, AuditLog, Contact, Employee, Escalation, KnowledgeSource, Location,
                      OnboardingTask, RestrictedTopic, SyncSource)
from ..rbac import RESOURCES, SCOPE_RANK

router = APIRouter(prefix="/admin/api", tags=["admin"])
admin_only = require_role("admin")
hr_or_admin = require_role("admin", "hr")
ROLES = {"employee", "manager", "hr", "it", "admin"}


def _log(db, p, action, resource, detail=None):
    audit.record(db, action=f"admin.{action}", decision="allow", principal=p, resource=resource, detail=detail or {})


@router.get("/me")
def whoami(p: Principal = Depends(hr_or_admin)):
    return {"name": p.name, "email": p.email, "roles": sorted(p.roles)}


# ------------------------------------------------------------------ knowledge sources
class SourceUpdate(BaseModel):
    title: str | None = Field(None, max_length=200)
    classification: str | None = Field(None, pattern="^(public|internal|confidential|restricted)$")
    allowed_roles: str | None = Field(None, max_length=200)
    allowed_departments: str | None = Field(None, max_length=300)
    enabled: bool | None = None
    uri: str | None = Field(None, max_length=500)


def _roles_ok(csv_roles: str) -> str:
    roles = {r.strip().lower() for r in csv_roles.split(",") if r.strip()}
    if not roles or roles - ROLES:
        raise HTTPException(422, f"allowed_roles must be from {sorted(ROLES)}")
    return ",".join(sorted(roles))


def _source_out(s: KnowledgeSource) -> dict:
    return {"id": s.id, "title": s.title, "source_type": s.source_type, "uri": s.uri, "classification": s.classification,
            "allowed_roles": s.allowed_roles, "allowed_departments": s.allowed_departments, "enabled": s.enabled,
            "version": s.version, "owner": s.owner, "flagged": s.flagged, "chunks": len(s.chunks),
            "updated_at": s.updated_at.isoformat() if s.updated_at else None}


@router.get("/knowledge")
def list_sources(p: Principal = Depends(admin_only), db: Session = Depends(get_db)):
    return [_source_out(s) for s in db.scalars(select(KnowledgeSource).order_by(KnowledgeSource.title))]


def _max_bytes() -> int:
    return get_settings().max_upload_mb * 1024 * 1024


def _title_from(filename: str) -> str:
    stem = re.sub(r"\.[^.]+$", "", filename.rsplit("/", 1)[-1].rsplit("\\", 1)[-1])
    return re.sub(r"[_-]+", " ", stem).strip()[:200] or "Untitled document"


def _ingest_file(db: Session, p: Principal, filename: str, data: bytes, *, title: str, classification: str,
                 allowed_roles: str, allowed_departments: str, uri: str, replace: bool, applies_to_branches: str = "",
                 effective_date: str = "") -> KnowledgeSource:
    if len(data) > _max_bytes():
        raise ValueError(f"File is larger than {get_settings().max_upload_mb} MB")
    text = knowledge.extract_text(filename, data)
    existing = db.scalar(select(KnowledgeSource).where(KnowledgeSource.title == title)) if replace else None
    from datetime import date as _date
    eff = _date.fromisoformat(effective_date) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", effective_date or "") else None
    if existing is not None:  # same title -> new version of that document, keeps its permissions
        src = knowledge.ingest(db, title=title, text=text, source=existing)
        if eff:
            src.effective_date = eff
            db.commit()
        return src
    return knowledge.ingest(db, title=title, text=text, classification=classification,
                            allowed_roles=allowed_roles, allowed_departments=allowed_departments,
                            uri=uri or f"kb://upload/{filename}", owner=p.email,
                            applies_to_branches=applies_to_branches.upper().replace(" ", ""), effective_date=eff)


@router.post("/knowledge/upload")
async def upload_source(file: UploadFile = File(...), title: str = Form(""), classification: str = Form("internal"),
                        allowed_roles: str = Form("employee"), allowed_departments: str = Form(""),
                        uri: str = Form(""), applies_to_branches: str = Form(""), effective_date: str = Form(""),
                        p: Principal = Depends(admin_only), db: Session = Depends(get_db)):
    data = await file.read()
    if len(data) > _max_bytes():
        raise HTTPException(413, f"Max {get_settings().max_upload_mb} MB")
    title = title.strip() or _title_from(file.filename or "")
    try:
        src = _ingest_file(db, p, file.filename or "", data, title=title, classification=classification,
                           allowed_roles=_roles_ok(allowed_roles), allowed_departments=allowed_departments,
                           uri=uri, replace=False, applies_to_branches=applies_to_branches, effective_date=effective_date)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(422, str(exc)) from exc
    _log(db, p, "knowledge.upload", f"source:{src.id}", {"title": title, "classification": classification,
                                                         "flags": src.flagged})
    return _source_out(src)


MAX_FILES_PER_BATCH = 20


@router.post("/knowledge/upload-many")
async def upload_many(files: list[UploadFile] = File(...), classification: str = Form("internal"),
                      allowed_roles: str = Form("employee"), allowed_departments: str = Form(""),
                      replace_existing: bool = Form(True), applies_to_branches: str = Form(""),
                      effective_date: str = Form(""), p: Principal = Depends(admin_only),
                      db: Session = Depends(get_db)):
    """Upload up to 20 files at once. Each file's name becomes its title; a file whose title already exists
    replaces that document (new version) when replace_existing is on. One bad file doesn't stop the rest."""
    if len(files) > MAX_FILES_PER_BATCH:
        raise HTTPException(413, f"Upload at most {MAX_FILES_PER_BATCH} files at a time")
    roles = _roles_ok(allowed_roles)
    if classification not in knowledge.CLASSIFICATIONS:
        raise HTTPException(422, "invalid classification")
    results = []
    for f in files:
        name = f.filename or "file"
        data = await f.read()
        try:
            src = _ingest_file(db, p, name, data, title=_title_from(name), classification=classification,
                               allowed_roles=roles, allowed_departments=allowed_departments, uri="",
                               replace=replace_existing, applies_to_branches=applies_to_branches,
                               effective_date=effective_date)
            results.append({"file": name, "ok": True, "id": src.id, "title": src.title, "version": src.version,
                            "chunks": len(src.chunks), "flagged": bool(src.flagged)})
        except Exception as exc:  # noqa: BLE001 - report per file
            db.rollback()
            results.append({"file": name, "ok": False, "error": str(exc)[:300]})
    ok = [r for r in results if r["ok"]]
    _log(db, p, "knowledge.upload_many", "knowledge", {"files": len(files), "ok": len(ok),
                                                     "titles": [r["title"] for r in ok]})
    return {"uploaded": len(ok), "failed": len(results) - len(ok), "results": results}


@router.get("/knowledge/index")
def index_status(p: Principal = Depends(admin_only), db: Session = Depends(get_db)):
    return knowledge.index_status(db)


@router.post("/knowledge/reindex")
def reindex(p: Principal = Depends(admin_only), db: Session = Depends(get_db)):
    """Build smart-search vectors for chunks that don't have one yet (200 per call; call until remaining = 0)."""
    out = knowledge.reindex(db)
    _log(db, p, "knowledge.reindex", "knowledge", out)
    return out


class SharePointImport(BaseModel):
    share_url: str = Field(..., max_length=1000, pattern=r"^https://[^/]+\.sharepoint\.com/")
    title: str = Field(..., max_length=200)
    classification: str = Field("internal", pattern="^(public|internal|confidential|restricted)$")
    allowed_roles: str = "employee"
    allowed_departments: str = ""


@router.post("/knowledge/sharepoint")
def import_sharepoint(body: SharePointImport, p: Principal = Depends(admin_only), db: Session = Depends(get_db)):
    """Imports one approved file from SharePoint using the ADMIN's own delegated access
    (OBO). Requires delegated Graph permission Files.Read.All on the API app."""
    if not get_settings().api_client_secret:
        raise HTTPException(400, "SharePoint import needs ENTRA_API_CLIENT_SECRET (OBO). See DEPLOY.md.")
    result = graph._client().acquire_token_on_behalf_of(p.raw_token, ["https://graph.microsoft.com/Files.Read.All"])
    if "access_token" not in result:
        raise HTTPException(502, f"Could not get a Graph token: {result.get('error_description', '')[:300]}")
    token = result["access_token"]
    share_id = "u!" + base64.urlsafe_b64encode(body.share_url.encode()).decode().rstrip("=")
    h = {"Authorization": f"Bearer {token}"}
    meta = httpx.get(f"https://graph.microsoft.com/v1.0/shares/{share_id}/driveItem", headers=h, timeout=15)
    if meta.status_code >= 400:
        raise HTTPException(502, f"Graph error {meta.status_code}: {meta.text[:200]}")
    name = meta.json().get("name", "file")
    content = httpx.get(f"https://graph.microsoft.com/v1.0/shares/{share_id}/driveItem/content", headers=h,
                        timeout=30, follow_redirects=True)
    if content.status_code >= 400:
        raise HTTPException(502, f"Graph error {content.status_code}")
    try:
        text = knowledge.extract_text(name, content.content)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    src = knowledge.ingest(db, title=body.title, text=text, classification=body.classification,
                           allowed_roles=_roles_ok(body.allowed_roles), allowed_departments=body.allowed_departments,
                           source_type="sharepoint", uri=body.share_url, owner=p.email)
    _log(db, p, "knowledge.sharepoint_import", f"source:{src.id}", {"url": body.share_url})
    return _source_out(src)


@router.patch("/knowledge/{source_id}")
def update_source(source_id: int, body: SourceUpdate, p: Principal = Depends(admin_only), db: Session = Depends(get_db)):
    s = db.get(KnowledgeSource, source_id)
    if not s:
        raise HTTPException(404)
    changes = body.model_dump(exclude_none=True)
    if "allowed_roles" in changes:
        changes["allowed_roles"] = _roles_ok(changes["allowed_roles"])
    for k, v in changes.items():
        setattr(s, k, v)
    db.commit()
    _log(db, p, "knowledge.update", f"source:{s.id}", changes)
    return _source_out(s)


@router.delete("/knowledge/{source_id}")
def delete_source(source_id: int, p: Principal = Depends(admin_only), db: Session = Depends(get_db)):
    s = db.get(KnowledgeSource, source_id)
    if not s:
        raise HTTPException(404)
    title = s.title
    db.delete(s)
    db.commit()
    _log(db, p, "knowledge.delete", f"source:{source_id}", {"title": title})
    return {"deleted": source_id}


# ------------------------------------------------------------------ access policies
class PolicyIn(BaseModel):
    resource: str
    role: str
    scope: str
    effect: str = Field("allow", pattern="^(allow|deny)$")
    description: str = ""
    enabled: bool = True


@router.get("/policies")
def list_policies(p: Principal = Depends(admin_only), db: Session = Depends(get_db)):
    rows = db.scalars(select(AccessPolicy).order_by(AccessPolicy.resource, AccessPolicy.role)).all()
    return {"resources": RESOURCES, "scopes": list(SCOPE_RANK), "roles": sorted(ROLES),
            "policies": [{"id": r.id, "resource": r.resource, "role": r.role, "scope": r.scope, "effect": r.effect,
                          "description": r.description, "enabled": r.enabled} for r in rows]}


@router.post("/policies")
def create_policy(body: PolicyIn, p: Principal = Depends(admin_only), db: Session = Depends(get_db)):
    if body.resource not in RESOURCES or body.role not in ROLES or body.scope not in SCOPE_RANK:
        raise HTTPException(422, "Invalid resource, role or scope")
    if body.effect == "allow" and body.role == "employee" and body.scope not in ("self", "all") \
            and body.resource != "employee.directory":
        raise HTTPException(422, "Refused: would let ordinary employees read colleagues' personal HR data")
    if body.effect == "allow" and body.scope == "all" and body.resource != "employee.directory" and body.role in ("employee", "manager"):
        raise HTTPException(422, "Refused: company-wide personal data access is limited to HR/admin roles")
    row = AccessPolicy(**body.model_dump())
    db.add(row)
    db.commit()
    _log(db, p, "policy.create", f"policy:{row.id}", body.model_dump())
    return {"id": row.id}


@router.patch("/policies/{policy_id}")
def toggle_policy(policy_id: int, enabled: bool, p: Principal = Depends(admin_only), db: Session = Depends(get_db)):
    row = db.get(AccessPolicy, policy_id)
    if not row:
        raise HTTPException(404)
    row.enabled = enabled
    db.commit()
    _log(db, p, "policy.toggle", f"policy:{policy_id}", {"enabled": enabled})
    return {"id": policy_id, "enabled": enabled}


# ------------------------------------------------------------------ restricted topics
class TopicIn(BaseModel):
    name: str = Field(..., max_length=120)
    patterns: str = Field(..., max_length=4000)
    action: str = Field("block", pattern="^(block|escalate_hr|escalate_it)$")
    allowed_roles: str = ""
    message: str = Field(..., max_length=1000)
    enabled: bool = True


def _validate_patterns(patterns: str) -> None:
    for line in patterns.splitlines():
        if line.strip():
            try:
                re.compile(line.strip())
            except re.error as exc:
                raise HTTPException(422, f"Invalid pattern '{line.strip()}': {exc}") from exc


@router.get("/topics")
def list_topics(p: Principal = Depends(admin_only), db: Session = Depends(get_db)):
    return [{"id": t.id, "name": t.name, "patterns": t.patterns, "action": t.action, "allowed_roles": t.allowed_roles,
             "message": t.message, "enabled": t.enabled} for t in db.scalars(select(RestrictedTopic))]


@router.post("/topics")
def create_topic(body: TopicIn, p: Principal = Depends(admin_only), db: Session = Depends(get_db)):
    _validate_patterns(body.patterns)
    t = RestrictedTopic(**body.model_dump())
    db.add(t)
    db.commit()
    _log(db, p, "topic.create", f"topic:{t.id}", {"name": body.name})
    return {"id": t.id}


@router.put("/topics/{topic_id}")
def update_topic(topic_id: int, body: TopicIn, p: Principal = Depends(admin_only), db: Session = Depends(get_db)):
    t = db.get(RestrictedTopic, topic_id)
    if not t:
        raise HTTPException(404)
    _validate_patterns(body.patterns)
    for k, v in body.model_dump().items():
        setattr(t, k, v)
    db.commit()
    _log(db, p, "topic.update", f"topic:{t.id}", {"name": body.name, "enabled": body.enabled})
    return {"id": t.id}


# ------------------------------------------------------------------ onboarding info, offices, contacts
class LocationIn(BaseModel):
    address: str | None = None
    laptop_collection_point: str | None = None
    laptop_collection_hours: str | None = None
    it_desk: str | None = None
    reception: str | None = None


@router.get("/onboarding")
def onboarding_info(p: Principal = Depends(admin_only), db: Session = Depends(get_db)):
    locs = db.scalars(select(Location)).all()
    tasks = db.scalars(select(OnboardingTask).where(OnboardingTask.employee_id.is_(None))
                       .order_by(OnboardingTask.day_offset)).all()
    contacts = db.scalars(select(Contact).order_by(Contact.category)).all()
    return {"locations": [{"id": l.id, "name": l.name, "address": l.address, "laptop_collection_point": l.laptop_collection_point,
                           "laptop_collection_hours": l.laptop_collection_hours, "it_desk": l.it_desk,
                           "reception": l.reception} for l in locs],
            "template_tasks": [{"id": t.id, "day": t.day_offset, "title": t.title, "details": t.details,
                                "owner": t.owner} for t in tasks],
            "contacts": [{"id": c.id, "category": c.category, "name": c.name, "email": c.email, "phone": c.phone,
                          "hours": c.hours, "location_id": c.location_id} for c in contacts]}


@router.patch("/locations/{loc_id}")
def update_location(loc_id: int, body: LocationIn, p: Principal = Depends(admin_only), db: Session = Depends(get_db)):
    l = db.get(Location, loc_id)
    if not l:
        raise HTTPException(404)
    changes = body.model_dump(exclude_none=True)
    for k, v in changes.items():
        setattr(l, k, v)
    db.commit()
    _log(db, p, "location.update", f"location:{loc_id}", changes)
    return {"id": loc_id}


class TaskIn(BaseModel):
    day: int = Field(0, ge=0, le=365)
    title: str = Field(..., max_length=200)
    details: str = ""
    owner: str = "HR"


@router.post("/onboarding/tasks")
def add_task(body: TaskIn, p: Principal = Depends(admin_only), db: Session = Depends(get_db)):
    t = OnboardingTask(employee_id=None, day_offset=body.day, title=body.title, details=body.details, owner=body.owner)
    db.add(t)
    db.commit()
    _log(db, p, "onboarding.task_add", f"task:{t.id}", body.model_dump())
    return {"id": t.id}


@router.delete("/onboarding/tasks/{task_id}")
def delete_task(task_id: int, p: Principal = Depends(admin_only), db: Session = Depends(get_db)):
    t = db.get(OnboardingTask, task_id)
    if not t or t.employee_id is not None:
        raise HTTPException(404)
    db.delete(t)
    db.commit()
    _log(db, p, "onboarding.task_delete", f"task:{task_id}")
    return {"deleted": task_id}


class ContactIn(BaseModel):
    category: str = Field(..., max_length=40)
    name: str = Field(..., max_length=120)
    email: str = Field(..., max_length=200)
    phone: str = ""
    hours: str = ""
    location_id: int | None = None


@router.post("/contacts")
def add_contact(body: ContactIn, p: Principal = Depends(admin_only), db: Session = Depends(get_db)):
    c = Contact(**body.model_dump())
    db.add(c)
    db.commit()
    _log(db, p, "contact.add", f"contact:{c.id}", body.model_dump())
    return {"id": c.id}


# ------------------------------------------------------------------ employees (linking to Entra accounts)
@router.get("/employees")
def list_employees(p: Principal = Depends(admin_only), db: Session = Depends(get_db)):
    return [{"emp_code": e.emp_code, "name": e.full_name, "email": e.email, "designation": e.designation,
             "department": e.department.name, "linked_to_entra": bool(e.entra_oid), "active": e.is_active}
            for e in db.scalars(select(Employee).order_by(Employee.emp_code))]


class LinkIn(BaseModel):
    email: str = Field(..., max_length=200, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@router.post("/employees/{emp_code}/link")
def link_employee(emp_code: str, body: LinkIn, p: Principal = Depends(admin_only), db: Session = Depends(get_db)):
    e = db.scalar(select(Employee).where(Employee.emp_code == emp_code))
    if not e:
        raise HTTPException(404)
    e.email, e.entra_oid = body.email.lower(), None  # rebinds on that user's next sign-in
    db.commit()
    _log(db, p, "employee.link", f"employee:{emp_code}", {"email": body.email})
    return {"emp_code": emp_code, "email": e.email}


# ------------------------------------------------------------------ audit & escalations
@router.get("/audit")
def list_audit(limit: int = 200, decision: str | None = None, actor: str | None = None,
               p: Principal = Depends(hr_or_admin), db: Session = Depends(get_db)):
    q = select(AuditLog).order_by(AuditLog.id.desc()).limit(min(limit, 1000))
    if decision:
        q = q.where(AuditLog.decision == decision)
    if actor:
        q = q.where(AuditLog.actor_email.ilike(f"%{actor}%"))
    audit.record(db, action="admin.audit_view", decision="allow", principal=p)
    return [{"id": r.id, "ts": r.ts.isoformat() if r.ts else None, "actor": r.actor_email, "channel": r.channel,
             "action": r.action, "resource": r.resource, "decision": r.decision, "reason": r.reason,
             "detail": r.detail} for r in db.scalars(q)]


@router.get("/audit/verify")
def verify_audit(p: Principal = Depends(hr_or_admin), db: Session = Depends(get_db)):
    return audit.verify_chain(db)


@router.get("/audit/export.csv")
def export_audit(p: Principal = Depends(admin_only), db: Session = Depends(get_db)):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["id", "ts", "actor", "channel", "action", "resource", "decision", "reason", "detail", "hash"])
    for r in db.scalars(select(AuditLog).order_by(AuditLog.id)):
        w.writerow([r.id, r.ts, r.actor_email, r.channel, r.action, r.resource, r.decision, r.reason, r.detail, r.hash])
    _log(db, p, "audit.export", "audit")
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": "attachment; filename=askvknow-audit.csv"})


@router.get("/escalations")
def list_escalations(p: Principal = Depends(hr_or_admin), db: Session = Depends(get_db)):
    rows = db.scalars(select(Escalation).order_by(Escalation.id.desc()).limit(500)).all()
    out = []
    for e in rows:
        emp = db.get(Employee, e.employee_id)
        if "admin" not in p.roles and e.queue != "HR":
            continue  # HR role sees HR queue only
        out.append({"id": e.id, "ticket": e.ticket, "queue": e.queue, "status": e.status, "question": e.question,
                    "employee": emp.full_name if emp else "?", "email": emp.email if emp else "",
                    "created_at": e.created_at.isoformat() if e.created_at else None, "resolution": e.resolution})
    return out


class EscUpdate(BaseModel):
    status: str = Field(..., pattern="^(Open|In progress|Resolved|Closed)$")
    resolution: str = ""


@router.patch("/escalations/{esc_id}")
def update_escalation(esc_id: int, body: EscUpdate, p: Principal = Depends(hr_or_admin), db: Session = Depends(get_db)):
    e = db.get(Escalation, esc_id)
    if not e or ("admin" not in p.roles and e.queue != "HR"):
        raise HTTPException(404)
    e.status, e.resolution = body.status, body.resolution
    db.commit()
    _log(db, p, "escalation.update", e.ticket, body.model_dump())
    return {"ticket": e.ticket, "status": e.status}


# ------------------------------------------------------------------ real HR data import (Excel / CSV)
@router.get("/hr-import/template/{kind}")
def hr_import_template(kind: str, format: str = "xlsx", p: Principal = Depends(admin_only)):
    if kind not in hr_import.KINDS:
        raise HTTPException(404, f"kind must be one of {list(hr_import.KINDS)}")
    if format == "csv":
        return Response(hr_import.template_csv(kind), media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="askvknow-{kind}-template.csv"'})
    return Response(hr_import.template_xlsx(kind),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="askvknow-{kind}-template.xlsx"'})


@router.post("/hr-import/{kind}")
async def hr_import_upload(kind: str, file: UploadFile = File(...), dry_run: bool = Form(True),
                           deactivate_missing: bool = Form(False), p: Principal = Depends(admin_only),
                           db: Session = Depends(get_db)):
    """Check (dry_run=true) or save (dry_run=false) an employees / leave_balances / holidays file."""
    if kind not in hr_import.KINDS:
        raise HTTPException(404, f"kind must be one of {list(hr_import.KINDS)}")
    data = await file.read()
    if len(data) > _max_bytes():
        raise HTTPException(413, f"Max {get_settings().max_upload_mb} MB")
    try:
        out = hr_import.run(db, kind, file.filename or "", data, dry_run=dry_run,
                            deactivate_missing=deactivate_missing, protect_email=p.email)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(422, str(exc)) from exc
    audit.record(db, action=f"admin.hr_import.{kind}", decision="allow", principal=p, resource="hr_data",
                 detail={k: out[k] for k in ("dry_run", "rows", "valid", "saved", "created", "updated", "deactivated")}
                 | {"file": file.filename, "errors": len(out["errors"])})
    return out


# ------------------------------------------------------------------ branches (super admin)
class BranchAdminIn(BaseModel):
    email: str = Field(..., min_length=5, max_length=200, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    branch_code: str = Field(..., max_length=20)


@router.get("/branches")
def branch_overview(p: Principal = Depends(hr_or_admin), db: Session = Depends(get_db)):
    from datetime import date as _date, timedelta as _td
    from sqlalchemy import func as _f
    from .. import analytics, branches as br
    from ..models import Attendance, BranchAdmin
    analytics.ensure_fresh(db)
    today = _date.today()
    out = []
    for b in br.all_branches(db):
        emp_ids = list(db.scalars(select(Employee.id).where(Employee.location_id == b.id, Employee.is_active.is_(True))))
        seats = db.scalar(select(_f.count(Employee.id)).where(Employee.location_id == b.id, Employee.is_active.is_(True),
                                                              Employee.seat != ""))
        att = db.execute(select(Attendance.status, _f.count()).where(Attendance.employee_id.in_(emp_ids or [-1]),
                                                                    Attendance.day >= today - _td(days=30))
                         .group_by(Attendance.status)).all()
        tot = sum(c for _, c in att) or 1
        attended = sum(c for st, c in att if st in ("Present", "WFH"))
        leave_today = db.scalar(select(_f.count()).where(Attendance.employee_id.in_(emp_ids or [-1]), Attendance.day == today,
                                                         Attendance.status == "Leave"))
        card = br.branch_card(db, b)
        card.update({"employees": len(emp_ids), "seating_capacity": b.seating_capacity, "seats_allocated": seats,
                     "seats_available": max(b.seating_capacity - seats, 0), "attendance_30d": round(attended / tot, 3),
                     "on_leave_today": leave_today, "spare_laptops": b.spare_laptops,
                     "admins": [x.email for x in db.scalars(select(BranchAdmin).where(BranchAdmin.location_id == b.id))]})
        out.append(card)
    return {"branches": out, "dataset": hr_dataset_label(db)}


@router.post("/branch-admins")
def add_branch_admin(body: BranchAdminIn, p: Principal = Depends(admin_only), db: Session = Depends(get_db)):
    from ..models import BranchAdmin
    loc = db.scalar(select(Location).where(Location.code == body.branch_code))
    if loc is None:
        raise HTTPException(404, "Unknown branch")
    email = body.email.lower()
    if not db.scalar(select(BranchAdmin).where(BranchAdmin.email == email, BranchAdmin.location_id == loc.id)):
        db.add(BranchAdmin(email=email, location_id=loc.id, created_by=p.email))
        db.commit()
    _log(db, p, "branch_admin.add", f"branch:{loc.code}", {"email": email})
    return {"email": email, "branch": loc.name}


@router.delete("/branch-admins")
def remove_branch_admin(email: str, branch_code: str, p: Principal = Depends(admin_only), db: Session = Depends(get_db)):
    from ..models import BranchAdmin
    loc = db.scalar(select(Location).where(Location.code == branch_code))
    row = db.scalar(select(BranchAdmin).where(BranchAdmin.email == email.lower(), BranchAdmin.location_id == (loc.id if loc else -1)))
    if row:
        db.delete(row)
        db.commit()
    _log(db, p, "branch_admin.remove", f"branch:{branch_code}", {"email": email})
    return {"removed": bool(row)}


# ------------------------------------------------------------------ usage statistics (dashboard)
@router.get("/stats")
def stats(days: int = 30, p: Principal = Depends(hr_or_admin), db: Session = Depends(get_db)):
    """Usage for the dashboard: questions per day, topics, top questions, unanswered questions, tickets."""
    import json as _json
    from collections import Counter
    from datetime import timedelta

    from ..models import utcnow
    days = max(1, min(days, 90))
    now = utcnow()
    since = (now - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    rows = db.scalars(select(AuditLog).where(AuditLog.action == "askvknow.ask", AuditLog.ts >= since)
                      .order_by(AuditLog.ts).limit(50000)).all()

    def day(ts):
        return (ts if ts.tzinfo else ts.replace(tzinfo=now.tzinfo)).date().isoformat()

    per_day = Counter(day(r.ts) for r in rows)
    series = [{"date": (since + timedelta(days=i)).date().isoformat(),
               "count": per_day.get((since + timedelta(days=i)).date().isoformat(), 0)} for i in range(days)]
    topics, questions = Counter(), Counter()
    for r in rows:
        try:
            det = _json.loads(r.detail or "{}")
        except ValueError:
            det = {}
        topics[det.get("intent") or (r.resource if ":" not in (r.resource or "") else "") or "other"] += 1
        q = (det.get("question") or "").strip()
        if q:
            questions[re.sub(r"\s+", " ", q.lower().rstrip("?!. "))[:140]] += 1
    esc_rows = db.scalars(select(Escalation).where(Escalation.created_at >= since)
                          .order_by(Escalation.created_at.desc())).all()
    today = now.date().isoformat()
    return {
        "days": days,
        "totals": {
            "questions": len(rows), "today": per_day.get(today, 0),
            "people": len({r.actor_oid for r in rows if r.actor_oid}),
            "blocked": sum(1 for r in rows if r.decision in ("deny", "block")),
            "tickets": len(esc_rows), "open_tickets": sum(1 for e in esc_rows if e.status == "Open"),
            "documents": len(db.scalars(select(KnowledgeSource.id).where(KnowledgeSource.enabled.is_(True))).all()),
            "employees": len(db.scalars(select(Employee.id).where(Employee.is_active.is_(True))).all()),
        },
        "per_day": series,
        "topics": [{"topic": k, "count": v} for k, v in topics.most_common(20)],
        "top_questions": [{"question": k, "count": v} for k, v in questions.most_common(10)],
        "unanswered": [{"ticket": e.ticket, "queue": e.queue, "question": e.question, "status": e.status,
                        "created_at": e.created_at.isoformat() if e.created_at else None} for e in esc_rows[:10]],
        "dataset": hr_dataset_label(db),
    }


# ------------------------------------------------------------------ SharePoint sync (scheduled)
class SyncIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    kind: str = Field(..., pattern="^(documents|employees|leave_balances|holidays)$")
    share_url: str = Field(..., max_length=1000, pattern=r"^https://[^/]+\.sharepoint\.com/")
    classification: str = Field("internal", pattern="^(public|internal|confidential|restricted)$")
    allowed_roles: str = Field("employee", max_length=200)
    allowed_departments: str = Field("", max_length=300)
    deactivate_missing: bool = False
    enabled: bool = True


def _sync_out(db: Session, s: SyncSource) -> dict:
    docs = db.scalars(select(KnowledgeSource).where(KnowledgeSource.sync_source_id == s.id)).all() \
        if s.kind == "documents" else []
    return {"id": s.id, "name": s.name, "kind": s.kind, "share_url": s.share_url, "classification": s.classification,
            "allowed_roles": s.allowed_roles, "allowed_departments": s.allowed_departments,
            "deactivate_missing": s.deactivate_missing, "enabled": s.enabled, "last_status": s.last_status,
            "last_detail": s.last_detail, "last_run_at": s.last_run_at.isoformat() if s.last_run_at else None,
            "documents": len([d for d in docs if d.enabled])}


@router.get("/sync")
def list_sync(p: Principal = Depends(admin_only), db: Session = Depends(get_db)):
    s = get_settings()
    return {"configured": sharepoint_sync.configured(), "schedule_token_set": bool(s.sync_token),
            "sources": [_sync_out(db, x) for x in db.scalars(select(SyncSource).order_by(SyncSource.id))]}


@router.post("/sync")
def add_sync(body: SyncIn, p: Principal = Depends(admin_only), db: Session = Depends(get_db)):
    if body.kind == "documents":
        body.allowed_roles = _roles_ok(body.allowed_roles)
    src = SyncSource(**body.model_dump(), created_by=p.email)
    db.add(src)
    db.commit()
    _log(db, p, "sync.add", f"sync:{src.id}", {"name": src.name, "kind": src.kind, "url": src.share_url})
    return _sync_out(db, src)


@router.put("/sync/{sync_id}")
def update_sync(sync_id: int, body: SyncIn, p: Principal = Depends(admin_only), db: Session = Depends(get_db)):
    src = db.get(SyncSource, sync_id) or _404()
    if body.kind != src.kind:
        raise HTTPException(422, "The type of a sync can't be changed; add a new one instead")
    if body.kind == "documents":
        body.allowed_roles = _roles_ok(body.allowed_roles)
    if body.share_url != src.share_url:
        src.drive_id = src.item_id = src.last_etag = ""
    for k, v in body.model_dump().items():
        setattr(src, k, v)
    db.commit()
    _log(db, p, "sync.update", f"sync:{src.id}", body.model_dump())
    return _sync_out(db, src)


@router.delete("/sync/{sync_id}")
def delete_sync(sync_id: int, p: Principal = Depends(admin_only), db: Session = Depends(get_db)):
    """Stops syncing. Documents it created are switched off (not deleted) so they can be reviewed."""
    src = db.get(SyncSource, sync_id) or _404()
    for d in db.scalars(select(KnowledgeSource).where(KnowledgeSource.sync_source_id == src.id)):
        d.enabled, d.sync_source_id = False, None
    db.delete(src)
    db.commit()
    _log(db, p, "sync.delete", f"sync:{sync_id}", {"name": src.name})
    return {"deleted": sync_id}


@router.post("/sync/{sync_id}/run")
def run_sync(sync_id: int, p: Principal = Depends(admin_only), db: Session = Depends(get_db)):
    src = db.get(SyncSource, sync_id) or _404()
    out = sharepoint_sync.run_one(db, src, force=True)
    if out["status"] == "ok" and src.kind == "documents":
        knowledge.reindex(db)
    return out


def _404():
    raise HTTPException(404, "Not found")


# ------------------------------------------------------------------ diagnostics (proves real integration)
@router.get("/diagnostics")
def diagnostics(p: Principal = Depends(admin_only), db: Session = Depends(get_db)):
    s = get_settings()
    out = {"environment": s.environment, "tenant_id_set": bool(s.tenant_id), "api_client_id_set": bool(s.api_client_id),
           "accepted_audiences": s.audiences, "required_scope": s.required_scope, "dev_auth": s.dev_auth,
           "database": s.database_url.split("://")[0], "llm_provider": s.llm_provider,
           "hr_webhook_set": bool(s.hr_escalation_webhook), "it_webhook_set": bool(s.it_escalation_webhook),
           "your_token": {"oid": p.oid, "tid": p.tid, "roles": sorted(p.roles), "scopes": sorted(p.scopes)},
           "your_employee_record": p.employee.emp_code if p.employee else None,
           "dataset": hr_dataset_label(db) or "no synthetic dataset loaded",
           "teams_bot": f"configured (bot {s.bot_app_id})" if s.bot_app_id and s.bot_app_secret else "not configured",
           "smart_search": knowledge.index_status(db)}
    try:
        key_provider._load()
        out["entra_signing_keys"] = f"ok ({len(key_provider._keys)} keys)"
    except Exception as exc:  # noqa: BLE001
        out["entra_signing_keys"] = f"error: {exc}"
    out["graph"] = graph.diagnose(p.raw_token) if s.directory_source == "graph" else "disabled (DIRECTORY_SOURCE=hr)"
    out["audit_chain"] = audit.verify_chain(db)
    return out
