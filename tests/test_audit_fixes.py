"""End-to-end Playwright regression tests for audit security and logic fixes in index.html.
Run: python3 tests/test_audit_fixes.py [path-to-chrome]"""
import http.server, json, os, shutil, socketserver, sys, tempfile, threading
from datetime import datetime, timedelta, timezone
from playwright.sync_api import sync_playwright

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CHROME = sys.argv[1] if len(sys.argv) > 1 else shutil.which("google-chrome") or shutil.which("chromium")

fails = []
def check(label, cond, info=""):
    print(("PASS " if cond else "FAIL ") + label + ("" if cond else " -> %s" % (info,)))
    if not cond:
        fails.append(label)

# Serve index.html + stores.json + fresh-dated copy of prices.json so tests are date-independent.
d = json.load(open(os.path.join(ROOT, "prices.json"), encoding="utf-8"))
for c in d["metadata"]["chains"].values():
    c["published_at"] = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
tmp = tempfile.mkdtemp(prefix="gb-audit-test-")
shutil.copy(os.path.join(ROOT, "index.html"), tmp)
shutil.copy(os.path.join(ROOT, "stores.json"), tmp)
with open(os.path.join(tmp, "prices.json"), "w", encoding="utf-8") as f:
    json.dump(d, f)

class H(http.server.SimpleHTTPRequestHandler):
    def __init__(s, *a, **k): super().__init__(*a, directory=tmp, **k)
    def log_message(s, *a): pass

srv = socketserver.TCPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
URL = "http://127.0.0.1:%d/index.html" % srv.server_address[1]

