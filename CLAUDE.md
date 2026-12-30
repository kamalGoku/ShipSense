# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Purpose

This is a Python automation agent (ShipSense) for e-commerce sellers that bridges **Shiprocket** (courier aggregator), **Amazon SP-API** (Seller Central), and Custom Channels (like WooCommerce). It automates the full post-order workflow: courier assignment → AWB fetching → Amazon shipment confirmation → label download → label printing. Runs headlessly on macOS.

## Setup

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
# PyMuPDF (fitz) is already in requirements.txt but can be installed manually if needed
# fping must be installed via Homebrew: brew install fping
cp .env.example .env  # then fill in credentials
```

## Running the Agent

### Using the Web UI (Recommended)
```bash
cd server
uvicorn app:app --port 8000
# Visit http://127.0.0.1:8000 in your browser
```

### Using the CLI
```bash
# Full run: assign couriers + fetch AWBs + confirm on Amazon + print labels
python sync_awb.py --amazon

# Custom Channel run: assign couriers + download labels + print labels for LIRIYA (WOOCOMMERCE)
python sync_awb.py --liriya

# Fetch AWBs, confirm on Amazon, print labels (skip courier assignment)
python sync_awb.py

# Thiral (second WooCommerce store, Shiprocket channel "THIRAL (THIRAL)"): same flow as --liriya
python sync_awb.py --thiral
python sync_awb.py --thiral --orders 9274,9275

# Selective sync: process specific orders (comma-separated IDs)
python sync_awb.py --amazon --orders 407-1234567-1234567,402-9876543-2109876
python sync_awb.py --liriya --orders 9274,9275

# Read-only: check unshipped Amazon orders and unassigned Shiprocket orders
python sync_awb.py --check-new

# Refresh courier status / RTO flags and print the delivery + RTO report
python sync_awb.py --track
python sync_awb.py --track --track-limit 50   # poll only the 50 newest shipments
python sync_awb.py --track --track-all        # re-poll settled shipments too

# Print local state summary (no API calls)
python sync_awb.py --status

# Preview all actions without writing anything
python sync_awb.py --dry-run

# Manually batch-convert PDFs to PNG for a date folder
python pdf_tool.py batch labels/DD-MM-YYYY

