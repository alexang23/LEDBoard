"""Tests for event-driven LEDButton.run() wakeup and post-frame serial writes
in device_io.py.
"""

import queue
import threading
import time
from unittest.mock import MagicMock

from config import settings
from device_io import BUTTON_BIT_IDX, LEDButton, SerialPortHandler, initialize, reset


class FakePySerial:
    """In-memory stand-in for serial.Serial recording writes and feeding bytes."""

    def __init__(self):
        self.is_open = True
        self.writes = []
        self.read_sizes = []
        self._read_bytes = queue.Queue()

    @property
    def in_waiting(self):
        return self._read_bytes.qsize()

    def feed(self, frame: bytes):
        for b in frame:
            self._read_bytes.put(bytes([b]))

    def read(self, size=1):
        self.read_sizes.append(size)
        try:
            first = self._read_bytes.get(timeout=0.02)
        except queue.Empty:
            return b''
        buf = bytearray(first)
        while len(buf) < size:
            try:
                buf.extend(self._read_bytes.get_nowait())
            except queue.Empty:
                break
        return bytes(buf)

    def write(self, data: bytes):
        self.writes.append(data)
        return len(data)

    def reset_input_buffer(self):
        pass

    def cancel_read(self):
        pass

    def close(self):
        self.is_open = False


def make_handler(wake_event=None, is_open=True):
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
    handler.running = False
    handler.reconnect = False
    handler.last_update = time.time()
    handler.reader_thread = None
    return handler


def test_read_loop_merges_commands_on_frame_end_and_sets_wake_event(monkeypatch):
    monkeypatch.setattr(settings, 'LEDBOARD_EAGER_WRITE', 0.0)
    wake = threading.Event()
    handler = make_handler(wake_event=wake)
    initial_frame = bytes(initialize)

    handler.running = True
    t = threading.Thread(target=handler._read_loop, daemon=True)
    t.start()
    try:
        # 1. Initial frame arrives -> queued & wake_event set.
        handler.ser.feed(initial_frame)
        assert wake.wait(timeout=1.0)
        assert handler.read(block=False) == initial_frame

        # 2. Enqueue 4 LED commands (Port 1 all Blue) -> merged on next frame end.
        for idx in (10, 26, 18, 2):
            handler.write(['C', idx, [48, 48, 49]])
        assert handler.ser.writes == []

        handler.ser.feed(initial_frame)
        deadline = time.monotonic() + 1.0
        while not handler.ser.writes and time.monotonic() < deadline:
            time.sleep(0.005)
        assert len(handler.ser.writes) == 1
        written = handler.ser.writes[0]
        for idx in (10, 26, 18, 2):
            assert list(written[idx:idx + 3]) == [48, 48, 49]

        # 3. Board echoes written frame -> queued & wake_event set.
        wake.clear()
        handler.ser.feed(written)
        assert wake.wait(timeout=1.0)
        assert handler.read(block=False) == written
    finally:
        handler.running = False
        t.join(timeout=1.0)


def test_read_loop_suppresses_10th_frame_heartbeat_when_writing_command(monkeypatch):
    monkeypatch.setattr(settings, 'LEDBOARD_EAGER_WRITE', 0.0)
    wake = threading.Event()
    handler = make_handler(wake_event=wake)
    initial_frame = bytes(initialize)

    handler.running = True
    t = threading.Thread(target=handler._read_loop, daemon=True)
    t.start()
    try:
        # First frame (sets prev_income) + 9 identical frames (income_count -> 9).
        handler.ser.feed(initial_frame)
        assert wake.wait(timeout=1.0)
        assert handler.read(block=False) == initial_frame
        wake.clear()

        for _ in range(9):
            handler.ser.feed(initial_frame)
        # Wait until the 9 frames are consumed.
        time.sleep(0.1)
        assert handler.read(block=False) is None

        # Queue a command right before the 10th identical frame arrives.
        handler.write(['C', 10, [48, 48, 49]])
        handler.ser.feed(initial_frame)

        deadline = time.monotonic() + 1.0
        while not handler.ser.writes and time.monotonic() < deadline:
            time.sleep(0.005)
        assert len(handler.ser.writes) == 1

        # The stale 10th frame must NOT be queued as a heartbeat while the
        # command echo is pending.
        time.sleep(0.05)
        assert handler.read(block=False) is None
    finally:
        handler.running = False
        t.join(timeout=1.0)


