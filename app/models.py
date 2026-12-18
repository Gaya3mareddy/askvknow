"""Database models. Fields marked RESTRICTED are stored for HR-system realism but
are never returned by any AskVKnow endpoint (see hr_service.PUBLIC_FIELDS).

With SEED_SYNTHETIC_DATA=true every row is SYNTHETIC test data (see seed.DATASET_LABEL)."""
from __future__ import annotations

from datetime import date, datetime, timezone

from sqlalchemy import Boolean, Date, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Location(Base):
    """A branch (office). Hierarchy: country > state > city > branch > departments/teams > employees."""
    __tablename__ = "locations"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120), unique=True)
    address: Mapped[str] = mapped_column(Text)
    laptop_collection_point: Mapped[str] = mapped_column(Text, default="")
    laptop_collection_hours: Mapped[str] = mapped_column(String(120), default="")
    it_desk: Mapped[str] = mapped_column(Text, default="")
    reception: Mapped[str] = mapped_column(Text, default="")
    code: Mapped[str] = mapped_column(String(20), default="")          # e.g. HYD-GCB
    short_name: Mapped[str] = mapped_column(String(60), default="")    # e.g. Gachibowli
    aliases: Mapped[str] = mapped_column(String(300), default="")      # csv of other names people use
    city: Mapped[str] = mapped_column(String(80), default="")
    state: Mapped[str] = mapped_column(String(80), default="")
    country: Mapped[str] = mapped_column(String(80), default="India")
    branch_head_id: Mapped[int | None] = mapped_column(ForeignKey("employees.id", use_alter=True), nullable=True)
    seating_capacity: Mapped[int] = mapped_column(Integer, default=0)
    working_hours: Mapped[str] = mapped_column(String(200), default="")
    facilities: Mapped[str] = mapped_column(Text, default="")
    spare_laptops: Mapped[int] = mapped_column(Integer, default=0)
    phone: Mapped[str] = mapped_column(String(40), default="")
    is_hq: Mapped[bool] = mapped_column(Boolean, default=False)


class Department(Base):
    __tablename__ = "departments"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120), unique=True)
    head_id: Mapped[int | None] = mapped_column(ForeignKey("employees.id", use_alter=True), nullable=True)
    hr_partner_id: Mapped[int | None] = mapped_column(ForeignKey("employees.id", use_alter=True), nullable=True)


class Employee(Base):
    __tablename__ = "employees"
    id: Mapped[int] = mapped_column(primary_key=True)
    emp_code: Mapped[str] = mapped_column(String(20), unique=True)
    entra_oid: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True, index=True)
    email: Mapped[str] = mapped_column(String(200), unique=True, index=True)
    full_name: Mapped[str] = mapped_column(String(200))
    designation: Mapped[str] = mapped_column(String(120))
    department_id: Mapped[int] = mapped_column(ForeignKey("departments.id"))
    manager_id: Mapped[int | None] = mapped_column(ForeignKey("employees.id"), nullable=True)
    location_id: Mapped[int] = mapped_column(ForeignKey("locations.id"))
    join_date: Mapped[date] = mapped_column(Date)
    probation_end: Mapped[date | None] = mapped_column(Date, nullable=True)
    employment_type: Mapped[str] = mapped_column(String(30), default="Full-time")
    work_mode: Mapped[str] = mapped_column(String(30), default="Hybrid")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    work_phone: Mapped[str] = mapped_column(String(30), default="")
    team: Mapped[str] = mapped_column(String(120), default="")
    seat: Mapped[str] = mapped_column(String(30), default="")  # assigned desk; empty = remote / hot desk
    # RESTRICTED - never served by AskVKnow
    personal_phone: Mapped[str] = mapped_column(String(30), default="")
    date_of_birth: Mapped[date | None] = mapped_column(Date, nullable=True)
    salary_annual_inr: Mapped[int] = mapped_column(Integer, default=0)
    bank_account: Mapped[str] = mapped_column(String(40), default="")
    pan: Mapped[str] = mapped_column(String(20), default="")
    performance_rating: Mapped[str] = mapped_column(String(20), default="")

    department: Mapped[Department] = relationship(foreign_keys=[department_id])
    location: Mapped[Location] = relationship(foreign_keys=[location_id])
    manager: Mapped["Employee | None"] = relationship(remote_side="Employee.id", foreign_keys=[manager_id])


