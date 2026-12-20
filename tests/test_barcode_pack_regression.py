"""Regression matrix for uncounted 1-unit placeholder vs exact-GTIN pack matching.
All fixtures are SYNTHETIC (clearly labeled) and never represent live prices."""
import json
import sys
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import fetch_prices as fp  # noqa: E402
import sync_stores as ss  # noqa: E402
from israeli_prices import FileRef, FileType, PriceItem  # noqa: E402

OSEM_SPAGHETTI_CODE = "7290000060880"
OTHER_CODE = "8008912010034"
EGGS_CODE = "7290000060408"
TUNA_4PK_CODE = "7290000280103"  # synthetic check — replace below with valid checksum


def ean13(first12):
    check = (-sum(int(x) * (1 if i % 2 == 0 else 3) for i, x in enumerate(first12))) % 10
    return first12 + str(check)


LETTUCE_CODE = ean13("729111222333")
BEANS_CODE = ean13("729222333444")
TUNA_CODE = ean13("729333444555")
RESTRICTED_CODE = ean13("219999888777")
INVALID_CHECKSUM_CODE = OSEM_SPAGHETTI_CODE[:-1] + str((int(OSEM_SPAGHETTI_CODE[-1]) + 1) % 10)

PUB_DEC15 = datetime(2026, 12, 15, 4, 10, 51, tzinfo=timezone.utc)
UPD_DEC15 = datetime(2026, 12, 15, 7, 51, 0)


def make_feed(chain, store_id, items, published_at=PUB_DEC15, name=None):
    return {
        "ref": FileRef(
            chain=chain,
            name=name or f"SYNTHETIC-PriceFull-{chain}-{store_id}-20261215.GZ",
            file_type=FileType.PRICE_FULL,
            url="https://invalid.test/synthetic.gz",
            store_id=store_id,
            published_at=published_at,
        ),
        "items": items,
        "sha256": "b" * 64,
        "retrieved_at": "2026-12-16T06:00:00+00:00",
    }


