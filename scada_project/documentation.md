# Project Documentation

## Overview
This project is a SCADA Data Acquisition & Logging System designed for industrial automation. It polls live PLC registers over EtherNet/IP, logs time-series data into PostgreSQL, and generates automated daily operational reports with bottleneck detection. The system is containerized using Docker for easy deployment and scalability.

## Features
- Polls Allen-Bradley PLCs or uses a software simulator
- Stores readings and events in PostgreSQL
- Automated daily HTML/CSV reports with bottleneck detection
- Configurable via environment variables
- Runs in Docker Compose stack for production use

## Project Structure
```
scada_project/
├── src/
│   ├── __init__.py
│   ├── plc_simulator.py      # PLC simulation logic
│   ├── plc_client.py         # PLC communication and tag mapping
│   ├── db_client.py          # PostgreSQL data access
│   ├── poller.py             # Main polling and scheduling loop
│   └── reporter.py           # Report generation
├── db/
│   └── 001_init.sql          # Database schema and seed data
├── docker/
│   └── postgres/
│       └── init/
│           └── 001_init.sql  # DB auto-init script
├── reports/
│   ├── template.html         # Jinja2 HTML template
│   └── report_YYYY-MM-DD.html # Generated reports
├── tests/
│   └── __init__.py           # Test initialization
├── .env                      # Local environment config
├── .env.example              # Env variable template
├── docker-compose.yml        # Docker Compose config
├── Dockerfile                # Multi-stage Docker build
└── README.md                 # Main project documentation
```

## Key Components
- **src/plc_simulator.py**: Simulates PLC for development/testing
- **src/plc_client.py**: Handles PLC communication and tag mapping
- **src/db_client.py**: Manages PostgreSQL connections and queries
- **src/poller.py**: Main loop for polling PLC and scheduling tasks
- **src/reporter.py**: Generates HTML/CSV reports from database
- **db/001_init.sql**: Sets up database schema and seed data
- **docker-compose.yml**: Orchestrates app and database containers
- **Dockerfile**: Builds the Python app container

## Usage
1. Clone the repository and enter the project directory
2. Copy `.env.example` to `.env` and configure as needed
3. Start the stack: `docker compose up --build`
4. Access reports in the `reports/` directory

## Environment Variables
See `.env.example` for all configurable options, including PLC IP, database credentials, polling interval, and retention policy.

## Database
- PostgreSQL 15
- Tables: `plc_tags`, `readings`, `fault_events`
- Schema auto-initialized from `db/001_init.sql`

## Reports
- Generated daily at 06:00 UTC
- HTML and CSV formats
- Stored in `reports/` directory

## Testing
- Place test scripts in `tests/`
- Use Docker or local Python environment for running tests

## Maintenance
- Data retention and cleanup handled automatically (default: 90 days)
- To reset all data: `docker compose down -v`

## License
MIT License

Copyright (c) 2026 Xero

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
