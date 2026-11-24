import json
import os
import sys

import pytest
from fastapi.testclient import TestClient
from unittest.mock import patch, mock_open

# Make the server package importable as `app` (matches how it runs in prod)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'server')))
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import config  # noqa: E402
from app import app  # noqa: E402

client = TestClient(app)


def _sse_events(response):
    """Parse an SSE body into the list of decoded JSON payloads."""
    events = []
    for line in response.text.splitlines():
        if line.startswith("data: "):
            events.append(json.loads(line[len("data: "):]))
    return events


def test_index_route():
    response = client.get("/")
    assert response.status_code == 200  # redirect followed
    assert "text/html" in response.headers["content-type"]


def test_shipments_route():
    response = client.get("/shipments")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]


def test_revenue_route():
    response = client.get("/revenue")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]


def test_dashboard_api_not_found():
    with patch("os.path.exists", return_value=False):
        response = client.get("/api/dashboard")
        assert response.status_code == 404
        assert response.json() == {"error": "Dashboard data not found. Please sync first."}


def test_dashboard_api_success():
    mock_data = {"summary": {"total_revenue": 100}}
    with patch("os.path.exists", return_value=True):
        with patch("builtins.open", mock_open(read_data='{"summary": {"total_revenue": 100}}')):
            response = client.get("/api/dashboard")
            assert response.status_code == 200
            assert response.json() == mock_data


# ── /api/state ──────────────────────────────────────────────────────────

def test_state_api_missing_file_returns_empty_state():
    response = client.get("/api/state")
    assert response.status_code == 200
    assert response.json() == {"last_sync": None, "orders": []}


def test_state_api_returns_orders(tmp_path):
    import app as app_mod
    state = {"last_sync": "2026-05-01T12:00:00+05:30",
             "orders": [{"shiprocket_order_id": "100", "amazon_order_id": "402-1"}]}
    with open(app_mod.STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f)

    response = client.get("/api/state")
    assert response.status_code == 200
    data = response.json()
    assert data["orders"] == state["orders"]


# ── /api/run: POST-only, JSON SSE protocol ──────────────────────────────

def test_run_api_get_returns_405():
    response = client.get("/api/run")
    assert response.status_code == 405
    assert "error" in response.json()


def test_run_api_post_invalid_cmd_yields_json_log_and_complete():
    response = client.post("/api/run", json={"cmd": "rm -rf /"})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")

    events = _sse_events(response)
    assert events[0]["event"] == "log"
    assert "Invalid command" in events[0]["text"]
    assert events[-1]["event"] == "complete"
    assert events[-1]["code"] != 0


def test_run_api_post_missing_orders_param():
    response = client.post("/api/run", json={"cmd": "sync-selected-amazon"})
    events = _sse_events(response)
    assert events[0]["event"] == "log"
    assert "Missing orders parameter" in events[0]["text"]
    assert events[-1] == {"event": "complete", "code": 1}


def test_run_api_post_invalid_orders_param():
    response = client.post(
        "/api/run",
        json={"cmd": "sync-selected-amazon", "orders": "402-1;DROP TABLE"},
    )
    events = _sse_events(response)
    assert "Invalid orders parameter" in events[0]["text"]
    assert events[-1]["event"] == "complete"


def test_run_api_rejects_when_lock_held():
    import app as app_mod
    with patch.object(app_mod, "acquire_sync_lock", return_value=None):
        response = client.post("/api/run", json={"cmd": "dry-run"})
        events = _sse_events(response)
        assert events[0] == {"event": "log", "text": "Another sync is already running"}
        assert events[-1] == {"event": "complete", "code": 1}


# ── DASHBOARD_TOKEN auth ────────────────────────────────────────────────

def test_api_requires_token_when_dashboard_token_set(monkeypatch):
    monkeypatch.setenv("DASHBOARD_TOKEN", "s3cret")

    # No token → 401
    response = client.get("/api/state")
    assert response.status_code == 401

    # Wrong token → 401
    response = client.get("/api/state", headers={"X-Dashboard-Token": "nope"})
    assert response.status_code == 401

    # Correct token via header → 200
    response = client.get("/api/state", headers={"X-Dashboard-Token": "s3cret"})
    assert response.status_code == 200

    # Correct token via query param → 200
    response = client.get("/api/state?token=s3cret")
    assert response.status_code == 200


def test_api_open_when_dashboard_token_unset(monkeypatch):
    monkeypatch.delenv("DASHBOARD_TOKEN", raising=False)
    response = client.get("/api/state")
    assert response.status_code == 200


def test_static_pages_not_behind_token(monkeypatch):
    monkeypatch.setenv("DASHBOARD_TOKEN", "s3cret")
    response = client.get("/shipments")
    assert response.status_code == 200


