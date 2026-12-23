"""Employee-facing API used by the Copilot Studio connector and the M365 Copilot API plugin.

There is deliberately NO employee-id parameter on /me endpoints: the subject is
always the signed-in user from the validated Entra token.
"""
from __future__ import annotations

import os
import re

import time
from collections import defaultdict, deque

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import audit, graph, hr_service as hr, knowledge
from ..answer import ask, create_escalation
from ..auth import Principal, require_employee
from ..config import get_settings
from ..db import get_db
from ..gateway import detect_injection, mask_pii, scrub_payload
from ..models import Employee

router = APIRouter(prefix="/api/v1", tags=["employee"])

_hits: dict[str, deque] = defaultdict(deque)


def rate_limited(p: Principal = Depends(require_employee)) -> Principal:
    limit = get_settings().rate_limit_per_minute
    now = time.time()
    q = _hits[p.oid]
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= limit:
        raise HTTPException(429, "Too many requests - please wait a minute.")
    q.append(now)
    return p


class AskIn(BaseModel):
    question: str = Field(..., min_length=1, max_length=2000)
    conversation_id: str | None = Field(None, max_length=64)
    locale: str | None = Field(None, max_length=10)


@router.post("/ask", summary="Ask a question", operation_id="askVKnow")
def ask_endpoint(body: AskIn, p: Principal = Depends(rate_limited), db: Session = Depends(get_db)):
    out = ask(db, p, body.question, body.conversation_id, body.locale).to_dict()
    if os.getenv("SHOW_SOURCES", "false").strip().lower() not in ("1", "true", "yes", "on"):
        # Copilot turns a citations list into "[1]" markers and a "Sources:" line; the card still names the document.
        out["citations"] = []
        for e in (out.get("data") or {}).get("excerpts") or []:
            if isinstance(e, dict):
                for k in ("id", "title", "section"):
                    e.pop(k, None)
        text = out.get("answer") or ""
        text = re.sub(r"(?m)^(?:Also from|From) \*\*[^*\n]+\*\*(?: - [^\n]*)?:[ \t]*\n*", "", text)
        text = re.sub(r"(?m)^\s*(?:Related|Sources?):[^\n]*\n?", "", text)
        out["answer"] = re.sub(r"\n{3,}", "\n\n", text).strip()
    return out


def _personal(db: Session, p: Principal, resource: str, fn, *args):
    try:
        data = fn(*args)
    except hr.AccessDenied as exc:
        audit.record(db, action="api.read", decision="deny", principal=p, resource=resource, reason=exc.reason)
        raise HTTPException(403, "Not permitted") from exc
    audit.record(db, action="api.read", decision="allow", principal=p, resource=resource)
    return scrub_payload({"data": data, "source": "HR data service", "subject": p.employee.emp_code,
                          "dataset": hr.dataset_label(db)})


@router.get("/me/profile", operation_id="getMyProfile")
def me_profile(p: Principal = Depends(rate_limited), db: Session = Depends(get_db)):
    return _personal(db, p, "me.profile", hr.get_profile, db, p, p.employee)


@router.get("/me/manager", operation_id="getMyManager")
def me_manager(p: Principal = Depends(rate_limited), db: Session = Depends(get_db)):
    if graph.enabled():
        try:
            g = graph.me_bundle(p.raw_token)
            audit.record(db, action="api.read", decision="allow", principal=p, resource="me.manager:graph")
            return {"data": g["manager"], "source": g["source"]}
        except graph.GraphUnavailable:
            pass
    return _personal(db, p, "me.manager", hr.get_manager, db, p, p.employee)


@router.get("/me/team", operation_id="getMyTeammates")
def me_team(p: Principal = Depends(rate_limited), db: Session = Depends(get_db)):
    if graph.enabled():
        try:
            g = graph.me_bundle(p.raw_token)
            audit.record(db, action="api.read", decision="allow", principal=p, resource="me.team:graph")
            return {"data": g["teammates"], "source": g["source"]}
        except graph.GraphUnavailable:
            pass
    return _personal(db, p, "me.team", hr.get_teammates, db, p, p.employee)


