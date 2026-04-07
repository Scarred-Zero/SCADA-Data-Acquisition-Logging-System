"""
plc_simulator.py
================
A software mock of Pycomm3's LogixDriver interface.

Purpose:
    Allows the entire SCADA pipeline to be built and tested without a physical
    Allen-Bradley PLC. The simulator returns randomised but realistic sensor
    values with the same return structure as a real LogixDriver.read() call.

Design philosophy:
    - Drop-in replacement: same method signatures as LogixDriver
    - Realistic data: values drift using a random walk so trends are visible
      in reports rather than pure white noise
    - Fault injection: fault_code occasionally goes non-zero to test fault
      event logging in Milestone 4

Usage example:
    from plc_simulator import SimulatedLogixDriver
    with SimulatedLogixDriver("192.168.1.10") as plc:
        results = plc.read("Zone1_TempSensor", "Line1_Pressure")
        for tag in results:
            print(tag.tag_name, tag.value, tag.error)
"""

import random
import time
from dataclasses import dataclass
from typing import Optional


# Return type that mirrors pycomm3's Tag namedtuple 
@dataclass
class SimTag:
    """
    Mirrors the structure of a pycomm3 Tag result object.

    Attributes:
        tag_name: The PLC tag address that was read (e.g. "Zone1_TempSensor")
        value:    The data value returned; None if an error occurred
        type:     EtherNet/IP data type string (e.g. "REAL", "DINT")
        error:    None on success; error string on failure
    """
    tag_name: str
    value: Optional[float | int]
    type: str
    error: Optional[str]


class SimulatedLogixDriver:
    """
    Simulates an Allen-Bradley CompactLogix / ControlLogix PLC over EtherNet/IP.

    Implements the subset of pycomm3.LogixDriver used by PLCClient:
        __init__, __enter__, __exit__, open, close, read

    The simulated tag registry mirrors the TAG_MAP defined in Milestone 2.
    Values perform a bounded random walk on each read to produce realistic
    time-series data rather than independent random samples.

    Attributes:
        path:        Simulated PLC IP / path string (stored but not used)
        _connected:  Internal connection state flag
        _state:      Dict holding current simulated values for each tag

    Usage:
        with SimulatedLogixDriver("192.168.1.10") as plc:
            tags = plc.read("Zone1_TempSensor", "Line1_Pressure")
    """

    # Realistic operating ranges for each simulated PLC tag 
    # Format: tag_address -> (min_value, max_value, data_type, initial_value)
    # [SIMULATOR — replace with real PLC config]
    _TAG_REGISTRY: dict[str, tuple] = {
        "Zone1_TempSensor":   (60.0,  95.0,  "REAL", 72.0),   # °C
        "Line1_Pressure":     (2.0,   8.5,   "REAL", 4.5),    # bar
        "Motor1_RPM":         (0,     1800,  "DINT", 1450),   # RPM
        "Conveyor1_Speed":    (0.0,   3.5,   "REAL", 2.1),    # m/s
        "System_FaultCode":   (0,     99,    "DINT", 0),      # 0 = no fault
    }

    # Probability that fault_code is non-zero on any given read (10%)
    _FAULT_PROBABILITY = 0.10

    def __init__(self, path: str, *args, **kwargs):
        """
        Args:
            path: PLC IP address or EtherNet/IP path string (ignored by simulator)
        """
        self.path = path
        self._connected: bool = False

        # Initialise state with each tag's starting value
        self._state: dict[str, float | int] = {
            tag: config[3] for tag, config in self._TAG_REGISTRY.items()
        }

    # Context manager support (mirrors LogixDriver) 

    def __enter__(self) -> "SimulatedLogixDriver":
        self.open()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
        self.close()
        return False  # Do not suppress exceptions

    # Connection lifecycle 

    def open(self) -> bool:
        """Simulate a successful EtherNet/IP connection."""
        time.sleep(0.05)  # Simulate ~50 ms connection handshake
        self._connected = True
        return True

    def close(self) -> None:
        """Simulate closing the EtherNet/IP session."""
        self._connected = False

    # Tag reading 

    def read(self, *tags: str) -> list[SimTag]:
        """
        Read one or more PLC tags by address.

        Each value performs a small random walk (±2% of range) from the
        previous value, staying within configured min/max bounds. This produces
        realistic-looking time-series trends rather than pure random noise.

        Args:
            *tags: One or more PLC tag address strings

        Returns:
            List of SimTag objects — one per requested tag, in order

        Raises:
            RuntimeError: If called before open() / outside context manager
        """
        if not self._connected:
            raise RuntimeError("SimulatedLogixDriver: not connected — call open() first")

        results: list[SimTag] = []

        for tag_name in tags:
            if tag_name not in self._TAG_REGISTRY:
                # Unknown tag — return an error result (mirrors real Pycomm3 behaviour)
                results.append(SimTag(
                    tag_name=tag_name,
                    value=None,
                    type="UNKNOWN",
                    error=f"Tag '{tag_name}' does not exist in controller"
                ))
                continue

            min_val, max_val, dtype, _ = self._TAG_REGISTRY[tag_name]

            # Special handling: fault code uses probabilistic injection 
            if tag_name == "System_FaultCode":
                new_value = (
                    random.choice([1, 2, 5, 10, 21])  # Common fault codes
                    if random.random() < self._FAULT_PROBABILITY
                    else 0
                )
                self._state[tag_name] = new_value

            else:
                # Random walk: step = ±2% of the full operating range
                step_size = (max_val - min_val) * 0.02
                step = random.uniform(-step_size, step_size)
                new_value = self._state[tag_name] + step

                # Clamp to operating range
                new_value = max(min_val, min(max_val, new_value))

                # Cast to correct type
                new_value = int(round(new_value)) if dtype == "DINT" else round(new_value, 3)
                self._state[tag_name] = new_value

            results.append(SimTag(
                tag_name=tag_name,
                value=self._state[tag_name],
                type=dtype,
                error=None
            ))

        return results


# Standalone test 
if __name__ == "__main__":
    """
    Run directly to verify the simulator returns realistic values.
    Usage: python src/plc_simulator.py
    """
    import json

    print("Starting PLC Simulator — polling every 2 seconds (Ctrl+C to stop)\n")

    tags_to_read = list(SimulatedLogixDriver._TAG_REGISTRY.keys())

    with SimulatedLogixDriver("192.168.1.10") as plc:
        for cycle in range(5):
            results = plc.read(*tags_to_read)
            snapshot = {
                r.tag_name: {"value": r.value, "type": r.type, "error": r.error}
                for r in results
            }
            print(f"Cycle {cycle + 1}: {json.dumps(snapshot, indent=2)}")
            time.sleep(2)

    print("\nSimulator closed cleanly.")