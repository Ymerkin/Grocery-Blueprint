#!/usr/bin/env python3
"""Store-specific snapshots for static hosting. No browser-time retailer requests.
Only configured stores are polled; catalog-only stores are explicitly unpriced.
All network workers have a wall-clock deadline. Existing timestamps survive failures.
"""
import argparse, copy, hashlib, json, re, subprocess, sys, tempfile
from pathlib import Path
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from zoneinfo import ZoneInfo
import fetch_prices as fp
from israeli_prices import list_chains, get_stores, FileType, get_adapter, list_files, parse, to_gtin14
ROOT=Path(__file__).resolve().parents[1]
VALID_CHAIN_RE=re.compile(r'^[a-z0-9-]+$')
VALID_SID_RE=re.compile(r'^[0-9]+$')
VALID_KEY_RE=re.compile(r'^[a-z0-9-]+::[0-9]+$')

def read(path, default=None):
    try:return json.loads(Path(path).read_text())
    except FileNotFoundError:return default

def store_key(chain, sid):
    ch=str(chain or '').strip(); s=str(sid if sid is not None else '').strip()
    if not VALID_CHAIN_RE.fullmatch(ch) or not VALID_SID_RE.fullmatch(s):
        raise ValueError(f'invalid store identity: chain={chain!r}, store_id={sid!r}')
    return ch+'::'+s.zfill(3)

def safe_gtin(code, weighted=False):
    if weighted:return None
    gt=to_gtin14(str(code))
    if not gt:return None
    # GS1 restricted distribution / variable-measure prefixes are not cross-retailer identities.
    base=gt.lstrip('0')
    if len(base)==13 and base[:2] in {str(n) for n in range(20,30)}:return None
    return gt

def canonical_products(old, mappings, quarantine):
    """Only previously selected, validated exact products may seed cross-store matching.
    An explicit canonical mapping may narrow an ingredient to one barcode later.
    Conflicting brand choices remain separate exact alternatives, never fuzzy equivalents.
    """
    out={}
    for ing, per in mappings['pins'].items():
        entries=(old.get('ingredients',{}).get(ing.lower().strip()) or {})
        for chain,pin in per.items():
            if not (pin.get('approved_by_user') is True or str(pin.get('selected_by') or '').startswith('assistant')):continue
            code=str(pin.get('item_code',''))
            # The validated entry may live under the legacy chain key (reference file), the legacy
            # default branch, or any configured branch of this chain (schema 3 store keys such as
            # 'tiv-taam::025'). Use the first one whose item code matches the pin, so a stale
            # reference entry with an older code cannot block a current, validated branch entry.
            cands=[entries.get(chain)]
            cfg=fp.CHAINS.get(chain)
            if cfg:cands.append(entries.get(store_key(chain,cfg['store_id'])))
            cands+=[entries[k] for k in sorted(entries) if k.startswith(chain+'::')]
            e=next((c for c in cands if isinstance(c,dict) and str(c.get('item_code'))==code),None)
            if not e:continue
            if (ing.lower().strip(),chain,code) in quarantine:continue
            gt=safe_gtin(code,e.get('isWeighted'))
            if not gt or not fp.same_product_name(e.get('nameHe'),pin.get('pinned_name')):continue
            # The validated pack basis, including drained size, travels only with this exact GTIN.
            out.setdefault(ing,[]).append({'gtin':gt,'source_chain':chain,'entry':e,'pin':pin})
    for ing, arr in out.items():
        arr.sort(key=lambda x:(not bool(x['pin'].get('approved_by_user')),x['source_chain']))
    return out