# ── /api/pending-orders ─────────────────────────────────────────────────

def _per_channel(by_channel):
    """check_new_orders stand-in returning a canned list per Shiprocket channel."""
    return lambda email, password, channel: by_channel.get(channel, [])


@patch('app.fetch_amazon_new_orders')
@patch('app.check_new_orders')
def test_pending_orders_api_includes_thiral(mock_check_new_orders, mock_fetch_amazon_new_orders):
    """Thiral orders are fetched from their own Shiprocket channel and tagged
    with the Thiral platform key; the bare store order id is what the UI sends back."""
    mock_fetch_amazon_new_orders.return_value = []
    mock_check_new_orders.side_effect = _per_channel({
        config.WOO_CHANNEL_NAME: [
            {"channel_order_id": "9274", "status": "NEW", "created_at": "2026-05-17T10:00:00Z"}],
        config.THIRAL_CHANNEL_NAME: [
            {"channel_order_id": "9274", "status": "NEW", "created_at": "2026-05-17T11:00:00Z",
             "payment_method": "cod", "cod": 1, "product_quantity": 3}],
    })

    data = client.get("/api/pending-orders").json()
    assert "errors" not in data
    by_source = {o["source"]: o for o in data["pending_orders"]}
    assert set(by_source) == {config.WOO_PLATFORM_KEY, config.THIRAL_PLATFORM_KEY}
    assert by_source[config.THIRAL_PLATFORM_KEY]["order_id"] == "9274"
    assert by_source[config.THIRAL_PLATFORM_KEY]["order_type"] == "COD"
    assert by_source[config.THIRAL_PLATFORM_KEY]["items"] == "3"


@patch('app.fetch_amazon_new_orders')
@patch('app.check_new_orders')
def test_pending_orders_api(mock_check_new_orders, mock_fetch_amazon_new_orders):
    mock_fetch_amazon_new_orders.return_value = [
        {
            "amazon_order_id": "402-1234567-8901234",
            "status": "Unshipped",
            "created_at": "2026-05-17T10:00:00Z",
            "items_unshipped": 2
        }
    ]
    mock_check_new_orders.side_effect = _per_channel({
        config.WOO_CHANNEL_NAME: [
            {
                "channel_order_id": "LIRIYA_123",
                "status": "NEW",
                "created_at": "2026-05-17T11:00:00Z"
            }
        ],
    })

    response = client.get("/api/pending-orders")
    assert response.status_code == 200

    data = response.json()
    assert "pending_orders" in data
    assert "errors" not in data

    orders = data["pending_orders"]
    assert len(orders) == 2

    # Sorted by date descending (11:00 before 10:00). 'source' carries the
    # configured platform key, not a hardcoded label.
    assert orders[0]["source"] == config.WOO_PLATFORM_KEY
    assert orders[0]["order_id"] == "LIRIYA_123"
    assert orders[1]["source"] == config.AMAZON_PLATFORM_KEY
    assert orders[1]["order_id"] == "402-1234567-8901234"


@patch('app.fetch_amazon_new_orders')
@patch('app.check_new_orders')
def test_pending_orders_api_reports_errors(mock_check_new_orders, mock_fetch_amazon_new_orders):
    """An upstream failure surfaces in the errors field instead of a 500."""
    mock_fetch_amazon_new_orders.side_effect = RuntimeError("SP-API down")
    mock_check_new_orders.side_effect = _per_channel({
        config.WOO_CHANNEL_NAME: [
            {"channel_order_id": "LIRIYA_9", "status": "NEW",
             "created_at": "2026-05-17T11:00:00Z"},
        ],
    })

    response = client.get("/api/pending-orders")
    assert response.status_code == 200

    data = response.json()
    assert len(data["pending_orders"]) == 1
    assert any("amazon" in e and "SP-API down" in e for e in data["errors"])


# ──────────────────────────────────────────────────
# /api/track — order id / AWB → AWB + tracking details
# ──────────────────────────────────────────────────

def _write_state(orders):
    import app as app_mod
    with open(app_mod.STATE_FILE, "w", encoding="utf-8") as f:
        json.dump({"last_sync": "2026-07-30T10:00:00+05:30", "orders": orders}, f)


def _shipped_order(order_id="402-1234567-1234567", awb="AWB123", freight=62.5):
    from freight_db import FreightDB
    _write_state([{
        "shiprocket_order_id": "100", "amazon_order_id": order_id,
        "awb_number": awb, "courier_name": "Delhivery Surface",
        "synced_to_amazon": True, "label_printed": True,
    }])
    FreightDB().insert_freight(order_id, "100", awb, freight)
    return order_id, awb


