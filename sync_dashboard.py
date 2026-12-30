import json
import csv
import os
import time
from datetime import datetime, timedelta, timezone
import requests
from requests.auth import HTTPBasicAuth

import config
from amazon_api import fetch_amazon_all_orders, get_order_items_details, fetch_order_finances
from shiprocket_api import _get_api_token, fetch_channel_shipments
from logger import get_logger
from freight_db import FreightDB
from order_db import OrderDB
from spapi_bulk import (
    SpApiBulkUnavailable,
    fetch_fee_estimates,
    fetch_financial_events_range,
)

logger = get_logger(__name__)

DATA_FILE = "server/dashboard_data.json"
COSTS_FILE = "product_costs.csv"

def load_product_costs():
    """Load {sku: cost price} from product_costs.csv.

    Headers are matched ignoring case and spacing, and the cost column may be
    called "Cost" or "Cost Price": the file is exported by hand from a
    spreadsheet, and a header mismatch would silently price every product at 0.
    """
    costs = {}
    if not os.path.exists(COSTS_FILE):
        return costs

    rows = 0
    # utf-8-sig: spreadsheet exports often start with a BOM, which would
    # otherwise become part of the first header name.
    with open(COSTS_FILE, mode='r', encoding='utf-8-sig') as f:
        for raw_row in csv.DictReader(f):
            rows += 1
            row = {str(k).strip().lower().replace(' ', '_'): v for k, v in raw_row.items()}
            sku = (row.get('sku') or '').strip()
            try:
                cost = float(row.get('cost_price') or row.get('cost'))
            except (TypeError, ValueError):
                continue
            if sku:
                costs[sku] = cost

    if rows and not costs:
        logger.warning(
            f"⚠️ {COSTS_FILE} has {rows} row(s) but no usable costs, so profit will ignore "
            "product cost. Expected columns: SKU and Cost."
        )
    return costs

def load_freight_costs():
    db = FreightDB()
    freight = db.get_all_freight_costs()
    return freight

def load_sync_state():
    if os.path.exists(config.STATE_FILE_PATH):
        with open(config.STATE_FILE_PATH, "r") as f:
            try:
                return json.load(f)
            except Exception as e:
                logger.warning(f"⚠️ Could not parse sync state file {config.STATE_FILE_PATH}: {e}")
    return {}

def fetch_api_freight_costs(sync_state, db_freight):
    """
    Fetch actual billed freight costs from Shiprocket API for orders
    not covered by the SQLite DB. Uses the orders/show endpoint or search
    endpoint and inserts results into the DB.
    """
    email = os.getenv('SHIPROCKET_EMAIL')
    password = os.getenv('SHIPROCKET_PASSWORD')
    if not email or not password:
        logger.warning("⚠️ Shiprocket credentials missing, skipping API freight fetch")
        return {}

    db = FreightDB()

    # Identify orders that need API lookup
    orders_needing_freight = []
    for entry in sync_state.get("orders", []):
        sr_id = entry.get("shiprocket_order_id")
        amz_id = str(entry.get("amazon_order_id", ""))
        awb = entry.get("awb_number")

        if not sr_id:
            continue

        # Check if already in our dict from DB
        if amz_id and amz_id in db_freight:
            continue
        if awb and awb in db_freight:
            continue

        orders_needing_freight.append(entry)

    if not orders_needing_freight:
        logger.info("✅ All orders have freight data from DB, no API calls needed.")
        return {}

    logger.info(f"📡 Fetching freight from Shiprocket API for {len(orders_needing_freight)} orders missing DB data...")

    try:
        token = _get_api_token(email, password)
    except Exception as e:
        logger.error(f"❌ Shiprocket auth error: {e}")
        return {}
    if not token:
        logger.error("❌ Shiprocket auth failed for freight fetch")
        return {}

    headers = {"Authorization": f"Bearer {token}"}
    api_freight = {}
    fetched = 0

    for entry in orders_needing_freight:
        sr_id = str(entry["shiprocket_order_id"])
        amz_id = str(entry.get("amazon_order_id", ""))
        awb = entry.get("awb_number", "")

        if amz_id == "":
            amz_id = None
        if awb == "":
            awb = None

        data = None
        real_sr_id = None

        try:
            if sr_id.startswith((config.WOO_STATE_PREFIX, config.THIRAL_STATE_PREFIX)) and amz_id:
                # Search by channel order id (Thiral ids carry a THIRAL_ prefix
                # that Shiprocket does not know about)
                resp = requests.get(
                    f"{config.SHIPROCKET_API_BASE}/orders",
                    params={"search": amz_id.removeprefix(config.THIRAL_STATE_PREFIX)},
                    headers=headers,
                    timeout=15
                )
                if resp.status_code == 200:
                    results = resp.json().get("data", [])
                    # Search spans every channel and Woo order numbers repeat
                    # across stores, so only accept this store's own order.
                    want_channel = (config.THIRAL_CHANNEL_NAME
                                    if sr_id.startswith(config.THIRAL_STATE_PREFIX)
                                    else config.WOO_CHANNEL_NAME)
                    results = [r for r in results if r.get("channel_name") == want_channel] or \
                              [r for r in results if not r.get("channel_name")]
                    if results:
                        data = results[0]
                        real_sr_id = str(data.get("id"))
            elif sr_id.isdigit():
                real_sr_id = sr_id
                resp = requests.get(
                    f"{config.SHIPROCKET_API_BASE}/orders/show/{sr_id}",
                    headers=headers,
                    timeout=15
                )
                if resp.status_code == 200:
                    data = resp.json().get("data", {})

            if data:
                awb_data = data.get("awb_data") or {}
                charges = awb_data.get("charges") or {}
                freight_val = charges.get("freight_charges") or charges.get("billing_amount")
                zone = charges.get("zone")
                cw = awb_data.get("charged_weight")

                if freight_val:
                    cost = float(freight_val)
                else:
                    status_str = str(data.get("status", "")).upper()
                    status_code = data.get("status_code")
                    if status_str == "CANCELED" or status_code == 5:
                        cost = 0.0
                    else:
                        cost = None

                if cost is not None:
                    # Insert to DB permanently
                    db.insert_freight(
                        channel_order_id=amz_id,
                        shiprocket_order_id=real_sr_id,
                        awb_number=awb,
                        freight_amount=cost,
                        charged_weight=cw,
                        zone=zone,
                        source='api'
                    )
                    # Add to our local dict for this run
                    if amz_id:
                        api_freight[amz_id] = cost
                    if awb:
                        api_freight[awb] = cost
                    fetched += 1
                    logger.debug(f"  💰 SR#{real_sr_id} ({amz_id}) → ₹{cost}")
            else:
                logger.debug(f"  ⚠️ Could not fetch data for SR#{sr_id} / AMZ#{amz_id}")
        except Exception as e:
            logger.debug(f"  ⚠️ Error for SR#{sr_id}: {e}")

        time.sleep(0.3)  # Gentle rate limiting

    logger.info(f"✅ Fetched freight for {fetched}/{len(orders_needing_freight)} orders from Shiprocket API.")
    return api_freight