def prices_for_store(chain, store, feed, mappings, canonical, quarantine):
    key=store_key(chain,store['store_id']); local={}; origins={}
    by_gt={}; feed_codes=set()
    for it in feed['items']:
        feed_codes.add(str(it.item_code).strip())
        gt=safe_gtin(it.item_code,it.is_weighted)
        if gt:by_gt.setdefault(gt,[]).append(it)
    for ing,per in mappings['pins'].items():
        explicit=per.get(chain)
        explicit_valid=bool(explicit and (explicit.get('approved_by_user') is True or str(explicit.get('selected_by') or '').startswith('assistant')) and (ing.lower().strip(),chain,str(explicit.get('item_code','')).strip()) not in quarantine)
        # Chain-local codes take precedence when present in this branch's feed. If a physical branch does
        # not stock the chain's primary pin code, allow validated cross-store exact-GTIN seeds as fallback.
        if explicit_valid and str(explicit.get('item_code','')).strip() in feed_codes:
            local.setdefault(ing,{})[key]=copy.deepcopy(explicit)
        if key in local.get(ing,{}):continue
        for seed in canonical.get(ing,[]):
            matches=by_gt.get(seed['gtin'],[])
            if len(matches)!=1:continue # ambiguous feed duplicates do not choose silently
            it=matches[0]
            if (ing.lower().strip(),chain,str(it.item_code)) in quarantine:continue
            pk,pk_flags=fp.derive_pack_with_status(it); src=seed['entry']
            # Contradictory structured/title sizes or units reject the match even when derive_pack returns None.
            if pk is None and fp.is_pack_conflict_flags(pk_flags):continue
            src_qty=src.get('grossPackQty',src['packQty'])
            src_unit=src.get('grossPackUnit',src['packUnit'])
            assumed_one=fp.is_assumed_one_unit_placeholder(pk)
            if assumed_one:
                # Only the uncounted generic 1-unit placeholder is treated as unknown for cross-store pack comparison.
                nm=fp.name_size(it.name)
                if nm and (nm[1]!=src_unit or abs(nm[0]-src_qty)>1e-6):continue
            elif pk and (pk['unit']!=src_unit or abs(pk['qty']-src_qty)>1e-6):
                # The checksum-valid GTIN is the pack identity: a locally underivable (non-conflicting) pack adopts
                # the validated source pack, while a pack that parses to CONFLICTING values rejects the match.
                continue
            # Same barcode, different portal spelling: a shared significant word is enough (see fp.compatible_feed_name).
            if not fp.compatible_feed_name(it.name,src['nameHe']):continue
            pin=copy.deepcopy(seed['pin']);pin['item_code']=str(it.item_code);pin['pinned_name']=it.name
            # Overrides from another chain are not generalized to a new feed.
            pin.pop('pack_override',None)
            if not pk or assumed_one:
                gip={'qty':src_qty,'unit':src_unit,'from_chain':seed['source_chain'],'from_code':str(seed['entry']['item_code'])}
                if assumed_one:gip['adopted_over']='assumed-1-unit'
                pin['gtin_identical_pack']=gip
            local.setdefault(ing,{})[key]=pin;origins[ing]=(seed['source_chain'],seed['gtin']);break
        if key not in local.get(ing,{}) and explicit_valid:
            # Keep the missing chain-local pin so build_prices still reports the missing-code warning.
            local.setdefault(ing,{})[key]=copy.deepcopy(explicit)
    prev_chain_entry=fp.CHAINS.get(key); prev_quarantined=fp.QUARANTINED
    fp.CHAINS[key]={'store_id':store['store_id'],'store_name':store['name']}
    fp.QUARANTINED={(i,key,c) for i,ch,c in quarantine if ch==chain}
    try:
        data,warnings=fp.build_prices({key:feed},local)
        cap=(mappings.get('capacity_basis') or {}).get('ingredients') or []
        warnings+=fp.apply_capacity_basis(data,local,cap)
    finally:
        if prev_chain_entry is None:fp.CHAINS.pop(key,None)
        else:fp.CHAINS[key]=prev_chain_entry
        fp.QUARANTINED=prev_quarantined
    for ing,e in data['ingredients'].items():
        item=e.get(key)
        if item and e['ingredient_name'] in origins:
            ch,gt=origins[e['ingredient_name']];item['matchMethod']='exact-gtin';item['matchedFromChain']=ch
        elif item:item['matchMethod']='chain-local-pin'
    m=data['metadata']['chains'][key];m.update(chain=chain,store_id=store['store_id'],store_name=store['name'],kind=store['kind'],address=store.get('address'),city=store.get('city'))
    return data,warnings

