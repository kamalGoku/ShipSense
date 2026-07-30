import sqlite3
import os
import threading

import config
from logger import get_logger

logger = get_logger(__name__)

# Kept for backward compatibility with older imports; prefer config.FREIGHT_DB_PATH.
DB_PATH = config.FREIGHT_DB_PATH


class FreightDB:
    # Singleton-per-path (mirrors OrderDB): one instance per resolved db path.
    _instances = {}
    _lock = threading.Lock()

    def __new__(cls, db_path=None):
        db_path = db_path or config.FREIGHT_DB_PATH
        resolved = os.path.abspath(db_path)
        with cls._lock:
            instance = cls._instances.get(resolved)
            if instance is None:
                instance = super(FreightDB, cls).__new__(cls)
                instance.db_path = resolved
                instance._init_db()
                cls._instances[resolved] = instance
            return instance

    def _init_db(self):
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS shipments (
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
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_channel_order_id ON shipments(channel_order_id)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_awb_number ON shipments(awb_number)")
            self._migrate_tracking_columns(cursor)
            conn.commit()

    @staticmethod
    def _migrate_tracking_columns(cursor):
        """Add the delivery-tracking columns to an existing shipments table.

        Done with ALTER TABLE rather than a new table so existing freight
        history is preserved on upgrade. Each column is added independently and
        idempotently, so a partially migrated DB completes on the next run.
        """
        cursor.execute("PRAGMA table_info(shipments)")
        existing = {row[1] for row in cursor.fetchall()}

        for name, ddl in (
            # Courier status verbatim, e.g. "Delivered", "RTO Initiated".
            ("tracking_status", "tracking_status TEXT"),
            # Courier's timestamp for that status (their format, kept as text).
            ("tracking_status_at", "tracking_status_at TEXT"),
            # 1 once the shipment has entered any RTO state. Sticky: an RTO that
            # later reads "RTO Delivered" must still count as an RTO.
            ("is_rto", "is_rto INTEGER DEFAULT 0"),
            ("is_delivered", "is_delivered INTEGER DEFAULT 0"),
            ("tracking_location", "tracking_location TEXT"),
            # When *we* last refreshed, used to skip settled shipments.
            ("tracking_updated_at", "tracking_updated_at TIMESTAMP"),
        ):
            if name not in existing:
                cursor.execute(f"ALTER TABLE shipments ADD COLUMN {ddl}")

        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_tracking_status ON shipments(tracking_status)"
        )

    def insert_freight(self, channel_order_id, shiprocket_order_id, awb_number, freight_amount, charged_weight=None, zone=None, source='api'):
        """Explicit upsert keyed on awb_number, then channel_order_id.

        INSERT OR REPLACE is intentionally NOT used: with two UNIQUE
        constraints it can silently delete/merge two distinct rows that each
        conflict on a different key. Instead we locate the existing row (AWB
        match preferred) and UPDATE it, or INSERT a new one.

        Every row must carry at least one lookup key (channel_order_id or
        awb_number); otherwise the row could never be found again and the
        freight would be re-fetched every run (e.g. zero-freight lookups for
        cancelled orders). Such calls are rejected with an error log.
        """
        # Normalize empty strings to None so the key checks are meaningful
        channel_order_id = channel_order_id or None
        awb_number = awb_number or None

        if channel_order_id is None and awb_number is None:
            logger.error(
                "Refusing to insert freight row with neither channel_order_id "
                "nor awb_number (SR#%s, amount=%s): it could never be looked "
                "up again. Pass the channel_order_id used for the lookup.",
                shiprocket_order_id, freight_amount,
            )
            return

        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()

                row_by_awb = None
                if awb_number is not None:
                    cursor.execute("SELECT id FROM shipments WHERE awb_number = ?", (awb_number,))
                    r = cursor.fetchone()
                    row_by_awb = r[0] if r else None

                row_by_order = None
                if channel_order_id is not None:
                    cursor.execute("SELECT id FROM shipments WHERE channel_order_id = ?", (channel_order_id,))
                    r = cursor.fetchone()
                    row_by_order = r[0] if r else None

                if (row_by_awb is not None and row_by_order is not None
                        and row_by_awb != row_by_order):
                    logger.error(
                        "Freight upsert conflict: AWB %s matches row %s but "
                        "order %s matches row %s. Preferring the AWB match; "
                        "row %s is left untouched.",
                        awb_number, row_by_awb, channel_order_id, row_by_order, row_by_order,
                    )
                    target_id = row_by_awb
                    # Don't steal the channel_order_id from the other row —
                    # that would violate the UNIQUE constraint.
                    channel_order_id = None
                else:
                    target_id = row_by_awb if row_by_awb is not None else row_by_order

                if target_id is not None:
                    cursor.execute("""
                        UPDATE shipments
                        SET channel_order_id = COALESCE(?, channel_order_id),
                            shiprocket_order_id = COALESCE(?, shiprocket_order_id),
                            awb_number = COALESCE(?, awb_number),
                            freight_amount = ?,
                            charged_weight = ?,
                            zone = ?,
                            source = ?
                        WHERE id = ?
                    """, (channel_order_id, shiprocket_order_id, awb_number,
                          freight_amount, charged_weight, zone, source, target_id))
                else:
                    cursor.execute("""
                        INSERT INTO shipments
                        (channel_order_id, shiprocket_order_id, awb_number, freight_amount, charged_weight, zone, source)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                    """, (channel_order_id, shiprocket_order_id, awb_number,
                          freight_amount, charged_weight, zone, source))
                conn.commit()
        except Exception as e:
            logger.error(f"Failed to insert freight data into DB: {e}")

    def get_freight_maps(self):
        """Return freight costs split by key type.

        Returns {"by_awb": {awb_number: freight_amount},
                 "by_order_id": {channel_order_id: freight_amount}}.
        Prefer this over get_all_freight_costs(), whose flat dict can collide
        AWB keys with order-id keys.
        """
        maps = {"by_awb": {}, "by_order_id": {}}
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT channel_order_id, awb_number, freight_amount FROM shipments")
                for channel_order_id, awb_number, freight_amount in cursor.fetchall():
                    if awb_number:
                        maps["by_awb"][awb_number] = freight_amount
                    if channel_order_id:
                        maps["by_order_id"][channel_order_id] = freight_amount
        except Exception as e:
            logger.error(f"Failed to fetch freight data from DB: {e}")
        return maps

    def get_all_freight_costs(self):
        """DEPRECATED: returns one flat dict mixing awb_number and
        channel_order_id keys (collisions possible). Use get_freight_maps().
        Kept for existing callers (sync_dashboard.py)."""
        maps = self.get_freight_maps()
        costs = {}
        costs.update(maps["by_awb"])
        costs.update(maps["by_order_id"])
        return costs

    # ──────────────────────────────────────────────────
    # Delivery tracking / RTO
    # ──────────────────────────────────────────────────

    def update_tracking(self, awb_number, status, status_at=None, location=None,
                        is_rto=False, is_delivered=False):
        """Record the latest courier status for an AWB.

        Only updates an existing shipments row: tracking is a refresh of freight
        history, and inserting here would create rows with no freight amount
        that the dashboard would then read as zero-cost shipments.

        is_rto is sticky (ORed with the stored value) because a shipment that
        reaches "RTO Delivered" is still an RTO, and because the P&L needs to
        count every return that happened, not just the ones in an RTO state
        right now. is_delivered is not sticky -- a forward "Delivered" can be
        superseded, and it is derived from the current status.
        """
        if not awb_number:
            logger.error("Refusing to update tracking without an awb_number.")
            return False

        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    UPDATE shipments
                    SET tracking_status = ?,
                        tracking_status_at = ?,
                        tracking_location = ?,
                        is_rto = MAX(COALESCE(is_rto, 0), ?),
                        is_delivered = ?,
                        tracking_updated_at = CURRENT_TIMESTAMP
                    WHERE awb_number = ?
                """, (status, status_at, location,
                      1 if is_rto else 0, 1 if is_delivered else 0, awb_number))
                conn.commit()
                if cursor.rowcount == 0:
                    logger.debug(
                        f"  ⚠️ No freight row for AWB {awb_number}; tracking not stored."
                    )
                    return False
                return True
        except Exception as e:
            logger.error(f"Failed to update tracking for AWB {awb_number}: {e}")
            return False

    def get_shipment(self, channel_order_id=None, awb_number=None):
        """One shipment row (freight + tracking) looked up by order id or AWB.

        Order id is tried first because that is what a seller reads off the
        marketplace; AWB is the fallback for when they paste the waybill.
        Returns None if neither matches.
        """
        columns = ("channel_order_id", "shiprocket_order_id", "awb_number",
                   "freight_amount", "charged_weight", "zone", "source",
                   "created_at", "tracking_status", "tracking_status_at",
                   "tracking_location", "is_rto", "is_delivered",
                   "tracking_updated_at")
        select = f"SELECT {', '.join(columns)} FROM shipments WHERE "

        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                row = None
                if channel_order_id:
                    cursor.execute(select + "channel_order_id = ?", (str(channel_order_id),))
                    row = cursor.fetchone()
                if row is None and awb_number:
                    cursor.execute(select + "awb_number = ?", (str(awb_number),))
                    row = cursor.fetchone()
                if row is None:
                    return None

                shipment = dict(zip(columns, row))
                shipment["is_rto"] = bool(shipment["is_rto"])
                shipment["is_delivered"] = bool(shipment["is_delivered"])
                return shipment
        except Exception as e:
            logger.error(f"Failed to look up shipment: {e}")
            return None

    def get_shipments_missing_awb(self):
        """Shipments that have a shiprocket_order_id but no AWB.

        These are orders whose freight was recorded before a courier was
        assigned. The caller can look up the AWB from Shiprocket and
        backfill it with update_awb().
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT shiprocket_order_id, channel_order_id
                    FROM shipments
                    WHERE (awb_number IS NULL OR awb_number = '')
                      AND shiprocket_order_id IS NOT NULL
                      AND shiprocket_order_id != ''
                """)
                return [
                    {"shiprocket_order_id": row[0], "channel_order_id": row[1]}
                    for row in cursor.fetchall()
                ]
        except Exception as e:
            logger.error(f"Failed to list shipments missing AWB: {e}")
            return []

    def update_awb(self, shiprocket_order_id, awb_number):
        """Set the AWB on a shipment row identified by shiprocket_order_id.

        Returns True if a row was updated.
        """
        if not shiprocket_order_id or not awb_number:
            return False
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    UPDATE shipments SET awb_number = ?
                    WHERE shiprocket_order_id = ?
                      AND (awb_number IS NULL OR awb_number = '')
                """, (str(awb_number), str(shiprocket_order_id)))
                conn.commit()
                return cursor.rowcount > 0
        except Exception as e:
            logger.error(f"Failed to update AWB for SR#{shiprocket_order_id}: {e}")
            return False

    def get_awbs_needing_tracking(self, limit=None, refresh_settled=False):
        """AWBs worth polling, freshest shipments first.

        Skips shipments already settled (delivered or RTO complete) unless
        refresh_settled is set, since their status will not change again and
        each poll costs an API call.
        """
        query = """
            SELECT awb_number, channel_order_id, tracking_status
            FROM shipments
            WHERE awb_number IS NOT NULL AND awb_number != ''
        """
        if not refresh_settled:
            query += """
              AND COALESCE(is_delivered, 0) = 0
              AND NOT (COALESCE(is_rto, 0) = 1
                       AND LOWER(COALESCE(tracking_status, '')) LIKE '%rto delivered%')
            """
        query += " ORDER BY created_at DESC"
        if limit:
            query += f" LIMIT {int(limit)}"

        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute(query)
                return [
                    {"awb_number": awb, "channel_order_id": order_id,
                     "tracking_status": status}
                    for awb, order_id, status in cursor.fetchall()
                ]
        except Exception as e:
            logger.error(f"Failed to list AWBs needing tracking: {e}")
            return []

    def get_tracking_summary(self):
        """Counts and RTO freight cost, for the dashboard and CLI report.

        rto_freight_cost is the freight already spent on shipments that came
        back -- money paid for revenue never earned, which is the blind spot
        this table exists to close. Forward freight is charged on an RTO too,
        and typically the return leg as well, so this is a floor, not the
        full loss.
        """
        summary = {
            "total_tracked": 0, "delivered": 0, "rto": 0, "in_transit": 0,
            "untracked": 0, "rto_freight_cost": 0.0, "rto_rate": 0.0,
            "by_status": {},
        }
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT
                        SUM(CASE WHEN tracking_status IS NOT NULL THEN 1 ELSE 0 END),
                        SUM(CASE WHEN COALESCE(is_delivered, 0) = 1 THEN 1 ELSE 0 END),
                        SUM(CASE WHEN COALESCE(is_rto, 0) = 1 THEN 1 ELSE 0 END),
                        SUM(CASE WHEN tracking_status IS NULL THEN 1 ELSE 0 END),
                        SUM(CASE WHEN COALESCE(is_rto, 0) = 1
                                 THEN COALESCE(freight_amount, 0) ELSE 0 END)
                    FROM shipments
                    WHERE awb_number IS NOT NULL AND awb_number != ''
                """)
                tracked, delivered, rto, untracked, rto_cost = cursor.fetchone()
                summary["total_tracked"] = tracked or 0
                summary["delivered"] = delivered or 0
                summary["rto"] = rto or 0
                summary["untracked"] = untracked or 0
                summary["rto_freight_cost"] = round(rto_cost or 0.0, 2)
                summary["in_transit"] = max(
                    0, summary["total_tracked"] - summary["delivered"] - summary["rto"]
                )
                # Rate over settled shipments only; counting in-transit ones as
                # successful would understate RTO early in a shipment's life.
                settled = summary["delivered"] + summary["rto"]
                if settled:
                    summary["rto_rate"] = round(summary["rto"] / settled * 100, 2)

                cursor.execute("""
                    SELECT tracking_status, COUNT(*)
                    FROM shipments
                    WHERE tracking_status IS NOT NULL
                    GROUP BY tracking_status
                    ORDER BY COUNT(*) DESC
                """)
                summary["by_status"] = dict(cursor.fetchall())
        except Exception as e:
            logger.error(f"Failed to build tracking summary: {e}")
        return summary

    def get_rto_shipments(self, limit=50):
        """Shipments that came back, most recent first."""
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT channel_order_id, awb_number, tracking_status,
                           tracking_status_at, freight_amount
                    FROM shipments
                    WHERE COALESCE(is_rto, 0) = 1
                    ORDER BY tracking_updated_at DESC
                    LIMIT ?
                """, (int(limit),))
                return [
                    {"channel_order_id": r[0], "awb_number": r[1],
                     "tracking_status": r[2], "tracking_status_at": r[3],
                     "freight_amount": r[4]}
                    for r in cursor.fetchall()
                ]
        except Exception as e:
            logger.error(f"Failed to list RTO shipments: {e}")
            return []

    def is_order_in_db(self, channel_order_id=None, awb_number=None):
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                if channel_order_id:
                    cursor.execute("SELECT 1 FROM shipments WHERE channel_order_id = ?", (channel_order_id,))
                    if cursor.fetchone():
                        return True
                if awb_number:
                    cursor.execute("SELECT 1 FROM shipments WHERE awb_number = ?", (awb_number,))
                    if cursor.fetchone():
                        return True
        except Exception as e:
            logger.error(f"DB lookup error: {e}")
        return False
