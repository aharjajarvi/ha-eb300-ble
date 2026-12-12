"""No entity class may provide a member HA has deprecated.

HA 2026.11 renamed the climate temperature API (`temperature_unit`,
`current_temperature`, `target_temperature` -> `native_*`). The old names keep
working until 2027.11, so nothing failed: HA only logged a warning on the
instance (2026-12-11) asking users to report it here. On 2027.11 those members
stop being read at all.

HA runs the check once, in `__init_subclass__` when the class is defined, and
then rewrites the class in place to serve the native names. A later subclass
in this process therefore looks clean even when the source is not (this was
tried first and passed against the unfixed climate.py). Hence a fresh
interpreter, importing every platform for the first time.
"""

import os
import subprocess
import sys

PLATFORMS = ["binary_sensor", "button", "climate", "number", "select", "sensor", "switch"]


def _import_warnings(code: str) -> str:
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=os.environ,
        check=True,
    )
    return result.stderr


def test_no_deprecated_members():
    # Unconfigured logging sends WARNING and up to stderr (logging.lastResort).
    stderr = _import_warnings("".join(f"import eb300_ble.{p}\n" for p in PLATFORMS))
    assert "deprecated" not in stderr, stderr


def test_check_detects_a_deprecated_member():
    """Guard against the test above passing because the check never ran."""
    stderr = _import_warnings(
        "from homeassistant.components.climate import ClimateEntity\n"
        "class Probe(ClimateEntity):\n"
        "    current_temperature = None\n"
    )
    assert "provides the deprecated current_temperature" in stderr