def test_read_loop_still_queues_changed_frame_when_writing_command(monkeypatch):
    monkeypatch.setattr(settings, 'LEDBOARD_EAGER_WRITE', 0.0)
    wake = threading.Event()
    handler = make_handler(wake_event=wake)
    initial_frame = bytes(initialize)
    button_frame = bytearray(initialize)
    button_frame[1] = 49  # button 1 pressed
    button_frame = bytes(button_frame)

    handler.running = True
    t = threading.Thread(target=handler._read_loop, daemon=True)
    t.start()
    try:
        handler.ser.feed(initial_frame)
        assert wake.wait(timeout=1.0)
        assert handler.read(block=False) == initial_frame
        wake.clear()

        handler.write(['C', 10, [48, 48, 49]])
        handler.ser.feed(button_frame)

        assert wake.wait(timeout=1.0)
        assert handler.read(block=False) == button_frame
        assert len(handler.ser.writes) == 1
    finally:
        handler.running = False
        t.join(timeout=1.0)


def test_run_wakes_immediately_on_notify_and_publishes_on_echo(monkeypatch, tmp_path):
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

    created_handlers = []

    def fake_serial_handler(port, board, controller, logger, logger_led, wake_event=None):
        h = make_handler(wake_event=wake_event)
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

        # run() must wake and enqueue all 4 serial commands well under 1s.
        deadline = time.monotonic() + 0.5
        while handler.outgoing_queue.qsize() < 4 and time.monotonic() < deadline:
            time.sleep(0.005)
        wake_elapsed = time.monotonic() - t0

        assert handler.outgoing_queue.qsize() == 4
        assert wake_elapsed < 0.2

        # Simulate the board echoing the updated frame -> MQTT LED update fires.
        echo = bytearray(initialize)
        for idx in (10, 26, 18, 2):
            echo[idx:idx + 3] = bytes([48, 48, 49])
        handler.incoming_queue.put_nowait(bytes(echo))
        handler._wake_event.set()

        assert publish_event.wait(timeout=0.5)
        led_updates = [p for p in published if p.get('code_id') == settings.LEDBOARD_LED]
        assert len(led_updates) == 1
        assert led_updates[0]['port_no'] == 1
        assert led_updates[0]['led_states'] == '2222'
    finally:
        dev.stop_and_wait(timeout=2.0)


def test_read_loop_merges_batch_command_into_single_serial_write(monkeypatch):
    monkeypatch.setattr(settings, 'LEDBOARD_EAGER_WRITE', 0.0)
    wake = threading.Event()
    handler = make_handler(wake_event=wake)
    initial_frame = bytes(initialize)

    handler.running = True
    t = threading.Thread(target=handler._read_loop, daemon=True)
    t.start()
    try:
        handler.ser.feed(initial_frame)
        assert wake.wait(timeout=1.0)
        assert handler.read(block=False) == initial_frame

        # Single atomic batch item setting all 4 LEDs of Port 1 to Blue.
        handler.write(['M', [(idx, [48, 48, 49]) for idx in (10, 26, 18, 2)]])
        assert handler.ser.writes == []

        handler.ser.feed(initial_frame)
        deadline = time.monotonic() + 1.0
        while not handler.ser.writes and time.monotonic() < deadline:
            time.sleep(0.005)
        assert len(handler.ser.writes) == 1
        written = handler.ser.writes[0]
        for idx in (10, 26, 18, 2):
            assert list(written[idx:idx + 3]) == [48, 48, 49]
    finally:
        handler.running = False
        t.join(timeout=1.0)


def test_read_loop_writes_serial_before_logging_and_drains_chunks(monkeypatch):
    monkeypatch.setattr(settings, 'LEDBOARD_SERIAL_WRITE_LOG_ENABLE', True)
    wake = threading.Event()
    handler = make_handler(wake_event=wake)
    initial_frame = bytes(initialize)

    events = []
    orig_write = handler.ser.write

    def spy_write(data):
        events.append('write')
        return orig_write(data)

    handler.ser.write = spy_write
    handler.logger_led.info.side_effect = lambda *a, **kw: events.append('log')

    # Pre-load a full frame and a pending command before starting the reader
    # so in_waiting == 34 and _read_loop drains it in a single read() call.
    handler.write(['C', 10, [48, 48, 49]])
    handler.ser.feed(initial_frame)

    handler.running = True
    t = threading.Thread(target=handler._read_loop, daemon=True)
    t.start()
    try:
        deadline = time.monotonic() + 1.0
        while len(events) < 2 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert events[:2] == ['write', 'log']
        assert 34 in handler.ser.read_sizes
    finally:
        handler.running = False
        t.join(timeout=1.0)


def test_read_loop_wakes_before_printing_changed_frame(monkeypatch):
    wake = threading.Event()
    handler = make_handler(wake_event=wake)
    initial_frame = bytes(initialize)

    wake_state_at_print = []
    printed = threading.Event()

    def spy_print(*args, **kwargs):
        wake_state_at_print.append((wake.is_set(), handler.incoming_queue.qsize()))
        printed.set()

    monkeypatch.setattr('builtins.print', spy_print)

    handler.ser.feed(initial_frame)
    handler.running = True
    t = threading.Thread(target=handler._read_loop, daemon=True)
    t.start()
    try:
        assert printed.wait(timeout=1.0)
        assert wake_state_at_print[0] == (True, 1)
    finally:
        handler.running = False
        t.join(timeout=1.0)


