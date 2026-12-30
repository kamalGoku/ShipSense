import time
import requests
import re
import os
from datetime import datetime, timedelta
from typing import List, Dict

import config
from logger import get_logger

logger = get_logger(__name__)

API_BASE = config.SHIPROCKET_API_BASE
LABEL_DIR = "labels"


def _safe_error_snippet(resp: requests.Response) -> str:
    """
    Build a log-safe description of an error response: status code plus at
    most the first 200 chars of a JSON "message" field. Never includes the
    full response body (it may contain customer PII).
    """
    snippet = ""
    try:
        body = resp.json()
        if isinstance(body, dict):
            msg = body.get("message")
            if isinstance(msg, str) and msg:
                snippet = f" - {msg[:200]}"
    except Exception:
        pass
    return f"status {resp.status_code}{snippet}"


def _shiprocket_get(path_or_url: str, token: str, params: dict | None = None,
                    timeout: int | None = None) -> requests.Response:
    """
    Shared GET helper for the Shiprocket API: auth header, timeout, and
    consistent error handling. Raises RuntimeError with a log-safe message
    on network failure or non-200 status.
    """
    url = path_or_url if path_or_url.startswith("http") else f"{API_BASE}/{path_or_url.lstrip('/')}"
    headers = {"Authorization": f"Bearer {token}"}
    try:
        resp = requests.get(
            url, headers=headers, params=params,
            timeout=timeout if timeout is not None else config.HTTP_TIMEOUT
        )
    except requests.exceptions.RequestException as e:
        raise RuntimeError(f"Shiprocket GET {url} failed: {e}") from e

    if resp.status_code != 200:
        raise RuntimeError(f"Shiprocket GET {url} failed ({_safe_error_snippet(resp)})")
    return resp


def _courier_float(courier: dict, *keys) -> float | None:
    """First parseable positive-or-zero float among `keys`, else None.

    Shiprocket returns numbers as either JSON numbers or strings depending on
    the field and the account, and omits fields it has no quote for.
    """
    for key in keys:
        value = courier.get(key)
        if value is None or value == "":
            continue
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            continue
        if parsed >= 0:
            return parsed
    return None


def _selection_cost(courier: dict, is_cod: bool) -> float | None:
    """Comparable cost for one serviceable courier, or None if it gave no rate.

    Forward freight plus, for COD orders, the RTO charge scaled by
    config.RTO_RISK_WEIGHT_COD. A courier that quotes no freight charge is not
    comparable and is ranked last rather than treated as free.
    """
    freight = _courier_float(courier, "freight_charge", "rate")
    if freight is None:
        return None

    cost = freight
    if is_cod and config.RTO_RISK_WEIGHT_COD > 0:
        rto = _courier_float(courier, "rto_charges", "rto_charge")
        if rto is not None:
            cost += rto * config.RTO_RISK_WEIGHT_COD
    return cost


def _is_cod_order(order: dict) -> bool:
    """True if this Shiprocket order is Cash on Delivery.

    Shiprocket reports COD as 1/0, "1"/"0", or true/false across endpoints.
    """
    for key in ("cod", "is_cod", "payment_method"):
        value = order.get(key)
        if value is None:
            continue
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return int(value) == 1
        text = str(value).strip().lower()
        if text in ("1", "true", "yes", "cod"):
            return True
        if text in ("0", "false", "no", "prepaid"):
            return False
    return False


def rank_couriers(available: list, is_cod: bool = False,
                  strategy: str | None = None) -> list[dict]:
    """Rank serviceable couriers, restricted to config.COURIER_PREFERENCE.

    Candidates are always filtered to the preferred list first, so this never
    assigns a courier the seller has not approved -- it only reorders within
    that set. Returns a list of dicts:

        {"name", "id", "cost", "freight", "rto", "etd", "preference_rank"}

    With strategy "cheapest", couriers are ordered by comparable cost ascending
    (ties and unquoted couriers falling back to COURIER_PREFERENCE order).
    With "preference", strict COURIER_PREFERENCE order is kept.

    Matching against COURIER_PREFERENCE is case-insensitive and whitespace
    tolerant, but otherwise exact: substring matching would let "Delhivery
    Surface" also match "Delhivery Air".
    """
    strategy = (strategy or config.COURIER_SELECTION_STRATEGY or "cheapest").lower()

    preference_rank = {
        name.strip().lower(): index
        for index, name in enumerate(config.COURIER_PREFERENCE)
    }

    candidates = []
    for courier in available:
        raw_name = courier.get("courier_name")
        if not raw_name:
            continue
        rank = preference_rank.get(str(raw_name).strip().lower())
        if rank is None:
            continue  # not an approved courier

        courier_id = courier.get("courier_company_id") or courier.get("id")
        if courier_id is None:
            continue

        candidates.append({
            "name": raw_name,
            "id": courier_id,
            "cost": _selection_cost(courier, is_cod),
            "freight": _courier_float(courier, "freight_charge", "rate"),
            "rto": _courier_float(courier, "rto_charges", "rto_charge"),
            "etd": courier.get("etd"),
            "preference_rank": rank,
        })

    if strategy == "cheapest":
        # Unquoted couriers (cost None) sort last but stay usable as fallbacks.
        candidates.sort(key=lambda c: (
            c["cost"] is None,
            c["cost"] if c["cost"] is not None else 0.0,
            c["preference_rank"],
        ))
    else:
        candidates.sort(key=lambda c: c["preference_rank"])

    return candidates


