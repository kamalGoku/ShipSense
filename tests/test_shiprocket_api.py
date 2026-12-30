import logging
import os

import pytest
import requests
from unittest.mock import patch, MagicMock

import shiprocket_api
from shiprocket_api import (
    _fetch_orders,
    auto_assign_couriers,
    _generate_and_download_invoice,
    _generate_and_download_label,
    _resolve_shiprocket_order_id,
    fetch_shiprocket_orders,
    scrape_shiprocket_api,
    download_label_for_specific_order,
    fetch_channel_shipments,
    rank_couriers,
)


@pytest.fixture
def mock_token():
    with patch("shiprocket_api._get_api_token", return_value="dummy_token") as mock:
        yield mock


def test_fetch_shiprocket_orders_alias():
    """The old scrape_shiprocket_api name is kept as an alias."""
    assert scrape_shiprocket_api is fetch_shiprocket_orders


def test_fetch_orders_amazon_regex(mock_token):
    with patch("requests.get") as mock_get:
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "data": [
                {
                    "id": 1,
                    "channel_order_id": "402-1234567-1234567",
                    "status": "NEW",
                    "channel_name": "LIRIYA (AMAZON)",
                    "awb_code": "AWB123",
                    "courier_name": "Delhivery"
                },
                {
                    "id": 2,
                    "channel_order_id": "1234",  # Not Amazon format
                    "status": "NEW",
                    "channel_name": "LIRIYA (WOOCOMMERCE)",
                    "awb_code": "AWB456"
                },
                {
                    "id": 3,
                    "channel_order_id": "402-9999999-9999999",
                    "status": "DELIVERED",  # Excluded status
                    "channel_name": "LIRIYA (AMAZON)"
                }
            ]
        }
        # First page returns data, second page returns empty
        mock_get.side_effect = [mock_response, MagicMock(status_code=200, json=lambda: {"data": []})]

        orders = _fetch_orders("dummy_token")

        assert len(orders) == 1
        assert orders[0]["amazon_order_id"] == "402-1234567-1234567"
        assert orders[0]["awb_number"] == "AWB123"


def test_fetch_orders_raises_on_page_fetch_failure():
    """A non-200 page must raise, never silently return partial data."""
    with patch("requests.get") as mock_get:
        bad = MagicMock()
        bad.status_code = 500
        bad.json.return_value = {"message": "server error"}
        mock_get.return_value = bad

        with pytest.raises(RuntimeError):
            _fetch_orders("dummy_token")


def test_auto_assign_couriers_dry_run(mock_token, caplog):
    caplog.set_level(logging.DEBUG, logger="shipsense")
    with patch("requests.get") as mock_get:
        orders_resp = MagicMock()
        orders_resp.status_code = 200
        orders_resp.json.return_value = {
            "data": [
                {
                    "id": 100,
                    "channel_order_id": "9284",
                    "status": "NEW",
                    "channel_name": "LIRIYA (WOOCOMMERCE)",
                    "shipments": [{"id": 500}]
                }
            ]
        }

        serv_resp = MagicMock()
        serv_resp.status_code = 200
        serv_resp.json.return_value = {
            "data": {
                "available_courier_companies": [
                    {"courier_name": "Delhivery Surface", "courier_company_id": 43}
                ]
            }
        }

        mock_get.side_effect = [orders_resp, serv_resp]

        # dry_run must NOT call post
        with patch("requests.post") as mock_post:
            result = auto_assign_couriers("email", "pass", channel_name="LIRIYA (WOOCOMMERCE)", dry_run=True)

            assert result is True
            mock_post.assert_not_called()

            assert "DRY RUN MODE" in caplog.text
            assert "Attempting Delhivery Surface" in caplog.text
            assert "Would schedule pickup" in caplog.text


def test_generate_and_download_label_dry_run(caplog):
    caplog.set_level(logging.DEBUG, logger="shipsense")
    with patch("requests.post") as mock_post, patch("requests.get") as mock_get:
        path = _generate_and_download_label("token", 500, "9284", dry_run=True)

        mock_post.assert_not_called()
        mock_get.assert_not_called()

        assert path is not None
        assert "9284.pdf" in path
        assert "Would download label" in caplog.text


