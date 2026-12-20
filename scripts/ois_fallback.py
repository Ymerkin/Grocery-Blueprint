#!/usr/bin/env python3
"""Optional, disabled-by-default OpenIsraeliSupermarkets fallback adapter for Carrefour and Hatzi Hinam.

- OFF by default (requires OIS_FALLBACK_ENABLED=1 AND explicit pilot store approval).
- Reads OIS_API_TOKEN from environment only; never logs, persists, or passes tokens in URLs.
- Only allows pilot chains ('carrefour', 'hatzi-hinam'). Never touches Het Cohen, Mahsanei Hashuk,
  Victory, City Market, or unrelated chains.
- Normalizes records into israeli_prices.PriceItem / FileRef so they pass through the EXACT same
  barcode, name, pack (including Part 2 generic 1-unit fix), quarantine, and drained-capacity checks.
- Precedence: a valid direct snapshot wins at equal or newer underlying retailer feed timestamp.
- Attribution: Open Israeli Supermarkets (https://www.openisraelisupermarkets.co.il).
"""
from __future__ import annotations

import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable

from israeli_prices import FileRef, FileType, PriceItem

DEFAULT_BASE_URL = "https://data.openisraelisupermarkets.co.il"
PILOT_CHAINS = frozenset({"carrefour", "hatzi-hinam"})
EXCLUDED_FROM_FALLBACK = frozenset({"het-cohen", "mahsanei-hashuk", "victory", "city-market"})
SOURCE_ORIGIN = "openisraelisupermarkets"
SOURCE_ATTRIBUTION = "Open Israeli Supermarkets (https://www.openisraelisupermarkets.co.il)"
MAX_REQUESTS_DEFAULT = 60
TIMEOUT_SECONDS_DEFAULT = 15.0
MAX_RETRIES_DEFAULT = 2
MAX_RETRY_SLEEP_SECONDS = 5.0
PAGE_LIMIT_MAX = 100


class OISError(Exception):
    """Sanitized adapter error (never contains bearer tokens)."""


class MissingTokenError(OISError):
    """Raised when live API access is attempted without OIS_API_TOKEN."""


class RateLimitError(OISError):
    """Raised when the API keeps returning HTTP 429 after bounded retries."""


def is_enabled(env: dict[str, str] | None = None) -> bool:
    e = os.environ if env is None else env
    return str(e.get("OIS_FALLBACK_ENABLED", "")).strip().lower() in {"1", "true", "yes"}


def _sanitize_error(msg: str, token: str | None) -> str:
    s = str(msg or "")
    if token:
        s = s.replace(token, "[REDACTED]")
    return re.sub(r"Bearer\s+[A-Za-z0-9._~+/=-]+", "Bearer [REDACTED]", s, flags=re.I)


