import asyncio
import fcntl
import hmac
import json
import sqlite3
import os
import re
import sys
from datetime import datetime, timezone

from dotenv import load_dotenv
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    RedirectResponse,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles

# Setup paths
SERVER_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(SERVER_DIR)

# Load environment variables BEFORE reading any env-configurable values.
load_dotenv(os.path.join(ROOT_DIR, ".env"))

# Make sure we can import from the parent directory
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import config
from amazon_api import fetch_amazon_new_orders
from shiprocket_api import check_new_orders
from logger import get_logger

logger = get_logger(__name__)

STATE_FILE = config.STATE_FILE_PATH
STATIC_DIR = os.path.join(SERVER_DIR, "static")
DASHBOARD_DATA_FILE = os.path.join(SERVER_DIR, "dashboard_data.json")
SYNC_LOCK_FILE = os.path.join(ROOT_DIR, ".sync.lock")

# Timeout (seconds) for the upstream calls behind /api/pending-orders.
PENDING_ORDERS_TIMEOUT = float(os.getenv("PENDING_ORDERS_TIMEOUT", "45"))

app = FastAPI(title="ShipSense UI")

# Ensure static dir exists
os.makedirs(STATIC_DIR, exist_ok=True)

class RevalidatingStaticFiles(StaticFiles):
    """Static files that browsers must revalidate (ETag) on every load.

    Without a Cache-Control header browsers cache JS/CSS heuristically, so a
    tab could keep running an outdated script.js after an upgrade (e.g. routing
    a new channel's orders to the wrong sync command)."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


app.mount("/static", RevalidatingStaticFiles(directory=STATIC_DIR), name="static")


# ──────────────────────────────────────────────────
# Auth
#
# Optional shared-secret auth for the API:
#   * If the DASHBOARD_TOKEN env var is set, every /api/* request must supply
#     the same value via the "X-Dashboard-Token" header or a "?token=" query
#     parameter, otherwise it gets a 401.
#   * If DASHBOARD_TOKEN is unset (the default, localhost dev), no auth is
#     required and everything behaves as before.
# The front-end (server/static/sse.js) forwards a token stored in
# localStorage["dashboard_token"] as the X-Dashboard-Token header.
# ──────────────────────────────────────────────────
def require_dashboard_token(request: Request):
    expected = os.getenv("DASHBOARD_TOKEN")
    if not expected:
        return  # Auth disabled (local dev)
    supplied = request.headers.get("X-Dashboard-Token") or request.query_params.get("token") or ""
    if not hmac.compare_digest(supplied, expected):
        raise HTTPException(status_code=401, detail="Invalid or missing dashboard token")


api = APIRouter(dependencies=[Depends(require_dashboard_token)])


# ──────────────────────────────────────────────────
# Cross-process sync lock
#
# Only one sync subprocess may run at a time, across all server processes
# (e.g. multiple uvicorn workers or a manually launched sync). We use
# fcntl.flock on a lock file at the repo root; the lock is released
# automatically by the OS if the holding process dies. macOS/Linux only.
# ──────────────────────────────────────────────────
def acquire_sync_lock():
    """Try to take the exclusive sync lock.

    Returns an open file descriptor holding the lock, or None if another
    process already holds it. Caller must pass the fd to release_sync_lock().
    """
    fd = os.open(SYNC_LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    try:
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode("ascii"))
    except OSError:
        pass  # PID note is informational only
    return fd


def release_sync_lock(fd):
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


# ──────────────────────────────────────────────────
# SSE protocol
#
# Every SSE frame is "data: <JSON>\n\n" where <JSON> is one of:
#   {"event": "log",      "text": "<output line>"}
#   {"event": "complete", "code": <int exit code>}
# A stream always ends with exactly one "complete" event. Errors (invalid
# command, sync already running, ...) are sent as a "log" event followed by
# a "complete" event with a non-zero code. Consumers: server/static/sse.js.
# ──────────────────────────────────────────────────
def sse_event(payload: dict) -> str:
    return f"data: {json.dumps(payload)}\n\n"


def sse_error_response(message: str, code: int = 1) -> StreamingResponse:
    async def gen():
        yield sse_event({"event": "log", "text": message})
        yield sse_event({"event": "complete", "code": code})

    return StreamingResponse(gen(), media_type="text/event-stream")


# Allowlist of runnable commands. Anything not here is rejected.
CMD_MAP = {
    "amazon": [sys.executable, "sync_awb.py", "--amazon"],
    "liriya": [sys.executable, "sync_awb.py", "--liriya"],
    "thiral": [sys.executable, "sync_awb.py", "--thiral"],
    "check-new": [sys.executable, "sync_awb.py", "--check-new"],
    "dry-run": [sys.executable, "sync_awb.py", "--dry-run"],
    "sync-dashboard": [sys.executable, "sync_dashboard.py"],
    "track": [sys.executable, "sync_awb.py", "--track"],
}
# "Sync selected orders" commands and the sync_awb.py channel flag each maps to.
SELECTED_SYNC_FLAGS = {
    "sync-selected-amazon": "--amazon",
    "sync-selected-liriya": "--liriya",
    "sync-selected-thiral": "--thiral",
}
# Order / AWB identifiers: alphanumeric plus dashes and underscores.
ORDER_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def validate_order_ids(raw: str):
    """Validate a comma-separated list of order IDs; return the cleaned string or None."""
    ids = [i.strip() for i in raw.split(",") if i.strip()]
    if not ids or any(not ORDER_ID_RE.match(i) for i in ids):
        return None
    return ",".join(ids)


@app.get("/")
def redirect_index():
    return RedirectResponse(url="/shipments")


@app.get("/shipments")
def index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


@app.get("/revenue")
def dashboard():
    return FileResponse(os.path.join(STATIC_DIR, "dashboard.html"))


@api.get("/api/state")
def get_state():
    if not os.path.exists(STATE_FILE):
        return {"last_sync": None, "orders": []}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        return {"error": str(e), "last_sync": None, "orders": []}


@api.get("/api/dashboard")
def get_dashboard_data():
    if not os.path.exists(DASHBOARD_DATA_FILE):
        return JSONResponse(status_code=404, content={"error": "Dashboard data not found. Please sync first."})
    try:
        with open(DASHBOARD_DATA_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        return {"error": str(e)}


@api.get("/api/run")
def run_command_get():
    # /api/run has side effects; it is POST-only.
    return JSONResponse(
        status_code=405,
        content={"error": 'Use POST /api/run with a JSON body {"cmd": ..., "orders": ...}'},
    )


@api.post("/api/run")
async def run_command_stream(request: Request):
    """
    Executes an allowlisted command and streams its output back to the client
    using SSE (see "SSE protocol" above). Body: {"cmd": str, "orders": str?}.
    """
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    cmd = str(payload.get("cmd") or "")
    orders = payload.get("orders")

    if cmd.startswith("print-order "):
        target_id = cmd.split(" ", 1)[1].strip()
        if not ORDER_ID_RE.match(target_id):
            return sse_error_response(f"Invalid print-order ID '{target_id}'")
        process_cmd = [sys.executable, "sync_awb.py", "--print-order", target_id]
    elif cmd in SELECTED_SYNC_FLAGS:
        if not orders:
            return sse_error_response("Error: Missing orders parameter")
        cleaned = validate_order_ids(str(orders))
        if cleaned is None:
            return sse_error_response("Error: Invalid orders parameter")
        flag = SELECTED_SYNC_FLAGS[cmd]
        process_cmd = [sys.executable, "sync_awb.py", flag, "--orders", cleaned]
    elif cmd in CMD_MAP:
        process_cmd = CMD_MAP[cmd]
    else:
        return sse_error_response(f"Invalid command '{cmd}'")

    async def event_generator():
        lock_fd = acquire_sync_lock()
        if lock_fd is None:
            yield sse_event({"event": "log", "text": "Another sync is already running"})
            yield sse_event({"event": "complete", "code": 1})
            return

        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                *process_cmd,
                cwd=ROOT_DIR,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )

            while True:
                line = await process.stdout.readline()
                if not line:
                    break
                decoded_line = line.decode("utf-8", errors="replace").rstrip("\r\n")
                yield sse_event({"event": "log", "text": decoded_line})

            code = await process.wait()
            yield sse_event({"event": "complete", "code": code})
        finally:
            # Runs on normal completion AND on generator close / task
            # cancellation (client disconnect): never leave a zombie
            # subprocess or a held lock behind.
            if process is not None and process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                try:
                    await process.wait()
                except BaseException:
                    pass  # SIGKILL already delivered; the loop reaps the child
            release_sync_lock(lock_fd)

    return StreamingResponse(event_generator(), media_type="text/event-stream")


def _parse_order_date(value):
    """Tolerant date parser used only for sorting mixed-format dates.

    Tries ISO 8601 first, then a few common formats; anything unparseable
    sorts last (datetime.min). Returned values are naive UTC so aware and
    naive inputs remain comparable.
    """
    if not value:
        return datetime.min
    s = str(value).strip()
    dt = None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        for fmt in (
            "%Y-%m-%d %H:%M:%S",
            "%d %b %Y, %I:%M %p",
            "%d-%m-%Y %H:%M",
            "%d/%m/%Y %H:%M",
            "%Y-%m-%d",
        ):
            try:
                dt = datetime.strptime(s, fmt)
                break
            except ValueError:
                continue
    if dt is None:
        return datetime.min
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


# ──────────────────────────────────────────────────
# Order → AWB → tracking lookup
# ──────────────────────────────────────────────────

def _state_order_record(identifier: str):
    """Find an order in sync_state.json by order id or AWB.

    sync_state.json is the pipeline's own record, so it is the authority on
    which courier/AWB was assigned. Returns the raw record or None.
    """
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)
    except Exception:
        return None

    target = str(identifier).strip().lower()
    for order in state.get("orders") or []:
        for key in ("amazon_order_id", "shiprocket_order_id", "awb_number"):
            value = order.get(key)
            if value and str(value).strip().lower() == target:
                return order
    return None


def _tracking_response(identifier: str, refreshed: bool = False,
                       refresh_error: str = None):
    """Assemble the lookup payload for one order id / AWB."""
    from freight_db import FreightDB

    state_order = _state_order_record(identifier)

    # An AWB from state is more specific than the identifier itself, so prefer
    # it when resolving the freight row.
    awb = None
    if state_order:
        candidate = state_order.get("awb_number")
        if candidate and str(candidate) != "No AWB":
            awb = str(candidate)

    shipment = FreightDB().get_shipment(
        channel_order_id=identifier, awb_number=awb or identifier
    )
    if shipment and not awb:
        awb = shipment.get("awb_number")

    if not state_order and not shipment:
        return None

    order_id = (
        (state_order or {}).get("amazon_order_id")
        or (shipment or {}).get("channel_order_id")
        or identifier
    )

    result = {
        "query": identifier,
        "order_id": order_id,
        "awb_number": awb,
        "courier_name": (state_order or {}).get("courier_name"),
        "synced_to_amazon": bool((state_order or {}).get("synced_to_amazon")),
        "label_printed": bool((state_order or {}).get("label_printed")),
        "freight_amount": (shipment or {}).get("freight_amount"),
        "charged_weight": (shipment or {}).get("charged_weight"),
        "zone": (shipment or {}).get("zone"),
        "shipped_at": (shipment or {}).get("created_at"),
        # Tracking fields are None until `sync_awb.py --track` (or the refresh
        # button, which runs the same code for one AWB) has populated them.
        "tracking_status": (shipment or {}).get("tracking_status"),
        "tracking_status_at": (shipment or {}).get("tracking_status_at"),
        "tracking_location": (shipment or {}).get("tracking_location"),
        "tracking_updated_at": (shipment or {}).get("tracking_updated_at"),
        "is_rto": bool((shipment or {}).get("is_rto")),
        "is_delivered": bool((shipment or {}).get("is_delivered")),
        "refreshed": refreshed,
    }
    if refresh_error:
        result["refresh_error"] = refresh_error
    return result


@api.get("/api/track/{identifier}")
def track_order(identifier: str):
    """Cached AWB + tracking details for an order id or AWB. No API calls."""
    if not ORDER_ID_RE.match(identifier):
        raise HTTPException(status_code=400, detail="Invalid order ID or AWB")

    result = _tracking_response(identifier)
    if result is None:
        raise HTTPException(
            status_code=404,
            detail=f"No shipment found for '{identifier}'. It may not be shipped yet.",
        )
    return result


@api.post("/api/track/{identifier}/refresh")
async def refresh_order_tracking(identifier: str):
    """Poll the courier for this one AWB, persist the status, and return it.

    This is the single-order equivalent of `sync_awb.py --track`: same client,
    same classification, same table. Kept POST because it writes.
    """
    if not ORDER_ID_RE.match(identifier):
        raise HTTPException(status_code=400, detail="Invalid order ID or AWB")

    cached = _tracking_response(identifier)
    if cached is None:
        raise HTTPException(
            status_code=404,
            detail=f"No shipment found for '{identifier}'. It may not be shipped yet.",
        )

    awb = cached.get("awb_number")
    if not awb:
        return {**cached, "refresh_error": "No AWB assigned yet — nothing to track."}

    def _poll():
        from freight_db import FreightDB
        from shiprocket_api import _get_api_token, fetch_tracking

        token = _get_api_token(
            os.getenv("SHIPROCKET_EMAIL"), os.getenv("SHIPROCKET_PASSWORD")
        )
        if not token:
            return "Shiprocket authentication failed."

        tracking = fetch_tracking(awb, token)
        if not tracking:
            return "The courier has no tracking data for this AWB yet."

        FreightDB().update_tracking(
            awb,
            status=tracking["status"],
            status_at=tracking["status_at"],
            location=tracking["location"],
            is_rto=tracking["is_rto"],
            is_delivered=tracking["is_delivered"],
        )
        return None

    try:
        error = await asyncio.wait_for(
            asyncio.to_thread(_poll), timeout=PENDING_ORDERS_TIMEOUT
        )
    except asyncio.TimeoutError:
        error = f"Tracking lookup timed out after {PENDING_ORDERS_TIMEOUT:.0f}s."
    except Exception as e:
        error = f"Tracking lookup failed: {e}"

    return _tracking_response(identifier, refreshed=error is None, refresh_error=error)


@api.get("/api/pending-orders")
async def get_pending_orders_api():
    errors = []

    async def guarded(name, func, *args):
        """Run a blocking upstream call off the event loop with a timeout guard."""
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(func, *args), timeout=PENDING_ORDERS_TIMEOUT
            )
        except asyncio.TimeoutError:
            errors.append(f"{name}: timed out after {PENDING_ORDERS_TIMEOUT:.0f}s")
            return []
        except Exception as e:
            errors.append(f"{name}: {e}")
            return []

    amz_orders, sr_woo_orders, sr_thiral_orders = await asyncio.gather(
        guarded("amazon", fetch_amazon_new_orders),
        guarded(
            "woocommerce",
            check_new_orders,
            os.getenv("SHIPROCKET_EMAIL"),
            os.getenv("SHIPROCKET_PASSWORD"),
            config.WOO_CHANNEL_NAME,
        ),
        guarded(
            "thiral",
            check_new_orders,
            os.getenv("SHIPROCKET_EMAIL"),
            os.getenv("SHIPROCKET_PASSWORD"),
            config.THIRAL_CHANNEL_NAME,
        ),
    )

    pending = []

    for o in amz_orders or []:
        pending.append({
            "source": config.AMAZON_PLATFORM_KEY,
            "order_id": o.get("amazon_order_id"),
            "status": o.get("status"),
            "date": o.get("created_at"),
            "items": o.get("items_unshipped"),
            "gateway": "Amazon",
            "order_type": "COD" if o.get("cod") == 1 else "Prepaid",
        })

    def add_woo_orders(sr_orders, source, db_id_prefix=""):
        """Enrich one Woo-style channel's Shiprocket orders and append them to pending.

        db_id_prefix maps a store order number to its orders_data.db key (Thiral
        ids are stored as THIRAL_<n>); the id shown/used by the UI stays bare."""
        woo_order_ids = [str(o.get("channel_order_id") or o.get("id")) for o in sr_orders or []]
        woo_extra = {}
        if woo_order_ids:
            try:
                # Via config so ORDERS_DB_PATH is honored, like order_db.py.
                with sqlite3.connect(config.ORDERS_DB_PATH) as conn:
                    cursor = conn.cursor()
                    db_ids = [f"{db_id_prefix}{i}" for i in woo_order_ids]
                    placeholders = ",".join(["?"] * len(db_ids))
                    cursor.execute(f"SELECT order_id, finances_json, items_json FROM orders WHERE order_id IN ({placeholders})", db_ids)
                    for row in cursor.fetchall():
                        extra = {"gateway": "WooCommerce", "items": "N/A"}
                        if row[1]:
                            finances = json.loads(row[1])
                            extra["gateway"] = finances.get("gateway", "WooCommerce")
                        if row[2]:
                            items = json.loads(row[2])
                            total_qty = sum(item.get("quantity", 1) for item in items)
                            extra["items"] = str(total_qty)
                        woo_extra[str(row[0]).removeprefix(db_id_prefix)] = extra
            except sqlite3.OperationalError as e:
                # A missing cache (no dashboard sync has run yet) is not an error:
                # enrichment is optional and the Shiprocket fallback below covers
                # every field. Surfacing it would show a scary DB error on a fresh
                # install. Anything else still gets reported.
                if "no such table" not in str(e):
                    errors.append(f"DB Error: {e}")
                else:
                    logger.info("ℹ️  Orders cache not initialized yet; using Shiprocket fields for enrichment.")
            except Exception as e:
                errors.append(f"DB Error: {e}")

        for o in sr_orders or []:
            woo_id = str(o.get("channel_order_id") or o.get("id"))
            extra_data = woo_extra.get(woo_id, {})

            items_count = extra_data.get("items")
            if not items_count or items_count == "N/A":
                items_count = str(o.get("product_quantity", "N/A"))

            gateway = extra_data.get("gateway")
            if not gateway or gateway == "WooCommerce":
                method_title = o.get("others", {}).get("method_title")
                payment_method = o.get("payment_method", "").upper()
                if method_title:
                    gateway = method_title
                elif payment_method:
                    gateway = payment_method
                else:
                    gateway = "WooCommerce"

            pending.append({
                "source": source,
                "order_id": woo_id,
                "status": o.get("status"),
                "date": o.get("created_at"),
                "items": items_count,
                "gateway": gateway,
                "order_type": "COD" if o.get("cod") == 1 else "Prepaid",
            })

    add_woo_orders(sr_woo_orders, config.WOO_PLATFORM_KEY)
    add_woo_orders(sr_thiral_orders, config.THIRAL_PLATFORM_KEY, config.THIRAL_STATE_PREFIX)

    # Sort by date descending using a tolerant parser (dates arrive in mixed formats)
    pending.sort(key=lambda x: _parse_order_date(x.get("date")), reverse=True)

    result = {"pending_orders": pending}
    if errors:
        result["errors"] = errors
    return result


app.include_router(api)

if __name__ == "__main__":
    import uvicorn

    # Auto-reload is dev-only; enable with UVICORN_RELOAD=1 (default off).
    reload_enabled = os.getenv("UVICORN_RELOAD", "").lower() in ("1", "true", "yes")
    uvicorn.run("app:app", host="127.0.0.1", port=8000, reload=reload_enabled)