# ── download_label_for_specific_order: True only on real download ───────

def test_download_label_specific_order_success(mock_token):
    show_resp = MagicMock()
    show_resp.status_code = 200
    show_resp.json.return_value = {"data": {"shipments": [{"id": 555}]}}

    with patch("requests.get", return_value=show_resp), \
         patch("shiprocket_api._generate_and_download_invoice") as mock_invoice, \
         patch("shiprocket_api._generate_and_download_label", return_value="/tmp/label.pdf") as mock_gen:
        ok = download_label_for_specific_order("e", "p", "100", "402-1", dry_run=False)
        assert ok is True
        mock_gen.assert_called_once()
        # Label by shipment id, invoice by order id.
        assert mock_gen.call_args.args[1] == 555
        assert mock_invoice.call_args.args[1] == "100"


def test_download_label_specific_order_false_when_download_fails(mock_token):
    show_resp = MagicMock()
    show_resp.status_code = 200
    show_resp.json.return_value = {"data": {"shipments": [{"id": 555}]}}

    with patch("requests.get", return_value=show_resp), \
         patch("shiprocket_api._generate_and_download_invoice"), \
         patch("shiprocket_api._generate_and_download_label", return_value=None):
        ok = download_label_for_specific_order("e", "p", "100", "402-1", dry_run=False)
        assert ok is False


def test_download_label_specific_order_false_when_no_shipment(mock_token):
    show_resp = MagicMock()
    show_resp.status_code = 200
    show_resp.json.return_value = {"data": {"shipments": []}}

    with patch("requests.get", return_value=show_resp):
        ok = download_label_for_specific_order("e", "p", "100", "402-1", dry_run=False)
        assert ok is False


def test_download_label_specific_order_false_on_auth_failure():
    with patch("shiprocket_api._get_api_token", return_value=None):
        ok = download_label_for_specific_order("e", "p", "100", "402-1", dry_run=False)
        assert ok is False


# ── Reprinting WooCommerce orders (synthetic ids in sync_state.json) ────

def _json_resp(data, status=200):
    resp = MagicMock()
    resp.status_code = status
    resp.json.return_value = data
    return resp


def _found(sr_id, number, channel):
    return {"id": sr_id, "channel_order_id": number, "channel_name": channel}


def test_resolve_order_id_returns_real_ids_without_searching():
    with patch("requests.get") as mock_get:
        assert _resolve_shiprocket_order_id("t", "1234567890") == "1234567890"
        mock_get.assert_not_called()


@pytest.mark.parametrize("state_id, expected", [
    ("LIRIYA_9274", "11"),
    ("THIRAL_9274", "22"),
])
def test_resolve_order_id_picks_the_right_store(state_id, expected):
    """Both stores can have an order 9274; each must resolve to its own."""
    results = {"data": [
        _found(33, "92741", "LIRIYA (WOOCOMMERCE)"),
        _found(22, "9274", "THIRAL (THIRAL)"),
        _found(11, "9274", "LIRIYA (WOOCOMMERCE)"),
    ]}
    with patch("requests.get", return_value=_json_resp(results)) as mock_get:
        assert _resolve_shiprocket_order_id("t", state_id) == expected
        assert mock_get.call_args.kwargs["params"] == {"search": "9274"}


def test_resolve_order_id_amazon_order_stored_under_liriya_key():
    results = {"data": [_found(44, "403-1234567-7654321", "LIRIYA (AMAZON)")]}
    with patch("requests.get", return_value=_json_resp(results)):
        assert _resolve_shiprocket_order_id("t", "LIRIYA_403-1234567-7654321") == "44"


def test_resolve_order_id_none_when_only_another_store_matches():
    results = {"data": [_found(22, "9274", "THIRAL (THIRAL)")]}
    with patch("requests.get", return_value=_json_resp(results)):
        assert _resolve_shiprocket_order_id("t", "LIRIYA_9274") is None