def parse_timestamp(val: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp requiring timezone awareness (or assuming UTC only when Z present)."""
    if not val or not isinstance(val, str):
        return None
    raw = val.strip()
    if not re.search(r"(Z|[+-]\d\d:\d\d)$", raw):
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc) if dt.tzinfo else None
    except ValueError:
        return None


def should_use_fallback(direct_meta: dict[str, Any] | None, fallback_published_at: str | None) -> tuple[bool, str]:
    """Decide whether a fallback snapshot may replace/fill a branch's direct snapshot.

    Rules:
    - Fallback MUST have a valid timezone-aware underlying retailer feed timestamp.
    - Valid direct snapshot at equal or newer source timestamp ALWAYS wins.
    - Direct failure / missing / unreadable / strictly older source timestamp allows fallback.
    """
    fb_dt = parse_timestamp(fallback_published_at)
    if fb_dt is None:
        return False, "fallback missing valid timezone-aware feed timestamp"
    if not direct_meta or not isinstance(direct_meta, dict):
        return True, "no direct snapshot available"
    d_count = int(direct_meta.get("item_count") or direct_meta.get("priced_count") or 0)
    if d_count <= 0:
        return True, "direct snapshot empty"
    d_dt = parse_timestamp(direct_meta.get("published_at"))
    if d_dt is None:
        return True, "direct snapshot missing valid timestamp"
    if d_dt >= fb_dt:
        return False, "direct snapshot is equal or newer"
    return True, "fallback source timestamp is newer than direct"


def verify_branch_identity(
    chain: str,
    store_id: str,
    sub_chain_code: str | None,
    candidate_stores: list[dict[str, Any]],
) -> dict[str, Any]:
    """Confirm exactly one upstream store matches (chain, store_id, optional sub_chain_code).

    Never guesses by branch name or substitutes a different branch.
    """
    if chain not in PILOT_CHAINS:
        raise OISError(f"chain {chain!r} is not approved for OpenIsraeliSupermarkets fallback")
    sid_norm = str(store_id or "").strip()
    if not sid_norm.isdigit():
        raise OISError(f"invalid store_id {store_id!r}")
    sid_int = sid_norm.lstrip("0") or "0"
    matches = []
    for s in candidate_stores:
        c_num = str(s.get("storeNumber", "")).strip()
        if not c_num.isdigit():
            continue
        if (c_num.lstrip("0") or "0") != sid_int:
            continue
        if sub_chain_code is not None:
            sc = str(s.get("subChainCode", "")).strip()
            if sc and (sc.lstrip("0") or "0") != (str(sub_chain_code).strip().lstrip("0") or "0"):
                continue
        matches.append(s)
    if not matches:
        raise OISError(f"no upstream branch matched {chain}::{sid_norm}")
    if len(matches) > 1:
        raise OISError(f"ambiguous branch match ({len(matches)} stores) for {chain}::{sid_norm}")
    return matches[0]


class BoundedOISClient:
    """Minimal, bounded, token-authenticated HTTP client for the hosted OpenIsraeliSupermarkets API."""

    def __init__(
        self,
        token: str | None = None,
        base_url: str = DEFAULT_BASE_URL,
        max_requests: int = MAX_REQUESTS_DEFAULT,
        timeout_seconds: float = TIMEOUT_SECONDS_DEFAULT,
        max_retries: int = MAX_RETRIES_DEFAULT,
        opener: Callable[..., Any] | None = None,
        sleeper: Callable[[float], None] = time.sleep,
    ):
        self._token = (token if token is not None else os.environ.get("OIS_API_TOKEN", "")).strip()
        self.base_url = base_url.rstrip("/")
        self.max_requests = max(1, int(max_requests))
        self.timeout_seconds = float(timeout_seconds)
        self.max_retries = max(0, int(max_retries))
        self._opener = opener or urllib.request.urlopen
        self._sleeper = sleeper
        self.requests_used = 0

    def get_json(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self._token:
            raise MissingTokenError("OIS_API_TOKEN is not set in the environment")
        query = urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v is not None})
        url = f"{self.base_url}{path}" + (f"?{query}" if query else "")
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/json",
            "User-Agent": "GroceryBlueprint-Fallback/1.0 (noncommercial)",
        }
        last_err: Exception | None = None
        for attempt in range(self.max_retries + 1):
            if self.requests_used >= self.max_requests:
                raise OISError(f"request budget exceeded ({self.max_requests})")
            self.requests_used += 1
            req = urllib.request.Request(url, headers=headers, method="GET")
            try:
                with self._opener(req, timeout=self.timeout_seconds) as resp:
                    raw = resp.read()
                data = json.loads(raw.decode("utf-8"))
                if not isinstance(data, dict):
                    raise OISError("malformed JSON payload: expected object")
                return data
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    last_err = RateLimitError("HTTP 429 rate limited by OpenIsraeliSupermarkets API")
                    if attempt < self.max_retries:
                        ra = e.headers.get("Retry-After") if e.headers else None
                        try:
                            wait = min(float(ra), MAX_RETRY_SLEEP_SECONDS) if ra else min(0.5 * (2 ** attempt), MAX_RETRY_SLEEP_SECONDS)
                        except ValueError:
                            wait = 1.0
                        self._sleeper(max(0.0, wait))
                        continue
                    raise last_err
                if e.code in (401, 403):
                    raise OISError(f"API authorization rejected (HTTP {e.code})")
                raise OISError(f"API HTTP error {e.code}")
            except (TimeoutError, urllib.error.URLError) as e:
                last_err = OISError(_sanitize_error(f"API request failed: {e}", self._token))
                if attempt < self.max_retries:
                    self._sleeper(min(0.5 * (2 ** attempt), MAX_RETRY_SLEEP_SECONDS))
                    continue
                raise last_err
            except (UnicodeDecodeError, json.JSONDecodeError) as e:
                raise OISError(_sanitize_error(f"malformed API JSON: {e}", self._token))
        raise last_err or OISError("API request failed")


def fetch_paginated_products(
    client: BoundedOISClient,
    query: str,
    store_id: str,
    chain_id: str,
    limit: int = PAGE_LIMIT_MAX,
    max_pages: int = 10,
) -> list[dict[str, Any]]:
    """Bounded offset-pagination over GET /products/search (max limit 100)."""
    limit = max(1, min(int(limit), PAGE_LIMIT_MAX))
    items: list[dict[str, Any]] = []
    offset = 0
    seen_offsets: set[int] = set()
    for _ in range(max_pages):
        if offset in seen_offsets:
            break
        seen_offsets.add(offset)
        page = client.get_json(
            "/products/search",
            {"query": query, "store_id": store_id, "chain_id": chain_id, "active": "true", "limit": limit, "offset": offset},
        )
        rows = page.get("items")
        if not isinstance(rows, list):
            raise OISError("malformed products page: missing items list")
        items.extend(rows)
        if not page.get("has_more"):
            break
        nxt = page.get("next_offset")
        if not isinstance(nxt, int) or nxt <= offset:
            break
        offset = nxt
    return items


def _to_decimal(val: Any) -> Decimal | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        d = Decimal(str(val))
        if not d.is_finite():
            return None
        return d
    except (InvalidOperation, ValueError):
        return None


def normalize_ois_payload(payload: dict[str, Any], chain: str, store_id: str) -> dict[str, Any]:
    """Normalize an OpenIsraeliSupermarkets branch payload (live or local fixture) into a feed dict
    compatible with sync_stores.prices_for_store.

    Rejects incomplete or malformed payloads instead of returning partial/empty data.
    """
    if chain not in PILOT_CHAINS:
        raise OISError(f"chain {chain!r} is not allowed for OpenIsraeliSupermarkets fallback")
    if not isinstance(payload, dict):
        raise OISError("malformed payload: expected object")
    rows = payload.get("items")
    if not isinstance(rows, list) or not rows:
        raise OISError("empty or missing items list in fallback payload")

    pub_str = payload.get("source_published_at") or payload.get("published_at")
    pub_dt = parse_timestamp(pub_str)
    if pub_dt is None:
        raise OISError("fallback payload missing valid timezone-aware source feed timestamp")

    up_store_id = str(payload.get("store_id") or "").strip()
    if not up_store_id.isdigit() or (up_store_id.lstrip("0") or "0") != (str(store_id).lstrip("0") or "0"):
        raise OISError(f"fallback store_id {up_store_id!r} does not match requested {store_id!r}")

    items: list[PriceItem] = []
    for row in rows:
        if not isinstance(row, dict):
            raise OISError("malformed item row in fallback payload")
        code = str(row.get("item_code") or row.get("productBarcode") or row.get("internalBarcode") or "").strip()
        name = str(row.get("name") or row.get("productName") or "").strip()
        price = _to_decimal(row.get("price"))
        if not code or not name or price is None:
            raise OISError("incomplete item row (missing code, name, or finite price)")
        qty = _to_decimal(row.get("quantity") if "quantity" in row else row.get("productQuantity"))
        item_upd = parse_timestamp(row.get("price_update_time") or row.get("lastUpdated"))
        items.append(
            PriceItem(
                item_code=code,
                name=name,
                price=price,
                manufacturer=(row.get("manufacturer") or row.get("manufacturerOrImporterName") or None),
                quantity=qty,
                unit_qty=row.get("unit_qty") or row.get("productQuantityMeasure") or None,
                unit_of_measure=row.get("unit_of_measure") or row.get("unitOfMeasure") or None,
                is_weighted=bool(row.get("is_weighted") if "is_weighted" in row else row.get("isWeighted", False)),
                price_update_time=item_upd,
            )
        )

    source_file = str(payload.get("source_file") or f"ois-{chain}-{store_id}").strip()
    source_url = str(payload.get("source_url") or DEFAULT_BASE_URL).strip()
    # Keep promotions strictly honest: missing promo data is 'unavailable', NEVER proof of no deals.
    raw_promos = payload.get("promotions")
    if isinstance(raw_promos, dict) and raw_promos.get("status") == "ok" and isinstance(raw_promos.get("offers"), list):
        promo_block = dict(raw_promos, priceOrigin=SOURCE_ORIGIN, sourceAttribution=SOURCE_ATTRIBUTION)
    else:
        promo_block = {
            "status": "unavailable",
            "reason": "OpenIsraeliSupermarkets fallback payload did not include verified branch PromoFull data",
            "offers": [],
            "priceOrigin": SOURCE_ORIGIN,
        }

    ref = FileRef(
        chain=chain,
        name=source_file,
        file_type=FileType.PRICE_FULL,
        url=source_url,
        store_id=str(store_id),
        published_at=pub_dt,
    )
    return {
        "ref": ref,
        "items": items,
        "sha256": str(payload.get("sha256") or ""),
        "retrieved_at": datetime.now(timezone.utc).isoformat(),
        "price_origin": SOURCE_ORIGIN,
        "source_attribution": SOURCE_ATTRIBUTION,
        "promotions": promo_block,
    }


def annotate_fallback_data(data: dict[str, Any], store_key: str, promo_block: dict[str, Any] | None = None) -> dict[str, Any]:
    """Attach explicit OpenIsraeliSupermarkets provenance metadata without altering prices or timestamps."""
    meta = data.get("metadata", {}).get("chains", {}).get(store_key)
    if isinstance(meta, dict):
        meta["priceOrigin"] = SOURCE_ORIGIN
        meta["sourceAttribution"] = SOURCE_ATTRIBUTION
    for entry in (data.get("ingredients") or {}).values():
        if isinstance(entry, dict) and store_key in entry:
            entry[store_key]["priceOrigin"] = SOURCE_ORIGIN
            entry[store_key]["sourceAttribution"] = SOURCE_ATTRIBUTION
    if promo_block is not None:
        data.setdefault("promotions", {})[store_key] = promo_block
    return data


def load_fixture_payload(fixtures_dir: Path | str, chain: str, store_id: str) -> dict[str, Any]:
    """Load a clearly-labeled local fixture JSON for offline adapter tests."""
    p = Path(fixtures_dir) / f"{chain}--{str(store_id).zfill(3)}.json"
    if not p.exists():
        raise OISError(f"fallback fixture not found: {p.name}")
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise OISError(f"malformed fallback fixture: {e}")
