"""Synthetic data only: GTIN identity, quarantine, pack capacity, branch separation."""
import sys, unittest, copy, tempfile, json, subprocess
from unittest.mock import patch
from datetime import timedelta
from israeli_prices import PromoFile,Promotion,PromotionItem
from pathlib import Path
from datetime import datetime, timezone
from decimal import Decimal
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import sync_stores as ss
import fetch_prices as fp
from israeli_prices import PriceItem,FileRef,FileType

def barcode(first12='729123456789'):
    return first12+str((-sum(int(x)*(1 if i%2==0 else 3) for i,x in enumerate(first12)))%10)
CODE=barcode();NAME='אורז בסמטי 1 ק"ג'
def make_item(code=CODE,name=NAME,price='12.9',weighted=False,qty='1'):
    return PriceItem(item_code=code,name=name,price=Decimal(price),unit_qty='ק"ג',quantity=Decimal(qty),is_weighted=weighted)
def feed(items):return {'ref':FileRef(chain='super-yuda',name='pricefull-SYNTHETIC-201.gz',file_type=FileType.PRICE_FULL,url='https://invalid.test',store_id='201',published_at=datetime.now(timezone.utc)),'items':items,'sha256':'a'*64,'retrieved_at':datetime.now(timezone.utc).isoformat()}