try:
    with sync_playwright() as p:
        b = p.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
        pg = b.new_page(viewport={"width": 1280, "height": 900})
        errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto(URL)
        pg.wait_for_function("state.livePricesLoaded && Object.keys(STORE_DIRECTORY.stores).length > 500")

        # 1. Security headers & external anchor attributes
        sec = pg.evaluate("""() => {
            const meta = document.querySelector('meta[name="referrer"]');
            const badLinks = [...document.querySelectorAll('a[target="_blank"]')].filter(a => {
                const rel = (a.getAttribute('rel') || '').toLowerCase().split(/\\s+/);
                return !rel.includes('noopener') || !rel.includes('noreferrer');
            }).map(a => a.outerHTML.slice(0, 80));
            return { referrer: meta ? meta.getAttribute('content') : null, badLinks };
        }""")
        check("referrer meta is no-referrer and all target=_blank links have rel=noopener noreferrer",
              sec["referrer"] == "no-referrer" and not sec["badLinks"], sec)

        # 2. Recipe Explorer opens, filters, and searches without crashing
        rx = pg.evaluate("""() => {
            const btn = document.querySelector('.plan-type-btn[data-type="explorer"]');
            btn.click();
            const visible = !document.getElementById('recipeExplorerView').classList.contains('hidden');
            const countAll = document.querySelectorAll('#explorerCardsContainer > div').length;
            const search = document.getElementById('recipeExplorerSearch');
            search.value = 'chicken';
            search.dispatchEvent(new Event('input', { bubbles: true }));
            const countFiltered = document.querySelectorAll('#explorerCardsContainer > div').length;
            search.value = '';
            search.dispatchEvent(new Event('input', { bubbles: true }));
            document.querySelector('.plan-type-btn[data-type="dinner"]').click();
            return { visible, countAll, countFiltered };
        }""")
        check("Recipe Explorer renders and filters cleanly without errors",
              rx["visible"] and rx["countAll"] >= 20 and 0 < rx["countFiltered"] < rx["countAll"], rx)

        # 3. localStorage allowlist prevents bloat and prototype pollution
        ls = pg.evaluate("""() => {
            saveState();
            const raw = localStorage.getItem('grocery_blueprint_state_v1') || '';
            const parsed = JSON.parse(raw);
            const forbidden = ['livePrices', 'chainFresh', 'chainPriced', 'storeDirectory'].filter(k => k in parsed);
            // Inject an unknown/polluting key into localStorage and verify loadSavedState ignores it
            localStorage.setItem('grocery_blueprint_state_v1', JSON.stringify({
                ...parsed,
                livePrices: { poisoned: true },
                __evilKey: 'pwned',
                servings: 6,
                city: 'north',
                kosherCert: 'mehadrin',
                meatRatio: 'vegetarian'
            }));
            return { bytes: raw.length, forbidden };
        }""")
        check("localStorage state is compact (<50KB) and excludes livePrices/runtime caches",
              ls["bytes"] < 50000 and not ls["forbidden"], ls)

        # 4. DOMContentLoaded restores state & syncs UI controls (and ignores unknown keys)
        pg.reload()
        pg.wait_for_function("state.livePricesLoaded")
        restored = pg.evaluate("""() => ({
            servings: state.servings,
            city: state.city,
            cityDom: document.getElementById('citySelect').value,
            kosherDom: document.querySelector('input[name="kosherCert"]:checked')?.value,
            meatRatioDom: document.querySelector('input[name="meatRatio"]:checked')?.value,
            activeServBtn: [...document.querySelectorAll('.servings-btn')].find(b => b.classList.contains('bg-emerald-600'))?.getAttribute('data-servings'),
            evilIgnored: !('__evilKey' in state),
            livePricesReal: !!(state.livePrices && !state.livePrices.poisoned)
        })""")
        check("reload restores saved settings into DOM controls and blocks unallowlisted keys",
              restored["servings"] == 6 and restored["cityDom"] == "north"
              and restored["kosherDom"] == "mehadrin" and restored["meatRatioDom"] == "vegetarian"
              and restored["activeServBtn"] == "6" and restored["evilIgnored"] and restored["livePricesReal"],
              restored)
        # Reset settings back to defaults for remaining tests
        pg.evaluate("state.servings = 4; state.city = 'center'; state.kosherCert = 'rabbanut'; state.meatRatio = '3_meat'; saveState(); renderAll()")

        # 5. XSS escaping: Pantry search + Custom Meal title/prepTime + no double-escaping
        xss = pg.evaluate("""() => {
            window.__xssFired = 0;
            switchTab('Pantry');
            const pSearch = document.getElementById('pantrySearchInput');
            pSearch.value = '<img src=x onerror="window.__xssFired=1">';
            renderPantryGrid(pSearch.value);
            const pantryText = document.getElementById('pantryGridContainer').textContent;
            pSearch.value = '';
            renderPantryGrid('');

            // Create custom meal with XSS payloads and ampersand/apostrophe
            const payloadTitle = "Tom & Jerry's <img src=x onerror=\\"window.__xssFired=2\\"> Bowl";
            const payloadPrep = '<svg onload="window.__xssFired=3">25 min';
            document.getElementById('customMealNameInput').value = payloadTitle;
            document.getElementById('customMealNameHeInput').value = 'קערת <img src=x onerror="window.__xssFired=4">';
            document.getElementById('customMealTypeSelect').value = 'dinner';
            document.getElementById('customMealKosherSelect').value = 'parve';
            document.getElementById('customMealPrepInput').value = payloadPrep;
            state.tempCustomIngredients = [
                { id: 'ci_1', name: "Za'atar Herb Blend", searchHe: 'זעתר', qty: 2, unit: 'tbsp', aisle: 'pantry', storePrice: 8, isPantry: false }
            ];
            saveCustomMeal();
            const added = state.customRecipes[state.customRecipes.length - 1];
            state.activeSchedule[0].recipeId = added.id;
            renderAll();
            switchTab('Macros');
            document.querySelector('.plan-type-btn[data-type="explorer"]').click();
            document.querySelector('.plan-type-btn[data-type="dinner"]').click();
            switchTab('Plan');
            const planCardTitle = document.getElementById('mealCardsContainer')?.textContent || '';
            return {
                xssFired: window.__xssFired,
                pantryEscaped: pantryText.includes('<img src=x'),
                rawTitleNotDoubleEscaped: added.title === payloadTitle && !added.title.includes('&amp;'),
                renderedNoDoubleAmp: planCardTitle.includes("Tom & Jerry's") && !planCardTitle.includes('&amp;')
            };
        }""")
        check("XSS payloads are escaped across Pantry/Custom Meals without executing JS or double-escaping",
              xss["xssFired"] == 0 and xss["pantryEscaped"] and xss["rawTitleNotDoubleEscaped"] and xss["renderedNoDoubleAmp"],
              xss)

        # 6. Za'atar apostrophe Details toggle preserves active cart filter and throws 0 errors
        zaatar = pg.evaluate("""() => {
            switchTab('Cart');
            state.activeCartFilter = 'pantry';
            renderGroceryAisles();
            const btn = [...document.querySelectorAll('.btn-toggle-details')].find(b => (b.dataset.detailsKey || '').includes("za'atar"));
            if (!btn) return { found: false, keys: [...document.querySelectorAll('.btn-toggle-details')].map(b => b.dataset.detailsKey) };
            const key = btn.dataset.detailsKey;
            btn.click();
            const expandedAfterClick = !!state.expandedItems[key];
            const filterPreserved = state.activeCartFilter === 'pantry';
            const btn2 = [...document.querySelectorAll('.btn-toggle-details')].find(b => b.dataset.detailsKey === key);
            if (btn2) btn2.click();
            const collapsedAfterSecond = !state.expandedItems[key];
            state.activeCartFilter = 'all';
            renderGroceryAisles();
            return { found: true, expandedAfterClick, filterPreserved, collapsedAfterSecond };
        }""")
        check("Za'atar Herb Blend Details toggle works cleanly and preserves active cart filter",
              zaatar.get("found") and zaatar.get("expandedAfterClick") and zaatar.get("filterPreserved") and zaatar.get("collapsedAfterSecond"),
              zaatar)

        # 7. Unit conversion: tbsp->g uses USDA gram weight per ingredient, and tbsp vs units is rejected
        conv = pg.evaluate("""() => {
            const honey = getIngredientPricing('Pure Honey', 2, 'tbsp', 1.0, 'rami-levy', 0);
            const paprika = getIngredientPricing('Paprika', 2, 'tbsp', 1.0, 'rami-levy', 0);
            const zaatar = getIngredientPricing("Za'atar Herb Blend", 2, 'tbsp', 1.0, 'rami-levy', 0);
            // Eggs are sold in packUnit: 'units' — requesting tbsp must NOT convert to 15 units
            const badEggs = getIngredientPricing('Farm Fresh Eggs', 2, 'tbsp', 1.0, 'rami-levy', 0);
            return {
                honeyG: honey.neededInPackUnit,
                paprikaG: paprika.neededInPackUnit,
                zaatarG: zaatar.neededInPackUnit,
                badEggsLive: badEggs.isLiveMatch,
                badEggsConv: badEggs.isConvertible
            };
        }""")
        check("tbsp->g uses USDA density weights (honey=42g, paprika=13.6g, za'atar=10g) and rejects tbsp vs units",
              abs(conv["honeyG"] - 42) < 0.5 and abs(conv["paprikaG"] - 13.6) < 0.5
              and abs(conv["zaatarG"] - 10) < 0.5 and not conv["badEggsLive"] and not conv["badEggsConv"],
              conv)

        # 8. Shabbat meals & 2-night batch in collectPlannedMeals() + Thursday Cook x2 guard
        shab = pg.evaluate("""() => {
            const dinners = RECIPES.filter(r => r.mealType === 'dinner' && !r.id.startsWith('custom_'));
            const firstRecipe = dinners[0].id;
            const secondRecipe = dinners[1].id;
            openShabbatBuilder('friday');
            saveShabbatMeal();
            openShabbatBuilder('lunch');
            saveShabbatMeal();
            state.activeMealPlanType = 'dinner';
            state.activeSchedule[0].recipeId = firstRecipe;
            state.activeSchedule[1].recipeId = secondRecipe;
            state.twoNightBatchDays = { 0: true };
            renderAll();
            const meals = collectPlannedMeals();
            const days = meals.map(m => m.day);
            const monday = meals.find(m => m.day === 'Monday' && m.label.startsWith('Dinner'));
            switchTab('Plan');
            const thursdayBatchBtn = document.querySelector('.btn-toggle-twonight[data-index="4"]');
            switchTab('Macros');
            const macrosText = document.getElementById('macrosDaysContainer').textContent;
            state.twoNightBatchDays = {};
            openShabbatBuilder('friday'); removeShabbatMeal(); closeShabbatBuilder();
            openShabbatBuilder('lunch'); removeShabbatMeal(); closeShabbatBuilder();
            return {
                hasShabbatDinner: days.includes('Friday Shabbat'),
                hasShabbatLunch: days.includes('Shabbat Lunch'),
                shabbatInMacros: macrosText.includes('Friday Shabbat') && macrosText.includes('Shabbat Lunch'),
                mondayIsLeftoverOfSunday: !!(monday && monday.isLeftover && monday.recipe.id === firstRecipe),
                thursdayHasBatchBtn: !!thursdayBatchBtn
            };
        }""")
        check("Shabbat dinner/lunch included in Macros & exports; 2-night batch leftover resolved; Thursday Cook x2 hidden",
              shab["hasShabbatDinner"] and shab["hasShabbatLunch"] and shab["shabbatInMacros"]
              and shab["mondayIsLeftoverOfSunday"] and not shab["thursdayHasBatchBtn"],
              shab)

        # 9. buildCheapestWeek respects meatRatio and handles < 5 matching recipes
        cheap = pg.evaluate("""() => {
            state.meatRatio = 'vegetarian';
            buildCheapestWeek();
            const chosen = state.activeSchedule.slice(0, 5).map(s => RECIPES.find(r => r.id === s.recipeId)).filter(Boolean);
            const anyMeat = chosen.some(r => r.kosherType === 'meat');
            // Test < 5 matching recipes edge case (temporarily keep only 2 non-meat dinners)
            const backup = RECIPES.slice();
            const kept = RECIPES.filter(r => r.mealType === 'dinner' && r.kosherType !== 'meat').slice(0, 2);
            const keptIds = new Set(kept.map(r => r.id));
            RECIPES.length = 0;
            kept.forEach(r => RECIPES.push(r));
            let threw = false;
            try { buildCheapestWeek(); } catch (e) { threw = true; }
            const allFromKept = state.activeSchedule.slice(0, 5).every(s => keptIds.has(s.recipeId));
            RECIPES.length = 0;
            backup.forEach(r => RECIPES.push(r));
            state.meatRatio = '3_meat';
            return { chosenCount: chosen.length, anyMeat, threw, allFromKept };
        }""")
        check("buildCheapestWeek respects vegetarian meatRatio and does not crash with <5 matching recipes",
              cheap["chosenCount"] == 5 and not cheap["anyMeat"] and not cheap["threw"] and cheap["allFromKept"],
              cheap)

        # 10. Offline refresh failure preserves existing loaded livePrices
        pg.route("**/prices.json*", lambda route: route.abort())
        preserved = pg.evaluate("""async () => {
            const beforeCount = Object.keys(state.livePrices?.ingredients || {}).length;
            await fetchLiveSupermarketPrices(true);
            const afterCount = Object.keys(state.livePrices?.ingredients || {}).length;
            return { beforeCount, afterCount, stillLoaded: state.livePricesLoaded };
        }""")
        pg.unroute("**/prices.json*")
        check("transient network failure on refresh preserves previously loaded livePrices",
              preserved["beforeCount"] > 50 and preserved["afterCount"] == preserved["beforeCount"] and preserved["stillLoaded"],
              preserved)

        # 11. Removing a branchCompared chip removes it from compareSelection and comparedBranches
        chip = pg.evaluate("""() => {
            switchTab('Cart');
            // Pick a physical branch not in the default connected set to add via directory picker
            const extra = Object.keys(STORE_DIRECTORY.stores).find(k =>
                STORE_DIRECTORY.stores[k].kind === 'physical' && !PRICE_CHAINS.includes(k)
            );
            chooseDirectoryStore(extra);
            renderBranchResults();
            const chipBtn = document.querySelector('#branchCompared button');
            if (!chipBtn) return { found: false, extra };
            chipBtn.click();
            return {
                found: true,
                removedFromCompared: !(state.comparedBranches || []).includes(extra),
                removedFromSelection: !getCompareSelection().includes(extra)
            };
        }""")
        check("branchCompared chip removal updates comparedBranches and compareSelection",
              chip.get("found") and chip.get("removedFromCompared") and chip.get("removedFromSelection"),
              chip)

        # 12. WhatsApp export separates user-entered total & Swap modal preserves noMealBanner on empty search
        misc = pg.evaluate("""() => {
            state.customItems = [{ id: 'u1', name: 'Bakery Challah', price: 22, aisle: 'bakery' }];
            openWhatsAppModal();
            document.getElementById('whatsappFormatSelect').value = 'detailed';
            updateWhatsAppPreview();
            const txt = document.getElementById('whatsappPreviewText').value;
            closeWhatsAppModal();
            state.customItems = [];

            openSwapModal(0);
            renderSwapOptions('all', '___nonexistent_recipe_query___');
            const swapText = document.getElementById('swapOptionsContainer').textContent;
            const bannerStillThere = swapText.includes('No Meal / Eating Out') && swapText.includes('No recipes matching your current filter');
            closeSwapModal();
            return { hasUserEntered: txt.includes('your own prices ₪22.00'), bannerStillThere };
        }""")
        check("WhatsApp export shows user-entered separately and empty swap search preserves noMealBanner",
              misc["hasUserEntered"] and misc["bannerStillThere"], misc)

        check("zero JavaScript page errors across all audit regression tests", not errs, errs)
        b.close()
finally:
    srv.shutdown()
    shutil.rmtree(tmp, ignore_errors=True)

print("\nAUDIT FIXES FAILURES: %d" % len(fails))
sys.exit(1 if fails else 0)