def _sync_thiral_freight() -> dict:
    """Record what Shiprocket charged for recent Thiral orders.

    Only some Thiral orders go through Shiprocket, and not all of those are
    shipped with sync_awb.py, so sync_state.json (which drives
    fetch_api_freight_costs) cannot tell which ones did. Ask Shiprocket.

    Returns {order_id: freight}. Orders cancelled on Shiprocket map to 0: they
    were sent another way, and any freight recorded earlier was never billed.
    Raises if Shiprocket cannot be read.
    """
    db = FreightDB()
    known = db.get_freight_maps()["by_order_id"]
    shipments = fetch_channel_shipments(
        os.getenv("SHIPROCKET_EMAIL"), os.getenv("SHIPROCKET_PASSWORD"),
        config.THIRAL_CHANNEL_NAME, config.THIRAL_FREIGHT_LOOKBACK_DAYS,
    )

    freight = {}
    for s in shipments:
        if s["cancelled"] or not s["awb_number"] or not s["freight"]:
            continue
        order_id = config.label_order_id(config.THIRAL_CHANNEL_NAME, s["order_number"])
        freight[order_id] = s["freight"]
        db.insert_freight(
            channel_order_id=order_id, shiprocket_order_id=s["shiprocket_order_id"],
            awb_number=s["awb_number"], freight_amount=s["freight"],
            charged_weight=s["charged_weight"], zone=s["zone"], source="api",
        )

    for s in shipments:
        order_id = config.label_order_id(config.THIRAL_CHANNEL_NAME, s["order_number"])
        if s["cancelled"] and order_id not in freight and known.get(order_id):
            freight[order_id] = 0.0
            db.insert_freight(
                channel_order_id=order_id, shiprocket_order_id=s["shiprocket_order_id"],
                awb_number=None, freight_amount=0.0, source="api",
            )

    logger.info(f"🚚 Thiral: {sum(1 for v in freight.values() if v)} recent order(s) shipped through Shiprocket.")
    return freight