def _log_courier_choice(order_id, ranked: list[dict], is_cod: bool) -> None:
    """Log the ranking and what choosing the cheapest saves versus preference."""
    if not ranked:
        return

    payment = "COD" if is_cod else "Prepaid"
    summary = ", ".join(
        f"{c['name']}=" + (f"₹{c['freight']:.2f}" if c["freight"] is not None else "n/a")
        for c in ranked
    )
    logger.info(f"   💰 {payment} rates for {order_id}: {summary}")

    chosen = ranked[0]
    by_preference = min(ranked, key=lambda c: c["preference_rank"])
    if (chosen["name"] != by_preference["name"]
            and chosen["cost"] is not None and by_preference["cost"] is not None):
        saving = by_preference["cost"] - chosen["cost"]
        if saving > 0:
            logger.info(
                f"   📉 Choosing {chosen['name']} over preferred "
                f"{by_preference['name']}: saves ₹{saving:.2f}"
            )


def fetch_shiprocket_orders(email: str, password: str) -> List[Dict]:
    """
    Authenticate with Shiprocket API and fetch orders with AWB data.
    Raises on authentication or fetch failure.
    """
    token = _get_api_token(email, password)
    if not token:
        raise RuntimeError("Shiprocket authentication failed")

    return _fetch_orders(token)


# Deprecated alias, kept for backward compatibility.
scrape_shiprocket_api = fetch_shiprocket_orders