def test_read_loop_eager_writes_within_window_with_cleared_buttons(monkeypatch):
    monkeypatch.setattr(settings, 'LEDBOARD_EAGER_WRITE', 0.2)
    wake = threading.Event()
    handler = make_handler(wake_event=wake)

    # Frame with button 1 pressed (bit 1 == '1') arrives first.
    btn_frame = bytearray(initialize)
    btn_frame[1] = 49
    btn_frame = bytes(btn_frame)

    handler.running = True
    t = threading.Thread(target=handler._read_loop, daemon=True)
    t.start()
    try:
        handler.ser.feed(btn_frame)
        assert wake.wait(timeout=1.0)
        assert handler.read(block=False) == btn_frame

        # Enqueue an LED command within the eager window without feeding a 2nd frame.
        handler.write(['M', [(idx, [48, 48, 49]) for idx in (10, 26, 18, 2)]])

        deadline = time.monotonic() + 0.5
        while not handler.ser.writes and time.monotonic() < deadline:
            time.sleep(0.005)
        assert len(handler.ser.writes) == 1
        written = handler.ser.writes[0]
        for idx in (10, 26, 18, 2):
            assert list(written[idx:idx + 3]) == [48, 48, 49]
        # Eager frame must force all button bits to '0' so it never re-latches.
        for b_idx in BUTTON_BIT_IDX:
            assert written[b_idx] == 48
    finally:
        handler.running = False
        t.join(timeout=1.0)


def test_read_loop_eager_writes_at_most_once_per_cycle(monkeypatch):
    monkeypatch.setattr(settings, 'LEDBOARD_EAGER_WRITE', 0.3)
    wake = threading.Event()
    handler = make_handler(wake_event=wake)
    initial_frame = bytes(initialize)

    handler.running = True
    t = threading.Thread(target=handler._read_loop, daemon=True)
    t.start()
    try:
        handler.ser.feed(initial_frame)
        assert wake.wait(timeout=1.0)
        assert handler.read(block=False) == initial_frame

        # First command triggers the single eager write for this cycle.
        handler.write(['C', 10, [49, 48, 48]])
        deadline = time.monotonic() + 0.5
        while len(handler.ser.writes) < 1 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert len(handler.ser.writes) == 1

        # Second command in the same cycle must wait for the next board frame.
        handler.write(['C', 18, [48, 49, 48]])
        time.sleep(0.06)
        assert len(handler.ser.writes) == 1

        # Next board frame echoes first command and triggers post-frame write of second.
        echo1 = handler.ser.writes[0]
        handler.ser.feed(echo1)
        deadline = time.monotonic() + 0.5
        while len(handler.ser.writes) < 2 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert len(handler.ser.writes) == 2
        assert list(handler.ser.writes[1][10:13]) == [49, 48, 48]
        assert list(handler.ser.writes[1][18:21]) == [48, 49, 48]
    finally:
        handler.running = False
        t.join(timeout=1.0)


def test_read_loop_skips_eager_write_outside_window(monkeypatch):
    monkeypatch.setattr(settings, 'LEDBOARD_EAGER_WRITE', 0.03)
    wake = threading.Event()
    handler = make_handler(wake_event=wake)
    initial_frame = bytes(initialize)

    handler.running = True
    t = threading.Thread(target=handler._read_loop, daemon=True)
    t.start()
    try:
        handler.ser.feed(initial_frame)
        assert wake.wait(timeout=1.0)
        assert handler.read(block=False) == initial_frame

        # Wait past the 30 ms eager window.
        time.sleep(0.06)
        handler.write(['C', 10, [49, 48, 48]])
        time.sleep(0.05)
        assert handler.ser.writes == []

        # Arriving frame triggers the post-frame write.
        handler.ser.feed(initial_frame)
        deadline = time.monotonic() + 0.5
        while not handler.ser.writes and time.monotonic() < deadline:
            time.sleep(0.005)
        assert len(handler.ser.writes) == 1
        assert list(handler.ser.writes[0][10:13]) == [49, 48, 48]
    finally:
        handler.running = False
        t.join(timeout=1.0)


