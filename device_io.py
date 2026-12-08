# 20210714
# Single device I/O module for all platforms (AEI mode, DEVICE_TYPE=1).
# Only the default serial port string is platform-dependent; the protocol,
# watchdog, and threading logic are shared.
import sys
import time
import serial
import struct
import threading
import collections
from collections import OrderedDict
from config import settings
from global_log import AsyncLoggerFile
import gyro_watchdog
import queue
import re

e84Path = '/dev/ttyUSB0'

# Default serial port for the standalone (__main__) test harness; production
# code always passes the port explicitly (see Controller._dev_path).
DEFAULT_PORT = 'COM14' if sys.platform == 'win32' else '/dev/ttyUSB0'

READER_JOIN_TIMEOUT = 2.0  # seconds; bounded so a wedged reader can't hang stop()

# Frame positions of the 8 button bits (mirrors LEDButton.idx): an
# immediately flushed command frame is built from the board's last reported
# frame, so these bytes are forced to '0' there to match the 'B' ack
# semantics (a stale pressed bit must not re-latch a released button).
BUTTON_BIT_IDX = (1, 5, 9, 13, 17, 21, 25, 29)

def led_frame(bit_index: int | None = None, start: str = 'A') -> tuple[int, ...]:
    """
    Build a 34-byte LED board frame: start char + 32 ASCII '0'/'1' payload + 'B'.
    bit_index (1..32) selects which payload character is set to '1'.
    start is 'A' for normal frames, 'C' for the reset frame.
    """
    frame = [ord('0')] * 34
    frame[0], frame[-1] = ord(start), ord('B')
    if bit_index is not None:
        frame[bit_index] = ord('1')
    return tuple(frame)

initialize = led_frame()
reset = led_frame(start='C')
B1Red =   led_frame(2)
B1Green = led_frame(3)
B1Blue =  led_frame(4)
B2Red =   led_frame(6)
B2Green = led_frame(7)
B2Blue =  led_frame(8)
B3Red =   led_frame(10)
B3Green = led_frame(11)
B3Blue =  led_frame(12)
B4Red =   led_frame(14)
B4Green = led_frame(15)
B4Blue =  led_frame(16)
B5Red =   led_frame(18)
B5Green = led_frame(19)
B5Blue =  led_frame(20)
B6Red =   led_frame(22)
B6Green = led_frame(23)
B6Blue =  led_frame(24)
B7Red =   led_frame(26)
B7Green = led_frame(27)
B7Blue =  led_frame(28)
B8Red =   led_frame(30)
B8Green = led_frame(31)
B8Blue =  led_frame(32)

def led2text(data_orig: bytes, encoding: str = 'utf-8', logger=None) -> str:
    """
    Validates a 32-character binary string (decoded from bytes), and if valid,
    translates it into a detailed text description for LED states grouped by ports.

    Args:
        data: A bytes object containing the 32-character binary data.
        encoding: The character encoding to use when decoding the bytes (default: 'utf-8').
        logger: Optional logger used for invalid-content diagnostics.

    Returns:
        A string representing the LED states grouped by ports, or "invalid content"
        if the input data is not valid.
    """
    try:
        data_str = data_orig.decode(encoding)
    except UnicodeDecodeError:
        if logger:
            logger.error(f"Error decoding bytes with {encoding} encoding.")
        return "invalid content"

    # 1. Validate if the received data (32 characters) contains only '0' or '1' and is exactly 32 chars long
    data = data_str[1:33]
    if not re.fullmatch(r'^[01]{32}$', data):
        if logger:
            logger.warning(f"{data} Data is invalid (contains non-0/1 characters or incorrect length).")
        return "invalid content"

    result_status = "correct"

    all_led_descriptions = {}

    # Loop through each LED group (4 characters per LED) to get individual descriptions
    for i in range(8): # 8 LEDs (0 to 7)
        led_number = i + 1
        start_index = i * 4
        # Slice from the decoded string
        led_chars = data[start_index : start_index + 4]

        button = led_chars[0]
        red = led_chars[1]
        green = led_chars[2]
        blue = led_chars[3]

        current_led_description = "" # Start with an empty string for the light/button part

        # Button state
        if button == '1':
            current_led_description += "press"

        # Light state
        light_state = ""
        if red == '0' and green == '0' and blue == '0':
            light_state = "no" # No light
        elif red == '1':
            light_state = "red"
        elif green == '1':
            light_state = "green"
        elif blue == '1':
            light_state = "blue"
        # Note: This logic prioritizes red > green > blue if multiple are '1'.
        # Adjust if simultaneous colors like yellow (red+green) are expected.

        # Combine button and light state
        if current_led_description != "" and light_state != "":
            current_led_description += "_" + light_state
        elif light_state != "":
            current_led_description = light_state

        # Handle the case where there's no press and no light
        if button == '0' and red == '0' and green == '0' and blue == '0':
            current_led_description = "no"

        all_led_descriptions[led_number] = current_led_description # Store by LED number

    port1_led_numbers = [3, 7, 5, 1]
    port2_led_numbers = [4, 8, 6, 2]

    port1_descriptions = []
    for led_num in port1_led_numbers:
        port1_descriptions.append(all_led_descriptions[led_num])
    port1_string = "1: " + ", ".join(port1_descriptions)

    port2_descriptions = []
    for led_num in port2_led_numbers:
        port2_descriptions.append(all_led_descriptions[led_num])
    port2_string = "2: " + ", ".join(port2_descriptions)

    final_description = f"{port1_string}   {port2_string}"

    return final_description