class StoreSync(unittest.TestCase):
    def setUp(self):
        self.pin={'item_code':CODE,'pinned_name':NAME,'selected_by':'assistant'}
        self.maps={'pins':{'Rice':{'rami-levy':self.pin}}}
        self.old={'ingredients':{'rice':{'ingredient_name':'Rice','rami-levy':{'item_code':CODE,'nameHe':NAME,'gtin':ss.safe_gtin(CODE),'packQty':1000,'packUnit':'g','isWeighted':False}}}}
        self.store={'store_id':'201','name':'TEST BRANCH','kind':'physical','address':'TEST ADDRESS'}
    def build(self,items,maps=None,q=None):
        maps=maps or self.maps;q=q or set();can=ss.canonical_products(self.old,maps,q)
        return ss.prices_for_store('super-yuda',self.store,feed(items),maps,can,q)
    def test_valid_gtin_padding(self):self.assertEqual(ss.safe_gtin(CODE),'0'+CODE)
    def test_bad_checksum_rejected(self):self.assertIsNone(ss.safe_gtin(CODE[:-1]+str((int(CODE[-1])+1)%10)))
    def test_chain_internal_short_code_rejected(self):self.assertIsNone(ss.safe_gtin('1234'))
    def test_weighted_not_cross_matched(self):self.assertIsNone(ss.safe_gtin(CODE,True));d,_=self.build([make_item(weighted=True)]);self.assertFalse(d['ingredients'])
    def test_restricted_distribution_not_cross_matched(self):self.assertIsNone(ss.safe_gtin(barcode('231234567890')))
    def test_exact_match_moves_pin_once(self):
        d,p=self.build([make_item()]);self.assertFalse(p);e=d['ingredients']['rice']['super-yuda::201'];self.assertEqual(e['matchMethod'],'exact-gtin');self.assertEqual(e['packQty'],1000);self.assertEqual(e['selectionSource'],'assistant');self.assertEqual(d['metadata']['chains']['super-yuda::201']['store_id'],'201')
    def test_schema3_source_can_seed(self):
        self.old['ingredients']['rice']['rami-levy::039']=self.old['ingredients']['rice'].pop('rami-levy');d,_=self.build([make_item()]);self.assertTrue(d['ingredients'])
    def test_non_legacy_chain_branch_can_seed(self):
        # tiv-taam has no legacy default store in fp.CHAINS; its validated branch entry must still seed.
        self.maps['pins']['Rice']={'tiv-taam':self.pin};self.old['ingredients']['rice']={'ingredient_name':'Rice','tiv-taam::025':self.old['ingredients']['rice']['rami-levy']}
        d,_=self.build([make_item()]);self.assertEqual(d['ingredients']['rice']['super-yuda::201']['matchMethod'],'exact-gtin')
    def test_stale_reference_code_does_not_block_current_branch(self):
        e=self.old['ingredients']['rice']['rami-levy'];self.old['ingredients']['rice']['rami-levy']=dict(e,item_code=barcode('729123456788'));self.old['ingredients']['rice']['rami-levy::039']=e
        d,_=self.build([make_item()]);self.assertTrue(d['ingredients'])
    def test_other_chain_branch_cannot_seed_for_pin(self):
        # An entry under a different chain's branch key must never satisfy this chain's pin.
        self.old['ingredients']['rice']={'ingredient_name':'Rice','tiv-taam::025':self.old['ingredients']['rice']['rami-levy']}
        d,_=self.build([make_item()]);self.assertFalse(d['ingredients'])
    def test_same_name_different_barcode_no_match(self):d,_=self.build([make_item(code=barcode('729123456788'))]);self.assertFalse(d['ingredients'])
    def test_same_barcode_different_name_no_match(self):d,_=self.build([make_item(name='פסטה 1 ק"ג')]);self.assertFalse(d['ingredients'])
    def test_same_barcode_wrong_size_no_match(self):d,_=self.build([make_item(name='אורז בסמטי 2 ק"ג',qty='2')]);self.assertFalse(d['ingredients'])
    def test_duplicate_barcode_ambiguous_no_match(self):d,_=self.build([make_item(),make_item()]);self.assertFalse(d['ingredients'])
    def test_quarantined_source_cannot_seed(self):d,_=self.build([make_item()],q={('rice','rami-levy',CODE)});self.assertFalse(d['ingredients'])
    def test_quarantined_target_cannot_price(self):d,_=self.build([make_item()],q={('rice','super-yuda',CODE)});self.assertFalse(d['ingredients'])
    def test_unselected_cannot_seed(self):self.pin.pop('selected_by');d,_=self.build([make_item()]);self.assertFalse(d['ingredients'])
    def test_user_selection_stays_user_selection(self):self.pin.pop('selected_by');self.pin['approved_by_user']=True;d,_=self.build([make_item()]);self.assertEqual(d['ingredients']['rice']['super-yuda::201']['selectionSource'],'user')
    def test_unknown_pack_adopts_gtin_identical_source_pack(self):
        # Same checksum-valid barcode: the pack IS the validated source pack even when the local feed row cannot be parsed.
        d,_=self.build([PriceItem(item_code=CODE,name='אורז בסמטי',price=Decimal('2'),quantity=None,unit_qty=None)])
        e=d['ingredients']['rice']['super-yuda::201'];self.assertEqual(e['packQty'],1000);self.assertIn('GTIN-identical',e['packBasis'])
    def test_conflicting_pack_still_unpriced(self):
        d,_=self.build([PriceItem(item_code=CODE,name='אורז בסמטי',price=Decimal('2'),quantity=Decimal('2'),unit_qty='ק"ג')]);self.assertFalse(d['ingredients'])
    def test_same_barcode_shared_word_name_matches(self):
        # Portal spelling differs from the source chain's spelling, but a significant word is shared.
        d,_=self.build([make_item(name='אורז בסמטי מושלם 1 ק"ג')]);self.assertTrue(d['ingredients'])
    def test_same_barcode_no_shared_word_rejected(self):
        # A feed row sharing no meaningful word with the validated name is treated as a data error, barcode or not.
        d,_=self.build([make_item(name='תירס גרעיני 1 ק"ג')]);self.assertFalse(d['ingredients'])
    def test_nonpositive_price_unpriced(self):d,_=self.build([make_item(price='0')]);self.assertFalse(d['ingredients'])
    def test_different_branches_never_share_source(self):
        d,_=self.build([make_item()]);self.store['store_id']='202';d2,_=self.build([make_item(price='19')]);self.assertEqual(d['ingredients']['rice']['super-yuda::201']['packPrice'],12.9);self.assertEqual(d2['ingredients']['rice']['super-yuda::202']['packPrice'],19)
    def test_preserves_source_timestamp(self):
        f=feed([make_item()]);f['ref'].published_at=datetime(2020,1,1,tzinfo=timezone.utc);d,_=ss.prices_for_store('super-yuda',self.store,f,self.maps,ss.canonical_products(self.old,self.maps,set()),set());self.assertTrue(d['metadata']['chains']['super-yuda::201']['published_at'].startswith('2020-01-01'))
    def test_drained_capacity_does_not_become_gross(self):
        self.maps['capacity_basis']={'ingredients':['Rice']};d,_=self.build([make_item()]);self.assertNotIn('super-yuda::201',d['ingredients'].get('rice',{}))
    def test_chain_local_pin_keeps_manual_code(self):
        self.maps['pins']['Rice']['super-yuda']={'item_code':'1234','pinned_name':NAME,'selected_by':'assistant'};d,_=self.build([make_item(code='1234')]);self.assertEqual(d['ingredients']['rice']['super-yuda::201']['matchMethod'],'chain-local-pin')
    def test_seed_name_drift_rejected(self):self.old['ingredients']['rice']['rami-levy']['nameHe']='unrelated product';d,_=self.build([make_item()]);self.assertFalse(d['ingredients'])

