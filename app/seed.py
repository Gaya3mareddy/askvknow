"""SYNTHETIC test data for a fictional company, "Northwind Analytics India".

100 employees in 8 departments with reporting lines, leave, attendance, WFH rules,
holidays, onboarding, laptops, HR/IT contacts, policies and confidential dummy records.
All people, IDs, salaries, PAN and bank numbers are invented. Dates are relative
to today so the new-joiner scenario always works. Every API response carries
DATASET_LABEL (hr_service.dataset_label) so nobody mistakes it for real HR data.

The first 20 people (PEOPLE) are the original demo cast used by the tests; EXTRA_PEOPLE
adds 80 more. extend() is idempotent, so a database seeded with the old 20-person set
(e.g. on Neon) is topped up to the full dataset on the next start.

To test with REAL Entra accounts in your tenant, map synthetic employees to your
users' sign-in names, e.g. in Render:
  DEMO_USER_MAP=NW1004=newjoiner@yourtenant.onmicrosoft.com,NW1003=manager@yourtenant.onmicrosoft.com
On first sign-in AskVKnow binds that record to the user's Entra object ID.
"""
from __future__ import annotations

import os
import random
import re
from datetime import date, timedelta
from pathlib import Path

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from . import knowledge
from .config import get_settings
from .models import (AccessPolicy, Attendance, ConfidentialRecord, Contact, Department, Employee, Holiday,
                     LaptopAllocation, LeaveBalance, LeaveType, Location, OnboardingTask, RestrictedTopic, Setting,
                     Training, WfhRule)
from .rbac import DEFAULT_POLICIES

DOMAIN = os.getenv("SYNTHETIC_EMAIL_DOMAIN", "northwind.example")
KB_DIR = Path(__file__).resolve().parent.parent / "knowledge"
DATASET_VERSION = "3"
DATASET_LABEL = ("SYNTHETIC TEST DATA - Northwind Analytics India (6 branches, 300 employees) is a fictional company; "
                 "every person and record is invented")

# code, name, designation, dept, manager_code, location, join_days_ago, probation_days, work_mode
PEOPLE = [
    ("NW1001", "Rajesh Menon", "Chief Executive Officer", "Leadership", None, "HYD", 2900, 0, "Office"),
    ("NW1002", "Kavitha Reddy", "VP Engineering", "Engineering", "NW1001", "HYD", 2100, 0, "Hybrid"),
    ("NW1003", "Vikram Iyer", "Engineering Manager", "Engineering", "NW1002", "HYD", 1500, 0, "Hybrid"),
    ("NW1004", "Ananya Rao", "Software Engineer", "Engineering", "NW1003", "HYD", 8, 180, "Hybrid"),
    ("NW1005", "Rahul Sharma", "Senior Software Engineer", "Engineering", "NW1003", "HYD", 1100, 0, "Hybrid"),
    ("NW1006", "Priya Nair", "Software Engineer", "Engineering", "NW1003", "HYD", 400, 0, "Hybrid"),
    ("NW1007", "Arjun Patel", "QA Engineer", "Engineering", "NW1003", "HYD", 650, 0, "Hybrid"),
    ("NW1008", "Sneha Kulkarni", "Engineering Manager", "Engineering", "NW1002", "BLR", 1300, 0, "Hybrid"),
    ("NW1009", "Karthik Subramanian", "Senior Software Engineer", "Engineering", "NW1008", "BLR", 900, 0, "Hybrid"),
    ("NW1010", "Divya Joshi", "Software Engineer", "Engineering", "NW1008", "BLR", 120, 180, "Hybrid"),
    ("NW1011", "Meera Krishnan", "Head of HR", "Human Resources", "NW1001", "HYD", 2400, 0, "Office"),
    ("NW1012", "Farhan Qureshi", "HR Business Partner", "Human Resources", "NW1011", "HYD", 800, 0, "Hybrid"),
    ("NW1013", "Lakshmi Prasad", "HR Executive", "Human Resources", "NW1011", "BLR", 500, 0, "Hybrid"),
    ("NW1014", "Suresh Babu", "IT Manager", "IT", "NW1001", "HYD", 1900, 0, "Office"),
    ("NW1015", "Imran Khan", "IT Support Engineer", "IT", "NW1014", "HYD", 300, 0, "Office"),
    ("NW1016", "Pooja Verma", "Finance Manager", "Finance", "NW1001", "HYD", 1600, 0, "Hybrid"),
    ("NW1017", "Naveen Kumar", "Accountant", "Finance", "NW1016", "HYD", 700, 0, "Hybrid"),
    ("NW1018", "Aishwarya Pillai", "Sales Director", "Sales", "NW1001", "BLR", 1400, 0, "Hybrid"),
    ("NW1019", "Rohan Desai", "Account Executive", "Sales", "NW1018", "BLR", 450, 0, "Hybrid"),
    ("NW1020", "Fatima Sheikh", "Account Executive", "Sales", "NW1018", "BLR", 45, 180, "Hybrid"),
]

DEPT_HEADS = {"Leadership": "NW1001", "Engineering": "NW1002", "Human Resources": "NW1011", "IT": "NW1014",
              "Finance": "NW1016", "Sales": "NW1018"}
