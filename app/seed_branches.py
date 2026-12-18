"""SYNTHETIC multi-branch dataset (dataset version 3).

Turns the original 2-office, 100-person Northwind set into 6 branches and 300 employees:

  Hyderabad - HITEC City (HQ)   70    Hyderabad - Gachibowli        70
  Hyderabad - Financial District 45   Chennai - OMR                 40
  Bengaluru - Bellandur          50   Visakhapatnam - Rushikonda    25

Each branch has a branch head, address, working hours, seating capacity, facilities, spare laptops,
contacts, state holidays and (where different) its own WFH rule. Everyone gets a team, a seat (unless remote),
leave balances, 30 days of attendance and a laptop. Every person and record is invented.

upgrade() is idempotent: it only adds what is missing, so a database on dataset version 2 (e.g. Neon) is
upgraded in place on the next start, keeping uploaded documents and settings.
"""
from __future__ import annotations

import random
import re
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import (Attendance, Contact, Department, Employee, EmployeeRequest, Holiday, LaptopAllocation,
                     LeaveBalance, Location, WfhRule)

# code, name, short name, aliases, city, state, address, capacity, hours, facilities, spare laptops, phone, is_hq
BRANCHES = [
    ("HYD-HTC", "Hyderabad - HITEC City (HQ)", "HITEC City",
     "hitec city,hitech city,hi-tech city,hitec,madhapur,hq,headquarters,head office,hyderabad hq",
     "Hyderabad", "Telangana", "Northwind Towers, Plot 12, HITEC City, Madhapur, Hyderabad 500081", 76,
     "Mon-Fri, 9:30 AM - 6:30 PM", "Cafeteria (ground floor), gym, creche, 120 car + 300 bike parking, "
     "wellness room, 8 meeting rooms, shuttle from Miyapur and Ameerpet metro", 6, "+91 40 6000 1000", True),
    ("HYD-GCB", "Hyderabad - Gachibowli", "Gachibowli",
     "gachibowli,gachibowly,gachibouli,gachi bowli,gcb", "Hyderabad", "Telangana",
     "Northwind Square, Tower 3, 6th Floor, Gachibowli - Miyapur Road, Gachibowli, Hyderabad 500032", 68,
     "Mon-Fri, 9:00 AM - 6:00 PM (support pods run 24x5 shifts)", "Pantry on every floor, nap room, 40 car + 150 bike "
     "parking, 5 meeting rooms, 24x5 security, shuttle from Gachibowli circle", 3, "+91 40 6100 2000", False),
    ("HYD-FD", "Hyderabad - Financial District", "Financial District",
     "financial district,fin district,nanakramguda,fin-district", "Hyderabad", "Telangana",
     "Northwind One, 9th Floor, Nanakramguda, Financial District, Hyderabad 500032", 90,
     "Mon-Fri, 9:30 AM - 6:30 PM", "Client experience centre, cafeteria, 60 car + 120 bike parking, 10 meeting rooms, "
     "board room, prayer room", 8, "+91 40 6200 3000", False),
    ("CHN-OMR", "Chennai - OMR", "Chennai", "chennai,madras,omr,sholinganallur", "Chennai", "Tamil Nadu",
     "Northwind Tech Park, Block C, Rajiv Gandhi Salai (OMR), Sholinganallur, Chennai 600119", 52,
     "Mon-Fri, 9:00 AM - 6:00 PM; support works alternate Saturdays", "Cafeteria, 30 car + 100 bike parking, "
     "6 meeting rooms, sick room, late-night cab drop", 4, "+91 44 6300 4000", False),
    ("BLR-BEL", "Bengaluru - Bellandur", "Bengaluru", "bengaluru,bangalore,blr,bellandur,outer ring road,orr",
     "Bengaluru", "Karnataka", "Northwind Hub, 4th Floor, Outer Ring Road, Bellandur, Bengaluru 560103", 60,
     "Mon-Fri, 9:30 AM - 6:30 PM", "Cafeteria, game room, 50 car + 160 bike parking, 7 meeting rooms, EV charging",
     5, "+91 80 6400 5000", False),
    ("VSKP-RKD", "Visakhapatnam - Rushikonda", "Visakhapatnam",
     "visakhapatnam,vizag,vishakhapatnam,vishakapatnam,vskp,rushikonda,waltair", "Visakhapatnam", "Andhra Pradesh",
     "Northwind IT SEZ, Plot 7, Hill No. 2, Rushikonda, Visakhapatnam 530045", 40, "Mon-Fri, 9:00 AM - 6:00 PM",
     "Pantry, sea-view terrace, 20 car + 60 bike parking, 3 meeting rooms", 2, "+91 891 6500 6000", False),
]
OLD_NAMES = {"HYD-HTC": "Hyderabad HQ", "BLR-BEL": "Bengaluru Office"}
STATE_HOLIDAYS = {  # (month, day, name) - next year's dates; plus this year's if still ahead
    "Telangana": [(6, 2, "Telangana Formation Day"), (7, 20, "Bonalu"), (10, 10, "Bathukamma")],
    "Tamil Nadu": [(1, 16, "Thiruvalluvar Day"), (4, 14, "Tamil New Year")],
    "Karnataka": [(11, 1, "Kannada Rajyotsava")],
    "Andhra Pradesh": [(11, 1, "Andhra Pradesh Formation Day"), (1, 16, "Kanuma")],
}

