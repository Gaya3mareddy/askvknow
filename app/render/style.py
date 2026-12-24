"""WellB design language: the building blocks every response is made from.

Rules (they are what makes WellB recognisable, so keep them):
  * Every reply opens with a one-line **headline** that answers the question on its own.
  * An optional *meta line* of facts separated by " · " sits under the headline.
  * The body is one purposeful layout: a table, a hierarchy, a timeline, numbered steps or a short passage.
  * Caveats and next actions go in a single "> " note, never in the middle of the body.
  * The reply ends with one "Try next:" line of follow-up questions.
  * No colours, no decorative emoji, no cards: Copilot and Teams render this markdown the same way in light
    and dark mode, on desktop and mobile. Bars always sit next to the number they represent (accessibility).
  * Tables have at most 4 columns so they stay readable on a phone.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

SEP = " · "
MAX_COLS = 4


def num(x) -> str:
    if isinstance(x, float) and x.is_integer():
        x = int(x)
    return f"{x:g}" if isinstance(x, float) else str(x)


def plural(n, word: str, many: str | None = None) -> str:
    return f"{num(n)} {word if n == 1 else (many or word + 's')}"


def bar(value: float, total: float, cells: int = 8) -> str:
    """A small proportional bar, always shown beside its number (never on its own)."""
    if not total or total <= 0:
        return ""
    filled = max(0, min(cells, round(cells * float(value) / float(total))))
    return "▰" * filled + "▱" * (cells - filled)


def esc(cell) -> str:
    return str("" if cell is None else cell).replace("|", "/").replace("\n", " ").strip() or "-"


def table(headers: list[str], rows: list[list], align_right: tuple[int, ...] = ()) -> str:
    headers = headers[:MAX_COLS]
    sep = ["---:" if i in align_right else "---" for i in range(len(headers))]
    lines = ["| " + " | ".join(esc(h) for h in headers) + " |", "|" + "|".join(sep) + "|"]
    for r in rows:
        lines.append("| " + " | ".join(esc(c) for c in list(r)[:MAX_COLS]) + " |")
    return "\n".join(lines)


def bullets(items: list[str]) -> str:
    return "\n".join(f"- {i}" for i in items if i)


def steps(items: list[str]) -> str:
    return "\n".join(f"{n}. {i}" for n, i in enumerate((x for x in items if x), 1))


def kv(pairs: list[tuple[str, object]]) -> str:
    """Label/value lines for a profile-style answer."""
    return "\n".join(f"**{k}:** {esc(v)}" for k, v in pairs if v not in (None, "", "-"))


@dataclass
class View:
    headline: str
    meta: list[str] = field(default_factory=list)
    body: list[str] = field(default_factory=list)       # blocks, joined by blank lines
    note: str = ""
    follow_ups: list[str] = field(default_factory=list)
    more_available: bool = False                        # concise view hid something -> offer "more"

    def markdown(self) -> str:
        out = [f"**{self.headline.strip().rstrip('.')}**" if self.headline else ""]
        meta = SEP.join(m for m in self.meta if m)
        if meta:
            out.append(meta)
        out += [b for b in self.body if b and b.strip()]
        note = self.note
        if self.more_available:
            note = (note + " " if note else "") + "Say **more** for the full details."
        if note:
            out.append("> " + note.strip().replace("\n", "\n> "))
        if self.follow_ups:
            out.append("_Try next:_ " + SEP.join(self.follow_ups[:3]))
        return "\n\n".join(x for x in out if x)


_TABLE_SEP = re.compile(r"^\|?\s*:?-{3,}")


def plain(md: str) -> str:
    """Plain-text fallback for channels that don't render markdown (SMS-like clients, logs, screen readers)."""
    out, headers = [], None
    for line in md.splitlines():
        s = line.strip()
        if s.startswith("|"):
            cells = [c.strip() for c in s.strip("|").split("|")]
            if _TABLE_SEP.match(s):
                continue
            if headers is None:
                headers = cells
                continue
            out.append("- " + ", ".join(f"{h}: {c}" for h, c in zip(headers, cells)))
            continue
        headers = None
        s = re.sub(r"^>\s?", "", s)
        out.append(s)
    text = "\n".join(out)
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"(?<!\w)_(.+?)_(?!\w)", r"\1", text)
    text = re.sub(r"[▰▱]+", "", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()
