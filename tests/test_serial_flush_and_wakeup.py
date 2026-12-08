"""Tests for event-driven LEDButton.run() wakeup and immediate coalesced
SerialPortHandler.flush() in device_io.py.
"""

import queue
import threading
import time
from unittest.mock import MagicMock

from config import settings
from device_io import BUTTON_BIT_IDX, LEDButton, SerialPortHandler, initialize


class FakePySerial:
    """In-memory stand-in for serial.Serial recording writes and feeding bytes."""

    def __init__(self, read_chunks=None):
        self.is_open = True
        self.writes = []
        self._read_bytes = queue.Queue()
        for chunk in (read_chunks or []):
            for b in chunk:
                self._read_bytes.put(bytes([b]))

    def feed(self, frame: bytes):
        for b in frame:
            self._read_bytes.put(bytes([b]))

    def read(self, size=1):
        try:
            return self._read_bytes.get(timeout=0.02)
        except queue.Empty:
            return b''

    def write(self, data: bytes):
        self.writes.append(data)
        return len(data)

    def reset_input_buffer(self):
        pass

    def cancel_read(self):
        pass

    def close(self):
        self.is_open = False


def make_handler(last_frame=None, wake_event=None, is_open=True):
    """Build a SerialPortHandler without opening a real COM port or sleeping."""
    handler = SerialPortHandler.__new__(SerialPortHandler)
    handler.port = 'COM_TEST'
    handler.board = 1
    handler.controller = MagicMock()
    handler.baudrate = 9600
    handler.timeout = 0.02
    handler.logger = MagicMock()
    handler.logger_led = MagicMock()
    handler._wake_event = wake_event
    handler.ser = FakePySerial()
    handler.ser.is_open = is_open
    handler.incoming_queue = queue.Queue(maxsize=500)
    handler.outgoing_queue = queue.Queue()
    handler._write_lock = threading.Lock()
    handler._last_frame = last_frame
    handler.running = False
    handler.reconnect = False
    handler.last_update = time.time()
    handler.reader_thread = None
    return handler


def test_flush_coalesces_four_led_commands_into_one_frame():
    base = bytes(initialize)
    handler = make_handler(last_frame=base)

    # Port 1: Switch=10, RFID=26, E84=18, Port=2 -> all Blue [48, 48, 49]
    for idx in (10, 26, 18, 2):
        handler.write(['C', idx, [48, 48, 49]])

    assert handler.flush() is True
    assert len(handler.ser.writes) == 1
    written = handler.ser.writes[0]
    assert len(written) == 34
    for idx in (10, 26, 18, 2):
        assert list(written[idx:idx + 3]) == [48, 48, 49]
    assert handler.outgoing_queue.empty()


def test_flush_clears_all_button_bits_from_base_frame():
    base = bytearray(initialize)
    for btn_idx in BUTTON_BIT_IDX:
        base[btn_idx] = 49  # simulate stale pressed bits in last frame
    handler = make_handler(last_frame=bytes(base))

    handler.write(['C', 2, [48, 49, 48]])  # Port1 Green
    assert handler.flush() is True

    written = handler.ser.writes[0]
    for btn_idx in BUTTON_BIT_IDX:
        assert written[btn_idx] == 48
    assert list(written[2:5]) == [48, 49, 48]


def test_back_to_back_flushes_preserve_earlier_port_leds():
    handler = make_handler(last_frame=bytes(initialize))

    # First flush: Port 1 Switch -> Blue
    handler.write(['C', 10, [48, 48, 49]])
    assert handler.flush() is True

    # Second flush before board echoes: Port 2 Switch -> Red
    handler.write(['C', 14, [49, 48, 48]])
    assert handler.flush() is True

    assert len(handler.ser.writes) == 2
    second = handler.ser.writes[1]
    assert list(second[10:13]) == [48, 48, 49]  # Port 1 preserved
    assert list(second[14:17]) == [49, 48, 48]  # Port 2 applied


