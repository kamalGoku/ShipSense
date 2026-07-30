"""Tests for spapi_bulk: bulk SP-API fee estimates and financial-event sweeps.

No test here touches the network. The sp-api client classes are patched at the
spapi_bulk module boundary, so these tests also pass when the optional
python-amazon-sp-api dependency is absent.
"""
import pytest
from unittest.mock import MagicMock, patch

import config
import spapi_bulk
from spapi_bulk import (
    SpApiBulkUnavailable,
    _accumulate_refund_events,
    _accumulate_shipment_events,
    _build_fee_request,
    _credentials,
    _parse_fee_result,
    fetch_fee_estimates,
    fetch_financial_events_range,
)

CREDS = {
    "AMAZON_REFRESH_TOKEN": "Atzr|fake",
    "AMAZON_CLIENT_ID": "amzn1.application-oa2-client.fake",
    "AMAZON_CLIENT_SECRET": "fakesecret",
}


def _response(payload, next_token=None):
    resp = MagicMock()
    resp.payload = payload
    resp.next_token = next_token
    return resp


def _fee_entry(sku, total, status="Success"):
    return {
        "Status": status,
        "FeesEstimateIdentifier": {"SellerSKU": sku, "IdValue": sku},
        "FeesEstimate": {"TotalFeesEstimate": {"Amount": total, "CurrencyCode": "INR"}},
    }


# ── credentials ─────────────────────────────────────────────────────────

def test_credentials_built_from_env(monkeypatch):
    for k, v in CREDS.items():
        monkeypatch.setenv(k, v)
    creds = _credentials()
    assert creds["refresh_token"] == CREDS["AMAZON_REFRESH_TOKEN"]
    assert creds["lwa_app_id"] == CREDS["AMAZON_CLIENT_ID"]
    assert creds["lwa_client_secret"] == CREDS["AMAZON_CLIENT_SECRET"]


def test_credentials_missing_raises_unavailable(monkeypatch):
    for k in CREDS:
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(SpApiBulkUnavailable):
        _credentials()


def test_missing_dependency_raises_unavailable(monkeypatch):
    """A missing optional dependency degrades cleanly, never AttributeError."""
    monkeypatch.setattr(spapi_bulk, "SP_API_AVAILABLE", False)
    with pytest.raises(SpApiBulkUnavailable):
        fetch_fee_estimates({"SKU1": 500.0})


# ── fee request construction ────────────────────────────────────────────

def test_build_fee_request_uses_sku_as_correlation_id():
    req = _build_fee_request("SKU1", 500.0, "INR")
    assert req["IdType"] == "SellerSKU"
    assert req["IdValue"] == "SKU1"
    assert req["Identifier"] == "SKU1"
    assert req["MarketplaceId"] == config.AMAZON_MARKETPLACE_ID
    assert req["PriceToEstimateFees"]["ListingPrice"] == {
        "CurrencyCode": "INR", "Amount": 500.0
    }
    # Merchant-fulfilled: this installation ships via Shiprocket, not FBA.
    assert req["IsAmazonFulfilled"] is False


# ── fee result parsing ──────────────────────────────────────────────────

def test_parse_fee_result_success():
    assert _parse_fee_result(_fee_entry("SKU1", 73.5)) == ("SKU1", 73.5)


def test_parse_fee_result_negative_amount_normalized():
    """Amazon may report fees as negative; callers expect a positive cost."""
    assert _parse_fee_result(_fee_entry("SKU1", -73.5)) == ("SKU1", 73.5)


def test_parse_fee_result_returns_none_on_error_status():
    entry = _fee_entry("SKU1", 10.0, status="ClientError")
    entry["Error"] = {"Code": "InvalidSKU"}
    assert _parse_fee_result(entry) is None


def test_parse_fee_result_returns_none_without_total():
    entry = {"FeesEstimateIdentifier": {"SellerSKU": "SKU1"}, "Status": "Success"}
    assert _parse_fee_result(entry) is None


def test_parse_fee_result_returns_none_without_sku():
    assert _parse_fee_result({"Status": "Success", "FeesEstimate": {}}) is None


# ── fetch_fee_estimates ─────────────────────────────────────────────────

