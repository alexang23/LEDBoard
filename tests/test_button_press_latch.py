"""Tests for one-publish-per-press button handling in device_io.LEDButton.

The board sets a button bit to 1 on a press and holds it; it never reports
the release. Only LEDButton's 'B' ack clears the bit, and while the operator
keeps holding the button the board raises the bit back to 1 on its own.
LEDButton._process_button must therefore publish the port's board state
message (code_id) exactly once per press - at press detection, before the
release - and re-arm only when the board's own frame reports the bit at 0.

These tests target device_io.LEDButton only: the device_io_linux deployment
copy still carries the old repeat-while-held behavior and is updated
separately.
"""

import threading
import time

from config import settings
from device_io import LEDButton


class PublishSpy:
    """Records every payload passed to publish, mimicking mqtt_svc2.MQTTSvc."""

    def __init__(self):
        self.payloads = []

    def publish(self, data):
        self.payloads.append(data)
        return True


class WriteSpy:
    """Records every serial command queued to the device."""

    def __init__(self):
        self.writes = []

    def write(self, data):
        self.writes.append(list(data))


def make_device(board=1):
    """An LEDButton with the attributes _process_button touches, and no
    serial hardware attached."""
    device = LEDButton.__new__(LEDButton)
    device.board = board
    device.mqtt_svc = PublishSpy()
    device.device = WriteSpy()
    device.idx = {1: 1, 2: 5, 3: 9, 4: 13, 5: 17, 6: 21, 7: 25, 8: 29}
    device.btn_latch = {i: False for i in range(1, 9)}
    # btntime aged past LEDBOARD_BUTTON_TIME so a press publishes by default;
    # the interval test below manipulates it explicitly.
    device.btntime = {i: time.time() - settings.LEDBOARD_BUTTON_TIME - 1 for i in range(1, 9)}
    device.status = [48] * 34
    # Attributes _publish_board_state / get_port_states touch.
    device.led_idx = {1: 'Switch', 2: 'RFID', 3: 'E84', 4: 'Port'}
    device.applied = {}
    device._applied_lock = threading.Lock()
    return device


def frame_with_button(bit, btn_idx):
    """A raw 34-byte board frame with one button bit set to bit (49 = '1')."""
    res = [48] * 34
    res[btn_idx] = bit
    return res


def sync_status(device, res):
    """Mimic run()'s status bookkeeping after a frame was consumed."""
    device.status = res[:]


def test_press_publishes_once_and_acks():
    device = make_device()
    res = frame_with_button(49, device.idx[1])

    device._process_button(res, 1, 1, settings.LEDBOARD_RESET)
    sync_status(device, res)

    (data,) = device.mqtt_svc.payloads
    assert data['port_no'] == 1
    assert data['code_id'] == settings.LEDBOARD_RESET
    assert device.device.writes == [['B', device.idx[1]]]
    assert device.btn_latch[1] is True


def test_ten_second_hold_publishes_exactly_once():
    # The board re-asserts the bit at 1 after every ack while the operator
    # holds the button. Every report is acked, but the message goes out once.
    device = make_device()
    first = frame_with_button(49, device.idx[1])
    device._process_button(first, 1, 1, settings.LEDBOARD_RESET)
    sync_status(device, first)

    for _ in range(10):  # held frames after each ack, as during a long hold
        held = frame_with_button(49, device.idx[1])
        device._process_button(held, 1, 1, settings.LEDBOARD_RESET)
        sync_status(device, held)

    assert len(device.mqtt_svc.payloads) == 1
    assert len(device.device.writes) == 11  # ack on every report
    assert device.btn_latch[1] is True


def test_release_unlatches_without_publishing():
    device = make_device()
    device.btn_latch[1] = True
    device.status[device.idx[1]] = 49

    res = frame_with_button(48, device.idx[1])
    device._process_button(res, 1, 1, settings.LEDBOARD_RESET)
    sync_status(device, res)

    assert device.mqtt_svc.payloads == []
    assert device.device.writes == []  # nothing to ack: the board reported 0
    assert device.btn_latch[1] is False


