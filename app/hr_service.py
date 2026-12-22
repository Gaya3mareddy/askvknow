"""HR data service (stands in for an HRMS until one exists).
Every function takes the caller's Principal and the target employee, runs
rbac.authorize() FIRST, and only then queries. Returned dicts contain only
whitelisted fields - restricted columns are never read into a response.
When a real HRMS arrives, re-implement these functions against its API and keep
the same authorisation calls. Nothing above this module (answer engine, routers,
Copilot/Teams packages) reads the database tables directly, so swapping the data
source doesn't change the agent. See README "Data sources".
"""
from __future__ import annotations

import os

from datetime import date, timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from .auth import Principal
from .models import (Attendance, Contact, Department, Employee, Holiday, LaptopAllocation, LeaveBalance,
                     LeaveType, Location, OnboardingTask, Setting, Training, WfhRule)
from .rbac import authorize


class AccessDenied(Exception):
    def __init__(self, resource: str, reason: str):
        super().__init__(reason)
        self.resource = resource
        self.reason = reason


def _check(db: Session, p: Principal, resource: str, target: Employee) -> None:
    d = authorize(db, p, resource, target)
    if not d.allowed:
        raise AccessDenied(resource, d.reason)


def directory_card(e: Employee | None) -> dict | None:
    if e is None:
        return None
    return {"name": e.full_name, "designation": e.designation, "department": e.department.name,
            "email": e.email, "work_phone": e.work_phone, "office": e.location.name, "team": e.team or ""}


def today() -> date:
    return date.today()


def dataset_label(db: Session) -> str:
    """'SYNTHETIC TEST DATA - ...' while the seeded dataset is in use; empty once a real source replaces it."""
    if os.getenv("SHOW_DEMO_LABEL", "false").strip().lower() not in ("1", "true", "yes", "on"):
        return ""  # demo note hidden in answers (set SHOW_DEMO_LABEL=true on Render to show it again)
    row = db.get(Setting, "dataset")
    return row.value if row else ""


# ------------------------------------------------------------------ directory
def get_profile(db: Session, p: Principal, target: Employee) -> dict:
    _check(db, p, "employee.directory", target)
    card = directory_card(target)
    try:
        _check(db, p, "employee.profile", target)
        card.update({"emp_code": target.emp_code, "join_date": target.join_date.isoformat(),
                     "employment_type": target.employment_type, "work_mode": target.work_mode,
                     "probation_end": target.probation_end.isoformat() if target.probation_end else None,
                     "in_probation": bool(target.probation_end and target.probation_end >= today()),
                     "seat": target.seat or "Hot desk / remote"})
    except AccessDenied:
        pass
    return card


def get_manager(db: Session, p: Principal, target: Employee) -> dict | None:
    _check(db, p, "employee.directory", target)
    return directory_card(target.manager) if target.manager else None


def get_teammates(db: Session, p: Principal, target: Employee) -> list[dict]:
    _check(db, p, "employee.directory", target)
    if target.manager_id is None:
        return []
    rows = db.scalars(select(Employee).where(Employee.manager_id == target.manager_id,
                                             Employee.id != target.id, Employee.is_active.is_(True))
                      .order_by(Employee.full_name)).all()
    return [directory_card(e) for e in rows]


def get_direct_reports(db: Session, p: Principal, target: Employee) -> list[dict]:
    _check(db, p, "employee.directory", target)
    rows = db.scalars(select(Employee).where(Employee.manager_id == target.id, Employee.is_active.is_(True))
                      .order_by(Employee.full_name)).all()
    return [directory_card(e) for e in rows]


def get_department(db: Session, p: Principal, target: Employee) -> dict:
    _check(db, p, "employee.directory", target)
    dept: Department = target.department
    head = db.get(Employee, dept.head_id) if dept.head_id else None
    hrbp = db.get(Employee, dept.hr_partner_id) if dept.hr_partner_id else None
    return {"department": dept.name, "head": directory_card(head), "hr_partner": directory_card(hrbp)}


# ------------------------------------------------------------------ leave
def get_leave_balance(db: Session, p: Principal, target: Employee, year: int | None = None) -> list[dict]:
    _check(db, p, "employee.leave", target)
    year = year or today().year
    rows = db.execute(select(LeaveBalance, LeaveType).join(LeaveType, LeaveType.code == LeaveBalance.leave_code)
                      .where(LeaveBalance.employee_id == target.id, LeaveBalance.year == year)
                      .order_by(LeaveType.code)).all()
    return [{"code": b.leave_code, "type": t.name, "entitled": b.entitled, "used": b.used,
             "pending_approval": b.pending, "available": round(b.entitled - b.used - b.pending, 1), "year": year}
            for b, t in rows]


def get_leave_eligibility(db: Session, p: Principal, target: Employee) -> list[dict]:
    _check(db, p, "employee.profile", target)
    tenure = (today() - target.join_date).days
    in_prob = bool(target.probation_end and target.probation_end >= today())
    out = []
    for t in db.scalars(select(LeaveType).order_by(LeaveType.code)):
        reasons = []
        if tenure < t.min_tenure_days:
            reasons.append(f"needs {t.min_tenure_days} days of service (you have {tenure})")
        if in_prob and not t.allowed_in_probation:
            reasons.append("not available during probation")
        out.append({"code": t.code, "type": t.name, "eligible": not reasons, "why_not": reasons,
                    "notice_days": t.notice_days, "notes": t.notes})
    return out