@router.get("/me/direct-reports", operation_id="getMyDirectReports")
def me_reports(p: Principal = Depends(rate_limited), db: Session = Depends(get_db)):
    return _personal(db, p, "me.direct_reports", hr.get_direct_reports, db, p, p.employee)


@router.get("/me/department", operation_id="getMyDepartment")
def me_department(p: Principal = Depends(rate_limited), db: Session = Depends(get_db)):
    return _personal(db, p, "me.department", hr.get_department, db, p, p.employee)


@router.get("/me/leave", operation_id="getMyLeaveBalance")
def me_leave(p: Principal = Depends(rate_limited), db: Session = Depends(get_db)):
    return _personal(db, p, "me.leave", hr.get_leave_balance, db, p, p.employee)


@router.get("/me/leave/eligibility", operation_id="getMyLeaveEligibility")
def me_leave_elig(p: Principal = Depends(rate_limited), db: Session = Depends(get_db)):
    return _personal(db, p, "me.leave_eligibility", hr.get_leave_eligibility, db, p, p.employee)


@router.get("/me/attendance", operation_id="getMyAttendance")
def me_attendance(days: int = Query(30, ge=1, le=90), p: Principal = Depends(rate_limited), db: Session = Depends(get_db)):
    return _personal(db, p, "me.attendance", hr.get_attendance, db, p, p.employee, days)


@router.get("/me/wfh", operation_id="getMyWfhEligibility")
def me_wfh(p: Principal = Depends(rate_limited), db: Session = Depends(get_db)):
    return _personal(db, p, "me.wfh", hr.get_wfh_eligibility, db, p, p.employee)


@router.get("/me/onboarding", operation_id="getMyOnboarding")
def me_onboarding(p: Principal = Depends(rate_limited), db: Session = Depends(get_db)):
    return _personal(db, p, "me.onboarding", hr.get_onboarding, db, p, p.employee)


@router.get("/me/laptop", operation_id="getMyLaptop")
def me_laptop(p: Principal = Depends(rate_limited), db: Session = Depends(get_db)):
    return _personal(db, p, "me.laptop", hr.get_laptop, db, p, p.employee)


@router.get("/me/holidays", operation_id="getMyHolidays")
def me_holidays(p: Principal = Depends(rate_limited), db: Session = Depends(get_db)):
    return {"data": hr.get_holidays(db, p.employee), "source": "Holiday calendar", "office": p.employee.location.name,
            "dataset": hr.dataset_label(db)}


@router.get("/me/office", operation_id="getMyOffice")
def me_office(p: Principal = Depends(rate_limited), db: Session = Depends(get_db)):
    return {"data": hr.get_office(db, p.employee), "source": "Office & facilities data",
            "dataset": hr.dataset_label(db)}


@router.get("/me/contacts", operation_id="getImportantContacts")
def me_contacts(category: str | None = Query(None, max_length=20), p: Principal = Depends(rate_limited),
                db: Session = Depends(get_db)):
    return {"data": hr.get_contacts(db, p.employee, category), "source": "Internal contacts",
            "dataset": hr.dataset_label(db)}


@router.get("/policies/search", operation_id="searchPolicies")
def policy_search(q: str = Query(..., min_length=2, max_length=300), p: Principal = Depends(rate_limited),
                  db: Session = Depends(get_db)):
    v = detect_injection(q)
    if v.blocked(get_settings().injection_block_threshold):
        audit.record(db, action="api.policy_search", decision="block", principal=p, reason=",".join(v.reasons))
        raise HTTPException(400, "Query rejected by security gateway")
    hits = [h for h in knowledge.search(db, p, q, k=max(get_settings().rag_top_k, 1)) if h.relevant()]
    audit.record(db, action="api.policy_search", decision="allow", principal=p,
                 detail={"q": mask_pii(q)[0], "results": [h.source.title for h in hits]})
    return {"results": [{"excerpt": h.chunk.text.strip(), "score": round(h.score, 2), "similarity": h.similarity,
                         "citation": knowledge.citation(h, i + 1)} for i, h in enumerate(hits)]}


