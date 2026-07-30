"""
spapi_bulk.py – Bulk SP-API reads via python-amazon-sp-api.

Complements amazon_api.py (hand-rolled, per-order, LWA + requests) with the
two bulk operations that are impractical to do one order at a time:

* fetch_fee_estimates()   – real Amazon fee estimates for a batch of SKUs,
                            replacing the flat config.ESTIMATED_AMAZON_FEE_RATE
                            guess used when actual fees have not posted yet.
* fetch_financial_events_range() – one date-ranged financialEvents sweep,
                            replacing N per-order calls each costing a 2s sleep.

Both use the same LWA-only credentials as amazon_api (no AWS IAM / boto3), and
the same India marketplace. Nothing here is required for the sync_awb pipeline;
if the dependency or credentials are absent, callers fall back to the existing
per-order path.

Fee semantics: getMyFeesEstimates returns an *estimate* from Amazon's own fee
schedule. It is strictly better than a flat percentage but is NOT a settled
fee. Values sourced here are still flagged as estimated downstream.
"""
import os
import time

import config
from logger import get_logger

logger = get_logger(__name__)

# python-amazon-sp-api is an optional dependency. Import failure must not break
# the sync_awb pipeline, which does not use this module at all.
try:
    from sp_api.api import FinancesV0, ProductFees
    from sp_api.base import Marketplaces

    SP_API_AVAILABLE = True
except ImportError:  # pragma: no cover - exercised via monkeypatch in tests
    FinancesV0 = ProductFees = Marketplaces = None
    SP_API_AVAILABLE = False

# getMyFeesEstimates accepts at most 20 estimate requests per call.
FEES_BATCH_SIZE = 20
# Documented rate limits: feesEstimate 0.5 req/s, financialEvents 0.5 req/s.
FEES_SLEEP_SECONDS = 2.0
FINANCES_SLEEP_SECONDS = 2.0
# Safety valve so a bad date range cannot loop forever on pagination.
MAX_FINANCE_PAGES = 100


class SpApiBulkUnavailable(RuntimeError):
    """Raised when the optional dependency or its credentials are missing."""


def _credentials() -> dict:
    """Build the sp-api credentials dict from the same env vars amazon_api uses.

    Raises SpApiBulkUnavailable if any are absent, so callers can degrade to
    the existing per-order path rather than crash.
    """
    creds = {
        "refresh_token": os.getenv("AMAZON_REFRESH_TOKEN", ""),
        "lwa_app_id": os.getenv("AMAZON_CLIENT_ID", ""),
        "lwa_client_secret": os.getenv("AMAZON_CLIENT_SECRET", ""),
    }
    missing = [k for k, v in creds.items() if not v]
    if missing:
        raise SpApiBulkUnavailable(
            "Missing Amazon SP-API credentials in .env "
            "(AMAZON_REFRESH_TOKEN / AMAZON_CLIENT_ID / AMAZON_CLIENT_SECRET)"
        )
    return creds


def _marketplace():
    """Resolve config.AMAZON_MARKETPLACE_ID to an sp-api Marketplaces member.

    Falls back to Marketplaces.IN when the configured id is not one sp-api
    knows, since India is this installation's default.
    """
    for member in Marketplaces:
        if member.marketplace_id == config.AMAZON_MARKETPLACE_ID:
            return member
    logger.warning(
        f"⚠️ Marketplace id {config.AMAZON_MARKETPLACE_ID} not recognized by "
        "python-amazon-sp-api; defaulting to IN."
    )
    return Marketplaces.IN


def _require_available() -> None:
    if not SP_API_AVAILABLE:
        raise SpApiBulkUnavailable(
            "python-amazon-sp-api is not installed. "
            "Install it with: pip install python-amazon-sp-api"
        )


def _client(cls):
    """Construct an sp-api client for the configured marketplace."""
    _require_available()
    return cls(marketplace=_marketplace(), credentials=_credentials())


# ──────────────────────────────────────────────────
# Fee estimates
# ──────────────────────────────────────────────────

