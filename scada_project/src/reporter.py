"""
reporter.py
===========
Automated reporting engine for the SCADA data acquisition system.

Purpose:
    Queries PostgreSQL using pandas, aggregates sensor readings, detects
    operational bottlenecks, and generates two output formats:
        (a) CSV  — raw readings for a specified tag and time window
        (b) HTML — daily summary report with statistics, bottleneck alerts,
                   and fault event history

Bottleneck detection:
    A tag is flagged as a bottleneck if its rolling average exceeds
    WARNING_THRESHOLD (env var) for more than BOTTLENECK_CONSECUTIVE_LIMIT
    consecutive readings. This surfaces sustained anomalies rather than
    momentary spikes.

Scheduling:
    Designed to be called from poller.py's schedule loop — no separate
    process needed. Can also be run standalone for manual report generation.

Usage:
    # Manual — generate report for today
    docker compose exec app python src/reporter.py

    # Manual — generate CSV for a specific tag and window
    docker compose exec app python src/reporter.py --csv zone1_temp \
        --from 2026-04-06T00:00:00 --to 2026-04-06T23:59:59
"""

import argparse
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import pandas as pd
from dotenv import load_dotenv
from jinja2 import Environment, FileSystemLoader

load_dotenv()

# Add src/ to path so imports resolve correctly─
sys.path.insert(0, os.path.dirname(__file__))

logger = logging.getLogger("reporter")

# Config
# Number of consecutive readings above threshold to flag as bottleneck
BOTTLENECK_CONSECUTIVE_LIMIT: int = 10

# Warning threshold — read from env, default 85.0
WARNING_THRESHOLD: float = float(os.getenv("WARNING_THRESHOLD", "85.0"))

# Paths
REPORTS_DIR = Path(__file__).parent.parent / "reports"
TEMPLATE_DIR = REPORTS_DIR
TEMPLATE_FILE = "template.html"


# Database connection helper

def _get_connection_string() -> str:
    """
    Build a SQLAlchemy-compatible PostgreSQL connection string from env vars.

    pandas.read_sql requires a SQLAlchemy engine or a connection string.
    We use psycopg2 as the driver (already installed).
    """
    host = os.getenv("DB_HOST", "localhost")
    port = os.getenv("DB_PORT", "5432")
    dbname = os.getenv("DB_NAME", "scada_db")
    user = os.getenv("DB_USER", "scada_user")
    passwd = os.getenv("DB_PASS", "changeme_in_production")
    return f"postgresql+psycopg2://{user}:{passwd}@{host}:{port}/{dbname}"


# Data queries

def fetch_readings_df(
    from_dt: datetime,
    to_dt: datetime,
    tag_name: Optional[str] = None,
) -> pd.DataFrame:
    """
    Fetch readings from PostgreSQL into a pandas DataFrame.

    Args:
        from_dt:  Window start (inclusive), timezone-aware UTC datetime
        to_dt:    Window end (inclusive), timezone-aware UTC datetime
        tag_name: If provided, filter to this tag only. None = all tags.

    Returns:
        DataFrame with columns:
            reading_id, tag_name, unit, description, value, quality, timestamp

    WHY pandas read_sql over raw psycopg2 fetchall:
        pandas handles type inference (NUMERIC → float, TIMESTAMPTZ → datetime),
        provides vectorised aggregation, and makes bottleneck detection a
        one-liner with rolling(). Raw psycopg2 would require manual type casting
        and loop-based aggregation.
    """
    from sqlalchemy import create_engine  # imported here to keep startup fast

    engine = create_engine(_get_connection_string())

    base_sql = """
        SELECT
            r.reading_id,
            t.tag_name,
            t.unit,
            t.description,
            r.value::float    AS value,
            r.quality,
            r.timestamp
        FROM readings r
        JOIN plc_tags t ON t.tag_id = r.tag_id
        WHERE r.timestamp >= %(from_dt)s
          AND r.timestamp <= %(to_dt)s
          {tag_filter}
        ORDER BY t.tag_name, r.timestamp ASC
    """

    tag_filter = "AND t.tag_name = %(tag_name)s" if tag_name else ""
    sql = base_sql.format(tag_filter=tag_filter)

    params: dict = {"from_dt": from_dt, "to_dt": to_dt}
    if tag_name:
        params["tag_name"] = tag_name

    try:
        df = pd.read_sql(sql, engine, params=params)
        logger.info(
            "Fetched %d readings from DB (window: %s → %s)",
            len(df),
            from_dt.isoformat(),
            to_dt.isoformat(),
        )
        return df
    except Exception as exc:
        logger.error("fetch_readings_df failed: %s", exc)
        return pd.DataFrame()
    finally:
        engine.dispose()