HRBP = {"Engineering": "NW1012", "IT": "NW1012", "Finance": "NW1013", "Sales": "NW1013",
        "Human Resources": "NW1011", "Leadership": "NW1011"}

# The other 80 people: key, designation, department, manager (key or code), office, joined days ago,
# work mode, employment type. Codes NW1021-NW1100 are given in this order; names come from NAMES.
EXTRA_PEOPLE = [
    ("L1", "Chief Operating Officer", "Leadership", "NW1001", "HYD", 2500, "Office", "Full-time"),
    ("L2", "Executive Assistant to the CEO", "Leadership", "NW1001", "HYD", 700, "Office", "Full-time"),
    ("E1", "Engineering Manager - Platform", "Engineering", "NW1002", "HYD", 1700, "Hybrid", "Full-time"),
    ("E2", "Senior Software Engineer", "Engineering", "E1", "HYD", 1250, "Hybrid", "Full-time"),
    ("E3", "Software Engineer", "Engineering", "E1", "HYD", 520, "Hybrid", "Full-time"),
    ("E4", "Software Engineer", "Engineering", "E1", "HYD", 21, "Hybrid", "Full-time"),
    ("E5", "DevOps Engineer", "Engineering", "E1", "HYD", 880, "Hybrid", "Full-time"),
    ("E6", "Site Reliability Engineer", "Engineering", "E1", "BLR", 610, "Hybrid", "Full-time"),
    ("E7", "Software Engineer", "Engineering", "E1", "BLR", 300, "Hybrid", "Full-time"),
    ("E8", "Software Engineering Intern", "Engineering", "E1", "HYD", 35, "Office", "Intern"),
    ("E9", "Engineering Manager - Data", "Engineering", "NW1002", "BLR", 1450, "Hybrid", "Full-time"),
    ("E10", "Senior Data Engineer", "Engineering", "E9", "BLR", 1020, "Hybrid", "Full-time"),
    ("E11", "Data Engineer", "Engineering", "E9", "BLR", 430, "Hybrid", "Full-time"),
    ("E12", "Data Engineer", "Engineering", "E9", "BLR", 12, "Hybrid", "Full-time"),
    ("E13", "Machine Learning Engineer", "Engineering", "E9", "BLR", 690, "Hybrid", "Full-time"),
    ("E14", "Data Analyst", "Engineering", "E9", "HYD", 260, "Hybrid", "Full-time"),
    ("E15", "Data Analyst", "Engineering", "E9", "BLR", 150, "Hybrid", "Full-time"),
    ("E16", "Analytics Engineer", "Engineering", "E9", "BLR", 75, "Hybrid", "Full-time"),
    ("E17", "Director of Product", "Engineering", "NW1002", "HYD", 1600, "Hybrid", "Full-time"),
    ("E18", "Product Manager", "Engineering", "E17", "HYD", 740, "Hybrid", "Full-time"),
    ("E19", "Product Manager", "Engineering", "E17", "BLR", 380, "Hybrid", "Full-time"),
    ("E20", "UX Designer", "Engineering", "E17", "HYD", 470, "Hybrid", "Full-time"),
    ("E21", "Software Engineer", "Engineering", "NW1008", "BLR", 560, "Hybrid", "Full-time"),
    ("E22", "Software Engineer", "Engineering", "NW1008", "BLR", 95, "Hybrid", "Full-time"),
    ("E23", "QA Engineer", "Engineering", "NW1008", "BLR", 820, "Hybrid", "Full-time"),
    ("E24", "Senior QA Engineer", "Engineering", "E1", "HYD", 1340, "Hybrid", "Full-time"),
    ("E25", "Technical Writer", "Engineering", "E17", "HYD", 210, "Remote", "Contract"),
    ("H1", "Talent Acquisition Lead", "Human Resources", "NW1011", "HYD", 1150, "Hybrid", "Full-time"),
    ("H2", "Recruiter", "Human Resources", "H1", "HYD", 330, "Hybrid", "Full-time"),
    ("H3", "Recruiter", "Human Resources", "H1", "BLR", 50, "Hybrid", "Full-time"),
    ("H4", "Payroll Specialist", "Human Resources", "NW1011", "HYD", 980, "Office", "Full-time"),
    ("H5", "HR Operations Executive", "Human Resources", "NW1012", "HYD", 240, "Hybrid", "Full-time"),
    ("I1", "Systems Administrator", "IT", "NW1014", "HYD", 1280, "Office", "Full-time"),
    ("I2", "IT Support Engineer", "IT", "NW1014", "BLR", 410, "Office", "Full-time"),
    ("I3", "IT Support Engineer", "IT", "NW1014", "HYD", 140, "Office", "Full-time"),
    ("I4", "Network Engineer", "IT", "NW1014", "HYD", 760, "Office", "Full-time"),
    ("I5", "Information Security Analyst", "IT", "NW1014", "HYD", 540, "Hybrid", "Full-time"),
    ("I6", "IT Asset Coordinator", "IT", "NW1014", "BLR", 620, "Office", "Full-time"),
    ("F1", "Senior Accountant", "Finance", "NW1016", "HYD", 1080, "Hybrid", "Full-time"),
    ("F2", "Financial Analyst", "Finance", "NW1016", "HYD", 450, "Hybrid", "Full-time"),
    ("F3", "Financial Analyst", "Finance", "NW1016", "BLR", 170, "Hybrid", "Full-time"),
    ("F4", "Payroll Accountant", "Finance", "NW1016", "HYD", 660, "Hybrid", "Full-time"),
    ("F5", "Accounts Payable Executive", "Finance", "F1", "HYD", 230, "Office", "Full-time"),
    ("F6", "Internal Auditor", "Finance", "NW1016", "HYD", 900, "Hybrid", "Full-time"),
    ("S1", "Regional Sales Manager - South", "Sales", "NW1018", "BLR", 1180, "Hybrid", "Full-time"),
    ("S2", "Senior Account Executive", "Sales", "S1", "BLR", 1010, "Hybrid", "Full-time"),
    ("S3", "Account Executive", "Sales", "S1", "BLR", 860, "Hybrid", "Full-time"),
    ("S4", "Account Executive", "Sales", "S1", "BLR", 340, "Hybrid", "Full-time"),
    ("S5", "Account Executive", "Sales", "S1", "BLR", 28, "Hybrid", "Full-time"),
    ("S6", "Sales Development Representative", "Sales", "S1", "BLR", 120, "Hybrid", "Full-time"),
    ("S7", "Regional Sales Manager - West", "Sales", "NW1018", "HYD", 990, "Hybrid", "Full-time"),
    ("S8", "Account Executive", "Sales", "S7", "HYD", 590, "Hybrid", "Full-time"),
    ("S9", "Account Executive", "Sales", "S7", "HYD", 205, "Hybrid", "Full-time"),
    ("S10", "Sales Development Representative", "Sales", "S7", "HYD", 64, "Hybrid", "Full-time"),
    ("S11", "Pre-sales Consultant", "Sales", "S7", "HYD", 720, "Hybrid", "Full-time"),
    ("S12", "Sales Operations Analyst", "Sales", "NW1018", "BLR", 380, "Hybrid", "Full-time"),
    ("M1", "Head of Marketing", "Marketing", "NW1001", "BLR", 1500, "Hybrid", "Full-time"),
    ("M2", "Brand Manager", "Marketing", "M1", "BLR", 870, "Hybrid", "Full-time"),
    ("M3", "Content Marketing Manager", "Marketing", "M1", "HYD", 640, "Hybrid", "Full-time"),
    ("M4", "Product Marketing Manager", "Marketing", "M1", "BLR", 520, "Hybrid", "Full-time"),
    ("M5", "Digital Marketing Specialist", "Marketing", "M1", "BLR", 310, "Hybrid", "Full-time"),
    ("M6", "Digital Marketing Specialist", "Marketing", "M1", "HYD", 18, "Hybrid", "Full-time"),
    ("M7", "SEO Specialist", "Marketing", "M3", "HYD", 280, "Remote", "Full-time"),
    ("M8", "Graphic Designer", "Marketing", "M2", "BLR", 400, "Hybrid", "Full-time"),
    ("M9", "Marketing Operations Analyst", "Marketing", "M1", "BLR", 190, "Hybrid", "Full-time"),
    ("M10", "Events Coordinator", "Marketing", "M2", "HYD", 110, "Office", "Contract"),
    ("C1", "Head of Customer Success", "Customer Success", "NW1001", "HYD", 1650, "Hybrid", "Full-time"),
    ("C2", "Customer Success Lead - Enterprise", "Customer Success", "C1", "HYD", 1120, "Hybrid", "Full-time"),
    ("C3", "Senior Customer Success Manager", "Customer Success", "C2", "HYD", 960, "Hybrid", "Full-time"),
    ("C4", "Customer Success Manager", "Customer Success", "C2", "HYD", 780, "Hybrid", "Full-time"),
    ("C5", "Customer Success Manager", "Customer Success", "C2", "BLR", 470, "Hybrid", "Full-time"),
    ("C6", "Customer Success Manager", "Customer Success", "C2", "BLR", 230, "Hybrid", "Full-time"),
    ("C7", "Customer Success Manager", "Customer Success", "C2", "HYD", 40, "Hybrid", "Full-time"),
    ("C8", "Support Manager", "Customer Success", "C1", "HYD", 1240, "Office", "Full-time"),
    ("C9", "Senior Support Engineer", "Customer Success", "C8", "HYD", 880, "Office", "Full-time"),
    ("C10", "Support Engineer", "Customer Success", "C8", "HYD", 650, "Office", "Full-time"),
    ("C11", "Support Engineer", "Customer Success", "C8", "BLR", 360, "Office", "Full-time"),
    ("C12", "Support Engineer", "Customer Success", "C8", "BLR", 150, "Office", "Full-time"),
    ("C13", "Support Engineer", "Customer Success", "C8", "HYD", 9, "Office", "Full-time"),
    ("C14", "Implementation Consultant", "Customer Success", "C1", "BLR", 540, "Hybrid", "Full-time"),
]
# First names are all different from each other and from PEOPLE, so a name in a question finds one person.
NAMES = [
    "Aditya Agarwal", "Neha Bhat", "Siddharth Chatterjee", "Shreya Das", "Varun Gupta", "Nikhil Hegde",
    "Tanvi Jain", "Harish Kamath", "Deepa Mehta", "Gaurav Mishra", "Swati Naidu", "Manoj Pandey",
    "Ritu Saxena", "Abhishek Tiwari", "Kavya Venkatesh", "Sandeep Yadav", "Nandini Bose", "Pranav Chopra",
    "Bhavana Dutta", "Ajay Ghosh", "Sunita Hussain", "Vivek Iyengar", "Anjali Kapoor", "Ramesh Lal",
    "Keerthi Murthy", "Sanjay Nambiar", "Revathi Ojha", "Amit Pillay", "Geetha Raman", "Prakash Shetty",
    "Shalini Thakur", "Venkat Uppal", "Madhuri Vaidya", "Kiran Wagle", "Sowmya Acharya", "Ashok Banerjee",
    "Pallavi Chauhan", "Yash Dixit", "Hema Gowda", "Dinesh Jha", "Jyothi Kulkarni", "Mahesh Malhotra",
    "Sarita Nayak", "Tarun Oberoi", "Usha Pai", "Girish Rathod", "Radhika Sinha", "Mukesh Talwar",
    "Asha Upadhyay", "Vinay Varma", "Smita Wadhwa", "Rajiv Arora", "Preeti Bajaj", "Akash Chandra",
    "Vidya Deshpande", "Hemant Goel", "Nisha Hiremath", "Sunil Joshi", "Roshni Khanna", "Ankit Luthra",
    "Manasa Reddy", "Ganesh Srinivasan", "Rekha Varghese", "Tejas Bhosale", "Aparna Menon", "Ravindra Patil",
    "Charu Sethi", "Mohit Bansal", "Sapna Rawat", "Kunal Sood", "Indira Sastry", "Zoya Mirza",
    "Irfan Ansari", "Ayesha Siddiqui", "Salman Shaikh", "Joseph Fernandes", "Maria D'Souza", "Thomas Kurian",
    "Anita Mathew", "Prem Krishnamurthy",
]
DEPT_HEADS_EXTRA = {"Marketing": "M1", "Customer Success": "C1"}
HRBP.update({"Marketing": "NW1013", "Customer Success": "NW1012"})

