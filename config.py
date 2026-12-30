"""
Central configuration for ShipSense.

All environment-specific and business-specific values live here so that
adding a new sales channel, courier, or deployment environment does not
require editing business logic. Values can be overridden via environment
variables (loaded from .env); defaults preserve the existing production
behavior and on-disk data formats.
"""
import os
from dotenv import load_dotenv

load_dotenv()

# ──────────────────────────────────────────────────
# Sales channels
# NOTE: These strings are persisted in sync_state.json and orders_data.db.
# Changing them on an existing installation orphans historical records.
# ──────────────────────────────────────────────────
AMAZON_CHANNEL_NAME = os.getenv("AMAZON_CHANNEL_NAME", "LIRIYA (AMAZON)")
WOO_CHANNEL_NAME = os.getenv("WOO_CHANNEL_NAME", "LIRIYA (WOOCOMMERCE)")

AMAZON_PLATFORM_KEY = os.getenv("AMAZON_PLATFORM_KEY", "Amazon (LIRIYA)")
WOO_PLATFORM_KEY = os.getenv("WOO_PLATFORM_KEY", "LIRIYA")

# Prefix used for synthetic WooCommerce entries in sync_state.json
WOO_STATE_PREFIX = "LIRIYA_"

# Thiral: a second, independent WooCommerce store shipped through its own
# Shiprocket channel. Woo order numbers are only unique per store, so Thiral
# order ids are namespaced with THIRAL_STATE_PREFIX wherever they share a
# keyspace with Liriya's (orders_data.db primary key, label filenames,
# sync_state.json). Liriya's ids stay un-prefixed for backward compatibility.
THIRAL_CHANNEL_NAME = os.getenv("THIRAL_CHANNEL_NAME", "THIRAL (THIRAL)")
THIRAL_PLATFORM_KEY = os.getenv("THIRAL_PLATFORM_KEY", "THIRAL")
THIRAL_STATE_PREFIX = "THIRAL_"
# Own REST credentials, read lazily by sync_dashboard.fetch_woocommerce_orders.
# Dashboard sync for Thiral is skipped until THIRAL_WOOCOMMERCE_STORE_URL is set.
THIRAL_ENV_PREFIX = "THIRAL_"


def thiral_configured() -> bool:
    """True when Thiral's WooCommerce REST credentials are present."""
    return all(
        os.getenv(f"{THIRAL_ENV_PREFIX}{k}")
        for k in ("WOOCOMMERCE_STORE_URL", "WOOCOMMERCE_CONSUMER_KEY",
                  "WOOCOMMERCE_CONSUMER_SECRET")
    )


def label_order_id(channel_name: str, channel_order_id) -> str:
    """Name used for a channel order's label files and sync_state entry.

    Thiral ids get the THIRAL_ prefix; every other channel keeps its raw id."""
    cid = str(channel_order_id)
    if channel_name == THIRAL_CHANNEL_NAME and not cid.startswith(THIRAL_STATE_PREFIX):
        return f"{THIRAL_STATE_PREFIX}{cid}"
    return cid

# ──────────────────────────────────────────────────
# Amazon SP-API
# ──────────────────────────────────────────────────
AMAZON_MARKETPLACE_ID = os.getenv("AMAZON_MARKETPLACE_ID", "A21TJRUUN4KGV")
SPAPI_BASE_URL = os.getenv("SPAPI_BASE_URL", "https://sellingpartnerapi-eu.amazon.com")

# Shiprocket courier name → (carrierCode, carrierName) for SP-API confirmShipment.
# Matched as case-insensitive substrings, first match wins.
CARRIER_SPAPI_MAP = [
    ("delhivery", ("Delhivery", "Delhivery")),
    ("blue dart", ("BlueDart", "BlueDart")),
    ("bluedart", ("BlueDart", "BlueDart")),
    ("ecom", ("Ecom Express", "Ecom Express")),
    ("xpressbees", ("Xpressbees", "Xpressbees")),
    ("ekart", ("Ekart", "Ekart")),
]

# ──────────────────────────────────────────────────
# Shiprocket
# ──────────────────────────────────────────────────
SHIPROCKET_API_BASE = os.getenv(
    "SHIPROCKET_API_BASE", "https://apiv2.shiprocket.in/v1/external"
)
# Courier names as they appear in Shiprocket serviceability, in preference order
COURIER_PREFERENCE = [
    c.strip()
    for c in os.getenv(
        "COURIER_PREFERENCE",
        "Delhivery Surface,Delhivery Air,Blue Dart Surface",
    ).split(",")
    if c.strip()
]
SHIPROCKET_MAX_PAGES = int(os.getenv("SHIPROCKET_MAX_PAGES", "5"))
SHIPROCKET_PAGE_SIZE = int(os.getenv("SHIPROCKET_PAGE_SIZE", "100"))

