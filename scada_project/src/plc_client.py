"""
plc_client.py
=============
Pycomm3 PLC communication wrapper for Allen-Bradley CompactLogix / ControlLogix.

Purpose:
    Provides a clean, exception-safe interface for connecting to a PLC and
    reading tag values. Abstracts away Pycomm3 internals so the rest of the
    application works with plain Python dicts.

    When USE_SIMULATOR=true in the environment, substitutes SimulatedLogixDriver
    for Pycomm3's real LogixDriver — zero changes required in calling code.

Usage example:
    from plc_client import PLCClient

    with PLCClient() as plc:
        data = plc.read_tags()
        print(data)
    # {"zone1_temp": 72.4, "line1_pressure": 4.5, ...}
"""

import json
import logging
import os
import sys
import time
from typing import Optional

from dotenv import load_dotenv


load_dotenv()

# Logging setup
# Using stderr so log output doesn't mix with any stdout data in pipelines
logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
logger = logging.getLogger("plc_client")


# TAG MAP 
# Maps human-readable application names → PLC tag addresses on the controller.
#
# WHY this separation exists:
#   PLC tag names are set by the controls engineer and may change between
#   firmware revisions or machine variants. By keeping the map here, you update
#   one dict rather than hunting through business logic.
#
# Format: "app_name": "PLC_Tag_Address"
# [SIMULATOR — replace right-hand values with real PLC tag addresses]
TAG_MAP: dict[str, str] = {
    "zone1_temp": "Zone1_TempSensor",  # °C   REAL
    "line1_pressure": "Line1_Pressure",  # bar  REAL
    "motor1_rpm": "Motor1_RPM",  # RPM  DINT
    "conveyor1_speed": "Conveyor1_Speed",  # m/s  REAL
    "fault_code": "System_FaultCode",  # int  DINT  0 = no fault
}

# Value range validation config 
# Used by the poller for WARNING-level logging.
# Format: "app_name": (min_expected, max_expected)
# [SIMULATOR — tune these to match real process limits]
TAG_RANGES: dict[str, tuple[float, float]] = {
    "zone1_temp": (0.0, 100.0),
    "line1_pressure": (0.0, 10.0),
    "motor1_rpm": (0, 2000),
    "conveyor1_speed": (0.0, 5.0),
    "fault_code": (0, 99),
}


def _build_driver(plc_ip: str):
    """
    Factory function: returns either the real LogixDriver or the simulator.

    Reads USE_SIMULATOR from the environment at call time so tests can
    override it without reloading the module.

    Args:
        plc_ip: IP address / EtherNet/IP path for the PLC

    Returns:
        An instance of LogixDriver or SimulatedLogixDriver — both share
        the same interface (open, close, read).
    """
    use_sim = os.getenv("USE_SIMULATOR", "true").strip().lower() == "true"

    if use_sim:
        # [SIMULATOR — this branch is removed when deploying to real hardware]
        from plc_simulator import SimulatedLogixDriver

        logger.info(
            "USE_SIMULATOR=true — using SimulatedLogixDriver (no real PLC needed)"
        )
        return SimulatedLogixDriver(plc_ip)
    else:
        # Real hardware path — requires a live PLC on the network
        from pycomm3 import LogixDriver  # type: ignore

        logger.info("USE_SIMULATOR=false — connecting to real PLC at %s", plc_ip)
        return LogixDriver(plc_ip)


