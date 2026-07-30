import sqlite3

from freight_db import FreightDB


def _all_rows(db):
    with sqlite3.connect(db.db_path) as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, channel_order_id, awb_number, freight_amount FROM shipments ORDER BY id"
        )
        return cur.fetchall()


def test_upsert_by_awb_then_order_id_updates_same_row():
    db = FreightDB()
    # First insert keyed by both
    db.insert_freight(channel_order_id="402-1", shiprocket_order_id="10",
                      awb_number="AWB-1", freight_amount=50.0)
    # Update via AWB only
    db.insert_freight(channel_order_id=None, shiprocket_order_id="10",
                      awb_number="AWB-1", freight_amount=60.0)
    # Update via order id only
    db.insert_freight(channel_order_id="402-1", shiprocket_order_id="10",
                      awb_number=None, freight_amount=70.0)

    rows = _all_rows(db)
    assert len(rows) == 1
    _id, order_id, awb, amount = rows[0]
    assert order_id == "402-1"
    assert awb == "AWB-1"
    assert amount == 70.0


def test_conflicting_two_row_case_prefers_awb_row():
    """AWB matches row A, order id matches row B: the AWB row wins and row B
    is left untouched (no silent row merging/deletion)."""
    db = FreightDB()
    db.insert_freight(channel_order_id=None, shiprocket_order_id="1",
                      awb_number="AWB-X", freight_amount=10.0)      # row A
    db.insert_freight(channel_order_id="402-9", shiprocket_order_id="2",
                      awb_number=None, freight_amount=20.0)         # row B

    # Conflicting upsert: AWB→A, order→B
    db.insert_freight(channel_order_id="402-9", shiprocket_order_id="3",
                      awb_number="AWB-X", freight_amount=99.0)

    rows = _all_rows(db)
    assert len(rows) == 2
    by_awb = {r[2]: r for r in rows}
    # Row A (AWB match) got the new amount but NOT the stolen order id
    assert by_awb["AWB-X"][3] == 99.0
    assert by_awb["AWB-X"][1] is None
    # Row B untouched
    assert by_awb[None][1] == "402-9"
    assert by_awb[None][3] == 20.0


def test_keyless_insert_rejected():
    db = FreightDB()
    db.insert_freight(channel_order_id=None, shiprocket_order_id="55",
                      awb_number=None, freight_amount=42.0)
    assert _all_rows(db) == []

    # Empty strings are normalized to None and rejected the same way
    db.insert_freight(channel_order_id="", shiprocket_order_id="55",
                      awb_number="", freight_amount=42.0)
    assert _all_rows(db) == []


def test_get_freight_maps_split_shape():
    db = FreightDB()
    db.insert_freight(channel_order_id="402-1", shiprocket_order_id="1",
                      awb_number="AWB-1", freight_amount=50.0)
    db.insert_freight(channel_order_id="402-2", shiprocket_order_id="2",
                      awb_number=None, freight_amount=30.0)
    db.insert_freight(channel_order_id=None, shiprocket_order_id="3",
                      awb_number="AWB-3", freight_amount=25.0)

    maps = db.get_freight_maps()
    assert set(maps.keys()) == {"by_awb", "by_order_id"}
    assert maps["by_awb"] == {"AWB-1": 50.0, "AWB-3": 25.0}
    assert maps["by_order_id"] == {"402-1": 50.0, "402-2": 30.0}


def test_get_all_freight_costs_flat_dict_compat():
    db = FreightDB()
    db.insert_freight(channel_order_id="402-1", shiprocket_order_id="1",
                      awb_number="AWB-1", freight_amount=50.0)
    costs = db.get_all_freight_costs()
    assert costs == {"AWB-1": 50.0, "402-1": 50.0}


def test_is_order_in_db():
    db = FreightDB()
    db.insert_freight(channel_order_id="402-1", shiprocket_order_id="1",
                      awb_number="AWB-1", freight_amount=50.0)
    assert db.is_order_in_db(channel_order_id="402-1") is True
    assert db.is_order_in_db(awb_number="AWB-1") is True
    assert db.is_order_in_db(channel_order_id="402-nope") is False


def test_singleton_per_path(tmp_path):
    a = FreightDB(str(tmp_path / "a.db"))
    a2 = FreightDB(str(tmp_path / "a.db"))
    b = FreightDB(str(tmp_path / "b.db"))
    assert a is a2
    assert a is not b


# ──────────────────────────────────────────────────
# Delivery tracking / RTO
# ──────────────────────────────────────────────────

def test_tracking_columns_are_added_to_existing_table(tmp_path):
    """An older shipments table gets the tracking columns without data loss."""
    db_path = str(tmp_path / "legacy.db")
    with sqlite3.connect(db_path) as conn:
        conn.execute("""
            CREATE TABLE shipments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_order_id TEXT,
                shiprocket_order_id TEXT,
                awb_number TEXT,
                freight_amount REAL,
                charged_weight REAL,
                zone TEXT,
                source TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(awb_number),
                UNIQUE(channel_order_id)
            )
        """)
        conn.execute(
            "INSERT INTO shipments (channel_order_id, awb_number, freight_amount) "
            "VALUES ('402-legacy', 'AWB-LEGACY', 42.0)"
        )
        conn.commit()

    db = FreightDB(db_path)

    with sqlite3.connect(db.db_path) as conn:
        cur = conn.cursor()
        cur.execute("PRAGMA table_info(shipments)")
        columns = {row[1] for row in cur.fetchall()}
        assert {"tracking_status", "is_rto", "is_delivered",
                "tracking_updated_at"} <= columns
        cur.execute("SELECT freight_amount FROM shipments WHERE awb_number='AWB-LEGACY'")
        assert cur.fetchone()[0] == 42.0  # pre-existing data preserved

    # Migration is idempotent (constructor runs again on a fresh registry).
    FreightDB._instances.clear()
    assert FreightDB(db_path) is not None


