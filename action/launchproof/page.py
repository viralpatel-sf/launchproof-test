"""HTML for the overview. Self-contained: it loads nothing from the network."""
from __future__ import annotations

from datetime import datetime
from html import escape
from typing import Optional
from urllib.parse import quote

from .agent import catalog_label
from .comment import code
from .overview import Group, Row

_STEPS = {
    "check": {"done": "Pull requests pass", "broken": "Pull request fails", "waiting": "Not checked"},
    "live": {"done": "Tag is live", "broken": "Tag is not live", "waiting": "Not deployed"},
    "launched": {"done": "Launched", "waiting": "Not launched"},
}

_CSS = """
:root{color-scheme:light dark;--page:#e9eff3;--sheet:#fbfdfe;--ink:#14304a;--soft:#4d6479;--rule:#cbd7e0;
--done:#17705a;--broken:#b8321f;--account:#855300;--waiting:#8296a6}
@media (prefers-color-scheme:dark){:root{--page:#0f2233;--sheet:#17304a;--ink:#e8f0f6;--soft:#a9bccc;--rule:#31506b;
--done:#5cc9a7;--broken:#ff8f7a;--account:#eab25a;--waiting:#7f97ab}}
*{box-sizing:border-box}
body{margin:0;background:var(--page);color:var(--ink);font:400 1rem/1.5 "Avenir Next",Avenir,"Segoe UI Variable Text","Segoe UI",Ubuntu,sans-serif}
main{max-width:68rem;margin:0 auto;padding:clamp(1.5rem,5vw,4rem) clamp(1rem,4vw,2.5rem) 4rem}
h1{font-size:clamp(1.9rem,4.6vw,3.1rem);line-height:1.12;font-weight:600;letter-spacing:-.02em;max-width:20ch;margin:0;text-wrap:balance}
.about{color:var(--soft);margin:1rem 0 0;max-width:62ch}
.error{border-left:.3rem solid var(--broken);background:var(--sheet);padding:.75rem 1rem;margin:1.5rem 0 0;font-weight:600}
section{margin-top:2.75rem}
h2{font-size:1.2rem;font-weight:600;margin:0 0 .75rem;display:flex;align-items:baseline;gap:.6rem}
h2 span{color:var(--soft);font-weight:400;font-variant-numeric:tabular-nums}
.risk h2{color:var(--broken)}.account h2{color:var(--account)}.covered h2{color:var(--done)}
ul{list-style:none;margin:0;padding:0}
.deals{background:var(--sheet);border-radius:.35rem}
.deals>li{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.35fr);gap:.4rem 2.5rem;padding:1.35rem clamp(1rem,2.5vw,1.75rem) 1.25rem}
.deals>li+li{border-top:1px solid var(--rule)}
h3{font-size:1.08rem;line-height:1.35;font-weight:600;margin:0;overflow-wrap:anywhere}
.who{color:var(--soft);margin:.1rem 0 0;font-size:.92rem;overflow-wrap:anywhere}
.notes{grid-column:1/-1;margin:.35rem 0 0;max-width:75ch}
.links{grid-column:1/-1;display:flex;flex-wrap:wrap;gap:.25rem 1.25rem;margin-top:.15rem}
a{color:inherit;text-decoration-thickness:1px;text-underline-offset:.2em}
a:hover{text-decoration-thickness:2px}
a:focus-visible{outline:3px solid var(--account);outline-offset:3px;border-radius:2px}
/* The credit's path. Each step draws the line that leads to it, so the line
   is solid only up to the last step reached and breaks where credit is lost. */
.path{display:grid;grid-template-columns:repeat(3,1fr);margin-top:.3rem;font-size:.86rem;line-height:1.3}
.path li{position:relative;padding:1.35rem .5rem 0 0;color:var(--soft)}
.path li::before{content:"";position:absolute;top:.2rem;left:0;width:.8rem;height:.8rem;border-radius:50%;border:2px solid var(--waiting)}
.path li+li::after{content:"";position:absolute;top:calc(.6rem - 1px);left:calc(-100% + 1.1rem);right:calc(100% + .3rem);border-top:2px dotted var(--waiting)}
.path .done{color:var(--ink)}
.path .done::before{background:var(--done);border-color:var(--done)}
.path .done::after{border-top:2px solid var(--done)}
.path .broken{color:var(--broken);font-weight:600}
.path .broken::before{border:0;border-radius:0;width:.9rem;height:.9rem;top:.15rem;left:-.05rem;background:linear-gradient(45deg,transparent 42%,var(--broken) 42% 58%,transparent 58%),linear-gradient(-45deg,transparent 42%,var(--broken) 42% 58%,transparent 58%)}
.path .broken::after,.path .broken+li::after{border:0}
@media (max-width:44rem){.deals>li{grid-template-columns:minmax(0,1fr)}.path{margin-top:.6rem}}
@media print{body{background:#fff}.deals>li{break-inside:avoid}}
"""


