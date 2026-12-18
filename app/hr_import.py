"""Import real HR data (employees, leave balances, holidays) from Excel (.xlsx) or CSV.

Flow used by the admin dashboard:
  1. Download a template (CSV or Excel) for the data type.
  2. Upload the filled file with dry_run=true -> every row is checked, nothing is saved.
  3. Fix any errors, upload again with dry_run=false -> rows are added or updated (matched by emp_code).

Rules:
  - Employees are matched by emp_code. Departments and offices are created when new.
  - Managers are linked in a second pass, so a manager can appear after their reports in the file.
  - Employees and leave balances are never deleted. With deactivate_missing, employees not in the file are set inactive
    (they can no longer use AskVKnow); the person doing the import is never deactivated.
  - A holiday file replaces the holiday calendar for the year(s) it contains.
  - Once employees are imported, the dataset is marked real: the "SYNTHETIC TEST DATA" label disappears
    and the synthetic seed never touches employee records again.
  - Sensitive columns (salary, bank, PAN, personal phone, date of birth) are deliberately not importable.
"""
from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import Department, Employee, Holiday, LeaveBalance, LeaveType, Location, Setting

MAX_ROWS = 20000

TEMPLATES: dict[str, dict] = {
    "employees": {
        "columns": ["emp_code", "full_name", "email", "designation", "department", "manager_emp_code", "office",
                    "join_date", "probation_end", "employment_type", "work_mode", "work_phone", "active"],
        "required": ["emp_code", "full_name", "email", "department", "office", "join_date"],
        "example": [["E1001", "Priya Sharma", "priya.sharma@yourcompany.com", "HR Manager", "Human Resources", "",
                     "Hyderabad - HITEC City (HQ)", "2021-04-01", "", "Full-time", "Hybrid", "+91 40 1234 5678", "yes"],
                    ["E1002", "Arjun Rao", "arjun.rao@yourcompany.com", "Software Engineer", "Engineering", "E1001",
                     "Hyderabad - HITEC City (HQ)", "2026-11-03", "2027-05-02", "Full-time", "Hybrid", "", "yes"]],
    },
    "leave_balances": {
        "columns": ["emp_code", "leave_code", "year", "entitled", "used", "pending"],
        "required": ["emp_code", "leave_code", "entitled"],
        "example": [["E1001", "EL", "2026", "18", "4", "0"], ["E1001", "CL", "2026", "8", "2", "1"]],
    },
    "holidays": {
        "columns": ["date", "name", "office", "optional"],
        "required": ["date", "name"],
        "example": [["2026-01-26", "Republic Day", "", "no"], ["2026-03-04", "Holi", "Hyderabad - HITEC City (HQ)", "yes"]],
    },
}
KINDS = tuple(TEMPLATES)
_HEADER_ALIASES = {
    "employee_code": "emp_code", "employee_id": "emp_code", "emp_id": "emp_code", "code": "emp_code",
    "name": "full_name", "employee_name": "full_name", "email_address": "email", "work_email": "email",
    "title": "designation", "job_title": "designation", "dept": "department", "manager": "manager_emp_code",
    "manager_code": "manager_emp_code", "manager_id": "manager_emp_code", "location": "office",
    "date_of_joining": "join_date", "doj": "join_date", "joining_date": "join_date",
    "probation_end_date": "probation_end", "type": "employment_type", "phone": "work_phone",
    "leave_type": "leave_code",
}
_KIND_ALIASES = {
    "employees": {},
    "leave_balances": {"name": "name"},
    "holidays": {"name": "name", "holiday": "name", "holiday_name": "name", "day": "date", "holiday_date": "date",
                 "location": "office", "code": "code"},
}


# --------------------------------------------------------------------------- reading files
def _norm_header(h, kind: str = "employees") -> str:
    key = re.sub(r"[^a-z0-9]+", "_", str(h or "").strip().lower()).strip("_")
    extra = _KIND_ALIASES.get(kind, {})
    return extra.get(key) or _HEADER_ALIASES.get(key, key)