def test_update_tracking_sets_status_and_flags():
    db = FreightDB()
    db.insert_freight("402-1", "10", "AWB-1", 55.0)

    assert db.update_tracking("AWB-1", "Delivered", status_at="2026-07-01 10:00",
                              location="Chennai", is_delivered=True) is True

    rows = db.get_rto_shipments()
    assert rows == []  # delivered, not RTO
    summary = db.get_tracking_summary()
    assert summary["delivered"] == 1
    assert summary["rto"] == 0


def test_update_tracking_requires_existing_row():
    """Tracking must never create a freight row with no freight amount."""
    db = FreightDB()
    assert db.update_tracking("AWB-UNKNOWN", "Delivered", is_delivered=True) is False
    assert _all_rows(db) == []


def test_update_tracking_rejects_missing_awb():
    db = FreightDB()
    assert db.update_tracking(None, "Delivered") is False


def test_is_rto_flag_is_sticky():
    """RTO Initiated then RTO Delivered stays an RTO; a later scan can't clear it."""
    db = FreightDB()
    db.insert_freight("402-2", "11", "AWB-2", 80.0)

    db.update_tracking("AWB-2", "RTO Initiated", is_rto=True)
    db.update_tracking("AWB-2", "RTO Delivered", is_rto=False, is_delivered=True)

    summary = db.get_tracking_summary()
    assert summary["rto"] == 1


def test_tracking_summary_counts_and_rto_cost():
    db = FreightDB()
    db.insert_freight("402-a", "1", "AWB-a", 50.0)
    db.insert_freight("402-b", "2", "AWB-b", 60.0)
    db.insert_freight("402-c", "3", "AWB-c", 70.0)
    db.insert_freight("402-d", "4", "AWB-d", 80.0)  # never tracked

    db.update_tracking("AWB-a", "Delivered", is_delivered=True)
    db.update_tracking("AWB-b", "RTO Initiated", is_rto=True)
    db.update_tracking("AWB-c", "In Transit")

    summary = db.get_tracking_summary()
    assert summary["total_tracked"] == 3
    assert summary["delivered"] == 1
    assert summary["rto"] == 1
    assert summary["in_transit"] == 1
    assert summary["untracked"] == 1
    assert summary["rto_freight_cost"] == 60.0
    # Rate is over settled shipments only (1 delivered + 1 RTO), not in-transit.
    assert summary["rto_rate"] == 50.0
    assert summary["by_status"]["Delivered"] == 1


def test_tracking_summary_empty_db_has_no_division_error():
    summary = FreightDB().get_tracking_summary()
    assert summary["rto_rate"] == 0.0
    assert summary["total_tracked"] == 0


def test_get_awbs_needing_tracking_skips_settled():
    db = FreightDB()
    db.insert_freight("402-a", "1", "AWB-a", 50.0)
    db.insert_freight("402-b", "2", "AWB-b", 60.0)
    db.insert_freight("402-c", "3", "AWB-c", 70.0)
    db.insert_freight("402-d", "4", "AWB-d", 80.0)

    db.update_tracking("AWB-a", "Delivered", is_delivered=True)
    db.update_tracking("AWB-b", "RTO Delivered", is_rto=True)
    db.update_tracking("AWB-c", "RTO Initiated", is_rto=True)  # still moving

    pending = {r["awb_number"] for r in db.get_awbs_needing_tracking()}
    assert pending == {"AWB-c", "AWB-d"}

    # refresh_settled re-polls everything.
    everything = {r["awb_number"] for r in db.get_awbs_needing_tracking(refresh_settled=True)}
    assert everything == {"AWB-a", "AWB-b", "AWB-c", "AWB-d"}


def test_get_awbs_needing_tracking_respects_limit():
    db = FreightDB()
    for i in range(5):
        db.insert_freight(f"402-{i}", str(i), f"AWB-{i}", 10.0)
    assert len(db.get_awbs_needing_tracking(limit=2)) == 2


def test_get_awbs_needing_tracking_ignores_rows_without_awb():
    db = FreightDB()
    db.insert_freight("402-noawb", "1", None, 0.0)
    assert db.get_awbs_needing_tracking() == []


def test_get_rto_shipments_returns_freight_and_status():
    db = FreightDB()
    db.insert_freight("402-b", "2", "AWB-b", 60.0)
    db.update_tracking("AWB-b", "RTO Initiated", status_at="2026-07-02", is_rto=True)

    rows = db.get_rto_shipments()
    assert len(rows) == 1
    assert rows[0]["channel_order_id"] == "402-b"
    assert rows[0]["freight_amount"] == 60.0
    assert rows[0]["tracking_status"] == "RTO Initiated"
