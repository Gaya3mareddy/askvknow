"""Self-service actions: leave requests, WFH requests and IT tickets.

Safety rules:
  - A request is first created as a **Draft** and shown to the employee. Only an explicit confirmation
    (the "confirm" button / submitRequest action in Copilot, or replying "confirm" in chat) submits it.
  - Everything is validated in the backend: dates, weekends and branch holidays, leave balance (minus pending),
    notice period, probation rules, overlaps, WFH weekly limit.
  - Requests are only ever created for the signed-in employee; approvals only by the requester's manager
    (or HR/admin). Nobody can act for someone else by naming them in chat.
"""
from __future__ import annotations

import re
import secrets
from datetime import date, timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from . import audit, hr_service as hr
from .auth import Principal
from .gateway import mask_pii
from .models import Employee, EmployeeRequest, Holiday, LeaveBalance, LeaveType, utcnow

MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
LEAVE_WORDS = {"CL": r"casual", "SL": r"sick|unwell|ill|fever|medical", "EL": r"earned|privilege|annual|vacation",
               "PL": r"paternity", "ML": r"maternity", "BL": r"bereavement"}

REQUEST_RE = re.compile(
    r"\b(apply|applying|request|book|take|need|want|submit|put in|raise|create|log|open|file)\b.{0,40}\b(leave|day off|days off|wfh|"
    r"work from home|ticket|it ticket|helpdesk ticket)\b|\b(leave|wfh) (for|on|from) (tomorrow|today|next|\d)", re.I)
CONFIRM_RE = re.compile(r"^\s*(yes|yes please|confirm|confirmed|submit|submit it|go ahead|do it|ok submit|yes,? submit)\b", re.I)
CANCEL_RE = re.compile(r"^\s*(no|cancel|cancel it|don'?t submit|stop|discard)\b", re.I)
DECIDE_RE = re.compile(r"\b(approve|reject|decline)\b\s+(?:request\s+)?((?:LR|WFH|IT)-[0-9A-F]{6})", re.I)


def kind_of(question: str) -> str | None:
    if not REQUEST_RE.search(question):
        return None
    if re.search(r"\bticket\b", question, re.I):
        return "it_ticket"
    if re.search(r"\b(wfh|work from home)\b", question, re.I):
        return "wfh"
    return "leave"


# --------------------------------------------------------------------------- dates
def _next_weekday(start: date, wd: int) -> date:
    d = start + timedelta(days=1)
    while d.weekday() != wd:
        d += timedelta(days=1)
    return d


def _one_date(text: str, today: date) -> date | None:
    t = text.lower()
    if "day after tomorrow" in t:
        return today + timedelta(days=2)
    if "tomorrow" in t:
        return today + timedelta(days=1)
    if "today" in t:
        return today
    m = re.search(r"\b(next|this|on|coming)?\s*(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b", t)
    if m:
        return _next_weekday(today, WEEKDAYS.index(m.group(2)))
    m = re.search(r"\b(\d{4})-(\d{2})-(\d{2})\b", t)
    if m:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\s*(?:of\s+)?(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b", t) \
        or re.search(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+(\d{1,2})(?:st|nd|rd|th)?\b", t)
    if m:
        a, b = m.group(1), m.group(2)
        day, mon = (int(a), MONTHS[b]) if a.isdigit() else (int(b), MONTHS[a])
        d = date(today.year, mon, day)
        return d if d >= today else date(today.year + 1, mon, day)
    m = re.search(r"\b(\d{1,2})[/-](\d{1,2})(?:[/-](\d{2,4}))?\b", t)
    if m:
        y = int(m.group(3)) if m.group(3) else today.year
        y = y + 2000 if y < 100 else y
        return date(y, int(m.group(2)), int(m.group(1)))
    return None