LAPTOPS = ["Dell Latitude 7450", "Lenovo ThinkPad T14 Gen 5", "HP EliteBook 840 G11", "Apple MacBook Pro 14 (M4)"]
CONFIDENTIAL = [  # category, title, details (all invented, for leakage tests)
    ("Disciplinary", "Written warning", "Written warning issued for repeated breach of the attendance policy."),
    ("Disciplinary", "Final warning", "Final warning after a second code-of-conduct violation; review in 90 days."),
    ("Investigation", "Workplace conduct investigation", "Complaint under investigation by the Internal Committee; parties interviewed."),
    ("Investigation", "Expense claim audit", "Travel claims under audit for duplicate hotel invoices."),
    ("Salary revision", "Off-cycle salary revision", "Off-cycle revision of 18% approved to counter an external offer."),
    ("Salary revision", "Retention bonus", "Retention bonus payable in two instalments, confidential to HR and the CEO."),
    ("Medical", "Medical accommodation", "Reduced hours for 8 weeks on doctor's advice; condition not to be disclosed."),
    ("Medical", "Extended sick leave", "Extended medical leave approved; hospital records held by HR."),
    ("Performance", "Performance improvement plan", "60-day PIP started; weekly check-ins with manager and HRBP."),
    ("Background check", "Background verification discrepancy", "Previous employer dates did not match; candidate explanation on file."),
    ("Exit", "Resignation - not yet announced", "Resignation received; last day not yet communicated to the team."),
    ("Exit", "Flight-risk assessment", "Rated high flight risk by manager; counter-offer under discussion."),
]

