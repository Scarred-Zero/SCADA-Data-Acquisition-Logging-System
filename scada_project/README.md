# SCADA Data Acquisition & Logging System

A production-grade Python middleware that polls live PLC registers over
EtherNet/IP using Pycomm3, logs time-series data into PostgreSQL in real
time, and generates automated daily operational reports with bottleneck
detection.

---

## Architecture
┌─────────────────────────────────────────────────────────────┐
│                     Docker Network                          │
│                                                             │
│  ┌──────────────────────┐      ┌────────────────────────┐  │
│  │   app (Python)       │      │   db (PostgreSQL 15)   │  │
│  │                      │      │                        │  │
│  │  plc_simulator.py ◄──┼──┐   │  plc_tags              │  │
│  │  plc_client.py       │  │   │  readings              │  │
│  │  db_client.py    ────┼──┼──►│  fault_events          │  │
│  │  poller.py           │  │   │                        │  │
│  │  reporter.py     ────┼──┘   │  001_init.sql (auto)   │  │
│  └──────────────────────┘      └────────────────────────┘  │
│            │                                                │
│            ▼                                                │
│      reports/ volume                                        │
│      (HTML + CSV outputs)                                   │
└─────────────────────────────────────────────────────────────┘
Data flow:
PLC / Simulator → PLCClient → poller.py → DBClient → PostgreSQL
└──► reporter.py → HTML/CSV

---

## Quick Start

**Prerequisites:** Docker Desktop, Git
```bash
# 1 — Clone and enter the project
git clone <your-repo-url>
cd scada_project

# 2 — Configure environment
cp .env.example .env
# Edit .env if connecting to a real PLC (set USE_SIMULATOR=false, PLC_IP=x.x.x.x)

# 3 — Start the full stack
docker compose up --build
```

The poller starts immediately. Data flows into PostgreSQL within 5 seconds.

---

## Environment Variable Reference

| Variable            | Default                  | Description                                      |
|---------------------|--------------------------|--------------------------------------------------|
| `PLC_IP`            | `192.168.1.10`           | IP address of the Allen-Bradley PLC              |
| `USE_SIMULATOR`     | `true`                   | `true` = use software simulator, `false` = real PLC |
| `DB_HOST`           | `db`                     | PostgreSQL hostname (Docker service name)        |
| `DB_PORT`           | `5432`                   | PostgreSQL port                                  |
| `DB_NAME`           | `scada_db`               | Database name                                    |
| `DB_USER`           | `scada_user`             | Database user                                    |
| `DB_PASS`           | —                        | Database password (**required**)                 |
| `POLL_INTERVAL_SEC` | `5`                      | How often (seconds) to read all PLC tags         |
| `WARNING_THRESHOLD` | `85.0`                   | Tag average threshold for bottleneck detection   |
| `RETENTION_DAYS`    | `90`                     | Days of readings to retain (cleanup runs weekly) |

---

## Connecting to a Real PLC

1. Set `USE_SIMULATOR=false` in `.env`
2. Set `PLC_IP` to your CompactLogix / ControlLogix IP address
3. Update `TAG_MAP` in `src/plc_client.py` to match your controller's tag names
4. Ensure EtherNet/IP port 44818 is reachable from the Docker host
5. Restart: `docker compose restart app`

---

## Generating Reports Manually
```bash
# Full HTML report for today
docker compose exec app python src/reporter.py

# HTML report for a specific date
docker compose exec app python src/reporter.py \
  --from 2026-04-06T00:00:00 --to 2026-04-06T23:59:59

# CSV export for a single tag
docker compose exec app python src/reporter.py --csv zone1_temp

# Copy report to host machine
docker compose cp app:/app/reports/report_2026-04-07.html ./reports/
```

Reports auto-generate daily at **06:00 UTC** via the poller's schedule loop.

---