def headline(rows: list[Row], error: Optional[str]) -> str:
    risk = sum(r.group is Group.RISK for r in rows)
    account = sum(r.group is Group.ACCOUNT for r in rows)
    if error:
        return "Deal details are unavailable right now"
    if risk:
        return f"{risk} of {_deals(len(rows))} {'is' if risk == 1 else 'are'} at risk of losing AWS credit"
    if not rows:
        return "There are no open deals yet"
    if account:
        return f"{_deals(account)} {'needs' if account == 1 else 'need'} an AWS account ID"
    return "Every deal is covered" if len(rows) > 1 else "Your deal is covered"


def render(rows: list[Row], now: datetime, error: Optional[str], server: str, hidden: int = 0) -> str:
    parts = []
    for group in Group:
        members = [r for r in rows if r.group is group]
        if members:
            items = "".join(_deal(r, server) for r in members)
            parts.append(f'<section class="{group.name.lower()}"><h2>{group.value} <span>{len(members)}</span></h2>'
                         f'<ul class="deals">{items}</ul></section>')
    if not rows and not error:
        parts.append('<p class="about">Create a deal in Partner Central, then link it to a repository '
                     "with a .launchproof.toml file.</p>")
    note = f'<p class="error" role="status">{escape(error)}</p>' if error else ""
    return ('<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'\">"
            f"<title>LaunchProof deals</title><style>{_CSS}</style></head><body><main>"
            f"<h1>{headline(rows, error)}</h1>"
            f'<p class="about">Updated {now.day} {now:%B %Y at %H:%M} UTC. These are Partner Central {catalog_label().lower()} deals, '
            f"not live client deals.{_hidden(hidden)}</p>{note}{''.join(parts)}</main></body></html>\n")


def _hidden(count: int) -> str:
    return f" {_deals(count)} without a repository {'is' if count == 1 else 'are'} hidden by the config file." if count else ""


def summary(rows: list[Row], error: Optional[str], hidden: int = 0) -> str:
    """A short version for the workflow run's page on GitHub."""
    lines = [f"## {headline(rows, error)}", ""]
    if error:
        lines += [error, ""]
    if rows:
        lines += ["| Deal | Status | What to do |", "|---|---|---|"]
        lines += [f"| {code(r.name)} | {r.group.value} | {escape(' '.join(r.notes)) or 'Nothing'} |" for r in rows[:100]]
    if hidden:
        lines += ["", _hidden(hidden).strip()]
    return "\n".join(lines) + "\n"


def _deal(row: Row, server: str) -> str:
    who = escape(", ".join(t for t in (row.company, row.opportunity_id if row.name != row.opportunity_id else "",
                                      row.stage and f"{row.stage} stage") if t))
    steps = "".join(f'<li class="{state}">{_STEPS[step][state]}</li>'
                    for step, state in (("check", row.check), ("live", row.live), ("launched", row.launched)))
    links = "".join(f'<li><a href="{escape(server)}/{quote(repo)}/pull/{int(number)}">'
                    f"{escape(repo)} pull request {int(number)}</a>{' (failing)' if failing else ''}</li>"
                    for repo, number, failing in dict.fromkeys(row.pulls))
    return (f"<li><div><h3>{escape(row.name)}</h3><p class=\"who\">{who}</p></div>"
            f'<ol class="path" aria-label="Progress of the AWS credit" style="list-style:none;padding-left:0;margin-bottom:0">{steps}</ol>'
            + (f'<p class="notes">{escape(" ".join(row.notes))}</p>' if row.notes else "")
            + (f'<ul class="links">{links}</ul>' if links else "") + "</li>")


def _deals(count: int) -> str:
    return f"{count} deal" if count == 1 else f"{count} deals"