def fetch_promos(chain, sid, codes):
    refs=list_files(chain,file_type=FileType.PROMO_FULL,store_id=sid,limit=20)
    refs=[r for r in refs if r.file_type==FileType.PROMO_FULL and str(r.store_id).lstrip('0')==str(sid).lstrip('0') and r.published_at]
    if not refs:raise ValueError('No dated, store-specific PromoFull file')
    ref=max(refs,key=lambda r:r.published_at);raw=get_adapter(chain).download(ref);pf=parse(raw)
    expected=next((c.chain_id for c in list_chains() if c.slug==chain),None)
    if ref.chain!=chain or (expected and pf.chain_id and str(pf.chain_id)!=expected):raise ValueError('Promo retailer identity mismatch')
    if str(pf.store_id).lstrip('0')!=str(sid).lstrip('0'):raise ValueError('Promo store identity mismatch')
    now=datetime.now(timezone.utc);out=[]
    for p in pf.promotions:
        def aware(d):return d.replace(tzinfo=ZoneInfo('Asia/Jerusalem')) if d and not d.tzinfo else d
        start,end=aware(p.start_time),aware(p.end_time)
        # Missing validity bounds are unknown, not an active offer.
        if not start or not end or not start<=now<=end:continue
        relevant=[i for i in p.items if str(i.item_code) in codes]
        if not relevant:continue
        offer=p.model_dump(mode='json');offer['items']=[i.model_dump(mode='json') for i in relevant];offer['start_time']=start.isoformat();offer['end_time']=end.isoformat();offer['offer_group_item_count']=len(p.items);out.append(offer)
    return {'status':'ok','source_file':ref.name,'source_url':ref.url,'published_at':fp.iso_with_tz(ref.published_at),'retrieved_at':now.isoformat(),'sha256':hashlib.sha256(raw).hexdigest(),'offers':out}

def worker(chain,sid,path,promos=True,ois_fixtures_dir=None):
    store=read(ROOT/'stores.json')['stores'][store_key(chain,sid)]
    old=read(ROOT/'prices.json',{});reference=read(ROOT/'data/matching_reference.json',{});
    for ing,e in reference.get('ingredients',{}).items():
        target=old.setdefault('ingredients',{}).setdefault(ing,{'ingredient_name':e['ingredient_name']})
        for key,item in e.items():target.setdefault(key,item)
    maps=read(ROOT/'mappings.json');q=fp.load_quarantine(str(ROOT/'quarantine.json'))
    canonical=canonical_products(old,maps,q)
    key=store_key(chain,sid)
    direct_err=None; direct_feed=None
    try:
        direct_feed=fp.fetch_chain(chain,sid,retries=1)
    except Exception as e:
        direct_err=e
    feed=direct_feed; used_ois=False; ois_promo=None
    import ois_fallback as ois
    if ois.is_enabled() and chain in ois.PILOT_CHAINS and (direct_feed is None or ois_fixtures_dir is not None):
        direct_meta=None
        if direct_feed is not None:
            direct_meta={'published_at':fp.iso_with_tz(direct_feed['ref'].published_at),'item_count':len(direct_feed['items'])}
        try:
            payload=ois.load_fixture_payload(ois_fixtures_dir,chain,sid) if ois_fixtures_dir else None
            if payload is not None:
                fb_feed=ois.normalize_ois_payload(payload,chain,sid)
                use_fb,_=ois.should_use_fallback(direct_meta,fb_feed['ref'].published_at.isoformat())
                if use_fb:
                    feed=fb_feed; used_ois=True; ois_promo=fb_feed['promotions']
        except ois.OISError:
            pass
    if feed is None:
        raise direct_err or RuntimeError(f'No feed available for {key}')
    data,warnings=prices_for_store(chain,store,feed,maps,canonical,q)
    data['metadata']['version']='3'  # per-store snapshots and shards use store-keyed schema 3, like prices.json
    if used_ois:
        ois.annotate_fallback_data(data,key,ois_promo)
        promo=ois_promo
    elif promos:
        codes={e[key]['item_code'] for e in data['ingredients'].values() if key in e}
        try:promo=fetch_promos(chain,sid,codes)
        except Exception as e:promo={'status':'unavailable','reason':str(e),'offers':[]}
    else:
        promo={'status':'not-collected','reason':'national branch: price files only, refreshed once daily','offers':[]}
    data['promotions']={key:promo};data['warnings']=warnings
    data['sync_status']={key:{'status':'ok','warnings':warnings,'priceOrigin':ois.SOURCE_ORIGIN if used_ois else 'direct'}}
    fp.atomic_write(path,data)