class SerialPortHandler:
    def __init__(self, port=DEFAULT_PORT, board=1, controller=None, baudrate=9600, timeout=0.05, max_queue_size=500, logger=None, logger_led=None):
        self.port = port
        self.board = board
        self.controller = controller
        self.baudrate = baudrate
        # Serial read timeout: short by design. The frame parser is
        # byte-driven and does not depend on it; the small value just makes
        # the reader loop wake often enough to flush queued commands
        # promptly (see write / _flush_pending_commands) instead of waiting
        # out a long read for the board's next frame.
        self.timeout = timeout
        self.logger = logger
        self.logger_led = logger_led

        self.ser = serial.Serial(port, baudrate, timeout=timeout)
        self.ser.reset_input_buffer()
        time.sleep(2)  # Give time for connection

        # Queues
        self.incoming_queue = queue.Queue(maxsize=max_queue_size)
        self.outgoing_queue = queue.Queue()

        # Set by write() so the reader loop flushes pending commands
        # immediately instead of waiting for the board's next frame to
        # merge them into.
        self._write_pending = threading.Event()

        self.running = False
        self.reconnect = False
        self.last_update = time.time()

        # Threads
        self.reader_thread = threading.Thread(target=self._read_loop, daemon=True)

    def start(self):
        if not self.ser.is_open:
            self.ser.open()
            self.ser.reset_input_buffer()
            time.sleep(2)  # Give time for connection
        self.reconnect = False
        self.running = True
        self.reader_thread.start()
        self.controller.send_event(True, 0, 0, 'connect', self.board)

    def stop(self):
        self.running = False
        # Best effort: unblock a reader wedged in a native read (e.g. USB-serial
        # surprise removal) so the bounded join below can complete.
        try:
            self.ser.cancel_read()
        except Exception:
            pass
        if self.reader_thread is not None:
            if self.reader_thread.is_alive():
                self.reader_thread.join(timeout=READER_JOIN_TIMEOUT)
            if self.reader_thread.is_alive():
                # Keep the watchdog name registered: the wedged thread has
                # stopped touching and the monitor will flag it with a dump.
                self.logger.error(f"board {self.board}: reader thread did not exit within {READER_JOIN_TIMEOUT}s during stop()")
            else:
                gyro_watchdog.unregister(f"SerialPortHandler-board{self.board}")
        try:
            if self.ser.is_open:
                self.ser.close()
        except Exception as exc:
            self.logger.error(f"board {self.board}: serial port close error : {exc}")
        self.controller.send_event(True, 0, 1, 'close', self.board)

    def _read_loop(self):
        start = b'A'
        end = b'B'
        start2 = b'C'
        end2 = b'D'
        head = None
        correct = [b'0', b'1']
        in_message = False
        buffer = bytearray()
        prev_income = bytearray()
        income_count = 0

        while self.running:
            gyro_watchdog.touch(f"SerialPortHandler-board{self.board}", max_gap=10)
            try:
                dtime = time.time() - self.last_update
                if dtime > settings.LEDBOARD_RECONNECT_BACKOFF:
                    self.reconnect = True

                # Flush queued commands to the board right away instead of
                # waiting for the board's next state frame to merge them
                # into (write() sets _write_pending). publish-on-echo in
                # run() is unchanged: the board state message still goes out
                # only after the board's own frame confirms the applied
                # state.
                if self._write_pending.is_set() and self.ser.is_open:
                    self._flush_pending_commands()

                byte = self.ser.read(1)
                if not byte:
                    continue  # timeout or no data

                if not in_message:
                    if byte == start or byte == start2:
                        head = byte
                        in_message = True
                        buffer = bytearray()  # start fresh
                        buffer.extend(byte)

                else: # start to record data
                    if (head == start and byte == end) or (head == start2 and byte == end2):
                        buffer.extend(end)

                        # Snapshot the board's own frame BEFORE any pending command is
                        # merged in. The merged frame is written to the board, but the
                        # RAW frame is queued as the reported state: run() must see the
                        # board's own button bits (the board re-asserts a held button
                        # at 1 after our 'B' ack clears its latch, and reports 0 only
                        # once the button is physically released), so echoing the merged
                        # frame would hide the release and break press/release tracking.
                        raw_frame = bytes(buffer)

                        # --- START: New logic to prioritize outgoing queue ---
                        # Check if there's data in the outgoing_queue and attempt to send one item
                        # before queueing the just-received incoming message.
                        #
                        # Pending commands are merged into the just-received frame and the
                        # merged frame is written to the board, so commands reach the board
                        # with minimum latency. If outgoing_queue is empty here, buffer is
                        # passed through unmutated.
                        if not self.outgoing_queue.empty():
                            data = None 
                            try:
                                while not self.outgoing_queue.empty():
                                    data = self.outgoing_queue.get_nowait() # Get item
                                    if data[0] == 'C': # color command
                                        buffer[data[1]] = data[2][0]
                                        buffer[data[1]+1] = data[2][1]
                                        buffer[data[1]+2] = data[2][2]
                                    elif data[0] == 'B': # button command
                                        buffer[data[1]] = 48
                                
                                if self.ser.is_open:
                                    if settings.LEDBOARD_DEBUG_ENABLE:
                                        print(f"board {self.board}: >>>>>> write {bytes(buffer)}  # {self.led2text(bytes(buffer))}")
                                    self.logger_led.info(f"board {self.board}: >>>>>> write {bytes(buffer)}  # {self.led2text(bytes(buffer))}")
                                    self.ser.write(bytes(buffer))
                                    self.outgoing_queue.task_done() # Item processed
                                else:
                                    # Port not open, requeue the item
                                    self.logger.error(f"board {self.board}: Warning: Serial port not open in _read_loop. Requeuing data: {buffer}")
                            except queue.Empty:
                                # Queue became empty between check and get, do nothing.
                                pass
                            except serial.SerialException as se_write:
                                self.logger.error(f"board {self.board}: Serial port write error in _read_loop: {str(se_write)}. Requeuing data: {buffer}")
                            except Exception as e_prio_write:
                                self.logger.error(f"board {self.board}: Error during prioritized outgoing write in _read_loop: {str(e_prio_write)}")
                        # --- END: New logic to prioritize outgoing queue ---

                        try:
                            send_income = True
                            # Queue the board's own (raw) frame, not the merged one written above.
                            income = raw_frame
                            self.last_update = time.time()
                            if prev_income == income:
                                income_count += 1
                                if income_count >= 10:
                                    income_count = 0
                                else:
                                    send_income = False
                            else:
                                if income == bytes(reset):
                                    print(f"board {self.board}: <<<<<< read  {income} reset  # {self.led2text(income)}")
                                elif income == bytes(initialize):
                                    print(f"board {self.board}: <<<<<< read  {income} initialize  # {self.led2text(income)}")
                                else:
                                    print(f"board {self.board}: <<<<<< read  {income}  # {self.led2text(income)}")
                                prev_income = income
                                income_count = 0
                            if send_income:
                                self.incoming_queue.put_nowait(income)
                        except queue.Full:
                            self.logger.error(f"board {self.board}: Warning: Incoming queue full. Dropping line.")

                        in_message = False
                        head = None

                    elif byte in correct:
                        buffer.extend(byte)
                    else:
                        in_message = False
                        head = None

            except Exception as err:
                self.logger.error(f"board {self.board}: Serial port read error: {str(err)}")
                self.reconnect = True

    def _flush_pending_commands(self):
        """Write queued commands to the board immediately as a standalone
        34-byte frame, instead of waiting for the board's next state frame
        to merge into (the former path bounded command latency by the
        board's frame period).

        The base frame is the board's last reported (raw) frame; the
        commanded LED bytes are written over it. Every button byte is
        forced to '0' (same effect as a 'B' ack) because base is a
        snapshot up to one frame period old: re-sending a pressed bit the
        board has already had acked would re-latch a released button as a
        phantom press. A held button is unaffected - the board re-asserts
        the bit itself.

        Runs only on the reader thread, so the ser.write below and the
        merge write in the frame-completion path are serialized by the
        loop structure; no extra lock is needed. If no board frame has
        been seen yet (or the queue drains empty because a frame arrived
        first and merged everything), this falls through and the normal
        merge-on-frame path applies the commands.
        """
        self._write_pending.clear()
        if not self.ser.is_open:
            return
        base = bytes(self.prev_income)
        if len(base) != 34:
            return # no board frame seen yet: merge-on-frame handles it
        merged = bytearray(base)
        while True:
            try:
                data = self.outgoing_queue.get_nowait()
            except queue.Empty:
                break
            if data[0] == 'C': # color command
                merged[data[1]] = data[2][0]
                merged[data[1] + 1] = data[2][1]
                merged[data[1] + 2] = data[2][2]
            elif data[0] == 'B': # button command
                merged[data[1]] = 48
        for btn_idx in BUTTON_BIT_IDX:
            merged[btn_idx] = 48
        if settings.LEDBOARD_DEBUG_ENABLE:
            print(f"board {self.board}: >>>>>> flush {bytes(merged)}  # {self.led2text(bytes(merged))}")
        self.logger_led.info(f"board {self.board}: >>>>>> flush {bytes(merged)}  # {self.led2text(bytes(merged))}")
        self.ser.write(bytes(merged))

    def write(self, data):
        """Queue data to be written asynchronously."""
        self.outgoing_queue.put(data)
        # Wake the reader loop so the command is flushed to the board
        # immediately (as a standalone frame) rather than on the board's
        # next frame boundary.
        self._write_pending.set()

    def read(self, block=True, timeout=None):
        """Read a line from incoming queue."""
        try:
            return self.incoming_queue.get(block=block, timeout=timeout)
        except queue.Empty:
            return None

    def led2text(self, data_orig: bytes, encoding: str = 'utf-8') -> str:
        return led2text(data_orig, encoding, self.logger)

