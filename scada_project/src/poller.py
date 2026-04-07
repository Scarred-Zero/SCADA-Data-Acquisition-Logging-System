"""
poller.py
=========
Main orchestration loop for the SCADA data acquisition system.

Purpose:
    Ties PLCClient and DBClient together into a continuous polling pipeline.
    Runs as the primary process inside the Docker app container.

Pipeline per cycle:
    1. Connect to PLC (simulator or real hardware)
    2. Read all configured tags
    3. Validate values (null check + range check)
    4. Bulk insert valid readings into PostgreSQL
    5. Detect fault_code != 0 → upsert fault_events
    6. Disconnect from PLC
    7. Sleep until next scheduled interval

Shutdown:
    Catches SIGTERM (Docker stop) and SIGINT (Ctrl+C).
    Flushes any pending writes and closes all connections before exiting.

Usage:
    python src/poller.py
    # or via Docker:
    docker compose exec app python src/poller.py
"""

import logging
import os
import signal
import sys
import time
from datetime import datetime, timezone
from typing import Optional

import schedule
from dotenv import load_dotenv
from pythonjsonlogger import jsonlogger

# Load env vars before importing project modules (they read env at import time)
load_dotenv()

# Add src/ to path so imports work whether run directly or via Docker
sys.path.insert(0, os.path.dirname(__file__))

from db_client import QUALITY_BAD, QUALITY_GOOD, DBClient
from plc_client import TAG_MAP, TAG_RANGES, PLCClient


# Logging — JSON formatter for structured, machine-parseable logs

def build_json_logger(name: str, level: int = logging.INFO) -> logging.Logger:
    """
    Create a logger that emits one JSON object per line to stdout.

    WHY JSON logs:
        Plain text logs require regex to parse. JSON logs can be ingested
        directly by Elasticsearch, Splunk, Datadog, or any log aggregator
        without a parsing pipeline. In industrial environments, logs are
        often forwarded to a SIEM for compliance — JSON makes that trivial.

    Args:
        name:  Logger name (appears as 'name' field in every log line)
        level: Logging level (default INFO)

    Returns:
        Configured logger instance
    """
    logger = logging.getLogger(name)
    logger.setLevel(level)

    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        # Fields included in every log line automatically:
        formatter = jsonlogger.JsonFormatter(
            fmt="%(asctime)s %(name)s %(levelname)s %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%SZ",
        )
        handler.setFormatter(formatter)
        logger.addHandler(handler)

    return logger


logger = build_json_logger("poller")


# Range validation config

def validate_reading(tag_name: str, value: Optional[float | int]) -> tuple[bool, int]:
    """
    Check a tag value against its expected operating range.

    Args:
        tag_name: App-level tag name (key in TAG_RANGES)
        value:    Raw value from PLC read (may be None on comm error)

    Returns:
        Tuple of (is_valid: bool, quality_code: int)
        - (True,  192) → value present and within range  → QUALITY_GOOD
        - (False, 192) → value present but out of range  → still insert,
                         log WARNING, quality stays Good (value is real,
                         just outside normal operating band)
        - (False,   0) → value is None (comm error)      → QUALITY_BAD,
                         do not insert
    """
    if value is None:
        return False, QUALITY_BAD

    if tag_name in TAG_RANGES:
        lo, hi = TAG_RANGES[tag_name]
        if not (lo <= value <= hi):
            logger.warning(
                "Range violation",
                extra={
                    "tag": tag_name,
                    "value": value,
                    "expected_min": lo,
                    "expected_max": hi,
                },
            )
            # Return True — value exists and should be stored.
            # Out-of-range IS the interesting data for anomaly detection.
            return True, QUALITY_GOOD

    return True, QUALITY_GOOD


# Graceful shutdown handler

class ShutdownHandler:
    """
    Intercepts SIGTERM and SIGINT to allow clean shutdown.

    WHY a class rather than a module-level flag:
        The poller loop checks `handler.should_stop` on each iteration.
        A class makes the state explicit and testable — you can set
        handler.should_stop = True in unit tests without sending signals.

    Usage:
        handler = ShutdownHandler()
        while not handler.should_stop:
            run_poll_cycle()
    """

    def __init__(self):
        self.should_stop: bool = False
        signal.signal(signal.SIGTERM, self._handle)
        signal.signal(signal.SIGINT, self._handle)
        logger.info("Shutdown handler registered for SIGTERM and SIGINT")

    def _handle(self, signum: int, frame) -> None:
        sig_name = signal.Signals(signum).name
        logger.info(
            "Shutdown signal received — stopping after current cycle",
            extra={"signal": sig_name},
        )
        self.should_stop = True


# Core poll cycle

