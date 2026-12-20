#!/usr/bin/env python3
"""Draw the roadmap infographic as SVG from the GitHub milestones.

Writes ``docs/roadmap.svg`` (English) and ``docs/roadmap-de.svg`` (German).
Progress bars use the open and closed issue counts of each milestone.

Usage::

    python scripts/roadmap_infographic.py

Needs the ``gh`` CLI. Texts and order are defined below; change them together
with ROADMAP.md.
"""

from __future__ import annotations

import datetime
import json
import subprocess  # noqa: S404 - fixed argument list, no shell
from html import escape
from pathlib import Path

REPO = "christianlouis/DocuElevate"
DOCS = Path(__file__).resolve().parent.parent / "docs"

INK = "#1f2a37"
MUTED = "#5b6676"
LINE = "#d9dee6"
PAPER = "#f6f4ef"
CARD = "#ffffff"
RELEASE_COLOURS = {"1.0": "#0f766e", "1.x": "#3b6fb6", "2.0": "#b45309", "3.0": "#7c3aed"}

# (milestone on GitHub, release, column, {lang: (name, line 1, line 2)})
MILESTONES: list[tuple[str, str, int, dict[str, tuple[str, str, str]]]] = [
    (
        "Kernjob",
        "1.0",
        0,
        {
            "en": ("Core job", "Every document is read and ends", "in a clear state"),
            "de": ("Kernjob", "Jedes Dokument wird gelesen und", "endet in einem klaren Zustand"),
        },
    ),
    (
        "Trennung",
        "1.0",
        0,
        {
            "en": ("Splitting and people", "Stacks become single letters,", "each reaches the right person"),
            "de": ("Trennung", "Aus Stapeln werden einzelne Briefe,", "jeder landet bei der richtigen Person"),
        },
    ),
    (
        "Selbstbetrieb",
        "2.0",
        0,
        {
            "en": ("Self-hosting", "One container for NAS, Raspberry Pi", "or a small VM, with local AI"),
            "de": ("Selbstbetrieb", "Ein Container für NAS, Raspberry Pi", "oder kleine VM, mit lokaler KI"),
        },
    ),
    (
        "Kontext für Agenten",
        "1.x",
        0,
        {
            "en": ("Context for agents", "A readable note beside every PDF,", "MCP with rights for AI agents"),
            "de": ("Kontext für Agenten", "Lesbare Begleitdatei neben jedem PDF,", "MCP mit Rechten für KI-Agenten"),
        },
    ),
    (
        "Belege und Steuer",
        "1.x",
        1,
        {
            "en": ("Receipts and tax", "From a box of receipts to a file", "your tax adviser and tools can use"),
            "de": ("Belege und Steuer", "Vom Schuhkarton zur Akte, mit der", "Steuerberater und Tools arbeiten"),
        },
    ),
    (
        "Mitglieder an Bord",
        "1.x",
        1,
        {
            "en": ("Members on board", "From the invitation to your own", "documents in a few minutes"),
            "de": ("Mitglieder an Bord", "Von der Einladung zu den eigenen", "Dokumenten in wenigen Minuten"),
        },
    ),
    (
        "Ohne Login",
        "1.x",
        1,
        {
            "en": ("Without login", "Answer questions by link, mail,", "push or your assistant"),
            "de": ("Ohne Login", "Rückfragen per Link, Mail, Push", "oder über deinen Assistenten klären"),
        },
    ),
    (
        "Nach dem Ablegen",
        "1.x",
        1,
        {
            "en": ("After filing", "Deadlines, payments, tax folder,", "e-invoices, contracts"),
            "de": ("Nach dem Ablegen", "Fristen, Zahlungen, Steuerordner,", "E-Rechnungen, Verträge"),
        },
    ),
    (
        "Mobile",
        "1.x",
        2,
        {
            "en": ("Mobile", "The app shows what needs you", "and lets you fix it"),
            "de": ("Mobile", "Die App zeigt, was dich braucht,", "und lässt es dich erledigen"),
        },
    ),
    (
        "Einstieg",
        "2.0",
        2,
        {
            "en": ("Getting started", "First filed letter in ten minutes,", "own mail address, measured quality"),
            "de": ("Einstieg", "Erster Brief in zehn Minuten,", "eigene Post-Adresse, gemessene Qualität"),
        },
    ),
    (
        "Oberfläche",
        "1.x",
        2,
        {
            "en": ("Interface", "Slim pages, account area,", "admin area"),
            "de": ("Oberfläche", "Schlanke Seiten, Kontobereich,", "Admin-Bereich"),
        },
    ),
    (
        "SaaS",
        "3.0",
        2,
        {
            "en": ("Hosted", "Sign up, try for 30 days, pay", "per Tribe, leave any time"),
            "de": ("Gehostet", "Anmelden, 30 Tage testen, pro Tribe", "bezahlen, jederzeit gehen"),
        },
    ),
]