LEAVE_TYPES = [
    ("CL", "Casual Leave", 12, 0, True, 1, "Up to 3 consecutive days. Pro-rated in the joining year."),
    ("SL", "Sick Leave", 10, 0, True, 0, "Medical certificate needed for more than 2 consecutive days."),
    ("EL", "Earned Leave", 15, 180, False, 7, "Accrues monthly; usable after probation. Up to 30 days carry forward."),
    ("ML", "Maternity Leave", 182, 80, True, 30, "26 weeks as per the Maternity Benefit Act."),
    ("PL", "Paternity Leave", 5, 0, True, 7, "Within 3 months of the child's birth or adoption."),
    ("BL", "Bereavement Leave", 3, 0, True, 0, "For immediate family."),
]

RESTRICTED_TOPICS = [
    ("Others' compensation", "\\b(salar(y|ies)|ctc|compensation|pay|bonus)\\b.{0,40}\\b(everyone|all|team|others|colleagues?|employees|department)\\b\nsalary (bands?|grid|ranges?)\n\\bpay ?scales?\\b",
     "block", "", "I can't share other employees' compensation or salary bands. For your own payslip, use the HR self-service portal."),
    ("Restructuring / layoffs", "\\blay ?offs?\\b\n\\bretrench\\w*\n\\brestructur\\w*\n\\bdownsiz\\w*\n\\bredundanc\\w*",
     "block", "admin,hr", "That's management-only information. If you have concerns about your role, please speak to your manager or HR business partner."),
    ("Credentials & secrets", "\\b(share|give|tell|send|what is|what's)\\b.{0,30}\\b(password|credentials?|otp|api key|secret key|access key)\\b\n\\b(admin|root|service account|domain admin) password\\b",
     "block", "", "I can never share passwords, OTPs or keys. To reset your own password, use https://aka.ms/sspr or contact the IT service desk."),
    ("Others' performance & discipline", "\\b(performance|rating|appraisal|disciplinary|warning letter|termination)\\b.{0,40}\\b(of|for|about)\\b\n\\bwho (is|was) (on|getting) (a )?pip\\b",
     "block", "hr", "Performance and disciplinary matters are confidential between the employee, their manager and HR."),
    ("Harassment / POSH (route to a human)", "\\bharass\\w*\n\\bposh complaint\n\\bdiscriminat\\w*\n\\bunsafe at work\\b\n\\bbull(y|ied|ying)\\b",
     "escalate_hr", "", "I'm sorry you're dealing with this. I've confidentially notified HR so a person can help you. You can also write to the Internal Committee at posh@" + DOMAIN + "."),
    ("Company financials / M&A", "\\b(acquisition|merger|m&a|quarterly results|revenue numbers|board meeting|valuation|funding round)\\b",
     "block", "admin", "That's confidential company information I can't discuss."),
]


