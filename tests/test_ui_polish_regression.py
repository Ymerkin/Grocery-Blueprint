"""Playwright regression suite for UI polish (R1 bug fixes, R2 unslop refinements, R3 contracts,
multi-viewport Chromium & WebKit layout checks, and optional screenshot capture).

Run standalone:
  python3 tests/test_ui_polish_regression.py [--screenshots-dir /tmp/ui_polish_shots]
"""
import argparse
import copy
import http.server
import json
import os
import re
import shutil
import socketserver
import sys
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
INDEX_HTML = ROOT / "index.html"
PRICES_JSON = ROOT / "prices.json"
STORES_JSON = ROOT / "stores.json"

parser = argparse.ArgumentParser(add_help=False)
parser.add_argument("--screenshots-dir", default=os.environ.get("GB_SCREENSHOT_DIR", ""))
ARGS, _ = parser.parse_known_args()
SHOT_DIR = Path(ARGS.screenshots_dir) if ARGS.screenshots_dir else None
if SHOT_DIR:
    SHOT_DIR.mkdir(parents=True, exist_ok=True)

CHROME = shutil.which("google-chrome") or shutil.which("chromium")
fails = []


def check(label, cond, info=""):
    print(("PASS " if cond else "FAIL ") + label + ("" if cond else f" -> {info}"))
    if not cond:
        fails.append(label)


def make_fresh_prices(hours_ago=2):
    now = datetime.now(timezone.utc)
    iso = (now - timedelta(hours=hours_ago)).isoformat()
    d = json.loads(PRICES_JSON.read_text(encoding="utf-8"))
    for cm in d.get("metadata", {}).get("chains", {}).values():
        cm["published_at"] = iso
    for pr in d.get("promotions", {}).values():
        if isinstance(pr, dict):
            if "published_at" in pr:
                pr["published_at"] = iso
            for off in pr.get("offers") or []:
                if isinstance(off, dict):
                    off["start_time"] = (now - timedelta(hours=24)).isoformat()
                    off["end_time"] = (now + timedelta(hours=48)).isoformat()
    return d


def make_stale_prices(hours_ago=60):
    return make_fresh_prices(hours_ago=hours_ago)


def make_tied_fresh_prices():
    """Fresh prices.json where every compared store has identical pack prices/quantities so all 12 tie."""
    d = make_fresh_prices(hours_ago=2)
    chains = list(d["metadata"]["chains"].keys())
    if not chains:
        return d
    template_entries = {}
    for ing_key, entry in list(d["ingredients"].items()):
        sample = next((copy.deepcopy(entry[c]) for c in chains if c in entry), None)
        if sample:
            sample["packPrice"] = 10.0
            template_entries[ing_key] = sample
    for ing_key, sample in template_entries.items():
        new_entry = {"ingredient_name": d["ingredients"][ing_key]["ingredient_name"]}
        for ck in chains:
            item = copy.deepcopy(sample)
            new_entry[ck] = item
        d["ingredients"][ing_key] = new_entry
    for ck, cm in d["metadata"]["chains"].items():
        cm["priced_count"] = len(template_entries)
    return d


def serve_variant(prices_obj):
    tmp = Path(tempfile.mkdtemp(prefix="gb-ui-polish-"))
    shutil.copy(INDEX_HTML, tmp / "index.html")
    if STORES_JSON.exists():
        shutil.copy(STORES_JSON, tmp / "stores.json")
    (tmp / "prices.json").write_text(json.dumps(prices_obj, ensure_ascii=False), encoding="utf-8")

    class H(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **k):
            super().__init__(*a, directory=str(tmp), **k)

        def log_message(self, *a):
            pass

    srv = socketserver.TCPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, tmp


def run_source_checks():
    html = INDEX_HTML.read_text(encoding="utf-8")
    check("R2 source: Heebo absent from index.html", "Heebo" not in html)
    check("R2 source: Noto Sans Hebrew present", "Noto Sans Hebrew" in html)
    check("R2 source: Plus Jakarta Sans present", "Plus Jakarta Sans" in html)

    small_txt = re.findall(r"\btext-\[(?:7|8|9|10|11)px\]", html)
    check("R2 source: zero text-[7..11px] utilities", not small_txt, small_txt[:10])

    # Check class attributes / dynamic className assignments for uppercase, tracking-*, transition-[width], physical spacing
    class_snippets = re.findall(r'(?:class|className)\s*[+=:]\s*(?:"([^"]*)"|\'([^\']*)\'|`([^`]*)`)', html)
    joined_classes = " ".join(" ".join(g for g in tup if g) for tup in class_snippets)

    upper_track = re.findall(r"\b(?:uppercase|tracking-[a-z0-9-]+)\b", joined_classes)
    check("R2 source: zero uppercase or tracking-* classes", not upper_track, upper_track[:10])

    phys_classes = re.findall(r"\b(?:ml|mr|pl|pr)-[0-9\[]|\btext-(?:left|right)\b", joined_classes)
    check("R2 source: zero physical directional classes (ml/mr/pl/pr/text-left/text-right)", not phys_classes, phys_classes[:10])

    check("R2 source: #cartProgressBar has no transition-[width]", "transition-[width]" not in html)