def catalog(use_cached=False):
    prev=read(ROOT/'stores.json',{});stores={};statuses={}
    loc=read(ROOT/'data/localities.json',{})
    # Longest-first locality names plus common feed spellings (CBS uses קריית/נהרייה/יקנעם עילית forms that
    # chains shorten). A store's city is resolved from its CBS city_code first, then from a whole-word locality
    # name appearing in the branch name/address. Unresolvable stores keep an empty city (honest).
    by_name={v['n']:v for v in loc.values()}
    names=sorted(by_name,key=len,reverse=True)
    variants={}
    for n in names:
        if 'קריית' in n:variants[n.replace('קריית','קרית')]=n
        if 'נהרייה' in n:variants['נהריה']=n
    for alias,canon in [
        ('מודיעין','מודיעין-מכבים-רעות'),
        ('יוקנעם','יקנעם עילית'),
        ('יקנעם','יקנעם עילית'),
        ('טירת הכרמל','טירת כרמל'),
        ('גבעת עדה','בנימינה-גבעת עדה'),
        ('בנימינה','בנימינה-גבעת עדה'),
    ]:
        if canon in by_name:variants[alias]=canon
    allnames=sorted(set(names)|set(variants),key=len,reverse=True)
    name_pats=[(n,re.compile(r'(?<![\u0590-\u05ff])'+re.escape(n)+r'(?![\u0590-\u05ff])')) for n in allnames]
    def resolve_city(name,address,city_code):
        cc=str(city_code or '').strip().lstrip('0') or '0'
        if cc in loc:
            L=loc[cc];return L['n'],L['e'],L['lat'],L['lon']
        hay=(name or '')+' '+(address or '')
        for n,pat in name_pats:
            if pat.search(hay):
                canon=variants.get(n,n);L=by_name.get(canon)
                if L:return L['n'],L['e'],L['lat'],L['lon']
        return '','',None,None
    for c in list_chains(implemented_only=True):
        if c.sector!='supermarket':continue
        cache=ROOT/'data/directories'/f'{c.slug}.json';cache.parent.mkdir(parents=True,exist_ok=True)
        try:
            if use_cached:
                obj=read(cache)
                if obj is None:raise ValueError('Live discovery failed; no verified directory')
                rows=obj['stores']
            else:
                result=subprocess.run([sys.executable,__file__,'--directory-worker',c.slug,str(cache)],capture_output=True,text=True,timeout=75)
                if result.returncode:raise RuntimeError(result.stderr[-500:])
                rows=read(cache)['stores']
            statuses[c.slug]={'name':c.name,'nameHe':c.name_he,'status':'ok','source':c.portal_url}
            counts={}
            for s in rows:counts[s['store_id']]=counts.get(s['store_id'],0)+1
            for s in rows:
                sid=str(s.get('store_id','') or '').strip()
                if counts[s['store_id']]>1 or not VALID_SID_RE.fullmatch(sid):continue # ambiguous or malformed identity
                name=s.get('name') or c.name_he;online=s.get('store_type')==2 or any(w in name.lower() for w in ['online','אונליין','אינטרנט'])
                key=store_key(c.slug,sid)
                city=s.get('city') or '';city_code=city if city.isdigit() else None;city='גבעת שמואל' if city=='681' else ('' if city.isdigit() else city) # verified city 681 from explicit local branch records
                rcity,rcity_en,rlat,rlon=resolve_city(name,s.get('address'),city_code)
                if not city:city=rcity # feed-stated city wins; resolved locality fills the gaps
                is_pharm=(c.slug=='shufersal' and s.get('sub_chain_name')=='Be') or ('פארם' in name)
                kind='pharmacy' if is_pharm else ('online' if online else 'physical')
                stores[key]={'key':key,'chain':c.slug,'chain_name':c.name,'chain_name_he':c.name_he,'store_id':sid,'name':name,'address':s.get('address') or '', 'city':city,'city_en':rcity_en,'lat':rlat,'lon':rlon,'kind':kind,'directory_source':c.portal_url,'city_code':city_code}
                if c.slug=='shufersal' and s.get('sub_chain_name')=='Be':stores[key].update(chain_name='Be pharmacy (Shufersal feed)',chain_name_he='Be פארם',kind='pharmacy')
        except Exception as e:
            statuses[c.slug]={'name':c.name,'nameHe':c.name_he,'status':'unavailable','reason':str(e),'source':c.portal_url}
            for k,s in prev.get('stores',{}).items():
                if s['chain']==c.slug:stores[k]=s
    # Retain the established Victory online catalog as an explicitly stale/unavailable source.
    stores['victory::2331']={'key':'victory::2331','chain':'victory','chain_name':'Victory','chain_name_he':'ויקטורי','store_id':'2331','name':'ויקטורי אונליין','kind':'online','address':'','city':'','directory_source':'https://www.victoryonline.co.il/'}
    obj={'version':'1','default_compare_stores':read(ROOT/'store_config.json',{}).get('default_compare_stores',[]),'checked_at':datetime.now(timezone.utc).isoformat(),'stores':stores,'chains':statuses}
    fp.atomic_write(str(ROOT/'stores.json'),obj);return obj