def fetch_fault_events_df(from_dt: datetime, to_dt: datetime) -> pd.DataFrame:
    """
    Fetch fault events that were active within the reporting window.

    Args:
        from_dt: Window start
        to_dt:   Window end

    Returns:
        DataFrame with columns:
            tag_name, fault_code, triggered_at, resolved_at, duration
    """
    from sqlalchemy import create_engine

    engine = create_engine(_get_connection_string())

    sql = """
        SELECT
            t.tag_name,
            f.fault_code,
            f.triggered_at,
            f.resolved_at
        FROM fault_events f
        JOIN plc_tags t ON t.tag_id = f.tag_id
        WHERE f.triggered_at >= %(from_dt)s
          AND f.triggered_at <= %(to_dt)s
        ORDER BY f.triggered_at DESC
    """

    try:
        df = pd.read_sql(sql, engine, params={"from_dt": from_dt, "to_dt": to_dt})
        return df
    except Exception as exc:
        logger.error("fetch_fault_events_df failed: %s", exc)
        return pd.DataFrame()
    finally:
        engine.dispose()


# Aggregation


def compute_tag_stats(df: pd.DataFrame) -> list[dict]:
    """
    Compute daily min/avg/max and trend indicator per tag.

    Trend is determined by comparing the mean of the first 20% of readings
    to the mean of the last 20% — if the latter is >1% higher, trend is 'up';
    if >1% lower, 'down'; otherwise 'flat'.

    Args:
        df: Full readings DataFrame from fetch_readings_df()

    Returns:
        List of dicts, one per tag, sorted by tag_name:
            tag_name, unit, min_val, avg_val, max_val,
            reading_count, trend, is_bottleneck
    """
    if df.empty:
        logger.warning("compute_tag_stats called with empty DataFrame")
        return []

    stats = []

    for tag_name, group in df.groupby("tag_name"):
        values = group["value"]
        unit = group["unit"].iloc[0]
        count = len(values)

        min_val = float(values.min())
        avg_val = float(values.mean())
        max_val = float(values.max())

        # Trend: compare first 20% vs last 20% of readings─
        split = max(1, count // 5)
        first_mean = float(values.iloc[:split].mean())
        last_mean = float(values.iloc[-split:].mean())

        if first_mean != 0:
            pct_change = (last_mean - first_mean) / abs(first_mean)
        else:
            pct_change = 0.0

        if pct_change > 0.01:
            trend = "up"
        elif pct_change < -0.01:
            trend = "down"
        else:
            trend = "flat"

        # Bottleneck: check consecutive readings above WARNING_THRESHOLD
        is_bottleneck = _detect_bottleneck(values)

        stats.append(
            {
                "tag_name": tag_name,
                "unit": unit or "",
                "min_val": min_val,
                "avg_val": avg_val,
                "max_val": max_val,
                "reading_count": count,
                "trend": trend,
                "is_bottleneck": is_bottleneck,
            }
        )

    return sorted(stats, key=lambda x: x["tag_name"])


def _detect_bottleneck(values: pd.Series) -> bool:
    """
    Return True if the series has BOTTLENECK_CONSECUTIVE_LIMIT or more
    consecutive values above WARNING_THRESHOLD.

    Uses a vectorised approach: create a boolean mask, then use groupby
    on consecutive runs to find the longest streak above threshold.

    Args:
        values: pandas Series of float readings

    Returns:
        True if a sustained bottleneck is detected
    """
    if len(values) < BOTTLENECK_CONSECUTIVE_LIMIT:
        return False

    above = values > WARNING_THRESHOLD

    # Count consecutive True runs using groupby on run-length encoding
    # (group key changes every time 'above' flips True/False)
    run_lengths = above.groupby((above != above.shift()).cumsum()).transform("count")

    # A bottleneck exists if any consecutive run of True >= limit
    max_consecutive = int((run_lengths[above]).max()) if above.any() else 0
    return max_consecutive >= BOTTLENECK_CONSECUTIVE_LIMIT


def find_bottlenecks(df: pd.DataFrame, tag_stats: list[dict]) -> list[dict]:
    """
    Build the detailed bottleneck list for the report.

    Args:
        df:        Full readings DataFrame
        tag_stats: Pre-computed stats from compute_tag_stats()

    Returns:
        List of dicts for tags flagged as bottlenecks, with extra detail
        for the bottleneck section of the HTML report.
    """
    bottlenecks = []

    for stat in tag_stats:
        if not stat["is_bottleneck"]:
            continue

        tag_df = df[df["tag_name"] == stat["tag_name"]]
        above = tag_df["value"] > WARNING_THRESHOLD
        run_lengths = above.groupby((above != above.shift()).cumsum()).transform(
            "count"
        )
        max_consec = int((run_lengths[above]).max()) if above.any() else 0

        bottlenecks.append(
            {
                "tag_name": stat["tag_name"],
                "unit": stat["unit"],
                "avg_val": stat["avg_val"],
                "max_val": stat["max_val"],
                "threshold": WARNING_THRESHOLD,
                "consecutive_count": max_consec,
            }
        )

    return bottlenecks


# CSV export

def export_csv(
    tag_name: str,
    from_dt: datetime,
    to_dt: datetime,
    output_path: Optional[Path] = None,
) -> Path:
    """
    Export all readings for a tag within a time window to CSV.

    Args:
        tag_name:    App-level tag name e.g. "zone1_temp"
        from_dt:     Window start (UTC, timezone-aware)
        to_dt:       Window end (UTC, timezone-aware)
        output_path: Override output file path. Defaults to
                     reports/<tag_name>_<date>.csv

    Returns:
        Path to the created CSV file.

    Raises:
        ValueError: If no data found for the given tag/window.
    """
    df = fetch_readings_df(from_dt, to_dt, tag_name=tag_name)

    if df.empty:
        raise ValueError(
            f"No readings found for tag '{tag_name}' "
            f"between {from_dt.isoformat()} and {to_dt.isoformat()}"
        )

    REPORTS_DIR.mkdir(parents=True, exist_ok=True)

    if output_path is None:
        date_str = from_dt.strftime("%Y-%m-%d")
        output_path = REPORTS_DIR / f"{tag_name}_{date_str}.csv"

    df.to_csv(output_path, index=False)
    logger.info("CSV exported: %s (%d rows)", output_path, len(df))
    return output_path


# HTML report


def generate_html_report(
    from_dt: Optional[datetime] = None,
    to_dt: Optional[datetime] = None,
    output_path: Optional[Path] = None,
) -> Path:
    """
    Generate the full HTML daily summary report.

    Args:
        from_dt:     Window start. Defaults to start of today (UTC).
        to_dt:       Window end. Defaults to now (UTC).
        output_path: Override output path. Defaults to
                     reports/report_<date>.html

    Returns:
        Path to the generated HTML file.
    """
    now_utc = datetime.now(timezone.utc)

    if from_dt is None:
        from_dt = now_utc.replace(hour=0, minute=0, second=0, microsecond=0)
    if to_dt is None:
        to_dt = now_utc

    logger.info(
        "Generating HTML report for window %s → %s",
        from_dt.isoformat(),
        to_dt.isoformat(),
    )

    # Fetch data─
    readings_df = fetch_readings_df(from_dt, to_dt)
    fault_events_df = fetch_fault_events_df(from_dt, to_dt)

    # Compute aggregations─
    tag_stats = compute_tag_stats(readings_df)
    bottlenecks = find_bottlenecks(readings_df, tag_stats)

    # Format fault events for template
    fault_rows = []
    for _, row in fault_events_df.iterrows():
        triggered = row["triggered_at"]
        resolved = row["resolved_at"]

        # Compute duration string
        if pd.notna(resolved):
            delta = resolved - triggered
            total_seconds = int(delta.total_seconds())
            duration = f"{total_seconds // 60}m {total_seconds % 60}s"
            resolved_str = resolved.strftime("%H:%M:%S")
        else:
            duration = "Ongoing"
            resolved_str = None

        fault_rows.append(
            {
                "tag_name": row["tag_name"],
                "fault_code": row["fault_code"],
                "triggered_at": triggered.strftime("%H:%M:%S"),
                "resolved_at": resolved_str,
                "duration": duration,
            }
        )

    # Build template context─
    context = {
        "report_date": from_dt.strftime("%Y-%m-%d"),
        "generated_at": now_utc.strftime("%Y-%m-%d %H:%M:%S UTC"),
        "total_readings": len(readings_df),
        "tag_count": readings_df["tag_name"].nunique() if not readings_df.empty else 0,
        "total_faults": len(fault_events_df),
        "bottleneck_count": len(bottlenecks),
        "tag_stats": tag_stats,
        "bottlenecks": bottlenecks,
        "fault_events": fault_rows,
    }

    # Render Jinja2 template
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    env = Environment(loader=FileSystemLoader(str(TEMPLATE_DIR)))
    template = env.get_template(TEMPLATE_FILE)
    html = template.render(**context)

    if output_path is None:
        date_str = from_dt.strftime("%Y-%m-%d")
        output_path = REPORTS_DIR / f"report_{date_str}.html"

    output_path.write_text(html, encoding="utf-8")
    logger.info("HTML report written: %s", output_path)
    return output_path


# Schedule hook — called by poller.py daily at 06:00 UTC


def run_daily_report() -> None:
    """
    Entry point called by the poller's schedule loop.

    Generates yesterday's full-day report so it captures a complete
    24-hour window regardless of what time the poller started.
    """
    now_utc = datetime.now(timezone.utc)
    yesterday = now_utc - timedelta(days=1)

    from_dt = yesterday.replace(hour=0, minute=0, second=0, microsecond=0)
    to_dt = yesterday.replace(hour=23, minute=59, second=59, microsecond=999999)

    try:
        path = generate_html_report(from_dt=from_dt, to_dt=to_dt)
        logger.info("Daily report complete: %s", path)
    except Exception as exc:
        logger.error("Daily report generation failed: %s", exc)


# Standalone entry point

if __name__ == "__main__":
    logging.basicConfig(
        stream=sys.stdout,
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    parser = argparse.ArgumentParser(description="SCADA Report Generator")
    parser.add_argument(
        "--csv",
        metavar="TAG_NAME",
        help="Export CSV for this tag name (e.g. zone1_temp)",
    )
    parser.add_argument(
        "--from",
        dest="from_dt",
        metavar="DATETIME",
        help="Window start in ISO format e.g. 2026-04-06T00:00:00",
    )
    parser.add_argument(
        "--to",
        dest="to_dt",
        metavar="DATETIME",
        help="Window end in ISO format e.g. 2026-04-06T23:59:59",
    )
    args = parser.parse_args()

    # Parse time window (default to today UTC)
    now_utc = datetime.now(timezone.utc)
    from_dt = (
        datetime.fromisoformat(args.from_dt).replace(tzinfo=timezone.utc)
        if args.from_dt
        else now_utc.replace(hour=0, minute=0, second=0, microsecond=0)
    )
    to_dt = (
        datetime.fromisoformat(args.to_dt).replace(tzinfo=timezone.utc)
        if args.to_dt
        else now_utc
    )

    if args.csv:
        # CSV export mode
        try:
            out = export_csv(args.csv, from_dt, to_dt)
            print(f"\nCSV exported → {out}")
        except ValueError as e:
            print(f"Error: {e}")
            sys.exit(1)
    else:
        # HTML report mode (default)
        out = generate_html_report(from_dt=from_dt, to_dt=to_dt)
        print(f"\nHTML report → {out}")
        print("Open the file in a browser to view the report.")
