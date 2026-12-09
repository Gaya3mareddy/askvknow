"""Backend authorisation. Called before ANY employee data is read.

Decision = (role-based policy from access_policies table) AND (relationship scope:
self / direct_reports / department / all). Default is DENY.
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from .auth import Principal
from .models import AccessPolicy, Employee

# Resources an employee record can expose. Salary, bank, PAN, DOB, personal phone and
# performance ratings are deliberately NOT resources: no policy can unlock them via AskVKnow.
RESOURCES = {
    "employee.directory": "Name, designation, department, work email, office (like the Teams directory)",
    "employee.profile": "Join date, employment type, work mode, probation end",
    "employee.leave": "Leave balances",
    "employee.attendance": "Attendance records",
    "employee.onboarding": "Onboarding checklist and trainings",
    "employee.assets": "Laptop allocation (asset tag, model, status)",
}

SCOPE_RANK = {"none": 0, "self": 1, "direct_reports": 2, "department": 3, "all": 4}


@dataclass
class Decision:
    allowed: bool
    reason: str


def _relationship(db: Session, actor: Employee, target: Employee) -> set[str]:
    rel = set()
    if actor.id == target.id:
        rel.add("self")
    if target.manager_id == actor.id:
        rel.add("direct_reports")
    if actor.department_id == target.department_id:
        rel.add("department")
    rel.add("all")
    return rel


def authorize(db: Session, principal: Principal, resource: str, target: Employee) -> Decision:
    if resource not in RESOURCES:
        return Decision(False, f"Unknown or non-exposable resource '{resource}'")
    if principal.employee is None:
        return Decision(False, "Caller has no employee record")
    policies = db.scalars(select(AccessPolicy).where(AccessPolicy.resource == resource,
                                                     AccessPolicy.enabled.is_(True))).all()
    rel = _relationship(db, principal.employee, target)
    # explicit deny wins
    for p in policies:
        if p.effect == "deny" and p.role in principal.roles and p.scope in rel:
            return Decision(False, f"Denied by policy #{p.id} ({p.role}/{p.scope})")
    for p in policies:
        if p.effect == "allow" and p.role in principal.roles and p.scope in rel:
            return Decision(True, f"Allowed by policy #{p.id} ({p.role}/{p.scope})")
    return Decision(False, "No policy grants this access")


DEFAULT_POLICIES = [
    ("employee.directory", "employee", "all", "Everyone can see basic directory info of colleagues"),
    ("employee.profile", "employee", "self", "Own employment profile"),
    ("employee.profile", "manager", "direct_reports", "Managers see direct reports' employment profile"),
    ("employee.profile", "hr", "all", "HR sees all profiles"),
    ("employee.leave", "employee", "self", "Own leave balance"),
    ("employee.leave", "manager", "direct_reports", "Managers see direct reports' leave balance"),
    ("employee.leave", "hr", "all", "HR sees all leave balances"),
    ("employee.attendance", "employee", "self", "Own attendance"),
    ("employee.attendance", "manager", "direct_reports", "Managers see direct reports' attendance"),
    ("employee.attendance", "hr", "all", "HR sees all attendance"),
    ("employee.onboarding", "employee", "self", "Own onboarding and trainings"),
    ("employee.onboarding", "manager", "direct_reports", "Managers track new joiners' onboarding"),
    ("employee.onboarding", "hr", "all", "HR tracks onboarding"),
    ("employee.onboarding", "it", "all", "IT sees joiners' onboarding to prepare laptops and accounts"),
    ("employee.assets", "employee", "self", "Own laptop allocation"),
    ("employee.assets", "it", "all", "IT manages every laptop allocation"),
]
