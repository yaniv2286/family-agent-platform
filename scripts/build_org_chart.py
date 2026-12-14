"""Generate docs/agent_org.svg - a modern visual org chart of the agent company.

Design: light background (reads on dark IDE previews too), solid domain-
colored manager headers, team cards containing member rows, and a bottom
"how everyone connects" panel describing the main flows.

Reads the org straight from database.BUILTIN_AGENTS so the chart always
matches the registered reality. Regenerate after changing the org:

    python scripts/build_org_chart.py
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from database import BUILTIN_AGENTS

OUT = REPO / "docs" / "agent_org.svg"

# display_name -> (role title, one-line responsibility)
ROLES = {
    "Marshal": ("Platform Manager", "Owns the whole org"),
    "Dean": ("Tutoring Manager", "Assigns lessons to tutors"),
    "Vita": ("Wellness Manager", "Runs the health team"),
    "Broker": ("Trading Manager", "Reaches remote traders"),
    "Pilot": ("Operations Manager", "Runs the research agents"),
    "Inspector": ("QA Manager", "Approves or blocks releases"),
    "Atlas": ("Info Routing Hub", "Forwards info to its owner"),
    "Koko Math": ("Math Tutor", "Chats, quizzes, tracks mastery"),
    "Koko English": ("English Tutor", "Chat + structured lessons"),
    "Flex": ("Fitness Coach", "Plans safe, personal workouts"),
    "Nourish": ("Nutrition", "Post-workout meal advice"),
    "Chef": ("Nutrition Coach", "Meal plans for the kids"),
    "Courier": ("Messenger", "Delivers to Telegram"),
    "Archivist": ("Data Steward", "Read-only data answers"),
    "Scout": ("Ideas Scout", "Digests + deep research"),
    "Lander": ("Land Deals", "US land acquisitions"),
    "Visa": ("Relocation", "US jobs & relocation"),
    "Neuro": ("NeuralTrader", "Trades · own deploy unit"),
    "Hunter": ("VolatilityHunter", "Market watch · own unit"),
    "QA Tutoring": ("QA Agent", "Tutoring checks"),
    "QA Wellness": ("QA Agent", "Wellness checks"),
    "QA Ops": ("QA Agent", "Ops checks"),
    "QA Trading": ("QA Agent", "Trading checks"),
    "Wizard": ("Deploy Manager", "Dispatches deploy tasks"),
}

# "Who connects to whom" - the flows that make this a company, not a list.
CONNECTIONS = [
    ("Marshal", "every manager", "delegate · health_report · run_qa (mesh asks)"),
    ("Manager", "team member", "delegates intents; remote members via AgentConnector (HMAC)"),
    ("Flex", "Nourish", "'workout completed' event triggers nutrition advice"),
    ("Scout", "Courier", "digest is delivered to the family Telegram"),
    ("Atlas", "any agent", "routes information; falls back to Archivist"),
    ("Inspector", "QA agents", "run the same checks the deploy gate runs"),
    ("Wizard", "deploy units", "koko / neuraltrader / volatilityhunter each deploy itself"),
]

DOMAIN_COLORS = {
    "platform": "#4f46e5", "tutoring": "#7c3aed", "wellness": "#059669",
    "trading": "#d97706", "operations": "#0284c7", "qa": "#dc2626",
}
DEPLOY_COLOR = "#0f766e"

CARD_W = 236
HEAD_H = 66
ROW_H = 64
PAD = 14
GAP_X = 26
ROOT_H = 78


def _esc(t: str) -> str:
    return (t or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _shadow_filter() -> str:
    return ('<filter id="s" x="-20%" y="-20%" width="140%" height="140%">'
            '<feDropShadow dx="0" dy="2" stdDeviation="4" flood-opacity="0.12"/>'
            '</filter>')


def _root_box(cx, y, agent) -> str:
    x = cx - CARD_W / 2
    name = _esc(agent.get("display_name"))
    role, blurb = ROLES.get(name, ("", ""))
    return f'''<g filter="url(#s)">
<rect x="{x}" y="{y}" width="{CARD_W}" height="{ROOT_H}" rx="14"
      fill="{DOMAIN_COLORS['platform']}"/>
<text x="{cx}" y="{y + 28}" text-anchor="middle" font-size="20" font-weight="800"
      fill="#ffffff">{name}</text>
<text x="{cx}" y="{y + 48}" text-anchor="middle" font-size="11.5"
      fill="#e0e7ff">{_esc(agent['agent_id'])} · {_esc(role)}</text>
<text x="{cx}" y="{y + 66}" text-anchor="middle" font-size="10"
      fill="#c7d2fe">{_esc(blurb)}</text>
</g>'''


def _team_card(x, y, manager, kids) -> str:
    color = DOMAIN_COLORS.get(manager.get("domain"), "#475569")
    mname = _esc(manager.get("display_name"))
    mrole, mblurb = ROLES.get(mname, ("", ""))
    card_h = HEAD_H + PAD + len(kids) * (ROW_H + 8) + PAD - 8
    parts = [f'<g filter="url(#s)">',
             f'<rect x="{x}" y="{y}" width="{CARD_W}" height="{card_h}" rx="14" '
             f'fill="#ffffff" stroke="#e2e8f0" stroke-width="1.5"/>',
             f'<path d="M{x} {y + 14} Q{x} {y} {x + 14} {y} '
             f'H{x + CARD_W - 14} Q{x + CARD_W} {y} {x + CARD_W} {y + 14} '
             f'V{y + HEAD_H} H{x} Z" fill="{color}"/>',
             f'<text x="{x + CARD_W / 2}" y="{y + 24}" text-anchor="middle" '
             f'font-size="17" font-weight="800" fill="#ffffff">{mname}</text>',
             f'<text x="{x + CARD_W / 2}" y="{y + 42}" text-anchor="middle" '
             f'font-size="10.5" fill="#ffffff" opacity="0.85">'
             f'{_esc(manager["agent_id"])} · {_esc(mrole)}</text>',
             f'<text x="{x + CARD_W / 2}" y="{y + 58}" text-anchor="middle" '
             f'font-size="9.5" fill="#ffffff" opacity="0.7">{_esc(mblurb)}</text>']
    cy = y + HEAD_H + PAD
    for kid in kids:
        kname = _esc(kid.get("display_name") or kid["name"])
        krole, kblurb = ROLES.get(kid.get("display_name"), ("", ""))
        unit = kid.get("deploy_unit", "koko")
        unit_tag = "" if unit == "koko" else f" · {unit}"
        parts += [
            f'<rect x="{x + 10}" y="{cy}" width="{CARD_W - 20}" height="{ROW_H}" '
            f'rx="9" fill="#f8fafc" stroke="#e2e8f0"/>',
            f'<rect x="{x + 10}" y="{cy}" width="4" height="{ROW_H}" rx="2" '
            f'fill="{color}"/>',
            f'<text x="{x + CARD_W / 2 + 6}" y="{cy + 19}" text-anchor="middle" '
            f'font-size="13.5" font-weight="700" fill="#0f172a">{kname}</text>',
            f'<text x="{x + CARD_W / 2 + 6}" y="{cy + 36}" text-anchor="middle" '
            f'font-size="9.5" fill="#64748b">{_esc(kid["agent_id"])} · {_esc(krole)}{unit_tag}</text>',
            f'<text x="{x + CARD_W / 2 + 6}" y="{cy + 52}" text-anchor="middle" '
            f'font-size="9" fill="#94a3b8">{_esc(kblurb)}</text>',
        ]
        cy += ROW_H + 8
    parts.append("</g>")
    return "\n".join(parts), card_h


def _edge(x1, y1, x2, y2):
    mid = (y1 + y2) / 2
    return (f'<path d="M{x1} {y1} L{x1} {mid} L{x2} {mid} L{x2} {y2}" '
            'stroke="#cbd5e1" stroke-width="2" fill="none"/>')


def _arrow(x, y):
    return (f'<path d="M{x - 4} {y - 3} L{x + 4} {y - 3} L{x} {y + 3} Z" '
            'fill="#64748b"/>')


def _connections_panel(x, y, w) -> str:
    row_h = 24
    h = 40 + len(CONNECTIONS) * row_h + 10
    parts = [f'<g filter="url(#s)">',
             f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="14" '
             f'fill="#ffffff" stroke="#e2e8f0" stroke-width="1.5"/>',
             f'<text x="{x + w / 2}" y="{y + 26}" text-anchor="middle" '
             f'font-size="13" font-weight="800" fill="#0f172a">'
             f'How everyone connects</text>']
    cy = y + 44
    for src, dst, how in CONNECTIONS:
        parts.append(
            f'<text x="{x + 24}" y="{cy + 6}" font-size="11" fill="#334155">'
            f'<tspan font-weight="700" fill="#0f172a">{_esc(src)}</tspan>'
            f' &#8594; <tspan font-weight="700" fill="#0f172a">{_esc(dst)}</tspan>'
            f'  —  {_esc(how)}</text>')
        cy += row_h
    parts.append("</g>")
    return "\n".join(parts), h


def main() -> None:
    agents = list(BUILTIN_AGENTS)
    by_id = {a["agent_id"]: a for a in agents}
    children: dict[str, list] = {}
    for a in agents:
        if a.get("manager_agent_id"):
            children.setdefault(a["manager_agent_id"], []).append(a)

    root = by_id["orchestrator"]
    order = ["tutoring_manager", "wellness_manager", "trading_manager",
             "ops_manager", "qa_manager", "info_hub", "messenger"]
    managers = sorted(children.get("orchestrator", []),
                      key=lambda a: order.index(a["agent_id"])
                      if a["agent_id"] in order else 99)

    cols = len(managers)
    width = 40 + cols * CARD_W + (cols - 1) * GAP_X
    root_y = 56
    cards_y = root_y + ROOT_H + 56
    kids_lists = {m["agent_id"]: sorted(children.get(m["agent_id"], []),
                                        key=lambda a: a["agent_id"])
                  for m in managers}
    max_card = max(HEAD_H + PAD * 2 + len(k) * (ROW_H + 8) - 8
                   for k in kids_lists.values())
    deploy_y = cards_y + max_card + 40
    conn_y = deploy_y + 62 + 28
    conn_h = 40 + len(CONNECTIONS) * 24 + 10
    height = conn_y + conn_h + 30

    svg = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" '
           f'height="{height}" viewBox="0 0 {width} {height}" '
           'font-family="Segoe UI, Arial, sans-serif">',
           "<defs>" + _shadow_filter() + "</defs>",
           f'<rect width="{width}" height="{height}" fill="#f1f5f9"/>',
           f'<text x="{width / 2}" y="34" text-anchor="middle" font-size="22" '
           'font-weight="800" fill="#0f172a">Agent Organization — Family Platform</text>']

    cx = width / 2
    svg.append(_root_box(cx, root_y, root))

    for i, m in enumerate(managers):
        # RTL reading order: first team renders rightmost
        mx = 20 + (cols - 1 - i) * (CARD_W + GAP_X)
        svg.append(_edge(cx, root_y + ROOT_H, mx + CARD_W / 2, cards_y))
        card, _ = _team_card(mx, cards_y, m, kids_lists[m["agent_id"]])
        svg.append(card)

    # Deploy manager footer strip
    dep_x = cx - 260
    svg.append(f'''<g filter="url(#s)">
<rect x="{dep_x}" y="{deploy_y}" width="520" height="62" rx="14"
      fill="{DEPLOY_COLOR}"/>
<text x="{cx}" y="{deploy_y + 27}" text-anchor="middle" font-size="16"
      font-weight="800" fill="#ffffff">Wizard — Deploy Manager</text>
<text x="{cx}" y="{deploy_y + 47}" text-anchor="middle" font-size="11"
      fill="#ccfbf1">Dispatches deploy tasks · each unit (koko / neuraltrader /
      volatilityhunter) deploys itself</text>
</g>''')

    panel, _ = _connections_panel(20, conn_y, width - 40)
    svg.append(panel)

    svg.append("</svg>")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("\n".join(svg), encoding="utf-8")
    print(f"wrote {OUT} ({width}x{height})")


if __name__ == "__main__":
    main()