def _build_fee_request(sku: str, price: float, currency: str) -> dict:
    """One FeesEstimateRequest entry keyed by SKU as the correlation id.

    IdValue is echoed back in the response as FeesEstimateIdentifier, which is
    how a result is matched to its request.
    """
    return {
        "MarketplaceId": config.AMAZON_MARKETPLACE_ID,
        "IdType": "SellerSKU",
        "IdValue": sku,
        "Identifier": sku,
        "IsAmazonFulfilled": False,
        "PriceToEstimateFees": {
            "ListingPrice": {"CurrencyCode": currency, "Amount": price},
        },
    }


def _parse_fee_result(entry: dict) -> tuple[str, float] | None:
    """Extract (sku, total_fee) from one FeesEstimateResult, or None.

    Returns None when Amazon reports an error for that SKU or the payload
    lacks a usable total, so a single bad SKU cannot poison the batch.
    """
    identifier = entry.get("FeesEstimateIdentifier") or {}
    sku = identifier.get("SellerSKU") or identifier.get("IdValue")
    if not sku:
        return None

    if str(entry.get("Status", "")).lower() != "success":
        error = entry.get("Error") or {}
        # Log the code only; messages can echo listing data.
        logger.debug(
            f"  ⚠️ Fee estimate unavailable for {sku}: "
            f"{error.get('Code', entry.get('Status', 'unknown'))}"
        )
        return None

    estimate = entry.get("FeesEstimate") or {}
    total = (estimate.get("TotalFeesEstimate") or {}).get("Amount")
    if total is None:
        return None

    try:
        return sku, abs(float(total))
    except (TypeError, ValueError):
        return None


def fetch_fee_estimates(sku_prices: dict, currency: str = "INR") -> dict:
    """Fetch real Amazon fee estimates for {sku: listing_price}.

    Returns {sku: total_fee_estimate} containing only SKUs Amazon priced
    successfully. Never raises for individual SKU or batch failures: a partial
    map is a valid result, and callers fall back to the flat-rate estimate for
    anything absent.

    Raises SpApiBulkUnavailable if the dependency or credentials are missing.
    """
    priced = {
        sku: float(price)
        for sku, price in (sku_prices or {}).items()
        if sku and price and float(price) > 0
    }
    if not priced:
        return {}

    client = _client(ProductFees)

    skus = sorted(priced)
    batches = [
        skus[i:i + FEES_BATCH_SIZE] for i in range(0, len(skus), FEES_BATCH_SIZE)
    ]
    logger.info(
        f"📡 Fetching Amazon fee estimates for {len(skus)} SKU(s) "
        f"in {len(batches)} batch(es)..."
    )

    fees = {}
    for index, batch in enumerate(batches):
        requests_payload = [
            _build_fee_request(sku, priced[sku], currency) for sku in batch
        ]
        try:
            response = client.get_my_fees_estimates(requests_payload)
            for entry in response.payload or []:
                parsed = _parse_fee_result(entry)
                if parsed:
                    fees[parsed[0]] = parsed[1]
        except Exception as e:
            # Batch-level failure (throttle, auth, network): skip this batch and
            # keep going. Log the exception type only, never the response body.
            logger.warning(
                f"⚠️ Fee estimate batch {index + 1}/{len(batches)} failed: "
                f"{type(e).__name__}"
            )

        if index < len(batches) - 1:
            time.sleep(FEES_SLEEP_SECONDS)

    logger.info(f"✅ Got fee estimates for {len(fees)}/{len(skus)} SKU(s).")
    return fees


# ──────────────────────────────────────────────────
# Bulk financial events
# ──────────────────────────────────────────────────

def _accumulate_shipment_events(events: dict, totals: dict) -> None:
    """Fold ShipmentEventList fees into totals keyed by Amazon order id.

    Mirrors amazon_api.fetch_order_finances so both paths agree on sign
    conventions: Amazon fees arrive negative and are stored positive.
    """
    for event in events.get("ShipmentEventList") or []:
        order_id = event.get("AmazonOrderId")
        if not order_id:
            continue
        bucket = totals.setdefault(order_id, {"fees": 0.0, "refunds": 0.0})
        for item in event.get("ShipmentItemList") or []:
            for fee in item.get("ItemFeeList") or []:
                amount = (fee.get("FeeAmount") or {}).get("CurrencyAmount", 0.0)
                bucket["fees"] += -float(amount or 0.0)