def parse_dates(text: str, today: date | None = None) -> tuple[date | None, date | None]:
    today = today or date.today()
    t = text.lower()
    m = re.search(r"\bfrom (.+?) (?:to|till|until|-) (.+?)(?:$|\b(?:for|because|as|since)\b)", t)
    if m:
        a, b = _one_date(m.group(1), today), _one_date(m.group(2), today)
        if a and b and b < a and b.month == a.month:  # "from 22 to 24 Dec" -> both in Dec
            pass
        if a and not b and re.fullmatch(r"\s*\d{1,2}(st|nd|rd|th)?\s*", m.group(2)):
            b = a.replace(day=int(re.sub(r"\D", "", m.group(2))))
        if b and not a and re.fullmatch(r"\s*\d{1,2}(st|nd|rd|th)?\s*", m.group(1)):
            a = b.replace(day=int(re.sub(r"\D", "", m.group(1))))
        return a, b or a
    m = re.search(r"\bfor (\d{1,2}|two|three|four|five) days?\b", t)
    start = _one_date(t, today)
    if start and m:
        n = {"two": 2, "three": 3, "four": 4, "five": 5}.get(m.group(1)) or int(m.group(1))
        end, left = start, n - 1
        while left > 0:
            end += timedelta(days=1)
            if end.weekday() < 5:
                left -= 1
        return start, end
    return start, start


def working_days(db: Session, emp: Employee, a: date, b: date) -> list[date]:
    hol = {h.day for h in db.scalars(select(Holiday).where(or_(Holiday.location_id.is_(None),
                                                                Holiday.location_id == emp.location_id),
                                                         Holiday.optional.is_(False), Holiday.day >= a, Holiday.day <= b))}
    out, d = [], a
    while d <= b:
        if d.weekday() < 5 and d not in hol:
            out.append(d)
        d += timedelta(days=1)
    return out


# --------------------------------------------------------------------------- drafts
class RequestError(ValueError):
    pass


def _ref(kind: str) -> str:
    return {"leave": "LR", "wfh": "WFH", "it_ticket": "IT"}[kind] + "-" + secrets.token_hex(3).upper()


def leave_type_of(text: str) -> str:
    for code, rx in LEAVE_WORDS.items():
        if re.search(rf"\b({rx})\b", text, re.I):
            return code
    return "CL"