def fetch_woocommerce_orders(days_back: int = config.INITIAL_SYNC_DAYS, modified_after: str = None,
                             env_prefix: str = "") -> list:
    """Fetch orders from a WooCommerce REST API.

    env_prefix selects the store: "" reads WOOCOMMERCE_* (Liriya) and
    "THIRAL_" reads THIRAL_WOOCOMMERCE_*.

    Raises on any failure (missing credentials or HTTP/network error) so
    callers can distinguish "fetch failed" from "no new orders".
    """
    store_url = os.getenv(f'{env_prefix}WOOCOMMERCE_STORE_URL')
    url = f"{store_url}/wp-json/wc/v3/orders"
    ck = os.getenv(f'{env_prefix}WOOCOMMERCE_CONSUMER_KEY')
    cs = os.getenv(f'{env_prefix}WOOCOMMERCE_CONSUMER_SECRET')
    if not store_url or not ck or not cs:
        raise ValueError(f"WooCommerce credentials ({env_prefix}WOOCOMMERCE_*) missing in .env")

    params = {
        "per_page": 100
    }

    if modified_after:
        params["modified_after"] = modified_after
        logger.info(f"📡 Fetching WooCommerce orders modified after {modified_after}...")
    else:
        after_date = (datetime.now() - timedelta(days=days_back)).isoformat()
        params["after"] = after_date
        logger.info("📡 Fetching WooCommerce orders...")

    orders = []
    page = 1
    while True:
        params["page"] = page
        response = requests.get(url, auth=HTTPBasicAuth(ck, cs), params=params.copy(), timeout=15)
        response.raise_for_status()
        batch = response.json()
        if not batch:
            break
        orders.extend(batch)
        page += 1
        if len(batch) < 100:
            break

    logger.info(f"📦 Fetched {len(orders)} WooCommerce orders.")
    return orders

def _finances_fetched(finances) -> bool:
    """True if real financial data was already fetched for this order.

    New records carry an explicit 'fetched' flag (True even for genuinely
    zero-fee orders, so they are not re-fetched every run). Legacy records
    lack the flag; for those fall back to the old heuristic that nonzero
    fees imply a completed fetch.
    """
    if not finances:
        return False
    fees = finances.get('fees', finances.get('total_amazon_fees', 0.0))
    return bool(finances.get('fetched', fees != 0.0))

def _bulk_finances_for_delta(order_db, delta_orders) -> dict:
    """Sweep financialEvents once for the delta's date span.

    Returns {order_id: {"fees", "refunds", "fetched"}} for orders Amazon has
    posted events against, or {} if the sweep is disabled or unavailable. An
    absent order is not an assertion of zero fees -- callers fall back to the
    per-order path for anything missing.

    The window starts at the earliest purchase date in the delta (bounded by
    BULK_FINANCES_LOOKBACK_DAYS) because financial events post days after the
    order, so a window keyed to the delta watermark alone would miss them.
    """
    if not config.USE_SPAPI_BULK_FINANCES or not delta_orders:
        return {}

    floor_dt = datetime.now(timezone.utc) - timedelta(
        days=config.BULK_FINANCES_LOOKBACK_DAYS
    )
    floor_iso = floor_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    # Earliest created_at in the delta, clamped to the lookback floor.
    created_dates = [
        o["created_at"] for o in delta_orders if o.get("created_at")
    ]
    posted_after = max(min(created_dates), floor_iso) if created_dates else floor_iso

    try:
        return fetch_financial_events_range(posted_after)
    except SpApiBulkUnavailable as e:
        logger.info(f"ℹ️ Bulk finances sweep unavailable ({e}). Using per-order fetch.")
    except Exception as e:
        logger.warning(
            f"⚠️ Bulk finances sweep failed ({type(e).__name__}). Using per-order fetch."
        )
    return {}


def _orders_needing_fee_estimates(cached_orders) -> list:
    """Amazon orders whose real fees have not posted, so fees must be estimated."""
    pending = []
    for order in cached_orders:
        if order['platform'] != config.AMAZON_PLATFORM_KEY:
            continue
        if order['status'] == 'Canceled' or not order['items']:
            continue
        if _finances_fetched(order['finances'] or {}):
            continue
        pending.append(order)
    return pending


def _reference_unit_prices(orders) -> dict:
    """Pick one reference unit price per SKU to request a fee estimate at.

    Amazon prices fees per unit, but a SKU can appear at different prices across
    orders (discounts, price changes). Requesting every distinct price would
    collide in the batch response, which is keyed by SKU. Instead take the
    highest unit price seen and scale results down per order in
    _estimate_order_fees. Fees in India are predominantly percentage-based, so
    linear scaling is a close approximation -- and results stay flagged as
    estimates either way.
    """
    reference = {}
    for order in orders:
        for item in order['items']:
            sku = item.get('sku')
            quantity = int(item.get('quantity', 1)) or 1
            price = float(item.get('price', 0.0))
            if not sku or price <= 0:
                continue
            unit_price = price / quantity
            if unit_price > reference.get(sku, 0.0):
                reference[sku] = unit_price
    return reference