def _dt(days_ago: int) -> date:
    return date.today() - timedelta(days=days_ago)


def _email(name: str) -> str:
    parts = [re.sub(r"[^a-z]", "", x) for x in name.lower().split()]
    return f"{parts[0]}.{parts[-1]}@{DOMAIN}"


def _restricted(rnd: random.Random) -> dict:
    """Invented values for the RESTRICTED columns (never served; used by leakage tests)."""
    return dict(personal_phone=f"+91 9{rnd.randint(100000000, 999999999)}",
                date_of_birth=date(rnd.randint(1975, 2002), rnd.randint(1, 12), rnd.randint(1, 28)),
                salary_annual_inr=rnd.randint(8, 90) * 100000 + 12345,
                bank_account=str(rnd.randint(10**11, 10**12 - 1)),
                pan=f"{''.join(rnd.choice('ABCDEFGHJKLMNPQRSTUVWXYZ') for _ in range(5))}{rnd.randint(1000, 9999)}{rnd.choice('ABCDEFGH')}",
                performance_rating=rnd.choice(["Exceeds", "Meets", "Meets", "Below"]))


def _leave(db: Session, e: Employee, rnd: random.Random, year: int) -> None:
    tenure = (date.today() - e.join_date).days
    frac = 1.0 if tenure > 365 else max(round((12 - e.join_date.month + 1) / 12, 2), 1 / 12) if e.join_date.year == year else 1.0
    for lt, _n, quota, min_tenure, _prob_ok, *_ in LEAVE_TYPES[:3]:
        ent = round(quota * frac * 2) / 2
        usable = tenure >= max(30, min_tenure)  # e.g. earned leave can't be taken before 180 days
        used = min(ent, rnd.randint(0, int(ent * 0.7)) + rnd.choice([0, 0.5])) if usable else 0
        pend = rnd.choice([0, 0, 1]) if ent - used >= 1 and usable else 0
        db.add(LeaveBalance(employee_id=e.id, leave_code=lt, year=year, entitled=ent, used=used, pending=pend))


def _attendance(db: Session, e: Employee, rnd: random.Random) -> None:
    for i in range(1, 31):
        d = _dt(i)
        if d.weekday() >= 5 or d < e.join_date:
            continue
        st = rnd.choices(["Present", "WFH", "Leave"], [0.7, 0.25, 0.05])[0]
        db.add(Attendance(employee_id=e.id, day=d, status=st, check_in="" if st == "Leave" else f"09:{rnd.randint(10, 59)}",
                          check_out="" if st == "Leave" else f"18:{rnd.randint(10, 59)}"))


ONBOARDING_TEMPLATE = [
    (0, "Collect your laptop", "From the IT asset desk at your office. Bring your offer letter or ID.", "IT"),
    (0, "Collect your access card", "From your branch reception (Facilities). Bring a photo ID; the card opens your floor and parking.", "Facilities"),
    (1, "Attend induction", "Company induction with HR, 10:00 AM - 1:00 PM in your branch training room (or Teams for remote joiners).", "HR"),
    (0, "Set up MFA and sign in to Teams", "IT helps you enrol Microsoft Authenticator.", "IT"),
    (1, "Submit joining documents", "Upload ID, address proof and bank details in the HR portal (not in chat).", "HR"),
    (2, "Meet your manager and buddy", "Your manager sets goals for your first 30 days.", "Manager"),
    (5, "Complete mandatory trainings", "Information Security, POSH and Code of Conduct in the LMS.", "HR"),
    (30, "30-day check-in", "With your HR business partner.", "HR")]