def read_rows(filename: str, data: bytes, kind: str = "employees") -> list[dict[str, str]]:
    name = (filename or "").lower()
    if name.endswith(".xlsx"):
        from openpyxl import load_workbook
        try:
            wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"Couldn't open this Excel file: {exc}") from exc
        ws = wb.worksheets[0]
        rows = ws.iter_rows(values_only=True)
        header = next(rows, None)
        if not header:
            return []
        keys = [_norm_header(h, kind) for h in header]
        out = []
        for r in rows:
            vals = ["" if v is None else (v.isoformat()[:10] if isinstance(v, (date, datetime)) else
                                          (str(int(v)) if isinstance(v, float) and v.is_integer() else str(v)))
                    for v in r]
            if any(v.strip() for v in vals):
                out.append({k: v.strip() for k, v in zip(keys, vals) if k})
            if len(out) > MAX_ROWS:
                raise ValueError(f"At most {MAX_ROWS} rows per file")
        return out
    if name.endswith(".csv") or name.endswith(".txt"):
        text = data.decode("utf-8-sig", errors="replace")
        reader = csv.reader(io.StringIO(text))
        header = next(reader, None)
        if not header:
            return []
        keys = [_norm_header(h, kind) for h in header]
        out = []
        for r in reader:
            if any(c.strip() for c in r):
                out.append({k: v.strip() for k, v in zip(keys, r) if k})
            if len(out) > MAX_ROWS:
                raise ValueError(f"At most {MAX_ROWS} rows per file")
        return out
    raise ValueError("Upload an Excel (.xlsx) or CSV (.csv) file")


def _date(v: str) -> date | None:
    v = (v or "").strip()
    if not v:
        return None
    if re.fullmatch(r"\d{5}", v):  # Excel serial number that came through as text
        return date(1899, 12, 30) + timedelta(days=int(v))
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%d-%b-%Y", "%d %b %Y", "%d-%B-%Y", "%d %B %Y",
                "%Y/%m/%d"):
        try:
            return datetime.strptime(v[:20], fmt).date()
        except ValueError:
            continue
    raise ValueError(f"'{v}' is not a date (use YYYY-MM-DD or DD-MM-YYYY)")


def _bool(v: str, default: bool) -> bool:
    v = (v or "").strip().lower()
    if not v:
        return default
    if v in ("y", "yes", "true", "1", "active"):
        return True
    if v in ("n", "no", "false", "0", "inactive"):
        return False
    raise ValueError(f"'{v}' should be yes or no")


def _num(v: str, default: float | None = None) -> float:
    v = (v or "").strip()
    if not v:
        if default is None:
            raise ValueError("number missing")
        return default
    try:
        n = float(v)
    except ValueError as exc:
        raise ValueError(f"'{v}' is not a number") from exc
    if n < 0 or n > 1000:
        raise ValueError(f"'{v}' is out of range")
    return n


_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


# --------------------------------------------------------------------------- result
@dataclass
class ImportResult:
    kind: str
    dry_run: bool
    rows: int = 0
    created: int = 0
    updated: int = 0
    deactivated: int = 0
    errors: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def err(self, row: int, msg: str) -> None:
        if len(self.errors) < 200:
            self.errors.append({"row": row, "error": msg})

    def out(self) -> dict:
        ok = not self.errors
        return {"kind": self.kind, "dry_run": self.dry_run, "rows": self.rows, "valid": ok,
                "saved": ok and not self.dry_run, "created": self.created, "updated": self.updated,
                "deactivated": self.deactivated, "errors": self.errors, "warnings": self.warnings[:50]}


def _check_columns(rows: list[dict], kind: str, res: ImportResult) -> bool:
    if not rows:
        res.err(0, "The file has no data rows")
        return False
    missing = [c for c in TEMPLATES[kind]["required"] if c not in rows[0]]
    if missing:
        res.err(1, f"Missing column(s): {', '.join(missing)}. Download the template to see the expected headers.")
        return False
    return True


def _set(db: Session, key: str, value: str) -> None:
    row = db.get(Setting, key)
    if row:
        row.value = value
    else:
        db.add(Setting(key=key, value=value))


def mark_real(db: Session) -> None:
    """Remove the synthetic-data label and stop the seed from changing employee records."""
    _set(db, "dataset", "")
    _set(db, "dataset_source", "real")