def test_track_returns_awb_and_tracking_for_order_id():
    from freight_db import FreightDB
    order_id, awb = _shipped_order()
    FreightDB().update_tracking(awb, "Delivered", status_at="2026-07-29 12:00",
                                location="Chennai", is_delivered=True)

    res = client.get(f"/api/track/{order_id}")
    assert res.status_code == 200
    data = res.json()
    assert data["order_id"] == order_id
    assert data["awb_number"] == awb
    assert data["courier_name"] == "Delhivery Surface"
    assert data["tracking_status"] == "Delivered"
    assert data["tracking_location"] == "Chennai"
    assert data["freight_amount"] == 62.5
    assert data["is_delivered"] is True
    assert data["is_rto"] is False
    assert data["refreshed"] is False


def test_track_accepts_awb_as_the_query():
    from freight_db import FreightDB
    order_id, awb = _shipped_order()
    FreightDB().update_tracking(awb, "In Transit")

    data = client.get(f"/api/track/{awb}").json()
    assert data["order_id"] == order_id
    assert data["awb_number"] == awb
    assert data["tracking_status"] == "In Transit"


def test_track_rto_order_is_not_reported_as_delivered():
    """'RTO Delivered' must surface as a return, not a completed sale."""
    from freight_db import FreightDB
    order_id, awb = _shipped_order()
    FreightDB().update_tracking(awb, "RTO Delivered", is_rto=True, is_delivered=True)

    data = client.get(f"/api/track/{order_id}").json()
    assert data["is_rto"] is True


def test_track_order_with_no_tracking_yet():
    """A shipped order that --track has not covered yet still resolves its AWB."""
    order_id, awb = _shipped_order()

    data = client.get(f"/api/track/{order_id}").json()
    assert data["awb_number"] == awb
    assert data["tracking_status"] is None
    assert data["is_delivered"] is False


def test_track_order_in_state_without_awb():
    _write_state([{"shiprocket_order_id": "100", "amazon_order_id": "402-noawb",
                   "awb_number": "No AWB"}])
    data = client.get("/api/track/402-noawb").json()
    assert data["awb_number"] is None
    assert data["order_id"] == "402-noawb"


def test_track_unknown_order_returns_404():
    _write_state([])
    res = client.get("/api/track/402-does-not-exist")
    assert res.status_code == 404
    assert "No shipment found" in res.json()["detail"]


def test_track_rejects_malformed_identifier():
    res = client.get("/api/track/..%2F..%2Fetc%2Fpasswd")
    assert res.status_code in (400, 404)
    if res.status_code == 400:
        assert "Invalid" in res.json()["detail"]


def test_track_refresh_polls_courier_and_persists():
    order_id, awb = _shipped_order()

    tracking = {"status": "RTO Initiated", "status_at": "2026-07-30 09:00",
                "location": "Hub", "is_rto": True, "is_delivered": False}
    with patch("shiprocket_api._get_api_token", return_value="tok"), \
         patch("shiprocket_api.fetch_tracking", return_value=tracking):
        res = client.post(f"/api/track/{order_id}/refresh")

    assert res.status_code == 200
    data = res.json()
    assert data["refreshed"] is True
    assert data["is_rto"] is True
    assert data["tracking_status"] == "RTO Initiated"

    # Persisted, so the plain GET now returns it too.
    assert client.get(f"/api/track/{order_id}").json()["tracking_status"] == "RTO Initiated"


def test_track_refresh_reports_courier_with_no_data():
    order_id, _ = _shipped_order()
    with patch("shiprocket_api._get_api_token", return_value="tok"), \
         patch("shiprocket_api.fetch_tracking", return_value=None):
        data = client.post(f"/api/track/{order_id}/refresh").json()

    assert data["refreshed"] is False
    assert "no tracking data" in data["refresh_error"].lower()


def test_track_refresh_reports_auth_failure():
    order_id, _ = _shipped_order()
    with patch("shiprocket_api._get_api_token", return_value=None):
        data = client.post(f"/api/track/{order_id}/refresh").json()

    assert data["refreshed"] is False
    assert "authentication failed" in data["refresh_error"].lower()


def test_track_refresh_without_awb_does_not_call_courier():
    _write_state([{"shiprocket_order_id": "100", "amazon_order_id": "402-noawb",
                   "awb_number": "No AWB"}])
    with patch("shiprocket_api.fetch_tracking") as poll:
        data = client.post("/api/track/402-noawb/refresh").json()

    poll.assert_not_called()
    assert "No AWB assigned" in data["refresh_error"]


def test_track_refresh_unknown_order_returns_404():
    _write_state([])
    assert client.post("/api/track/402-nope/refresh").status_code == 404


def test_track_command_is_allowlisted():
    import app as app_mod
    assert app_mod.CMD_MAP["track"][-1] == "--track"