def auto_assign_couriers(email: str, password: str,
                         channel_name: str = config.AMAZON_CHANNEL_NAME,
                         dry_run: bool = False,
                         target_order_ids: list[str] | None = None) -> bool:
    """
    PHASE 0: Find NEW orders for the specified channel and assign preferred couriers.
    Preference order comes from config.COURIER_PREFERENCE.
    """
    logger.info(f"🚀 Phase 0: Auto-Assigning Couriers for NEW {channel_name} Orders...")
    if dry_run:
        logger.info("   (DRY RUN MODE - no actual assignments will be made)")

    token = _get_api_token(email, password)
    if not token:
        raise RuntimeError("Shiprocket authentication failed")

    headers = {"Authorization": f"Bearer {token}"}

    # 1. Fetch NEW orders
    # We fetch page 1 to find the most recent ones
    try:
        orders_resp = _shiprocket_get(
            "orders", token, params={"page": 1, "per_page": 50}
        )
    except RuntimeError as e:
        logger.error(f"❌ Failed to fetch orders for assignment: {e}")
        raise

    order_list = orders_resp.json().get("data", [])
    new_amazon_orders = []

    for o in order_list:
        status = str(o.get("status", "")).upper()
        channel = str(o.get("channel_name", ""))

        if status in ["NEW", "AWB ASSIGNED", "READY TO SHIP"] and channel == channel_name:
            if target_order_ids and str(o.get("channel_order_id", "")) not in target_order_ids and str(o.get("id", "")) not in target_order_ids:
                continue
            new_amazon_orders.append(o)

    if not new_amazon_orders:
        logger.info(f"✅ No NEW, AWB ASSIGNED, or READY TO SHIP {channel_name} orders found needing assignment/pickup.")
        return True

    logger.info(f"📦 Found {len(new_amazon_orders)} {channel_name} orders needing assignment or pickup. Processing...")

    for o in new_amazon_orders:
        order_id = o.get("id")
        label_id = config.label_order_id(channel_name, o.get("channel_order_id", order_id))
        status = str(o.get("status", "")).upper()
        shipments = o.get("shipments", [])
        if not shipments:
            logger.warning(f"⚠️  Order {order_id} has no shipment object. Skipping.")
            continue

        shipment_id = shipments[0].get("id")

        if status in ["AWB ASSIGNED", "READY TO SHIP"]:
            logger.info(f"⚡ Order {order_id} is already assigned (Status: {status}). Scheduling pickup...")
            _schedule_pickup(token, shipment_id, label_id, dry_run)
            continue

        logger.debug(f"🔍 Checking serviceability for Order {order_id} (Shipment {shipment_id})...")

        # Get available couriers
        try:
            serv_resp = _shiprocket_get(
                "courier/serviceability/", token,
                params={"order_id": order_id},
                timeout=30
            )
        except RuntimeError as e:
            logger.error(f"❌ Serviceability check failed for {order_id}: {e}")
            continue

        available = serv_resp.json().get("data", {}).get("available_courier_companies", [])

        # The serviceability payload already carries each courier's quoted rates,
        # so ranking by cost needs no extra API call. Candidates are restricted
        # to config.COURIER_PREFERENCE either way.
        is_cod = _is_cod_order(o)
        ranked = rank_couriers(available, is_cod=is_cod)

        if not ranked:
            logger.warning(f"⚠️  None of the preferred couriers are available for {order_id}. Skipping.")
            continue

        _log_courier_choice(label_id, ranked, is_cod)

        awb_assigned = False
        for candidate in ranked:
            chosen_name = candidate["name"]
            chosen_id = candidate["id"]
            logger.debug(f"✨ Attempting {chosen_name} (ID: {chosen_id})..." + ("" if not dry_run else " (dry-run)"))

            if dry_run:
                _generate_and_download_label(token, shipment_id, label_id, dry_run=True)
                if channel_name == config.AMAZON_CHANNEL_NAME:
                    _generate_and_download_invoice(token, order_id, label_id, dry_run=True)
                _schedule_pickup(token, shipment_id, label_id, dry_run=True)
                awb_assigned = True  # Mock success
                break

            # Assign courier and generate AWB
            try:
                assign_resp = requests.post(
                    f"{API_BASE}/courier/assign/awb",
                    headers=headers,
                    json={
                        "shipment_id": shipment_id,
                        "courier_id": chosen_id
                    },
                    timeout=60
                )
            except requests.exceptions.RequestException as e:
                logger.error(f"❌ Assignment request failed for {chosen_name}: {e}")
                continue

            if assign_resp.status_code == 200:
                res_data = assign_resp.json()
                response_obj = res_data.get("response", {})

                # Robust extraction of AWB
                awb = None
                if isinstance(response_obj, dict):
                    data_obj = response_obj.get("data", {})
                    if isinstance(data_obj, dict):
                        awb = data_obj.get("awb_code")

                if awb:
                    logger.info(f"✅ Successfully assigned {chosen_name}. AWB: {awb}")
                    _generate_and_download_label(token, shipment_id, label_id)
                    if channel_name == config.AMAZON_CHANNEL_NAME:
                        _generate_and_download_invoice(token, order_id, label_id)
                    _schedule_pickup(token, shipment_id, label_id, dry_run)
                    awb_assigned = True
                    break
                else:
                    # Capture specific error message from Shiprocket response
                    msg = "Unknown error"
                    if isinstance(response_obj, dict):
                        msg = response_obj.get("data", "Unknown format")
                    elif isinstance(response_obj, str):
                        msg = response_obj

                    logger.warning(f"⚠️  {chosen_name} failed: {str(msg)[:200]}. Trying next...")
            else:
                logger.error(f"❌ Assignment failed for {chosen_name} ({_safe_error_snippet(assign_resp)})")

        if not awb_assigned:
            logger.error(f"❌ All preferred couriers failed for {order_id}.")

    return True


# ──────────────────────────────────────────────────
# Shipment tracking / RTO detection
# ──────────────────────────────────────────────────

# Substrings that mark a shipment as returning to origin. Matched
# case-insensitively against the courier's status text, which is free-form and
# varies per courier, so this is deliberately broad.
RTO_STATUS_MARKERS = (
    "rto",
    "return to origin",
    "returned",
    "undelivered",
    "refused",
    "canceled by customer",
    "cancelled by customer",
)

# Statuses that mean the parcel reached the customer. Checked BEFORE the RTO
# markers so "RTO Delivered" is not misread as a successful delivery.
DELIVERED_STATUS_MARKERS = ("delivered",)


