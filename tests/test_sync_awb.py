import sys
from types import SimpleNamespace

import pytest
from unittest.mock import patch, MagicMock

# Patch environment variables before importing sync_awb
with patch.dict('os.environ', {
    'SHIPROCKET_EMAIL': 'test@test.com',
    'SHIPROCKET_PASSWORD': 'test',
    'AMAZON_CLIENT_ID': 'test',
    'AMAZON_CLIENT_SECRET': 'test',
    'AMAZON_REFRESH_TOKEN': 'test',
}):
    import sync_awb


CRED_ENV = {
    "AMAZON_CLIENT_ID": "test",
    "AMAZON_CLIENT_SECRET": "test",
    "AMAZON_REFRESH_TOKEN": "test",
}


@pytest.fixture
def mock_state():
    return {
        "last_sync": "never",
        "orders": []
    }


def _run_main(argv, state):
    """Run sync_awb.main() with all external effects mocked; return the mocks."""
    mocks = {}
    with patch.object(sys, 'argv', argv), \
         patch("sync_awb.load_state", return_value=state), \
         patch("sync_awb.save_state") as save_state, \
         patch("sync_awb.auto_assign_couriers") as assign, \
         patch("sync_awb.fetch_shiprocket_orders", return_value=[]) as fetch, \
         patch("sync_awb.confirm_shipment_api", return_value="SUCCESS") as confirm, \
         patch("sync_awb.pdf_tool.process_folder", return_value=[]), \
         patch("sync_awb.SHIPROCKET_EMAIL", "test"), \
         patch("sync_awb.SHIPROCKET_PASSWORD", "test"), \
         patch.dict("os.environ", CRED_ENV):
        sync_awb.main()
        mocks["save_state"] = save_state
        mocks["assign"] = assign
        mocks["fetch"] = fetch
        mocks["confirm"] = confirm
    return mocks


def test_main_liriya_flag(mock_state):
    """--liriya: Phase 0 uses the Woo channel, Phases 1 and 2 are skipped."""
    mocks = _run_main(["sync_awb.py", "--liriya", "--dry-run"], mock_state)

    mocks["assign"].assert_called_once()
    args, kwargs = mocks["assign"].call_args
    assert kwargs.get("channel_name") == "LIRIYA (WOOCOMMERCE)"

    mocks["fetch"].assert_not_called()
    mocks["confirm"].assert_not_called()


def test_main_thiral_flag(mock_state):
    """--thiral: Phase 0 uses the Thiral channel, Phases 1 and 2 are skipped."""
    mocks = _run_main(["sync_awb.py", "--thiral", "--dry-run"], mock_state)

    mocks["assign"].assert_called_once()
    _, kwargs = mocks["assign"].call_args
    assert kwargs.get("channel_name") == "THIRAL (THIRAL)"
    mocks["fetch"].assert_not_called()
    mocks["confirm"].assert_not_called()


def test_main_channel_name_maps_to_thiral(mock_state):
    mocks = _run_main(["sync_awb.py", "--channel", "THIRAL (THIRAL)", "--dry-run"], mock_state)
    mocks["confirm"].assert_not_called()
    mocks["fetch"].assert_not_called()


def test_liriya_and_thiral_are_mutually_exclusive(mock_state):
    with pytest.raises(SystemExit) as exc:
        _run_main(["sync_awb.py", "--liriya", "--thiral"], mock_state)
    assert exc.value.code == 2


def test_label_matches_orders_ignores_thiral_prefix():
    assert sync_awb._label_matches_orders("THIRAL_9274", ["9274"])
    assert sync_awb._label_matches_orders("THIRAL_9274", ["THIRAL_9274"])
    assert sync_awb._label_matches_orders("9274", ["9274"])
    assert not sync_awb._label_matches_orders("THIRAL_9275", ["9274"])


def test_label_order_id_namespaces_only_thiral():
    import config
    assert config.label_order_id(config.THIRAL_CHANNEL_NAME, 9274) == "THIRAL_9274"
    assert config.label_order_id(config.THIRAL_CHANNEL_NAME, "THIRAL_9274") == "THIRAL_9274"
    assert config.label_order_id(config.WOO_CHANNEL_NAME, 9274) == "9274"