def test_download_label_woo_order_uses_real_id_and_skips_invoice(mock_token):
    responses = [
        _json_resp({"data": [_found(1844, "9001", "LIRIYA (WOOCOMMERCE)")]}),
        _json_resp({"data": {"shipments": [{"id": 555}]}}),
    ]
    with patch("requests.get", side_effect=responses) as mock_get, \
         patch("shiprocket_api._generate_and_download_invoice") as mock_invoice, \
         patch("shiprocket_api._generate_and_download_label", return_value="/tmp/l.pdf") as mock_gen:
        assert download_label_for_specific_order("e", "p", "LIRIYA_9001", "9001") is True

    assert mock_get.call_args.args[0].endswith("/orders/show/1844")
    assert mock_gen.call_args.args[1:3] == (555, "9001")
    mock_invoice.assert_not_called()


def test_download_label_woo_order_not_on_shiprocket(mock_token):
    with patch("requests.get", return_value=_json_resp({"data": []})), \
         patch("shiprocket_api._generate_and_download_label") as mock_gen:
        assert download_label_for_specific_order("e", "p", "LIRIYA_1", "1") is False
        mock_gen.assert_not_called()


# ── Channel shipments (freight lookup) ──────────────────────────────────

def test_fetch_channel_shipments_filters_channel_and_pages(mock_token):
    def order(number, channel="THIRAL (THIRAL)", status="DELIVERED", awb="A1", charges=None):
        return {"id": 900 + number, "channel_order_id": str(number), "channel_name": channel,
                "status": status, "shipments": [{"awb": awb}],
                "awb_data": {"charges": charges if charges is not None else {"freight_charges": "161.26"}}}

    pages = [
        _json_resp({"data": [order(1), order(2, channel="LIRIYA (WOOCOMMERCE)")],
                    "meta": {"pagination": {"total_pages": 2}}}),
        _json_resp({"data": [order(3, status="CANCELED", awb=""),
                             order(4, status="NEW", awb="", charges={"freight_charges": ""}),
                             order(5, charges={"freight_charges": "", "billing_amount": "131.76"})],
                    "meta": {"pagination": {"total_pages": 2}}}),
    ]
    with patch("requests.get", side_effect=pages) as mock_get:
        got = fetch_channel_shipments("e", "p", "THIRAL (THIRAL)", 90)

    assert [(s["order_number"], s["awb_number"], s["freight"], s["cancelled"]) for s in got] == [
        ("1", "A1", 161.26, False),
        ("3", None, 161.26, True),
        ("4", None, None, False),
        ("5", "A1", 131.76, False),
    ]
    params = mock_get.call_args.kwargs["params"]
    assert params["page"] == 2 and params["from"] < params["to"]


def test_fetch_channel_shipments_raises_on_failed_page(mock_token):
    with patch("requests.get", return_value=_json_resp({}, status=500)):
        with pytest.raises(RuntimeError):
            fetch_channel_shipments("e", "p", "THIRAL (THIRAL)", 90)


# ── Invoices ────────────────────────────────────────────────────────────

def test_invoice_uses_order_id_and_documented_url():
    pdf = MagicMock(status_code=200, content=b"%PDF")
    with patch("requests.post", return_value=_json_resp({"invoice_url": "https://x/i.pdf"})) as mock_post, \
         patch("requests.get", return_value=pdf):
        path = _generate_and_download_invoice("t", 1234567890, "402-1234567-1234567")

    assert mock_post.call_args.args[0] == \
        "https://apiv2.shiprocket.in/v1/external/orders/print/invoice"
    assert mock_post.call_args.kwargs["json"] == {"ids": [1234567890]}
    with open(path, "rb") as f:
        assert f.read() == b"%PDF"


def test_invoice_is_not_picked_up_by_the_print_phase():
    """Phase 3 prints every PDF directly inside a date folder."""
    path = _generate_and_download_invoice("t", 1, "402-1234567-1234567", dry_run=True)
    date_folder = os.path.dirname(_generate_and_download_label("t", 1, "402-1", dry_run=True))
    assert os.path.dirname(path) == os.path.join(date_folder, "invoices")