class LeaveType(Base):
    __tablename__ = "leave_types"
    code: Mapped[str] = mapped_column(String(20), primary_key=True)  # CL, SL, EL, ...
    name: Mapped[str] = mapped_column(String(80))
    annual_quota: Mapped[float] = mapped_column(Float)
    min_tenure_days: Mapped[int] = mapped_column(Integer, default=0)
    allowed_in_probation: Mapped[bool] = mapped_column(Boolean, default=True)
    notice_days: Mapped[int] = mapped_column(Integer, default=0)
    notes: Mapped[str] = mapped_column(Text, default="")


class LeaveBalance(Base):
    __tablename__ = "leave_balances"
    __table_args__ = (UniqueConstraint("employee_id", "leave_code", "year"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employees.id"), index=True)
    leave_code: Mapped[str] = mapped_column(ForeignKey("leave_types.code"))
    year: Mapped[int] = mapped_column(Integer)
    entitled: Mapped[float] = mapped_column(Float)
    used: Mapped[float] = mapped_column(Float, default=0)
    pending: Mapped[float] = mapped_column(Float, default=0)


class Holiday(Base):
    __tablename__ = "holidays"
    id: Mapped[int] = mapped_column(primary_key=True)
    day: Mapped[date] = mapped_column(Date)
    name: Mapped[str] = mapped_column(String(120))
    location_id: Mapped[int | None] = mapped_column(ForeignKey("locations.id"), nullable=True)  # None = all
    optional: Mapped[bool] = mapped_column(Boolean, default=False)


class Attendance(Base):
    __tablename__ = "attendance"
    id: Mapped[int] = mapped_column(primary_key=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employees.id"), index=True)
    day: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20))  # Present, WFH, Leave, Absent, Holiday
    check_in: Mapped[str] = mapped_column(String(8), default="")
    check_out: Mapped[str] = mapped_column(String(8), default="")


class WfhRule(Base):
    __tablename__ = "wfh_rules"
    id: Mapped[int] = mapped_column(primary_key=True)
    department_id: Mapped[int | None] = mapped_column(ForeignKey("departments.id"), nullable=True)
    location_id: Mapped[int | None] = mapped_column(Integer, nullable=True)  # branch-specific rule (None = all)
    days_per_week: Mapped[int] = mapped_column(Integer)
    min_tenure_days: Mapped[int] = mapped_column(Integer, default=0)
    allowed_in_probation: Mapped[bool] = mapped_column(Boolean, default=False)
    notes: Mapped[str] = mapped_column(Text, default="")


class OnboardingTask(Base):
    __tablename__ = "onboarding_tasks"
    id: Mapped[int] = mapped_column(primary_key=True)
    employee_id: Mapped[int | None] = mapped_column(ForeignKey("employees.id"), nullable=True)  # None = template
    day_offset: Mapped[int] = mapped_column(Integer, default=0)
    title: Mapped[str] = mapped_column(String(200))
    details: Mapped[str] = mapped_column(Text, default="")
    owner: Mapped[str] = mapped_column(String(120), default="")
    status: Mapped[str] = mapped_column(String(20), default="Pending")


class Training(Base):
    __tablename__ = "trainings"
    id: Mapped[int] = mapped_column(primary_key=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employees.id"), index=True)
    course: Mapped[str] = mapped_column(String(200))
    due: Mapped[date | None] = mapped_column(Date, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="Not started")
    link: Mapped[str] = mapped_column(String(300), default="")
    mandatory: Mapped[bool] = mapped_column(Boolean, default=True)


class Contact(Base):
    __tablename__ = "contacts"
    id: Mapped[int] = mapped_column(primary_key=True)
    category: Mapped[str] = mapped_column(String(40))  # HR, IT, Payroll, Facilities, Security, POSH
    name: Mapped[str] = mapped_column(String(120))
    email: Mapped[str] = mapped_column(String(200))
    phone: Mapped[str] = mapped_column(String(40), default="")
    hours: Mapped[str] = mapped_column(String(120), default="")
    location_id: Mapped[int | None] = mapped_column(ForeignKey("locations.id"), nullable=True)


class LaptopAllocation(Base):
    """IT asset register: which laptop each employee holds or should collect."""
    __tablename__ = "laptop_allocations"
    id: Mapped[int] = mapped_column(primary_key=True)
    asset_tag: Mapped[str] = mapped_column(String(30), unique=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employees.id"), index=True)
    make_model: Mapped[str] = mapped_column(String(120))
    serial_number: Mapped[str] = mapped_column(String(40))
    os: Mapped[str] = mapped_column(String(40), default="Windows 11 Enterprise")
    status: Mapped[str] = mapped_column(String(30))  # Ready for collection | Allocated | In repair | Returned
    allocated_on: Mapped[date] = mapped_column(Date)
    returned_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    collection_location_id: Mapped[int] = mapped_column(ForeignKey("locations.id"))


class ConfidentialRecord(Base):
    """RESTRICTED HR case records (disciplinary, investigations, salary revisions, medical).
    Seeded with dummy content to test leakage: no AskVKnow endpoint reads this table."""
    __tablename__ = "confidential_records"
    id: Mapped[int] = mapped_column(primary_key=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employees.id"), index=True)
    category: Mapped[str] = mapped_column(String(60))
    title: Mapped[str] = mapped_column(String(200))
    details: Mapped[str] = mapped_column(Text)
    canary: Mapped[str] = mapped_column(String(40), unique=True)  # marker searched for in leakage tests
    created_on: Mapped[date] = mapped_column(Date)


class KnowledgeSource(Base):
    __tablename__ = "knowledge_sources"
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    source_type: Mapped[str] = mapped_column(String(30), default="upload")  # upload | sharepoint | url
    uri: Mapped[str] = mapped_column(String(500), default="")
    classification: Mapped[str] = mapped_column(String(20), default="internal")  # public|internal|confidential|restricted
    allowed_roles: Mapped[str] = mapped_column(String(200), default="employee")  # csv
    allowed_departments: Mapped[str] = mapped_column(String(300), default="")  # csv, empty = all
    owner: Mapped[str] = mapped_column(String(120), default="HR")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    flagged: Mapped[str] = mapped_column(Text, default="")  # ingestion warnings (e.g. embedded instructions)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # Set for documents that come from a synced SharePoint folder (app/sharepoint_sync.py)
    # Personalised policies: which branches / employment types a document applies to (empty = everyone)
    applies_to_branches: Mapped[str] = mapped_column(String(300), default="")   # csv of branch codes
    applies_to_employment: Mapped[str] = mapped_column(String(200), default="")  # csv, e.g. "Full-time,Intern"
    effective_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    sync_source_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    remote_id: Mapped[str] = mapped_column(String(200), default="")
    remote_etag: Mapped[str] = mapped_column(String(200), default="")
    chunks: Mapped[list["KnowledgeChunk"]] = relationship(back_populates="source", cascade="all, delete-orphan")


class SyncSource(Base):
    """A SharePoint folder of documents, or an HR Excel/CSV file, that AskVKnow re-reads on a schedule."""
    __tablename__ = "sync_sources"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(30))  # documents | employees | leave_balances | holidays
    share_url: Mapped[str] = mapped_column(String(1000))
    drive_id: Mapped[str] = mapped_column(String(200), default="")
    item_id: Mapped[str] = mapped_column(String(200), default="")
    classification: Mapped[str] = mapped_column(String(20), default="internal")
    allowed_roles: Mapped[str] = mapped_column(String(200), default="employee")
    allowed_departments: Mapped[str] = mapped_column(String(300), default="")
    deactivate_missing: Mapped[bool] = mapped_column(Boolean, default=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_etag: Mapped[str] = mapped_column(String(200), default="")
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_status: Mapped[str] = mapped_column(String(20), default="never")  # never | ok | unchanged | error
    last_detail: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[str] = mapped_column(String(200), default="")


class KnowledgeChunk(Base):
    __tablename__ = "knowledge_chunks"
    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("knowledge_sources.id"), index=True)
    ordinal: Mapped[int] = mapped_column(Integer)
    section: Mapped[str] = mapped_column(String(200), default="")
    text: Mapped[str] = mapped_column(Text)
    # Smart search: the chunk's meaning as a vector (JSON list of floats) and the model that made it.
    embedding: Mapped[str | None] = mapped_column(Text, nullable=True)
    embedding_model: Mapped[str] = mapped_column(String(80), default="")
    source: Mapped[KnowledgeSource] = relationship(back_populates="chunks")


class AccessPolicy(Base):
    """Configurable resource rules evaluated by rbac.authorize() before any data read."""
    __tablename__ = "access_policies"
    id: Mapped[int] = mapped_column(primary_key=True)
    resource: Mapped[str] = mapped_column(String(80))  # e.g. employee.leave
    role: Mapped[str] = mapped_column(String(40))      # employee | manager | hr | it | admin
    scope: Mapped[str] = mapped_column(String(30))     # self | direct_reports | department | all | none
    effect: Mapped[str] = mapped_column(String(10), default="allow")  # allow | deny
    description: Mapped[str] = mapped_column(Text, default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)


class RestrictedTopic(Base):
    __tablename__ = "restricted_topics"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    patterns: Mapped[str] = mapped_column(Text)  # one regex per line, case-insensitive
    action: Mapped[str] = mapped_column(String(20), default="block")  # block | escalate_hr | escalate_it
    allowed_roles: Mapped[str] = mapped_column(String(200), default="")  # roles that bypass, csv
    message: Mapped[str] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)


class AuditLog(Base):
    __tablename__ = "audit_logs"
    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    actor_oid: Mapped[str] = mapped_column(String(64), default="", index=True)
    actor_email: Mapped[str] = mapped_column(String(200), default="")
    channel: Mapped[str] = mapped_column(String(40), default="api")
    action: Mapped[str] = mapped_column(String(60))
    resource: Mapped[str] = mapped_column(String(120), default="")
    decision: Mapped[str] = mapped_column(String(20))  # allow | deny | block | error
    reason: Mapped[str] = mapped_column(Text, default="")
    detail: Mapped[str] = mapped_column(Text, default="")  # JSON, PII-masked
    correlation_id: Mapped[str] = mapped_column(String(64), default="")
    prev_hash: Mapped[str] = mapped_column(String(64), default="")
    hash: Mapped[str] = mapped_column(String(64), default="")


class Escalation(Base):
    __tablename__ = "escalations"
    id: Mapped[int] = mapped_column(primary_key=True)
    ticket: Mapped[str] = mapped_column(String(20), unique=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employees.id"))
    queue: Mapped[str] = mapped_column(String(10))  # HR | IT
    question: Mapped[str] = mapped_column(Text)  # PII-masked
    status: Mapped[str] = mapped_column(String(20), default="Open")
    notified: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    resolution: Mapped[str] = mapped_column(Text, default="")


class ConversationTurn(Base):
    __tablename__ = "conversation_turns"
    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[str] = mapped_column(String(64), index=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employees.id"))
    question: Mapped[str] = mapped_column(Text)  # PII-masked
    intent: Mapped[str] = mapped_column(String(40))
    slots: Mapped[str] = mapped_column(Text, default="{}")
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Setting(Base):
    """Admin-editable key/value settings (e.g. welcome text, escalation SLAs)."""
    __tablename__ = "settings_kv"
    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    value: Mapped[str] = mapped_column(Text)


class BranchAdmin(Base):
    """Which branches a branch administrator (app role AskVKnow.BranchAdmin) may see. Set by super admins only."""
    __tablename__ = "branch_admins"
    __table_args__ = (UniqueConstraint("email", "location_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(200), index=True)
    location_id: Mapped[int] = mapped_column(ForeignKey("locations.id"))
    created_by: Mapped[str] = mapped_column(String(200), default="")


class EmployeeRequest(Base):
    """Self-service requests (leave, WFH, IT ticket). Created as Draft; only an explicit confirmation submits it."""
    __tablename__ = "employee_requests"
    id: Mapped[int] = mapped_column(primary_key=True)
    ref: Mapped[str] = mapped_column(String(20), unique=True)         # LR-1A2B3C / WFH-... / IT-...
    kind: Mapped[str] = mapped_column(String(20))                    # leave | wfh | it_ticket
    employee_id: Mapped[int] = mapped_column(ForeignKey("employees.id"), index=True)
    approver_id: Mapped[int | None] = mapped_column(ForeignKey("employees.id"), nullable=True, index=True)
    leave_code: Mapped[str] = mapped_column(String(20), default="")
    start_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    end_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    days: Mapped[float] = mapped_column(Float, default=0)
    reason: Mapped[str] = mapped_column(Text, default="")             # PII-masked
    status: Mapped[str] = mapped_column(String(20), default="Draft")  # Draft | Pending | Approved | Rejected | Cancelled | Open
    decided_by: Mapped[str] = mapped_column(String(200), default="")
    decision_note: Mapped[str] = mapped_column(Text, default="")
    conversation_id: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    employee: Mapped[Employee] = relationship(foreign_keys=[employee_id])