# --------------------------------------------------------------------------- employees
def import_employees(db: Session, rows: list[dict], *, dry_run: bool, deactivate_missing: bool,
                     protect_email: str = "") -> ImportResult:
    res = ImportResult("employees", dry_run, rows=len(rows))
    if not _check_columns(rows, "employees", res):
        return res
    parsed: list[tuple[int, dict]] = []
    codes, emails = {}, {}
    for i, r in enumerate(rows, start=2):  # row 1 is the header
        try:
            code = r.get("emp_code", "").strip().upper()
            email = r.get("email", "").strip().lower()
            if not code or len(code) > 20:
                raise ValueError("emp_code is required (max 20 characters)")
            if not r.get("full_name"):
                raise ValueError("full_name is required")
            if not _EMAIL.match(email):
                raise ValueError(f"'{email}' is not a valid email")
            if not r.get("department"):
                raise ValueError("department is required")
            if not r.get("office"):
                raise ValueError("office is required")
            if code in codes:
                raise ValueError(f"emp_code {code} appears twice (also row {codes[code]})")
            if email in emails:
                raise ValueError(f"email {email} appears twice (also row {emails[email]})")
            codes[code], emails[email] = i, i
            join = _date(r.get("join_date", ""))
            if not join:
                raise ValueError("join_date is required")
            prob = _date(r.get("probation_end", ""))
            if prob and prob < join:
                raise ValueError("probation_end is before join_date")
            parsed.append((i, {
                "emp_code": code, "email": email, "full_name": r["full_name"][:200],
                "designation": (r.get("designation") or "Employee")[:120], "department": r["department"][:120],
                "office": r["office"][:120], "manager": (r.get("manager_emp_code") or "").strip().upper(),
                "join_date": join, "probation_end": prob,
                "employment_type": (r.get("employment_type") or "Full-time")[:30],
                "work_mode": (r.get("work_mode") or "Hybrid")[:30], "work_phone": (r.get("work_phone") or "")[:30],
                "active": _bool(r.get("active", ""), True)}))
        except ValueError as exc:
            res.err(i, str(exc))

    existing = {e.emp_code: e for e in db.scalars(select(Employee))}
    for i, row in parsed:
        m = row["manager"]
        if m and m not in codes and m not in existing:
            res.err(i, f"manager_emp_code {m} is not in the file or in AskVKnow")
        if m and m == row["emp_code"]:
            res.err(i, "an employee can't be their own manager")
    # manager loops (A -> B -> A)
    mgr_of = {row["emp_code"]: row["manager"] for _, row in parsed}
    for code in mgr_of:
        seen, cur = set(), code
        while cur and cur in mgr_of and cur not in seen:
            seen.add(cur)
            cur = mgr_of[cur]
        if cur and cur in seen and cur == code:
            res.err(codes[code], f"manager chain for {code} loops back to itself")
    if res.errors:
        return res

    by_email = {e.email.lower(): e for e in existing.values()}
    for _, row in parsed:
        other = by_email.get(row["email"])
        if other is not None and other.emp_code != row["emp_code"]:
            res.warnings.append(f"{row['email']} currently belongs to {other.emp_code} ({other.full_name}); "
                                f"it will move to {row['emp_code']} and {other.emp_code} will be deactivated")
    if dry_run:
        res.created = sum(1 for _, r in parsed if r["emp_code"] not in existing)
        res.updated = len(parsed) - res.created
        if deactivate_missing:
            res.deactivated = sum(1 for c, e in existing.items() if c not in codes and e.is_active
                                  and e.email.lower() != protect_email.lower())
        return res

    depts = {d.name.lower(): d for d in db.scalars(select(Department))}
    locs = {loc.name.lower(): loc for loc in db.scalars(select(Location))}
    # free emails that move between employee codes, so the unique constraint holds
    for _, row in parsed:
        other = by_email.get(row["email"])
        if other is not None and other.emp_code != row["emp_code"]:
            other.email = f"{other.emp_code.lower()}.replaced@invalid.local"
            other.entra_oid = None
            other.is_active = False
            res.deactivated += 1
    db.flush()
    saved: dict[str, Employee] = {}
    for _, row in parsed:
        dept = depts.get(row["department"].lower())
        if dept is None:
            dept = depts[row["department"].lower()] = Department(name=row["department"])
            db.add(dept)
        loc = locs.get(row["office"].lower())
        if loc is None:
            loc = locs[row["office"].lower()] = Location(name=row["office"], address="")
            db.add(loc)
            res.warnings.append(f"New office '{row['office']}' created; add its address in Onboarding settings")
        db.flush()
        e = existing.get(row["emp_code"])
        if e is None:
            e = Employee(emp_code=row["emp_code"])
            db.add(e)
            res.created += 1
        else:
            res.updated += 1
        if (e.email or "").lower() != row["email"]:
            e.entra_oid = None  # re-link to Entra on next sign-in with the new email
        e.email, e.full_name, e.designation = row["email"], row["full_name"], row["designation"]
        e.department_id, e.location_id = dept.id, loc.id
        e.join_date, e.probation_end = row["join_date"], row["probation_end"]
        e.employment_type, e.work_mode, e.work_phone = row["employment_type"], row["work_mode"], row["work_phone"]
        e.is_active = row["active"]
        saved[row["emp_code"]] = e
    db.flush()
    all_by_code = {**existing, **saved}
    for _, row in parsed:
        saved[row["emp_code"]].manager_id = all_by_code[row["manager"]].id if row["manager"] else None
    if deactivate_missing:
        for code, e in existing.items():
            if code not in codes and e.is_active and e.email.lower() != protect_email.lower():
                e.is_active = False
                res.deactivated += 1
    mark_real(db)
    db.commit()
    return res