def test_invoice_retries_when_order_not_ready():
    not_ready = _json_resp({"message": "No pending Shipment Found"}, status=400)
    ready = _json_resp({"invoice_url": "https://x/i.pdf"})
    with patch("requests.post", side_effect=[not_ready, ready]) as mock_post, \
         patch("requests.get", return_value=MagicMock(status_code=200, content=b"x")), \
         patch("time.sleep") as mock_sleep:
        assert _generate_and_download_invoice("t", 1, "402-1") is not None
        assert mock_post.call_count == 2
        mock_sleep.assert_called_once()


def test_invoice_gives_up_after_repeated_failure():
    with patch("requests.post", return_value=_json_resp({}, status=400)) as mock_post, \
         patch("time.sleep"):
        assert _generate_and_download_invoice("t", 1, "402-1") is None
        assert mock_post.call_count == 3


# ──────────────────────────────────────────────────
# Cheapest-courier selection (within COURIER_PREFERENCE)
# ──────────────────────────────────────────────────

PREFERENCE = ["Delhivery Surface", "Delhivery Air", "Blue Dart Surface"]


@pytest.fixture
def preference(monkeypatch):
    monkeypatch.setattr(shiprocket_api.config, "COURIER_PREFERENCE", list(PREFERENCE))
    monkeypatch.setattr(shiprocket_api.config, "COURIER_SELECTION_STRATEGY", "cheapest")
    monkeypatch.setattr(shiprocket_api.config, "RTO_RISK_WEIGHT_COD", 0.15)


def _courier(name, cid, freight=None, rto=None):
    entry = {"courier_name": name, "courier_company_id": cid}
    if freight is not None:
        entry["freight_charge"] = freight
    if rto is not None:
        entry["rto_charges"] = rto
    return entry


def test_rank_couriers_picks_cheapest_within_preference(preference):
    ranked = rank_couriers([
        _courier("Delhivery Surface", 43, freight=90),
        _courier("Delhivery Air", 44, freight=70),
        _courier("Blue Dart Surface", 45, freight=110),
    ])
    assert [c["name"] for c in ranked] == [
        "Delhivery Air", "Delhivery Surface", "Blue Dart Surface"
    ]
    assert ranked[0]["id"] == 44


def test_rank_couriers_excludes_couriers_not_in_preference(preference):
    """A cheaper non-preferred courier must never be selected."""
    ranked = rank_couriers([
        _courier("Delhivery Surface", 43, freight=90),
        _courier("Xpressbees Surface", 99, freight=10),  # cheapest but not approved
    ])
    assert [c["name"] for c in ranked] == ["Delhivery Surface"]


def test_rank_couriers_preference_strategy_ignores_rates(preference):
    ranked = rank_couriers(
        [
            _courier("Blue Dart Surface", 45, freight=10),
            _courier("Delhivery Surface", 43, freight=500),
        ],
        strategy="preference",
    )
    assert [c["name"] for c in ranked] == ["Delhivery Surface", "Blue Dart Surface"]


def test_rank_couriers_ties_broken_by_preference_order(preference):
    ranked = rank_couriers([
        _courier("Blue Dart Surface", 45, freight=80),
        _courier("Delhivery Air", 44, freight=80),
        _courier("Delhivery Surface", 43, freight=80),
    ])
    assert [c["name"] for c in ranked] == PREFERENCE


def test_rank_couriers_cod_weights_rto_charges(preference):
    """Cheap forward freight with an expensive RTO loses on COD."""
    couriers = [
        _courier("Delhivery Surface", 43, freight=100, rto=100),   # 100 + 15 = 115
        _courier("Delhivery Air", 44, freight=90, rto=400),        # 90 + 60 = 150
    ]
    assert [c["name"] for c in rank_couriers(couriers, is_cod=True)][0] == "Delhivery Surface"
    # Prepaid ignores RTO entirely, so the cheaper freight wins.
    assert [c["name"] for c in rank_couriers(couriers, is_cod=False)][0] == "Delhivery Air"