def main():
    run_source_checks()

    with sync_playwright() as p:
        chromium_args = ["--no-sandbox"]
        b = p.chromium.launch(executable_path=CHROME, args=chromium_args)

        # ------------------------------------------------------------------
        # 1. R1.1 Lowest-on-tie: stale (>48h) AND artificially tied fresh
        # ------------------------------------------------------------------
        for label, payload in [("stale >48h tie", make_stale_prices()), ("fresh tied prices", make_tied_fresh_prices())]:
            srv, tmp = serve_variant(payload)
            try:
                pg = b.new_page(viewport={"width": 1280, "height": 900})
                errs = []
                pg.on("pageerror", lambda e: errs.append(str(e)))
                pg.goto(f"http://127.0.0.1:{srv.server_address[1]}/index.html")
                pg.wait_for_function("state.livePricesLoaded && Object.keys(STORE_DIRECTORY.stores).length > 500", timeout=15000)
                pg.evaluate("switchTab('Cart')")
                pg.wait_for_timeout(300)
                res = pg.evaluate("""() => {
                  const cards = [...document.querySelectorAll('#supermarketPriceGrid > div')];
                  const totals = cards.map(c => {
                    const totEl = c.querySelector('.text-2xl');
                    const m = (totEl ? totEl.textContent : c.textContent).match(/(?:^|[^+])₪([0-9]+\\.[0-9]{2})/);
                    return m ? m[1] : null;
                  });
                  const lowestBadges = cards.filter(c => /\\bLowest\\b/.test(c.innerText)).length;
                  // Exclude stacked breakdown bar segments (div.h-full) which always carry bg-[#0E6F4E] even at width: 0.0%.
                  const pineNodes = [...document.querySelectorAll('#supermarketPriceGrid, #supermarketPriceGrid *')].filter(el => {
                    if (el.matches('div.h-full')) return false;
                    const cs = getComputedStyle(el);
                    return cs.backgroundColor === 'rgb(14, 111, 78)' || cs.borderColor === 'rgb(14, 111, 78)' || cs.color === 'rgb(14, 111, 78)';
                  }).length;
                  return { count: cards.length, uniqueTotals: new Set(totals).size, totals: totals.slice(0, 4), lowestBadges, pineNodes };
                }""")
                check(
                    f"R1 Lowest-on-tie ({label}): 12 tied cards, 0 Lowest badges, 0 #0E6F4E accents",
                    res["count"] == 12 and res["uniqueTotals"] == 1 and res["lowestBadges"] == 0 and res["pineNodes"] == 0,
                    res,
                )
                check(f"R1 Lowest-on-tie ({label}): zero JS errors", not errs, errs)
                pg.close()
            finally:
                srv.shutdown()
                shutil.rmtree(tmp, ignore_errors=True)

        # ------------------------------------------------------------------
        # 2. Fresh fixture: R1 differing prices, Mixed Bidi titles, R2 Unslop, R3 Preservation
        # ------------------------------------------------------------------
        srv, tmp = serve_variant(make_fresh_prices())
        try:
            pg = b.new_page(viewport={"width": 1280, "height": 900})
            errs = []
            pg.on("pageerror", lambda e: errs.append(str(e)))
            pg.goto(f"http://127.0.0.1:{srv.server_address[1]}/index.html")
            pg.wait_for_function("state.livePricesLoaded && Object.keys(STORE_DIRECTORY.stores).length > 500", timeout=15000)

            # Ensure online store is selected so #btnQuickOnlineCart is visible
            pg.evaluate("state.currentStore = 'rami_levy'; saveState(); renderAll();")
            pg.wait_for_timeout(300)

            # R1.1 Differing fresh prices -> Lowest badge on winner(s) only + #0E6F4E
            pg.evaluate("switchTab('Cart')")
            pg.wait_for_timeout(300)
            diff_res = pg.evaluate("""() => {
              const cards = [...document.querySelectorAll('#supermarketPriceGrid > div')];
              const parsed = cards.map(c => {
                const totEl = c.querySelector('.text-2xl');
                const m = (totEl ? totEl.textContent : c.textContent).match(/(?:^|[^+])₪([0-9]+\\.[0-9]{2})/);
                const hasLowest = [...c.querySelectorAll('span')].some(s => s.textContent.trim() === 'Lowest');
                const hasDelta = /\\+₪[0-9]+\\.[0-9]{2}/.test(c.textContent);
                const hasPine = [...c.querySelectorAll('*')].some(el => getComputedStyle(el).backgroundColor === 'rgb(14, 111, 78)');
                return { total: m ? parseFloat(m[1]) : NaN, hasLowest, hasDelta, hasPine };
              });
              const minT = Math.min(...parsed.map(x => x.total));
              const maxT = Math.max(...parsed.map(x => x.total));
              const winnersOk = parsed.every(x => Math.abs(x.total - minT) < 0.01 ? (x.hasLowest && x.hasPine) : (!x.hasLowest && x.hasDelta));
              return { count: parsed.length, minT, maxT, winnersOk, lowestCount: parsed.filter(x => x.hasLowest).length };
            }""")
            check(
                "R1 differing fresh prices: only lowest store(s) get Lowest badge + #0E6F4E accent",
                diff_res["count"] == 12 and diff_res["maxT"] > diff_res["minT"] and diff_res["lowestCount"] >= 1 and diff_res["winnersOk"],
                diff_res,
            )

            # R1.1b IEEE-754 ₪0.01 boundary regression in renderSupermarketComparison()
            cent_res = pg.evaluate("""() => {
              const origCalc = calculateCartTotals;
              function runCase(totalsByIdx) {
                const cfgs = comparedStoreConfigs();
                const map = {};
                cfgs.forEach((s, i) => { map[s.id] = totalsByIdx[i]; });
                calculateCartTotals = (id) => {
                  const tot = map[id] ?? 250.0;
                  return {
                    totalCart: tot,
                    actualTotal: tot,
                    estimatedTotal: 0,
                    estimatedChainsTotal: 0,
                    estimatedBaselineTotal: 0,
                    userEnteredTotal: 0,
                    totalItemsToBuy: 10,
                    actualCount: 10,
                    estimatedCount: 0,
                    estimatedChainsCount: 0,
                    estimatedBaselineCount: 0,
                    userEnteredCount: 0,
                    noPriceCount: 0,
                    pricedCount: 10,
                    isPublishedStore: true,
                    publishedTotal: tot,
                  };
                };
                renderSupermarketComparison();
                const cards = [...document.querySelectorAll('#supermarketPriceGrid > div')];
                return cards.map(c => ({
                  total: c.querySelector('.text-2xl')?.textContent?.trim(),
                  hasLowest: [...c.querySelectorAll('span')].some(s => s.textContent.trim() === 'Lowest'),
                  hasPlus01: /\\+₪0\\.01\\b/.test(c.textContent),
                  hasPlus50: /\\+₪50\\.00\\b/.test(c.textContent),
                }));
              }
              try {
                const reproA = runCase([200.00, ...Array(11).fill(200.01)]);
                const reproB = runCase([200.00, 200.01, ...Array(10).fill(250.00)]);
                const reproC = runCase([300.10, ...Array(11).fill(300.11)]);
                return { reproA, reproB, reproC };
              } finally {
                calculateCartTotals = origCalc;
                renderSupermarketComparison();
              }
            }""")
            repro_a_ok = (
                len(cent_res["reproA"]) == 12
                and sum(1 for c in cent_res["reproA"] if c["hasLowest"]) == 1
                and sum(1 for c in cent_res["reproA"] if c["hasPlus01"] and not c["hasLowest"]) == 11
            )
            repro_b_ok = (
                len(cent_res["reproB"]) == 12
                and sum(1 for c in cent_res["reproB"] if c["hasLowest"]) == 1
                and sum(1 for c in cent_res["reproB"] if c["hasPlus01"] and not c["hasLowest"]) == 1
                and sum(1 for c in cent_res["reproB"] if c["hasPlus50"] and not c["hasLowest"]) == 10
            )
            repro_c_ok = (
                len(cent_res["reproC"]) == 12
                and sum(1 for c in cent_res["reproC"] if c["hasLowest"]) == 1
                and sum(1 for c in cent_res["reproC"] if c["hasPlus01"] and not c["hasLowest"]) == 11
            )
            check(
                "R1 IEEE-754 ₪0.01 boundary: 200.00 vs 200.01, 200.00/200.01/250.00, and 300.10 vs 300.11",
                repro_a_ok and repro_b_ok and repro_c_ok,
                {
                    "reproA_lowest": sum(1 for c in cent_res["reproA"] if c["hasLowest"]),
                    "reproA_plus01": sum(1 for c in cent_res["reproA"] if c["hasPlus01"]),
                    "reproB_lowest": sum(1 for c in cent_res["reproB"] if c["hasLowest"]),
                    "reproB_plus01": sum(1 for c in cent_res["reproB"] if c["hasPlus01"]),
                    "reproB_plus50": sum(1 for c in cent_res["reproB"] if c["hasPlus50"]),
                    "reproC_lowest": sum(1 for c in cent_res["reproC"] if c["hasLowest"]),
                    "reproC_plus01": sum(1 for c in cent_res["reproC"] if c["hasPlus01"]),
                },
            )

            # R1.2 Mixed Hebrew/English branch titles across comparison grid, store checks, branch search, storeDeals
            bidi_res = pg.evaluate("""() => {
              function tokenOrder(el, tokens) {
                const rects = {};
                const w = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
                let n;
                while ((n = w.nextNode())) {
                  const t = n.nodeValue.trim();
                  if (!t) continue;
                  for (const tok of tokens) {
                    if (!(tok in rects) && t.includes(tok)) {
                      const idx = n.nodeValue.indexOf(tok);
                      const r = document.createRange();
                      r.setStart(n, idx);
                      r.setEnd(n, idx + tok.length);
                      rects[tok] = r.getBoundingClientRect();
                    }
                  }
                }
                return rects;
              }
              const cardSpan = [...document.querySelectorAll('#supermarketPriceGrid span.break-words')].find(s => s.textContent.includes('שופרסל ONLINE'));
              const cardBdis = cardSpan ? [...cardSpan.querySelectorAll('bdi')] : [];
              const cardRects = cardSpan ? tokenOrder(cardSpan, ['שופרסל', 'ONLINE', 'Online']) : {};

              const chkLabel = [...document.querySelectorAll('#connectedStoreChecks label span')].find(s => s.textContent.includes('שופרסל ONLINE'));
              const chkRects = chkLabel ? tokenOrder(chkLabel, ['שופרסל', 'ONLINE', 'Online']) : {};

              const savedCompare = (state.compareSelection || []).slice();
              const savedComparedBranches = (state.comparedBranches || []).slice();
              const savedCurrent = state.currentStore;
              chooseDirectoryStore('shufersal::778');
              const dealsHdr = document.querySelector('#storeDeals h3');
              const dealsRects = dealsHdr ? tokenOrder(dealsHdr, ['שופרסל', 'GOOD MARKET', 'אהליאב ירושלים']) : {};
              // Restore comparison selection so downstream checks see the 12 default branches
              state.comparedBranches = savedComparedBranches;
              state.compareSelection = savedCompare;
              state.currentStore = savedCurrent;
              delete SUPERMARKETS['shufersal::778'];
              saveState(); renderAll(); renderBranchResults(); renderConnectedStoreChecks();

              // Mixed Hebrew/Latin address in branch search (e.g., מתחם G) lives in 2nd div (detail)
              const bs = document.getElementById('branchSearch');
              bs.value = 'מתחם G';
              bs.dispatchEvent(new Event('input', { bubbles: true }));
              const brDetail = document.querySelector('#branchResults button > div:nth-child(2)');
              const brBdiDirs = brDetail ? [...brDetail.querySelectorAll('bdi')].map(b => b.getAttribute('dir')) : [];
              const brRects = brDetail ? tokenOrder(brDetail, ['מתחם', 'G']) : {};
              bs.value = '';
              bs.dispatchEvent(new Event('input', { bubbles: true }));

              return {
                cardText: cardSpan ? cardSpan.textContent.trim() : null,
                cardDir: cardSpan ? cardSpan.getAttribute('dir') : null,
                cardBdiDirs: cardBdis.map(b => b.getAttribute('dir')),
                cardOrderOk: !!(cardRects['שופרסל'] && cardRects['ONLINE'] && cardRects['Online'] && cardRects['שופרסל'].left < cardRects['ONLINE'].left && cardRects['ONLINE'].left < cardRects['Online'].left),
                chkOrderOk: !!(chkRects['שופרסל'] && chkRects['ONLINE'] && chkRects['ONLINE'].left > chkRects['שופרסל'].left),
                dealsOrderOk: !!(dealsRects['שופרסל'] && dealsRects['GOOD MARKET'] && dealsRects['אהליאב ירושלים'] && dealsRects['שופרסל'].left < dealsRects['GOOD MARKET'].left && dealsRects['GOOD MARKET'].left < dealsRects['אהליאב ירושלים'].left),
                brFound: !!brDetail,
                brDir: brDetail ? brDetail.getAttribute('dir') : null,
                brBdiDirs,
                brOrderOk: !!(brRects['מתחם'] && brRects['G'] && brRects['מתחם'].left < brRects['G'].left),
              };
            }""")
            check(
                "R1 mixed bidi: 'שופרסל - שופרסל ONLINE (Online)' preserves textContent and logical LTR visual order in comparison card",
                bidi_res["cardText"] == "שופרסל - שופרסל ONLINE (Online)" and bidi_res["cardDir"] == "ltr"
                and "rtl" in bidi_res["cardBdiDirs"] and "ltr" in bidi_res["cardBdiDirs"] and bidi_res["cardOrderOk"],
                bidi_res,
            )
            check(
                "R1 mixed bidi: connectedStoreChecks, storeDeals, and branchResults (מתחם G) keep logical reading order",
                bidi_res["chkOrderOk"] and bidi_res["dealsOrderOk"] and bidi_res["brFound"] and bidi_res["brDir"] == "ltr"
                and "rtl" in bidi_res["brBdiDirs"] and "ltr" in bidi_res["brBdiDirs"] and bidi_res["brOrderOk"],
                bidi_res,
            )

            # R2: Header primary vs secondary CTA, progress bar scaleX, timestamps, nav counts, filters
            pg.evaluate("state.currentStore = 'rami_levy'; saveState(); renderAll();")
            pg.wait_for_timeout(200)
            r2_ui = pg.evaluate("""() => {
              const online = document.getElementById('btnQuickOnlineCart');
              const onlineCs = getComputedStyle(online);
              const onlineIcon = online.querySelector('i');
              const secIds = ['btnQuickCheapest', 'btnOpenCreateCustomMeal', 'btnQuickWhatsApp'];
              const secNotPine = secIds.every(id => getComputedStyle(document.getElementById(id)).backgroundColor !== 'rgb(14, 111, 78)');

              const bodyFont = getComputedStyle(document.body).fontFamily;

              // Check timestamps omit seconds in supermarket cards & aisle headers
              switchTab('Cart');
              const gridTimes = document.getElementById('supermarketPriceGrid').innerText;
              const aisleTimes = document.getElementById('groceryAislesContainer').innerText;
              const hasSeconds = /\\b\\d{2}:\\d{2}:\\d{2}\\b/.test(gridTimes) || /\\b\\d{2}:\\d{2}:\\d{2}\\b/.test(aisleTimes);

              // Progress bar scaleX
              const bar = document.getElementById('cartProgressBar');
              const barCs = getComputedStyle(bar);
              const barHasScaleX = (bar.style.transform || '').includes('scaleX(');
              const firstChk = document.querySelector('#groceryAislesContainer input[type="checkbox"]');
              let afterTransform = '';
              if (firstChk) {
                firstChk.click();
                afterTransform = document.getElementById('cartProgressBar').style.transform || '';
                firstChk.click();
              }

              // Nav count labels
              const planCnt = document.getElementById('tabCountPlan').textContent.trim();
              const cartCnt = document.getElementById('tabCountCart').textContent.trim();
              const pantryCnt = document.getElementById('tabCountPantry').textContent.trim();

              // Macros copy & no 'per plate' / '/ portion'
              switchTab('Macros');
              const macrosTxt = document.getElementById('macrosSummary').innerText + ' ' + document.getElementById('macrosDaysContainer').innerText;
              const hasAvgKcalDay = macrosTxt.includes('avg kcal / planned day');
              const hasPerServing = macrosTxt.includes('/ serving');
              const legacyUnitCopy = /Per plate|\\/ portion/i.test(document.body.innerText);

              return {
                onlineBg: onlineCs.backgroundColor,
                onlineIconMuted: onlineIcon ? onlineIcon.classList.contains('text-slate-500') : false,
                secNotPine,
                bodyFont,
                hasSeconds,
                barClass: bar.className,
                barOrigin: barCs.transformOrigin,
                barHasScaleX,
                afterTransform,
                planCnt, cartCnt, pantryCnt,
                hasAvgKcalDay, hasPerServing, legacyUnitCopy,
              };
            }""")
            check(
                "R2 header: #btnQuickOnlineCart is single #0E6F4E CTA with readable icon; secondary actions quiet",
                r2_ui["onlineBg"] == "rgb(14, 111, 78)" and not r2_ui["onlineIconMuted"] and r2_ui["secNotPine"],
                r2_ui,
            )
            check(
                "R2 fonts: computed body font uses Plus Jakarta Sans + Noto Sans Hebrew (no Heebo)",
                "Plus Jakarta Sans" in r2_ui["bodyFont"] and "Noto Sans Hebrew" in r2_ui["bodyFont"] and "Heebo" not in r2_ui["bodyFont"],
                r2_ui["bodyFont"],
            )
            check("R2 timestamps: no :SS seconds in store card or aisle timestamps", not r2_ui["hasSeconds"])
            check(
                "R2 motion: #cartProgressBar uses scaleX + transform-origin left",
                "transition-[width]" not in r2_ui["barClass"]
                and r2_ui["barHasScaleX"]
                and "scaleX(" in r2_ui["afterTransform"]
                and ("origin-left" in r2_ui["barClass"])
                and (r2_ui["barOrigin"].startswith("0px") or r2_ui["barOrigin"].startswith("0%")),
                r2_ui,
            )
            check(
                "R2 copy: nav counts ('meals', 'to buy', 'used'), 'avg kcal / planned day', '/ serving' unified",
                bool(re.match(r"^\d+\s+meals$", r2_ui["planCnt"]))
                and "to buy" in r2_ui["cartCnt"]
                and bool(re.match(r"^\d+\s+used$", r2_ui["pantryCnt"]))
                and r2_ui["hasAvgKcalDay"] and r2_ui["hasPerServing"] and not r2_ui["legacyUnitCopy"],
                r2_ui,
            )

            # R2 DOM typography & weights scan across all 5 tabs
            typo_issues = pg.evaluate("""() => {
              const bad = { smallText: [], heavyClass: [], heavyComputed: [], upperOrTracked: [], physClass: [] };
              const tabs = ['Plan', 'Cart', 'Macros', 'Pantry', 'Preferences'];
              for (const tab of tabs) {
                switchTab(tab);
                for (const el of document.querySelectorAll('body *')) {
                  const cs = getComputedStyle(el);
                  if (cs.display === 'none' || cs.visibility === 'hidden') continue;
                  const r = el.getBoundingClientRect();
                  if (r.width === 0 || r.height === 0) continue;
                  const cls = el.getAttribute('class') || '';
                  if (/\\b(font-extrabold|font-bold)\\b/.test(cls)) bad.heavyClass.push(tab + ':' + (el.id || cls.slice(0, 40)));
                  if (/\\b(uppercase|tracking-[a-z0-9-]+)\\b/.test(cls)) bad.upperOrTracked.push(tab + ':' + (el.id || cls.slice(0, 40)));
                  if (/\\b(ml|mr|pl|pr)-\\d|\\btext-(left|right)\\b/.test(cls)) bad.physClass.push(tab + ':' + (el.id || cls.slice(0, 40)));
                  // Only inspect leaf text-bearing elements (excluding pure icon tags <i> / <svg>)
                  if (el.tagName === 'I' || el.tagName === 'SVG' || el.closest('svg')) continue;
                  const ownText = [...el.childNodes].filter(n => n.nodeType === 3 && n.nodeValue.trim()).map(n => n.nodeValue.trim()).join('');
                  if (!ownText) continue;
                  const fs = parseFloat(cs.fontSize);
                  if (fs < 11.99) bad.smallText.push(`${tab}:${el.tagName}.${el.id || ''} fs=${fs} "${ownText.slice(0, 20)}"`);
                  const fw = parseInt(cs.fontWeight, 10);
                  if (fw >= 700 && el.tagName !== 'B' && el.tagName !== 'STRONG') bad.heavyComputed.push(`${tab}:${el.tagName}.${el.id || ''} fw=${fw} "${ownText.slice(0, 20)}"`);
                  if (cs.textTransform === 'uppercase') bad.upperOrTracked.push(`${tab}:computed-uppercase "${ownText.slice(0, 20)}"`);
                }
              }
              switchTab('Plan');
              return {
                smallText: bad.smallText.slice(0, 8),
                heavyClass: bad.heavyClass.slice(0, 8),
                heavyComputed: bad.heavyComputed.slice(0, 8),
                upperOrTracked: bad.upperOrTracked.slice(0, 8),
                physClass: bad.physClass.slice(0, 8),
              };
            }""")
            check("R2 typography: zero visible text < 12px across all 5 tabs", not typo_issues["smallText"], typo_issues["smallText"])
            check("R2 weights: zero font-extrabold/font-bold or computed >=700 across all 5 tabs", not typo_issues["heavyClass"] and not typo_issues["heavyComputed"], typo_issues)
            check("R2 labels: zero uppercase or tracking-* classes across all 5 tabs", not typo_issues["upperOrTracked"], typo_issues["upperOrTracked"])
            check("R2 RTL logical: zero physical directional classes in rendered DOM", not typo_issues["physClass"], typo_issues["physClass"])

            # R2 filter buttons work (semantic active selector)
            pg.evaluate("switchTab('Plan')")
            pg.click(".plan-type-btn[data-type='lunch']")
            lunch_ok = pg.evaluate("document.querySelector('.plan-type-btn[data-type=\"lunch\"]')?.getAttribute('aria-pressed') === 'true'")
            pg.click(".plan-type-btn[data-type='explorer']")
            pg.wait_for_timeout(150)
            pg.click(".exp-filter-btn[data-type='lunch']")
            exp_ok = pg.evaluate("""(() => {
              const btn = document.querySelector('.exp-filter-btn[data-type="lunch"]');
              const budgetHero = [...document.querySelectorAll('#explorerFiltersContainer button')].some(b => /budget hero/i.test(b.textContent));
              const cards = document.querySelectorAll('#explorerCardsContainer > div').length;
              return { active: btn?.getAttribute('aria-pressed') === 'true' || btn?.classList.contains('gb-active-filter'), budgetHero, cards };
            })()""")
            pg.click(".plan-type-btn[data-type='dinner']")

            pg.evaluate("switchTab('Pantry')")
            pg.click(".pantry-cat-btn[data-cat='spices']")
            pantry_ok = pg.evaluate("""(() => {
              const btn = document.querySelector('.pantry-cat-btn[data-cat="spices"]');
              const grid = document.getElementById('pantryGridContainer');
              return {
                active: btn?.getAttribute('aria-pressed') === 'true' || btn?.classList.contains('gb-active-filter'),
                hasGrid2: grid.classList.contains('grid-cols-2'),
                cards: grid.querySelectorAll(':scope > div').length,
              };
            })()""")
            pg.click(".pantry-cat-btn[data-cat='all']")

            pg.evaluate("openSwapModal(0, 'dinner')")
            pg.wait_for_timeout(150)
            pg.click(".swap-filter-btn[data-filter='pareve']")
            swap_ok = pg.evaluate("""(() => {
              const btn = document.querySelector('.swap-filter-btn[data-filter="pareve"]');
              return btn?.getAttribute('aria-pressed') === 'true' || btn?.classList.contains('gb-active-filter');
            })()""")
            pg.evaluate("closeSwapModal()")
            check("R2 filters: plan-type, explorer (no Budget Hero), pantry (grid-cols-2), and swap filters all work", lunch_ok and exp_ok["active"] and not exp_ok["budgetHero"] and exp_ok["cards"] > 0 and pantry_ok["active"] and pantry_ok["hasGrid2"] and pantry_ok["cards"] > 0 and swap_ok, {"lunch_ok": lunch_ok, "exp_ok": exp_ok, "pantry_ok": pantry_ok, "swap_ok": swap_ok})

            # R3: openRecipeModal == computeRecipeMacros across ALL 138 recipes + 14 recipe quantities + contracts
            r3_res = pg.evaluate("""() => {
              const mismatches = [];
              for (const r of RECIPES) {
                openRecipeModal(r.id);
                const modalCal = document.getElementById('recipeModalCalories').textContent.trim();
                const rm = computeRecipeMacros(r.id);
                const expected = (!rm || rm.covered === 0)
                  ? 'Not calculated'
                  : `${macroFmt(rm.kcal / 4)} kcal${rm.missing.length ? ' (partial)' : (rm.approx.length ? ' (approx.)' : '')}`;
                if (modalCal !== expected) mismatches.push({ id: r.id, modalCal, expected });
              }
              closeRecipeModal();

              const expectedQtys = [
                ['red_lentil_dahl', 'Fresh or Ground Ginger', 20],
                ['beef_goulash_potatoes', 'Sweet Paprika', 14],
                ['baked_chicken_drumsticks_honey', 'Pure Honey', 60],
                ['sea_bass_herb_crust', 'Extra Virgin Olive Oil', 40],
                ['lunch_lentil_pasta_salad', 'Extra Virgin Olive Oil', 40],
                ['lunch_egg_salad_pita', 'Mayonnaise', 80],
                ['bfast_warm_cinnamon_oatmeal', 'Ground Cinnamon', 8],
                ['bfast_labneh_zaatar_plate', "Za'atar Herb Blend", 15],
                ['bfast_overnight_oats_silan', 'Pure Date Syrup (Silan)', 40],
                ['bfast_soft_boiled_soldiers', 'Pure Butter', 40],
                ['bfast_herb_feta_omelet', 'Fresh Parsley', 30],
                ['bfast_salmon_scramble', 'Fresh Chives', 20],
                ['lunch_denis_cold_potato_salad', 'Fresh Dill', 30],
                ['lunch_roasted_cauliflower_tahini', 'Fresh Parsley', 30],
              ];
              const qtyBad = [];
              for (const [rid, ingName, q] of expectedQtys) {
                const rec = RECIPES.find(r => r.id === rid);
                const ing = rec && (rec.ingredients || []).find(i => i.name === ingName);
                if (!ing || ing.qty !== q) qtyBad.push({ rid, ingName, got: ing ? ing.qty : null, expected: q });
              }

              switchTab('Cart');
              const footnotes = document.getElementById('cartFootnotes');
              const basisNote = document.getElementById('cartBasisNote');
              const hasBasis = !!(footnotes && basisNote && footnotes.contains(basisNote) && basisNote.textContent.includes('Complete cart at every store.'));
              const servOpts = [...document.querySelectorAll('#servingsSelect option')].map(o => o.value);
              const dealsText = document.getElementById('storeDeals')?.innerText || '';
              const hasDealsDisclaimer = dealsText.includes('not automatically deducted');

              // Reversible About / Hide info toggle
              switchTab('Plan');
              const heroBtn = document.getElementById('btnDismissHero');
              const heroBody = document.getElementById('heroIntroBody');
              const lbl0 = heroBtn.textContent.trim();
              heroBtn.click();
              const lbl1 = heroBtn.textContent.trim();
              const vis1 = !heroBody.classList.contains('hidden');
              heroBtn.click();
              const lbl2 = heroBtn.textContent.trim();
              const vis2 = !heroBody.classList.contains('hidden');

              return {
                recipeCount: RECIPES.length,
                mismatches,
                qtyBad,
                hasBasis,
                servOpts,
                hasDealsDisclaimer,
                heroToggle: { lbl0, lbl1, vis1, lbl2, vis2 },
              };
            }""")
            check(
                "R3: openRecipeModal == computeRecipeMacros across all 138 recipes (0 mismatches) & 14 ingredient quantities preserved",
                r3_res["recipeCount"] >= 138 and not r3_res["mismatches"] and not r3_res["qtyBad"],
                {"count": r3_res["recipeCount"], "mismatches": r3_res["mismatches"][:5], "qtyBad": r3_res["qtyBad"]},
            )
            check(
                "R3 contracts: #cartBasisNote, #servingsSelect 1..6, #storeDeals 'not automatically deducted', reversible About/Hide info",
                r3_res["hasBasis"] and r3_res["servOpts"] == ["1", "2", "3", "4", "5", "6"]
                and r3_res["hasDealsDisclaimer"]
                and r3_res["heroToggle"]["lbl0"] == "About" and r3_res["heroToggle"]["lbl1"] == "Hide info" and r3_res["heroToggle"]["vis1"]
                and r3_res["heroToggle"]["lbl2"] == "About" and not r3_res["heroToggle"]["vis2"],
                r3_res,
            )

            # Inline - 1 + steppers on custom cart item and custom meal row
            pg.evaluate("switchTab('Cart')")
            pg.fill("#customItemName", "Test Stepper Item")
            pg.fill("#customItemQty", "1")
            pg.fill("#customItemPrice", "10")
            pg.evaluate("document.getElementById('addCustomItemForm').dispatchEvent(new Event('submit', {cancelable: true, bubbles: true}))")
            pg.wait_for_timeout(150)
            pg.click(".btn-custom-qty-step[data-delta='1']")
            cart_step_qty = pg.evaluate("state.customItems.find(c => c.name === 'Test Stepper Item')?.qty")
            pg.evaluate("state.customItems = state.customItems.filter(c => c.name !== 'Test Stepper Item'); saveState(); renderAll();")

            pg.evaluate("openCreateCustomMealModal()")
            pg.wait_for_timeout(150)
            pg.click("#quickIngredientsCatalogContainer button >> nth=0")
            pg.wait_for_timeout(100)
            meal_qty_before = pg.evaluate("state.tempCustomIngredients[0]?.qty")
            pg.click("#customMealIngredientsList .btn-custom-ing-step[data-delta='1']")
            meal_step_val = pg.evaluate("({qty: state.tempCustomIngredients[0]?.qty, txt: document.querySelector('#customMealIngredientsList .gb-stepper-val')?.textContent?.trim()})")
            pg.evaluate("closeCreateCustomMealModal()")
            q = meal_step_val["qty"]
            q_str = str(int(q)) if float(q).is_integer() else str(q)
            check("R3 steppers: inline - 1 + steppers work on custom cart item and custom meal row", cart_step_qty == 2 and q > meal_qty_before and meal_step_val["txt"] == q_str, (cart_step_qty, meal_qty_before, meal_step_val))

            check("Fresh desktop run: zero JS page errors", not errs, errs)
            pg.close()

            # ------------------------------------------------------------------
            # 3. Multi-viewport Chromium + WebKit layout & screenshot capture
            # ------------------------------------------------------------------
            viewports = [
                ("chromium", "desktop_1280", {"width": 1280, "height": 900}, ["Plan", "Cart", "Macros", "Pantry"]),
                ("chromium", "mobile_390", {"width": 390, "height": 844}, ["Plan", "Cart", "Macros", "Pantry"]),
                ("chromium", "mobile_360", {"width": 360, "height": 740}, ["Plan", "Cart"]),
                ("chromium", "mobile_320", {"width": 320, "height": 700}, ["Plan", "Cart"]),
                ("webkit", "desktop_1280", {"width": 1280, "height": 900}, ["Plan", "Cart"]),
                ("webkit", "mobile_390", {"width": 390, "height": 844}, ["Plan", "Cart"]),
            ]

            wb = p.webkit.launch()
            try:
                for engine, vp_tag, vw, tabs in viewports:
                    browser = b if engine == "chromium" else wb
                    pg = browser.new_page(viewport=vw)
                    v_errs = []
                    pg.on("pageerror", lambda e: v_errs.append(str(e)))
                    pg.goto(f"http://127.0.0.1:{srv.server_address[1]}/index.html")
                    pg.wait_for_function("state.livePricesLoaded && Object.keys(STORE_DIRECTORY.stores).length > 500", timeout=15000)

                    # Check no pill clipping on Plan / Explorer / Pantry & no overflow on each tab
                    clip_issues = []
                    overflow_tabs = []
                    for tab in tabs:
                        pg.evaluate(f"switchTab('{tab}')")
                        pg.wait_for_timeout(200)
                        res = pg.evaluate("""(() => {
                          const iw = window.innerWidth;
                          const horiz = document.documentElement.scrollWidth > iw + 1;
                          const clips = [];
                          const sels = ['#planMealTypeTabs .plan-type-btn', '#primaryNav .nav-tab', '#pantryCategoryTabs .pantry-cat-btn'];
                          for (const sel of sels) {
                            for (const el of document.querySelectorAll(sel)) {
                              const cs = getComputedStyle(el);
                              if (cs.display === 'none' || cs.visibility === 'hidden') continue;
                              const r = el.getBoundingClientRect();
                              if (r.width === 0 || r.height === 0) continue;
                              if (r.right > iw + 1 || r.left < -1) clips.push(sel + ' out-of-bounds ' + el.textContent.trim());
                              if (el.scrollWidth > el.clientWidth + 2) clips.push(sel + ' text-clipped ' + el.textContent.trim());
                            }
                          }
                          return { horiz, clips };
                        })()""")
                        if res["horiz"]:
                            overflow_tabs.append(tab)
                        if res["clips"]:
                            clip_issues.extend(res["clips"])
                        if SHOT_DIR:
                            pg.screenshot(path=str(SHOT_DIR / f"{engine}_{vp_tag}_{tab.lower()}.png"), full_page=False)

                    check(f"Layout {engine} {vp_tag}: zero horizontal overflow", not overflow_tabs, overflow_tabs)
                    check(f"Layout {engine} {vp_tag}: zero pill/tab clipping", not clip_issues, clip_issues[:6])
                    check(f"Layout {engine} {vp_tag}: zero JS page errors", not v_errs, v_errs[:3])
                    pg.close()
            finally:
                wb.close()
        finally:
            srv.shutdown()
            shutil.rmtree(tmp, ignore_errors=True)

        b.close()

    if SHOT_DIR:
        print(f"Screenshots persisted at: {SHOT_DIR}")
    print(f"\nUI POLISH REGRESSION FAILURES: {len(fails)}")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