def _build_fee_estimate_map(cached_orders) -> dict:
    """Fetch real Amazon fee estimates for SKUs whose orders lack posted fees.

    Returns {sku: (reference_unit_price, fee_per_unit)}. Empty when disabled or
    unavailable, in which case callers keep using ESTIMATED_AMAZON_FEE_RATE.
    """
    if not config.USE_SPAPI_FEE_ESTIMATES:
        return {}

    pending = _orders_needing_fee_estimates(cached_orders)
    reference = _reference_unit_prices(pending)
    if not reference:
        return {}

    try:
        fees = fetch_fee_estimates(reference)
    except SpApiBulkUnavailable as e:
        logger.info(
            f"ℹ️ SP-API fee estimates unavailable ({e}). "
            f"Falling back to the flat {config.ESTIMATED_AMAZON_FEE_RATE:.0%} rate."
        )
        return {}
    except Exception as e:
        logger.warning(
            f"⚠️ SP-API fee estimates failed ({type(e).__name__}). "
            f"Falling back to the flat {config.ESTIMATED_AMAZON_FEE_RATE:.0%} rate."
        )
        return {}

    return {
        sku: (reference[sku], fee)
        for sku, fee in fees.items()
        if sku in reference and reference[sku] > 0
    }


def _estimate_order_fees(items, fee_estimates) -> float | None:
    """Estimate an order's total Amazon fees from per-SKU estimates.

    Scales each SKU's estimate from its reference price to this order's actual
    unit price. Returns None if any line item has no estimate, so the caller
    falls back to the flat rate for the whole order rather than mixing a real
    estimate with a guess.
    """
    if not fee_estimates:
        return None

    total = 0.0
    for item in items:
        sku = item.get('sku')
        entry = fee_estimates.get(sku)
        if not entry:
            return None
        reference_price, fee_per_unit = entry
        quantity = int(item.get('quantity', 1)) or 1
        price = float(item.get('price', 0.0))
        if price <= 0:
            return None
        unit_price = price / quantity
        total += fee_per_unit * (unit_price / reference_price) * quantity

    return round(total, 2)


def _build_awb_index(sync_state) -> dict:
    """Index sync_state entries by channel order id for O(1) AWB lookup.

    Keeps the first entry per id, matching the previous first-match scan.
    """
    index = {}
    for entry in sync_state.get("orders", []):
        key = entry.get("amazon_order_id")
        if key is not None and key not in index:
            index[key] = entry.get("awb_number")
    return index

def _lookup_ship_cost(freight_costs, awb_index, keys) -> float:
    """Resolve shipping cost: direct order-id keys first, then via the AWB
    recorded in sync_state for any of those keys."""
    for key in keys:
        if key in freight_costs:
            return freight_costs[key]
    for key in keys:
        awb = awb_index.get(key)
        if awb and awb in freight_costs:
            return freight_costs[awb]
    return 0.0

def _sync_amazon_to_db(order_db) -> None:
    """Phase 1a: fetch the Amazon order delta and upsert it into the cache DB.

    Advances the Amazon watermark only if the fetch succeeded AND every order
    in the delta was processed. If any order fails, the watermark stays put and
    the whole delta is refetched next run (upserts are idempotent).
    Raises if the fetch itself fails.
    """
    last_synced = order_db.get_last_synced_timestamp("amazon")
    # Capture the new watermark BEFORE fetching so orders updated while this
    # run is in flight are still picked up by the next sync.
    new_timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    if last_synced:
        amazon_orders_delta = fetch_amazon_all_orders(last_updated_after=last_synced)
    else:
        amazon_orders_delta = fetch_amazon_all_orders(days_back=config.INITIAL_SYNC_DAYS)

    logger.info(f"📦 Found {len(amazon_orders_delta)} Amazon orders to update.")

    # One date-ranged sweep up front; each order it covers skips a 2s-throttled
    # per-order finances call below.
    bulk_finances = _bulk_finances_for_delta(order_db, amazon_orders_delta)

    failed_order_ids = []
    for order in amazon_orders_delta:
        amz_id = order['amazon_order_id']
        try:
            status = order['status']
            created_at = order['created_at']
            updated_at = order.get('updated_at', created_at)

            existing_order = order_db.get_order(amz_id)

            items = existing_order['items'] if existing_order else None
            if not items:
                items = get_order_items_details(amz_id)
            if not items:
                raise ValueError("no order items returned by SP-API")

            is_cancelled = status == 'Canceled'
            finances = existing_order['finances'] if existing_order else None

            # Fetch finances if shipped and not previously fetched. The stored
            # 'fetched' flag distinguishes genuinely-zero-fee orders from
            # never-fetched ones, so zeros are not re-fetched every run.
            if not is_cancelled and not _finances_fetched(finances):
                swept = bulk_finances.get(amz_id)
                if swept is not None:
                    # Covered by the bulk sweep: no per-order call, no sleep.
                    finances = dict(swept)
                else:
                    time.sleep(2)  # 0.5 req/s limit
                    finances = fetch_order_finances(amz_id)

            if finances is None:
                finances = {}
            if 'total' in order:
                finances['total'] = order['total']

            order_db.upsert_order(
                order_id=amz_id,
                platform=config.AMAZON_PLATFORM_KEY,
                status=status,
                created_at=created_at,
                updated_at=updated_at,
                items=items,
                finances=finances
            )
        except Exception as e:
            logger.error(f"❌ Failed to process Amazon order {amz_id}: {e}")
            failed_order_ids.append(amz_id)

    if failed_order_ids:
        logger.error(
            f"⚠️ {len(failed_order_ids)} Amazon order(s) failed to process: {failed_order_ids}. "
            "Amazon watermark NOT advanced; the delta will be refetched next run."
        )
    else:
        order_db.set_last_synced_timestamp(new_timestamp, "amazon")

