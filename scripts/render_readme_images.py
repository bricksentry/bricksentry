"""Render the README pictures in the bricksentry.org style (docs/images/demo.png, pr-comment.png).

    pip install playwright && playwright install chromium
    python scripts/render_readme_images.py

Fonts are the website's: Bricolage Grotesque (headings), IBM Plex Sans (text) and IBM Plex Mono
(code), downloaded from the Google Fonts repository into a temporary folder. Colors: ink #0B0C0E,
blue #2346D9, gray #F6F7F8 / #E8EAED, and the site's verdict pills. The numbers are the real
output of `bricksentry demo` and of its pull-request report.
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import urllib.request
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "docs" / "images"
GF = "https://raw.githubusercontent.com/google/fonts/main/ofl"
FONTS = {
    "bg.ttf": f"{GF}/bricolagegrotesque/BricolageGrotesque%5Bopsz,wdth,wght%5D.ttf",
    "ps.ttf": f"{GF}/ibmplexsans/IBMPlexSans%5Bwdth,wght%5D.ttf",
    "pmRegular.ttf": f"{GF}/ibmplexmono/IBMPlexMono-Regular.ttf",
    "pmMedium.ttf": f"{GF}/ibmplexmono/IBMPlexMono-Medium.ttf",
    "pmSemiBold.ttf": f"{GF}/ibmplexmono/IBMPlexMono-SemiBold.ttf",
}
INK, BLUE, MUTED = "#0B0C0E", "#2346D9", "#5C636E"

CSS = """
@font-face{font-family:BG;src:url(bg.ttf);font-weight:200 800}
@font-face{font-family:PS;src:url(ps.ttf);font-weight:100 700}
@font-face{font-family:PM;src:url(pmRegular.ttf);font-weight:400}
@font-face{font-family:PM;src:url(pmMedium.ttf);font-weight:500}
@font-face{font-family:PM;src:url(pmSemiBold.ttf);font-weight:600}
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:PS;color:#0B0C0E;background:#F6F7F8;padding:64px 72px}
.lg{display:flex;align-items:center;gap:12px;font:700 28px BG;letter-spacing:-.02em}
h1{font:700 60px/1.04 BG;letter-spacing:-.035em;margin-top:34px}
h1 b{color:#2346D9;font-weight:700}
.sub{font-size:26px;color:#5C636E;margin-top:12px}
.m{font-family:PM}
.c{background:#fff;border:1.5px solid #D5D9DF;border-radius:20px}
.lab{font:500 19px PM;color:#5C636E}
.v{display:inline-block;font:600 19px PM;border:1.5px solid;border-radius:999px;padding:4px 16px;white-space:nowrap}
.pass{color:#0A6B3F;background:#E9F5EF}.warn{color:#8A5A00;background:#FBF3E0}
.needs{color:#A8480A;background:#FCEFE6}.block{color:#B5161F;background:#FBEAEB}
.map{color:#2346D9;background:#EEF1FD}
.code{font:500 21px PM;background:#F6F7F8;border:1.5px solid #E8EAED;border-radius:8px;padding:1px 8px}
table{border-collapse:collapse;width:100%}
td,th{text-align:left;padding:13px 16px;border-bottom:1.5px solid #E8EAED;font-size:22px;vertical-align:middle}
th{font:500 18px PM;color:#5C636E;border-bottom:1.5px solid #D5D9DF}
td.n,th.n{text-align:right;font-family:PM}
h2{font:700 30px BG;letter-spacing:-.02em;margin:34px 0 10px}
"""


def logo() -> str:
    return ('<div class="lg"><svg width="40" height="40" viewBox="0 0 40 40">'
            f'<rect x="1.8" y="1.8" width="36.4" height="36.4" rx="9.5" fill="#fff" stroke="{INK}" stroke-width="3"/>'
            f'<rect x="8.5" y="10.5" width="10.5" height="7.5" rx="1.6" fill="{INK}"/>'
            f'<rect x="21" y="10.5" width="10.5" height="7.5" rx="1.6" fill="{INK}"/>'
            f'<rect x="14.8" y="21.3" width="10.5" height="7.5" rx="1.6" fill="{BLUE}"/></svg>bricksentry</div>')


def pill(verdict: str) -> str:
    cls = {"needs_human": "needs"}.get(verdict, verdict)
    return f'<span class="v {cls}">{verdict}</span>'


# --- demo.png: the five steps of `bricksentry demo` ------------------------------------------
STEPS = [
    ("Before editing, the agent asks what depends on the table", "whats_downstream", "map",
     "Downstream of <span class='m'>sales.orders</span>: a certified revenue table, a dashboard, a job, a Genie space and a month-close table."),
    ("It previews a DELETE of refunded orders", "preview_write", "needs_human",
     "2,000 rows removed (10%), a certified table downstream. Ran on a clone: production still has 20,000 rows."),
    ("It opens pull request #42. The join fans out", "assess_change", "block",
     "40 duplicate keys in the candidate (production had 0)."),
    ("It fixes the join and checks again", "assess_change → safe_to_ship", "needs_human",
     "6,666 rows changed, all in APAC. Review requested from finance-analytics and sales-data-eng."),
    ("Later, a nightly pipeline commits a bad MERGE", "check-last-change", "block",
     "25 duplicate keys. OPTIMIZE after it skipped. <span class='m'>RESTORE TABLE sales.orders TO VERSION AS OF 0</span> applied."),
]


def demo_html() -> tuple[int, str]:
    rows = []
    for i, (title, tool, verdict, text) in enumerate(STEPS, 1):
        v = '<span class="v map">map</span>' if verdict == "map" else pill(verdict)
        rows.append(
            f'<div class="c" style="display:flex;gap:26px;align-items:flex-start;padding:24px 30px;margin-top:16px">'
            f'<div style="flex:none;font:700 24px BG;color:#fff;background:{BLUE};width:44px;height:44px;'
            f'border-radius:50%;display:grid;place-items:center">{i}</div>'
            f'<div style="flex:1"><div style="display:flex;justify-content:space-between;gap:20px;align-items:center">'
            f'<div style="font-size:27px;font-weight:600">{title}</div>{v}</div>'
            f'<div class="lab" style="margin-top:4px">{tool}</div>'
            f'<div style="font-size:23px;line-height:1.4;color:#2B2F36;margin-top:10px">{text}</div></div></div>')
    body = (f'{logo()}<h1>Try it in 30 seconds, <b>on your laptop</b></h1>'
            '<div class="sub">One command, a 20,000-row orders table in local DuckDB. Nothing leaves your machine.</div>'
            f'<div class="m" style="background:{INK};color:#fff;border-radius:16px;padding:20px 28px;font-size:24px;margin-top:30px">'
            '<span style="color:#7D97FF">$</span> uvx --from "bricksentry[duckdb]" bricksentry demo</div>'
            + "".join(rows)
            + '<div style="font-size:24px;margin-top:28px"><b>The agent was stopped, fixed its change and handed the call to the owners.</b> '
            'The bad commit was caught and undone.</div>')
    return 1420, body


# --- pr-comment.png: the pull-request report for the demo's fan-out bug ------------------------
WHY = [("block", "duplicate-keys", "40 duplicate key(s) in candidate (base had 0)"),
       ("needs_human", "certified-downstream", "1 downstream asset tagged certified: sales.daily_revenue"),
       ("warn", "many-rows-changed", "changed 33.40% of rows (&gt; 10%)"),
       ("warn", "dashboard-downstream", "1 downstream dashboard: Exec Revenue")]
BLAST = [(1, "dashboard", "Exec Revenue", "–", "–"), (1, "job", "orders_hourly", "–", "–"),
         (1, "table", "sales.daily_revenue", "finance-analytics", "certified=true"),
         (2, "genie_space", "Revenue Q&amp;A", "–", "–"), (2, "table", "finance.month_close", "finance-analytics", "–")]


def pr_html() -> tuple[int, str]:
    why = "".join(f'<tr><td>{pill(v)}</td><td class="m" style="font-size:20px">{r}</td><td>{t}</td></tr>' for v, r, t in WHY)
    blast = "".join(f'<tr><td class="n">{d}</td><td>{k}</td><td><span class="code">{n}</span></td><td>{o}</td><td>{t}</td></tr>'
                    for d, k, n, o, t in BLAST)
    body = (f'{logo()}<h1>The check, <b>in your pull request</b></h1>'
            '<div class="sub">One comment per pull request, updated on every push. Here: the demo\'s join that duplicates 40 orders.</div>'
            '<div class="c" style="margin-top:34px;overflow:hidden">'
            '<div style="display:flex;align-items:center;gap:14px;padding:18px 30px;background:#F6F7F8;border-bottom:1.5px solid #D5D9DF;font-size:21px">'
            f'<b>bricksentry</b><span style="color:{MUTED}">commented on pull request #42</span></div>'
            '<div style="padding:26px 30px 30px">'
            f'<div style="display:flex;align-items:center;gap:18px"><span style="font:700 40px BG;letter-spacing:-.02em">bricksentry: Blocked</span>{pill("block")}</div>'
            f'<div style="font-size:21px;color:{MUTED};margin-top:8px">Tables checked: 1 · Review requested from finance-analytics, sales-data-eng</div>'
            f'<h2>Why</h2><table><tr><th>Verdict</th><th>Rule</th><th>Reason</th></tr>{why}</table>'
            '<h2>What changed in <span style="font-family:PM;font-weight:600;font-size:26px">sales.orders</span></h2>'
            '<table><tr><th class="n">Base rows</th><th class="n">Candidate rows</th><th class="n">Added</th><th class="n">Removed</th>'
            '<th class="n">Changed</th><th class="n">Unchanged</th></tr>'
            '<tr><td class="n">20,000</td><td class="n">20,040</td><td class="n">0</td><td class="n">0</td>'
            f'<td class="n" style="color:{BLUE};font-weight:600">6,679</td><td class="n">13,361</td></tr></table>'
            '<div style="font-size:21px;line-height:1.45;margin-top:14px">Most changed: <span class="code">amount</span> (6,679 rows, sum −2.48%). '
            '100% of affected rows are region = APAC. <b>40 duplicate keys on order_id.</b></div>'
            f'<h2>Blast radius: 5 downstream assets</h2><table><tr><th class="n">Depth</th><th>Kind</th><th>Name</th><th>Owner</th><th>Tags</th></tr>{blast}</table>'
            '</div></div>'
            f'<div style="font-size:20px;color:{MUTED};margin-top:18px">Verdicts come from policy rules, not from an LLM.</div>')
    return 1660, body


async def render(tmp: Path) -> None:
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        exe = os.environ.get("CHROMIUM_PATH")  # optional: a Chromium already on the machine
        browser = await p.chromium.launch(executable_path=exe) if exe else await p.chromium.launch()
        for name, (_height, body) in {"demo": demo_html(), "pr-comment": pr_html()}.items():
            page_file = tmp / f"{name}.html"
            page_file.write_text(f"<meta charset=utf8><style>{CSS}body{{width:1600px}}</style><body>{body}</body>")
            page = await browser.new_page(viewport={"width": 1600, "height": 400}, device_scale_factor=1)
            await page.goto(page_file.as_uri())
            await page.evaluate("document.fonts.ready")
            h = await page.evaluate("Math.ceil(Math.max(...[...document.body.children].map(e => e.getBoundingClientRect().bottom)) + 64)")
            await page.set_viewport_size({"width": 1600, "height": h})
            await page.screenshot(path=str(OUT / f"{name}.png"))
            await page.close()
            print(f"wrote docs/images/{name}.png (1600x{h})")
        await browser.close()


def main() -> None:
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        for fname, url in FONTS.items():
            urllib.request.urlretrieve(url, tmp / fname)
        asyncio.run(render(tmp))


if __name__ == "__main__":
    main()
