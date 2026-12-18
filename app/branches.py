"""Branch directory: finds which branch(es) a question is about and describes a branch.

Hierarchy: country > state > city > branch > department > team > employee. A city can have several branches
(Hyderabad has HITEC City, Gachibowli and Financial District), so "Hyderabad" resolves to a group and
single-branch questions about it get a clarifying answer. Misspellings ("Gachibowly", "Vizag") are matched.
"""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import Contact, Employee, Holiday, Location

OTHER_CITIES = ["pune", "mumbai", "delhi", "new delhi", "noida", "gurgaon", "gurugram", "kolkata", "kochi", "cochin",
                "ahmedabad", "jaipur", "coimbatore", "mysuru", "mysore", "vijayawada", "warangal", "lucknow",
                "indore", "bhubaneswar", "trivandrum", "thiruvananthapuram", "nagpur", "chandigarh", "goa"]


@dataclass
class BranchMatch:
    branches: list[Location] = field(default_factory=list)
    group: str = ""          # e.g. "Hyderabad" when a city with several branches was named
    unknown: str = ""        # a place we have no branch in
    corrected: dict = field(default_factory=dict)  # misspelling -> branch name

    @property
    def found(self) -> bool:
        return bool(self.branches)


def all_branches(db: Session) -> list[Location]:
    return db.scalars(select(Location).where(Location.code != "").order_by(Location.is_hq.desc(), Location.name)).all() \
        or db.scalars(select(Location).order_by(Location.name)).all()


def _terms(loc: Location) -> list[str]:
    t = {loc.name.lower(), (loc.short_name or "").lower(), (loc.code or "").lower()}
    t |= {a.strip().lower() for a in (loc.aliases or "").split(",") if a.strip()}
    return [x for x in t if x and len(x) >= 3]


def resolve(db: Session, text: str) -> BranchMatch:
    q = " " + re.sub(r"[^a-z0-9\- ]", " ", (text or "").lower()) + " "
    branches = all_branches(db)
    m = BranchMatch()
    hits: list[Location] = []
    for loc in branches:
        if any(re.search(rf"(?<![a-z]){re.escape(term)}(?![a-z])", q) for term in _terms(loc) if term != loc.city.lower()):
            hits.append(loc)
    # city names: a city with one branch -> that branch; with several -> the group
    cities: dict[str, list[Location]] = {}
    for loc in branches:
        cities.setdefault(loc.city.lower(), []).append(loc)
    for city, locs in cities.items():
        if city and re.search(rf"(?<![a-z]){re.escape(city)}(?![a-z])", q):
            if len(locs) > 1:
                if not any(h in locs for h in hits):
                    m.group = locs[0].city
                    hits += locs
            elif locs[0] not in hits:
                hits.append(locs[0])
    if not hits:  # misspellings: compare each word (and word pair) with branch terms
        words = q.split()
        grams = words + [f"{a} {b}" for a, b in zip(words, words[1:])]
        vocab = {term: loc for loc in branches for term in _terms(loc) + [loc.city.lower()] if len(term) >= 5}
        for g in grams:
            if len(g) < 5:
                continue
            close = difflib.get_close_matches(g, list(vocab), n=1, cutoff=0.82)
            if close:
                loc = vocab[close[0]]
                if close[0] == loc.city.lower() and len(cities.get(close[0], [])) > 1:
                    m.group = loc.city
                    for x in cities[close[0]]:
                        if x not in hits:
                            hits.append(x)
                elif loc not in hits:
                    hits.append(loc)
                m.corrected[g] = close[0]
    if not hits:
        for c in OTHER_CITIES:
            if re.search(rf"(?<![a-z]){c}(?![a-z])", q):
                m.unknown = c.title()
                break
    m.branches = list(dict.fromkeys(hits))
    return m


def names(locs: list[Location]) -> str:
    return ", ".join(x.name for x in locs)


def branch_card(db: Session, loc: Location, *, with_people: bool = False) -> dict:
    head = db.get(Employee, loc.branch_head_id) if loc.branch_head_id else None
    out = {"branch": loc.name, "code": loc.code, "city": loc.city, "state": loc.state, "country": loc.country,
           "address": loc.address, "working_hours": loc.working_hours, "facilities": loc.facilities,
           "reception": loc.reception, "it_desk": loc.it_desk, "phone": loc.phone, "hq": loc.is_hq,
           "branch_head": {"name": head.full_name, "designation": head.designation, "email": head.email} if head else None}
    if with_people:
        out["employees"] = db.scalar(select(func.count(Employee.id)).where(Employee.location_id == loc.id,
                                                                          Employee.is_active.is_(True)))
    return out


def holidays(db: Session, loc: Location, start, limit: int = 8) -> list[dict]:
    rows = db.scalars(select(Holiday).where((Holiday.location_id.is_(None)) | (Holiday.location_id == loc.id),
                                            Holiday.day >= start).order_by(Holiday.day).limit(limit)).all()
    return [{"date": h.day.isoformat(), "day": h.day.strftime("%A"), "name": h.name, "optional": h.optional} for h in rows]


def contacts(db: Session, loc: Location) -> list[dict]:
    rows = db.scalars(select(Contact).where((Contact.location_id.is_(None)) | (Contact.location_id == loc.id))
                      .order_by(Contact.category)).all()
    return [{"category": c.category, "name": c.name, "email": c.email, "phone": c.phone, "hours": c.hours} for c in rows]