def _sync_woocommerce_to_db(order_db, platform_key: str = None, watermark: str = "woocommerce",
                            id_prefix: str = "", env_prefix: str = "") -> None:
    """Phase 1b: fetch the WooCommerce order delta and upsert it into the cache DB.

    Same watermark rules as _sync_amazon_to_db. Raises if the fetch fails.

    The defaults sync Liriya. For another store pass its platform_key,
    watermark name, id_prefix (stored order ids become "<prefix><woo id>" so
    they cannot collide with another store's order numbers) and env_prefix.
    """
    platform_key = platform_key or config.WOO_PLATFORM_KEY
    last_synced = order_db.get_last_synced_timestamp(watermark)
    new_timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Only pass env_prefix when set, so the Liriya call shape is unchanged.
    extra = {"env_prefix": env_prefix} if env_prefix else {}
    if last_synced:
        woo_orders_delta = fetch_woocommerce_orders(modified_after=last_synced, **extra)
    else:
        woo_orders_delta = fetch_woocommerce_orders(days_back=config.INITIAL_SYNC_DAYS, **extra)

    logger.info(f"📦 Found {len(woo_orders_delta)} WooCommerce orders to update.")

    failed_order_ids = []
    for woo_order in woo_orders_delta:
        woo_id = f"{id_prefix}{woo_order.get('id')}"
        try:
            status = woo_order.get("status")
            created_at = woo_order.get("date_created")  # ISO string
            updated_at = woo_order.get("date_modified") or created_at

            # Standardize WooCommerce statuses
            if status in ['completed', 'processing']:
                std_status = 'Shipped'
            elif status in ['cancelled', 'refunded', 'failed']:
                std_status = 'Canceled'
            else:
                std_status = 'Pending'

            line_items = woo_order.get("line_items", [])

            woo_finances = {
                "gateway": woo_order.get("payment_method_title", woo_order.get("payment_method", "Unknown"))
            }
            # Only store 'total' when WooCommerce actually sent one. Defaulting
            # it to "0.0" would win over the line-item fallback in
            # _normalize_woo_order() and silently zero the order's revenue.
            woo_total = woo_order.get("total")
            if woo_total is not None:
                woo_finances["total"] = woo_total

            order_db.upsert_order(
                order_id=woo_id,
                platform=platform_key,
                status=std_status,
                created_at=created_at,
                updated_at=updated_at,
                items=line_items,
                finances=woo_finances
            )
        except Exception as e:
            logger.error(f"❌ Failed to process WooCommerce order {woo_id}: {e}")
            failed_order_ids.append(woo_id)

    if failed_order_ids:
        logger.error(
            f"⚠️ {len(failed_order_ids)} WooCommerce order(s) failed to process: {failed_order_ids}. "
            "WooCommerce watermark NOT advanced; the delta will be refetched next run."
        )
    else:
        order_db.set_last_synced_timestamp(new_timestamp, watermark)