def test_fetch_fee_estimates_returns_map(monkeypatch):
    for k, v in CREDS.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(spapi_bulk, "SP_API_AVAILABLE", True)
    client = MagicMock()
    client.get_my_fees_estimates.return_value = _response(
        [_fee_entry("SKU1", 75.0), _fee_entry("SKU2", 120.0)]
    )
    with patch.object(spapi_bulk, "ProductFees", return_value=client), \
         patch.object(spapi_bulk, "_marketplace", return_value="IN"):
        fees = fetch_fee_estimates({"SKU1": 500.0, "SKU2": 800.0})
    assert fees == {"SKU1": 75.0, "SKU2": 120.0}


def test_fetch_fee_estimates_skips_zero_and_missing_prices(monkeypatch):
    for k, v in CREDS.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(spapi_bulk, "SP_API_AVAILABLE", True)
    client = MagicMock()
    client.get_my_fees_estimates.return_value = _response([_fee_entry("SKU1", 75.0)])
    with patch.object(spapi_bulk, "ProductFees", return_value=client), \
         patch.object(spapi_bulk, "_marketplace", return_value="IN"):
        fees = fetch_fee_estimates(
            {"SKU1": 500.0, "SKU2": 0.0, "SKU3": None, "": 100.0}
        )
    requested = client.get_my_fees_estimates.call_args[0][0]
    assert [r["IdValue"] for r in requested] == ["SKU1"]
    assert fees == {"SKU1": 75.0}


def test_fetch_fee_estimates_empty_input_makes_no_call():
    """No priceable SKUs must not even construct a client (no creds needed)."""
    with patch.object(spapi_bulk, "ProductFees") as cls:
        assert fetch_fee_estimates({}) == {}
        cls.assert_not_called()


def test_fetch_fee_estimates_batches_at_20(monkeypatch):
    for k, v in CREDS.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(spapi_bulk, "SP_API_AVAILABLE", True)
    sku_prices = {f"SKU{i:03d}": 100.0 + i for i in range(45)}
    client = MagicMock()
    client.get_my_fees_estimates.side_effect = lambda reqs: _response(
        [_fee_entry(r["IdValue"], 10.0) for r in reqs]
    )
    with patch.object(spapi_bulk, "ProductFees", return_value=client), \
         patch.object(spapi_bulk.time, "sleep") as sleep, \
         patch.object(spapi_bulk, "_marketplace", return_value="IN"):
        fees = fetch_fee_estimates(sku_prices)

    assert client.get_my_fees_estimates.call_count == 3  # 20 + 20 + 5
    batch_sizes = [
        len(c[0][0]) for c in client.get_my_fees_estimates.call_args_list
    ]
    assert batch_sizes == [20, 20, 5]
    assert len(fees) == 45
    # Sleeps only *between* batches, never after the last one.
    assert sleep.call_count == 2


def test_fetch_fee_estimates_partial_batch_failure_keeps_going(monkeypatch):
    """One failing batch must not lose the other batch's results."""
    for k, v in CREDS.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(spapi_bulk, "SP_API_AVAILABLE", True)
    sku_prices = {f"SKU{i:03d}": 100.0 for i in range(25)}
    client = MagicMock()
    client.get_my_fees_estimates.side_effect = [
        RuntimeError("throttled"),
        _response([_fee_entry("SKU024", 10.0)]),
    ]
    with patch.object(spapi_bulk, "ProductFees", return_value=client), \
         patch.object(spapi_bulk.time, "sleep"), \
         patch.object(spapi_bulk, "_marketplace", return_value="IN"):
        fees = fetch_fee_estimates(sku_prices)
    assert fees == {"SKU024": 10.0}


def test_fetch_fee_estimates_no_credentials_raises(monkeypatch):
    for k in CREDS:
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(SpApiBulkUnavailable):
        fetch_fee_estimates({"SKU1": 500.0})


# ── financial event accumulation ────────────────────────────────────────