def run_poll_cycle(db: DBClient) -> None:
    """
    Execute one complete data acquisition cycle.

    Steps:
        1. Connect to PLC
        2. Read all tags in TAG_MAP
        3. Validate each value
        4. Build batch of valid readings
        5. Bulk insert into readings table
        6. Check fault_code → upsert fault_events if needed
        7. Disconnect

    Args:
        db: An active DBClient instance (connection pool must be initialised)

    This function is intentionally side-effect free beyond DB writes —
    it does not mutate any module-level state, making it safe to call
    from tests with a mock DBClient.
    """
    cycle_start = datetime.now(timezone.utc)
    logger.info("Poll cycle starting", extra={"timestamp": cycle_start.isoformat()})

    # Connect and read
    try:
        with PLCClient() as plc:
            raw_values = plc.read_tags()
    except Exception as exc:
        logger.error(
            "PLCClient raised unexpected exception — skipping cycle",
            extra={"error": str(exc)},
        )
        return

    logger.info(
        "Tags read from PLC",
        extra={"tag_count": len(raw_values), "values": raw_values},
    )

    # Validate, insert, fault-check — all inside DB context
    # WHY wrap in 'with db:': DBClient.__enter__ checks out a connection from
    # the pool and assigns it to self._conn. Without this, _conn doesn't exist
    # and every method call raises AttributeError.
    with db:

        # Validate and build insert batch─
        batch: list[dict] = []
        null_tags: list[str] = []
        now_utc = datetime.now(timezone.utc)

        for tag_name, value in raw_values.items():
            is_valid, quality = validate_reading(tag_name, value)

            if not is_valid:
                null_tags.append(tag_name)
                logger.error(
                    "Null value from PLC — skipping tag",
                    extra={"tag": tag_name, "quality": quality},
                )
                continue

            tag_id = db.get_tag_id(tag_name)
            if tag_id is None:
                logger.error(
                    "Tag not found in plc_tags — check seed data",
                    extra={"tag": tag_name},
                )
                continue

            batch.append(
                {
                    "tag_id": tag_id,
                    "value": value,
                    "quality": quality,
                    "timestamp": now_utc,
                }
            )

        # Bulk insert
        if batch:
            success = db.bulk_insert_readings(batch)
            if success:
                logger.info(
                    "Readings inserted",
                    extra={"inserted": len(batch), "skipped_null": len(null_tags)},
                )
            else:
                logger.error("bulk_insert_readings failed — data lost for this cycle")
        else:
            logger.warning("No valid readings to insert this cycle")

        # Fault detection
        fault_value = raw_values.get("fault_code")

        if fault_value is not None:
            fault_code = int(fault_value)
            fault_tag_id = db.get_tag_id("fault_code")

            if fault_tag_id is not None:
                db.upsert_fault_event(fault_tag_id, fault_code)

                if fault_code != 0:
                    logger.warning(
                        "Active fault detected",
                        extra={"fault_code": fault_code, "tag_id": fault_tag_id},
                    )

    # Cycle summary (outside 'with db' — connection returned to pool)
    elapsed_ms = (datetime.now(timezone.utc) - cycle_start).total_seconds() * 1000
    logger.info(
        "Poll cycle complete",
        extra={"duration_ms": round(elapsed_ms, 2), "batch_size": len(batch)},
    )

# Scheduled cleanup task
def _run_cleanup(db: DBClient) -> None:
    """Scheduled weekly cleanup — deletes readings older than RETENTION_DAYS."""
    with db:
        deleted = db.cleanup()
    logger.info("Weekly cleanup complete", extra={"rows_deleted": deleted})


# Main entry point

def main() -> None:
    """
    Start the SCADA polling loop.

    Reads POLL_INTERVAL_SEC from environment, schedules run_poll_cycle(),
    and runs until SIGTERM/SIGINT is received.

    The DBClient is initialised once here and passed into each cycle —
    this keeps the connection pool alive across cycles rather than
    creating/destroying it every 5 seconds.
    """
    poll_interval = int(os.getenv("POLL_INTERVAL_SEC", "5"))
    logger.info(
        "SCADA Poller starting",
        extra={
            "poll_interval_sec": poll_interval,
            "use_simulator": os.getenv("USE_SIMULATOR", "true"),
            "db_host": os.getenv("DB_HOST"),
            "db_name": os.getenv("DB_NAME"),
        },
    )

    # Initialise shutdown handler before anything else
    shutdown = ShutdownHandler()

    # Initialise DB connection pool (shared for entire process lifetime)
    try:
        db = DBClient()
        logger.info("DBClient initialised successfully")
    except Exception as exc:
        logger.error(
            "Failed to initialise DBClient — cannot start poller",
            extra={"error": str(exc)},
        )
        sys.exit(1)

    # Schedule the poll cycle
    # Run once immediately so we don't wait a full interval on startup
    run_poll_cycle(db)

    # Then schedule at the configured interval
    schedule.every(poll_interval).seconds.do(run_poll_cycle, db)

    # Import here to avoid circular imports at module level
    from reporter import run_daily_report

    # Schedule daily report generation (06:00 UTC)
    schedule.every().day.at("06:00").do(run_daily_report)
    logger.info("Daily HTML report scheduled for 06:00 UTC")

    # Weekly data retention cleanup (Sundays at 02:00 UTC)
    schedule.every().sunday.at("02:00").do(_run_cleanup, db)
    logger.info("Weekly cleanup scheduled for Sunday 02:00 UTC")

    logger.info(
        "Polling loop active",
        extra={"interval_sec": poll_interval},
    )

    # Main loop─
    while not shutdown.should_stop:
        schedule.run_pending()
        time.sleep(1)  # 1s sleep keeps CPU near-zero between polls

    # Graceful shutdown
    logger.info("Poller shutting down — flushing connections")
    DBClient.close_pool()
    logger.info("Shutdown complete")
    sys.exit(0)


if __name__ == "__main__":
    main()