def test_rank_couriers_rto_weight_zero_disables_rto(preference, monkeypatch):
    monkeypatch.setattr(shiprocket_api.config, "RTO_RISK_WEIGHT_COD", 0.0)
    ranked = rank_couriers([
        _courier("Delhivery Surface", 43, freight=100, rto=100),
        _courier("Delhivery Air", 44, freight=90, rto=400),
    ], is_cod=True)
    assert ranked[0]["name"] == "Delhivery Air"


def test_rank_couriers_unquoted_courier_ranked_last_not_free(preference):
    """A courier with no freight_charge must not be treated as costing 0."""
    ranked = rank_couriers([
        _courier("Delhivery Surface", 43),           # no rate quoted
        _courier("Delhivery Air", 44, freight=200),
    ])
    assert [c["name"] for c in ranked] == ["Delhivery Air", "Delhivery Surface"]
    assert ranked[1]["cost"] is None


def test_rank_couriers_accepts_string_rates(preference):
    ranked = rank_couriers([
        _courier("Delhivery Surface", 43, freight="90.50"),
        _courier("Delhivery Air", 44, freight="70"),
    ])
    assert ranked[0]["name"] == "Delhivery Air"
    assert ranked[1]["freight"] == pytest.approx(90.50)


def test_rank_couriers_matching_is_case_insensitive_but_exact(preference):
    ranked = rank_couriers([
        _courier("  delhivery surface  ", 43, freight=90),
        _courier("Delhivery Surface Express", 46, freight=10),  # different courier
    ])
    assert [c["name"].strip() for c in ranked] == ["delhivery surface"]


def test_rank_couriers_skips_entries_missing_name_or_id(preference):
    ranked = rank_couriers([
        {"courier_company_id": 43, "freight_charge": 10},        # no name
        {"courier_name": "Delhivery Air", "freight_charge": 10},  # no id
        _courier("Delhivery Surface", 43, freight=90),
    ])
    assert [c["name"] for c in ranked] == ["Delhivery Surface"]


def test_rank_couriers_empty_list(preference):
    assert rank_couriers([]) == []


@pytest.mark.parametrize("order,expected", [
    ({"cod": 1}, True),
    ({"cod": 0}, False),
    ({"cod": "1"}, True),
    ({"cod": "0"}, False),
    ({"is_cod": True}, True),
    ({"payment_method": "COD"}, True),
    ({"payment_method": "Prepaid"}, False),
    ({}, False),
])
def test_is_cod_order(order, expected):
    assert shiprocket_api._is_cod_order(order) is expected


def test_auto_assign_couriers_assigns_cheapest_preferred(preference, mock_token, caplog):
    """End-to-end: Phase 0 assigns the cheapest approved courier, not the first."""
    caplog.set_level(logging.INFO, logger="shipsense")
    with patch("requests.get") as mock_get:
        orders_resp = MagicMock(status_code=200)
        orders_resp.json.return_value = {"data": [{
            "id": 100,
            "channel_order_id": "9284",
            "status": "NEW",
            "channel_name": "LIRIYA (WOOCOMMERCE)",
            "cod": 0,
            "shipments": [{"id": 500}],
        }]}

        serv_resp = MagicMock(status_code=200)
        serv_resp.json.return_value = {"data": {"available_courier_companies": [
            _courier("Delhivery Surface", 43, freight=120),
            _courier("Delhivery Air", 44, freight=75),
        ]}}

        mock_get.side_effect = [orders_resp, serv_resp]

        assign_resp = MagicMock(status_code=200)
        assign_resp.json.return_value = {"response": {"data": {"awb_code": "AWB999"}}}

        with patch("requests.post", return_value=assign_resp) as mock_post, \
             patch("shiprocket_api._generate_and_download_label"), \
             patch("shiprocket_api._schedule_pickup"):
            assert auto_assign_couriers(
                "email", "pass", channel_name="LIRIYA (WOOCOMMERCE)"
            ) is True

        # Only one assignment attempt, and it used the cheaper courier's id.
        assert mock_post.call_count == 1
        assert mock_post.call_args.kwargs["json"]["courier_id"] == 44
        assert "saves" in caplog.text