def classify_tracking_status(status: str) -> tuple[bool, bool]:
    """Classify a courier status string as (is_rto, is_delivered).

    RTO wins over delivered: "RTO Delivered" means the parcel came back to us,
    which is a loss, not a sale. Treating it as delivered would hide exactly
    the cost this tracking exists to surface.
    """
    text = str(status or "").strip().lower()
    if not text:
        return False, False

    is_rto = any(marker in text for marker in RTO_STATUS_MARKERS)
    if is_rto:
        return True, False

    is_delivered = any(marker in text for marker in DELIVERED_STATUS_MARKERS)
    return False, is_delivered


def _parse_tracking_payload(payload: dict) -> dict | None:
    """Extract the latest status from a courier/track/awb response.

    Returns {"status", "status_at", "location", "is_rto", "is_delivered"} or
    None when the response carries no usable status (unknown AWB, courier not
    yet reporting, or an error object in place of tracking data).
    """
    data = (payload or {}).get("tracking_data") or {}

    # Shiprocket reports failures as an `error` key *inside* tracking_data with
    # an HTTP 200, so this must be checked explicitly.
    if data.get("error"):
        return None

    status = None
    track = data.get("shipment_track") or []
    if track and isinstance(track[0], dict):
        status = track[0].get("current_status")

    status_at = None
    location = None
    activities = data.get("shipment_track_activities") or []
    if activities and isinstance(activities[0], dict):
        latest = activities[0]
        # Prefer the activity text when the summary field is blank.
        status = status or latest.get("activity")
        status_at = latest.get("date")
        location = latest.get("location")

    if not status:
        return None

    is_rto, is_delivered = classify_tracking_status(status)
    return {
        "status": status,
        "status_at": status_at,
        "location": location,
        "is_rto": is_rto,
        "is_delivered": is_delivered,
    }


def fetch_tracking(awb_number: str, token: str) -> dict | None:
    """Fetch the current courier status for one AWB, or None if unavailable.

    Never raises: tracking is a best-effort enrichment, and one unknown AWB
    must not abort a sweep over hundreds of shipments.
    """
    if not awb_number:
        return None
    try:
        resp = _shiprocket_get(f"courier/track/awb/{awb_number}", token)
    except RuntimeError as e:
        logger.debug(f"  ⚠️ Tracking lookup failed for {awb_number}: {e}")
        return None

    try:
        payload = resp.json()
    except ValueError:
        logger.debug(f"  ⚠️ Tracking response for {awb_number} was not JSON.")
        return None

    return _parse_tracking_payload(payload)


def sync_tracking(email: str, password: str, limit: int | None = None,
                  refresh_settled: bool = False, dry_run: bool = False) -> dict:
    """Refresh courier status for shipments in freight_data.db.

    Only polls AWBs that are not already settled (delivered / RTO complete)
    unless refresh_settled is set, since a settled status never changes and
    every poll is an API call.

    Returns {"checked", "updated", "rto", "delivered", "unavailable"}.
    """
    from freight_db import FreightDB

    logger.info("🚚 Phase 4: Refreshing shipment tracking / RTO status...")
    if dry_run:
        logger.info("   (DRY RUN MODE - statuses will not be written)")

    db = FreightDB()

    # ── Step 0: backfill AWBs for shipments that were stored without one ──
    # Orders whose freight was recorded before a courier was assigned have
    # awb_number = NULL. Without an AWB, they are invisible to the tracking
    # loop below. Backfill from Shiprocket so they become trackable.
    missing_awb = db.get_shipments_missing_awb()
    if missing_awb:
        token = _get_api_token(email, password)
        if not token:
            raise RuntimeError("Shiprocket authentication failed")

        logger.info(f"🔗 Backfilling AWBs for {len(missing_awb)} shipment(s)...")
        backfilled = 0
        for entry in missing_awb:
            sr_id = entry["shiprocket_order_id"]
            try:
                resp = _shiprocket_get(f"orders/show/{sr_id}", token)
                data = resp.json().get("data", resp.json())
                shipments = data.get("shipments") or data.get("shipment") or {}
                if isinstance(shipments, dict):
                    shipments = [shipments] if shipments else []
                for s in shipments:
                    awb = s.get("awb")
                    if awb:
                        if not dry_run:
                            if db.update_awb(sr_id, awb):
                                backfilled += 1
                        else:
                            logger.info(f"   [DRY RUN] Would set AWB {awb} for SR#{sr_id}")
                            backfilled += 1
                        break
            except Exception as e:
                logger.debug(f"   ⚠️ Could not fetch AWB for SR#{sr_id}: {e}")
        logger.info(f"✅ AWB backfill: {backfilled}/{len(missing_awb)} updated.")
    else:
        token = None

    # ── Step 1: refresh tracking statuses ──
    pending = db.get_awbs_needing_tracking(limit=limit, refresh_settled=refresh_settled)
    stats = {"checked": 0, "updated": 0, "rto": 0, "delivered": 0, "unavailable": 0}

    if not pending:
        logger.info("✅ No shipments need a tracking refresh.")
        return stats

    if not token:
        token = _get_api_token(email, password)
    if not token:
        raise RuntimeError("Shiprocket authentication failed")

    logger.info(f"📦 Checking {len(pending)} shipment(s)...")

    for row in pending:
        awb = row["awb_number"]
        stats["checked"] += 1

        tracking = fetch_tracking(awb, token)
        if not tracking:
            stats["unavailable"] += 1
            continue

        if tracking["is_rto"]:
            stats["rto"] += 1
            logger.warning(
                f"   🔁 RTO: order {row['channel_order_id']} (AWB {awb}) "
                f"- {tracking['status']}"
            )
        elif tracking["is_delivered"]:
            stats["delivered"] += 1

        if dry_run:
            logger.info(
                f"   [DRY RUN] Would record {awb}: {tracking['status']}"
            )
            continue

        if db.update_tracking(
            awb,
            status=tracking["status"],
            status_at=tracking["status_at"],
            location=tracking["location"],
            is_rto=tracking["is_rto"],
            is_delivered=tracking["is_delivered"],
        ):
            stats["updated"] += 1

    logger.info(
        f"✅ Tracking refreshed: {stats['updated']}/{stats['checked']} updated, "
        f"{stats['delivered']} delivered, {stats['rto']} RTO, "
        f"{stats['unavailable']} unavailable."
    )
    return stats