def draft(db: Session, p: Principal, kind: str, text: str, conversation_id: str = "") -> EmployeeRequest:
    me = p.employee
    today = date.today()
    reason = mask_pii(re.sub(r"\s+", " ", text))[0][:300]
    req = EmployeeRequest(ref=_ref(kind), kind=kind, employee_id=me.id, approver_id=me.manager_id, reason=reason,
                          conversation_id=conversation_id, status="Draft")
    if kind == "it_ticket":
        req.approver_id = None
        db.add(req)
        db.commit()
        return req
    start, end = parse_dates(text, today)
    if not start:
        raise RequestError("Which date(s)? For example: \"apply casual leave tomorrow\" or \"leave from 22 Dec to 24 Dec\".")
    if start < today:
        raise RequestError(f"{start.isoformat()} is in the past. Requests can only be made for today or later.")
    if (end - start).days > 30:
        raise RequestError("That's more than 30 days. For long leave, please contact HR directly.")
    days = working_days(db, me, start, end)
    if not days:
        raise RequestError(f"{start.isoformat()}" + (f" to {end.isoformat()}" if end != start else "") +
                           " has no working days (weekend or holiday), so there's nothing to request.")
    overlap = db.scalar(select(EmployeeRequest).where(EmployeeRequest.employee_id == me.id, EmployeeRequest.kind == kind,
                                                      EmployeeRequest.status.in_(["Pending", "Approved"]),
                                                      EmployeeRequest.start_date <= end, EmployeeRequest.end_date >= start))
    if overlap:
        raise RequestError(f"You already have {overlap.ref} ({overlap.status}) for {overlap.start_date} to {overlap.end_date}.")
    req.start_date, req.end_date, req.days = start, end, float(len(days))
    if kind == "leave":
        code = leave_type_of(text)
        lt = db.get(LeaveType, code)
        elig = {r["code"]: r for r in hr.get_leave_eligibility(db, p, me)}
        if code in elig and not elig[code]["eligible"]:
            raise RequestError(f"You can't take {lt.name if lt else code} yet: " + "; ".join(elig[code]["why_not"]) + ".")
        bal = db.scalar(select(LeaveBalance).where(LeaveBalance.employee_id == me.id, LeaveBalance.leave_code == code,
                                                   LeaveBalance.year == start.year))
        if bal is None and lt and start.year > today.year:  # next year's leave: full annual entitlement
            bal = LeaveBalance(employee_id=me.id, leave_code=code, year=start.year, entitled=lt.annual_quota, used=0, pending=0)
            db.add(bal)
            db.flush()
        avail = (bal.entitled - bal.used - bal.pending) if bal else 0
        if code not in ("ML", "PL", "BL") and len(days) > avail:
            raise RequestError(f"You have {avail:g} {lt.name if lt else code} day(s) available (after pending requests) "
                               f"but this needs {len(days)}.")
        if lt and lt.notice_days and (start - today).days < lt.notice_days and code != "SL":
            raise RequestError(f"{lt.name} needs {lt.notice_days} days' notice; {start.isoformat()} is too soon. "
                               "Talk to your manager for an exception.")
        req.leave_code = code
    if kind == "wfh":
        w = hr.get_wfh_eligibility(db, p, me)
        if not w["eligible"]:
            raise RequestError("You're not eligible for WFH yet: " + "; ".join(w["why_not"]) + ".")
        week = start - timedelta(days=start.weekday())
        used = sum(r.days for r in db.scalars(select(EmployeeRequest).where(
            EmployeeRequest.employee_id == me.id, EmployeeRequest.kind == "wfh",
            EmployeeRequest.status.in_(["Pending", "Approved"]), EmployeeRequest.start_date >= week,
            EmployeeRequest.start_date < week + timedelta(days=7))))
        if used + len(days) > w["days_per_week"]:
            raise RequestError(f"Your WFH limit is {w['days_per_week']} day(s) a week and you already have {used:g} that week.")
    db.add(req)
    db.commit()
    audit.record(db, action=f"request.draft.{kind}", decision="allow", principal=p, resource=req.ref,
                 detail={"start": str(req.start_date), "end": str(req.end_date), "days": req.days})
    return req


def describe(db: Session, r: EmployeeRequest) -> dict:
    lt = db.get(LeaveType, r.leave_code) if r.leave_code else None
    appr = db.get(Employee, r.approver_id) if r.approver_id else None
    return {"ref": r.ref, "kind": r.kind, "status": r.status, "type": lt.name if lt else ("WFH" if r.kind == "wfh" else "IT ticket"),
            "start": r.start_date.isoformat() if r.start_date else None, "end": r.end_date.isoformat() if r.end_date else None,
            "days": r.days, "reason": r.reason, "approver": appr.full_name if appr else ("IT service desk" if r.kind == "it_ticket" else "HR"),
            "employee": r.employee.full_name if r.employee else ""}


def confirm(db: Session, p: Principal, ref: str) -> EmployeeRequest:
    r = db.scalar(select(EmployeeRequest).where(EmployeeRequest.ref == ref.upper()))
    if r is None or r.employee_id != p.employee.id:
        raise RequestError("I can't find that request for you.")
    if r.status != "Draft":
        raise RequestError(f"{r.ref} is already {r.status}.")
    r.status = "Open" if r.kind == "it_ticket" else "Pending"
    r.updated_at = utcnow()
    if r.kind == "leave":
        bal = db.scalar(select(LeaveBalance).where(LeaveBalance.employee_id == r.employee_id,
                                                   LeaveBalance.leave_code == r.leave_code, LeaveBalance.year == r.start_date.year))
        if bal:
            bal.pending += r.days
    if r.kind == "it_ticket":  # also visible to the IT queue like other escalations
        from .models import Escalation
        db.add(Escalation(ticket=r.ref, employee_id=r.employee_id, queue="IT", question=r.reason))
    db.commit()
    audit.record(db, action=f"request.submit.{r.kind}", decision="allow", principal=p, resource=r.ref,
                 detail={"days": r.days, "start": str(r.start_date)})
    return r


