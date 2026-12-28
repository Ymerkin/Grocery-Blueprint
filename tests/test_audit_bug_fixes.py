"""Regression tests for the 8 audit bugs fixed after the Dec 19, 2026 review."""
import http.server
import json
import shutil
import socketserver
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import expand_mappings as em  # noqa: E402
import fetch_prices as fp  # noqa: E402
import sync_stores as ss  # noqa: E402
from israeli_prices import FileRef, FileType, PriceItem  # noqa: E402


class AuditBugFixes(unittest.TestCase):
    def test_quarantine_blocks_wrong_corn_sugar_and_frozen_strawberries(self):
        q = fp.load_quarantine(str(ROOT / "quarantine.json"))
        expected = [
            ("sweet corn kernel can", "shufersal", "7290010153534"),
            ("sweet corn kernel can", "fresh-market", "7290010153534"),
            ("sweet corn kernel can", "shefa-birkat-hashem", "7290010153534"),
            ("sweet corn kernel can", "rami-levy", "7290112490032"),
            ("sweet corn kernel can", "super-yuda", "7290112490032"),
            ("sweet corn kernel can", "shuk-hayir", "7290112490032"),
            ("sweet corn kernel can", "tiv-taam", "7290002348160"),
            ("sweet corn kernel can", "super-bareket", "7290002348160"),
            ("sweet corn kernel can", "osher-ad", "7290009004281"),
            ("sweet corn kernel can", "yochananof", "7290017593012"),
            ("white / brown sugar", "rami-levy", "7290000139173"),
            ("fresh strawberries", "yochananof", "7290020187062"),
            ("fresh strawberries", "tiv-taam", "7290020187062"),
        ]
        for tup in expected:
            self.assertIn(tup, q, f"missing quarantine entry: {tup}")

        # End-to-end seed check: quarantined Yochananof frozen strawberries must NOT seed Tiv Taam
        maps = {"pins": {"Fresh Strawberries": {"yochananof": {"item_code": "7290020187062", "pinned_name": "תות שדה 500 גרם", "selected_by": "assistant"}}}}
        old = {"ingredients": {"fresh strawberries": {"ingredient_name": "Fresh Strawberries", "yochananof": {"item_code": "7290020187062", "gtin": ss.safe_gtin("7290020187062"), "nameHe": "תות שדה 500 גרם", "packPrice": 13.9, "packQty": 500.0, "packUnit": "g", "isWeighted": False}}}}
        can = ss.canonical_products(old, maps, q)
        self.assertFalse(can.get("Fresh Strawberries"))

    def test_expand_mappings_excludes_wrong_corn_and_sugar_items(self):
        corn_spec = em.LINES["sweet corn kernel can"]
        bad_corn = [
            {"code": "7290010153534", "name": "קמח תירס 400 גרם מיה", "price": 5.9, "uom": "100 גרם", "weighted": False},
            {"code": "7290112490032", "name": "נמס בכוס תירס בד\"ץ", "price": 5.7, "uom": "100 גרם", "weighted": False},
            {"code": "7290002348160", "name": "תירס גמדי שלם", "price": 7.5, "uom": "100 גרם", "weighted": False},
            {"code": "7290017593012", "name": "תירס", "price": 9.9, "uom": '1 ק"ג', "weighted": True},
        ]
        good_corn = {"code": "7290000000017", "name": "גרגרי תירס מתוק 340 גרם", "price": 6.5, "uom": "100 גרם", "weighted": False}
        matched_corn = em.match_line(corn_spec, bad_corn + [good_corn])
        self.assertEqual([m["code"] for m in matched_corn], ["7290000000017"])

        sugar_spec = em.LINES["white / brown sugar"]
        bad_sugar = [{"code": "7290000139173", "name": "שלווה מופחת סוכר 200 גר", "price": 9.7, "uom": "100 גרם", "weighted": False}]
        good_sugar = {"code": "7290000211503", "name": "סוכר לבן 1 ק\"ג", "price": 4.9, "uom": "1 ק\"ג", "weighted": False}
        matched_sugar = em.match_line(sugar_spec, bad_sugar + [good_sugar])
        self.assertEqual([m["code"] for m in matched_sugar], ["7290000211503"])

    def test_ui_exports_card_counts_fresh_shards_tags_and_catalog_macros(self):
        from playwright.sync_api import sync_playwright

        now = datetime.now(timezone.utc)
        tmp = Path(tempfile.mkdtemp(prefix="gb_bugfixes_"))
        try:
            shutil.copy(ROOT / "index.html", tmp / "index.html")
            shutil.copy(ROOT / "stores.json", tmp / "stores.json")
            prices = json.loads((ROOT / "prices.json").read_text(encoding="utf-8"))
            for cm in prices["metadata"]["chains"].values():
                cm["published_at"] = (now - timedelta(hours=2)).isoformat()
            (tmp / "prices.json").write_text(json.dumps(prices, ensure_ascii=False), encoding="utf-8")
            sdir = tmp / "shards"; sdir.mkdir()
            (sdir / "index.json").write_text(json.dumps({
                "version": "1",
                "stores": {
                    "fresh::100": {"status": "ok", "published_at": (now - timedelta(hours=2)).isoformat(), "path": "shards/f.json"},
                    "stale::101": {"status": "ok", "published_at": (now - timedelta(hours=60)).isoformat(), "path": "shards/s.json"},
                    "future::102": {"status": "ok", "published_at": (now + timedelta(hours=3)).isoformat(), "path": "shards/u.json"},
                },
            }), encoding="utf-8")

            class H(http.server.SimpleHTTPRequestHandler):
                def __init__(self, *a, **k):
                    super().__init__(*a, directory=str(tmp), **k)

                def log_message(self, *a):
                    pass

            srv = socketserver.TCPServer(("127.0.0.1", 0), H)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                with sync_playwright() as p:
                    b = p.chromium.launch(args=["--no-sandbox"])
                    pg = b.new_page(viewport={"width": 1280, "height": 900})
                    errors = []
                    pg.on("pageerror", lambda e: errors.append(str(e)))
                    pg.goto(f"http://127.0.0.1:{srv.server_address[1]}/index.html", wait_until="domcontentloaded")
                    pg.wait_for_function("state.livePricesLoaded && Object.keys(STORE_DIRECTORY.stores).length > 500", timeout=15000)

                    tz_il = timezone(timedelta(hours=2))
                    shuf_dt = (now - timedelta(hours=2)).astimezone(tz_il)
                    rami_dt = (now - timedelta(hours=26)).astimezone(tz_il)
                    shuf_iso = shuf_dt.isoformat(timespec="seconds")
                    rami_iso = rami_dt.isoformat(timespec="seconds")
                    shuf_date = shuf_dt.strftime("%Y-%m-%d")
                    rami_date = rami_dt.strftime("%Y-%m-%d")

                    res = pg.evaluate("""([shufIso, ramiIso]) => {
                      state.currentStore = 'shufersal';
                      state.customItems = [
                        {id: 'bf_u', name: 'Birthday cake', price: 45.5, aisle: 'bakery', qty: 1},
                        {id: 'bf_np', name: 'Paper towels', price: null, aisle: 'pantry', qty: 1},
                        {id: 'bf_z0', name: 'Free bags', price: 0, aisle: 'pantry', qty: 1},
                      ];
                      state.whatsappExcludedKeys = [];
                      // Also push a custom recipe missing tags to verify renderMealPlan does not crash
                      RECIPES.push({id: '__notags', title: 'No Tags Dish', titleHe: 'מנה', kosherType: 'pareve', mealType: 'dinner', prepTime: '10 min', costBase: 10, ingredients: []});
                      state.activeSchedule[0] = {day: 'Sunday', dayHe: 'יום ראשון', recipeId: '__notags', servings: 4};
                      renderAll();
                      const t = calculateCartTotals('shufersal');

                      // WhatsApp detailed + checklist
                      openWhatsAppModal();
                      document.getElementById('whatsappFormatSelect').value = 'detailed';
                      updateWhatsAppPreview();
                      const waTxt = document.getElementById('whatsappPreviewText').value;
                      const waChkRows = [...document.querySelectorAll('#whatsappItemsChecklist label')].map(el => el.innerText.replace(/\\s+/g, ' ').trim());
                      closeWhatsAppModal();

                      // Copy Text header
                      let copied = '';
                      const origClip = navigator.clipboard;
                      Object.defineProperty(navigator, 'clipboard', {configurable: true, value: {writeText: x => { copied = x; return Promise.resolve(); }}});
                      copyCartToClipboard();
                      Object.defineProperty(navigator, 'clipboard', {configurable: true, value: origClip});
                      const copyHeader = copied.split('\\n')[1] || '';

                      // Card breakdown
                      const card = document.querySelector('[data-testid="card-breakdown"]')?.textContent || '';

                      // Branch directory fresh count (1 fresh, 1 stale, 1 future)
                      renderBranchResults();
                      const dirStatus = document.getElementById('branchDirectoryStatus')?.textContent || '';

                      // Catalog item macro recognition
                      const catHasMacros = recognizedIngredientsIndex().get('fresh chicken breast (חזה עוף טרי)')?.hasMacros;

                      // UI polish 1: per-store feed date on aisle rows (different dates per branch)
                      state.livePrices.metadata.chains['shufersal::413'].published_at = shufIso;
                      state.livePrices.metadata.chains['rami-levy::039'].published_at = ramiIso;
                      state.currentStore = 'shufersal';
                      renderGroceryAisles();
                      const aisleHtmlShuf = document.getElementById('groceryAislesContainer').innerText;

                      // Unique live names vs all_unique_ingredients.json
                      const liveSet = new Set();
                      RECIPES.forEach(r => (r.ingredients || []).forEach(i => liveSet.add(i.name.toLowerCase().trim())));
                      Object.values(SHABBAT_BUILDER).forEach(cfg => (cfg.categories || []).forEach(c => (c.options || []).forEach(o => (o.ingredients || []).forEach(i => liveSet.add(i.name.toLowerCase().trim())))));
                      ISRAELI_INGREDIENTS_CATALOG.forEach(c => liveSet.add(c.name.toLowerCase().trim()));

                      return {
                        t, waTxt, waChkRows, copyHeader, card, dirStatus, catHasMacros, aisleHtmlShuf,
                        liveNames: [...liveSet].sort(),
                      };
                    }""", [shuf_iso, rami_iso])
                    self.assertEqual(errors, [])
                    # Bug 3: no-price shows "no price", free 0 shows ₪0.00
                    np_wa_line = next(l for l in res["waTxt"].splitlines() if "Paper towels" in l)
                    z0_wa_line = next(l for l in res["waTxt"].splitlines() if "Free bags" in l)
                    self.assertIn("no price (not in total)", np_wa_line)
                    self.assertNotIn("₪0.00", np_wa_line)
                    self.assertIn("₪0.00", z0_wa_line)
                    np_chk_line = next(l for l in res["waChkRows"] if "Paper towels" in l)
                    self.assertIn("no price", np_chk_line)
                    self.assertNotIn("₪0.00", np_chk_line)
                    # Bug 4: Copy Text header includes userEnteredTotal
                    self.assertIn("your own prices ₪45.50", res["copyHeader"])
                    # Bug 5: Card breakdown includes noPriceCount
                    self.assertIn("1 without a price (not counted)", res["card"])
                    # Bug 6: Only 1 of 3 ok shards is fresh (<48h, not >1h future)
                    self.assertIn("national branches (1 live)", res["dirStatus"])
                    # Bug 8: Catalog item detects macro coverage after stripping Hebrew parens
                    self.assertTrue(res["catHasMacros"])
                    # UI polish 1: Aisle row uses that store's own published_at date (not joined across chains)
                    self.assertIn(shuf_date, res["aisleHtmlShuf"])
                    self.assertNotIn(rami_date, res["aisleHtmlShuf"])
                    checked = {s.lower().strip() for s in json.loads((ROOT / "all_unique_ingredients.json").read_text(encoding="utf-8"))}
                    missing = [n for n in res["liveNames"] if n not in checked]
                    self.assertEqual(missing, [], f"missing from all_unique_ingredients.json: {missing}")
                    b.close()
            finally:
                srv.shutdown()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