def _generate_and_download_label(token: str, shipment_id: int, amazon_order_id: str, dry_run: bool = False) -> str | None:
    """
    Calls Shiprocket API to generate a label and downloads it locally.
    Returns the downloaded file path on success, None on failure.
    In dry-run mode, returns the path that would have been written.
    """
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    logger.debug(f"📄 Generating label for Order {amazon_order_id}..." + (" (dry-run)" if dry_run else ""))

    if dry_run:
        date_str = datetime.now().strftime("%d-%m-%Y")
        would_path = os.path.join(LABEL_DIR, date_str, f"{amazon_order_id}.pdf")
        logger.debug(f"📥 Would download label into {would_path} (dry-run)")
        return would_path

    # 1. Generate Label
    payload = {"shipment_id": [shipment_id]}
    try:
        resp = requests.post(
            f"{API_BASE}/courier/generate/label",
            headers=headers,
            json=payload,
            timeout=60
        )
    except requests.exceptions.RequestException as e:
        logger.error(f"❌ Label generation request failed: {e}")
        return None

    if resp.status_code != 200:
        logger.error(f"❌ Label generation failed ({_safe_error_snippet(resp)})")
        return None

    label_url = resp.json().get("label_url")
    if not label_url:
        logger.error(f"❌ No label_url in response for {amazon_order_id}")
        return None

    logger.debug(f"📥 Downloading label from: {label_url}")

    # 2. Download File
    try:
        file_resp = requests.get(label_url, timeout=30)
        if file_resp.status_code == 200:
            # Create date-based subdirectory: labels/DD-MM-YYYY
            date_str = datetime.now().strftime("%d-%m-%Y")
            target_folder = os.path.join(LABEL_DIR, date_str)

            if not os.path.exists(target_folder):
                os.makedirs(target_folder)

            file_path = os.path.join(target_folder, f"{amazon_order_id}.pdf")
            with open(file_path, "wb") as f:
                f.write(file_resp.content)
            logger.info(f"✅ Label saved to: {file_path}")
            return file_path
        else:
            logger.error(f"❌ Failed to download label file: {file_resp.status_code}")
            return None
    except Exception as e:
        logger.error(f"❌ Error downloading label: {str(e)}")
        return None



