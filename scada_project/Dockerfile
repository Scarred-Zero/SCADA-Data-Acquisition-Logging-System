# Dockerfile — SCADA Data Acquisition System
# Multi-stage build: builder installs deps, runtime is minimal + non-root

# Stage 1: Builder
# Full Python image with build tools — used ONLY to install dependencies.
# This stage is discarded after build; its artifacts are copied to runtime.
FROM python:3.10-slim AS builder

WORKDIR /build

# Install build dependencies needed by some Python packages (psycopg2, etc.)
RUN apt-get update && apt-get install -y --no-install-recommends \
        gcc \
        libpq-dev \
    && rm -rf /var/lib/apt/lists/*

# Copy and install Python dependencies into an isolated prefix
# --prefix allows copying the exact install tree to runtime stage
COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt


# Stage 2: Runtime
# Minimal image — no compiler, no build tools, no dev packages.
FROM python:3.10-slim AS runtime

# Security: run as non-root user
# WHY non-root: if the container is compromised, the attacker cannot write
# to system directories or escalate privileges on the host.
RUN groupadd --gid 1001 scada && \
    useradd --uid 1001 --gid scada --shell /bin/bash --create-home scada

WORKDIR /app

# Install only the runtime system libraries (no compiler)
RUN apt-get update && apt-get install -y --no-install-recommends \
        libpq5 \
    && rm -rf /var/lib/apt/lists/*

# Copy installed Python packages from builder stage
COPY --from=builder /install /usr/local

# Copy application source
COPY --chown=scada:scada src/ ./src/
COPY --chown=scada:scada reports/ ./reports/
COPY --chown=scada:scada db/ ./db/

# Switch to non-root user — all subsequent commands run as 'scada'
USER scada

# Health check
# Docker marks container unhealthy if the poller process isn't running.
# Uses /proc to check for the python process — no extra tools needed.
HEALTHCHECK --interval=30s --timeout=10s --retries=3 \
    CMD pgrep -f "python src/poller.py" || exit 1

# Entry point─
CMD ["python", "src/poller.py"]