class LEDButton(threading.Thread):
    def __init__(self, devPath, board=1, mqtt_svc=None, log=None, name=''):
        threading.Thread.__init__(self)
        self.devPath = devPath
        self.state = {'alarm':False}

        self.errorCode = 0
        self.errorMsg = ''
        self.pspl = False
        self.stop = False
        self.svr_enable = True
        self.cmd_queue = collections.deque()
        # Set by on_notify so run()'s frame wait is interrupted as soon as a
        # new command is enqueued (the command would otherwise wait until the
        # blocking read returns before being drained and written).
        self._cmd_event = threading.Event()
        self.timeout = 30
        self.lastTime = time.time()
        self.count = 0
        self.device = None
        self.board = board
        self.mqtt_svc = mqtt_svc
        self.logger = log
        self.logger_led = AsyncLoggerFile(f"ledboard_{self.board}", f"ledboard_{self.board}.log")
        self.name = name
        self.status = list(initialize)
        self.idx = {1:1, 2:5, 3:9, 4:13, 5:17, 6:21, 7:25, 8:29}
        # Per-button press latch: set when a press is first reported (and its
        # board state message published), cleared only when the board's own
        # frame reports the button bit back at 0. The board holds the bit at 1
        # from press until our 'B' ack clears its latch, and re-asserts 1
        # while the operator keeps holding the button, so this latch is what
        # keeps a long press from publishing repeated board state messages.
        self.btn_latch = {1: False, 2: False, 3: False, 4: False, 5: False, 6: False, 7: False, 8: False}
        # Per-button publish interval guard: a button's board state message is
        # published at most once per LEDBOARD_BUTTON_TIME seconds, so even a
        # burst of rapid presses cannot flood the server. Updated on every
        # button bit 0 -> 1 edge (press), published or not, so the interval is
        # measured from the latest press.
        self.btntime = {1: time.time(), 2: time.time(), 3: time.time(), 4: time.time(), 5: time.time(), 6: time.time(), 7: time.time(), 8: time.time()}
        self.func = {'Port1':2, 'Port2':6, 'E841':18, 'E842':22, 'RFID1':26, 'RFID2':30, 'Switch1':10, 'Switch2':14}
        self.color = {'Red':[49, 48, 48], 'Green':[48, 49, 48], 'Blue':[48, 48, 49], 'None':[48, 48, 48]}
        # Color name -> LED-state digit for solid (non-blinker) commands.
        self.solid_state = {'None': 0, 'Green': 1, 'Blue': 2, 'Red': 3}
        self.led_idx = {1:'Switch', 2:'RFID', 3:'E84', 4:'Port'}
        self.led_state = {0:'None', 1:'Green', 2:'Blue', 3:'Red', 4:'Flashed Green', 5:'Flashed Blue', 6:'Flashed Red'}
        self.blink_color = {4:'Green', 5:'Blue', 6:'Red'}
        # Color name -> flashed LED-state digit, the inverse of blink_color.
        self.blink_state = {v: k for k, v in self.blink_color.items()}
        self._blink = {}
        self._blink_lock = threading.Lock()
        # Last commanded LED state per (led_name, port_no_led), recorded by
        # set_led (solid commands) and start_blink (flashed digits 4-6) so
        # every command path (AEI LED commands and the RFID/E84 business logic)
        # feeds one record. Key absent means the LED has never been
        # commanded (state 0/None).
        self.applied = {}
        self._applied_lock = threading.Lock()
        # Ports whose LED state code changed but whose LED update board
        # state message is not yet published. Marked by set_led /
        # start_blink (never by blinker toggle writes), drained by run()
        # once a read-back frame from the physical board confirms the
        # applied state, and cleared when the board echoes an all-off
        # reset frame.
        self._dirty_ports = set()

    def led2text(self, data_orig: bytes, encoding: str = 'utf-8') -> str:
        return led2text(data_orig, encoding, self.logger)

    def get_port_states(self, port_no_led):
        """
        Return the 4-digit LED state code for one board-local port, one
        LED-state digit per Port LED in Switch, RFID, E84, Port order.
        Digits never commanded read as 0 (None).
        """
        with self._applied_lock:
            return ''.join(str(self.applied.get((self.led_idx[led_no], port_no_led), 0)) for led_no in (1, 2, 3, 4))

    def _port_no_led(self, port_no):
        """Board-local port number: board 2 ports (3, 4) map to (1, 2)."""
        return port_no - 2 if self.board == 2 else port_no

    def _publish_board_state(self, port_no, code_id):
        """Publish one board state message for global port_no.

        Carries the port's 4-digit LED state code (led_states, see
        get_port_states) alongside code_id. Returns occurred_at so
        button-press handlers can timestamp their debounce record with the
        exact value that was published.
        """
        data = OrderedDict()
        data['port_no'] = port_no
        # LED-traffic type code: 6 in AEI mode (DEVICE_TYPE=1), 4 otherwise.
        data['type'] = 6 if settings.DEVICE_TYPE == 1 else 4
        data['code_id'] = code_id
        data['led_states'] = self.get_port_states(self._port_no_led(port_no))
        data['occurred_at'] = time.time()
        self.mqtt_svc.publish(data)
        return data['occurred_at']

    def _mark_led_dirty(self, port_no_led):
        """Record that port_no_led's LED state code changed and its LED
        update board state message is pending until the board echoes it."""
        with self._applied_lock:
            self._dirty_ports.add(port_no_led)

    def _flush_led_updates(self):
        """Publish one LED update board state message per changed port.

        Called from run() after a read-back frame from the physical board
        was consumed, so each message reports a state the board echoed
        (the merged frame already carries any pending command). One
        message per changed port.
        """
        with self._applied_lock:
            dirty, self._dirty_ports = self._dirty_ports, set()
        for port_no_led in sorted(dirty):
            port_no = port_no_led + 2 if self.board == 2 else port_no_led
            self._publish_board_state(port_no, settings.LEDBOARD_LED)

    def _clear_led_updates(self):
        """Drop pending LED update messages (e.g. all-off reset echoed;
        the reset's initial-status messages already report the state)."""
        with self._applied_lock:
            self._dirty_ports = set()


    def _handle_led_command(self, payload, port_no_led=None):
        """Handle one AEI LED command message (GLOSSARY: LED command
        message). The message's cmd selects the command:

        0 - LED query: publish board state message(s) carrying code_id
            LEDBOARD_QUERY (6). With a port: one message for that port.
            Without a port (query-all, fanned out to every board): one
            message per port this board owns. Responses read the commanded
            state record (get_port_states) immediately.
        1 - set one LED: led_no (1-4) + led_state (0-6) on one port;
            flashed states 4-6 register a blink.
        2 - set whole ports: ports list of {port_no, led_states} with
            led_states the 4-digit LED state code. Every entry for this
            board is validated first; any invalid entry rejects this
            board's whole subset (atomic application per board).

        Messages with a missing or unknown cmd (including the former
        code_id field, renamed to cmd to keep it distinct from the
        unrelated outbound board state and equipment code_id namespaces)
        are logged and ignored.
        """
        cmd = payload.get('cmd')

        if cmd == 0: # LED query
            if port_no_led is None:
                # Query-all: this board answers for its own ports only.
                first = 3 if self.board == 2 else 1
                for port_no in (first, first + 1):
                    if port_no <= settings.LOAD_PORT_NUMBER:
                        self._publish_board_state(port_no, settings.LEDBOARD_QUERY)
            else:
                port_no = port_no_led + 2 if self.board == 2 else port_no_led
                self._publish_board_state(port_no, settings.LEDBOARD_QUERY)
            return

        if cmd == 1: # set one LED
            if 'led_no' not in payload:
                return
            if 'led_state' not in payload:
                return

            if payload['led_no'] not in range(1, 5):
                return
            if payload['led_state'] not in range(0, 7):
                return

            led_name = self.led_idx[payload['led_no']]
            led_state = payload['led_state']
            # set_led / start_blink record the applied state, so
            # GET /api/led/state/all sees the requested state (including
            # flashed digits 4-6) even when the serial write fails.
            if led_state in self.blink_color: # Flashed states: blink the requested color
                self.start_blink(led_name, port_no_led, self.blink_color[led_state])
            else:
                self.set_led(led_name, port_no_led, self.led_state[led_state])
            return

        if cmd == 2: # set whole ports
            entries = payload.get('ports')
            if not isinstance(entries, list) or not entries:
                self.logger.error(f"board {self.board}: led command : cmd=2 without ports list")
                return
            # Validate every entry belonging to this board before applying
            # anything: any invalid entry rejects this board's whole subset.
            first = 3 if self.board == 2 else 1
            validated = []
            for entry in entries:
                try:
                    port_no = entry['port_no']
                    led_states = entry['led_states']
                except (TypeError, KeyError, IndexError):
                    self.logger.error(f"board {self.board}: led command : cmd=2 malformed entry {entry!r}")
                    return
                if not isinstance(port_no, int) or not isinstance(led_states, str):
                    self.logger.error(f"board {self.board}: led command : cmd=2 malformed entry {entry!r}")
                    return
                if port_no not in (first, first + 1) or port_no > settings.LOAD_PORT_NUMBER:
                    continue # another board's port (or out of range): not ours
                if len(led_states) != 4 or any(d not in '0123456' for d in led_states):
                    self.logger.error(f"board {self.board}: led command : cmd=2 invalid led_states {led_states!r} for port_no={port_no}")
                    return
                validated.append((self._port_no_led(port_no), led_states))
            # Apply digit by digit, Switch/RFID/E84/Port order: 0-3 solid,
            # 4-6 blink, matching cmd=1's per-LED semantics.
            for port_no_led, led_states in validated:
                for led_no in range(1, 5):
                    led_state = int(led_states[led_no - 1])
                    led_name = self.led_idx[led_no]
                    if led_state in self.blink_color:
                        self.start_blink(led_name, port_no_led, self.blink_color[led_state])
                    else:
                        self.set_led(led_name, port_no_led, self.led_state[led_state])
            return

        self.logger.info(f"board {self.board}: led command ignored : cmd={cmd!r}")

    def cmd(self, data):
        try:
            data = list(data)
            self.cmd_queue.append(struct.pack('>BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB', *data))
        except Exception as err:
            self.logger.error(f"board {self.board}: {str(err)}")

    def initial_status(self):
        port_no = 3 if self.board == 2 else 1
        self._publish_board_state(port_no, settings.LEDBOARD_INITIAL)
        self._publish_board_state(port_no + 1, settings.LEDBOARD_INITIAL)

    def on_notify(self, data):
        self.cmd_queue.append(data)
        self._cmd_event.set()

    def set_led(self, fname, port_no, color, data=None, from_blinker=False):
        try:
            if not from_blinker:
                # A solid (non-blinker) command overrides any active blink
                # on the same LED/port.
                self.stop_blink(fname, port_no)
                # Record before acting so GET /api/led/state/all sees the
                # requested state even when the serial write below fails.
                # Blinker writes are skipped: the active flash digit (4-6)
                # stays recorded instead of the alternating on/off color.
                with self._applied_lock:
                    self.applied[(fname, port_no)] = self.solid_state[color]
                    # The LED state code changed: its LED update board
                    # state message is pending until the board echoes it.
                    self._dirty_ports.add(port_no)
            data = ['C', self.func[f"{fname}{port_no}"], self.color[color]]
            self.device.write(data)
        except Exception as err:
            self.logger.error(f"board {self.board}: {str(err)}")

    def start_blink(self, fname, port_no_led, color='Green'):
        try:
            with self._blink_lock:
                self._blink[(fname, port_no_led)] = {'color': color, 'on': True}
            # Record the requested flash digit so GET /api/led/state/all
            # reports a blinking LED as its flashed state (4-6).
            with self._applied_lock:
                self.applied[(fname, port_no_led)] = self.blink_state[color]
                # The LED state code changed to a flashed digit: its LED
                # update board state message is pending until the board
                # echoes it. Blinker toggle writes (from_blinker=True)
                # never reach this, so blinking does not re-publish.
                self._dirty_ports.add(port_no_led)
        except Exception as err:
            self.logger.error(f"board {self.board}: {str(err)}")

    def stop_blink(self, fname, port_no_led):
        try:
            with self._blink_lock:
                self._blink.pop((fname, port_no_led), None)
        except Exception as err:
            self.logger.error(f"board {self.board}: {str(err)}")

    def _blink_tick(self):
        try:
            with self._blink_lock:
                leds = list(self._blink.items())
            for key, state in leds:
                with self._blink_lock:
                    current = self._blink.get(key)
                    if current is not state:
                        continue
                fname, port_no_led = key
                self.set_led(fname, port_no_led, state['color'] if state['on'] else 'None', from_blinker=True)
                with self._blink_lock:
                    current = self._blink.get(key)
                    if current is state:
                        current['on'] = not current['on']
        except Exception as err:
            self.logger.error(f"board {self.board}: blink error {str(err)}")

    def _blink_loop(self):
        while not self.stop:
            time.sleep(0.5)
            self._blink_tick()

    def data_process(self, payload):
        try:
            # AEI LED command without a top-level port_no (query-all cmd=0,
            # multi-port set cmd=2): _route_to_device fanned it out to every
            # board, so bypass the board-local port filter below and let
            # _handle_led_command apply only this board's own ports. LED
            # commands are an AEI-mode construct: the operating mode, not a
            # payload property, selects this path (see ADR 0002).
            if settings.DEVICE_TYPE == 1 and 'port_no' not in payload:
                self._handle_led_command(payload)
                return True

            port_no = payload['port_no']

            if self.board == 1:
                if port_no > 2:
                    return
                port_no_led = port_no
            else: # self.board == 2
                if port_no < 3:
                    return
                port_no_led = port_no - 2

            if settings.DEVICE_TYPE == 1:
                self._handle_led_command(payload, port_no_led)

            # except Exception as err:
            #     self.logger.error(f"device : data_process : {str(err)}")
            #     return False
            return True

            if payload['type'] == 2: # RFID sense/change
                if payload['mode'] == 2:
                    self.set_led('Switch', port_no_led, 'Blue')
                    if 'LRC' in payload:
                        if payload['LRC']:
                            self.set_led('Port', port_no_led, 'Green')
                        else:
                            self.set_led('Port', port_no_led, 'Red')
                        return
                    if 'WIP' in payload:
                        if payload['WIP']:
                            self.set_led('E84', port_no_led, 'Green')
                        else:
                            self.set_led('E84', port_no_led, 'Red')
                        return

                    if payload['code_id'] == 128:
                        self.set_led('RFID', port_no_led, 'Red')
                    #[2025-05-27 01:09:50,461] mqtt : on_message topic=IPC, qos=2, data=b'{"device_id": "BEBLO16", "port_id": "2", "port_no": 2, "dual_port": 0, "mode": 2, "carrier_id": "211C83183", "type": 2, "stream": -1, "function": -1, "code_id": 0, "sub_id": 1, "msg_text": "ps sensor 1, place rfid", "status": "", "occurred_at": 1748275790.367923}'
                    elif payload['code_id'] == 0 and payload['sub_id'] == 1 and "place rfid" in payload['msg_text']:
                        self.set_led('Port', port_no_led, 'None')
                        self.set_led('E84', port_no_led, 'None')
                        self.set_led('RFID', port_no_led, 'Green')
                        print('###### 2-2-1')
                    #[2025-05-27 03:45:21,749] [INFO] [SYSTEM] [SYSTEM]: mqtt : on_message topic=IPC, qos=2, data=b'{"device_id": "BEBLO16", "port_id": "1", "port_no": 1, "dual_port": 0, "mode": 2, "carrier_id": "225C85056", "type": 2, "stream": -1, "function": -1, "code_id": 0, "sub_id": 0, "msg_text": "ps sensor 0, remove rfid", "status": "", "occurred_at": 1748285121.6867406}'
                    elif payload['code_id'] == 0 and payload['sub_id'] == 0 and "remove rfid" in payload['msg_text'] and payload['prev_carrier_id'] != '' and payload['carrier_id'] == '':
                        self.set_led('Port', port_no_led, 'None')
                        self.set_led('E84', port_no_led, 'None')
                        self.set_led('RFID', port_no_led, 'None')
                        print('###### 2-2-2')
                    else:
                        self.set_led('RFID', port_no_led, 'None')
                        print('###### 2-2-3')

                elif payload['mode'] == 1:
                    if payload['carrier_id'] != '':
                        self.set_led('RFID', port_no_led, 'Green')
                    else:
                        self.set_led('RFID', port_no_led, 'None')
                    self.set_led('Switch', port_no_led, 'Green')
                    print('###### 2-1')
                else:
                    self.set_led('RFID', port_no_led, 'None')
                    self.set_led('Switch', port_no_led, 'None')
                    print('###### 2-0')

                if payload['eqp_state'] == 1: # Alarm
                    self.set_led('Port', port_no_led, 'Red')
                return

            elif payload['type'] == 3: # Equipment message
                if payload['process_state'] == 1:
                    self.set_led('Port', port_no_led, 'Blue')
                elif payload['process_state'] == 2:
                    self.start_blink('Port', port_no_led)
                elif payload['port_state'] == 128 or payload['code_id'] == 128 or len(payload['alarm_text']) > 0 or payload['eqp_state'] == 1: # Alarm
                    self.set_led('Port', port_no_led, 'Red')
                    print('###### 0-3-128-0')

                else:
                    if payload['mode'] == 1:
                        self.set_led('Port', port_no_led, 'Green')
                    else:
                        self.set_led('Port', port_no_led, 'None')
                    print('###### 0-3-0-0')
                return

            elif payload['type'] == 4: # LEDBoard message
                if payload['stream'] == 6 and payload['function'] == 11 and payload['code_id'] == 0 and payload['sub_id'] == 0 :
                    if payload['mode'] == 1: # Auto:1
                        self.set_led('Port', port_no_led, 'Green')
                        self.set_led('E84', port_no_led, 'Green')
                        self.set_led('RFID', port_no_led, 'None')
                        self.set_led('Switch', port_no_led, 'Green')
                        print('###### 0-4-611-00-0')
                    elif payload['mode'] == 2: # Manual:2
                        self.set_led('Port', port_no_led, 'None')
                        self.set_led('E84', port_no_led, 'None')
                        self.set_led('RFID', port_no_led, 'None')
                        self.set_led('Switch', port_no_led, 'Blue')
                        print('###### 0-4-611-00-1')
                    else:
                        self.set_led('Port', port_no_led, 'None')
                        self.set_led('E84', port_no_led, 'None')
                        self.set_led('RFID', port_no_led, 'None')
                        self.set_led('Switch', port_no_led, 'None')
                        print('###### 0-4-611-00-2')

            else: # payload['type'] != 2

                # [2025-05-27 02:00:33,001] mqtt : on_message topic=IPC, qos=2, data=b'{"device_id": "BEBLO16", "port_no": 1, "port_id": "LP1", "port_state": 1, "carrier_id": "", "dual_port": 0, "mode": 1, "load": 1, "alarm_id": 0, "alarm_text": "", "type": 0, "stream": -1, "function": -1, "code_id": 32771, "sub_id": 1, "msg_text": "Change to Auto", "status": "{\\"P\\": 0, \\"I\\": 0, \\"O\\": 128, \\"G\\": 0, \\"E\\": 193}", "occurred_at": 1748278832.938678}'
                if payload['code_id'] == 32771 and payload['sub_id'] == 1: # Change to Auto 0x8003 0001
                    self.set_led('Port', port_no_led, 'None')
                    self.set_led('E84', port_no_led, 'None')
                    self.set_led('RFID', port_no_led, 'None')
                    self.set_led('Switch', port_no_led, 'Green')
                    print('###### 0-1')
                # [2025-05-27 02:00:40,623] mqtt : on_message topic=IPC, qos=2, data=b'{"device_id": "BEBLO16", "port_no": 1, "port_id": "LP1", "port_state": 1, "carrier_id": "", "dual_port": 0, "mode": 2, "load": 1, "alarm_id": 0, "alarm_text": "", "type": 0, "stream": -1, "function": -1, "code_id": 32771, "sub_id": 0, "msg_text": "Change to Manual", "status": "{\\"P\\": 0, \\"I\\": 0, \\"O\\": 192, \\"G\\": 0, \\"E\\": 193}", "occurred_at": 1748278840.514376}'
                elif payload['code_id'] == 32771 and payload['sub_id'] == 0: # Change to Manual 0x8003 0000
                    self.set_led('Port', port_no_led, 'None')
                    self.set_led('E84', port_no_led, 'None')
                    self.set_led('RFID', port_no_led, 'None')
                    self.set_led('Switch', port_no_led, 'Blue')
                    print('###### 0-0')
                    return
                elif payload['code_id'] == 25 or payload['code_id'] == 260: # 0x0019 0x0104
                    return
                
                if payload['mode'] == 1 and (payload['port_state'] == 1 or payload['port_state'] == 2 or payload['port_state'] == 5 or payload['port_state'] == 6 or payload['port_state'] == 20 or payload['port_state'] == 21 or payload['port_state'] == 24 or payload['port_state'] == 25): # 0:Idle, 1:Ready to Load, 2:Ready to Unload, 3:Load Start, 4:Unload Start, 5:Load Complete, 6:Unload Complete, 7:Auto Recover, Loading, Unloading, Complete, Idle can use for Port Ready, E84 state
                    self.set_led('Port', port_no_led, 'Green')
                    self.set_led('E84', port_no_led, 'Green')
                    print('###### 0-1256')
                elif payload['mode'] == 1 and (payload['port_state'] == 3 or payload['port_state'] == 4 or payload['port_state'] == 22 or payload['port_state'] == 23): # 3:Loading, 4:Unloading
                    self.set_led('Port', port_no_led, 'Green')
                    self.set_led('E84', port_no_led, 'Blue')
                    print('###### 0-34')
                else:
                    self.set_led('Port', port_no_led, 'None')
                    self.set_led('E84', port_no_led, 'None')
                    print('###### 0-not 123456')

                if payload['port_state'] == 128 or payload['code_id'] == 128 or len(payload['alarm_text']) > 0 or payload['eqp_state'] == 1: # Alarm
                    self.set_led('Port', port_no_led, 'Red')
                    print('###### 0-128-0')

                if payload['type'] == 0 and payload['stream'] == 6 and payload['function'] == 11:
                    if payload['mode'] == 1: # Auto:1, Manual:2
                        self.set_led('Switch', port_no_led, 'Green')
                        print('###### 0-611-0')
                    elif payload['mode'] == 2:
                        self.set_led('Switch', port_no_led, 'Blue')
                        print('###### 0-611-1')
                    else:
                        self.set_led('Switch', port_no_led, 'None')
                        print('###### 0-611-2')
                else:
                    if payload['mode'] == 1: # Auto:1, Manual:2
                        self.set_led('Switch', port_no_led, 'Green')
                        print('###### 0-611-3')
                    elif payload['mode'] == 2:
                        self.set_led('Switch', port_no_led, 'Blue')
                        print('###### 0-611-4')
                    else:
                        self.set_led('Switch', port_no_led, 'None')
                        print('###### 0-611-5')

        except Exception as err:
            self.logger.error(f"device : data_process : {str(err)}")
            return False
    
        return True
    
    def send_event(self, server=False, code=0, subcode=0, msg_text=None, board=1):
        try:
            data = OrderedDict()

            if server:
                data['Server'] = True
            data['device_id'] = settings.DEVICE_ID
            data['board_id'] = board
            # LED-traffic type code: 6 in AEI mode (DEVICE_TYPE=1), 4 otherwise.
            data['type'] = 6 if settings.DEVICE_TYPE == 1 else 4
            data['code_id'] = code
            data['sub_id'] = subcode
            data['msg_text'] = msg_text
            data['occurred_at'] = time.time()
            data['version'] = f"{settings.SW_VERSION}"
            self.mqtt_svc.publish(data)

        except Exception as err:
            self.logger.error(str(err))

    def stop_and_wait(self, timeout=None):
        # Mirrors MQTTSvc.stop_and_wait: flag the loop, wait for it to exit,
        # then close the underlying serial handler (reader thread + port).
        if threading.current_thread() is not self:
            self.stop = True
            if self.is_alive():
                self.join(timeout=timeout)
                if timeout is not None and self.is_alive():
                    self.logger.warning(f"board {self.board}: thread did not exit within {timeout}s during stop_and_wait")
        else:
            self.stop = True
        if self.device is not None:
            try:
                self.device.stop()
            except Exception as err:
                self.logger.error(f"board {self.board}: serial stop error : {err}")

    def _process_button(self, res, btn_no, port_no, code_id):
        """Handle one button bit from the board's raw frame.

        The board sets the button bit to 1 on a press and keeps it at 1; it
        never reports the release itself. Our 'B' ack clears the board's
        latch, and while the operator keeps holding the button the board
        raises the bit back to 1 on its own. So every report of 1 is acked,
        but the board state message (code_id) is published at most once per
        press (latched until the board's own frame reports the bit back at 0,
        which happens only after the ack cleared the latch and the button is
        physically released) and at most once per LEDBOARD_BUTTON_TIME
        seconds, counted from the button's latest 0 -> 1 edge: btntime is
        updated on every press edge, published or not.
        """
        idx = self.idx[btn_no]
        if res[idx] == 49:
            self.device.write(['B', idx])
            if self.status[idx] == 48:
                # 0 -> 1 edge: a fresh press. Record it whether or not it
                # publishes, so the interval is measured from the latest press.
                now = time.time()
                last = self.btntime[btn_no]
                self.btntime[btn_no] = now
                if not self.btn_latch[btn_no] and now - last > settings.LEDBOARD_BUTTON_TIME:
                    self._publish_board_state(port_no, code_id)
                    self.btn_latch[btn_no] = True
        elif self.btn_latch[btn_no]:
            self.btn_latch[btn_no] = False

    def run(self):

        try:
            self.device = SerialPortHandler(port=self.devPath, board=self.board, controller=self, logger=self.logger, logger_led=self.logger_led)
            self.device.start()

        except Exception as err:
            self.logger.error(str(err))

        self.initial_status()

        blink_thread = threading.Thread(target=self._blink_loop, daemon=True)
        blink_thread.start()

        while not self.stop:
            # max_gap covers the None-device recovery path (sleep 5 + construct
            # sleep 2), the reconnect branch (stop + construct + sleep 2) and
            # the failure backoff (sleep 1) when the port is missing.
            gyro_watchdog.touch(f"LEDButton-board{self.board}", max_gap=30)
            try:
                if not self.device:
                    if self.stop:
                        break
                    self.send_event(True, 128, 2, 'reconnect device', self.board)
                    self.logger.warning(f"board {self.board}, device is None. reconnect device")
                    time.sleep(5)
                    self.device = SerialPortHandler(port=self.devPath, board=self.board, controller=self, logger=self.logger, logger_led=self.logger_led)
                    self.device.start()
                    time.sleep(3)
                    self.initial_status()
                    continue

                # A command may arrive while the wait below blocks: clear
                # the wake event before draining, so anything enqueued
                # afterwards re-arms it (on_notify sets it after appending).
                self._cmd_event.clear()

                # device write
                while self.cmd_queue :
                    if not self.device.ser.is_open:
                        break
                    data = self.cmd_queue.popleft()
                    if self.svr_enable :
                        self.data_process(data)

                if self.device.reconnect:
                    if self.stop:
                        break
                    self.send_event(True, 128, 2, 'reconnect device', self.board)
                    self.logger.warning(f"board {self.board} reconnect device")
                    self.device.stop()
                    self.device = SerialPortHandler(port=self.devPath, board=self.board, controller=self, logger=self.logger, logger_led=self.logger_led)
                    self.device.start()
                    self.initial_status()
                    continue

                # Wait for the board's next frame, but wake immediately when
                # a new command is enqueued (on_notify sets _cmd_event), so a
                # command never waits out the whole read timeout before it is
                # drained and flushed to the board. Short slices keep the
                # drain responsive; idle cost is one cheap queue.get per
                # slice.
                buf = None
                while buf is None and not self._cmd_event.is_set():
                    buf = self.device.read(timeout=0.05)

                if buf is None:
                    continue

                if len(buf) != 34:
                    self.logger.info(f"board {self.board}, Warning : read length != 34, buf : {buf}")
                    continue

                # check data
                self.count = 0
                self.lastTime = time.time()
                if self.errorCode == 7777:
                    self.state['alarm'] = False
                    self.errorCode = 0
                    self.errorMsg = ''

                res = list(buf)
                if settings.LEDBOARD_DEBUG_ENABLE:
                    self.logger_led.info(f"board {self.board}: read {buf}  # {self.led2text(buf)}")

                if res != self.status:
                    self.logger_led.info(f"board {self.board}: #### prev {bytes(self.status)}  # {self.led2text(bytes(self.status))}")
                    self.logger_led.info(f"board {self.board}: #### new  {buf}  # {self.led2text(buf)}")
                    self.logger.info(f"board {self.board}: #### prev {bytes(self.status)}  # {self.led2text(bytes(self.status))}")
                    self.logger.info(f"board {self.board}: #### new  {buf}  # {self.led2text(buf)}")

                if (res[0] == 67 and res[33] == 66) or \
                   (res[0] == 65 and \
                    res[33] == 66 and \
                    res[2] == 48 and res[3] == 48 and res[4] == 48 and \
                    res[6] == 48 and res[7] == 48 and res[8] == 48 and \
                    res[10] == 48 and res[11] == 48 and res[12] == 48 and \
                    res[14] == 48 and res[15] == 48 and res[16] == 48 and \
                    res[18] == 48 and res[19] == 48 and res[20] == 48 and \
                    res[22] == 48 and res[23] == 48 and res[24] == 48 and \
                    res[26] == 48 and res[27] == 48 and res[28] == 48 and \
                    res[30] == 48 and res[31] == 48 and res[32] == 48):

                    port_no = 3 if self.board == 2 else 1
                    self._publish_board_state(port_no, settings.LEDBOARD_INITIAL)
                    self._publish_board_state(port_no + 1, settings.LEDBOARD_INITIAL)
                    # The board reset: drop pending LED updates, the
                    # initial-status messages above already report both
                    # ports as all-off.
                    self._clear_led_updates()
                    # The reset frame reports every button bit as 0: no press
                    # is pending, so no button may stay latched.
                    self.btn_latch = dict.fromkeys(self.btn_latch, False)

                    if res[1] == 48 and res[5] == 48 and res[9] == 48 and res[13] == 48 and \
                        res[17] == 48 and res[21] == 48 and res[25] == 48 and res[29] == 48 :
                        self.status = res[:]
                        time.sleep(1)
                        continue

                port_no = 3 if self.board == 2 else 1
                self._process_button(res, 1, port_no, settings.LEDBOARD_RESET)
                self._process_button(res, 2, port_no + 1, settings.LEDBOARD_RESET)
                self._process_button(res, 3, port_no, settings.LEDBOARD_MODE)
                self._process_button(res, 4, port_no + 1, settings.LEDBOARD_MODE)
                self._process_button(res, 5, port_no, settings.LEDBOARD_E84)
                self._process_button(res, 6, port_no + 1, settings.LEDBOARD_E84)
                self._process_button(res, 7, port_no, settings.LEDBOARD_RFID)
                self._process_button(res, 8, port_no + 1, settings.LEDBOARD_RFID)

                self.status = res[:]

                # Echo confirmed: publish one LED update per port whose
                # LED state code changed since the last published update.
                self._flush_led_updates()

            except Exception as err:
                self.logger.error(f"board {self.board}: error={str(err)}")
                self.send_event(True, 128, 1, 'could not open port', self.board)
                time.sleep(settings.LEDBOARD_RECONNECT_DELAY)

        gyro_watchdog.unregister(f"LEDButton-board{self.board}")