def _generate_and_download_invoice(token: str, sr_order_id: int, amazon_order_id: str, dry_run: bool = False) -> str | None:
    """
    Calls Shiprocket API to generate an invoice and downloads it locally.
    Returns the downloaded file path on success, None on failure.
    In dry-run mode, returns the path that would have been written.

    The endpoint takes Shiprocket ORDER ids, unlike the label and pickup
    endpoints, which take shipment ids.
    """
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    logger.debug(f"📄 Generating invoice for Order {amazon_order_id}..." + (" (dry-run)" if dry_run else ""))

    # Kept in a subfolder because the print phase prints every PDF that sits
    # directly in a date folder, and invoices must not come out as labels.
    date_str = datetime.now().strftime("%d-%m-%Y")
    target_folder = os.path.join(LABEL_DIR, date_str, "invoices")
    file_path = os.path.join(target_folder, f"{amazon_order_id}_invoice.pdf")

    if dry_run:
        logger.debug(f"📥 Would download invoice into {file_path} (dry-run)")
        return file_path

    # 1. Generate Invoice. This runs right after AWB assignment, so allow for
    # Shiprocket not having the order ready yet (reported as 400 or 404).
    MAX_ATTEMPTS = 3
    RETRY_DELAY = 5  # seconds
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            resp = requests.post(
                f"{API_BASE}/orders/print/invoice",
                headers=headers,
                json={"ids": [int(sr_order_id)]},
                timeout=60
            )
        except requests.exceptions.RequestException as e:
            logger.error(f"❌ Invoice generation request failed: {e}")
            return None

        if resp.status_code == 200:
            break

        if resp.status_code in (400, 404) and attempt < MAX_ATTEMPTS:
            logger.warning(
                f"⏳ Invoice not ready yet for {amazon_order_id} ({_safe_error_snippet(resp)}, "
                f"attempt {attempt}/{MAX_ATTEMPTS}), retrying in {RETRY_DELAY}s..."
            )
            time.sleep(RETRY_DELAY)
        else:
            logger.error(f"❌ Invoice generation failed ({_safe_error_snippet(resp)})")
            return None

    invoice_url = resp.json().get("invoice_url")
    if not invoice_url:
        logger.error(f"❌ No invoice_url in response for {amazon_order_id}")
        return None

    logger.debug(f"📥 Downloading invoice from: {invoice_url}")

    # 2. Download File
    try:
        file_resp = requests.get(invoice_url, timeout=30)
        if file_resp.status_code == 200:
            os.makedirs(target_folder, exist_ok=True)
            with open(file_path, "wb") as f:
                f.write(file_resp.content)
            logger.info(f"✅ Invoice saved to: {file_path}")
            return file_path
        else:
            logger.error(f"❌ Failed to download invoice file: {file_resp.status_code}")
            return None
    except Exception as e:
        logger.error(f"❌ Error downloading invoice: {str(e)}")
        return None


def _schedule_pickup(token: str, shipment_id: int, amazon_order_id: str, dry_run: bool = False):
    """
    Schedules a pickup for an assigned shipment on Shiprocket.
    """
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    logger.debug(f"📅 Scheduling pickup for Order {amazon_order_id}..." + (" (dry-run)" if dry_run else ""))

    if dry_run:
        logger.debug(f"✅ Would schedule pickup for shipment {shipment_id} (dry-run)")
        return

    payload = {"shipment_id": [shipment_id]}
    try:
        resp = requests.post(
            f"{API_BASE}/courier/generate/pickup",
            headers=headers,
            json=payload,
            timeout=45
        )
    except requests.exceptions.RequestException as e:
        logger.error(f"❌ Pickup scheduling request failed: {e}")
        return

    if resp.status_code == 200:
        logger.info(f"✅ Successfully scheduled pickup for Order {amazon_order_id}.")
    else:
        logger.error(f"❌ Pickup scheduling failed ({_safe_error_snippet(resp)})")


def _get_api_token(email: str, password: str) -> str | None:
    """Internal helper to get JWT token."""
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }

    auth_resp = requests.post(
        f"{API_BASE}/auth/login",
        json={"email": email, "password": password},
        headers=headers,
        timeout=config.HTTP_TIMEOUT
    )

    if auth_resp.status_code != 200:
        logger.error(f"❌ API Login failed ({_safe_error_snippet(auth_resp)})")
        return None

    return auth_resp.json().get("token")