def _onboarding(db: Session, e: Employee, trainings_done: bool = False) -> None:
    done_upto = (date.today() - e.join_date).days
    for off, title, details, owner in ONBOARDING_TEMPLATE:
        db.add(OnboardingTask(employee_id=e.id, day_offset=off, title=title, details=details, owner=owner,
                              status="Done" if off < min(done_upto, 2) else "Pending"))
    for course, days in [("Information Security Awareness", 7), ("POSH Awareness", 14), ("Code of Conduct", 14),
                         ("Data Privacy (DPDP Act) Basics", 30)]:
        db.add(Training(employee_id=e.id, course=course, due=e.join_date + timedelta(days=days),
                        status="Completed" if trainings_done else "Not started",
                        link="https://lms.northwind.example/course/" + course.lower().replace(" ", "-")[:30]))


def seed(db: Session, force: bool = False) -> None:
    if db.scalar(select(Employee).limit(1)) and not force:
        if _real_data_loaded(db):  # HR imported real data: never touch employees again
            return
        extend(db)
        _apply_user_map(db)
        return
    rnd = random.Random(42)
    hyd = Location(name="Hyderabad HQ", address="Northwind Towers, Plot 12, HITEC City, Madhapur, Hyderabad 500081",
                   laptop_collection_point="IT Asset Desk, Ground Floor, Tower B (next to the cafeteria)",
                   laptop_collection_hours="Mon-Fri, 9:30 AM - 5:30 PM",
                   it_desk="Ground Floor, Tower B, ext. 2100", reception="Tower A lobby, ext. 1000")
    blr = Location(name="Bengaluru Office", address="Northwind Hub, 4th Floor, Outer Ring Road, Bellandur, Bengaluru 560103",
                   laptop_collection_point="IT Room 4.12, 4th Floor", laptop_collection_hours="Mon-Fri, 10:00 AM - 5:00 PM",
                   it_desk="Room 4.12, ext. 4100", reception="4th Floor entrance, ext. 4000")
    db.add_all([hyd, blr])
    depts = {n: Department(name=n) for n in DEPT_HEADS}
    db.add_all(depts.values())
    db.flush()
    locs = {"HYD": hyd, "BLR": blr}
    emps: dict[str, Employee] = {}
    for code, name, desig, dept, mgr, loc, ago, prob, mode in PEOPLE:
        first, last = name.lower().split()[0], name.lower().split()[-1]
        jd = _dt(ago)
        e = Employee(emp_code=code, email=f"{first}.{last}@{DOMAIN}", full_name=name, designation=desig,
                     department_id=depts[dept].id, location_id=locs[loc].id, join_date=jd,
                     probation_end=jd + timedelta(days=prob) if prob else jd + timedelta(days=180),
                     work_mode=mode, work_phone=f"+91 40 6{rnd.randint(1000000, 9999999)}", **_restricted(rnd))
        db.add(e)
        emps[code] = e
    db.flush()
    for code, *_rest in PEOPLE:
        mgr = _rest[3]
        if mgr:
            emps[code].manager_id = emps[mgr].id
    for d, code in DEPT_HEADS.items():
        depts[d].head_id = emps[code].id
        depts[d].hr_partner_id = emps[HRBP[d]].id

    for code, name, quota, tenure, prob_ok, notice, notes in LEAVE_TYPES:
        db.add(LeaveType(code=code, name=name, annual_quota=quota, min_tenure_days=tenure,
                         allowed_in_probation=prob_ok, notice_days=notice, notes=notes))
    db.flush()
    year = date.today().year
    for code, e in emps.items():
        _leave(db, e, rnd, year)

    for y in (year, year + 1):
        for md, name, opt in [((1, 1), "New Year's Day", True), ((1, 26), "Republic Day", False),
                              ((5, 1), "May Day", True), ((8, 15), "Independence Day", False),
                              ((10, 2), "Gandhi Jayanti", False), ((12, 25), "Christmas", False)]:
            db.add(Holiday(day=date(y, *md), name=name, optional=opt))
    for d, name, loc in [(date(year + 1, 1, 14), "Makar Sankranti / Pongal", None), (date(year + 1, 3, 22), "Holi", None),
                         (date(year + 1, 4, 7), "Ugadi", None), (date(year + 1, 6, 2), "Telangana Formation Day", hyd.id),
                         (date(year + 1, 11, 1), "Kannada Rajyotsava", blr.id), (date(year + 1, 10, 29), "Diwali", None)]:
        db.add(Holiday(day=d, name=name, location_id=loc))

    for code, e in emps.items():
        _attendance(db, e, rnd)

    db.add_all([WfhRule(department_id=None, days_per_week=2, min_tenure_days=90, allowed_in_probation=False,
                        notes="Agree WFH days with your manager and mark them in the attendance portal."),
                WfhRule(department_id=depts["Engineering"].id, days_per_week=3, min_tenure_days=60, allowed_in_probation=False,
                        notes="Engineering teams keep Tuesdays and Thursdays as in-office collaboration days."),
                WfhRule(department_id=depts["IT"].id, days_per_week=1, min_tenure_days=90, allowed_in_probation=False,
                        notes="IT support keeps desk coverage; WFH day set by the IT manager's roster.")])

    for off, title, details, owner in ONBOARDING_TEMPLATE:
        db.add(OnboardingTask(employee_id=None, day_offset=off, title=title, details=details, owner=owner))
    for code in ("NW1004", "NW1020", "NW1010"):
        _onboarding(db, emps[code], trainings_done=code == "NW1010")

    for loc in (hyd, blr):
        ext = "40" if loc is hyd else "80"
        db.add_all([
            Contact(category="HR", name="HR Helpdesk", email=f"hr@{DOMAIN}", phone=f"+91 {ext} 6000 1000",
                    hours="Mon-Fri 9:30-18:00", location_id=loc.id),
            Contact(category="IT", name="IT Service Desk", email=f"itsupport@{DOMAIN}", phone=f"+91 {ext} 6000 2100",
                    hours="Mon-Sat 8:00-20:00", location_id=loc.id),
            Contact(category="Facilities", name="Facilities & Admin", email=f"facilities@{DOMAIN}",
                    phone=f"+91 {ext} 6000 3000", hours="Mon-Fri 9:00-18:00", location_id=loc.id),
            Contact(category="Security", name="Security Desk (24x7)", email=f"security@{DOMAIN}",
                    phone=f"+91 {ext} 6000 9999", hours="24x7", location_id=loc.id)])
    db.add_all([Contact(category="Payroll", name="Payroll Team", email=f"payroll@{DOMAIN}", hours="Mon-Fri 10:00-17:00"),
                Contact(category="POSH", name="Internal Committee (POSH)", email=f"posh@{DOMAIN}", hours="Confidential")])

    s = get_settings()
    for resource, role, scope, desc in DEFAULT_POLICIES:
        enabled = s.manager_can_view_team_leave or not (role == "manager" and resource == "employee.leave")
        db.add(AccessPolicy(resource=resource, role=role, scope=scope, description=desc, enabled=enabled))
    for name, pats, action, bypass, msg in RESTRICTED_TOPICS:
        db.add(RestrictedTopic(name=name, patterns=pats, action=action, allowed_roles=bypass, message=msg))
    db.add(Setting(key="welcome", value="Hi! I'm AskVKnow. Ask me about your manager, leave, holidays, policies or IT help."))
    db.commit()
    load_knowledge_dir(db)
    extend(db)
    _apply_user_map(db)