def test_read_loop_reconciles_missed_eager_write_on_next_frame(monkeypatch):
    monkeypatch.setattr(settings, 'LEDBOARD_EAGER_WRITE', 0.2)
    wake = threading.Event()
    handler = make_handler(wake_event=wake)
    initial_frame = bytes(initialize)

    handler.running = True
    t = threading.Thread(target=handler._read_loop, daemon=True)
    t.start()
    try:
        handler.ser.feed(initial_frame)
        assert wake.wait(timeout=1.0)
        assert handler.read(block=False) == initial_frame

        # Eager write sets LED at idx 10 to Red.
        handler.write(['C', 10, [49, 48, 48]])
        deadline = time.monotonic() + 0.5
        while len(handler.ser.writes) < 1 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert len(handler.ser.writes) == 1

        # Simulate the board missing the eager write: next frame still shows old state.
        handler.ser.feed(initial_frame)
        deadline = time.monotonic() + 0.5
        while len(handler.ser.writes) < 2 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert len(handler.ser.writes) == 2
        assert list(handler.ser.writes[1][10:13]) == [49, 48, 48]

        # Once the board echoes the retried state, no further retry is written.
        handler.ser.feed(handler.ser.writes[1])
        time.sleep(0.06)
        assert len(handler.ser.writes) == 2
    finally:
        handler.running = False
        t.join(timeout=1.0)


def test_read_loop_does_not_retry_confirmed_eager_write(monkeypatch):
    monkeypatch.setattr(settings, 'LEDBOARD_EAGER_WRITE', 0.2)
    wake = threading.Event()
    handler = make_handler(wake_event=wake)
    initial_frame = bytes(initialize)

    handler.running = True
    t = threading.Thread(target=handler._read_loop, daemon=True)
    t.start()
    try:
        handler.ser.feed(initial_frame)
        assert wake.wait(timeout=1.0)
        assert handler.read(block=False) == initial_frame
        wake.clear()

        handler.write(['C', 10, [49, 48, 48]])
        deadline = time.monotonic() + 0.5
        while len(handler.ser.writes) < 1 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert len(handler.ser.writes) == 1

        # Board confirms the eager write on the very next frame.
        echo = handler.ser.writes[0]
        handler.ser.feed(echo)
        assert wake.wait(timeout=1.0)
        assert handler.read(block=False) == echo
        time.sleep(0.06)
        assert len(handler.ser.writes) == 1
    finally:
        handler.running = False
        t.join(timeout=1.0)


def test_read_loop_newer_command_overrides_stale_eager_retry(monkeypatch):
    monkeypatch.setattr(settings, 'LEDBOARD_EAGER_WRITE', 0.3)
    wake = threading.Event()
    handler = make_handler(wake_event=wake)
    initial_frame = bytes(initialize)

    handler.running = True
    t = threading.Thread(target=handler._read_loop, daemon=True)
    t.start()
    try:
        handler.ser.feed(initial_frame)
        assert wake.wait(timeout=1.0)
        assert handler.read(block=False) == initial_frame

        # Eager write sets idx 10 to Red.
        handler.write(['C', 10, [49, 48, 48]])
        deadline = time.monotonic() + 0.5
        while len(handler.ser.writes) < 1 and time.monotonic() < deadline:
            time.sleep(0.005)

        # Newer command in same cycle changes idx 10 to Green; board misses eager write.
        handler.write(['C', 10, [48, 49, 48]])
        handler.ser.feed(initial_frame)
        deadline = time.monotonic() + 0.5
        while len(handler.ser.writes) < 2 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert list(handler.ser.writes[1][10:13]) == [48, 49, 48]
    finally:
        handler.running = False
        t.join(timeout=1.0)


def test_read_loop_reset_frame_clears_pending_eager_reconciliation(monkeypatch):
    monkeypatch.setattr(settings, 'LEDBOARD_EAGER_WRITE', 0.2)
    wake = threading.Event()
    handler = make_handler(wake_event=wake)
    initial_frame = bytes(initialize)
    # Board reset frame starts with 'C' and ends with 'D'.
    reset_rx = bytearray(reset)
    reset_rx[-1] = ord('D')
    reset_rx = bytes(reset_rx)

    handler.running = True
    t = threading.Thread(target=handler._read_loop, daemon=True)
    t.start()
    try:
        handler.ser.feed(initial_frame)
        assert wake.wait(timeout=1.0)
        assert handler.read(block=False) == initial_frame
        wake.clear()

        handler.write(['C', 10, [49, 48, 48]])
        deadline = time.monotonic() + 0.5
        while len(handler.ser.writes) < 1 and time.monotonic() < deadline:
            time.sleep(0.005)

        # Board reboots and sends 'C...D' reset frame -> must NOT re-apply old LED.
        handler.ser.feed(reset_rx)
        assert wake.wait(timeout=1.0)
        assert handler.read(block=False) == bytes(reset)
        time.sleep(0.06)
        assert len(handler.ser.writes) == 1
    finally:
        handler.running = False
        t.join(timeout=1.0)