def run(only=None):
    cat=read(ROOT/'stores.json');config=read(ROOT/'store_config.json');old=read(ROOT/'prices.json',{})
    out={'metadata':{'version':'3','chains':{},'sync_attempted_at':datetime.now(timezone.utc).isoformat()},'ingredients':{},'conversions':read(ROOT/'mappings.json').get('conversions',{}),'promotions':{},'sync_status':{}}
    # Upgrade the old branch-labeled snapshot without inventing a newer source timestamp.
    oldkeys={'victory':'victory::2331'}
    oldkeys.update({c:store_key(c,s['store_id']) for c,s in fp.CHAINS.items() if '::' not in c})
    for ck,m in old.get('metadata',{}).get('chains',{}).items():
        key=oldkeys.get(ck,ck)
        if key not in config['refresh_stores']:continue
        out['metadata']['chains'][key]=m
        if key in cat['stores']:out['metadata']['chains'][key].update(chain=cat['stores'][key]['chain'],kind=cat['stores'][key]['kind'])
        for ing,e in old.get('ingredients',{}).items():
            if ck in e:out['ingredients'].setdefault(ing,{'ingredient_name':e['ingredient_name']})[key]=e[ck]
        if key in old.get('promotions',{}):out['promotions'][key]=old['promotions'][key]
    selected=only or config['refresh_stores']
    def one(key):
        if key not in cat['stores']:return key,None,'Not in verified directory'
        c=cat['stores'][key];dest=ROOT/'data/stores'/shard_filename(key)
        dest.parent.mkdir(parents=True,exist_ok=True)
        try:
            p=subprocess.run([sys.executable,__file__,'--worker',c['chain'],c['store_id'],str(dest)],capture_output=True,text=True,timeout=config.get('store_timeout_seconds',110))
            if p.returncode:raise RuntimeError(p.stderr[-700:])
            return key,read(dest),None
        except Exception as e:return key,None,str(e)
    with ThreadPoolExecutor(max_workers=config.get('workers',3)) as pool:
        for key,data,err in pool.map(one,selected):
            if err:
                out['sync_status'][key]={'status':'failed','reason':err};print(key,'FAILED',err,flush=True);continue
            for ing,e in out['ingredients'].items():e.pop(key,None)
            out['metadata']['chains'].update(data['metadata']['chains'])
            for ing,e in data['ingredients'].items():out['ingredients'].setdefault(ing,{'ingredient_name':e['ingredient_name']}).update(e)
            out['promotions'].update(data['promotions']);out['sync_status'][key]={'status':'ok','warnings':data['warnings']}
            print(key,'OK',data['metadata']['chains'][key]['priced_count'],'priced',data['promotions'][key]['status'],'promos',flush=True)
    # quarantine also applies to preserved data
    quarantine=fp.load_quarantine(str(ROOT/'quarantine.json'))
    for ing,e in list(out['ingredients'].items()):
        for key in list(e):
            if key=='ingredient_name':continue
            chain=key.split('::')[0]
            if (ing,chain,str(e[key]['item_code'])) in quarantine:del e[key]
        if not any(k!='ingredient_name' for k in e):del out['ingredients'][ing]
    for key,meta in out['metadata']['chains'].items():meta['priced_count']=sum(key in e for e in out['ingredients'].values())
    fp.atomic_write(str(ROOT/'prices.json'),out)
    return 1 if selected and all(s['status']=='failed' for s in out['sync_status'].values()) else 0