# Team rosters added per branch: (department, team, manager designation, manager's manager code, [(designation, n)])
NEW_TEAMS = {
    "HYD-HTC": [
        ("IT", "Security Operations Centre", "SOC Manager", "NW1014",
         [("Security Analyst", 3), ("Senior Security Analyst", 1), ("Security Analyst (Intern)", 1)]),
        ("Human Resources", "People Analytics", "People Analytics Lead", "NW1011", [("HR Data Analyst", 2)]),
        ("Engineering", "Design Studio", "Design Lead", "NW1039", [("Product Designer", 2)]),
    ],
    "HYD-GCB": [
        ("Engineering", "Payments Engineering", "Engineering Manager - Payments", "NW1002",
         [("Senior Software Engineer", 3), ("Software Engineer", 8), ("Associate Software Engineer", 3)]),
        ("Engineering", "Mobile Apps", "Engineering Manager - Mobile", "NW1002",
         [("Senior Mobile Engineer", 2), ("Mobile Engineer", 7), ("Associate Mobile Engineer", 2)]),
        ("Customer Success", "Customer Support - Pod A", "Support Lead - Pod A", "NW1094",
         [("Senior Support Engineer", 2), ("Support Engineer", 9), ("Support Engineer (Night shift)", 1)]),
        ("Engineering", "Data Platform", "Engineering Manager - Data Platform", "NW1031",
         [("Senior Data Engineer", 2), ("Data Engineer", 6), ("Data Analyst", 1)]),
        ("Engineering", "QA Automation", "QA Manager", "NW1002", [("Senior QA Engineer", 2), ("QA Engineer", 5)]),
        ("Sales", "Inside Sales", "Inside Sales Manager", "NW1018",
         [("Inside Sales Executive", 5), ("Sales Development Representative", 2)]),
    ],
    "HYD-FD": [
        ("Finance", "Finance Operations", "Finance Operations Manager", "NW1016",
         [("Senior Accountant", 2), ("Accountant", 4), ("Accounts Executive", 1)]),
        ("Legal & Compliance", "Legal & Compliance", "Head of Legal", "NW1001",
         [("Legal Counsel", 2), ("Compliance Analyst", 1)]),
        ("Sales", "Enterprise Sales", "Enterprise Sales Director", "NW1018",
         [("Enterprise Account Manager", 4), ("Solutions Consultant", 3), ("Bid Manager", 2)]),
        ("Engineering", "Product Management", "Group Product Manager", "NW1039",
         [("Senior Product Manager", 2), ("Product Manager", 2), ("Associate Product Manager", 1)]),
        ("Engineering", "Cloud Infrastructure", "Engineering Manager - Cloud", "NW1002",
         [("Senior Cloud Engineer", 2), ("Cloud Engineer", 5), ("Site Reliability Engineer", 1)]),
        ("Human Resources", "Talent Acquisition Hub", "Talent Acquisition Manager", "NW1048",
         [("Recruiter", 3)]),
    ],
    "CHN-OMR": [
        ("Customer Success", "Customer Support - Chennai", "Support Manager - Chennai", "NW1094",
         [("Senior Support Engineer", 3), ("Support Engineer", 9), ("Support Engineer (Night shift)", 1)]),
        ("Customer Success", "Implementation Services", "Implementation Manager", "NW1087",
         [("Implementation Consultant", 5), ("Senior Implementation Consultant", 2)]),
        ("Engineering", "QA & Testing", "QA Manager - Chennai", "NW1002",
         [("QA Engineer", 5), ("Senior QA Engineer", 1), ("Test Automation Engineer", 1)]),
        ("Sales", "Regional Sales - Tamil Nadu", "Regional Sales Manager - Tamil Nadu", "NW1065",
         [("Account Executive", 4), ("Sales Development Representative", 1)]),
    ],
    "BLR-BEL": [
        ("Sales", "Partnerships", "Partnerships Manager", "NW1018", [("Partner Manager", 2), ("Alliances Executive", 1)]),
        ("Marketing", "Brand Studio", None, "NW1078", [("Visual Designer", 1), ("Video Editor", 1)]),
    ],
    "VSKP-RKD": [
        ("Customer Success", "Managed Services", "Managed Services Manager", "NW1087",
         [("Service Delivery Engineer", 6), ("Senior Service Delivery Engineer", 2), ("NOC Engineer", 1)]),
        ("Engineering", "Software Development - Vizag", "Engineering Manager - Vizag", "NW1002",
         [("Software Engineer", 6), ("Senior Software Engineer", 2), ("Associate Software Engineer", 2)]),
    ],
}
# Branches other than the HQ and Bengaluru also get a branch head, a facilities executive, IT and HR on site.
SUPPORT_STAFF = ["HYD-GCB", "HYD-FD", "CHN-OMR", "VSKP-RKD"]