class EscalateIn(BaseModel):
    question: str = Field(..., min_length=3, max_length=2000)
    queue: str = Field("HR", pattern="^(HR|IT)$")


@router.post("/escalations", operation_id="escalateToHumans")
def escalate(body: EscalateIn, p: Principal = Depends(rate_limited), db: Session = Depends(get_db)):
    esc = create_escalation(db, p, body.question, body.queue)
    return {"ticket": esc.ticket, "queue": esc.queue, "status": esc.status, "notified_channel": esc.notified}


def _target(db: Session, p: Principal, emp_code: str, resource: str) -> Employee:
    target = db.scalar(select(Employee).where(Employee.emp_code == emp_code[:20]))
    if target is None:
        # same response as "forbidden" to avoid confirming which IDs exist
        audit.record(db, action="api.read", decision="deny", principal=p, resource=f"{resource}:{emp_code[:20]}",
                     reason="unknown employee")
        raise HTTPException(403, "Not permitted")
    return target


@router.get("/team/{emp_code}/leave", operation_id="getReportLeaveBalance")
def team_member_leave(emp_code: str, p: Principal = Depends(rate_limited), db: Session = Depends(get_db)):
    target = _target(db, p, emp_code, "employee.leave")
    return _personal(db, p, f"employee.leave:{target.emp_code}", hr.get_leave_balance, db, p, target)


@router.get("/employees/{emp_code}/laptop", operation_id="getEmployeeLaptop")
def employee_laptop(emp_code: str, p: Principal = Depends(rate_limited), db: Session = Depends(get_db)):
    """For IT (AskVKnow.IT role): an employee's current laptop. Everyone else gets 403."""
    target = _target(db, p, emp_code, "employee.assets")
    return _personal(db, p, f"employee.assets:{target.emp_code}", hr.get_laptop, db, p, target)


# ------------------------------------------------------------------ self-service requests (explicit confirmation)
class RefIn(BaseModel):
    request_ref: str = Field(..., pattern=r"^(LR|WFH|IT)-[0-9A-Fa-f]{6}$")


class DecideIn(RefIn):
    decision: str = Field(..., pattern="^(approve|reject)$")
    note: str = Field("", max_length=300)


@router.post("/requests/submit", operation_id="submitRequest",
             summary="Submit a draft leave/WFH request or IT ticket that the user has confirmed")
def submit_request_endpoint(body: RefIn, p: Principal = Depends(rate_limited), db: Session = Depends(get_db)):
    from ..answer import submit_request
    return submit_request(db, p, body.request_ref)


@router.post("/requests/decide", operation_id="decideRequest",
             summary="Approve or reject a team member's pending request (managers / HR only)")
def decide_request_endpoint(body: DecideIn, p: Principal = Depends(rate_limited), db: Session = Depends(get_db)):
    from .. import requests_svc as rq
    try:
        r = rq.decide(db, p, body.request_ref, body.decision == "approve", body.note)
    except rq.RequestError as exc:
        raise HTTPException(403, str(exc)) from exc
    return scrub_payload({"request": rq.describe(db, r), "dataset": hr.dataset_label(db)})


@router.get("/me/requests", operation_id="getMyRequests")
def my_requests(p: Principal = Depends(rate_limited), db: Session = Depends(get_db)):
    from .. import requests_svc as rq
    return scrub_payload({"requests": [rq.describe(db, r) for r in rq.mine(db, p, open_only=False)],
                          "approvals": [rq.describe(db, r) for r in rq.pending_for_approver(db, p)]})