# How to choose among the couriers in COURIER_PREFERENCE that are serviceable
# for an order. Candidates are ALWAYS restricted to COURIER_PREFERENCE first;
# this only controls the ordering within that allowed set.
#   "cheapest"   – lowest quoted freight charge first (ties broken by the
#                  COURIER_PREFERENCE order)
#   "preference" – strict COURIER_PREFERENCE order, ignoring rates (legacy)
COURIER_SELECTION_STRATEGY = os.getenv("COURIER_SELECTION_STRATEGY", "cheapest").strip().lower()

# For COD orders, add the courier's quoted RTO charge to the comparison, scaled
# by the assumed RTO probability. COD orders get returned far more often than
# prepaid, and a courier with cheap forward freight but an expensive return can
# cost more overall. Set to 0 to compare on forward freight alone.
RTO_RISK_WEIGHT_COD = float(os.getenv("RTO_RISK_WEIGHT_COD", "0.15"))

# ──────────────────────────────────────────────────
# Financial assumptions (dashboard estimates)
# ──────────────────────────────────────────────────
# Fee rate assumed when real Amazon fees are unavailable (estimate, flagged in output).
# Only used as a last resort: the ProductFees API is consulted first when
# USE_SPAPI_FEE_ESTIMATES is on (see below).
ESTIMATED_AMAZON_FEE_RATE = float(os.getenv("ESTIMATED_AMAZON_FEE_RATE", "0.25"))
# WooCommerce payment gateway fee rate
PAYMENT_GATEWAY_FEE_RATE = float(os.getenv("PAYMENT_GATEWAY_FEE_RATE", "0.02"))
# Average courier cost (INR) assumed for Thiral orders not shipped through
# Shiprocket. Those go by India Post or ST Courier, which report no freight.
THIRAL_OFFLINE_COURIER_COST = float(os.getenv("THIRAL_OFFLINE_COURIER_COST", "70"))
# How far back each dashboard sync re-reads Thiral freight from Shiprocket (days)
THIRAL_FREIGHT_LOOKBACK_DAYS = int(os.getenv("THIRAL_FREIGHT_LOOKBACK_DAYS", "90"))
# Refund within this amount of sale price is treated as a full refund (INR)
FULL_REFUND_TOLERANCE = float(os.getenv("FULL_REFUND_TOLERANCE", "1.0"))
# How far back the first-ever sync looks (days)
INITIAL_SYNC_DAYS = int(os.getenv("INITIAL_SYNC_DAYS", "1825"))

# ──────────────────────────────────────────────────
# Bulk SP-API reads (python-amazon-sp-api, optional dependency)
# ──────────────────────────────────────────────────
def _flag(name: str, default: str = "true") -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


# Ask Amazon's ProductFees API for real fee estimates instead of applying the
# flat ESTIMATED_AMAZON_FEE_RATE. Falls back to the flat rate per SKU when the
# API has no answer.
USE_SPAPI_FEE_ESTIMATES = _flag("USE_SPAPI_FEE_ESTIMATES")

# Sweep finances/v0/financialEvents once for a date range instead of making one
# call per order (each of which costs a 2s rate-limit sleep). Orders still
# missing after the sweep fall back to the per-order path.
USE_SPAPI_BULK_FINANCES = _flag("USE_SPAPI_BULK_FINANCES")

# How far back the bulk finances sweep looks when no watermark exists yet.
# Amazon retains financialEvents for about 2 years; a very wide range mostly
# costs pagination time.
BULK_FINANCES_LOOKBACK_DAYS = int(os.getenv("BULK_FINANCES_LOOKBACK_DAYS", "180"))

# ──────────────────────────────────────────────────
# HTTP behavior
# ──────────────────────────────────────────────────
HTTP_TIMEOUT = int(os.getenv("HTTP_TIMEOUT", "20"))
RATE_LIMIT_RETRIES = int(os.getenv("RATE_LIMIT_RETRIES", "3"))
RATE_LIMIT_BACKOFF_SECONDS = float(os.getenv("RATE_LIMIT_BACKOFF_SECONDS", "3"))

# ──────────────────────────────────────────────────
# Printer
# ──────────────────────────────────────────────────
PRINTER_MAC = os.getenv("PRINTER_MAC", "e0:bb:9e:83:1a:02")
PRINTER_SUBNET = os.getenv("PRINTER_SUBNET", "192.168.29.0/24")

# ──────────────────────────────────────────────────
# Paths
# ──────────────────────────────────────────────────
ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE_PATH = os.getenv(
    "STATE_FILE_PATH", os.path.join(ROOT_DIR, "sync_state.json")
)
ORDERS_DB_PATH = os.getenv(
    "ORDERS_DB_PATH", os.path.join(ROOT_DIR, "freight", "orders_data.db")
)
FREIGHT_DB_PATH = os.getenv(
    "FREIGHT_DB_PATH", os.path.join(ROOT_DIR, "freight", "freight_data.db")
)
LABELS_DIR = os.getenv("LABELS_DIR", os.path.join(ROOT_DIR, "labels"))
LOG_DIR = os.getenv("LOG_DIR", os.path.join(ROOT_DIR, "logs"))