def cancel(db: Session, p: Principal, ref: str) -> EmployeeRequest:
    r = db.scalar(select(EmployeeRequest).where(EmployeeRequest.ref == ref.upper()))
    if r is None or r.employee_id != p.employee.id:
        raise RequestError("I can't find that request for you.")
    if r.status not in ("Draft", "Pending"):
        raise RequestError(f"{r.ref} is {r.status} and can't be cancelled here.")
    if r.status == "Pending" and r.kind == "leave":
        _release(db, r)
    r.status, r.updated_at = "Cancelled", utcnow()
    db.commit()
    audit.record(db, action=f"request.cancel.{r.kind}", decision="allow", principal=p, resource=r.ref)
    return r


def _release(db: Session, r: EmployeeRequest) -> None:
    bal = db.scalar(select(LeaveBalance).where(LeaveBalance.employee_id == r.employee_id,
                                               LeaveBalance.leave_code == r.leave_code, LeaveBalance.year == r.start_date.year))
    if bal:
        bal.pending = max(0.0, bal.pending - r.days)


def decide(db: Session, p: Principal, ref: str, approve: bool, note: str = "") -> EmployeeRequest:
    r = db.scalar(select(EmployeeRequest).where(EmployeeRequest.ref == ref.upper()))
    if r is None:
        raise RequestError("No such request.")
    allowed = (p.employee and r.approver_id == p.employee.id) or bool(p.roles & {"hr", "admin"})
    if not allowed or (p.employee and r.employee_id == p.employee.id):
        audit.record(db, action="request.decide", decision="deny", principal=p, resource=r.ref,
                     reason="not the approver")
        raise RequestError("Only the employee's manager (or HR) can approve or reject this request.")
    if r.status != "Pending":
        raise RequestError(f"{r.ref} is {r.status}, not pending.")
    if r.kind == "leave":
        _release(db, r)
        if approve:
            bal = db.scalar(select(LeaveBalance).where(LeaveBalance.employee_id == r.employee_id,
                                                       LeaveBalance.leave_code == r.leave_code, LeaveBalance.year == r.start_date.year))
            if bal:
                bal.used += r.days
    r.status = "Approved" if approve else "Rejected"
    r.decided_by, r.decision_note, r.updated_at = p.email, mask_pii(note)[0][:300], utcnow()
    db.commit()
    audit.record(db, action="request.decide", decision="allow", principal=p, resource=r.ref,
                 detail={"approved": approve})
    return r


def pending_for_approver(db: Session, p: Principal) -> list[EmployeeRequest]:
    if not p.employee:
        return []
    return db.scalars(select(EmployeeRequest).where(EmployeeRequest.approver_id == p.employee.id,
                                                    EmployeeRequest.status == "Pending")
                      .order_by(EmployeeRequest.start_date)).all()


def mine(db: Session, p: Principal, open_only: bool = True) -> list[EmployeeRequest]:
    q = select(EmployeeRequest).where(EmployeeRequest.employee_id == p.employee.id)
    if open_only:
        q = q.where(EmployeeRequest.status.in_(["Pending", "Open", "Draft"]))
    return db.scalars(q.order_by(EmployeeRequest.created_at.desc()).limit(10)).all()


def last_draft(db: Session, p: Principal, conversation_id: str) -> EmployeeRequest | None:
    return db.scalar(select(EmployeeRequest).where(EmployeeRequest.employee_id == p.employee.id,
                                                   EmployeeRequest.status == "Draft",
                                                   EmployeeRequest.conversation_id == conversation_id)
                     .order_by(EmployeeRequest.id.desc()).limit(1))
