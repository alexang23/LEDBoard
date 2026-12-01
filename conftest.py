# Placing conftest.py at the repo root makes pytest insert the root directory
# into sys.path (default importmode=prepend), so the test suite can import the
# project's flat-layout modules (config, device_io, mqtt_svc2) directly.

import pytest

from device_io import LEDButton


@pytest.fixture
def ledbutton_cls():
    """The LEDButton class under test (device_io, the single platform-aware
    module since the former device_io_linux deployment copy was merged in)."""
    return LEDButton