class BarcodePackRegression(unittest.TestCase):
    def setUp(self):
        self.sb065 = {
            "store_id": "065",
            "name": "גבעת שמואל סיטי",
            "kind": "physical",
            "address": "בן גוריון 11",
            "city": "גבעת שמואל",
        }
        self.sb002 = {
            "store_id": "002",
            "name": "סניף 002 סינתטי",
            "kind": "physical",
            "address": "SYNTHETIC",
            "city": "תל אביב",
        }
        self.spaghetti_pin = {
            "item_code": OSEM_SPAGHETTI_CODE,
            "pinned_name": "ספגטי אסם 500 גרם",
            "approved_by_user": False,
            "selected_by": "assistant",
        }
        self.maps = {
            "pins": {
                "Classic Spaghetti Pasta": {"osher-ad": self.spaghetti_pin},
            },
            "capacity_basis": {"ingredients": []},
        }
        self.old = {
            "ingredients": {
                "classic spaghetti pasta": {
                    "ingredient_name": "Classic Spaghetti Pasta",
                    "osher-ad": {
                        "item_code": OSEM_SPAGHETTI_CODE,
                        "gtin": ss.safe_gtin(OSEM_SPAGHETTI_CODE),
                        "nameHe": "ספגטי אסם 500 גרם",
                        "packPrice": 4.9,
                        "packQty": 500.0,
                        "packUnit": "g",
                        "isWeighted": False,
                    },
                }
            }
        }

    def run_store(self, chain, store, items, maps=None, old=None, quarantine=None, pub=PUB_DEC15):
        m = maps if maps is not None else self.maps
        o = old if old is not None else self.old
        q = quarantine if quarantine is not None else set()
        can = ss.canonical_products(o, m, q)
        return ss.prices_for_store(chain, store, make_feed(chain, store["store_id"], items, published_at=pub), m, can, q)

    # (a) Exact GTIN, generic 1 unit, 500 g title, validated 500 g source (Dec 15 065 repro fixture)
    def test_a_065_spaghetti_generic_1_unit_with_500g_title_survives(self):
        it = PriceItem(
            item_code=OSEM_SPAGHETTI_CODE,
            name="ספגטי אסם 500 גרם",
            price=Decimal("6.90"),
            unit_qty="יחידה",
            quantity=Decimal("1"),
            unit_of_measure="100 גרם",
            is_weighted=False,
            price_update_time=UPD_DEC15,
        )
        data, probs = self.run_store("super-bareket", self.sb065, [it])
        self.assertEqual(probs, [])
        e = data["ingredients"]["classic spaghetti pasta"]["super-bareket::065"]
        self.assertEqual(e["item_code"], OSEM_SPAGHETTI_CODE)
        self.assertEqual(e["packPrice"], 6.9)
        self.assertEqual(e["packQty"], 500.0)
        self.assertEqual(e["packUnit"], "g")
        self.assertEqual(e["matchMethod"], "exact-gtin")
        self.assertEqual(e["matchedFromChain"], "osher-ad")
        self.assertEqual(e["priceUpdateTime"], UPD_DEC15.isoformat())
        self.assertEqual(data["metadata"]["chains"]["super-bareket::065"]["store_id"], "065")
        self.assertTrue(data["metadata"]["chains"]["super-bareket::065"]["published_at"].startswith("2026-12-15"))

    # (a2) Exact GTIN, generic 1 unit, NO size in title -> adopts validated 500 g pack with provenance
    def test_a_065_spaghetti_generic_1_unit_without_title_size_adopts_source_pack(self):
        it = PriceItem(
            item_code=OSEM_SPAGHETTI_CODE,
            name="ספגטי אסם",
            price=Decimal("6.90"),
            unit_qty="יחידה",
            quantity=Decimal("1"),
            is_weighted=False,
            price_update_time=UPD_DEC15,
        )
        data, probs = self.run_store("super-bareket", self.sb065, [it])
        self.assertEqual(probs, [])
        e = data["ingredients"]["classic spaghetti pasta"]["super-bareket::065"]
        self.assertEqual(e["packPrice"], 6.9)
        self.assertEqual(e["packQty"], 500.0)
        self.assertEqual(e["packUnit"], "g")
        self.assertEqual(e["matchMethod"], "exact-gtin")
        self.assertIn("GTIN-identical", e["packBasis"])

    # (a3) National shard 002 also benefits from the exact same generator fix
    def test_a_national_shard_002_survives(self):
        it = PriceItem(
            item_code=OSEM_SPAGHETTI_CODE,
            name="ספגטי אסם 500 גרם",
            price=Decimal("7.40"),
            unit_qty="יח'",
            quantity=Decimal("1"),
            is_weighted=False,
        )
        data, probs = self.run_store("super-bareket", self.sb002, [it])
        self.assertEqual(probs, [])
        e = data["ingredients"]["classic spaghetti pasta"]["super-bareket::002"]
        self.assertEqual(e["packPrice"], 7.4)
        self.assertEqual(e["packQty"], 500.0)
        self.assertEqual(e["packUnit"], "g")
        self.assertEqual(data["metadata"]["chains"]["super-bareket::002"]["store_id"], "002")

    # (b) Conflicts MUST be rejected, even when derive_pack returns None
    def test_b_explicit_400g_title_with_generic_1_unit_rejected_against_500g(self):
        it = PriceItem(
            item_code=OSEM_SPAGHETTI_CODE,
            name="ספגטי אסם 400 גרם",
            price=Decimal("6.90"),
            unit_qty="יחידה",
            quantity=Decimal("1"),
            is_weighted=False,
        )
        data, _ = self.run_store("super-bareket", self.sb065, [it])
        self.assertFalse(data["ingredients"])

    def test_b_explicit_400g_structured_rejected_against_500g(self):
        it = PriceItem(
            item_code=OSEM_SPAGHETTI_CODE,
            name="ספגטי אסם",
            price=Decimal("6.90"),
            unit_qty="גרם",
            quantity=Decimal("400"),
            is_weighted=False,
        )
        data, _ = self.run_store("super-bareket", self.sb065, [it])
        self.assertFalse(data["ingredients"])

    def test_b_incompatible_units_ml_vs_g_rejected(self):
        it = PriceItem(
            item_code=OSEM_SPAGHETTI_CODE,
            name='ספגטי אסם 500 מ"ל',
            price=Decimal("6.90"),
            unit_qty="יחידה",
            quantity=Decimal("1"),
            is_weighted=False,
        )
        data, _ = self.run_store("super-bareket", self.sb065, [it])
        self.assertFalse(data["ingredients"])

    def test_b_conflicting_structured_and_title_sizes_rejected_even_when_derive_pack_is_none(self):
        it = PriceItem(
            item_code=OSEM_SPAGHETTI_CODE,
            name="ספגטי אסם 500 גרם",
            price=Decimal("6.90"),
            unit_qty="גרם",
            quantity=Decimal("400"),
            is_weighted=False,
        )
        self.assertIsNone(fp.derive_pack(it))
        data, _ = self.run_store("super-bareket", self.sb065, [it])
        self.assertFalse(data["ingredients"])

    # (c) Genuine 1-count products and 6/12-count multipacks
    def test_c_genuine_one_count_kept_and_rejects_weight_source(self):
        maps = {"pins": {"Lettuce": {"osher-ad": {"item_code": LETTUCE_CODE, "pinned_name": "חסה 1 יח'", "selected_by": "assistant"}}}}
        old = {"ingredients": {"lettuce": {"ingredient_name": "Lettuce", "osher-ad": {"item_code": LETTUCE_CODE, "gtin": ss.safe_gtin(LETTUCE_CODE), "nameHe": "חסה 1 יח'", "packPrice": 6.0, "packQty": 1.0, "packUnit": "units", "isWeighted": False}}}}
        ok_it = PriceItem(item_code=LETTUCE_CODE, name="חסה 1 יח'", price=Decimal("6.50"), unit_qty="יחידה", quantity=Decimal("1"), is_weighted=False)
        data, _ = self.run_store("super-bareket", self.sb065, [ok_it], maps=maps, old=old)
        e = data["ingredients"]["lettuce"]["super-bareket::065"]
        self.assertEqual((e["packQty"], e["packUnit"]), (1.0, "units"))
        # Against 500 g source, explicit "1 יח'" must NOT be treated as unknown placeholder
        bad_it = PriceItem(item_code=OSEM_SPAGHETTI_CODE, name="ספגטי אסם 1 יח'", price=Decimal("6.90"), unit_qty="יחידה", quantity=Decimal("1"), is_weighted=False)
        data2, _ = self.run_store("super-bareket", self.sb065, [bad_it])
        self.assertFalse(data2["ingredients"])

    def test_c_multipack_6_and_12_counts_keep_counts_and_reject_conflicts(self):
        maps = {"pins": {"Eggs": {"osher-ad": {"item_code": EGGS_CODE, "pinned_name": "ביצים 12 יח'", "selected_by": "assistant"}}}}
        old = {"ingredients": {"eggs": {"ingredient_name": "Eggs", "osher-ad": {"item_code": EGGS_CODE, "gtin": ss.safe_gtin(EGGS_CODE), "nameHe": "ביצים 12 יח'", "packPrice": 14.0, "packQty": 12.0, "packUnit": "units", "isWeighted": False}}}}
        it12 = PriceItem(item_code=EGGS_CODE, name="ביצים 12 יח'", price=Decimal("15.0"), unit_qty="יחידה", quantity=Decimal("1"), is_weighted=False)
        data, _ = self.run_store("super-bareket", self.sb065, [it12], maps=maps, old=old)
        self.assertEqual(data["ingredients"]["eggs"]["super-bareket::065"]["packQty"], 12.0)
        it6 = PriceItem(item_code=EGGS_CODE, name="ביצים", price=Decimal("8.0"), unit_qty="יחידות", quantity=Decimal("6"), is_weighted=False)
        data_bad, _ = self.run_store("super-bareket", self.sb065, [it6], maps=maps, old=old)
        self.assertFalse(data_bad["ingredients"])

    # (d) Weighted loose item and restricted 20-29 barcode never cross-match
    def test_d_weighted_and_restricted_codes_never_cross_match(self):
        w_it = PriceItem(item_code=OSEM_SPAGHETTI_CODE, name="ספגטי אסם 500 גרם", price=Decimal("20.0"), unit_of_measure='1 ק"ג', is_weighted=True)
        data, _ = self.run_store("super-bareket", self.sb065, [w_it])
        self.assertFalse(data["ingredients"])
        self.assertIsNone(ss.safe_gtin(RESTRICTED_CODE, False))
        # Per-kg math check (500 g of a 40 NIS/kg loose item = 20 NIS)
        loose = PriceItem(item_code=RESTRICTED_CODE, name="ירקות טריים", price=Decimal("40.0"), unit_of_measure='1 ק"ג', is_weighted=True)
        pk = fp.derive_pack(loose)
        self.assertEqual((pk["qty"], pk["unit"]), (1000.0, "g"))
        self.assertAlmostEqual((500.0 / pk["qty"]) * float(loose.price), 20.0, places=2)

    # (e) Gross vs drained canned food (single tin & multipack in units)
    def test_e_gross_compared_to_gross_then_drained_enforced(self):
        # Single bean tin: gross 380 g, drained 230 g
        maps = {
            "pins": {
                "Canned Chickpeas": {
                    "osher-ad": {
                        "item_code": BEANS_CODE,
                        "pinned_name": "גרגרי חומוס 380 גרם",
                        "selected_by": "assistant",
                        "drained": {"per_unit_g": 230, "units": 1, "gross_per_unit_g": 380, "status": "source-verified", "evidence": "SYNTHETIC label"},
                    }
                }
            },
            "capacity_basis": {"ingredients": ["Canned Chickpeas"]},
        }
        old = {
            "ingredients": {
                "canned chickpeas": {
                    "ingredient_name": "Canned Chickpeas",
                    "osher-ad": {
                        "item_code": BEANS_CODE,
                        "gtin": ss.safe_gtin(BEANS_CODE),
                        "nameHe": "גרגרי חומוס 380 גרם",
                        "packPrice": 5.0,
                        "packQty": 230.0,
                        "packUnit": "g",
                        "grossPackQty": 380.0,
                        "grossPackUnit": "g",
                        "isWeighted": False,
                    },
                }
            }
        }
        # Generic 1 unit + 380 g title matches gross 380 g, then keeps drained 230 g (because copied pin carries verified drained record on same code)
        it_ok = PriceItem(item_code=BEANS_CODE, name="גרגרי חומוס 380 גרם", price=Decimal("5.90"), unit_qty="יחידה", quantity=Decimal("1"), is_weighted=False)
        data, _ = self.run_store("super-bareket", self.sb065, [it_ok], maps=maps, old=old)
        e = data["ingredients"]["canned chickpeas"]["super-bareket::065"]
        self.assertEqual((e["packQty"], e["packUnit"], e["grossPackQty"]), (230.0, "g", 380.0))

        # Target row claiming 500 g gross must be rejected against 380 g gross
        it_bad = PriceItem(item_code=BEANS_CODE, name="גרגרי חומוס 500 גרם", price=Decimal("5.90"), unit_qty="יחידה", quantity=Decimal("1"), is_weighted=False)
        data_bad, _ = self.run_store("super-bareket", self.sb065, [it_bad], maps=maps, old=old)
        self.assertFalse(data_bad["ingredients"].get("canned chickpeas"))

        # Multipack of 4 tuna tins: gross 4 units, drained 448 g (must compare grossPackUnit 'units', not drained 'g'!)
        t_maps = {
            "pins": {
                "Canned Chunk Light Tuna": {
                    "shufersal": {
                        "item_code": TUNA_CODE,
                        "pinned_name": "טונה בשמן 4 יח'",
                        "selected_by": "assistant",
                        "drained": {"per_unit_g": 112, "units": 4, "gross_per_unit_g": 160, "status": "source-verified", "evidence": "SYNTHETIC label"},
                    }
                }
            },
            "capacity_basis": {"ingredients": ["Canned Chunk Light Tuna"]},
        }
        t_old = {
            "ingredients": {
                "canned chunk light tuna": {
                    "ingredient_name": "Canned Chunk Light Tuna",
                    "shufersal": {
                        "item_code": TUNA_CODE,
                        "gtin": ss.safe_gtin(TUNA_CODE),
                        "nameHe": "טונה בשמן 4 יח'",
                        "packPrice": 24.0,
                        "packQty": 448.0,
                        "packUnit": "g",
                        "grossPackQty": 4.0,
                        "grossPackUnit": "units",
                        "isWeighted": False,
                    },
                }
            }
        }
        it_tuna = PriceItem(item_code=TUNA_CODE, name="טונה בשמן 4 יח'", price=Decimal("22.90"), unit_qty="יחידה", quantity=Decimal("1"), is_weighted=False)
        t_data, _ = self.run_store("super-bareket", self.sb065, [it_tuna], maps=t_maps, old=t_old)
        te = t_data["ingredients"]["canned chunk light tuna"]["super-bareket::065"]
        self.assertEqual((te["packQty"], te["packUnit"], te["grossPackQty"], te["grossPackUnit"]), (448.0, "g", 4.0, "units"))

    # (f) Duplicate, invalid, unrelated, quarantine, non-positive, isolation, no pack_override carry
    def test_f_guards_and_no_override_carryover(self):
        it = PriceItem(item_code=OSEM_SPAGHETTI_CODE, name="ספגטי אסם 500 גרם", price=Decimal("6.90"), unit_qty="יחידה", quantity=Decimal("1"))
        # Duplicate GTIN
        d_dup, _ = self.run_store("super-bareket", self.sb065, [it, it])
        self.assertFalse(d_dup["ingredients"])
        # Invalid checksum
        d_chk, _ = self.run_store("super-bareket", self.sb065, [it.model_copy(update={"item_code": INVALID_CHECKSUM_CODE})])
        self.assertFalse(d_chk["ingredients"])
        # Unrelated name
        d_nm, _ = self.run_store("super-bareket", self.sb065, [it.model_copy(update={"name": "אבקת כביסה 500 גרם"})])
        self.assertFalse(d_nm["ingredients"])
        # Quarantined target
        d_q, _ = self.run_store("super-bareket", self.sb065, [it], quarantine={("classic spaghetti pasta", "super-bareket", OSEM_SPAGHETTI_CODE)})
        self.assertFalse(d_q["ingredients"])
        # Non-positive price
        d_p, _ = self.run_store("super-bareket", self.sb065, [it.model_copy(update={"price": Decimal("0")})])
        self.assertFalse(d_p["ingredients"])
        # Source pack_override is NOT carried over as target approval
        self.maps["pins"]["Classic Spaghetti Pasta"]["osher-ad"]["pack_override"] = {
            "qty": 500, "unit": "g", "status": "source-verified", "evidence": "source only"
        }
        d_ov, _ = self.run_store("super-bareket", self.sb065, [it])
        self.assertIsNone(d_ov["ingredients"]["classic spaghetti pasta"]["super-bareket::065"]["packOverride"])


if __name__ == "__main__":
    unittest.main()
