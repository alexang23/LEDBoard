from threading import Thread
from time import sleep

import sys
import traceback
from config import settings

from mqtt_svc2 import MQTTSvc

if settings.DEVICE_TYPE == 1:
    # device_io is platform-aware: its default serial port string follows
    # sys.platform, mirroring Controller._dev_path, which maps COM numbers
    # to /dev/ttyUSB* / ttyS* paths.
    from device_io import LEDButton
else:
    from device2 import LEDButton

import gyro_watchdog
from global_log import LoggerFile

# Startup / retry / shutdown are slow phases (2x stop_and_wait(15), cleanup +
# backoff); the steady-state poll runs every 0.2s and gets a tighter gap.
CONTROLLER_WATCHDOG_MAX_GAP = 60
CONTROLLER_WATCHDOG_STEADY_MAX_GAP = 30
# The watchdog monitor thread is shared by all modules: start it as long as
# at least one module's heartbeat is enabled.
WATCHDOG_ANY_ENABLE = (
    settings.WATCHDOG_CONTROLLER_ENABLE
    or settings.WATCHDOG_DEVICE_ENABLE
    or settings.WATCHDOG_MQTT_ENABLE
)


class Controller(Thread):
    def __init__(self, logger, sio = None) -> None:
        Thread.__init__(self)
        self.stop = False
        self.tsc_logger = logger
        self.logger_watchdog = LoggerFile("app_thread", "app_thread.log")
        # self.sender = sender
        self.alarms = {}
        self.loadport = {}
        self.device_id = settings.DEVICE_ID
        self.log_preserve = 30
        self.mqtt_svc = None
        self.device = None
        self.device2 = None

    @staticmethod
    def _dev_path(com, com_type):
        if sys.platform == 'win32':
            return f'COM{com}'
        if com_type == 1:
            return f'/dev/ttyUSB{com-1}'
        return f'/dev/ttyS{com-1}'

    def run(self):

        # Own the watchdog lifecycle: the monitor must not depend on any
        # managed service (MQTTSvc) having started, and its CRITICAL output
        # goes to a dedicated log. start_watchdog is idempotent.
        if WATCHDOG_ANY_ENABLE:
            gyro_watchdog.start_watchdog(self.logger_watchdog)
        # Heartbeat as early as possible so a stall during the startup phase
        # is still caught.
        if settings.WATCHDOG_CONTROLLER_ENABLE:
            gyro_watchdog.touch("Controller", max_gap=CONTROLLER_WATCHDOG_MAX_GAP)
        while not self.stop:
            if settings.WATCHDOG_CONTROLLER_ENABLE:
                gyro_watchdog.touch("Controller", max_gap=CONTROLLER_WATCHDOG_MAX_GAP)
            try:
                # Construct devices before starting MQTTSvc: incoming messages
                # are routed via controller.device/device2 (_route_to_device),
                # which has no None guard, so the MQTT thread must not run
                # while those attributes are still None.
                self.device = LEDButton(devPath=self._dev_path(settings.LEDBOARD_COM, settings.LEDBOARD_COM_TYPE), board=1, mqtt_svc=None, log=self.tsc_logger)
                if settings.LEDBOARD2_ENABLE:
                    self.device2 = LEDButton(devPath=self._dev_path(settings.LEDBOARD2_COM, settings.LEDBOARD2_COM_TYPE), board=2, mqtt_svc=None, log=self.tsc_logger)
                self.mqtt_svc = MQTTSvc(self, self.tsc_logger)
                self.device.mqtt_svc = self.mqtt_svc
                if settings.LEDBOARD2_ENABLE:
                    self.device2.mqtt_svc = self.mqtt_svc
                self.mqtt_svc.start()
                self.device.daemon = True
                self.device.start()
                self.tsc_logger.info('Controller Starting')
                if settings.LEDBOARD2_ENABLE:
                    self.device2.daemon = True
                    self.device2.start()
                    self.tsc_logger.info('Controller2 Starting')
                
                while not self.stop:
                    try:
                        if settings.WATCHDOG_CONTROLLER_ENABLE:
                            gyro_watchdog.touch("Controller", max_gap=CONTROLLER_WATCHDOG_STEADY_MAX_GAP)
                        sleep(0.2)
                    except KeyboardInterrupt:
                        self.tsc_logger.warning('IPC killed by user')
                        self.stop = True
                        gyro_watchdog.unregister("Controller")
                    except Exception:
                        self.tsc_logger.error(traceback.format_exc())
                        pass

                self.tsc_logger.warning('IPC Stopping')
                # shutdown is a slow phase: re-widen the gap before the
                # bounded stop_and_wait calls
                if settings.WATCHDOG_CONTROLLER_ENABLE:
                    gyro_watchdog.touch("Controller", max_gap=CONTROLLER_WATCHDOG_MAX_GAP)
                if self.device:
                    self.device.stop_and_wait(timeout=15)
                if self.device2:
                    self.device2.stop_and_wait(timeout=15)
                if self.mqtt_svc:
                    self.mqtt_svc.stop = True
                self.tsc_logger.warning('IPC Stopped')
            except Exception:
                # Startup failure: clean up what was built and retry after a
                # short backoff. This used to set self.stop = True, which made
                # the outer while run at most once - a single transient failure
                # at boot killed the controller until manual restart.
                # NOTE: bare except was widened to Exception so that a
                # retry-forever loop cannot swallow SystemExit/GeneratorExit.
                self.tsc_logger.error(traceback.format_exc())
                if self.device:
                    self.device.stop_and_wait(timeout=15)
                    self.device = None
                if self.device2:
                    self.device2.stop_and_wait(timeout=15)
                    self.device2 = None
                if self.mqtt_svc:
                    self.mqtt_svc.stop = True
                    self.mqtt_svc = None
                # heartbeat before the backoff sleep so the retry path is covered
                if settings.WATCHDOG_CONTROLLER_ENABLE:
                    gyro_watchdog.touch("Controller", max_gap=CONTROLLER_WATCHDOG_MAX_GAP)
                sleep(5)

        gyro_watchdog.unregister("Controller")
                
                
                