def test_accumulate_shipment_events_negates_fees():
    """SP-API reports seller fees as negative; totals must come out positive."""
    events = {
        "ShipmentEventList": [{
            "AmazonOrderId": "402-a",
            "ShipmentItemList": [{
                "ItemFeeList": [
                    {"FeeAmount": {"CurrencyAmount": -50.0}},
                    {"FeeAmount": {"CurrencyAmount": -25.5}},
                ]
            }],
        }]
    }
    totals = {}
    _accumulate_shipment_events(events, totals)
    assert totals["402-a"]["fees"] == 75.5
    assert totals["402-a"]["refunds"] == 0.0


def test_accumulate_shipment_events_skips_entries_without_order_id():
    events = {"ShipmentEventList": [{"ShipmentItemList": [
        {"ItemFeeList": [{"FeeAmount": {"CurrencyAmount": -50.0}}]}
    ]}]}
    totals = {}
    _accumulate_shipment_events(events, totals)
    assert totals == {}


def test_accumulate_refund_events_principal_only():
    """Only Principal counts as a refund; Tax and TCS are excluded."""
    events = {
        "RefundEventList": [{
            "AmazonOrderId": "402-b",
            "ShipmentItemAdjustmentList": [{
                "ItemFeeAdjustmentList": [{"FeeAmount": {"CurrencyAmount": 20.0}}],
                "ItemChargeAdjustmentList": [
                    {"ChargeType": "Principal",
                     "ChargeAmount": {"CurrencyAmount": -500.0}},
                    {"ChargeType": "Tax",
                     "ChargeAmount": {"CurrencyAmount": -90.0}},
                    {"ChargeType": "TCS-CGST",
                     "ChargeAmount": {"CurrencyAmount": -5.0}},
                ],
            }],
        }]
    }
    totals = {}
    _accumulate_refund_events(events, totals)
    assert totals["402-b"]["refunds"] == 500.0
    # A positive FeeAmount on a refund is a fee *credit*, so it reduces fees.
    assert totals["402-b"]["fees"] == -20.0


def test_accumulate_handles_null_lists():
    """Amazon omits or nulls empty lists; neither may raise."""
    totals = {}
    _accumulate_shipment_events({"ShipmentEventList": None}, totals)
    _accumulate_refund_events({"RefundEventList": None}, totals)
    _accumulate_shipment_events({}, totals)
    _accumulate_refund_events({}, totals)
    assert totals == {}


# ── fetch_financial_events_range ────────────────────────────────────────

def _shipment_payload(order_id, fee, next_token=None):
    return _response(
        {"FinancialEvents": {"ShipmentEventList": [{
            "AmazonOrderId": order_id,
            "ShipmentItemList": [{"ItemFeeList": [
                {"FeeAmount": {"CurrencyAmount": -fee}}
            ]}],
        }]}},
        next_token=next_token,
    )


def test_fetch_financial_events_range_single_page(monkeypatch):
    for k, v in CREDS.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(spapi_bulk, "SP_API_AVAILABLE", True)
    client = MagicMock()
    client.list_financial_events.return_value = _shipment_payload("402-a", 100.0)
    with patch.object(spapi_bulk, "FinancesV0", return_value=client), \
         patch.object(spapi_bulk, "_marketplace", return_value="IN"):
        result = fetch_financial_events_range("2026-01-01T00:00:00Z")

    assert result == {"402-a": {"fees": 100.0, "refunds": 0.0, "fetched": True}}
    kwargs = client.list_financial_events.call_args[1]
    assert kwargs["PostedAfter"] == "2026-01-01T00:00:00Z"
    assert "PostedBefore" not in kwargs


def test_fetch_financial_events_range_passes_posted_before(monkeypatch):
    for k, v in CREDS.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(spapi_bulk, "SP_API_AVAILABLE", True)
    client = MagicMock()
    client.list_financial_events.return_value = _response({"FinancialEvents": {}})
    with patch.object(spapi_bulk, "FinancesV0", return_value=client), \
         patch.object(spapi_bulk, "_marketplace", return_value="IN"):
        fetch_financial_events_range("2026-01-01T00:00:00Z", "2026-02-01T00:00:00Z")
    assert client.list_financial_events.call_args[1]["PostedBefore"] == "2026-02-01T00:00:00Z"