FIRST_NAMES = """Aarav Abhinav Adarsh Akhil Alok Amrit Anand Anirudh Anil Anupam Arvind Ashwin Avinash Balaji Bharat Bhaskar
Chaitanya Chandan Darshan Deepak Devendra Dhruv Eshwar Gopal Govind Harsha Hrithik Ishaan Jagan Jayant Jeevan Kalyan Kamal
Karan Kartikeya Kishore Kumaran Lokesh Madhav Mahendra Manish Mithun Mohan Murali Nagarjuna Naresh Nitin Pavan Prabhu
Pradeep Pramod Prasanna Raghav Raghu Rajat Rakesh Rishi Rohit Sachin Santosh Sarath Satish Shyam Srikanth Sriram Subash
Sudheer Sumanth Tarak Udit Umesh Vamsi Vasanth Vijay Vikas Vinod Vishal Vishnu Yogesh Yuvraj Aadhya Aarti Akshara Alekhya
Amrutha Anagha Anusha Archana Bhargavi Chandana Charitha Deepika Devika Gayatri Harini Haritha Hasini Ishita Jahnavi
Janani Kalpana Kamala Kanchana Keerthana Komal Kritika Lavanya Lalitha Madhavi Mamatha Meenakshi Mounika Nalini Namrata
Navya Neelima Nirmala Padma Pavani Prathyusha Priyanka Rachana Rashmi Rupa Sahithi Sangeetha Saranya Shanthi Shilpa Shobha
Shruthi Sindhu Snigdha Sravani Srilatha Subhashini Sujatha Supriya Swapna Tejaswini Trisha Tulasi Vaishnavi Varsha Vasudha
Vennela Vijaya Yamini Yashoda Farah Nazia Rehana Sameer Arif Faisal Junaid Rizwan Tanveer Wasim Feroz Adil Ilyas Kabir
Nasreen Shabana Ruchi Megha Pankaj Saurabh Tushar Kunwar Ranbir Neeraj Paresh Hitesh Jignesh Bhavesh Rupesh Chirag Kaushik
Mrinal Ritwik Sougata Arnab Debashis Sayan Tanmay Abhay Anurag Aniket Omkar Parth Vedant Vaibhav Gautam Lakshman Muthu
Selvam Senthil Thiru Velu Ilango Kathir Prabhakar Saravanan Murugan Gokul Dinakar Elango Jayakumar Kannan Ramya Revathy
Sumathi Thenmozhi Bhuvana Geetanjali Malini Nithya Pavithra Sathya Valli Yazhini Chinmay Manjunath Raghavendra Shivakumar
Basavaraj Puneeth Sudeep Yashas Darshini Shwetha Spoorthi Deeksha Nayana Ananth Chandu Hemanth Kiranmayi Mallesh Narasimha
Phani Ramana Srinivas Venkatesh Yadagiri Anjaneyulu Bhavani Sarojini""".split()
# Names that would read as ordinary words or festivals in questions are left out on purpose.
SURNAMES = {
    "Telangana": ["Reddy", "Rao", "Goud", "Chary", "Yadav", "Kondapalli", "Gutta", "Vemula", "Bandi", "Pothula",
                  "Paladugu", "Nalla", "Thota", "Kasula", "Ponnam"],
    "Andhra Pradesh": ["Naidu", "Chowdary", "Varma", "Raju", "Sastry", "Ganta", "Allu", "Bandaru", "Kotha", "Peddireddy"],
    "Tamil Nadu": ["Subramaniam", "Natarajan", "Sundaram", "Arumugam", "Selvaraj", "Rajendran", "Shanmugam", "Ramasamy",
                   "Balasubramanian", "Venkataraman", "Murugesan", "Palanisamy"],
    "Karnataka": ["Gowda", "Shetty", "Bhat", "Kamath", "Patil", "Naik", "Hegde", "Rai", "Shenoy"],
}
TEAMS_OF_EXISTING = {  # manager code -> team name for the original 100 people
    "NW1001": "Leadership", "NW1002": "Engineering Leadership", "NW1003": "Product Engineering",
    "NW1008": "Core Platform", "NW1011": "HR Leadership", "NW1012": "HR Operations", "NW1014": "IT Operations",
    "NW1016": "Finance", "NW1018": "Sales Leadership", "NW1021": "Operations", "NW1023": "Platform Engineering",
    "NW1031": "Data Engineering", "NW1039": "Product & Design", "NW1048": "Talent Acquisition",
    "NW1059": "Accounts", "NW1065": "Sales - South", "NW1071": "Sales - West", "NW1077": "Marketing",
    "NW1078": "Brand", "NW1079": "Content", "NW1087": "Customer Success", "NW1088": "Enterprise Success",
    "NW1094": "Support",
}