## Database Access
```bash
# Open psql shell
docker compose exec db psql -U scada_user -d scada_db

# Useful queries
SELECT COUNT(*) FROM readings;
SELECT tag_name, COUNT(*) FROM readings r
  JOIN plc_tags t ON t.tag_id = r.tag_id
  GROUP BY tag_name;
SELECT * FROM fault_events ORDER BY triggered_at DESC LIMIT 20;
```

---

## Project Structure
scada_project/
├── src/
│   ├── __init__.py
│   ├── plc_simulator.py      # Software mock of Allen-Bradley LogixDriver
│   ├── plc_client.py         # Pycomm3 wrapper + TAG_MAP + exception handling
│   ├── db_client.py          # PostgreSQL data access layer + connection pool
│   ├── poller.py             # Main acquisition loop + JSON logging + scheduler
│   └── reporter.py           # CSV/HTML report generator + bottleneck detection
├── db/
│   └── 001_init.sql          # Schema (plc_tags, readings, fault_events) + seed
├── docker/
│   └── postgres/
│       └── init/
│           └── 001_init.sql  # Auto-executed by PostgreSQL on first boot
├── reports/
│   └── template.html         # Jinja2 HTML report template
├── tests/
│   └── __init__.py
├── .env                      # Local environment config (never commit)
├── .env.example              # Environment variable template
├── docker-compose.yml        # Production Compose config
├── Dockerfile                # Multi-stage build (builder → runtime, non-root)
└── README.md                 # Architecture, quickstart, env reference

---

## Docker Architecture

┌─────────────────────────────────────────────────────────────────────┐
│                        Docker Compose Stack                         │
│                                                                     │
│  ┌─────────────────────────────────┐   ┌────────────────────────┐  │
│  │     app container               │   │    db container        │  │
│  │     image: scada_project-app    │   │    image: postgres:15  │  │
│  │     user:  scada (non-root)     │   │    alpine              │  │
│  │                                 │   │                        │  │
│  │  ┌─────────────────────────┐    │   │  Tables:               │  │
│  │  │  poller.py (main loop)  │    │   │  • plc_tags            │  │
│  │  │  ┌───────────────────┐  │    │   │  • readings            │  │
│  │  │  │  PLCClient        │  │    │   │  • fault_events        │  │
│  │  │  │  (pycomm3 /       │  │    │   │                        │  │
│  │  │  │   simulator)      │  │    │   │  Auto-init:            │  │
│  │  │  └────────┬──────────┘  │    │   │  001_init.sql          │  │
│  │  │           │ tag values  │    │   │                        │  │
│  │  │  ┌────────▼──────────┐  │────┼──►│  Port: 5432           │  │
│  │  │  │  DBClient         │  │    │   │  Volume: postgres_data │  │
│  │  │  │  (psycopg2 pool)  │  │    │   └────────────────────────┘  │
│  │  │  └───────────────────┘  │    │                               │
│  │  │                         │    │                               │
│  │  │  ┌───────────────────┐  │    │                               │
│  │  │  │  reporter.py      │  │    │                               │
│  │  │  │  (pandas+jinja2)  │  │    │                               │
│  │  │  └────────┬──────────┘  │    │                               │
│  │  └───────────┼─────────────┘    │                               │
│  └──────────────┼──────────────────┘                               │
│                 │                                                   │
│                 ▼                                                   │
│         reports_output (named volume)                               │
│         report_YYYY-MM-DD.html                                      │
│         <tag>_YYYY-MM-DD.csv                                        │
└─────────────────────────────────────────────────────────────────────┘

Schedule:
  Every 5s   → poll PLC → validate → bulk insert → fault check
  Daily 06:00 UTC  → generate HTML report
  Weekly Sunday 02:00 UTC → cleanup readings older than 90 days

---


## Stopping & Data Persistence
```bash
# Stop containers (data preserved in volumes)
docker compose down

# Stop and DELETE all data (full reset)
docker compose down -v
```