class PLCClient:
    """
    High-level PLC communication client for Allen-Bradley EtherNet/IP devices.

    Wraps Pycomm3's LogixDriver (or the simulator) with:
        - Automatic connection management via context manager
        - Structured exception handling — comm errors are logged, never raised
        - Tag-map abstraction — callers use app names, not PLC addresses
        - Partial-read resilience — one bad tag doesn't lose the whole poll

    Attributes:
        plc_ip:   PLC IP address read from PLC_IP env var
        _driver:  Underlying LogixDriver or SimulatedLogixDriver instance
        _connected: Whether the driver is currently open

    Usage:
        # Recommended — context manager handles connect/disconnect automatically
        with PLCClient() as client:
            values = client.read_tags()

        # Manual lifecycle (use when connection must persist across many reads)
        client = PLCClient()
        client.connect()
        values = client.read_tags(["zone1_temp", "fault_code"])
        client.disconnect()
    """

    def __init__(self, plc_ip: Optional[str] = None):
        """
        Args:
            plc_ip: Override PLC IP. If None, reads PLC_IP from environment.
        """
        # [SIMULATOR — set PLC_IP in .env to your real PLC IP when going live]
        self.plc_ip: str = plc_ip or os.getenv("PLC_IP", "192.168.1.10")
        self._driver = _build_driver(self.plc_ip)
        self._connected: bool = False

    # Context manager support (connects on enter, disconnects on exit)

    def __enter__(self) -> "PLCClient":
        self.connect()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
        self.disconnect()
        return False  # Never suppress exceptions — let callers handle them

    # Connection lifecycle 

    def connect(self) -> bool:
        """
        Open the EtherNet/IP session to the PLC.

        Returns:
            True if connection succeeded, False otherwise.
            Failures are logged to stderr — this method never raises.
        """
        if self._connected:
            logger.debug("connect() called but already connected — skipping")
            return True

        try:
            result = self._driver.open()
            if result is False:
                # Pycomm3 returns False (not an exception) on auth failure
                logger.error(
                    "PLC connection refused at %s — check IP and PLC run mode",
                    self.plc_ip,
                )
                return False

            self._connected = True
            logger.info("Connected to PLC at %s", self.plc_ip)
            return True

        except Exception as exc:
            # Catches: network timeout, wrong IP, firewall block, etc.
            logger.error("Failed to connect to PLC at %s: %s", self.plc_ip, exc)
            self._connected = False
            return False

    def disconnect(self) -> None:
        """
        Close the EtherNet/IP session cleanly.

        Safe to call even if not connected — will log a debug message and return.
        """
        if not self._connected:
            logger.debug("disconnect() called but not connected — skipping")
            return

        try:
            self._driver.close()
            logger.info("Disconnected from PLC at %s", self.plc_ip)
        except Exception as exc:
            # Close errors are non-fatal — log and continue
            logger.warning("Error during PLC disconnect: %s", exc)
        finally:
            # Always mark as disconnected regardless of close() outcome
            self._connected = False

    # Tag reading 

    def read_tags(
        self, tag_names: Optional[list[str]] = None
    ) -> dict[str, float | int | None]:
        """
        Read one or more tags from the PLC and return as a plain dict.

        Args:
            tag_names: List of app-level tag names to read (keys from TAG_MAP).
                       If None, reads ALL tags in TAG_MAP.

        Returns:
            Dict mapping app_name → value (float/int) or None if read failed.
            Example: {"zone1_temp": 72.4, "fault_code": 0, "line1_pressure": None}
            A None value means that specific tag failed — others may still be valid.

        Raises:
            RuntimeError: If called when not connected (programming error).
        """
        if not self._connected:
            raise RuntimeError(
                "read_tags() called without an active connection. "
                "Use 'with PLCClient() as plc:' or call connect() first."
            )

        # Resolve which tags to read
        names_to_read = tag_names if tag_names is not None else list(TAG_MAP.keys())

        # Translate app names → PLC addresses, skipping unknown names
        plc_addresses: list[str] = []
        valid_names: list[str] = []

        for name in names_to_read:
            if name not in TAG_MAP:
                logger.warning(
                    "Tag '%s' not found in TAG_MAP — skipping. " "Available tags: %s",
                    name,
                    list(TAG_MAP.keys()),
                )
                continue
            plc_addresses.append(TAG_MAP[name])
            valid_names.append(name)

        if not plc_addresses:
            logger.error("No valid tags to read — returning empty dict")
            return {}

        # Perform the actual read 
        try:
            raw_results = self._driver.read(*plc_addresses)

            # Pycomm3 returns a single Tag object for one tag, list for multiple.
            # Normalise to always be a list for uniform processing.
            if not isinstance(raw_results, list):
                raw_results = [raw_results]

        except Exception as exc:
            # Total comm failure — all tags return None
            logger.error(
                "Communication failure during tag read from %s: %s", self.plc_ip, exc
            )
            return {name: None for name in valid_names}

        # Map results back to app names and handle per-tag errors
        output: dict[str, float | int | None] = {}

        for app_name, tag_result in zip(valid_names, raw_results):
            if tag_result.error is not None:
                # Per-tag error (bad tag name, type mismatch, etc.)
                logger.warning(
                    "Tag read error for '%s' (PLC address: '%s'): %s",
                    app_name,
                    TAG_MAP[app_name],
                    tag_result.error,
                )
                output[app_name] = None
            else:
                output[app_name] = tag_result.value

        return output


# Standalone test
if __name__ == "__main__":
    """
    Run directly to verify PLCClient polls all tags cleanly.

    Usage:
        python src/plc_client.py

    Expected output: JSON dict of all tag values printed every POLL_INTERVAL_SEC
    """
    poll_interval = int(os.getenv("POLL_INTERVAL_SEC", "5"))
    cycles = 6  # Run for ~30 seconds then exit cleanly

    print(
        f"PLCClient standalone test — {cycles} poll cycles "
        f"at {poll_interval}s intervals\n"
    )

    for i in range(cycles):
        # Using context manager: connect → read → disconnect per cycle
        # (The poller keeps connection open across cycles for efficiency)
        with PLCClient() as plc:
            values = plc.read_tags()

        print(f"Cycle {i + 1}/{cycles}: {json.dumps(values, indent=2)}")

        if i < cycles - 1:
            time.sleep(poll_interval)

    print("\nAll cycles complete — PLCClient working correctly.")