class PromoSync(unittest.TestCase):
    def setUp(self):
        self.now=datetime.now(timezone.utc)
        self.ref=FileRef(chain='super-yuda',name='promofull-SYNTHETIC-201.gz',file_type=FileType.PROMO_FULL,url='https://invalid.test/promo.gz',store_id='201',published_at=self.now)
        self.offer=Promotion(promotion_id='TEST',description='SYNTHETIC club offer',start_time=self.now-timedelta(hours=1),end_time=self.now+timedelta(hours=1),club_id='TEST CLUB',is_coupon=True,min_qty=Decimal('2'),min_purchase_amount=Decimal('50'),items=[PromotionItem(item_code=CODE,discounted_price=Decimal('8.9'),min_qty=Decimal('2')),PromotionItem(item_code='not-mapped')])
    def call(self,pf):
        with patch.object(ss,'list_files',return_value=[self.ref]),patch.object(ss,'get_adapter') as a,patch.object(ss,'parse',return_value=pf):
            a.return_value.download.return_value=b'SYNTHETIC PROMO BYTES'
            return ss.fetch_promos('super-yuda','201',{CODE})
    def test_keeps_conditions_and_only_relevant_products(self):
        d=self.call(PromoFile(store_id='201',promotions=[self.offer]));p=d['offers'][0]
        self.assertEqual(p['club_id'],'TEST CLUB');self.assertTrue(p['is_coupon']);self.assertEqual(p['min_purchase_amount'],'50');self.assertEqual(p['min_qty'],'2');self.assertEqual(len(p['items']),1);self.assertEqual(p['offer_group_item_count'],2);self.assertIn('+00:00',p['end_time']);self.assertEqual(d['source_url'],self.ref.url)
    def test_wrong_store_not_accepted(self):
        with self.assertRaisesRegex(ValueError,'store identity'):self.call(PromoFile(store_id='202',promotions=[self.offer]))
    def test_wrong_retailer_not_accepted(self):
        with self.assertRaisesRegex(ValueError,'retailer identity'):self.call(PromoFile(store_id='201',chain_id='WRONG',promotions=[self.offer]))
    def test_expired_future_undated_no_offers(self):
        cases=[self.offer.model_copy(update={'end_time':self.now-timedelta(seconds=2)}),self.offer.model_copy(update={'start_time':self.now+timedelta(days=1)}),self.offer.model_copy(update={'end_time':None})]
        self.assertEqual(self.call(PromoFile(store_id='201',promotions=cases))['offers'],[])
    def test_other_product_offer_not_matched(self):
        self.offer.items=[PromotionItem(item_code='OTHER')];self.assertEqual(self.call(PromoFile(store_id='201',promotions=[self.offer]))['offers'],[])
    def test_promo_listing_must_match_store(self):
        self.ref.store_id='202'
        with self.assertRaisesRegex(ValueError,'No dated'):self.call(PromoFile(store_id='201',promotions=[self.offer]))
    def test_listing_without_source_date_not_current(self):
        self.ref.published_at=None
        with self.assertRaisesRegex(ValueError,'No dated'):self.call(PromoFile(store_id='201',promotions=[self.offer]))

