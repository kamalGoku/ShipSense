import json
import os
import pytest
import requests
from unittest.mock import patch, MagicMock

import config
import sync_dashboard
from sync_dashboard import (
    load_product_costs,
    load_freight_costs,
    fetch_woocommerce_orders,
    sync_data,
    _sync_amazon_to_db,
    _normalize_amazon_order,
)
from freight_db import FreightDB
from order_db import OrderDB


WOO_ENV = {
    'WOOCOMMERCE_STORE_URL': 'https://liriya.example',
    'WOOCOMMERCE_CONSUMER_KEY': 'x',
    'WOOCOMMERCE_CONSUMER_SECRET': 'x',
}


def _read_output():
    with open(sync_dashboard.DATA_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def _ok_json(data):
    resp = MagicMock(spec=requests.Response)
    resp.status_code = 200
    resp.json.return_value = data
    resp.raise_for_status.return_value = None
    return resp


# ── loaders ─────────────────────────────────────────────────────────────

def test_load_product_costs(tmp_path):
    # cwd is tmp_path (see conftest); COSTS_FILE is a relative path.
    with open(sync_dashboard.COSTS_FILE, "w", encoding="utf-8") as f:
        f.write("sku,product_name,cost_price\nSKU1,Product 1,120.50\nSKU2,Product 2,invalid_cost\n")
    costs = load_product_costs()
    assert costs == {"SKU1": 120.50}


@pytest.mark.parametrize("header", [
    "SKU,Product Name,Cost",          # the real spreadsheet export
    "\ufeffSKU,Product Name,Cost",    # same, saved with a BOM
    " Sku , Product Name , Cost Price ",
])
def test_load_product_costs_accepts_spreadsheet_headers(header):
    with open(sync_dashboard.COSTS_FILE, "w", encoding="utf-8") as f:
        f.write(f"{header}\nSKU1,Product 1,120.50\nSKU2,Product 2\n")
    assert load_product_costs() == {"SKU1": 120.50}


def test_load_product_costs_warns_when_nothing_is_usable(caplog):
    with open(sync_dashboard.COSTS_FILE, "w", encoding="utf-8") as f:
        f.write("Item,Price\nSKU1,120.50\n")
    assert load_product_costs() == {}
    assert "no usable costs" in caplog.text


def test_load_product_costs_missing_file():
    assert load_product_costs() == {}


def test_load_freight_costs_reads_from_db():
    """load_freight_costs is DB-backed now (the CSV era is over)."""
    db = FreightDB()
    db.insert_freight(
        channel_order_id="402-123", shiprocket_order_id="900",
        awb_number="12345", freight_amount=150.0,
    )
    freight = load_freight_costs()
    assert freight["12345"] == 150.0
    assert freight["402-123"] == 150.0


# ── fetch_woocommerce_orders ────────────────────────────────────────────

@patch("requests.get")
def test_fetch_woocommerce_orders_success(mock_get):
    mock_get.return_value = _ok_json(
        [{"id": 9310, "status": "completed", "total": "749.00"}]
    )
    with patch.dict('os.environ', WOO_ENV):
        orders = fetch_woocommerce_orders()
        assert len(orders) == 1
        assert orders[0]["id"] == 9310


@patch("requests.get")
def test_fetch_woocommerce_orders_pagination(mock_get):
    page1 = _ok_json([{"id": i, "status": "completed", "total": "100.00"} for i in range(100)])
    page2 = _ok_json([{"id": 100 + i, "status": "completed", "total": "100.00"} for i in range(5)])
    mock_get.side_effect = [page1, page2]

    with patch.dict('os.environ', WOO_ENV):
        orders = fetch_woocommerce_orders()
        assert len(orders) == 105
        assert mock_get.call_count == 2
        args1, kwargs1 = mock_get.call_args_list[0]
        args2, kwargs2 = mock_get.call_args_list[1]
        assert kwargs1["params"]["page"] == 1
        assert kwargs2["params"]["page"] == 2


def test_fetch_woocommerce_orders_raises_without_credentials(monkeypatch):
    for var in WOO_ENV:
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(ValueError):
        fetch_woocommerce_orders()


@patch("requests.get")
def test_fetch_woocommerce_orders_raises_on_http_error(mock_get):
    resp = MagicMock(spec=requests.Response)
    resp.status_code = 500
    resp.raise_for_status.side_effect = requests.HTTPError("500", response=resp)
    mock_get.return_value = resp
    with patch.dict('os.environ', WOO_ENV):
        with pytest.raises(requests.HTTPError):
            fetch_woocommerce_orders()


# ── watermark semantics ─────────────────────────────────────────────────

def test_watermark_not_advanced_when_amazon_fetch_raises():
    order_db = OrderDB()
    with patch.object(order_db, "set_last_synced_timestamp", wraps=order_db.set_last_synced_timestamp) as spy:
        with patch("sync_dashboard.fetch_amazon_all_orders", side_effect=requests.ConnectionError("boom")):
            with pytest.raises(requests.ConnectionError):
                _sync_amazon_to_db(order_db)
        spy.assert_not_called()
    assert order_db.get_last_synced_timestamp("amazon") is None


def test_watermark_advanced_on_successful_amazon_sync():
    order_db = OrderDB()
    with patch.object(order_db, "set_last_synced_timestamp", wraps=order_db.set_last_synced_timestamp) as spy:
        with patch("sync_dashboard.fetch_amazon_all_orders", return_value=[
            {"amazon_order_id": "402-1", "status": "Shipped", "created_at": "2026-05-18T10:00:00Z"},
        ]), patch("sync_dashboard.get_order_items_details", return_value=[
            {"sku": "SKU1", "price": 500.0, "quantity": 1, "title": "Item 1"},
        ]), patch("sync_dashboard.fetch_order_finances", return_value={
            "fees": 100.0, "refunds": 0.0, "fetched": True,
        }), patch("sync_dashboard.time.sleep"):
            _sync_amazon_to_db(order_db)
        spy.assert_called_once()
        assert spy.call_args[0][1] == "amazon"
    assert order_db.get_last_synced_timestamp("amazon") is not None


def test_watermark_not_advanced_when_per_order_upsert_fails_mid_delta():
    """One order in the delta failing must hold the watermark back."""
    order_db = OrderDB()

    def items_for(order_id):
        if order_id == "402-bad":
            return []  # triggers "no order items returned by SP-API"
        return [{"sku": "SKU1", "price": 500.0, "quantity": 1, "title": "Item 1"}]

    with patch.object(order_db, "set_last_synced_timestamp", wraps=order_db.set_last_synced_timestamp) as spy:
        with patch("sync_dashboard.fetch_amazon_all_orders", return_value=[
            {"amazon_order_id": "402-good", "status": "Shipped", "created_at": "2026-05-18T10:00:00Z"},
            {"amazon_order_id": "402-bad", "status": "Shipped", "created_at": "2026-05-18T11:00:00Z"},
        ]), patch("sync_dashboard.get_order_items_details", side_effect=items_for), \
             patch("sync_dashboard.fetch_order_finances", return_value={
                 "fees": 100.0, "refunds": 0.0, "fetched": True,
             }), patch("sync_dashboard.time.sleep"):
            _sync_amazon_to_db(order_db)
        spy.assert_not_called()

    assert order_db.get_last_synced_timestamp("amazon") is None
    # The good order was still cached (upserts are idempotent, refetch is safe)
    assert order_db.get_order("402-good") is not None


# ── sync_data end-to-end (mocked at fetch boundaries) ───────────────────

def _run_sync(amazon_orders=None, woo_orders=None, items=None, finances=None,
              amazon_exc=None, woo_exc=None):
    """Run sync_data with the platform fetchers mocked at the module boundary."""
    amazon_mock = (
        MagicMock(side_effect=amazon_exc) if amazon_exc
        else MagicMock(return_value=amazon_orders or [])
    )
    woo_mock = (
        MagicMock(side_effect=woo_exc) if woo_exc
        else MagicMock(return_value=woo_orders or [])
    )
    items_mock = (
        MagicMock(side_effect=items) if callable(items)
        else MagicMock(return_value=items if items is not None else [])
    )
    finances_mock = (
        MagicMock(side_effect=finances) if callable(finances)
        else MagicMock(return_value=finances if finances is not None
                       else {"fees": 0.0, "refunds": 0.0, "fetched": True})
    )
    with patch("sync_dashboard.fetch_amazon_all_orders", amazon_mock), \
         patch("sync_dashboard.fetch_woocommerce_orders", woo_mock), \
         patch("sync_dashboard.get_order_items_details", items_mock), \
         patch("sync_dashboard.fetch_order_finances", finances_mock), \
         patch("sync_dashboard.fetch_api_freight_costs", return_value={}), \
         patch("sync_dashboard.time.sleep"):
        sync_data()
    return _read_output()


def test_sync_data_success():
    with open(sync_dashboard.COSTS_FILE, "w", encoding="utf-8") as f:
        f.write("sku,product_name,cost_price\nSKU1,Product 1,100.0\n")
    FreightDB().insert_freight(
        channel_order_id="402-123", shiprocket_order_id="1",
        awb_number=None, freight_amount=50.0,
    )

    out = _run_sync(
        amazon_orders=[{"amazon_order_id": "402-123", "status": "Shipped",
                        "created_at": "2026-05-18T10:00:00Z"}],
        items=[{"sku": "SKU1", "price": 500.0, "quantity": 1, "title": "Item 1"}],
        finances={"fees": 125.0, "refunds": 0.0, "fetched": True},
    )

    assert out["summary"]["total_orders"] == 1
    assert out["summary"]["total_revenue"] == 500.0
    # Profit = 500 (rev) - 100 (cost) - 125 (fees) - 50 (ship) = 225
    assert out["summary"]["total_profit"] == 225.0
    assert out["orders"][0]["fees_estimated"] is False


def test_sync_data_first_run_woo_orders_in_same_run_output():
    """Empty DB → sync → the just-fetched Woo orders appear in THIS run's
    output (cache is read after both upserts)."""
    out = _run_sync(
        amazon_orders=[],
        woo_orders=[{
            "id": 9310,
            "status": "completed",
            "date_created": "2026-05-20T12:00:00",
            "date_modified": "2026-05-20T12:00:00",
            "line_items": [{"sku": "SKU1", "quantity": 1, "price": "600.00",
                            "total": "600.00", "name": "Item 1"}],
        }],
    )

    woo_ids = [o["amazon_order_id"] for o in out["orders"]
               if o["platform"] == config.WOO_PLATFORM_KEY]
    assert "9310" in woo_ids
    assert out["summary"]["total_orders"] == 1
    assert out["summary"]["total_revenue"] == 600.0


THIRAL_ENV = {
    'THIRAL_WOOCOMMERCE_STORE_URL': 'https://thiral.example',
    'THIRAL_WOOCOMMERCE_CONSUMER_KEY': 'tk',
    'THIRAL_WOOCOMMERCE_CONSUMER_SECRET': 'ts',
}


@pytest.fixture(autouse=True)
def _no_real_thiral_credentials(monkeypatch):
    """Keep tests hermetic: a developer's real THIRAL_WOOCOMMERCE_* keys from
    .env must not make every sync test fetch Thiral too."""
    for var in THIRAL_ENV:
        monkeypatch.delenv(var, raising=False)


def _woo_order(order_id, total):
    return {
        "id": order_id, "status": "completed",
        "date_created": "2026-05-20T12:00:00", "date_modified": "2026-05-20T12:00:00",
        "line_items": [{"sku": "SKU1", "quantity": 1, "price": total,
                        "total": total, "name": "Item 1"}],
    }


def test_sync_data_thiral_order_does_not_collide_with_liriya_order_number():
    """Liriya #9310 and Thiral #9310 are different orders; both must be kept."""
    def fake_fetch(days_back=None, modified_after=None, env_prefix=""):
        return [_woo_order(9310, "900.00" if env_prefix else "600.00")]

    out = None
    with patch.dict('os.environ', THIRAL_ENV), \
         patch("sync_dashboard.fetch_amazon_all_orders", return_value=[]), \
         patch("sync_dashboard.fetch_woocommerce_orders", side_effect=fake_fetch), \
         patch("sync_dashboard.fetch_api_freight_costs", return_value={}), \
         patch("sync_dashboard.fetch_channel_shipments", return_value=[]), \
         patch("sync_dashboard.time.sleep"):
        sync_data()
    out = _read_output()

    by_platform = {o["platform"]: o for o in out["orders"]}
    assert by_platform[config.WOO_PLATFORM_KEY]["amazon_order_id"] == "9310"
    assert by_platform[config.WOO_PLATFORM_KEY]["sale_price"] == 600.0
    assert by_platform[config.THIRAL_PLATFORM_KEY]["amazon_order_id"] == "THIRAL_9310"
    assert by_platform[config.THIRAL_PLATFORM_KEY]["sale_price"] == 900.0
    assert out["summary"]["total_revenue"] == 1500.0
    assert out["platform_breakdown"][config.THIRAL_PLATFORM_KEY]["orders"] == 1
    assert OrderDB().get_last_synced_timestamp("woocommerce_thiral") is not None


# ── Thiral freight: Shiprocket's charge, else the assumed average ────────

def _sr_shipment(number, freight=None, awb=None, cancelled=False):
    return {"order_number": str(number), "shiprocket_order_id": f"9{number}",
            "awb_number": awb, "freight": freight, "charged_weight": None,
            "zone": None, "cancelled": cancelled}


def _run_thiral_sync(thiral_orders, shipments):
    """Sync one Liriya order (#1) plus the given Thiral orders; {order id: row}."""
    def fake_fetch(days_back=None, modified_after=None, env_prefix=""):
        return thiral_orders if env_prefix else [_woo_order(1, "600.00")]

    freight = ({"side_effect": shipments} if isinstance(shipments, Exception)
               else {"return_value": shipments})
    with patch.dict('os.environ', THIRAL_ENV), \
         patch("sync_dashboard.fetch_amazon_all_orders", return_value=[]), \
         patch("sync_dashboard.fetch_woocommerce_orders", side_effect=fake_fetch), \
         patch("sync_dashboard.fetch_api_freight_costs", return_value={}), \
         patch("sync_dashboard.fetch_channel_shipments", **freight):
        sync_data()
    return {o["amazon_order_id"]: o for o in _read_output()["orders"]}


def test_thiral_shiprocket_order_uses_billed_freight_not_the_flat_rate():
    rows = _run_thiral_sync([_woo_order(10, "421.00")],
                            [_sr_shipment(10, freight=161.26, awb="AWB10")])
    assert rows["THIRAL_10"]["shipping_cost"] == 161.26
    assert rows["THIRAL_10"]["shipping_estimated"] is False
    # Stored with its AWB, so --track can follow it too.
    assert FreightDB().get_shipment("THIRAL_10")["awb_number"] == "AWB10"


def test_thiral_offline_order_assumes_average_courier_cost():
    with open(sync_dashboard.COSTS_FILE, "w", encoding="utf-8") as f:
        f.write("SKU,Product Name,Cost\nSKU1,Product 1,100\n")
    # #10 never left Shiprocket's NEW state; #11 is not on Shiprocket at all.
    rows = _run_thiral_sync([_woo_order(10, "500.00"), _woo_order(11, "500.00")],
                            [_sr_shipment(10)])
    for order_id in ("THIRAL_10", "THIRAL_11"):
        assert rows[order_id]["shipping_cost"] == 70.0
        assert rows[order_id]["shipping_estimated"] is True
        # 500 - 100 cost - 10 gateway fee - 70 courier
        assert rows[order_id]["profit"] == 320.0
    # The assumption is Thiral's alone.
    assert rows["1"]["shipping_cost"] == 0.0
    assert rows["1"]["shipping_estimated"] is False


def test_thiral_order_cancelled_on_shiprocket_drops_its_stale_freight():
    """Cancelled on Shiprocket and sent by another courier: the freight recorded
    while it was assigned was never billed."""
    FreightDB().insert_freight("THIRAL_10", "910", None, 118.72)
    rows = _run_thiral_sync([_woo_order(10, "678.00")],
                            [_sr_shipment(10, freight=118.72, cancelled=True)])
    assert rows["THIRAL_10"]["shipping_cost"] == 70.0
    assert FreightDB().get_shipment("THIRAL_10")["freight_amount"] == 0.0


def test_thiral_reshipped_order_keeps_the_live_shipment_freight():
    rows = _run_thiral_sync([_woo_order(10, "678.00")],
                            [_sr_shipment(10, freight=90.0, awb="NEW"),
                             _sr_shipment(10, freight=118.72, cancelled=True)])
    assert rows["THIRAL_10"]["shipping_cost"] == 90.0


def test_thiral_cancelled_order_has_no_courier_cost():
    cancelled = {**_woo_order(10, "299.00"), "status": "cancelled"}
    rows = _run_thiral_sync([cancelled], [])
    assert rows["THIRAL_10"]["shipping_cost"] == 0.0
    assert rows["THIRAL_10"]["shipping_estimated"] is False


def test_thiral_freight_lookup_failure_keeps_recorded_freight():
    FreightDB().insert_freight("THIRAL_10", "910", "AWB10", 131.76)
    rows = _run_thiral_sync([_woo_order(10, "898.00"), _woo_order(11, "500.00")],
                            RuntimeError("Shiprocket down"))
    assert rows["THIRAL_10"]["shipping_cost"] == 131.76
    assert rows["THIRAL_11"]["shipping_cost"] == 70.0


def test_sync_data_skips_thiral_without_credentials(monkeypatch):
    for var in THIRAL_ENV:
        monkeypatch.delenv(var, raising=False)
    out = _run_sync(woo_orders=[_woo_order(9310, "600.00")])
    assert config.THIRAL_PLATFORM_KEY not in out["platform_breakdown"]
    assert OrderDB().get_last_synced_timestamp("woocommerce_thiral") is None


@patch('sync_dashboard.requests.get')
def test_fetch_woocommerce_orders_uses_prefixed_credentials(mock_get):
    mock_get.return_value = MagicMock(status_code=200, json=lambda: [])
    with patch.dict('os.environ', THIRAL_ENV):
        fetch_woocommerce_orders(env_prefix="THIRAL_")
    assert mock_get.call_args.args[0] == "https://thiral.example/wp-json/wc/v3/orders"
    assert mock_get.call_args.kwargs["auth"].username == "tk"


def test_fetch_woocommerce_orders_prefixed_raises_without_credentials(monkeypatch):
    for var in THIRAL_ENV:
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(ValueError, match="THIRAL_WOOCOMMERCE"):
        fetch_woocommerce_orders(env_prefix="THIRAL_")


def test_sync_data_renders_cached_data_when_amazon_fetch_fails():
    # Pre-populate the cache with an already-synced order
    OrderDB().upsert_order(
        order_id="402-cached", platform=config.AMAZON_PLATFORM_KEY,
        status="Shipped", created_at="2026-05-18T10:00:00Z",
        updated_at="2026-05-18T10:00:00Z",
        items=[{"sku": "SKU1", "price": 500.0, "quantity": 1, "title": "Item 1"}],
        finances={"fees": 100.0, "refunds": 0.0, "fetched": True},
    )

    out = _run_sync(amazon_exc=requests.ConnectionError("boom"))

    assert out["summary"]["total_orders"] == 1
    assert out["orders"][0]["amazon_order_id"] == "402-cached"
    # Watermark untouched
    assert OrderDB().get_last_synced_timestamp("amazon") is None


def test_sync_data_detailed_scenarios():
    with open(sync_dashboard.COSTS_FILE, "w", encoding="utf-8") as f:
        f.write("sku,product_name,cost_price\nSKU1,Product 1,100.0\nSKU2,Product 2,200.0\n")

    fdb = FreightDB()
    fdb.insert_freight(channel_order_id="402-shipped-fees", shiprocket_order_id="1",
                       awb_number=None, freight_amount=40.0)
    fdb.insert_freight(channel_order_id="402-shipped-fallback", shiprocket_order_id="2",
                       awb_number=None, freight_amount=30.0)
    fdb.insert_freight(channel_order_id=None, shiprocket_order_id="3",
                       awb_number="AWB-WOO-SHIPPED", freight_amount=25.0)

    # sync_state maps the Woo order to its AWB for freight lookup
    import state_manager
    state_manager.save_state({"orders": [
        {"shiprocket_order_id": "3", "amazon_order_id": "9310",
         "awb_number": "AWB-WOO-SHIPPED"},
    ]})

    # A legacy cached order whose finances were never really fetched
    # (no 'fetched' flag, zero fees) → estimated-fees path in normalize.
    OrderDB().upsert_order(
        order_id="402-shipped-fallback", platform=config.AMAZON_PLATFORM_KEY,
        status="Shipped", created_at="2026-05-18T11:00:00Z",
        updated_at="2026-05-18T11:00:00Z",
        items=[{"sku": "SKU2", "price": 800.0, "quantity": 1, "title": "Item 2"}],
        finances={"total_amazon_fees": 0.0, "total_refunds": 0.0},
    )

    def items_for(order_id):
        return {
            "402-shipped-fees": [{"sku": "SKU1", "price": 500.0, "quantity": 1, "title": "Item 1"}],
            "402-canceled": [{"sku": "SKU1", "price": 500.0, "quantity": 1, "title": "Item 1"}],
        }.get(order_id, [])

    def finances_for(order_id):
        if order_id == "402-shipped-fees":
            return {"fees": 150.0, "refunds": 0.0, "fetched": True}
        # Legacy fallback order re-fetch also fails this run; its cached
        # legacy record still renders with estimated fees.
        raise requests.HTTPError("500")

    out = _run_sync(
        amazon_orders=[
            {"amazon_order_id": "402-shipped-fees", "status": "Shipped", "created_at": "2026-05-18T10:00:00Z"},
            # In the delta too: its finances re-fetch fails, exercising both
            # the estimated-fees render AND the watermark hold-back.
            {"amazon_order_id": "402-shipped-fallback", "status": "Shipped", "created_at": "2026-05-18T11:00:00Z"},
            {"amazon_order_id": "402-canceled", "status": "Canceled", "created_at": "2026-05-19T10:00:00Z"},
        ],
        woo_orders=[
            {
                "id": 9310, "status": "completed",
                "date_created": "2026-05-20T12:00:00",
                "line_items": [{"sku": "SKU1", "quantity": 1, "price": "600.00",
                                "total": "600.00", "name": "Item 1"}],
            },
            {
                "id": 9311, "status": "cancelled",
                "date_created": "2026-05-20T13:00:00",
                "line_items": [{"sku": "SKU2", "quantity": 1, "price": "400.00",
                                "total": "400.00", "name": "Item 2"}],
            },
        ],
        items=items_for,
        finances=finances_for,
    )

    summary = out["summary"]
    assert summary["total_orders"] == 5
    assert summary["total_shipped"] == 3
    assert summary["total_cancelled"] == 2
    # Revenue: 500 + 800 (Amazon shipped) + 600 (Woo shipped) = 1900
    assert summary["total_revenue"] == 1900.0
    # Fees: 150 real + 200 estimated (800*0.25) + 12 gateway (600*0.02) = 362
    assert summary["total_amazon_fees"] == 362.0
    # Shipping: 40 + 30 + 25 = 95
    assert summary["total_shipping_cost"] == 95.0
    # Profit: (500-100-150-40) + (800-200-200-30) + (600-100-12-25) = 1043
    assert summary["total_profit"] == 1043.0

    by_id = {o["amazon_order_id"]: o for o in out["orders"]}
    assert by_id["402-shipped-fees"]["fees_estimated"] is False
    assert by_id["402-shipped-fallback"]["fees_estimated"] is True

    # The failed finances fetch means the Amazon watermark did NOT advance
    assert OrderDB().get_last_synced_timestamp("amazon") is None
    assert OrderDB().get_last_synced_timestamp("woocommerce") is not None


# ── full/partial refund branch (via the normalize/aggregate path) ───────

def _cached_amazon_order(order_id, refunds, fees=50.0, price=500.0):
    return {
        "order_id": order_id,
        "platform": config.AMAZON_PLATFORM_KEY,
        "status": "Shipped",
        "created_at": "2026-05-18T10:00:00Z",
        "updated_at": "2026-05-18T10:00:00Z",
        "items": [{"sku": "SKU1", "price": price, "quantity": 1, "title": "Item 1"}],
        "finances": {"fees": fees, "refunds": refunds, "fetched": True},
    }


def test_full_refund_zeroes_cogs_and_accrues_cancellation_fees():
    """Refund within FULL_REFUND_TOLERANCE of sale price zeroes COGS and
    the order's fees roll into platform cancellation_fees."""
    o = OrderDB()
    cached = _cached_amazon_order("402-full", refunds=500.0)
    o.upsert_order(order_id=cached["order_id"], platform=cached["platform"],
                   status=cached["status"], created_at=cached["created_at"],
                   updated_at=cached["updated_at"], items=cached["items"],
                   finances=cached["finances"])

    with open(sync_dashboard.COSTS_FILE, "w", encoding="utf-8") as f:
        f.write("sku,product_name,cost_price\nSKU1,Product 1,100.0\n")

    out = _run_sync(amazon_orders=[])

    order = out["orders"][0]
    assert order["product_cost"] == 0.0            # COGS recovered
    # Profit = 500 - 0 (cogs) - 50 (fees) - 0 (ship) - 500 (refund) = -50
    assert order["profit"] == -50.0
    pb = out["platform_breakdown"][config.AMAZON_PLATFORM_KEY]
    assert pb["cancellation_fees"] == 50.0


def test_full_refund_within_tolerance():
    product_costs = {"SKU1": 100.0}
    cached = _cached_amazon_order(
        "402-tol", refunds=500.0 - config.FULL_REFUND_TOLERANCE
    )
    norm = _normalize_amazon_order(cached, product_costs, {}, {})
    assert norm["is_full_refund"] is True
    assert norm["product_cost"] == 0.0


def test_partial_refund_keeps_cogs():
    product_costs = {"SKU1": 100.0}
    cached = _cached_amazon_order("402-partial", refunds=200.0)
    norm = _normalize_amazon_order(cached, product_costs, {}, {})
    assert norm["is_full_refund"] is False
    assert norm["product_cost"] == 100.0
    # Profit = 500 - 100 - 50 - 0 - 200 = 150
    assert norm["profit"] == 150.0


# ── fees_estimated flag ─────────────────────────────────────────────────

def test_fees_estimated_true_when_finances_unavailable():
    cached = _cached_amazon_order("402-nofin", refunds=0.0)
    cached["finances"] = None  # never fetched
    norm = _normalize_amazon_order(cached, {}, {}, {})
    assert norm["fees_estimated"] is True
    assert norm["fees"] == round(500.0 * config.ESTIMATED_AMAZON_FEE_RATE, 2)


def test_fees_estimated_false_with_real_fees():
    cached = _cached_amazon_order("402-fin", refunds=0.0, fees=75.0)
    norm = _normalize_amazon_order(cached, {}, {}, {})
    assert norm["fees_estimated"] is False
    assert norm["fees"] == 75.0


def test_fees_estimated_false_with_real_zero_fees():
    """A genuinely-zero-fee order (fetched=True) must not fall back to the
    estimate."""
    cached = _cached_amazon_order("402-zerofee", refunds=0.0, fees=0.0)
    norm = _normalize_amazon_order(cached, {}, {}, {})
    assert norm["fees_estimated"] is False
    assert norm["fees"] == 0.0


# ── SP-API fee estimates (spapi_bulk integration) ───────────────────────

def _pending_fees_order(order_id="402-nofin", price=500.0, quantity=1,
                        sku="SKU1"):
    """A cached order whose real fees have not posted, so fees get estimated."""
    return {
        "order_id": order_id,
        "platform": config.AMAZON_PLATFORM_KEY,
        "status": "Shipped",
        "created_at": "2026-05-18T10:00:00Z",
        "updated_at": "2026-05-18T10:00:00Z",
        "items": [{"sku": sku, "price": price, "quantity": quantity,
                   "title": "Item 1"}],
        "finances": None,
    }


def test_orders_needing_fee_estimates_selects_only_unposted():
    posted = _cached_amazon_order("402-posted", refunds=0.0, fees=75.0)
    pending = _pending_fees_order("402-pending")
    cancelled = _pending_fees_order("402-cancelled")
    cancelled["status"] = "Canceled"
    no_items = _pending_fees_order("402-noitems")
    no_items["items"] = None
    woo = _pending_fees_order("9310")
    woo["platform"] = config.WOO_PLATFORM_KEY

    selected = sync_dashboard._orders_needing_fee_estimates(
        [posted, pending, cancelled, no_items, woo]
    )
    assert [o["order_id"] for o in selected] == ["402-pending"]


def test_reference_unit_prices_divides_by_quantity_and_takes_max():
    orders = [
        _pending_fees_order("402-a", price=1000.0, quantity=2),  # unit 500
        _pending_fees_order("402-b", price=700.0, quantity=1),   # unit 700
    ]
    assert sync_dashboard._reference_unit_prices(orders) == {"SKU1": 700.0}


def test_reference_unit_prices_skips_unusable_lines():
    order = _pending_fees_order("402-a")
    order["items"] = [
        {"sku": None, "price": 500.0, "quantity": 1},
        {"sku": "SKU2", "price": 0.0, "quantity": 1},
    ]
    assert sync_dashboard._reference_unit_prices([order]) == {}


def test_estimate_order_fees_scales_from_reference_price():
    """A SKU sold below its reference price gets a proportionally lower fee."""
    items = [{"sku": "SKU1", "price": 250.0, "quantity": 1}]
    # Reference 500 → fee 75. This order sold at 250, so expect 37.5.
    assert sync_dashboard._estimate_order_fees(items, {"SKU1": (500.0, 75.0)}) == 37.5


def test_estimate_order_fees_multiplies_by_quantity():
    items = [{"sku": "SKU1", "price": 1000.0, "quantity": 2}]  # unit 500
    assert sync_dashboard._estimate_order_fees(items, {"SKU1": (500.0, 75.0)}) == 150.0


def test_estimate_order_fees_returns_none_when_any_sku_unknown():
    """Partial coverage must fall back wholesale, not mix real with guessed."""
    items = [
        {"sku": "SKU1", "price": 500.0, "quantity": 1},
        {"sku": "SKU2", "price": 300.0, "quantity": 1},
    ]
    assert sync_dashboard._estimate_order_fees(items, {"SKU1": (500.0, 75.0)}) is None


def test_estimate_order_fees_returns_none_without_estimates():
    items = [{"sku": "SKU1", "price": 500.0, "quantity": 1}]
    assert sync_dashboard._estimate_order_fees(items, {}) is None
    assert sync_dashboard._estimate_order_fees(items, None) is None


def test_normalize_uses_spapi_estimate_over_flat_rate():
    cached = _pending_fees_order("402-nofin", price=500.0)
    norm = _normalize_amazon_order(cached, {}, {}, {}, {"SKU1": (500.0, 60.0)})
    # 60 from Amazon, not 125 from the flat 25% rate.
    assert norm["fees"] == 60.0
    assert norm["fees_estimated"] is True
    assert norm["fee_estimate_source"] == "spapi"


def test_normalize_falls_back_to_flat_rate_without_estimate():
    cached = _pending_fees_order("402-nofin", price=500.0)
    norm = _normalize_amazon_order(cached, {}, {}, {}, {})
    assert norm["fees"] == round(500.0 * config.ESTIMATED_AMAZON_FEE_RATE, 2)
    assert norm["fees_estimated"] is True
    assert norm["fee_estimate_source"] == "flat_rate"


def test_normalize_posted_fees_ignore_estimates_entirely():
    """Real posted fees must never be replaced by an estimate."""
    cached = _cached_amazon_order("402-posted", refunds=0.0, fees=75.0)
    norm = _normalize_amazon_order(cached, {}, {}, {}, {"SKU1": (500.0, 999.0)})
    assert norm["fees"] == 75.0
    assert norm["fees_estimated"] is False
    assert "fee_estimate_source" not in norm


def test_build_fee_estimate_map_disabled_makes_no_call(monkeypatch):
    monkeypatch.setattr(config, "USE_SPAPI_FEE_ESTIMATES", False)
    with patch("sync_dashboard.fetch_fee_estimates") as mock_fetch:
        assert sync_dashboard._build_fee_estimate_map([_pending_fees_order()]) == {}
        mock_fetch.assert_not_called()


def test_build_fee_estimate_map_pairs_price_with_fee(monkeypatch):
    monkeypatch.setattr(config, "USE_SPAPI_FEE_ESTIMATES", True)
    with patch("sync_dashboard.fetch_fee_estimates", return_value={"SKU1": 60.0}):
        result = sync_dashboard._build_fee_estimate_map([_pending_fees_order()])
    assert result == {"SKU1": (500.0, 60.0)}


def test_build_fee_estimate_map_unavailable_degrades_to_empty(monkeypatch):
    """A missing dependency must not break the dashboard sync."""
    monkeypatch.setattr(config, "USE_SPAPI_FEE_ESTIMATES", True)
    with patch("sync_dashboard.fetch_fee_estimates",
               side_effect=sync_dashboard.SpApiBulkUnavailable("no dep")):
        assert sync_dashboard._build_fee_estimate_map([_pending_fees_order()]) == {}


def test_build_fee_estimate_map_api_error_degrades_to_empty(monkeypatch):
    monkeypatch.setattr(config, "USE_SPAPI_FEE_ESTIMATES", True)
    with patch("sync_dashboard.fetch_fee_estimates", side_effect=RuntimeError("boom")):
        assert sync_dashboard._build_fee_estimate_map([_pending_fees_order()]) == {}


# ── bulk finances sweep (spapi_bulk integration) ────────────────────────

def test_bulk_finances_disabled_makes_no_call(monkeypatch):
    monkeypatch.setattr(config, "USE_SPAPI_BULK_FINANCES", False)
    with patch("sync_dashboard.fetch_financial_events_range") as mock_sweep:
        result = sync_dashboard._bulk_finances_for_delta(
            OrderDB(), [{"amazon_order_id": "402-a", "created_at": "2026-05-18T10:00:00Z"}]
        )
        assert result == {}
        mock_sweep.assert_not_called()


def test_bulk_finances_empty_delta_makes_no_call(monkeypatch):
    monkeypatch.setattr(config, "USE_SPAPI_BULK_FINANCES", True)
    with patch("sync_dashboard.fetch_financial_events_range") as mock_sweep:
        assert sync_dashboard._bulk_finances_for_delta(OrderDB(), []) == {}
        mock_sweep.assert_not_called()


def test_bulk_finances_window_starts_at_earliest_order(monkeypatch):
    """The window keys off the earliest purchase date, not the watermark,
    because events post days after the order."""
    monkeypatch.setattr(config, "USE_SPAPI_BULK_FINANCES", True)
    monkeypatch.setattr(config, "BULK_FINANCES_LOOKBACK_DAYS", 3650)
    with patch("sync_dashboard.fetch_financial_events_range",
               return_value={}) as mock_sweep:
        sync_dashboard._bulk_finances_for_delta(OrderDB(), [
            {"amazon_order_id": "402-b", "created_at": "2026-05-20T10:00:00Z"},
            {"amazon_order_id": "402-a", "created_at": "2026-05-18T10:00:00Z"},
        ])
    assert mock_sweep.call_args[0][0] == "2026-05-18T10:00:00Z"


def test_bulk_finances_window_clamped_to_lookback(monkeypatch):
    """An ancient order must not widen the sweep past the lookback floor."""
    monkeypatch.setattr(config, "USE_SPAPI_BULK_FINANCES", True)
    monkeypatch.setattr(config, "BULK_FINANCES_LOOKBACK_DAYS", 30)
    with patch("sync_dashboard.fetch_financial_events_range",
               return_value={}) as mock_sweep:
        sync_dashboard._bulk_finances_for_delta(OrderDB(), [
            {"amazon_order_id": "402-old", "created_at": "2015-01-01T00:00:00Z"},
        ])
    assert mock_sweep.call_args[0][0] > "2015-01-01T00:00:00Z"


def test_bulk_finances_unavailable_degrades_to_empty(monkeypatch):
    monkeypatch.setattr(config, "USE_SPAPI_BULK_FINANCES", True)
    with patch("sync_dashboard.fetch_financial_events_range",
               side_effect=sync_dashboard.SpApiBulkUnavailable("no dep")):
        assert sync_dashboard._bulk_finances_for_delta(
            OrderDB(), [{"amazon_order_id": "402-a", "created_at": "2026-05-18T10:00:00Z"}]
        ) == {}


def test_bulk_finances_error_degrades_to_empty(monkeypatch):
    monkeypatch.setattr(config, "USE_SPAPI_BULK_FINANCES", True)
    with patch("sync_dashboard.fetch_financial_events_range",
               side_effect=RuntimeError("boom")):
        assert sync_dashboard._bulk_finances_for_delta(
            OrderDB(), [{"amazon_order_id": "402-a", "created_at": "2026-05-18T10:00:00Z"}]
        ) == {}


def test_sweep_hit_skips_per_order_finances_call(monkeypatch):
    """An order covered by the sweep must not trigger a per-order fetch."""
    monkeypatch.setattr(config, "USE_SPAPI_BULK_FINANCES", True)
    monkeypatch.setattr(config, "USE_SPAPI_FEE_ESTIMATES", False)

    sweep = {"402-swept": {"fees": 88.0, "refunds": 0.0, "fetched": True}}
    finances_mock = MagicMock(return_value={"fees": 0.0, "refunds": 0.0,
                                            "fetched": True})

    with patch("sync_dashboard.fetch_amazon_all_orders", return_value=[
                   {"amazon_order_id": "402-swept", "status": "Shipped",
                    "created_at": "2026-05-18T10:00:00Z"}]), \
         patch("sync_dashboard.get_order_items_details", return_value=[
                   {"sku": "SKU1", "price": 500.0, "quantity": 1, "title": "Item 1"}]), \
         patch("sync_dashboard.fetch_order_finances", finances_mock), \
         patch("sync_dashboard.fetch_financial_events_range", return_value=sweep), \
         patch("sync_dashboard.time.sleep") as sleep_mock:
        _sync_amazon_to_db(OrderDB())

    finances_mock.assert_not_called()
    sleep_mock.assert_not_called()
    stored = OrderDB().get_order("402-swept")
    assert stored["finances"]["fees"] == 88.0
    assert stored["finances"]["fetched"] is True


def test_sweep_miss_falls_back_to_per_order_finances(monkeypatch):
    """An order absent from the sweep is NOT assumed to be zero-fee."""
    monkeypatch.setattr(config, "USE_SPAPI_BULK_FINANCES", True)
    monkeypatch.setattr(config, "USE_SPAPI_FEE_ESTIMATES", False)

    finances_mock = MagicMock(return_value={"fees": 42.0, "refunds": 0.0,
                                            "fetched": True})

    with patch("sync_dashboard.fetch_amazon_all_orders", return_value=[
                   {"amazon_order_id": "402-missed", "status": "Shipped",
                    "created_at": "2026-05-18T10:00:00Z"}]), \
         patch("sync_dashboard.get_order_items_details", return_value=[
                   {"sku": "SKU1", "price": 500.0, "quantity": 1, "title": "Item 1"}]), \
         patch("sync_dashboard.fetch_order_finances", finances_mock), \
         patch("sync_dashboard.fetch_financial_events_range", return_value={}), \
         patch("sync_dashboard.time.sleep"):
        _sync_amazon_to_db(OrderDB())

    finances_mock.assert_called_once_with("402-missed")
    assert OrderDB().get_order("402-missed")["finances"]["fees"] == 42.0


def test_sweep_does_not_refetch_already_posted_finances(monkeypatch):
    """A cached order with posted fees is skipped regardless of the sweep."""
    monkeypatch.setattr(config, "USE_SPAPI_BULK_FINANCES", True)
    monkeypatch.setattr(config, "USE_SPAPI_FEE_ESTIMATES", False)

    o = OrderDB()
    o.upsert_order(order_id="402-posted", platform=config.AMAZON_PLATFORM_KEY,
                   status="Shipped", created_at="2026-05-18T10:00:00Z",
                   updated_at="2026-05-18T10:00:00Z",
                   items=[{"sku": "SKU1", "price": 500.0, "quantity": 1,
                           "title": "Item 1"}],
                   finances={"fees": 75.0, "refunds": 0.0, "fetched": True})

    finances_mock = MagicMock()
    sweep = {"402-posted": {"fees": 999.0, "refunds": 0.0, "fetched": True}}

    with patch("sync_dashboard.fetch_amazon_all_orders", return_value=[
                   {"amazon_order_id": "402-posted", "status": "Shipped",
                    "created_at": "2026-05-18T10:00:00Z"}]), \
         patch("sync_dashboard.get_order_items_details", return_value=[]), \
         patch("sync_dashboard.fetch_order_finances", finances_mock), \
         patch("sync_dashboard.fetch_financial_events_range", return_value=sweep), \
         patch("sync_dashboard.time.sleep"):
        _sync_amazon_to_db(OrderDB())

    finances_mock.assert_not_called()
    assert OrderDB().get_order("402-posted")["finances"]["fees"] == 75.0


def test_sync_data_output_includes_tracking_summary():
    """The dashboard payload carries RTO exposure from freight_data.db."""
    db = FreightDB()
    db.insert_freight("402-rto", "1", "AWB-rto", 60.0)
    db.update_tracking("AWB-rto", "RTO Initiated", is_rto=True)

    out = _run_sync()

    tracking = out["tracking"]
    assert tracking["rto"] == 1
    assert tracking["rto_freight_cost"] == 60.0