# --------------------------------------------------------------------------- leave balances
def import_leave_balances(db: Session, rows: list[dict], *, dry_run: bool) -> ImportResult:
    res = ImportResult("leave_balances", dry_run, rows=len(rows))
    if not _check_columns(rows, "leave_balances", res):
        return res
    emps = {e.emp_code: e for e in db.scalars(select(Employee))}
    types = {t.code: t for t in db.scalars(select(LeaveType))}
    this_year = date.today().year
    parsed, seen = [], {}
    for i, r in enumerate(rows, start=2):
        try:
            code = r.get("emp_code", "").strip().upper()
            if code not in emps:
                raise ValueError(f"emp_code {code or '(blank)'} not found - import employees first")
            leave = r.get("leave_code", "").strip().upper()
            if not re.fullmatch(r"[A-Z0-9_]{1,20}", leave):
                raise ValueError("leave_code is required (e.g. EL, CL, SL)")
            yv = (r.get("year") or "").strip()
            if yv and not re.fullmatch(r"\d{4}", yv):
                raise ValueError(f"year '{yv}' should be like {this_year}")
            year = int(yv) if yv else this_year
            if not 2000 <= year <= 2100:
                raise ValueError("year looks wrong")
            entitled, used, pending = _num(r.get("entitled", "")), _num(r.get("used", ""), 0), _num(r.get("pending", ""), 0)
            if used + pending > entitled + 60:
                raise ValueError("used + pending is far above entitled")
            key = (code, leave, year)
            if key in seen:
                raise ValueError(f"duplicate of row {seen[key]}")
            seen[key] = i
            parsed.append((code, leave, year, entitled, used, pending))
        except ValueError as exc:
            res.err(i, str(exc))
    new_types = sorted({p[1] for p in parsed} - set(types))
    if new_types:
        res.warnings.append(f"New leave type(s) {', '.join(new_types)} will be created; set their names and rules "
                            "in the Leave Policy document")
    if res.errors:
        return res
    current = {(b.employee_id, b.leave_code, b.year): b for b in db.scalars(select(LeaveBalance))}
    for code, leave, year, entitled, used, pending in parsed:
        b = current.get((emps[code].id, leave, year))
        if b is None:
            res.created += 1
        else:
            res.updated += 1
        if dry_run:
            continue
        if leave not in types:
            types[leave] = LeaveType(code=leave, name=leave, annual_quota=entitled)
            db.add(types[leave])
            db.flush()
        if b is None:
            db.add(LeaveBalance(employee_id=emps[code].id, leave_code=leave, year=year, entitled=entitled,
                                used=used, pending=pending))
        else:
            b.entitled, b.used, b.pending = entitled, used, pending
    if not dry_run:
        db.commit()
    return res