def _accumulate_refund_events(events: dict, totals: dict) -> None:
    """Fold RefundEventList fee adjustments and principal refunds into totals.

    Tax and TCS are ignored, matching the tax-exclusive P&L in sync_dashboard.
    """
    for event in events.get("RefundEventList") or []:
        order_id = event.get("AmazonOrderId")
        if not order_id:
            continue
        bucket = totals.setdefault(order_id, {"fees": 0.0, "refunds": 0.0})

        for item in event.get("ShipmentItemAdjustmentList") or []:
            for fee in item.get("ItemFeeAdjustmentList") or []:
                amount = (fee.get("FeeAmount") or {}).get("CurrencyAmount", 0.0)
                bucket["fees"] += -float(amount or 0.0)
            for charge in item.get("ItemChargeAdjustmentList") or []:
                if charge.get("ChargeType") == "Principal":
                    amount = (charge.get("ChargeAmount") or {}).get("CurrencyAmount", 0.0)
                    bucket["refunds"] += abs(float(amount or 0.0))

        for item in event.get("ShipmentItemList") or []:
            for fee in item.get("ItemFeeList") or []:
                amount = (fee.get("FeeAmount") or {}).get("CurrencyAmount", 0.0)
                bucket["fees"] += -float(amount or 0.0)
            for charge in item.get("ItemChargeList") or []:
                if charge.get("ChargeType") == "Principal":
                    amount = (charge.get("ChargeAmount") or {}).get("CurrencyAmount", 0.0)
                    bucket["refunds"] += abs(float(amount or 0.0))


def fetch_financial_events_range(posted_after: str, posted_before: str = None) -> dict:
    """Sweep financialEvents for a date range in one paginated pass.

    Returns {amazon_order_id: {"fees": float, "refunds": float, "fetched": True}}
    for every order that had a financial event in the window. Orders absent
    from the result had no posted events and must keep their existing state --
    an absent key is NOT the same as zero fees.

    Amazon does not post events for roughly the first 48 hours after an order,
    so recent orders are legitimately missing here.

    Raises SpApiBulkUnavailable if unavailable, or the underlying error if the
    very first page fails (so callers can distinguish "no data" from "broken").
    """
    client = _client(FinancesV0)

    params = {"PostedAfter": posted_after}
    if posted_before:
        params["PostedBefore"] = posted_before

    logger.info(f"📡 Sweeping Amazon financial events posted after {posted_after}...")

    totals = {}
    next_token = None
    pages = 0

    while pages < MAX_FINANCE_PAGES:
        try:
            if next_token:
                response = client.list_financial_events(NextToken=next_token)
            else:
                response = client.list_financial_events(**params)
        except Exception as e:
            if pages == 0:
                # Nothing gathered yet: surface it rather than return {} and let
                # the caller mistake a hard failure for an empty window.
                logger.error(
                    f"❌ Financial events sweep failed on first page: {type(e).__name__}"
                )
                raise
            # Partial data already collected. Stop and return what we have;
            # unseen orders simply keep their existing per-order path.
            logger.warning(
                f"⚠️ Financial events sweep stopped after {pages} page(s): "
                f"{type(e).__name__}. Returning partial results."
            )
            break

        pages += 1
        events = (response.payload or {}).get("FinancialEvents", {}) or {}
        _accumulate_shipment_events(events, totals)
        _accumulate_refund_events(events, totals)

        next_token = response.next_token
        if not next_token:
            break

        time.sleep(FINANCES_SLEEP_SECONDS)
    else:
        logger.warning(
            f"⚠️ Financial events sweep hit the {MAX_FINANCE_PAGES}-page cap; "
            "results may be incomplete. Narrow the date range."
        )

    for bucket in totals.values():
        bucket["fees"] = round(bucket["fees"], 2)
        bucket["refunds"] = round(bucket["refunds"], 2)
        # These orders had events posted, so zeros here are real zeros.
        bucket["fetched"] = True

    logger.info(
        f"✅ Financial events swept: {len(totals)} order(s) across {pages} page(s)."
    )
    return totals