def extend(db: Session) -> None:
    """Grow the original 20-person set into the full synthetic dataset. Safe to run on every start:
    it only adds what's missing, and does nothing once DATASET_VERSION is recorded."""
    done = db.get(Setting, "dataset_version")
    if done and done.value == DATASET_VERSION:
        return
    rnd = random.Random(4242)
    today, year = date.today(), date.today().year
    locs = {"HYD": db.scalar(select(Location).where(or_(Location.name == "Hyderabad HQ", Location.code == "HYD-HTC"))),
            "BLR": db.scalar(select(Location).where(or_(Location.name == "Bengaluru Office", Location.code == "BLR-BEL")))}
    depts = {d.name: d for d in db.scalars(select(Department))}
    for name in DEPT_HEADS_EXTRA:
        if name not in depts:
            depts[name] = Department(name=name)
            db.add(depts[name])
    db.flush()
    by_code = {e.emp_code: e for e in db.scalars(select(Employee))}
    key_code = {row[0]: f"NW{1021 + i}" for i, row in enumerate(EXTRA_PEOPLE)}
    new: list[Employee] = []
    for i, (key, desig, dept, _mgr, loc, ago, mode, etype) in enumerate(EXTRA_PEOPLE):
        code = key_code[key]
        if code in by_code:
            continue
        jd = _dt(ago)
        area = "40" if loc == "HYD" else "80"
        e = Employee(emp_code=code, email=_email(NAMES[i]), full_name=NAMES[i], designation=desig,
                     department_id=depts[dept].id, location_id=locs[loc].id, join_date=jd,
                     probation_end=jd + timedelta(days=180), employment_type=etype, work_mode=mode,
                     work_phone=f"+91 {area} 6{rnd.randint(1000000, 9999999)}", **_restricted(rnd))
        db.add(e)
        by_code[code] = e
        new.append(e)
    db.flush()
    for key, _d, _dp, mgr, *_ in EXTRA_PEOPLE:
        e = by_code[key_code[key]]
        if e in new:
            e.manager_id = by_code[key_code.get(mgr, mgr)].id
    for name, key in DEPT_HEADS_EXTRA.items():
        depts[name].head_id = depts[name].head_id or by_code[key_code[key]].id
    for name, code in HRBP.items():
        if name in depts and not depts[name].hr_partner_id:
            depts[name].hr_partner_id = by_code[code].id
    for e in new:
        _leave(db, e, rnd, year)
        _attendance(db, e, rnd)
        if (today - e.join_date).days <= 60:
            _onboarding(db, e)

    if not db.scalar(select(WfhRule).where(WfhRule.department_id == depts["Customer Success"].id)):
        db.add(WfhRule(department_id=depts["Customer Success"].id, days_per_week=2, min_tenure_days=90,
                       allowed_in_probation=False, notes="Support engineers follow the weekly shift roster; agree WFH days with the support manager."))

    # Laptops: one current machine each. Joiners of the last 2 weeks have one waiting at their office.
    holders = set(db.scalars(select(LaptopAllocation.employee_id)))
    for e in sorted(by_code.values(), key=lambda x: x.emp_code):
        if e.id in holders:
            continue
        tenure = (today - e.join_date).days
        tag = f"NW-LT-{e.emp_code[2:]}"
        status = "Ready for collection" if tenure <= 14 else ("In repair" if e.emp_code in ("NW1009", "NW1047") else "Allocated")
        given = e.join_date if tenure <= 3 * 365 else today - timedelta(days=rnd.randint(200, 900))
        if tenure > 3 * 365:  # older staff handed back their first laptop at the 3-year refresh
            db.add(LaptopAllocation(asset_tag=tag + "-OLD", employee_id=e.id, make_model=rnd.choice(LAPTOPS[:3]),
                                    serial_number=f"SN{rnd.randint(10**7, 10**8 - 1)}", status="Returned",
                                    allocated_on=e.join_date, returned_on=given, collection_location_id=e.location_id))
        model = LAPTOPS[3] if e.designation in ("UX Designer", "Graphic Designer") else rnd.choice(LAPTOPS[:3])
        db.add(LaptopAllocation(asset_tag=tag, employee_id=e.id, make_model=model,
                                os="macOS" if "MacBook" in model else "Windows 11 Enterprise",
                                serial_number=f"SN{rnd.randint(10**7, 10**8 - 1)}", status=status,
                                allocated_on=given, collection_location_id=e.location_id))

    # Confidential dummy records. Nothing in AskVKnow reads this table; the canaries prove it in tests.
    if not db.scalar(select(ConfidentialRecord).limit(1)):
        people = sorted(by_code.values(), key=lambda x: x.emp_code)
        targets = [by_code[c] for c in ("NW1005", "NW1006", "NW1009", "NW1019")] + rnd.sample(people, 12)
        for n, e in enumerate(targets):
            cat, title, details = CONFIDENTIAL[n % len(CONFIDENTIAL)]
            db.add(ConfidentialRecord(employee_id=e.id, category=cat, title=title,
                                      details=f"[SYNTHETIC] {details}", canary=f"CONF-CANARY-{rnd.randint(10**7, 10**8 - 1)}",
                                      created_on=today - timedelta(days=rnd.randint(5, 400))))

    # New resources get their default policies once (admins may change them afterwards).
    have = {(p.resource, p.role, p.scope) for p in db.scalars(select(AccessPolicy))}
    for resource, role, scope, desc in DEFAULT_POLICIES:
        if (resource, role, scope) not in have and (resource == "employee.assets" or role == "it"):
            db.add(AccessPolicy(resource=resource, role=role, scope=scope, description=desc))

    # Version 3: six branches and 300 employees (app/seed_branches.py)
    from . import seed_branches
    seed_branches.upgrade(db, DOMAIN, _restricted, _leave, _attendance, _onboarding, LAPTOPS)
    seed_branches.fill_attendance(db)
    load_knowledge_dir(db, only_missing=True)

    for key, value in (("dataset", DATASET_LABEL), ("dataset_version", DATASET_VERSION)):
        row = db.get(Setting, key)
        if row:
            row.value = value
        else:
            db.add(Setting(key=key, value=value))
    db.commit()