TEXT = {
    "en": {
        "title": "DocuElevate roadmap",
        "sub": "The intake layer for paper and mail: read, split, assign, file.",
        "flow": ["Scanner and mail", "Read", "Split", "Assign to a person", "File", "Remind"],
        "cols": ["Now", "Next", "Later"],
        "done": "{closed} of {total} done",
        "releases": [
            ("1.0", "Familienpost", "Everyone's mail, read, split, filed for the right person"),
            ("2.0", "Offen für alle", "Anyone runs it with one docker run"),
            ("3.0", "Gehostet", "Sign up, try, pay per Tribe"),
        ],
        "minor": "1.x  one step at a time between the big releases",
        "asof": "As of {date}. Progress counts issues on GitHub.",
    },
    "de": {
        "title": "DocuElevate Roadmap",
        "sub": "Die Eingangsschicht für Papier und Post: lesen, trennen, zuordnen, ablegen.",
        "flow": ["Scanner und Mail", "Lesen", "Trennen", "Person zuordnen", "Ablegen", "Erinnern"],
        "cols": ["Jetzt", "Als Nächstes", "Später"],
        "done": "{closed} von {total} erledigt",
        "releases": [
            ("1.0", "Familienpost", "Die Post aller: gelesen, getrennt, richtig abgelegt"),
            ("2.0", "Offen für alle", "Jeder betreibt es mit einem docker run"),
            ("3.0", "Gehostet", "Anmelden, testen, pro Tribe bezahlen"),
        ],
        "minor": "1.x  Schritt für Schritt zwischen den großen Releases",
        "asof": "Stand {date}. Der Fortschritt zählt Issues auf GitHub.",
    },
}

WIDTH = 1280
COL_X = [40, 450, 860]
COL_W = 380
CARD_H = 104
CARD_GAP = 14
TOP = 232