def test_auto_assign_couriers_falls_back_when_cheapest_fails(preference, mock_token):
    """A failed assignment still tries the next-cheapest approved courier."""
    with patch("requests.get") as mock_get:
        orders_resp = MagicMock(status_code=200)
        orders_resp.json.return_value = {"data": [{
            "id": 100,
            "channel_order_id": "9284",
            "status": "NEW",
            "channel_name": "LIRIYA (WOOCOMMERCE)",
            "shipments": [{"id": 500}],
        }]}

        serv_resp = MagicMock(status_code=200)
        serv_resp.json.return_value = {"data": {"available_courier_companies": [
            _courier("Delhivery Surface", 43, freight=120),
            _courier("Delhivery Air", 44, freight=75),
        ]}}

        mock_get.side_effect = [orders_resp, serv_resp]

        failed = MagicMock(status_code=200)
        failed.json.return_value = {"response": {"data": "No pickup available"}}
        ok = MagicMock(status_code=200)
        ok.json.return_value = {"response": {"data": {"awb_code": "AWB999"}}}

        with patch("requests.post", side_effect=[failed, ok]) as mock_post, \
             patch("shiprocket_api._generate_and_download_label"), \
             patch("shiprocket_api._schedule_pickup"):
            auto_assign_couriers("email", "pass", channel_name="LIRIYA (WOOCOMMERCE)")

        assert [c.kwargs["json"]["courier_id"] for c in mock_post.call_args_list] == [44, 43]


# ──────────────────────────────────────────────────
# Tracking / RTO detection
# ──────────────────────────────────────────────────

@pytest.mark.parametrize("status,expected", [
    ("Delivered", (False, True)),
    ("DELIVERED", (False, True)),
    ("In Transit", (False, False)),
    ("Out For Delivery", (False, False)),
    ("RTO Initiated", (True, False)),
    ("RTO In Transit", (True, False)),
    # RTO wins over "delivered": the parcel came back to us, it is not a sale.
    ("RTO Delivered", (True, False)),
    ("Return To Origin", (True, False)),
    ("Undelivered", (True, False)),
    ("Canceled by Customer", (True, False)),
    ("", (False, False)),
    (None, (False, False)),
])
def test_classify_tracking_status(status, expected):
    assert shiprocket_api.classify_tracking_status(status) == expected


def test_parse_tracking_payload_extracts_latest_activity():
    parsed = shiprocket_api._parse_tracking_payload({"tracking_data": {
        "shipment_track": [{"current_status": "Delivered"}],
        "shipment_track_activities": [
            {"activity": "Delivered to consignee", "location": "Chennai",
             "date": "2026-07-01 14:00:00"},
            {"activity": "Out for delivery", "location": "Chennai",
             "date": "2026-07-01 09:00:00"},
        ],
    }})
    assert parsed["status"] == "Delivered"
    assert parsed["status_at"] == "2026-07-01 14:00:00"
    assert parsed["location"] == "Chennai"
    assert parsed["is_delivered"] is True
    assert parsed["is_rto"] is False


def test_parse_tracking_payload_falls_back_to_activity_text():
    parsed = shiprocket_api._parse_tracking_payload({"tracking_data": {
        "shipment_track": [{"current_status": ""}],
        "shipment_track_activities": [{"activity": "RTO Initiated", "date": "d"}],
    }})
    assert parsed["status"] == "RTO Initiated"
    assert parsed["is_rto"] is True


def test_parse_tracking_payload_returns_none_on_error_key():
    """Shiprocket returns errors inside tracking_data with HTTP 200."""
    assert shiprocket_api._parse_tracking_payload(
        {"tracking_data": {"error": "Invalid AWB"}}
    ) is None


def test_parse_tracking_payload_returns_none_when_no_status():
    assert shiprocket_api._parse_tracking_payload({"tracking_data": {}}) is None
    assert shiprocket_api._parse_tracking_payload({}) is None