class FailureSafety(unittest.TestCase):
    def test_download_failure_preserves_original_date_and_quarantine(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)
            data={'metadata':{'version':'2.1','chains':{'rami-levy':{'store_id':'039','store_name':'TEST','published_at':'2020-01-01T00:00:00Z','priced_count':2,'source_file':'OLD'}}},'ingredients':{'rice':{'ingredient_name':'Rice','rami-levy':{'item_code':CODE,'packPrice':5,'packQty':1000,'packUnit':'g'}},'bad':{'ingredient_name':'Bad','rami-levy':{'item_code':'123','packPrice':5,'packQty':1000,'packUnit':'g'}}}}
            for name,d in [('prices.json',data),('mappings.json',{'pins':{},'conversions':{}}),('stores.json',{'stores':{'rami-levy::039':{'chain':'rami-levy','kind':'online','store_id':'039','name':'TEST'}}}),('store_config.json',{'refresh_stores':['rami-levy::039'],'workers':1,'store_timeout_seconds':1}),('quarantine.json',{'items':[{'ingredient':'Bad','chain':'rami-levy','item_code':'123'}]})]:
                (root/name).write_text(json.dumps(d))
            with patch.object(ss,'ROOT',root),patch.object(ss.subprocess,'run',side_effect=subprocess.TimeoutExpired('synthetic',1)):
                rc=ss.run()
            new=json.loads((root/'prices.json').read_text());self.assertEqual(rc,1);self.assertEqual(new['metadata']['chains']['rami-levy::039']['priced_count'],1);self.assertEqual(new['metadata']['chains']['rami-levy::039']['published_at'],'2020-01-01T00:00:00Z');self.assertIn('rami-levy::039',new['ingredients']['rice']);self.assertNotIn('bad',new['ingredients']);self.assertEqual(new['sync_status']['rami-levy::039']['status'],'failed')
    def test_nonfinite_feed_numbers_are_never_prices(self):
        for v in ['NaN','Infinity','-Infinity']:self.assertIsNone(fp.dnum(v))
    def test_store_key_and_shard_filename_reject_traversal_and_metacharacters(self):
        self.assertEqual(ss.store_key('rami-levy','039'),'rami-levy::039')
        self.assertEqual(ss.shard_filename('rami-levy::039'),'rami-levy--039.json')
        for bad_chain,bad_sid in [('../evil','001'),('rami-levy','../etc'),('rami-levy',"1';id"),('RAMI','001'),('rami-levy','')]:
            with self.assertRaises(ValueError):ss.store_key(bad_chain,bad_sid)
        for bad_key in ['../evil::001','rami-levy::../etc',"rami-levy::1';id",'not-a-key']:
            with self.assertRaises(ValueError):ss.shard_filename(bad_key)
    def test_physical_branch_falls_back_to_gtin_when_chain_pin_missing_in_branch(self):
        # Chain has a local pin code '1111' absent from branch 712, but branch 712 carries the canonical GTIN from another chain.
        pin_rami={'item_code':'1111','pinned_name':NAME,'selected_by':'assistant'}
        pin_shuf={'item_code':CODE,'pinned_name':NAME,'selected_by':'assistant'}
        maps={'pins':{'Rice':{'rami-levy':pin_rami,'shufersal':pin_shuf}}}
        old={'ingredients':{'rice':{'ingredient_name':'Rice','shufersal::413':{'item_code':CODE,'nameHe':NAME,'gtin':ss.safe_gtin(CODE),'packQty':1000,'packUnit':'g','isWeighted':False}}}}
        branch={'store_id':'712','name':'GIVAT SHMUEL','kind':'physical','address':'TEST'}
        can=ss.canonical_products(old,maps,set())
        d,probs=ss.prices_for_store('rami-levy',branch,feed([make_item(code=CODE)]),maps,can,set())
        self.assertEqual(d['ingredients']['rice']['rami-levy::712']['matchMethod'],'exact-gtin')
        self.assertFalse(probs)
        # When neither the chain-local pin nor a canonical GTIN matches, missing-code problem is still reported.
        d2,probs2=ss.prices_for_store('rami-levy',branch,feed([make_item(code=barcode('729999999999'))]),maps,can,set())
        self.assertFalse(d2['ingredients'])
        self.assertTrue(any('1111' in p for p in probs2))
    def test_catalog_city_word_boundary_and_pharmacy(self):
        import types
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);(root/'data'/'directories').mkdir(parents=True)
            loc={'240':{'n':'יקנעם עילית','e':'Yokneam Illit','lat':32.66,'lon':35.11},
                 '1200':{'n':'מודיעין-מכבים-רעות','e':'Modiin','lat':31.90,'lon':35.01},
                 '303':{'n':'דן','e':'Dan','lat':33.24,'lon':35.65},
                 '846':{'n':'שפר','e':'Shefer','lat':32.94,'lon':35.43}}
            (root/'data'/'localities.json').write_text(json.dumps(loc,ensure_ascii=False))
            (root/'data'/'directories'/'super-sapir.json').write_text(json.dumps({'stores':[
                {'store_id':'1','name':'סניף יקנעם','city':'','address':'רחוב הירדן 12 יקנעם'},
                {'store_id':'2','name':'מודיעין ישפרו','city':'','address':'ישפרו סנטר מודיעין'},
                {'store_id':'3','name':'וולט פארם ברושים','city':'תל אביב','address':'ברושים 5'},
            ]},ensure_ascii=False))
            fake_chain=types.SimpleNamespace(slug='super-sapir',name='Super Sapir',name_he='סופר ספיר',sector='supermarket',portal_url='https://invalid.test')
            with patch.object(ss,'ROOT',root),patch.object(ss,'list_chains',return_value=[fake_chain]):
                cat=ss.catalog(use_cached=True)
            self.assertEqual(cat['stores']['super-sapir::001']['city'],'יקנעם עילית')
            self.assertEqual(cat['stores']['super-sapir::002']['city'],'מודיעין-מכבים-רעות')
            self.assertEqual(cat['stores']['super-sapir::003']['kind'],'pharmacy')
    def test_shard_publish_quarantines_preserved_shards_and_prunes_excluded(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);sdir=root/'shards';sdir.mkdir()
            kept_shard={'metadata':{'version':'3','chains':{'rami-levy::712':{'chain':'rami-levy','store_id':'712','priced_count':2}}},
                        'ingredients':{'rice':{'ingredient_name':'Rice','rami-levy::712':{'item_code':CODE,'packPrice':10}},
                                       'bad':{'ingredient_name':'Bad','rami-levy::712':{'item_code':'999','packPrice':5}}}}
            (sdir/'rami-levy--712.json').write_text(json.dumps(kept_shard))
            (sdir/'super-sapir--6002.json').write_text(json.dumps({'metadata':{'version':'3','chains':{'super-sapir::6002':{'chain':'super-sapir','store_id':'6002','priced_count':1}}},'ingredients':{}}))
            (sdir/'index.json').write_text(json.dumps({'version':'3','stores':{'rami-levy::712':{'file':'rami-levy--712.json','priced_count':2},'super-sapir::6002':{'file':'super-sapir--6002.json','priced_count':1}}}))
            (root/'quarantine.json').write_text(json.dumps({'items':[{'ingredient':'Bad','chain':'rami-levy','item_code':'999'}]}))
            (root/'stores.json').write_text(json.dumps({'stores':{'rami-levy::712':{'chain':'rami-levy','store_id':'712','kind':'physical'},'super-sapir::6002':{'chain':'super-sapir','store_id':'6002','kind':'pharmacy'}}}))
            (root/'store_config.json').write_text(json.dumps({'national_chains':['rami-levy','super-sapir'],'excluded_chains':[],'refresh_stores':[]}))
            with patch.object(ss,'ROOT',root):
                ss.shard_publish([root/'empty_in'])
            idx=json.loads((sdir/'index.json').read_text())
            self.assertIn('rami-levy::712',idx['stores'])
            self.assertNotIn('super-sapir::6002',idx['stores'])
            self.assertFalse((sdir/'super-sapir--6002.json').exists())
            reloaded=json.loads((sdir/'rami-levy--712.json').read_text())
            self.assertNotIn('bad',reloaded['ingredients'])
            self.assertEqual(reloaded['metadata']['chains']['rami-levy::712']['priced_count'],1)
            self.assertEqual(idx['stores']['rami-levy::712']['priced_count'],1)

if __name__=='__main__':unittest.main()