def milestone_counts() -> dict[str, tuple[int, int]]:
    """Return {title: (closed, total)} for every milestone."""
    out = subprocess.run(  # noqa: S603
        ["gh", "api", f"repos/{REPO}/milestones?state=all&per_page=100"],  # noqa: S607
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return {m["title"]: (m["closed_issues"], m["closed_issues"] + m["open_issues"]) for m in json.loads(out)}


def _text(
    x: float, y: float, content: str, size: int, fill: str = INK, weight: int = 400, anchor: str = "start"
) -> str:
    return (
        f'<text x="{x}" y="{y}" font-size="{size}" font-weight="{weight}" fill="{fill}" '
        f'text-anchor="{anchor}">{escape(content)}</text>'
    )


def _card(
    x: int, y: int, order: int, release: str, names: tuple[str, str, str], closed: int, total: int, t: dict
) -> str:
    colour = RELEASE_COLOURS[release]
    share = closed / total if total else 0
    bar_w = COL_W - 160
    parts = [
        f'<rect x="{x}" y="{y}" width="{COL_W}" height="{CARD_H}" rx="12" fill="{CARD}" stroke="{LINE}"/>',
        f'<rect x="{x}" y="{y + 14}" width="5" height="{CARD_H - 28}" rx="2.5" fill="{colour}"/>',
        f'<circle cx="{x + 34}" cy="{y + 28}" r="13" fill="{INK}"/>',
        _text(x + 34, y + 33, str(order), 13, "#ffffff", 700, "middle"),
        _text(x + 56, y + 34, names[0], 18, INK, 700),
        f'<rect x="{x + COL_W - 62}" y="{y + 15}" width="46" height="24" rx="12" fill="{colour}"/>',
        _text(x + COL_W - 39, y + 32, release, 13, "#ffffff", 700, "middle"),
        _text(x + 20, y + 56, names[1], 13, MUTED),
        _text(x + 20, y + 73, names[2], 13, MUTED),
        f'<rect x="{x + 20}" y="{y + 84}" width="{bar_w}" height="6" rx="3" fill="{LINE}"/>',
    ]
    if share:
        parts.append(
            f'<rect x="{x + 20}" y="{y + 84}" width="{max(6, bar_w * share):.0f}" height="6" rx="3" fill="{colour}"/>'
        )
    parts.append(_text(x + COL_W - 20, y + 91, t["done"].format(closed=closed, total=total), 11, MUTED, 400, "end"))
    return "\n".join(parts)


def render(lang: str, counts: dict[str, tuple[int, int]]) -> str:
    """Return the SVG text for one language."""
    t = TEXT[lang]
    rows = [sum(1 for m in MILESTONES if m[2] == col) for col in range(3)]
    body_h = max(rows) * (CARD_H + CARD_GAP)
    footer_y = TOP + 44 + body_h + 16
    height = footer_y + 150
    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {WIDTH} {height}" width="{WIDTH}" height="{height}" '
        f'role="img" aria-label="{escape(t["title"])}" font-family="Inter, -apple-system, Segoe UI, Helvetica, Arial, sans-serif">',
        f"<title>{escape(t['title'])}</title>",
        f'<rect width="{WIDTH}" height="{height}" fill="{PAPER}"/>',
        _text(40, 70, t["title"], 40, INK, 800),
        _text(40, 104, t["sub"], 18, MUTED),
    ]
    # the product in one line
    x = 40
    for index, step in enumerate(t["flow"]):
        w = 26 + len(step) * 8.6
        out.append(f'<rect x="{x:.0f}" y="132" width="{w:.0f}" height="36" rx="18" fill="{CARD}" stroke="{LINE}"/>')
        out.append(_text(x + w / 2, 155, step, 14, INK, 600, "middle"))
        x += w
        if index < len(t["flow"]) - 1:
            out.append(
                f'<path d="M{x + 8:.0f} 150 h18 m-6 -5 l6 5 l-6 5" fill="none" stroke="{MUTED}" stroke-width="1.6"/>'
            )
            x += 34
    # columns
    order = 0
    for col in range(3):
        cx = COL_X[col]
        out.append(_text(cx, TOP, t["cols"][col].upper(), 15, INK, 800))
        out.append(
            f'<rect x="{cx}" y="{TOP + 10}" width="{COL_W}" height="3" rx="1.5" fill="{INK}" opacity="{1 - col * 0.3}"/>'
        )
        y = TOP + 30
        for github_name, release, column, names in MILESTONES:
            if column != col:
                continue
            order += 1
            closed, total = counts.get(github_name, (0, 0))
            out.append(_card(cx, y, order, release, names[lang], closed, total, t))
            y += CARD_H + CARD_GAP
    # releases
    out.append(f'<line x1="40" y1="{footer_y}" x2="{WIDTH - 40}" y2="{footer_y}" stroke="{LINE}"/>')
    for index, (number, name, line) in enumerate(t["releases"]):
        rx = COL_X[index]
        colour = RELEASE_COLOURS[number]
        out.append(f'<rect x="{rx}" y="{footer_y + 22}" width="52" height="28" rx="14" fill="{colour}"/>')
        out.append(_text(rx + 26, footer_y + 41, number, 14, "#ffffff", 700, "middle"))
        out.append(_text(rx + 64, footer_y + 42, name, 18, INK, 700))
        out.append(_text(rx, footer_y + 72, line, 13, MUTED))
    out.append(f'<rect x="40" y="{footer_y + 94}" width="52" height="28" rx="14" fill="{RELEASE_COLOURS["1.x"]}"/>')
    out.append(_text(66, footer_y + 113, "1.x", 14, "#ffffff", 700, "middle"))
    out.append(_text(104, footer_y + 113, t["minor"][5:], 13, MUTED))
    today = datetime.datetime.now(tz=datetime.UTC).date().isoformat()
    out.append(_text(WIDTH - 40, footer_y + 113, t["asof"].format(date=today), 12, MUTED, 400, "end"))
    out.append("</svg>")
    return "\n".join(out) + "\n"


def main() -> None:
    counts = milestone_counts()
    for lang, name in (("en", "roadmap.svg"), ("de", "roadmap-de.svg")):
        (DOCS / name).write_text(render(lang, counts), encoding="utf-8")
        print(f"wrote docs/{name}")


if __name__ == "__main__":
    main()