# List configured printers
python print_tool.py list
```

## Architecture

### Module Responsibilities

| File | Role |
|---|---|
| `sync_awb.py` | Orchestrator — runs phases 0–3 in sequence |
| `sync_dashboard.py` | Aggregates revenue, exact fees, cancellation fees, and fetches data relying on local SQLite caching (`orders_data.db`) |
| `freight_db.py` | Local SQLite DB (`freight/freight_data.db`) tracking Shiprocket freight costs (to avoid redundant API hits) and per-shipment delivery/RTO status |
| `order_db.py` | Local SQLite DB (`freight/orders_data.db`) caching Amazon & WooCommerce orders using a delta-sync strategy (default 5 years fallback) |
| `logger.py` | Centralized logging factory with stdout and 10MB rotating file handlers |
| `shiprocket_api.py` | Shiprocket REST client (JWT auth, order fetch, cheapest-courier assignment, AWB tracking) |
| `amazon_api.py` | Amazon SP-API client (LWA OAuth2, order confirmation, finances fees) |
| `spapi_bulk.py` | Bulk SP-API reads via `python-amazon-sp-api`: batched per-SKU fee estimates and one date-ranged `financialEvents` sweep |
| `state_manager.py` | JSON persistence layer (`sync_state.json`) |
| `pdf_tool.py` | PDF-to-PNG conversion at 300 DPI using PyMuPDF |
| `print_tool.py` | macOS CUPS printer driver with auto-IP discovery via ARP |

### Key Design Patterns

- **Idempotent state machine**: `sync_state.json` tracks per-order booleans (`synced_to_amazon`, `label_printed`). Re-running safely skips completed work. State writes are atomic (`tempfile.mkstemp()` + `os.replace()`).
- **Dry-run flag**: Every mutating operation checks `dry_run: bool` and logs what it *would* do. Use `--dry-run` or set `DRY_RUN=true` in `.env` to preview.
- **Cheapest-within-preference courier selection**: `rank_couriers()` filters the serviceability response down to `config.COURIER_PREFERENCE` *first* — a cheaper courier that is not on the approved list is never assigned — then orders that allowed set by quoted cost when `COURIER_SELECTION_STRATEGY=cheapest` (the default), falling back to strict preference order on ties or with `strategy=preference`. The rates come from the serviceability payload that Phase 0 already fetches, so this costs no extra API call. COD orders add `rto_charges × RTO_RISK_WEIGHT_COD` to the comparison. Assignment still walks the ranked list on failure, so a courier that rejects the shipment falls through to the next.
- **Sticky RTO tracking**: `sync_awb.py --track` (Phase 4, standalone) polls `courier/track/awb/{awb}` for shipments in `freight_data.db` and stores status plus `is_rto` / `is_delivered`. `is_rto` is sticky, and RTO is classified *before* delivery, so "RTO Delivered" counts as a return rather than a sale — otherwise the loss it represents disappears. Settled shipments are skipped on later runs (one API call each). Tracking only UPDATEs existing freight rows; it never inserts, which would create zero-freight rows the dashboard reads as free shipments.
- **Multi-location AWB extraction**: Shiprocket responses are inconsistent across order states; AWB is extracted from three fallback fields (`awb_code`, `shipments[].awb`, `awb_data.awb_code`).
- **Printer auto-discovery**: `print_tool.py` identifies the Epson L3250 by MAC address (`e0:bb:9e:83:1a:02`), pings `192.168.29.0/24` via `fping`, reads the ARP table, and updates CUPS when the DHCP IP changes.
- **Auto-Archiving of Printed Labels**: To prevent duplicate printing when `sync_state.json` is cleared or corrupted, successfully printed labels (PDF and PNG) are immediately moved to a `labels/DD-MM-YYYY/printed/` subfolder.
- **Pending Orders Enrichment**: The `/api/pending-orders` endpoint enriches WooCommerce orders with payment gateway (e.g. "Cash on delivery", "CCAvenue", "phonepe"), order type (COD/Prepaid via Shiprocket's `cod` flag), and item counts. It first checks the local `orders_data.db` cache and falls back to Shiprocket API fields (`others.method_title`, `payment_method`, `product_quantity`) for orders not yet synced.
- **Centralized Logging**: `logger.py` provides operational logs to console and rotating `logs/agent.log` (10MB max, 5 backups). Prevents duplicate handlers during Uvicorn hot-reloads. Standard `print()` is only retained for structured CLI tables.
- **Bulk-first, per-order fallback** (`spapi_bulk.py`): the dashboard sync sweeps `finances/v0/financialEvents` once for the delta's date span; only orders the sweep does not cover fall back to the per-order call and its 2s throttle sleep. An order *absent* from a sweep is never treated as zero-fee — Amazon does not post events for roughly the first 48 hours. Fee estimates work the same way: real `ProductFees` estimates when available, else the flat `ESTIMATED_AMAZON_FEE_RATE`, with `fee_estimate_source` (`"spapi"` / `"flat_rate"`) recording which was used. Both paths are behind config flags and degrade to the old behavior when the optional dependency or credentials are missing, so `sync_awb.py` is unaffected.

- **Thiral channel**: a second WooCommerce store with its own REST credentials (`THIRAL_WOOCOMMERCE_*`) and Shiprocket channel. Woo order numbers are only unique per store, so Thiral ids are namespaced `THIRAL_<id>` in `orders_data.db`, label filenames and `sync_state.json` (`config.label_order_id()`); Liriya ids stay un-prefixed for backward compatibility. `--orders` and the UI still take the bare store order number. Dashboard sync for Thiral is skipped until all three credentials are set; its watermark is `woocommerce_thiral`. Thiral orders often ship outside Shiprocket (India Post, ST Courier): the dashboard asks Shiprocket which ones it carried and uses that freight, and every other non-cancelled order is charged `THIRAL_OFFLINE_COURIER_COST` and flagged `shipping_estimated`.

### Dashboard API

All under `/api/*`, optionally guarded by `DASHBOARD_TOKEN`:

| Route | Purpose |
|---|---|
| `GET /api/state` | Raw `sync_state.json` |
| `GET /api/dashboard` | Cached revenue payload (`server/dashboard_data.json`) |
| `GET /api/pending-orders` | Live unshipped Amazon + unassigned Shiprocket orders |
| `GET /api/track/{id}` | AWB + cached tracking for an order id **or** AWB. Cache-only, makes no API calls. Joins `sync_state.json` (courier/AWB/sync flags) with `freight_data.db` (freight + tracking). 404 when neither knows the id. |
| `POST /api/track/{id}/refresh` | Polls the courier for that one AWB and persists it — the single-order equivalent of `--track`. POST because it writes. Returns the same shape plus `refreshed` / `refresh_error`. |
| `POST /api/run` | Runs an allowlisted command, streams output over SSE |

The Shipments page has a **Track an Order** card driving the two routes above; the Revenue page shows an all-time RTO card fed by the `tracking` block in `dashboard_data.json`. That card is deliberately *not* date-filtered — the tracking table is keyed by AWB with no order date, so a filtered figure could not be reconciled with the selected range.

### API Endpoints

- **Shiprocket**: `https://apiv2.shiprocket.in/v1/external` — JWT bearer token, refreshed each run
- **Amazon SP-API**: `https://sellingpartnerapi-eu.amazon.com` — India uses the EU regional endpoint; OAuth2 LWA refresh token flow with 5-minute buffer in-memory caching

### Amazon Order Filtering

Shiprocket orders are matched to Amazon using a regex for Amazon order IDs (`\d{3}-\d{7}-\d{7}`) and filtered by channel name `"LIRIYA (AMAZON)"`. Only the last 5 pages (500 orders) are fetched from Shiprocket.

## Environment Variables

| Variable | Purpose |
|---|---|
| `SHIPROCKET_EMAIL` / `SHIPROCKET_PASSWORD` | Shiprocket login |
| `AMAZON_CLIENT_ID` / `AMAZON_CLIENT_SECRET` / `AMAZON_REFRESH_TOKEN` | Amazon LWA OAuth2 |
| `AMAZON_MARKETPLACE_ID` | Defaults to `A21TJRUUN4KGV` (India) |
| `USE_SPAPI_FEE_ESTIMATES` | Use Amazon's real per-SKU fee estimates instead of the flat rate (default `true`) |
| `USE_SPAPI_BULK_FINANCES` | Sweep `financialEvents` once per date range instead of once per order (default `true`) |
| `BULK_FINANCES_LOOKBACK_DAYS` | Sweep window when no watermark exists yet (default `180`) |
| `COURIER_PREFERENCE` | Comma-separated approved couriers. Selection never goes outside this list. |
| `COURIER_SELECTION_STRATEGY` | `cheapest` (default) or `preference` (legacy strict order) |
| `RTO_RISK_WEIGHT_COD` | Assumed RTO probability applied to `rto_charges` when comparing couriers for COD orders (default `0.15`; `0` = compare on forward freight only) |
| `WOOCOMMERCE_STORE_URL` | WooCommerce base URL (e.g. `https://liriya.com`) |
| `WOOCOMMERCE_CONSUMER_KEY` / `WOOCOMMERCE_CONSUMER_SECRET` | WooCommerce REST API keys |
| `THIRAL_WOOCOMMERCE_STORE_URL` / `_CONSUMER_KEY` / `_CONSUMER_SECRET` | Thiral store REST credentials (dashboard sync only) |
| `THIRAL_OFFLINE_COURIER_COST` | Courier cost assumed for Thiral orders not shipped through Shiprocket (default `70`) |
| `THIRAL_FREIGHT_LOOKBACK_DAYS` | How far back each dashboard sync re-reads Thiral freight from Shiprocket (default `90`) |
| `THIRAL_CHANNEL_NAME` / `THIRAL_PLATFORM_KEY` | Shiprocket channel (default `THIRAL (THIRAL)`) / orders-DB platform key (default `THIRAL`) |
| `STATE_FILE_PATH` | Path to JSON state file (default: `./sync_state.json`) |
| `DRY_RUN` | Set to `"true"` to preview without making changes |

## Important Notes

- `sync_state.json` is the live production database for the sync_awb pipeline — treat it carefully. It contains real order records.
- `freight/orders_data.db` and `freight/freight_data.db` are SQLite databases caching history for the revenue dashboard. They drastically reduce API costs.
- `labels/` contains production shipping label PDFs/PNGs organized by date (`DD-MM-YYYY/`).
- A comprehensive headless `pytest` suite is located in the `tests/` directory. Run tests using `python -m pytest tests/ -v`.
- PyMuPDF (`fitz`), `pytest`, and `pytest-mock` are included in `requirements.txt` and are required for full functionality.