# ------------------------------------------------------------------ attendance & WFH
def get_attendance(db: Session, p: Principal, target: Employee, days: int = 30) -> dict:
    _check(db, p, "employee.attendance", target)
    since = today() - timedelta(days=days)
    rows = db.scalars(select(Attendance).where(Attendance.employee_id == target.id, Attendance.day >= since)
                      .order_by(Attendance.day.desc())).all()
    summary: dict[str, int] = {}
    for r in rows:
        summary[r.status] = summary.get(r.status, 0) + 1
    return {"period_days": days, "summary": summary,
            "recent": [{"date": r.day.isoformat(), "status": r.status, "in": r.check_in, "out": r.check_out}
                       for r in rows[:7]]}


def get_wfh_eligibility(db: Session, p: Principal, target: Employee) -> dict:
    _check(db, p, "employee.profile", target)
    rule = wfh_rule_for(db, target)
    tenure = (today() - target.join_date).days
    in_prob = bool(target.probation_end and target.probation_end >= today())
    reasons = []
    if rule is None:
        return {"eligible": False, "days_per_week": 0, "why_not": ["No WFH rule configured"], "notes": ""}
    if tenure < rule.min_tenure_days:
        reasons.append(f"WFH starts after {rule.min_tenure_days} days of service (you have {tenure})")
    if in_prob and not rule.allowed_in_probation:
        reasons.append("WFH isn't available during probation")
    return {"eligible": not reasons, "days_per_week": rule.days_per_week if not reasons else 0,
            "policy_days_per_week": rule.days_per_week, "work_mode": target.work_mode,
            "why_not": reasons, "notes": rule.notes}


def wfh_rule_for(db: Session, target: Employee) -> WfhRule | None:
    """Most specific rule wins: branch + department > branch > department > company default."""
    rules = db.scalars(select(WfhRule)).all()
    for match in (lambda r: r.location_id == target.location_id and r.department_id == target.department_id,
                  lambda r: r.location_id == target.location_id and r.department_id is None,
                  lambda r: r.location_id is None and r.department_id == target.department_id,
                  lambda r: r.location_id is None and r.department_id is None):
        found = [r for r in rules if match(r)]
        if found:
            return found[0]
    return None


# ------------------------------------------------------------------ IT assets
def get_laptop(db: Session, p: Principal, target: Employee) -> dict | None:
    """The employee's current laptop (not returned ones) and where to collect or service it."""
    _check(db, p, "employee.assets", target)
    a = db.scalar(select(LaptopAllocation).where(LaptopAllocation.employee_id == target.id,
                                                 LaptopAllocation.status != "Returned")
                  .order_by(LaptopAllocation.allocated_on.desc()).limit(1))
    if a is None:
        return None
    loc = db.get(Location, a.collection_location_id)
    return {"asset_tag": a.asset_tag, "model": a.make_model, "os": a.os, "status": a.status,
            "allocated_on": a.allocated_on.isoformat(), "office": loc.name,
            "collection_point": loc.laptop_collection_point, "collection_hours": loc.laptop_collection_hours}


# ------------------------------------------------------------------ company data (no personal data)
def get_holidays(db: Session, target: Employee, upcoming_only: bool = True, limit: int = 12) -> list[dict]:
    q = select(Holiday).where(or_(Holiday.location_id.is_(None), Holiday.location_id == target.location_id))
    if upcoming_only:
        q = q.where(Holiday.day >= today())
    rows = db.scalars(q.order_by(Holiday.day).limit(limit)).all()
    return [{"date": h.day.isoformat(), "day": h.day.strftime("%A"), "name": h.name, "optional": h.optional}
            for h in rows]


def get_office(db: Session, target: Employee) -> dict:
    loc = target.location
    return {"office": loc.name, "address": loc.address, "reception": loc.reception, "it_desk": loc.it_desk,
            "laptop_collection_point": loc.laptop_collection_point,
            "laptop_collection_hours": loc.laptop_collection_hours, "working_hours": loc.working_hours,
            "city": loc.city, "state": loc.state, "facilities": loc.facilities}


def get_contacts(db: Session, target: Employee, category: str | None = None) -> list[dict]:
    q = select(Contact).where(or_(Contact.location_id.is_(None), Contact.location_id == target.location_id))
    if category:
        q = q.where(Contact.category == category)
    return [{"category": c.category, "name": c.name, "email": c.email, "phone": c.phone, "hours": c.hours}
            for c in db.scalars(q.order_by(Contact.category))]


def get_onboarding(db: Session, p: Principal, target: Employee) -> dict:
    _check(db, p, "employee.onboarding", target)
    tasks = db.scalars(select(OnboardingTask).where(OnboardingTask.employee_id == target.id)
                       .order_by(OnboardingTask.day_offset)).all()
    if not tasks:  # fall back to the company template
        tasks = db.scalars(select(OnboardingTask).where(OnboardingTask.employee_id.is_(None))
                           .order_by(OnboardingTask.day_offset)).all()
    trainings = db.scalars(select(Training).where(Training.employee_id == target.id).order_by(Training.due)).all()
    return {
        "join_date": target.join_date.isoformat(),
        "tasks": [{"day": t.day_offset, "title": t.title, "details": t.details, "owner": t.owner,
                   "status": t.status} for t in tasks],
        "trainings": [{"course": t.course, "due": t.due.isoformat() if t.due else None, "status": t.status,
                       "mandatory": t.mandatory, "link": t.link} for t in trainings],
    }


def find_employee_by_name(db: Session, name: str) -> list[Employee]:
    name = name.strip()
    if len(name) < 3:
        return []
    return db.scalars(select(Employee).where(Employee.full_name.ilike(f"%{name}%"),
                                             Employee.is_active.is_(True)).limit(5)).all()