def _fetch_orders(token: str) -> List[Dict]:
    """
    Internal helper to fetch all syncable orders.
    Raises RuntimeError on any page-fetch failure so partial data is never
    silently returned as complete.
    """
    orders = []

    order_list = []
    logger.info(
        f"📦 Fetching recent orders from API "
        f"(up to {config.SHIPROCKET_MAX_PAGES * config.SHIPROCKET_PAGE_SIZE})..."
    )

    for page in range(1, config.SHIPROCKET_MAX_PAGES + 1):
        params = {
            "page": page,
            "per_page": config.SHIPROCKET_PAGE_SIZE
        }

        try:
            orders_resp = _shiprocket_get("orders", token, params=params)
        except RuntimeError as e:
            logger.error(f"❌ Failed to fetch orders on page {page}: {e}")
            raise RuntimeError(f"Shiprocket order fetch failed on page {page}") from e

        data = orders_resp.json()
        page_orders = data.get("data", [])
        if not page_orders:
            break

        order_list.extend(page_orders)

    logger.info(f"📋 Retrieved {len(order_list)} total recent orders from API")

    for o in order_list:
        sr_id = str(o.get("id", ""))
        channel_id = str(o.get("channel_order_id", ""))

        # Only process Amazon orders (they typically look like 402-1234567-1234567)
        if not re.search(r'\b(\d{3}-\d{7}-\d{7})\b', channel_id):
            continue

        # Filter: We want any order that hasn't been shipped/delivered/cancelled yet.
        # This includes NEW, READY TO SHIP, PICKUP SCHEDULED, PICKUP GENERATED, AWB ASSIGNED, etc.
        status = str(o.get("status", "")).upper()
        # Broad list of active pre-shipment statuses
        ACTIVE_STATUSES = [
            "NEW", "READY TO SHIP", "PICKUP SCHEDULED", "PICKUP GENERATED",
            "AWB ASSIGNED", "PICKUP RESCHEDULED", "PICKUP ERROR", "MANIFEST GENERATED"
        ]
        if status not in ACTIVE_STATUSES:
            continue

        if o.get("channel_name") != config.AMAZON_CHANNEL_NAME:
            continue

        awb = ""
        courier = ""

        # 1. Try top-level awb_code
        if o.get("awb_code"):
            awb = o.get("awb_code")
            courier = o.get("courier_name")

        # 2. Try shipments array (common for Ready to Ship / Pickup Scheduled orders)
        if not awb:
            shipments = o.get("shipments", [])
            for shipment in shipments:
                if isinstance(shipment, dict) and shipment.get("awb"):
                    awb = shipment.get("awb")
                    # Try 'courier' then 'courier_name'
                    courier = shipment.get("courier") or shipment.get("courier_name")
                    break

        # 3. Try awb_data if still not found
        if not awb and o.get("awb_data"):
            awb_data = o.get("awb_data")
            if isinstance(awb_data, dict):
                awb = awb_data.get("awb_code")
                courier = awb_data.get("courier_name") or awb_data.get("courier")

        if awb:
            # Map couriers to consistent names similar to web scrape
            if courier:
                # Basic normalization
                if "delhivery" in courier.lower():
                    courier = "Delhivery Surface" if "surface" in courier.lower() else "Delhivery"
                elif "blue dart" in courier.lower() or "bluedart" in courier.lower():
                    courier = "Blue Dart Surface" if "surface" in courier.lower() else "Blue Dart"

        orders.append({
            "shiprocket_order_id": sr_id,
            "amazon_order_id": channel_id,
            "courier_name": courier,
            "awb_number": awb,
            "_status": status  # for debug printing
        })

    logger.info(f"✅ Extracted {len(orders)} Amazon orders with AWB data (excluding shipped/delivered)")

    return orders


def fetch_channel_shipments(email: str, password: str, channel_name: str,
                            days_back: int) -> list[dict]:
    """
    How Shiprocket handled one channel's orders created in the last `days_back` days.

    Returns one dict per Shiprocket order: {"order_number", "shiprocket_order_id",
    "awb_number", "freight", "charged_weight", "zone", "cancelled"}. Raises on
    authentication or page-fetch failure, so partial data is never returned.

    A cancelled order can still carry the freight quoted before it was
    cancelled, so check "cancelled" before trusting "freight".
    """
    token = _get_api_token(email, password)
    if not token:
        raise RuntimeError("Shiprocket authentication failed")

    today = datetime.now().date()
    params = {
        # Without explicit dates Shiprocket only returns the last 30 days.
        "from": (today - timedelta(days=days_back)).isoformat(),
        "to": today.isoformat(),
        "per_page": 200,  # API maximum
    }

    shipments = []
    page = 1
    while True:
        body = _shiprocket_get("orders", token, params={**params, "page": page}, timeout=60).json()
        for o in body.get("data") or []:
            if o.get("channel_name") != channel_name:
                continue
            shipment = next((s for s in o.get("shipments") or [] if isinstance(s, dict)), {})
            awb_data = o.get("awb_data") or {}
            charges = awb_data.get("charges") or {}
            shipments.append({
                "order_number": str(o.get("channel_order_id") or ""),
                "shiprocket_order_id": str(o.get("id") or ""),
                "awb_number": shipment.get("awb") or o.get("awb_code") or None,
                "freight": (_courier_float(charges, "freight_charges")
                            or _courier_float(charges, "billing_amount")),
                "charged_weight": awb_data.get("charged_weight"),
                "zone": charges.get("zone"),
                "cancelled": str(o.get("status", "")).upper().startswith("CANCEL"),
            })
        pagination = (body.get("meta") or {}).get("pagination") or {}
        if page >= int(pagination.get("total_pages") or 1):
            return shipments
        page += 1