if __name__ == "__main__":
    device = LEDButton(DEFAULT_PORT)
    device.daemon = True
    device.start()

    stop = False
    time.sleep(1)

    while not stop:
        tmp = input('input:')
        tmp = str(tmp)
        if tmp == '11':
            device.cmd(B1Red)
        elif tmp == '12':
            device.cmd(B1Green)
        elif tmp == '13':
            device.cmd(B1Blue)
        elif tmp == '21':
            device.cmd(B2Red)
        elif tmp == '22':
            device.cmd(B2Green)
        elif tmp == '23':
            device.cmd(B2Blue)
        elif tmp == '31':
            device.cmd(B3Red)
        elif tmp == '32':
            device.cmd(B3Green)
        elif tmp == '33':
            device.cmd(B3Blue)
        elif tmp == '41':
            device.cmd(B4Red)
        elif tmp == '42':
            device.cmd(B4Green)
        elif tmp == '43':
            device.cmd(B4Blue)
        elif tmp == '51':
            device.cmd(B5Red)
        elif tmp == '52':
            device.cmd(B5Green)
        elif tmp == '53':
            device.cmd(B5Blue)
        elif tmp == '61':
            device.cmd(B6Red)
        elif tmp == '62':
            device.cmd(B6Green)
        elif tmp == '63':
            device.cmd(B6Blue)
        elif tmp == '71':
            device.cmd(B7Red)
        elif tmp == '72':
            device.cmd(B7Green)
        elif tmp == '73':
            device.cmd(B7Blue)
        elif tmp == '81':
            device.cmd(B8Red)
        elif tmp == '82':
            device.cmd(B8Green)
        elif tmp == '83':
            device.cmd(B8Blue)
        elif tmp == 'q':
            break
        time.sleep(1)
	