def _normalize_amazon_order(order, product_costs, freight_costs, awb_index,
                            fee_estimates=None) -> dict:
    """Convert a cached Amazon order row into the canonical order dict.

    fee_estimates is the optional {sku: (reference_price, fee_per_unit)} map from
    _build_fee_estimate_map. When an order's real fees have not posted, it is
    used in preference to the flat ESTIMATED_AMAZON_FEE_RATE. Either way the
    order is flagged fees_estimated=True.
    """
    amz_id = order['order_id']
    status = order['status']
    created_at = order['created_at']
    is_shipped = status == 'Shipped'
    is_cancelled = status == 'Canceled'

    canonical = {
        "id": amz_id,
        "platform_key": config.AMAZON_PLATFORM_KEY,
        "status": status,
        "date": created_at,
        # Buckets by the stored timestamp's date (UTC for Amazon purchase dates).
        "month_key": created_at[:7],
        "is_shipped": is_shipped,
        "is_cancelled": is_cancelled,
        "skip_details": False,
    }

    items = order['items']
    if not items:
        # No item details cached (order failed to fully sync). Count it in
        # order totals but skip all financial detail, as before.
        canonical["skip_details"] = True
        return canonical

    finances_safe = order['finances'] or {}
    if 'total' in finances_safe:
        sale_price = float(finances_safe['total'])
    else:
        sale_price = sum(i['price'] for i in items)
    product_cost = sum(product_costs.get(i['sku'], 0.0) * i['quantity'] for i in items)

    fees = 0.0
    refunds = 0.0
    fees_estimated = False
    if not is_cancelled:
        finances = order['finances'] or {}
        fees = abs(finances.get('fees', finances.get('total_amazon_fees', 0.0)))
        refunds = abs(finances.get('refunds', finances.get('total_refunds', 0.0)))
        if not _finances_fetched(finances) and sale_price > 0.0:
            # Real fees unavailable: estimate and flag it in the output. Prefer
            # Amazon's own per-SKU estimate over the flat rate when we have one.
            estimated = _estimate_order_fees(items, fee_estimates)
            fees = (estimated if estimated is not None
                    else round(sale_price * config.ESTIMATED_AMAZON_FEE_RATE, 2))
            fees_estimated = True
            canonical["fee_estimate_source"] = (
                "spapi" if estimated is not None else "flat_rate"
            )

    ship_cost = _lookup_ship_cost(freight_costs, awb_index, [amz_id])

    is_full_refund = False
    if is_cancelled:
        sale_price = 0.0
        product_cost = 0.0
        fees = 0.0
        ship_cost = 0.0
        profit = 0.0
    else:
        # A full refund means the inventory came back to the shelf (or never
        # left), so COGS is recovered (set to 0). A partial refund implies a
        # concession where the customer kept the item, so COGS remains.
        is_full_refund = refunds > 0 and refunds >= (sale_price - config.FULL_REFUND_TOLERANCE)
        if is_full_refund:
            product_cost = 0.0
        profit = sale_price - product_cost - fees - ship_cost - refunds

    norm_items = [
        {
            "sku": item.get('sku') or "UNKNOWN",
            "name": item['title'],
            "line_revenue": item['price'],
            "quantity": item['quantity'],
        }
        for item in items
    ]

    canonical.update({
        "sale_price": sale_price,
        "fees": fees,
        "refunds": refunds,
        "shipping_cost": ship_cost,
        "product_cost": product_cost,
        "profit": profit,
        "sku": items[0]['sku'] if items else "UNKNOWN",
        "product_name": items[0].get('title') if items else None,
        "fees_estimated": fees_estimated,
        "is_full_refund": is_full_refund,
        "items": norm_items,
        "num_items": max(len(items), 1),
    })
    return canonical

def _normalize_woo_order(order, product_costs, freight_costs, awb_index,
                         platform_key: str = None, state_prefix: str = None,
                         default_ship_cost: float = 0.0) -> dict:
    """Convert a cached WooCommerce order row into the canonical order dict.

    Defaults normalize Liriya; pass platform_key/state_prefix for another store.
    default_ship_cost is assumed when no freight is on record, and the order is
    then flagged shipping_estimated=True."""
    platform_key = platform_key or config.WOO_PLATFORM_KEY
    state_prefix = state_prefix or config.WOO_STATE_PREFIX
    woo_id = order['order_id']
    status = order['status']
    created_at = order['created_at']
    is_shipped = status == 'Shipped'
    is_cancelled = status == 'Canceled'

    line_items = order['items'] or []
    finances = order.get('finances') or {}

    # Use the full gross order total if we captured it, otherwise fallback to item sum.
    if 'total' in finances:
        sale_price = float(finances['total'])
    else:
        sale_price = sum(float(i.get('total', 0.0)) for i in line_items)
    product_cost = sum(product_costs.get(i.get("sku"), 0.0) * int(i.get("quantity", 1)) for i in line_items)

    # Payment gateway fee on WooCommerce payments
    fees = round(sale_price * config.PAYMENT_GATEWAY_FEE_RATE, 2) if not is_cancelled else 0.0

    ship_cost = _lookup_ship_cost(
        freight_costs, awb_index,
        [woo_id, f"{state_prefix}{woo_id}"]
    )
    shipping_estimated = not is_cancelled and not ship_cost and default_ship_cost > 0
    if shipping_estimated:
        ship_cost = default_ship_cost

    if is_cancelled:
        sale_price = 0.0
        product_cost = 0.0
        fees = 0.0
        ship_cost = 0.0
        profit = 0.0
    else:
        profit = sale_price - product_cost - fees - ship_cost

    norm_items = []
    for item in line_items:
        sku = item.get("sku")
        if not sku:
            continue
        qty = int(item.get("quantity", 1))
        price = float(item.get("price", 0.0))
        norm_items.append({
            "sku": sku,
            "name": item.get("name"),
            "line_revenue": price * qty,
            "quantity": qty,
        })

    return {
        "id": woo_id,
        "platform_key": platform_key,
        "status": status,
        "date": created_at,
        # Buckets by the stored timestamp's date.
        "month_key": created_at[:7],
        "is_shipped": is_shipped,
        "is_cancelled": is_cancelled,
        "skip_details": False,
        "sale_price": sale_price,
        "fees": fees,
        "refunds": 0.0,
        "shipping_cost": ship_cost,
        "product_cost": product_cost,
        "profit": profit,
        "sku": line_items[0].get("sku") if line_items else "UNKNOWN",
        "product_name": line_items[0].get("name") if line_items else None,
        "fees_estimated": False,
        "shipping_estimated": shipping_estimated,
        "is_full_refund": False,
        "items": norm_items,
        "num_items": max(len(line_items), 1),
    }