def test_release_then_repress_publishes_again():
    device = make_device()
    first = frame_with_button(49, device.idx[1])
    device._process_button(first, 1, 1, settings.LEDBOARD_RESET)
    sync_status(device, first)

    released = frame_with_button(48, device.idx[1])
    device._process_button(released, 1, 1, settings.LEDBOARD_RESET)
    sync_status(device, released)

    # Age past the interval so the re-press is not swallowed by the
    # LEDBOARD_BUTTON_TIME guard (see test_repress_within_interval_is_suppressed_then_published).
    device.btntime[1] -= settings.LEDBOARD_BUTTON_TIME + 1

    second = frame_with_button(49, device.idx[1])
    device._process_button(second, 1, 1, settings.LEDBOARD_RESET)
    sync_status(device, second)

    assert len(device.mqtt_svc.payloads) == 2
    assert all(d['code_id'] == settings.LEDBOARD_RESET for d in device.mqtt_svc.payloads)


def test_repress_within_interval_is_suppressed_then_published():
    # At most one publish per button per LEDBOARD_BUTTON_TIME: the second
    # press right after the first is acked but publishes nothing, yet its
    # 0 -> 1 edge still updates btntime - so repeated rapid pressing keeps
    # deferring the publish until a full quiet interval passes.
    device = make_device()
    first = frame_with_button(49, device.idx[1])
    device._process_button(first, 1, 1, settings.LEDBOARD_RESET)
    sync_status(device, first)
    btntime_after_publish = device.btntime[1]

    released = frame_with_button(48, device.idx[1])
    device._process_button(released, 1, 1, settings.LEDBOARD_RESET)
    sync_status(device, released)

    # Re-press immediately: inside the interval, suppressed but still acked,
    # and btntime advances to this press edge.
    early = frame_with_button(49, device.idx[1])
    device._process_button(early, 1, 1, settings.LEDBOARD_RESET)
    sync_status(device, early)
    assert len(device.mqtt_svc.payloads) == 1
    assert device.device.writes[-1] == ['B', device.idx[1]]
    assert device.btn_latch[1] is False
    assert device.btntime[1] > btntime_after_publish

    # Interval elapsed since the latest press edge: the next press publishes.
    device.btntime[1] -= settings.LEDBOARD_BUTTON_TIME + 1
    device._process_button(frame_with_button(48, device.idx[1]), 1, 1, settings.LEDBOARD_RESET)
    sync_status(device, frame_with_button(48, device.idx[1]))
    device._process_button(frame_with_button(49, device.idx[1]), 1, 1, settings.LEDBOARD_RESET)

    assert len(device.mqtt_svc.payloads) == 2
    assert device.mqtt_svc.payloads[1]['code_id'] == settings.LEDBOARD_RESET


def test_interval_guard_is_per_button():
    # Pressing button 2 right after button 1 is unaffected: btntime is per
    # button, not global.
    device = make_device()
    device._process_button(frame_with_button(49, device.idx[1]), 1, 1, settings.LEDBOARD_RESET)
    device._process_button(frame_with_button(49, device.idx[2]), 2, 2, settings.LEDBOARD_RESET)

    assert len(device.mqtt_svc.payloads) == 2


def test_board2_buttons_map_to_global_ports():
    device = make_device(board=2)
    # Button 1 is port 3's Reset, button 2 is port 4's Reset.
    device._process_button(frame_with_button(49, device.idx[1]), 1, 3, settings.LEDBOARD_RESET)
    device._process_button(frame_with_button(49, device.idx[2]), 2, 4, settings.LEDBOARD_RESET)

    data3, data4 = device.mqtt_svc.payloads
    assert data3['port_no'] == 3
    assert data4['port_no'] == 4


def test_each_button_group_publishes_its_code_id():
    device = make_device()
    cases = [
        (1, settings.LEDBOARD_RESET),
        (2, settings.LEDBOARD_RESET),
        (3, settings.LEDBOARD_MODE),
        (4, settings.LEDBOARD_MODE),
        (5, settings.LEDBOARD_E84),
        (6, settings.LEDBOARD_E84),
        (7, settings.LEDBOARD_RFID),
        (8, settings.LEDBOARD_RFID),
    ]
    for btn_no, code_id in cases:
        device._process_button(frame_with_button(49, device.idx[btn_no]), btn_no, 1, code_id)
        # Release so the next button starts from an unlatched state.
        device._process_button(frame_with_button(48, device.idx[btn_no]), btn_no, 1, code_id)

    assert [d['code_id'] for d in device.mqtt_svc.payloads] == [c for _, c in cases]