def shard_filename(key):
    if not VALID_KEY_RE.fullmatch(str(key or '')):
        raise ValueError(f'invalid store key: {key!r}')
    return key.replace('::','--')+'.json'

def national_stores(cat,config):
    """Every non-pharmacy directory store of a national chain that is not a core connected store.
    Excluded chains (victory, city-market) are never returned: directory-only, no claims."""
    chains=set(config.get('national_chains') or [])-set(config.get('excluded_chains') or [])
    core=set(config.get('refresh_stores') or [])
    return sorted(k for k,s in cat['stores'].items() if s['chain'] in chains and s.get('kind')!='pharmacy' and k not in core)

def shard_plan(out_path=None):
    """Matrix groups for the national workflow: chains are never split mid-group unless a chain exceeds the
    group size, and groups are ordered big-chain-first so one portal is never two jobs' whole workload."""
    cat=read(ROOT/'stores.json');config=read(ROOT/'store_config.json')
    size=int(config.get('shard_group_size',50))
    bychain={}
    for k in national_stores(cat,config):bychain.setdefault(cat['stores'][k]['chain'],[]).append(k)
    groups=[]
    for chain,ks in sorted(bychain.items(),key=lambda kv:-len(kv[1])):
        for i in range(0,len(ks),size):groups.append(ks[i:i+size])
    if out_path:fp.atomic_write(out_path,groups)
    return groups

def run_shards(only,workers,outdir):
    """Fetch national stores into a FRESH output dir (never the repo's live shards/), one self-contained
    schema-3 shard per store plus a results.json the publish step merges. Old shards survive failures."""
    cat=read(ROOT/'stores.json');config=read(ROOT/'store_config.json')
    selected=only or national_stores(cat,config)
    out=Path(outdir);out.mkdir(parents=True,exist_ok=True)
    results={}
    def one(key):
        if key not in cat['stores']:return key,'Not in verified directory'
        c=cat['stores'][key];dest=ROOT/'data/stores'/shard_filename(key)
        dest.parent.mkdir(parents=True,exist_ok=True)
        try:
            p=subprocess.run([sys.executable,__file__,'--worker',c['chain'],c['store_id'],str(dest),'nopromos'],capture_output=True,text=True,timeout=config.get('store_timeout_seconds',110))
            if p.returncode:raise RuntimeError(p.stderr[-700:])
            data=read(dest)
            # A supermarket 'full' file with a toy catalog is a partial publication, not a real store: refuse it
            # rather than ship a shard whose tiny coverage would masquerade as a working connection.
            m=(data.get('metadata',{}).get('chains',{}) or {}).get(key) or {}
            if int(m.get('item_count') or 0)<int(config.get('shard_min_items',1000)):
                raise RuntimeError('price file implausibly small (%s items) - partial publication' % m.get('item_count'))
            fp.atomic_write(str(out/shard_filename(key)),data)
            return key,None
        except Exception as e:return key,str(e)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for key,err in pool.map(one,selected):
            results[key]={'status':'failed','reason':err} if err else {'status':'ok'}
            print(key,('FAILED '+err) if err else 'OK',flush=True)
    fp.atomic_write(str(out/'results.json'),{'checked_at':datetime.now(timezone.utc).isoformat(),'results':results})
    # A completed sweep always exits 0, even when every store failed: per-store failure is an expected state
    # (some branches simply never publish PriceFull) and results.json carries it honestly to the publish step.
    # A job-level failure must kill the whole run and skip publishing, which is exactly wrong for an all-fail group.
    return 0

def _apply_quarantine_to_shard(data, key, quarantine):
    changed=False; chain=key.split('::')[0]
    ings=data.get('ingredients') or {}
    for ing in list(ings):
        e=ings.get(ing)
        if not isinstance(e,dict) or key not in e:continue
        if (str(ing).lower().strip(),chain,str(e[key].get('item_code','')).strip()) in quarantine:
            del e[key]; changed=True
            if not any(k!='ingredient_name' for k in e):del ings[ing]
    if changed:
        m=(data.get('metadata',{}).get('chains') or {}).get(key)
        if isinstance(m,dict):m['priced_count']=sum(1 for e in ings.values() if isinstance(e,dict) and key in e)
    return changed