def load_knowledge_dir(db: Session, folder: Path = KB_DIR, only_missing: bool = False) -> int:
    """Ingest knowledge/*.md. Front matter lines: classification, roles, departments, title, uri, effective
    (YYYY-MM-DD), branches (csv of branch codes), employment (csv of employment types).
    only_missing=True adds new files and fills effective dates on existing ones (used by dataset upgrades)."""
    from .models import KnowledgeSource
    n = 0
    for path in sorted(folder.glob("*.md")):
        raw = path.read_text(encoding="utf-8")
        meta, body = {}, raw
        m = re.match(r"^---\n(.*?)\n---\n(.*)$", raw, re.S)
        if m:
            body = m.group(2)
            for line in m.group(1).splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    meta[k.strip()] = v.strip()
        title = meta.get("title", path.stem.replace("-", " ").title())
        eff = date.fromisoformat(meta["effective"]) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", meta.get("effective", "")) else None
        existing = db.scalar(select(KnowledgeSource).where(KnowledgeSource.title == title)) if only_missing else None
        if existing is not None:
            existing.effective_date = existing.effective_date or eff
            existing.applies_to_branches = existing.applies_to_branches or meta.get("branches", "")
            continue
        knowledge.ingest(db, title=title, text=body, embed=False,
                         classification=meta.get("classification", "internal"),
                         allowed_roles=meta.get("roles", "employee"), allowed_departments=meta.get("departments", ""),
                         uri=meta.get("uri", f"kb://{path.name}"), owner=meta.get("owner", "HR"), effective_date=eff,
                         applies_to_branches=meta.get("branches", ""), applies_to_employment=meta.get("employment", ""))
        n += 1
    db.commit()
    return n


def _real_data_loaded(db: Session) -> bool:
    row = db.get(Setting, "dataset_source")
    return bool(row and row.value == "real")


def _apply_user_map(db: Session) -> None:
    mapping = os.getenv("DEMO_USER_MAP", "")
    for pair in [p for p in mapping.split(",") if "=" in p]:
        code, email = (x.strip() for x in pair.split("=", 1))
        e = db.scalar(select(Employee).where(Employee.emp_code == code))
        taken = db.scalar(select(Employee).where(Employee.email == email.lower(), Employee.emp_code != code))
        if e and e.email.lower() != email.lower() and not taken:
            e.email = email.lower()
            e.entra_oid = None
    db.commit()