# --------------------------------------------------------------------------- holidays
def import_holidays(db: Session, rows: list[dict], *, dry_run: bool, replace_year: bool = True) -> ImportResult:
    res = ImportResult("holidays", dry_run, rows=len(rows))
    if not _check_columns(rows, "holidays", res):
        return res
    locs = {loc.name.lower(): loc for loc in db.scalars(select(Location))}
    parsed = []
    for i, r in enumerate(rows, start=2):
        try:
            day = _date(r.get("date", ""))
            if not day:
                raise ValueError("date is required")
            name = (r.get("name") or "").strip()[:120]
            if not name:
                raise ValueError("name is required")
            office = (r.get("office") or "").strip()
            if office and office.lower() not in locs:
                raise ValueError(f"office '{office}' not found (leave blank for all offices)")
            parsed.append((day, name, locs[office.lower()].id if office else None, _bool(r.get("optional", ""), False)))
        except ValueError as exc:
            res.err(i, str(exc))
    if res.errors:
        return res
    years = sorted({p[0].year for p in parsed})
    old = [h for h in db.scalars(select(Holiday)) if h.day.year in years] if replace_year else []
    if replace_year and old:
        res.warnings.append(f"The existing {len(old)} holiday(s) for {', '.join(map(str, years))} will be replaced")
    res.created = len(parsed)
    if dry_run:
        return res
    for h in old:
        db.delete(h)  # holiday calendar rows for the same year are replaced by the new calendar
    for day, name, loc_id, optional in parsed:
        db.add(Holiday(day=day, name=name, location_id=loc_id, optional=optional))
    db.commit()
    return res


# --------------------------------------------------------------------------- templates
def template_csv(kind: str) -> bytes:
    t = TEMPLATES[kind]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(t["columns"])
    w.writerows(t["example"])
    return buf.getvalue().encode("utf-8-sig")


def template_xlsx(kind: str) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    t = TEMPLATES[kind]
    wb = Workbook()
    ws = wb.active
    ws.title = kind
    ws.append(t["columns"])
    for row in t["example"]:
        ws.append(row)
    for c, name in enumerate(t["columns"], start=1):
        cell = ws.cell(row=1, column=c)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1F4E79" if name in t["required"] else "5B7FA6")
        ws.column_dimensions[cell.column_letter].width = max(14, len(name) + 4)
    ws.freeze_panes = "A2"
    notes = wb.create_sheet("How to fill")
    notes.append(["Column", "Required", "Notes"])
    hints = {"join_date": "YYYY-MM-DD or DD-MM-YYYY", "probation_end": "blank if none",
             "manager_emp_code": "emp_code of the manager (blank for top of the org)",
             "office": "Office name; new offices are created", "active": "yes / no (default yes)",
             "year": "default: current year", "used": "default 0", "pending": "default 0",
             "optional": "yes for optional/restricted holidays", "leave_code": "EL, CL, SL, ML, PL ...",
             "email": "Must match the person's Microsoft 365 sign-in email"}
    for name in t["columns"]:
        notes.append([name, "yes" if name in t["required"] else "", hints.get(name, "")])
    notes.column_dimensions["A"].width, notes.column_dimensions["C"].width = 20, 60
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def run(db: Session, kind: str, filename: str, data: bytes, *, dry_run: bool, deactivate_missing: bool = False,
        protect_email: str = "") -> dict:
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    rows = read_rows(filename, data, kind)
    if kind == "employees":
        res = import_employees(db, rows, dry_run=dry_run, deactivate_missing=deactivate_missing,
                               protect_email=protect_email)
    elif kind == "leave_balances":
        res = import_leave_balances(db, rows, dry_run=dry_run)
    else:
        res = import_holidays(db, rows, dry_run=dry_run)
    if dry_run or res.errors:
        db.rollback()
    return res.out()