def test_flush_noops_and_keeps_queue_before_first_board_frame():
    handler = make_handler(last_frame=None)
    handler.write(['C', 2, [48, 49, 48]])

    assert handler.flush() is False
    assert handler.ser.writes == []
    assert not handler.outgoing_queue.empty()


def test_flush_noops_when_port_closed():
    handler = make_handler(last_frame=bytes(initialize), is_open=False)
    handler.write(['C', 2, [48, 49, 48]])

    assert handler.flush() is False
    assert handler.ser.writes == []
    assert not handler.outgoing_queue.empty()


def test_read_loop_sets_wake_event_and_keeps_flushed_frame_across_stale_echo():
    wake = threading.Event()
    handler = make_handler(last_frame=None, wake_event=wake)

    initial_frame = bytes(initialize)
    handler.running = True
    t = threading.Thread(target=handler._read_loop, daemon=True)
    t.start()
    try:
        # 1. Board sends initial frame -> _last_frame initialized & wake_event set.
        handler.ser.feed(initial_frame)
        assert wake.wait(timeout=1.0)
        assert handler.read(block=False) == initial_frame
        assert handler._last_frame == initial_frame

        # 2. Immediate flush updates Port 1 Switch -> Blue.
        handler.write(['C', 10, [48, 48, 49]])
        assert handler.flush() is True
        flushed_frame = handler.ser.writes[0]
        assert handler._last_frame == flushed_frame

        # 3. Board sends an unchanged in-flight frame (same as prev_income):
        #    _last_frame must NOT revert to initial_frame.
        handler.ser.feed(initial_frame)
        time.sleep(0.08)
        assert handler._last_frame == flushed_frame

        # 4. Board echoes the flushed frame -> queued & wake_event set.
        wake.clear()
        handler.ser.feed(flushed_frame)
        assert wake.wait(timeout=1.0)
        assert handler.read(block=False) == flushed_frame
    finally:
        handler.running = False
        t.join(timeout=1.0)


def test_run_wakes_immediately_on_notify_and_flushes_in_one_frame(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(settings, 'DEVICE_TYPE', 1)

    published = []
    publish_event = threading.Event()

    class SpyMqtt:
        def publish(self, data):
            published.append(dict(data))
            if data.get('code_id') == settings.LEDBOARD_LED:
                publish_event.set()
            return True

    # Build a FakeSerialHandler whose _read_loop runs over FakePySerial
    created_handlers = []

    def fake_serial_handler(port, board, controller, logger, logger_led, wake_event=None):
        h = make_handler(last_frame=bytes(initialize), wake_event=wake_event)
        h.controller = controller
        h.start = lambda: None
        h.stop = lambda: setattr(h, 'running', False)
        created_handlers.append(h)
        return h

    monkeypatch.setattr('device_io.SerialPortHandler', fake_serial_handler)

    dev = LEDButton(devPath='COM_TEST', board=1, mqtt_svc=SpyMqtt(), log=MagicMock())
    dev.daemon = True
    dev.start()

    try:
        # Wait briefly until run() is parked in _wake_event.wait(timeout=1.0)
        time.sleep(0.05)
        handler = created_handlers[0]

        t0 = time.monotonic()
        for led_no in range(1, 5):
            dev.on_notify({'port_no': 1, 'cmd': 1, 'led_no': led_no, 'led_state': 2})

        # Wait for the single coalesced write (must happen well below the 1s wait)
        deadline = time.monotonic() + 0.5
        while not handler.ser.writes and time.monotonic() < deadline:
            time.sleep(0.005)
        write_elapsed = time.monotonic() - t0

        assert len(handler.ser.writes) == 1
        assert write_elapsed < 0.2

        # Simulate the board echoing the written frame -> MQTT LED update fires
        echo = handler.ser.writes[0]
        handler.incoming_queue.put_nowait(echo)
        handler._wake_event.set()

        assert publish_event.wait(timeout=0.5)
        led_updates = [p for p in published if p.get('code_id') == settings.LEDBOARD_LED]
        assert len(led_updates) == 1
        assert led_updates[0]['port_no'] == 1
        assert led_updates[0]['led_states'] == '2222'
    finally:
        dev.stop_and_wait(timeout=2.0)