def test_fetch_tracking_returns_none_on_http_failure():
    """A bad AWB must not raise — it would abort a sweep of hundreds."""
    with patch("shiprocket_api._shiprocket_get", side_effect=RuntimeError("404")):
        assert shiprocket_api.fetch_tracking("AWB-1", "token") is None


def test_fetch_tracking_returns_none_on_non_json():
    resp = MagicMock(status_code=200)
    resp.json.side_effect = ValueError("not json")
    with patch("shiprocket_api._shiprocket_get", return_value=resp):
        assert shiprocket_api.fetch_tracking("AWB-1", "token") is None


def test_fetch_tracking_skips_empty_awb():
    with patch("shiprocket_api._shiprocket_get") as mock_get:
        assert shiprocket_api.fetch_tracking("", "token") is None
        mock_get.assert_not_called()


def test_fetch_tracking_uses_awb_endpoint():
    resp = MagicMock(status_code=200)
    resp.json.return_value = {"tracking_data": {
        "shipment_track": [{"current_status": "In Transit"}]
    }}
    with patch("shiprocket_api._shiprocket_get", return_value=resp) as mock_get:
        parsed = shiprocket_api.fetch_tracking("AWB-9", "token")
    assert mock_get.call_args.args[0] == "courier/track/awb/AWB-9"
    assert parsed["status"] == "In Transit"


def test_sync_tracking_updates_db_and_counts(mock_token):
    from freight_db import FreightDB

    db = FreightDB()
    db.insert_freight("402-a", "1", "AWB-a", 50.0)
    db.insert_freight("402-b", "2", "AWB-b", 60.0)

    def fake_tracking(awb, token):
        if awb == "AWB-a":
            return {"status": "Delivered", "status_at": None, "location": None,
                    "is_rto": False, "is_delivered": True}
        return {"status": "RTO Initiated", "status_at": None, "location": None,
                "is_rto": True, "is_delivered": False}

    with patch("shiprocket_api.fetch_tracking", side_effect=fake_tracking):
        stats = shiprocket_api.sync_tracking("email", "pass")

    assert stats == {"checked": 2, "updated": 2, "rto": 1,
                     "delivered": 1, "unavailable": 0}
    summary = db.get_tracking_summary()
    assert summary["rto"] == 1
    assert summary["rto_freight_cost"] == 60.0


def test_sync_tracking_counts_unavailable_without_writing(mock_token):
    from freight_db import FreightDB

    db = FreightDB()
    db.insert_freight("402-a", "1", "AWB-a", 50.0)

    with patch("shiprocket_api.fetch_tracking", return_value=None):
        stats = shiprocket_api.sync_tracking("email", "pass")

    assert stats["checked"] == 1
    assert stats["unavailable"] == 1
    assert stats["updated"] == 0
    assert db.get_tracking_summary()["total_tracked"] == 0


def test_sync_tracking_dry_run_writes_nothing(mock_token):
    from freight_db import FreightDB

    db = FreightDB()
    db.insert_freight("402-a", "1", "AWB-a", 50.0)

    tracking = {"status": "Delivered", "status_at": None, "location": None,
                "is_rto": False, "is_delivered": True}
    with patch("shiprocket_api.fetch_tracking", return_value=tracking):
        stats = shiprocket_api.sync_tracking("email", "pass", dry_run=True)

    assert stats["delivered"] == 1
    assert stats["updated"] == 0
    assert db.get_tracking_summary()["total_tracked"] == 0


def test_sync_tracking_no_pending_skips_auth():
    """An empty queue must not spend an auth call."""
    with patch("shiprocket_api._get_api_token") as mock_auth:
        stats = shiprocket_api.sync_tracking("email", "pass")
    mock_auth.assert_not_called()
    assert stats["checked"] == 0


def test_sync_tracking_raises_on_auth_failure():
    from freight_db import FreightDB

    FreightDB().insert_freight("402-a", "1", "AWB-a", 50.0)
    with patch("shiprocket_api._get_api_token", return_value=None):
        with pytest.raises(RuntimeError):
            shiprocket_api.sync_tracking("email", "pass")