def _dt(days_ago: int) -> date:
    return date.today() - timedelta(days=days_ago)


def _email(name: str, domain: str) -> str:
    parts = [re.sub(r"[^a-z]", "", x) for x in name.lower().split()]
    return f"{parts[0]}.{parts[-1]}@{domain}"


def _upsert_branches(db: Session) -> dict[str, Location]:
    out = {}
    for code, name, short, aliases, city, state, addr, cap, hours, fac, spare, phone, hq in BRANCHES:
        loc = db.scalar(select(Location).where(Location.code == code)) \
            or db.scalar(select(Location).where(Location.name.in_([name, OLD_NAMES.get(code, name)])))
        if loc is None:
            short_code = code.split("-")[-1]
            loc = Location(name=name, address=addr,
                           laptop_collection_point=f"IT Asset Desk, {short} office reception floor",
                           laptop_collection_hours="Mon-Fri, 10:00 AM - 5:00 PM",
                           it_desk=f"IT desk near reception, ext. {short_code}-2100",
                           reception=f"Main reception, {short}")
            db.add(loc)
        loc.name, loc.code, loc.short_name, loc.aliases, loc.city, loc.state = name, code, short, aliases, city, state
        loc.address, loc.seating_capacity, loc.working_hours, loc.facilities = addr, cap, hours, fac
        loc.spare_laptops, loc.phone, loc.is_hq, loc.country = spare, phone, hq, "India"
        out[code] = loc
    db.flush()
    return out