def check_new_orders(email, password, channel_name: str = config.AMAZON_CHANNEL_NAME):
    """
    Query Shiprocket for any 'NEW' orders from the given channel.
    Does NOT modify anything. Raises on authentication or fetch failure.
    """
    token = _get_api_token(email, password)
    if not token:
        raise RuntimeError("Shiprocket authentication failed")

    logger.info(f"🔍 Checking Shiprocket for NEW {channel_name} orders...")
    # Fetch first 50 orders (usually enough for a quick check)
    resp = _shiprocket_get("orders", token,
                           params={"status": "NEW", "per_page": 50})

    data = resp.json()
    all_orders = data.get("data", [])

    # Filter for the channel
    return [
        o for o in all_orders
        if o.get("channel_name") == channel_name and o.get("status") == "NEW"
    ]


def _resolve_shiprocket_order_id(token: str, state_order_id: str) -> str | None:
    """Real Shiprocket order id for an order's sync_state.json id.

    Amazon orders are stored under their real Shiprocket id. WooCommerce ones
    are stored as "LIRIYA_<n>" / "THIRAL_<n>", which Shiprocket rejects, so the
    real id is looked up by store order number.

    Search spans every channel, and Woo order numbers repeat across stores, so
    only an exact number on this store's own channel is accepted. Anything
    looser could print another customer's label. Returns None if not found.
    """
    state_order_id = str(state_order_id)
    for prefix, channel_name in (
        (config.WOO_STATE_PREFIX, config.WOO_CHANNEL_NAME),
        (config.THIRAL_STATE_PREFIX, config.THIRAL_CHANNEL_NAME),
    ):
        if state_order_id.startswith(prefix):
            order_number = state_order_id.removeprefix(prefix)
            break
    else:
        return state_order_id

    # Amazon labels printed during a --liriya run were also stored as LIRIYA_<id>.
    if re.fullmatch(r"\d{3}-\d{7}-\d{7}", order_number):
        channel_name = config.AMAZON_CHANNEL_NAME

    resp = _shiprocket_get("orders", token, params={"search": order_number})
    for o in resp.json().get("data") or []:
        if (str(o.get("channel_order_id")) == order_number
                and o.get("channel_name") == channel_name):
            return str(o.get("id"))
    return None


def download_label_for_specific_order(email: str, password: str, shiprocket_order_id: str, amazon_order_id: str, dry_run: bool = False):
    """
    Force downloads label for a specific Shiprocket order ID using the show endpoint.
    Returns True only if a label file was actually downloaded (or would be, in dry-run).
    """
    token = _get_api_token(email, password)
    if not token:
        logger.error("❌ Authentication failed during force download.")
        return False

    logger.info(f"🔍 Fetching shipment details for Shiprocket Order {shiprocket_order_id}...")

    try:
        sr_order_id = _resolve_shiprocket_order_id(token, shiprocket_order_id)
        if not sr_order_id:
            logger.error(f"❌ Order {shiprocket_order_id} was not found on Shiprocket.")
            return False
        resp = _shiprocket_get(f"orders/show/{sr_order_id}", token)
    except RuntimeError as e:
        logger.error(f"❌ Failed to fetch order {shiprocket_order_id}: {e}")
        return False

    data = resp.json().get("data", {})
    shipments = data.get("shipments")
    sid = None
    if isinstance(shipments, dict):
        sid = shipments.get("id")
    elif isinstance(shipments, list) and len(shipments) > 0:
        sid = shipments[0].get("id")

    if not sid:
        logger.error(f"❌ No shipment ID found for order {shiprocket_order_id}")
        return False

    label_path = _generate_and_download_label(token, sid, amazon_order_id, dry_run)

    # Invoices are only wanted for Amazon orders, which are the ones stored
    # under a plain numeric Shiprocket id.
    if str(shiprocket_order_id).isdigit():
        _generate_and_download_invoice(token, sr_order_id, amazon_order_id, dry_run)

    return label_path is not None
