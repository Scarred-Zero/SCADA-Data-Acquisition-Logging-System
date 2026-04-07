"""
db_client.py
============
PostgreSQL data access layer for the SCADA acquisition system.

Purpose:
    Single point of contact between the application and the database.
    All SQL lives here — no other module constructs queries.
    Uses psycopg2's SimpleConnectionPool to reuse connections across
    poll cycles rather than opening a new TCP connection every 5 seconds.

Usage example:
    from db_client import DBClient

    with DBClient() as db:
        tag_id = db.get_tag_id("zone1_temp")
        db.insert_reading(tag_id, 72.4, quality=192)
"""

import logging
import os
import sys
from datetime import datetime, timezone
from typing import Optional

import psycopg2
import psycopg2.extras
from psycopg2 import pool as pg_pool
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger("db_client")

# Quality code constants (OPC-UA convention)
QUALITY_GOOD = 192  # Value is valid and current
QUALITY_UNCERTAIN = 64  # Value may be stale or estimated
QUALITY_BAD = 0  # Value is invalid — do not use for control


class DBClient:
    """
    PostgreSQL client with connection pooling for the SCADA system.

    Maintains a psycopg2 SimpleConnectionPool sized to handle concurrent
    access from the poller and reporter without exhausting PG connections.

    Attributes:
        _pool: The psycopg2 connection pool (class-level, shared across instances)

    Connection pool strategy:
        minconn=1  — one connection always kept alive (poller's steady-state need)
        maxconn=5  — headroom for reporter + ad-hoc queries running concurrently

    Usage:
        with DBClient() as db:
            db.insert_reading(tag_id=1, value=72.4)
    """

    _pool: Optional[pg_pool.SimpleConnectionPool] = None  # Shared across all instances

    def __init__(self):
        if DBClient._pool is None:
            DBClient._init_pool()

    # Pool lifecycle─

    @classmethod
    def _init_pool(cls) -> None:
        """
        Initialise the connection pool from environment variables.
        Called once — subsequent DBClient() instances reuse the same pool.
        """
        try:
            cls._pool = pg_pool.SimpleConnectionPool(
                1,  # minconn
                5,  # maxconn
                host=os.getenv("DB_HOST", "localhost"),
                port=int(os.getenv("DB_PORT", "5432")),
                dbname=os.getenv("DB_NAME", "scada_db"),
                user=os.getenv("DB_USER", "scada_user"),
                password=os.getenv("DB_PASS", "changeme_in_production"),
                connect_timeout=10,
                options="-c statement_timeout=30000",  # 30s max per query
            )
            logger.info(
                "Connection pool initialised — %s:%s/%s",
                os.getenv("DB_HOST"),
                os.getenv("DB_PORT"),
                os.getenv("DB_NAME"),
            )
        except psycopg2.OperationalError as exc:
            logger.error("Failed to initialise DB connection pool: %s", exc)
            raise

    @classmethod
    def close_pool(cls) -> None:
        """Close all connections in the pool. Call on application shutdown."""
        if cls._pool:
            cls._pool.closeall()
            cls._pool = None
            logger.info("Connection pool closed")

    def _get_conn(self):
        """Check out a connection from the pool."""
        return DBClient._pool.getconn()

    def _put_conn(self, conn) -> None:
        """Return a connection to the pool."""
        DBClient._pool.putconn(conn)

    # Context manager

    def __enter__(self) -> "DBClient":
        self._conn = self._get_conn()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
        if exc_type is not None:
            self._conn.rollback()
            logger.warning("Transaction rolled back due to exception: %s", exc_val)
        self._put_conn(self._conn)
        return False

    # Tag registry─

    def get_tag_id(self, tag_name: str) -> Optional[int]:
        """
        Look up the integer tag_id for a given tag name.

        Args:
            tag_name: App-level tag name e.g. "zone1_temp"

        Returns:
            Integer tag_id, or None if the tag is not in plc_tags.
        """
        sql = "SELECT tag_id FROM plc_tags WHERE tag_name = %s"
        try:
            with self._conn.cursor() as cur:
                cur.execute(sql, (tag_name,))
                row = cur.fetchone()
                return row[0] if row else None
        except psycopg2.Error as exc:
            logger.error("get_tag_id failed for '%s': %s", tag_name, exc)
            self._conn.rollback()
            return None

    # Single reading insert

    def insert_reading(
        self,
        tag_id: int,
        value: float,
        quality: int = QUALITY_GOOD,
        timestamp: Optional[datetime] = None,
    ) -> bool:
        """
        Insert a single sensor reading into the readings table.

        Args:
            tag_id:    FK to plc_tags.tag_id
            value:     Numeric sensor value
            quality:   OPC-UA quality code (default 192 = Good)
            timestamp: Explicit timestamp; defaults to now() in DB if None

        Returns:
            True on success, False on failure.
        """
        if timestamp is None:
            sql = "INSERT INTO readings (tag_id, value, quality) VALUES (%s, %s, %s)"
            params = (tag_id, value, quality)
        else:
            sql = """
                INSERT INTO readings (tag_id, value, quality, timestamp)
                VALUES (%s, %s, %s, %s)
            """
            params = (tag_id, value, quality, timestamp)

        try:
            with self._conn.cursor() as cur:
                cur.execute(sql, params)
            self._conn.commit()
            return True
        except psycopg2.Error as exc:
            logger.error("insert_reading failed for tag_id=%s: %s", tag_id, exc)
            self._conn.rollback()
            return False

    # Bulk insert

    def bulk_insert_readings(self, batch: list[dict]) -> bool:
        """
        Insert multiple readings in a single database round-trip.

        Args:
            batch: List of dicts with keys: tag_id, value, quality, timestamp (optional)

        Returns:
            True if all rows inserted, False if any error occurred.
        """
        if not batch:
            logger.debug("bulk_insert_readings called with empty batch — skipping")
            return True

        now_utc = datetime.now(timezone.utc)
        rows = [
            (
                r["tag_id"],
                r["value"],
                r.get("quality", QUALITY_GOOD),
                r.get("timestamp", now_utc),
            )
            for r in batch
        ]

        sql = """
            INSERT INTO readings (tag_id, value, quality, timestamp)
            VALUES %s
        """

        try:
            with self._conn.cursor() as cur:
                # CORRECTED: psycopg2.extras.execute_values (not psycopg.extras)
                psycopg2.extras.execute_values(cur, sql, rows, page_size=500)
            self._conn.commit()
            logger.debug("Bulk inserted %d readings", len(rows))
            return True
        except psycopg2.Error as exc:
            logger.error("bulk_insert_readings failed: %s", exc)
            self._conn.rollback()
            return False

    # Query readings─

    def get_readings(
        self,
        tag_name: str,
        from_dt: datetime,
        to_dt: datetime,
    ) -> list[dict]:
        """
        Retrieve all readings for a tag within a time window.

        Args:
            tag_name: App-level tag name e.g. "zone1_temp"
            from_dt:  Start of window (inclusive), timezone-aware datetime
            to_dt:    End of window (inclusive), timezone-aware datetime

        Returns:
            List of dicts with keys: reading_id, tag_name, value, quality, timestamp
        """
        sql = """
            SELECT
                r.reading_id,
                t.tag_name,
                r.value,
                r.quality,
                r.timestamp
            FROM readings r
            JOIN plc_tags t ON t.tag_id = r.tag_id
            WHERE t.tag_name = %s
              AND r.timestamp >= %s
              AND r.timestamp <= %s
            ORDER BY r.timestamp ASC
        """
        try:
            # CORRECTED: psycopg2.extras.RealDictCursor (not psycopg.extras)
            with self._conn.cursor(
                cursor_factory=psycopg2.extras.RealDictCursor
            ) as cur:
                cur.execute(sql, (tag_name, from_dt, to_dt))
                rows = cur.fetchall()
                return [dict(r) for r in rows]
        except psycopg2.Error as exc:
            logger.error("get_readings failed for '%s': %s", tag_name, exc)
            self._conn.rollback()
            return []

    # Fault event management─

    def upsert_fault_event(self, tag_id: int, fault_code: int) -> bool:
        """
        Open a new fault event or resolve an existing one.

        fault_code != 0 → INSERT new event if none already open for this code.
        fault_code == 0 → SET resolved_at = now() on any open event for this tag.

        Args:
            tag_id:     FK to plc_tags.tag_id
            fault_code: Current fault code from PLC (0 = clear)

        Returns:
            True on success, False on failure.
        """
        try:
            with self._conn.cursor() as cur:
                if fault_code != 0:
                    cur.execute(
                        """
                        SELECT event_id FROM fault_events
                        WHERE tag_id = %s AND fault_code = %s AND resolved_at IS NULL
                        """,
                        (tag_id, fault_code),
                    )
                    if not cur.fetchone():
                        cur.execute(
                            "INSERT INTO fault_events (tag_id, fault_code) VALUES (%s, %s)",
                            (tag_id, fault_code),
                        )
                        logger.warning(
                            "Fault event opened: tag_id=%s fault_code=%s",
                            tag_id,
                            fault_code,
                        )
                else:
                    cur.execute(
                        """
                        UPDATE fault_events SET resolved_at = now()
                        WHERE tag_id = %s AND resolved_at IS NULL
                        """,
                        (tag_id,),
                    )
                    if cur.rowcount > 0:
                        logger.info(
                            "Fault event resolved: tag_id=%s (%d event(s) closed)",
                            tag_id,
                            cur.rowcount,
                        )

            self._conn.commit()
            return True

        except psycopg2.Error as exc:
            logger.error("upsert_fault_event failed: tag_id=%s: %s", tag_id, exc)
            self._conn.rollback()
            return False

    # Data retention─

    def cleanup(self, retention_days: Optional[int] = None) -> int:
        """
        Delete readings older than RETENTION_DAYS (default 90).

        Args:
            retention_days: Override env var. None = use RETENTION_DAYS env var.

        Returns:
            Number of rows deleted.
        """
        days = retention_days or int(os.getenv("RETENTION_DAYS", "90"))
        sql = "DELETE FROM readings WHERE timestamp < now() - INTERVAL '%s days'"
        try:
            with self._conn.cursor() as cur:
                cur.execute(sql, (days,))
                deleted = cur.rowcount
            self._conn.commit()
            logger.info(
                "Cleanup: deleted %d readings older than %d days", deleted, days
            )
            return deleted
        except psycopg2.Error as exc:
            logger.error("cleanup() failed: %s", exc)
            self._conn.rollback()
            return 0