def upgrade(db: Session, domain: str, restricted, leave_fn, attendance_fn, onboarding_fn, laptops) -> None:
    rnd = random.Random(30300)
    today, year = date.today(), date.today().year
    br = _upsert_branches(db)
    depts = {d.name: d for d in db.scalars(select(Department))}
    for n in ("Operations", "Legal & Compliance"):
        if n not in depts:
            depts[n] = Department(name=n)
            db.add(depts[n])
    db.flush()
    by_code = {e.emp_code: e for e in db.scalars(select(Employee))}
    used_first = {e.full_name.split()[0].lower() for e in by_code.values()}
    names = iter([n for n in FIRST_NAMES if n.lower() not in used_first])
    next_no = max(int(c[2:]) for c in by_code) + 1 if by_code else 1101
    new: list[Employee] = []

    def person(branch: str, dept: str, desig: str, manager: Employee | None, team: str, *, ago: int | None = None,
               mode: str | None = None, etype: str | None = None) -> Employee:
        nonlocal next_no
        loc = br[branch]
        first = next(names)
        surname = rnd.choice(SURNAMES[loc.state])
        full = f"{first} {surname}"
        code = f"NW{next_no}"
        next_no += 1
        if ago is None:
            ago = rnd.choice([rnd.randint(200, 2400), rnd.randint(200, 2400), rnd.randint(60, 199), rnd.randint(3, 40)])
        etype = etype or ("Intern" if "Intern" in desig else rnd.choices(["Full-time", "Contract"], [0.92, 0.08])[0])
        mode = mode or ("Office" if dept in ("Operations", "IT") or "Support" in desig or "NOC" in desig
                        else rnd.choices(["Hybrid", "Office", "Remote"], [0.75, 0.2, 0.05])[0])
        jd = _dt(ago)
        area = loc.phone.split()[1]
        e = Employee(emp_code=code, email=_email(full, domain), full_name=full, designation=desig,
                     department_id=depts[dept].id, location_id=loc.id, join_date=jd,
                     probation_end=jd + timedelta(days=180), employment_type=etype, work_mode=mode, team=team,
                     manager_id=manager.id if manager else None,
                     work_phone=f"+91 {area} 6{rnd.randint(1000000, 9999999)}", **restricted(rnd))
        db.add(e)
        db.flush()
        new.append(e)
        by_code[code] = e
        return e

    if not any(e.location_id == br["HYD-GCB"].id for e in by_code.values()):
        coo = by_code.get("NW1021")
        for code in SUPPORT_STAFF + ["BLR-BEL"]:
            head = person(code, "Operations", f"Branch Head - {br[code].short_name}", coo, "Branch Operations", ago=rnd.randint(900, 2200),
                          mode="Office", etype="Full-time")
            br[code].branch_head_id = head.id
            person(code, "Operations", "Facilities Executive", head, "Branch Operations", mode="Office")
            if code != "BLR-BEL":
                person(code, "IT", "IT Support Engineer", by_code.get("NW1014"), "IT Operations", mode="Office")
                person(code, "Human Resources", "HR Executive", by_code.get("NW1012"), "HR Operations", mode="Hybrid")
        br["HYD-HTC"].branch_head_id = coo.id if coo else None
        for code, teams in NEW_TEAMS.items():
            for dept, team, mgr_desig, boss, members in teams:
                boss_e = by_code.get(boss)
                lead = person(code, dept, mgr_desig, boss_e, team, ago=rnd.randint(700, 2400)) if mgr_desig else boss_e
                for desig, n in members:
                    for _ in range(n):
                        person(code, dept, desig, lead, team)
        for e in new:
            leave_fn(db, e, rnd, year)
            attendance_fn(db, e, rnd)
            if (today - e.join_date).days <= 45:
                onboarding_fn(db, e)
            tenure = (today - e.join_date).days
            model = laptops[3] if "Designer" in e.designation or "Video" in e.designation else rnd.choice(laptops[:3])
            db.add(LaptopAllocation(asset_tag=f"NW-LT-{e.emp_code[2:]}", employee_id=e.id, make_model=model,
                                    os="macOS" if "MacBook" in model else "Windows 11 Enterprise",
                                    serial_number=f"SN{rnd.randint(10**7, 10**8 - 1)}",
                                    status="Ready for collection" if tenure <= 14 else rnd.choices(
                                        ["Allocated", "In repair"], [0.96, 0.04])[0],
                                    allocated_on=e.join_date, collection_location_id=e.location_id))

    # department heads and HR partners for the new departments
    legal_head = next((e for e in by_code.values() if e.designation == "Head of Legal"), None)
    ops_head = next((e for e in sorted(by_code.values(), key=lambda x: x.emp_code)
                     if e.designation.startswith("Branch Head")), None)
    for dname, head, hrbp in (("Operations", ops_head, by_code.get("NW1012")),
                              ("Legal & Compliance", legal_head, by_code.get("NW1013"))):
        d = depts[dname]
        if head and not d.head_id:
            d.head_id = head.id
        if hrbp and not d.hr_partner_id:
            d.hr_partner_id = hrbp.id

    # teams and seats for everyone (original 100 included)
    everyone = sorted(by_code.values(), key=lambda x: x.emp_code)
    counters: dict[int, int] = {}
    for e in everyone:
        if not e.team:
            mgr = db.get(Employee, e.manager_id) if e.manager_id else None
            e.team = TEAMS_OF_EXISTING.get(mgr.emp_code if mgr else e.emp_code, e.department.name if e.department else "")
        if not e.seat and e.work_mode != "Remote" and e.is_active:
            loc = db.get(Location, e.location_id)
            n = counters[loc.id] = counters.get(loc.id, 0) + 1
            e.seat = f"{loc.code.split('-')[-1]}-{1 + (n - 1) // 30}-{n:03d}"

    # holidays per state, WFH rules per branch, contacts per branch
    have_h = {(h.day, h.name, h.location_id) for h in db.scalars(select(Holiday))}
    for code, loc in br.items():
        for m, d, name in STATE_HOLIDAYS.get(loc.state, []):
            for y in (year, year + 1):
                day = date(y, m, d)
                if day >= today - timedelta(days=30) and (day, name, loc.id) not in have_h:
                    db.add(Holiday(day=day, name=name, location_id=loc.id))
                    have_h.add((day, name, loc.id))
    rules = [(br["CHN-OMR"].id, depts["Customer Success"].id, 1, "Chennai support pods: 1 WFH day a week from the shift roster."),
             (br["VSKP-RKD"].id, None, 3, "Visakhapatnam: up to 3 WFH days a week; Wednesdays are in-office team days."),
             (br["HYD-GCB"].id, depts["Customer Success"].id, 1,
              "Gachibowli support pods: 1 WFH day a week, agreed with the pod lead.")]
    for loc_id, dept_id, days, notes in rules:
        if not db.scalar(select(WfhRule).where(WfhRule.location_id == loc_id, WfhRule.department_id == dept_id)):
            db.add(WfhRule(location_id=loc_id, department_id=dept_id, days_per_week=days, min_tenure_days=90,
                           allowed_in_probation=False, notes=notes))
    for code in SUPPORT_STAFF:
        loc = br[code]
        if db.scalar(select(Contact).where(Contact.location_id == loc.id)):
            continue
        pre = loc.phone.rsplit(" ", 1)[0]
        db.add_all([
            Contact(category="HR", name=f"HR Desk - {loc.short_name}", email=f"hr.{code.split('-')[0].lower()}@{domain}",
                    phone=f"{pre} 1010", hours="Mon-Fri 9:30-18:00", location_id=loc.id),
            Contact(category="IT", name=f"IT Desk - {loc.short_name}", email=f"itsupport@{domain}", phone=f"{pre} 2100",
                    hours="Mon-Sat 8:00-20:00", location_id=loc.id),
            Contact(category="Facilities", name=f"Facilities - {loc.short_name}", email=f"facilities@{domain}",
                    phone=f"{pre} 3000", hours="Mon-Fri 9:00-18:00", location_id=loc.id),
            Contact(category="Security", name=f"Security Desk - {loc.short_name} (24x7)", email=f"security@{domain}",
                    phone=f"{pre} 9999", hours="24x7", location_id=loc.id)])

    # a few requests waiting for managers, so approvals and briefings have something to show
    if not db.scalar(select(EmployeeRequest).limit(1)):
        import secrets
        for code, kind, start, days, reason in (("NW1005", "leave", 9, 2, "Family function"),
                                                ("NW1006", "wfh", 3, 1, "Home internet installation"),
                                                ("NW1007", "leave", 15, 3, "Vacation")):
            e = by_code.get(code)
            if e and e.manager_id:
                sd = today + timedelta(days=start)
                while sd.weekday() >= 5:
                    sd += timedelta(days=1)
                db.add(EmployeeRequest(ref=f"{'LR' if kind == 'leave' else 'WFH'}-{secrets.token_hex(3).upper()}",
                                       kind=kind, employee_id=e.id, approver_id=e.manager_id,
                                       leave_code="CL" if kind == "leave" else "", start_date=sd,
                                       end_date=sd + timedelta(days=days - 1), days=days, reason=reason, status="Pending"))
                if kind == "leave":
                    bal = db.scalar(select(LeaveBalance).where(LeaveBalance.employee_id == e.id,
                                                               LeaveBalance.leave_code == "CL", LeaveBalance.year == sd.year))
                    if bal:
                        bal.pending += days
    db.flush()