def test_fetch_financial_events_range_follows_pagination(monkeypatch):
    for k, v in CREDS.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(spapi_bulk, "SP_API_AVAILABLE", True)
    client = MagicMock()
    client.list_financial_events.side_effect = [
        _shipment_payload("402-a", 100.0, next_token="TOKEN1"),
        _shipment_payload("402-b", 50.0),
    ]
    with patch.object(spapi_bulk, "FinancesV0", return_value=client), \
         patch.object(spapi_bulk.time, "sleep"), \
         patch.object(spapi_bulk, "_marketplace", return_value="IN"):
        result = fetch_financial_events_range("2026-01-01T00:00:00Z")

    assert set(result) == {"402-a", "402-b"}
    # Page 2 must be requested by token only, not with the date range again.
    assert client.list_financial_events.call_args_list[1][1] == {"NextToken": "TOKEN1"}


def test_fetch_financial_events_range_accumulates_across_pages(monkeypatch):
    """The same order appearing on two pages must sum, not overwrite."""
    for k, v in CREDS.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(spapi_bulk, "SP_API_AVAILABLE", True)
    client = MagicMock()
    client.list_financial_events.side_effect = [
        _shipment_payload("402-a", 60.0, next_token="T"),
        _shipment_payload("402-a", 40.0),
    ]
    with patch.object(spapi_bulk, "FinancesV0", return_value=client), \
         patch.object(spapi_bulk.time, "sleep"), \
         patch.object(spapi_bulk, "_marketplace", return_value="IN"):
        result = fetch_financial_events_range("2026-01-01T00:00:00Z")
    assert result["402-a"]["fees"] == 100.0


def test_fetch_financial_events_range_first_page_failure_raises(monkeypatch):
    """A hard failure must not masquerade as an empty window."""
    for k, v in CREDS.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(spapi_bulk, "SP_API_AVAILABLE", True)
    client = MagicMock()
    client.list_financial_events.side_effect = RuntimeError("boom")
    with patch.object(spapi_bulk, "FinancesV0", return_value=client), \
         patch.object(spapi_bulk, "_marketplace", return_value="IN"):
        with pytest.raises(RuntimeError):
            fetch_financial_events_range("2026-01-01T00:00:00Z")


def test_fetch_financial_events_range_later_page_failure_returns_partial(monkeypatch):
    for k, v in CREDS.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(spapi_bulk, "SP_API_AVAILABLE", True)
    client = MagicMock()
    client.list_financial_events.side_effect = [
        _shipment_payload("402-a", 100.0, next_token="T"),
        RuntimeError("boom"),
    ]
    with patch.object(spapi_bulk, "FinancesV0", return_value=client), \
         patch.object(spapi_bulk.time, "sleep"), \
         patch.object(spapi_bulk, "_marketplace", return_value="IN"):
        result = fetch_financial_events_range("2026-01-01T00:00:00Z")
    assert set(result) == {"402-a"}


def test_fetch_financial_events_range_page_cap(monkeypatch):
    """A never-ending next_token must terminate at the page cap."""
    for k, v in CREDS.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(spapi_bulk, "SP_API_AVAILABLE", True)
    client = MagicMock()
    client.list_financial_events.return_value = _shipment_payload(
        "402-a", 1.0, next_token="ALWAYS"
    )
    with patch.object(spapi_bulk, "FinancesV0", return_value=client), \
         patch.object(spapi_bulk.time, "sleep"), \
         patch.object(spapi_bulk, "MAX_FINANCE_PAGES", 5), \
         patch.object(spapi_bulk, "_marketplace", return_value="IN"):
        result = fetch_financial_events_range("2026-01-01T00:00:00Z")
    assert client.list_financial_events.call_count == 5
    assert result["402-a"]["fees"] == 5.0


def test_fetch_financial_events_range_empty_window(monkeypatch):
    for k, v in CREDS.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(spapi_bulk, "SP_API_AVAILABLE", True)
    client = MagicMock()
    client.list_financial_events.return_value = _response({"FinancialEvents": {}})
    with patch.object(spapi_bulk, "FinancesV0", return_value=client), \
         patch.object(spapi_bulk, "_marketplace", return_value="IN"):
        assert fetch_financial_events_range("2026-01-01T00:00:00Z") == {}