def shard_publish(indirs):
    """Merge fetched shard output dirs into the repo's shards/ and rebuild shards/index.json. A failed store keeps
    its previous dated shard, marked failed in the index; a store with no shard at all is recorded as failed only.
    Quarantine is enforced across both fresh and preserved shards, and removed/excluded stores are pruned."""
    results={}
    quarantine=fp.load_quarantine(str(ROOT/'quarantine.json'))
    cat=read(ROOT/'stores.json'); config=read(ROOT/'store_config.json')
    allowed=set(national_stores(cat,config)) if (cat and config and cat.get('stores')) else None
    for d in indirs:
        d=Path(d)
        rj=d/'results.json'
        if rj.exists():results.update((read(rj) or {}).get('results',{}))
        for f in sorted(d.glob('*.json')):
            if f.name=='results.json':continue
            data=read(f)
            if not data or str(data.get('metadata',{}).get('version'))!='3':continue
            keys=[k for k in data.get('metadata',{}).get('chains',{})]
            if len(keys)!=1:continue
            key=keys[0]
            if allowed is not None and key not in allowed:continue
            if quarantine:_apply_quarantine_to_shard(data,key,quarantine)
            dest=ROOT/'shards'/shard_filename(key);dest.parent.mkdir(parents=True,exist_ok=True)
            fp.atomic_write(str(dest),data)
    index={'version':'1','checked_at':datetime.now(timezone.utc).isoformat(),'stores':{}}
    sdir=ROOT/'shards'
    sdir.mkdir(parents=True,exist_ok=True)
    if sdir.exists():
        for f in sorted(sdir.glob('*.json')):
            if f.name=='index.json':continue
            data=read(f)
            if not data:continue
            chains=data.get('metadata',{}).get('chains',{})
            if len(chains)!=1:continue
            key,m=next(iter(chains.items()))
            if allowed is not None and key not in allowed:
                f.unlink(missing_ok=True)
                continue
            if quarantine and _apply_quarantine_to_shard(data,key,quarantine):
                fp.atomic_write(str(f),data)
                m=data['metadata']['chains'][key]
            index['stores'][key]={'status':'ok','published_at':m.get('published_at'),'retrieved_at':m.get('retrieved_at'),'priced_count':m.get('priced_count'),'path':'shards/'+f.name,'bytes':f.stat().st_size}
    for key,r in results.items():
        if r['status']=='ok':continue
        if allowed is not None and key not in allowed:continue
        if key in index['stores']:
            index['stores'][key].update(status='failed',reason=r.get('reason'),note='last refresh failed; keeping the dated snapshot')
        else:
            index['stores'][key]={'status':'failed','reason':r.get('reason')}
    fp.atomic_write(str(sdir/'index.json'),index)
    print('shard index:',len(index['stores']),'stores,',sum(1 for v in index['stores'].values() if v['status']=='ok'),'ok')


if __name__=='__main__':
    ap=argparse.ArgumentParser();ap.add_argument('--worker',nargs='+');ap.add_argument('--directory-worker',nargs=2);ap.add_argument('--catalog',action='store_true');ap.add_argument('--cached-catalog',action='store_true');ap.add_argument('--stores')
    ap.add_argument('--shard-plan',action='store_true');ap.add_argument('--shard-out');ap.add_argument('--shard-publish',nargs='+');ap.add_argument('--shards');ap.add_argument('--workers',type=int);a=ap.parse_args()
    if a.directory_worker:
        chain,path=a.directory_worker;sf=get_stores(chain);fp.atomic_write(path,{'chain':next(c.model_dump() for c in list_chains() if c.slug==chain),'stores':[s.model_dump() for s in sf.stores]})
    elif a.worker:
        chain,sid,path=a.worker[:3];worker(chain,sid,path,promos='nopromos' not in a.worker[3:])
    elif a.catalog or a.cached_catalog:catalog(a.cached_catalog)
    elif a.shard_plan:
        print(json.dumps(shard_plan(a.shard_out),separators=(',',':')))
    elif a.shard_publish:shard_publish(a.shard_publish)
    elif a.shards is not None or a.shard_out:
        selected=a.shards.split(',') if a.shards else None
        sys.exit(run_shards(selected,a.workers or 6,a.shard_out or str(ROOT/'shards-out')))
    else:sys.exit(run(a.stores.split(',') if a.stores else None))