def fill_attendance(db: Session, upto: date | None = None, max_days: int = 45) -> int:
    """Keep synthetic attendance current: add missing weekdays up to today for every active employee.
    Deterministic per (employee, day), so re-running gives the same records. Used only for the synthetic set."""
    upto = upto or date.today()
    emps = db.scalars(select(Employee).where(Employee.is_active.is_(True))).all()
    if not emps:
        return 0
    have = set(db.execute(select(Attendance.employee_id, Attendance.day).where(
        Attendance.day >= upto - timedelta(days=max_days))).all())
    holidays = {(h.day, h.location_id) for h in db.scalars(select(Holiday).where(Holiday.optional.is_(False)))}
    added = 0
    for i in range(max_days, -1, -1):
        d = upto - timedelta(days=i)
        if d.weekday() >= 5:
            continue
        for e in emps:
            if d < e.join_date or (e.id, d) in have:
                continue
            if (d, None) in holidays or (d, e.location_id) in holidays:
                continue
            r = random.Random(f"{e.emp_code}-{d.isoformat()}")
            remote = e.work_mode == "Remote"
            st = r.choices(["Present", "WFH", "Leave"], [0.02 if remote else 0.72, 0.93 if remote else 0.22, 0.05 + (0.01 if e.location_id % 2 else 0)])[0]
            if d == date.today() and st != "Leave" and r.random() < 0.08:
                st = "Not checked in"
            db.add(Attendance(employee_id=e.id, day=d, status=st,
                              check_in="" if st in ("Leave", "Not checked in") else f"09:{r.randint(5, 59):02d}",
                              check_out="" if st in ("Leave", "Not checked in") or d == date.today() else f"18:{r.randint(5, 59):02d}"))
            added += 1
    db.flush()
    return added