def sync_data():
    logger.info("🚀 Starting Combined Dashboard Sync...")

    product_costs = load_product_costs()
    freight_costs = load_freight_costs()
    sync_state = load_sync_state()

    # Augment freight data with Shiprocket API for orders not in CSV
    api_freight = fetch_api_freight_costs(sync_state, freight_costs)
    freight_costs.update(api_freight)
    logger.info(f"📊 Total freight entries: {len(freight_costs)} (CSV + API)")

    order_db = OrderDB()

    # ── Phase 1: refresh the local order cache from both platforms ──
    # A fetch failure raises; we log it, leave that platform's watermark
    # untouched, and still render the dashboard from cached data.
    try:
        _sync_amazon_to_db(order_db)
    except Exception as e:
        logger.error(f"❌ Amazon fetch failed ({e}). Watermark NOT advanced; rendering from cached data.")

    try:
        _sync_woocommerce_to_db(order_db)
    except Exception as e:
        logger.error(f"❌ WooCommerce fetch failed ({e}). Watermark NOT advanced; rendering from cached data.")

    # Thiral is optional: skipped silently until its credentials exist.
    thiral_enabled = config.thiral_configured()
    if thiral_enabled:
        try:
            _sync_woocommerce_to_db(
                order_db,
                platform_key=config.THIRAL_PLATFORM_KEY,
                watermark="woocommerce_thiral",
                id_prefix=config.THIRAL_STATE_PREFIX,
                env_prefix=config.THIRAL_ENV_PREFIX,
            )
        except Exception as e:
            logger.error(f"❌ Thiral WooCommerce fetch failed ({e}). Watermark NOT advanced; rendering from cached data.")
        try:
            freight_costs.update(_sync_thiral_freight())
        except Exception as e:
            logger.error(f"❌ Thiral freight lookup failed ({e}). Using recorded freight; other orders "
                         f"assume ₹{config.THIRAL_OFFLINE_COURIER_COST:.0f}.")
    else:
        logger.info("ℹ️  Thiral WooCommerce credentials not set; skipping Thiral sync.")

    # ── Phase 2: aggregate. Read the cache once, AFTER both platforms have
    # been upserted, so first-run orders from either platform appear in this
    # run's output. ──
    all_cached_orders = order_db.get_all_orders()
    awb_index = _build_awb_index(sync_state)

    # Real Amazon fee estimates for orders whose actual fees have not posted.
    fee_estimates = _build_fee_estimate_map(all_cached_orders)

    normalized_orders = [
        _normalize_amazon_order(o, product_costs, freight_costs, awb_index,
                                fee_estimates)
        for o in all_cached_orders if o['platform'] == config.AMAZON_PLATFORM_KEY
    ] + [
        _normalize_woo_order(o, product_costs, freight_costs, awb_index)
        for o in all_cached_orders if o['platform'] == config.WOO_PLATFORM_KEY
    ] + [
        _normalize_woo_order(o, product_costs, freight_costs, awb_index,
                             platform_key=config.THIRAL_PLATFORM_KEY,
                             state_prefix=config.THIRAL_STATE_PREFIX,
                             default_ship_cost=config.THIRAL_OFFLINE_COURIER_COST)
        for o in all_cached_orders if o['platform'] == config.THIRAL_PLATFORM_KEY
    ]

    platform_breakdown = {
        key: {"orders": 0, "shipped": 0, "cancelled": 0, "revenue": 0.0, "fees": 0.0,
              "shipping_cost": 0.0, "profit": 0.0, "cancellation_fees": 0.0}
        for key in (config.AMAZON_PLATFORM_KEY, config.WOO_PLATFORM_KEY)
    }
    # Thiral gets a row only once it is configured or has cached orders, so an
    # unused channel does not show an empty line on the dashboard.
    if thiral_enabled or any(o['platform'] == config.THIRAL_PLATFORM_KEY for o in all_cached_orders):
        platform_breakdown[config.THIRAL_PLATFORM_KEY] = {
            "orders": 0, "shipped": 0, "cancelled": 0, "revenue": 0.0, "fees": 0.0,
            "shipping_cost": 0.0, "profit": 0.0, "cancellation_fees": 0.0}
    monthly_data = {}
    products_data = {}
    orders_data = []

    for o in normalized_orders:
        pb = platform_breakdown[o["platform_key"]]
        pb["orders"] += 1
        if o["is_shipped"]:
            pb["shipped"] += 1
        elif o["is_cancelled"]:
            pb["cancelled"] += 1

        if o["skip_details"]:
            continue

        pb["revenue"] += o["sale_price"]
        pb["fees"] += o["fees"]
        pb["shipping_cost"] += o["shipping_cost"]
        pb["profit"] += o["profit"]
        if o["is_full_refund"]:
            pb["cancellation_fees"] += o["fees"]

        # Monthly aggregates (combined across platforms)
        month = monthly_data.setdefault(o["month_key"], {
            "month": o["month_key"], "revenue": 0, "profit": 0,
            "shipped": 0, "cancelled": 0, "shipping_cost": 0
        })
        month['revenue'] += o["sale_price"]
        month['profit'] += o["profit"]
        month['shipping_cost'] += o["shipping_cost"]
        if o["is_shipped"]:
            month['shipped'] += 1
        if o["is_cancelled"]:
            month['cancelled'] += 1

        # Product aggregates (combined across platforms)
        if not o["is_cancelled"]:
            for item in o["items"]:
                sku = item["sku"]
                product = products_data.setdefault(sku, {
                    "sku": sku, "name": item["name"], "units_sold": 0, "revenue": 0, "profit": 0
                })
                product['units_sold'] += item["quantity"]
                product['revenue'] += item["line_revenue"]
                item_cost = product_costs.get(sku, 0.0) * item["quantity"]
                item_profit = (item["line_revenue"] - item_cost
                               - (o["fees"] / o["num_items"])
                               - (o["shipping_cost"] / o["num_items"]))
                product['profit'] += item_profit

        orders_data.append({
            "amazon_order_id": o["id"],
            "platform": o["platform_key"],
            "date": o["date"],
            "status": o["status"],
            "sku": o["sku"],
            "sale_price": o["sale_price"],
            "product_cost": o["product_cost"],
            "amazon_fees": o["fees"],
            "shipping_cost": o["shipping_cost"],
            "refunds": o["refunds"],
            "profit": o["profit"],
            "fees_estimated": o["fees_estimated"],
            # "spapi" (Amazon's own estimate) or "flat_rate"; absent when fees
            # are the real posted values.
            "fee_estimate_source": o.get("fee_estimate_source"),
            # True when shipping_cost is an assumed average, not billed freight.
            "shipping_estimated": o.get("shipping_estimated", False),
        })

    # Combined summary totals
    total_orders = sum(p["orders"] for p in platform_breakdown.values())
    total_shipped = sum(p["shipped"] for p in platform_breakdown.values())
    total_cancelled = sum(p["cancelled"] for p in platform_breakdown.values())
    total_revenue = sum(p["revenue"] for p in platform_breakdown.values())
    total_profit = sum(p["profit"] for p in platform_breakdown.values())
    total_shipping_cost = sum(p["shipping_cost"] for p in platform_breakdown.values())
    total_amazon_fees = sum(p["fees"] for p in platform_breakdown.values())

    # Round platform breakdowns
    for p in platform_breakdown:
        for key in ["revenue", "fees", "shipping_cost", "profit"]:
            platform_breakdown[p][key] = round(platform_breakdown[p][key], 2)

    # Prepare output
    output = {
        "last_synced": datetime.now().isoformat(),
        "summary": {
            "total_orders": total_orders,
            "total_shipped": total_shipped,
            "total_cancelled": total_cancelled,
            "total_revenue": round(total_revenue, 2),
            "total_profit": round(total_profit, 2),
            "total_shipping_cost": round(total_shipping_cost, 2),
            "total_amazon_fees": round(total_amazon_fees, 2)
        },
        "platform_breakdown": platform_breakdown,
        "monthly": list(monthly_data.values()),
        "products": list(products_data.values()),
        "orders": orders_data,
        # Delivery outcomes from freight_data.db, populated by
        # `sync_awb.py --track`. Empty counts until that has run at least once.
        "tracking": FreightDB().get_tracking_summary(),
    }

    os.makedirs(os.path.dirname(DATA_FILE), exist_ok=True)
    with open(DATA_FILE, "w") as f:
        json.dump(output, f, indent=2)

    logger.info(f"✅ Sync complete! Data saved to {DATA_FILE}")

if __name__ == "__main__":
    sync_data()
