"""Unit + integration + UI tests for scripts/ois_fallback.py (SYNTHETIC fixtures only).
Verifies disabled-by-default behavior, pilot scope, identity collision checks, precedence,
pagination, token redaction, 429/timeout handling, Part 2 pack checks, and browser provenance labels."""
import http.server
import io
import json
import os
import shutil
import socketserver
import sys
import tempfile
import threading
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import fetch_prices as fp  # noqa: E402
import ois_fallback as ois  # noqa: E402
import sync_stores as ss  # noqa: E402
from israeli_prices import FileRef, FileType, PriceItem  # noqa: E402

OSEM_SPAGHETTI = "7290000060880"
EGGS_12 = "7290000060408"
FAKE_SECRET = "SUPER_SECRET_TEST_TOKEN_987654"


class FakeResp:
    def __init__(self, body: bytes):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class OISFallbackUnitTests(unittest.TestCase):
    def test_disabled_by_default(self):
        self.assertFalse(ois.is_enabled({}))
        self.assertFalse(ois.is_enabled({"OIS_FALLBACK_ENABLED": "0"}))
        self.assertTrue(ois.is_enabled({"OIS_FALLBACK_ENABLED": "1"}))

    def test_branch_identity_and_collisions(self):
        cands = [
            {"storeNumber": "007", "subChainCode": "001", "storeName": "Carrefour City"},
            {"storeNumber": "007", "subChainCode": "002", "storeName": "Carrefour Hyper"},
        ]
        with self.assertRaisesRegex(ois.OISError, "ambiguous"):
            ois.verify_branch_identity("carrefour", "007", None, cands)
        m = ois.verify_branch_identity("carrefour", "7", "001", cands)
        self.assertEqual(m["storeName"], "Carrefour City")
        for blocked in ("het-cohen", "mahsanei-hashuk", "victory", "city-market", "shufersal"):
            with self.assertRaisesRegex(ois.OISError, "not approved"):
                ois.verify_branch_identity(blocked, "001", None, cands)
        with self.assertRaisesRegex(ois.OISError, "no upstream branch"):
            ois.verify_branch_identity("hatzi-hinam", "999", None, cands)

    def test_precedence_rules(self):
        t_old = "2026-12-18T03:00:00+02:00"
        t_new = "2026-12-19T03:00:00+02:00"
        direct_new = {"published_at": t_new, "item_count": 5000}
        direct_old = {"published_at": t_old, "item_count": 5000}
        self.assertFalse(ois.should_use_fallback(direct_new, t_new)[0])  # equal -> direct wins
        self.assertFalse(ois.should_use_fallback(direct_new, t_old)[0])  # newer direct wins
        self.assertTrue(ois.should_use_fallback(direct_old, t_new)[0])   # newer fallback wins
        self.assertTrue(ois.should_use_fallback(None, t_new)[0])         # failed direct recovers
        self.assertTrue(ois.should_use_fallback({"published_at": t_new, "item_count": 0}, t_new)[0])
        self.assertFalse(ois.should_use_fallback(direct_old, None)[0])   # missing fb timestamp rejected
        self.assertFalse(ois.should_use_fallback(direct_old, "2026-12-19T03:00:00")[0])  # naive ts rejected

    def test_missing_token_and_secret_redaction(self):
        c = ois.BoundedOISClient(token="")
        with self.assertRaises(ois.MissingTokenError):
            c.get_json("/chains/")

        def leaky_opener(req, timeout=None):
            # Confirm token is NOT in URL, only Authorization header
            self.assertNotIn(FAKE_SECRET, req.full_url)
            self.assertEqual(req.get_header("Authorization"), f"Bearer {FAKE_SECRET}")
            raise urllib.error.URLError(f"boom Bearer {FAKE_SECRET} leaked")

        c2 = ois.BoundedOISClient(token=FAKE_SECRET, opener=leaky_opener, max_retries=0)
        with self.assertRaises(ois.OISError) as ctx:
            c2.get_json("/chains/")
        self.assertNotIn(FAKE_SECRET, str(ctx.exception))
        self.assertIn("[REDACTED]", str(ctx.exception))

    def test_rate_limit_timeout_and_pagination(self):
        sleeps = []

        def opener_429(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many", {"Retry-After": "1"}, io.BytesIO(b""))

        c429 = ois.BoundedOISClient(token="tok", opener=opener_429, max_retries=2, sleeper=sleeps.append)
        with self.assertRaises(ois.RateLimitError):
            c429.get_json("/products/search", {"query": "rice"})
        self.assertEqual(len(sleeps), 2)
        self.assertEqual(c429.requests_used, 3)

        # Pagination test
        calls = []

        def opener_page(req, timeout=None):
            calls.append(req.full_url)
            if "offset=0" in req.full_url:
                return FakeResp(json.dumps({"items": [{"id": 1}], "has_more": True, "next_offset": 1}).encode())
            return FakeResp(json.dumps({"items": [{"id": 2}], "has_more": False, "next_offset": None}).encode())

        cp = ois.BoundedOISClient(token="tok", opener=opener_page)
        rows = ois.fetch_paginated_products(cp, "pasta", "007", "chain-x", limit=1, max_pages=5)
        self.assertEqual([r["id"] for r in rows], [1, 2])
        self.assertEqual(len(calls), 2)

        # Request budget cap
        cb = ois.BoundedOISClient(token="tok", opener=opener_page, max_requests=1)
        cb.get_json("/ping")
        with self.assertRaisesRegex(ois.OISError, "budget exceeded"):
            cb.get_json("/ping")

    def test_malformed_empty_partial_and_mismatched_store_rejected(self):
        good = {"store_id": "007", "source_published_at": "2026-12-19T03:00:00+02:00", "items": [{"item_code": OSEM_SPAGHETTI, "name": "ספגטי אסם 500 גרם", "price": 6.9}]}
        with self.assertRaises(ois.OISError):
            ois.normalize_ois_payload(dict(good, items=[]), "carrefour", "007")
        with self.assertRaises(ois.OISError):
            ois.normalize_ois_payload(dict(good, store_id="009"), "carrefour", "007")
        with self.assertRaises(ois.OISError):
            ois.normalize_ois_payload(dict(good, source_published_at="not-a-date"), "carrefour", "007")
        with self.assertRaises(ois.OISError):
            ois.normalize_ois_payload(dict(good, items=[{"item_code": OSEM_SPAGHETTI, "name": "bad", "price": "NaN"}]), "carrefour", "007")

    def test_normalization_passes_part2_pack_and_weighted_and_promo_rules(self):
        payload = {
            "store_id": "007",
            "source_published_at": "2026-12-19T03:00:00+02:00",
            "source_file": "SYNTHETIC-OIS-carrefour-007.json",
            "items": [
                # Generic 1-unit with 500g title -> Part 2 fix lets exact GTIN survive!
                {"item_code": OSEM_SPAGHETTI, "name": "ספגטי אסם 500 גרם", "price": "6.90", "quantity": "1", "unit_qty": "יחידה", "is_weighted": False},
                # Conflicting 400g title -> rejected!
                {"item_code": EGGS_12, "name": "ספגטי 400 גרם", "price": "5.90", "quantity": "1", "unit_qty": "יחידה", "is_weighted": False},
                # Weighted loose item -> must NOT cross-match
                {"item_code": "7291111111118", "name": "ספגטי אסם 500 גרם", "price": "20.0", "unit_of_measure": '1 ק"ג', "is_weighted": True},
            ],
        }
        feed = ois.normalize_ois_payload(payload, "carrefour", "007")
        self.assertEqual(feed["promotions"]["status"], "unavailable")
        maps = {
            "pins": {
                "Classic Spaghetti Pasta": {"osher-ad": {"item_code": OSEM_SPAGHETTI, "pinned_name": "ספגטי אסם 500 גרם", "selected_by": "assistant"}},
                "Eggs": {"osher-ad": {"item_code": EGGS_12, "pinned_name": "ביצים 12 יח'", "selected_by": "assistant"}},
            },
            "capacity_basis": {"ingredients": []},
        }
        old = {
            "ingredients": {
                "classic spaghetti pasta": {"ingredient_name": "Classic Spaghetti Pasta", "osher-ad": {"item_code": OSEM_SPAGHETTI, "gtin": ss.safe_gtin(OSEM_SPAGHETTI), "nameHe": "ספגטי אסם 500 גרם", "packPrice": 4.9, "packQty": 500.0, "packUnit": "g", "isWeighted": False}},
                "eggs": {"ingredient_name": "Eggs", "osher-ad": {"item_code": EGGS_12, "gtin": ss.safe_gtin(EGGS_12), "nameHe": "ביצים 12 יח'", "packPrice": 14.0, "packQty": 12.0, "packUnit": "units", "isWeighted": False}},
            }
        }
        store = {"store_id": "007", "name": "קרפור פיילוט סינתטי", "kind": "physical", "address": "SYNTHETIC", "city": "פתח תקווה"}
        can = ss.canonical_products(old, maps, set())
        data, _ = ss.prices_for_store("carrefour", store, feed, maps, can, set())
        ois.annotate_fallback_data(data, "carrefour::007", feed["promotions"])
        e = data["ingredients"]["classic spaghetti pasta"]["carrefour::007"]
        self.assertEqual((e["packPrice"], e["packQty"], e["packUnit"], e["priceOrigin"]), (6.9, 500.0, "g", ois.SOURCE_ORIGIN))
        self.assertNotIn("eggs", data["ingredients"])
        self.assertEqual(data["promotions"]["carrefour::007"]["status"], "unavailable")

    def test_worker_off_vs_on_isolation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "data").mkdir()
            (root / "stores.json").write_text(json.dumps({
                "stores": {
                    "carrefour::007": {"key": "carrefour::007", "chain": "carrefour", "store_id": "007", "name": "Carrefour Pilot", "kind": "physical", "address": "SYNTH", "city": "פתח תקווה"},
                }
            }))
            (root / "prices.json").write_text(json.dumps({"metadata": {"version": "3", "chains": {}}, "ingredients": {}}))
            (root / "data/matching_reference.json").write_text(json.dumps({
                "ingredients": {
                    "classic spaghetti pasta": {"ingredient_name": "Classic Spaghetti Pasta", "osher-ad": {"item_code": OSEM_SPAGHETTI, "gtin": ss.safe_gtin(OSEM_SPAGHETTI), "nameHe": "ספגטי אסם 500 גרם", "packPrice": 4.9, "packQty": 500.0, "packUnit": "g", "isWeighted": False}},
                }
            }))
            (root / "mappings.json").write_text(json.dumps({"schema": "grocery-blueprint-mappings/1", "pins": {"Classic Spaghetti Pasta": {"osher-ad": {"item_code": OSEM_SPAGHETTI, "pinned_name": "ספגטי אסם 500 גרם", "selected_by": "assistant"}}}}))
            (root / "quarantine.json").write_text(json.dumps({"items": []}))
            fx = root / "fx"; fx.mkdir()
            (fx / "carrefour--007.json").write_text(json.dumps({
                "store_id": "007",
                "source_published_at": "2026-12-19T03:00:00+02:00",
                "source_file": "SYNTHETIC-OIS-carrefour-007.json",
                "items": [{"item_code": OSEM_SPAGHETTI, "name": "ספגטי אסם 500 גרם", "price": 6.9, "quantity": 1, "unit_qty": "יחידה"}],
            }))
            out_path = root / "out.json"
            # Adapter OFF -> direct failure propagates
            with patch.object(ss, "ROOT", root), patch.object(fp, "fetch_chain", side_effect=fp.FeedError("geo-blocked")), patch.dict(os.environ, {"OIS_FALLBACK_ENABLED": "0"}):
                with self.assertRaises(fp.FeedError):
                    ss.worker("carrefour", "007", str(out_path), promos=False, ois_fixtures_dir=fx)
            # Adapter ON -> recovers via fixture with explicit provenance & zero secret leakage
            with patch.object(ss, "ROOT", root), patch.object(fp, "fetch_chain", side_effect=fp.FeedError("geo-blocked")), patch.dict(os.environ, {"OIS_FALLBACK_ENABLED": "1", "OIS_API_TOKEN": FAKE_SECRET}):
                ss.worker("carrefour", "007", str(out_path), promos=False, ois_fixtures_dir=fx)
            txt = out_path.read_text(encoding="utf-8")
            self.assertNotIn(FAKE_SECRET, txt)
            res = json.loads(txt)
            self.assertEqual(res["metadata"]["chains"]["carrefour::007"]["priceOrigin"], ois.SOURCE_ORIGIN)
            self.assertEqual(res["ingredients"]["classic spaghetti pasta"]["carrefour::007"]["packPrice"], 6.9)
            self.assertEqual(res["promotions"]["carrefour::007"]["status"], "unavailable")

    def test_ui_displays_ois_origin_and_stale_age(self):
        from playwright.sync_api import sync_playwright

        now = datetime.now(timezone.utc)
        tmp = Path(tempfile.mkdtemp(prefix="gb_ois_ui_"))
        try:
            shutil.copy(ROOT / "index.html", tmp / "index.html")
            stores = json.loads((ROOT / "stores.json").read_text(encoding="utf-8"))
            stores["stores"]["carrefour::007"] = {
                "key": "carrefour::007", "chain": "carrefour", "chain_name": "Carrefour Israel", "chain_name_he": "קרפור",
                "store_id": "007", "name": "פיילוט סינתטי 007", "address": "SYNTHETIC", "city": "פתח תקווה", "kind": "physical",
            }
            stores["default_compare_stores"] = ["shufersal::413", "carrefour::007"]
            (tmp / "stores.json").write_text(json.dumps(stores, ensure_ascii=False), encoding="utf-8")

            prices = {
                "metadata": {
                    "version": "3",
                    "chains": {
                        "shufersal::413": {"chain": "shufersal", "store_id": "413", "store_name": "שופרסל ONLINE", "kind": "online", "source_file": "SYNTH", "published_at": (now - timedelta(hours=2)).isoformat(), "item_count": 2000, "priced_count": 1},
                        "carrefour::007": {"chain": "carrefour", "store_id": "007", "store_name": "פיילוט סינתטי 007", "kind": "physical", "source_file": "SYNTH-OIS", "published_at": (now - timedelta(hours=2)).isoformat(), "item_count": 2000, "priced_count": 1, "priceOrigin": "openisraelisupermarkets"},
                    },
                },
                "ingredients": {
                    "classic spaghetti pasta": {
                        "ingredient_name": "Classic Spaghetti Pasta",
                        "shufersal::413": {"item_code": OSEM_SPAGHETTI, "gtin": "0" + OSEM_SPAGHETTI, "nameHe": "ספגטי 500", "packPrice": 8.9, "packQty": 500, "packUnit": "g", "isWeighted": False, "selectionSource": "assistant", "metadataSource": "SYNTH"},
                        "carrefour::007": {"item_code": OSEM_SPAGHETTI, "gtin": "0" + OSEM_SPAGHETTI, "nameHe": "ספגטי 500", "packPrice": 6.9, "packQty": 500, "packUnit": "g", "isWeighted": False, "selectionSource": "assistant", "priceOrigin": "openisraelisupermarkets", "metadataSource": "SYNTH-OIS"},
                    }
                },
                "conversions": {}, "promotions": {}, "sync_status": {},
            }
            (tmp / "prices.json").write_text(json.dumps(prices, ensure_ascii=False), encoding="utf-8")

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
                    for width in (1280, 390):
                        pg = b.new_page(viewport={"width": width, "height": 844})
                        pg.goto(f"http://127.0.0.1:{srv.server_address[1]}/index.html", wait_until="domcontentloaded")
                        pg.wait_for_function("state.livePricesLoaded", timeout=10000)
                        pg.evaluate("""() => {
                          RECIPES.push({id: '__spag', title: 'Spaghetti', titleHe: 'ספגטי', kosherType: 'pareve', tags: [], ingredients: [{name: 'Classic Spaghetti Pasta', qty: 500, unit: 'g', aisle: 'pantry', storePrice: 9, isPantry: false}]});
                          state.activeSchedule = [{day: 'Sunday', recipeId: '__spag', servings: 4}];
                          state.lunchSchedule = []; state.bfastSchedule = []; state.pantryState.pasta = false;
                          state.currentStore = 'carrefour::007';
                          renderAll(); switchTab('Cart');
                        }""")
                        grid_txt = pg.locator("#supermarketPriceGrid").inner_text()
                        aisle_txt = pg.locator("#groceryAislesContainer").inner_text()
                        self.assertIn("Same branch via OpenIsraeliSupermarkets", grid_txt)
                        self.assertIn("via OpenIsraeliSupermarkets", aisle_txt)
                        self.assertIn("₪6.90", aisle_txt)
                        # Make it stale (>48h) -> must switch away from fresh badge to stale badge
                        pg.evaluate("""() => {
                          state.livePrices.metadata.chains['carrefour::007'].published_at = new Date(Date.now() - 60*3600000).toISOString();
                          renderAll();
                        }""")
                        stale_txt = pg.locator("#supermarketPriceGrid").inner_text()
                        self.assertIn("Stale OpenIsraeliSupermarkets snapshot", stale_txt)
                        pg.close()
                    b.close()
            finally:
                srv.shutdown()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