def test_main_amazon_flag(mock_state):
    mock_state["orders"] = [
        {"shiprocket_order_id": "1", "amazon_order_id": "A1", "courier_name": "Delhivery",
         "awb_number": "123", "synced_to_amazon": False}
    ]

    mocks = _run_main(["sync_awb.py", "--amazon", "--dry-run"], mock_state)

    mocks["assign"].assert_called_once()
    args, kwargs = mocks["assign"].call_args
    assert kwargs.get("channel_name") == "LIRIYA (AMAZON)"

    mocks["fetch"].assert_called_once()

    mocks["confirm"].assert_called_once()
    args, kwargs = mocks["confirm"].call_args
    assert kwargs.get("amazon_order_id") == "A1"


def _args(**overrides):
    """Build a parsed-args namespace with sync_awb defaults."""
    base = dict(
        dry_run=False, status=False, skip_scrape=False, amazon=True,
        check_new=False, print_order=None, channel="LIRIYA (AMAZON)",
        liriya=False, thiral=False, orders=None, orders_list=None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_phase_confirm_amazon_saves_state_per_order():
    """Each successful confirmation persists state immediately (crash-safe):
    2 successful orders → save_state called at least twice."""
    state = {
        "last_sync": None,
        "orders": [
            {"shiprocket_order_id": "100", "amazon_order_id": "402-1",
             "courier_name": "Delhivery", "awb_number": "AWB-1",
             "synced_to_amazon": False},
            {"shiprocket_order_id": "101", "amazon_order_id": "402-2",
             "courier_name": "Delhivery", "awb_number": "AWB-2",
             "synced_to_amazon": False},
        ]
    }

    with patch("sync_awb.confirm_shipment_api", return_value="SUCCESS") as confirm, \
         patch("sync_awb.save_state") as save_state:
        sync_awb.phase_confirm_amazon(state, _args())

    assert confirm.call_count == 2
    assert save_state.call_count >= 2
    assert all(o["synced_to_amazon"] for o in state["orders"])


def test_phase_confirm_amazon_saves_state_on_error_too():
    state = {
        "last_sync": None,
        "orders": [
            {"shiprocket_order_id": "100", "amazon_order_id": "402-1",
             "courier_name": "Delhivery", "awb_number": "AWB-1",
             "synced_to_amazon": False},
        ]
    }
    with patch("sync_awb.confirm_shipment_api", return_value="ERROR: boom"), \
         patch("sync_awb.save_state") as save_state:
        sync_awb.phase_confirm_amazon(state, _args())

    assert save_state.call_count >= 1
    assert state["orders"][0]["synced_to_amazon"] is False
    assert state["orders"][0]["error"] == "ERROR: boom"


def test_phase_confirm_amazon_dry_run_never_saves():
    state = {
        "last_sync": None,
        "orders": [
            {"shiprocket_order_id": "100", "amazon_order_id": "402-1",
             "courier_name": "Delhivery", "awb_number": "AWB-1",
             "synced_to_amazon": False},
        ]
    }
    with patch("sync_awb.confirm_shipment_api", return_value="SUCCESS"), \
         patch("sync_awb.save_state") as save_state:
        sync_awb.phase_confirm_amazon(state, _args(dry_run=True))

    save_state.assert_not_called()
    assert state["orders"][0]["synced_to_amazon"] is False


def test_orders_whitespace_stripping(mock_state):
    """--orders ' A1 , B2 ,, ' → ['A1', 'B2'] (whitespace and empties dropped)."""
    captured = {}

    def capture_confirm_phase(state, args):
        captured["orders_list"] = args.orders_list

    with patch.object(sys, 'argv',
                      ["sync_awb.py", "--amazon", "--skip-scrape",
                       "--orders", " A1 , B2 ,, "]), \
         patch("sync_awb.load_state", return_value=mock_state), \
         patch("sync_awb.save_state"), \
         patch("sync_awb.phase_confirm_amazon", side_effect=capture_confirm_phase), \
         patch("sync_awb.phase_print_labels"), \
         patch("sync_awb.SHIPROCKET_EMAIL", "test"), \
         patch("sync_awb.SHIPROCKET_PASSWORD", "test"), \
         patch.dict("os.environ", CRED_ENV):
        sync_awb.main()

    assert captured["orders_list"] == ["A1", "B2"]


def test_phase_confirm_amazon_orders_filter():
    """--orders limits the pending set (matched on amazon or shiprocket id)."""
    state = {
        "last_sync": None,
        "orders": [
            {"shiprocket_order_id": "100", "amazon_order_id": "402-1",
             "courier_name": "Delhivery", "awb_number": "AWB-1",
             "synced_to_amazon": False},
            {"shiprocket_order_id": "101", "amazon_order_id": "402-2",
             "courier_name": "Delhivery", "awb_number": "AWB-2",
             "synced_to_amazon": False},
        ]
    }
    with patch("sync_awb.confirm_shipment_api", return_value="SUCCESS") as confirm, \
         patch("sync_awb.save_state"):
        sync_awb.phase_confirm_amazon(state, _args(orders_list=["402-2"]))

    confirm.assert_called_once()
    assert confirm.call_args.kwargs["amazon_order_id"] == "402-2"


# ──────────────────────────────────────────────────
# --track mode
# ──────────────────────────────────────────────────

def test_track_flag_runs_tracking_and_skips_sync_phases(mock_state, capsys):
    with patch.object(sys, "argv", ["sync_awb.py", "--track"]), \
         patch("sync_awb.load_state", return_value=mock_state), \
         patch("sync_awb.sync_tracking", return_value={
             "checked": 3, "updated": 3, "rto": 1, "delivered": 2, "unavailable": 0
         }) as tracking, \
         patch("sync_awb.auto_assign_couriers") as assign, \
         patch("sync_awb.fetch_shiprocket_orders") as fetch, \
         patch("sync_awb.confirm_shipment_api") as confirm, \
         patch("sync_awb.SHIPROCKET_EMAIL", "test"), \
         patch("sync_awb.SHIPROCKET_PASSWORD", "test"):
        sync_awb.main()

    tracking.assert_called_once()
    assign.assert_not_called()
    fetch.assert_not_called()
    confirm.assert_not_called()

    out = capsys.readouterr().out
    assert "DELIVERY / RTO SUMMARY" in out
    assert "RTO rate" in out


def test_track_flag_does_not_require_amazon_credentials(mock_state):
    """Tracking only talks to Shiprocket, so SP-API creds must not be needed."""
    with patch.object(sys, "argv", ["sync_awb.py", "--track"]), \
         patch("sync_awb.load_state", return_value=mock_state), \
         patch("sync_awb.sync_tracking", return_value={}) as tracking, \
         patch("sync_awb.SHIPROCKET_EMAIL", "test"), \
         patch("sync_awb.SHIPROCKET_PASSWORD", "test"), \
         patch.dict("os.environ", {"AMAZON_CLIENT_ID": "", "AMAZON_CLIENT_SECRET": "",
                                   "AMAZON_REFRESH_TOKEN": ""}):
        sync_awb.main()

    tracking.assert_called_once()


def test_track_flag_exits_without_shiprocket_credentials(mock_state):
    with patch.object(sys, "argv", ["sync_awb.py", "--track"]), \
         patch("sync_awb.load_state", return_value=mock_state), \
         patch("sync_awb.sync_tracking") as tracking, \
         patch("sync_awb.SHIPROCKET_EMAIL", ""), \
         patch("sync_awb.SHIPROCKET_PASSWORD", ""):
        with pytest.raises(SystemExit) as exc:
            sync_awb.main()

    assert exc.value.code == 1
    tracking.assert_not_called()


def test_track_flags_are_passed_through(mock_state):
    with patch.object(sys, "argv",
                      ["sync_awb.py", "--track", "--track-limit", "25",
                       "--track-all", "--dry-run"]), \
         patch("sync_awb.load_state", return_value=mock_state), \
         patch("sync_awb.sync_tracking", return_value={}) as tracking, \
         patch("sync_awb.SHIPROCKET_EMAIL", "test"), \
         patch("sync_awb.SHIPROCKET_PASSWORD", "test"):
        sync_awb.main()

    kwargs = tracking.call_args.kwargs
    assert kwargs["limit"] == 25
    assert kwargs["refresh_settled"] is True
    assert kwargs["dry_run"] is True


def test_track_report_shows_rto_rows(mock_state, capsys):
    from freight_db import FreightDB

    db = FreightDB()
    db.insert_freight("402-b", "2", "AWB-b", 60.0)
    db.update_tracking("AWB-b", "RTO Initiated", is_rto=True)

    with patch.object(sys, "argv", ["sync_awb.py", "--track"]), \
         patch("sync_awb.load_state", return_value=mock_state), \
         patch("sync_awb.sync_tracking", return_value={}), \
         patch("sync_awb.SHIPROCKET_EMAIL", "test"), \
         patch("sync_awb.SHIPROCKET_PASSWORD", "test"):
        sync_awb.main()

    out = capsys.readouterr().out
    assert "RECENT RTOs" in out
    assert "402-b" in out
    assert "60.00" in out