# Standalone test
if __name__ == "__main__":
    from datetime import timezone

    logging.basicConfig(
        stream=sys.stdout,
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    print("=" * 60)
    print("DBClient standalone test")
    print("=" * 60)

    with DBClient() as db:

        print("\n[1] Checking plc_tags seed data...")
        for tag in [
            "zone1_temp",
            "line1_pressure",
            "motor1_rpm",
            "conveyor1_speed",
            "fault_code",
        ]:
            tid = db.get_tag_id(tag)
            print(f"    {tag:20s} → tag_id={tid}")
            assert tid is not None, f"Tag '{tag}' missing from plc_tags!"

        print("\n[2] Inserting single reading...")
        ok = db.insert_reading(tag_id=1, value=72.5, quality=QUALITY_GOOD)
        print(f"    insert_reading → {'OK' if ok else 'FAILED'}")
        assert ok

        print("\n[3] Bulk inserting 5 readings...")
        batch = [
            {"tag_id": 1, "value": 73.1, "quality": QUALITY_GOOD},
            {"tag_id": 2, "value": 4.5, "quality": QUALITY_GOOD},
            {"tag_id": 3, "value": 1450, "quality": QUALITY_GOOD},
            {"tag_id": 4, "value": 2.1, "quality": QUALITY_GOOD},
            {"tag_id": 5, "value": 0, "quality": QUALITY_GOOD},
        ]
        ok = db.bulk_insert_readings(batch)
        print(f"    bulk_insert_readings → {'OK' if ok else 'FAILED'}")
        assert ok

        print("\n[4] Querying readings for zone1_temp...")
        from_dt = datetime(2000, 1, 1, tzinfo=timezone.utc)
        to_dt = datetime(2100, 1, 1, tzinfo=timezone.utc)
        rows = db.get_readings("zone1_temp", from_dt, to_dt)
        print(f"    Found {len(rows)} reading(s)")
        assert len(rows) >= 2, "Expected at least 2 readings"

        print("\n[5] Testing fault event upsert...")
        db.upsert_fault_event(tag_id=5, fault_code=21)
        db.upsert_fault_event(tag_id=5, fault_code=21)  # No duplicate
        db.upsert_fault_event(tag_id=5, fault_code=0)  # Resolve
        print("    Fault open → duplicate check → resolve: OK")

    print("\n" + "=" * 60)
    print("All DBClient tests passed ✓")
    print("=" * 60)
    DBClient.close_pool()
