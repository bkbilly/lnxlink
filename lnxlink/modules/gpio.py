"""Control and monitor Raspberry Pi GPIO pins"""
import os
from threading import Lock, Timer

from lnxlink.modules.scripts.helpers import import_install_package


class GpioHandle:
    """Handle Raspberry PI GPIO inputs (with glitch filtering) and outputs."""

    def __init__(self, lib_gpio, pin, callback, setup="input"):
        self.lib_gpio = lib_gpio
        self.pin = pin
        self.callback = callback
        self.setup = setup

        # Delay for input glitch filtering (seconds)
        self.delay = 0.15
        self.lock = Lock()
        self.timer = None
        self._timer_gen = 0
        self.last_reported_state = None

        if self.setup == "input":
            self.lib_gpio.setup(
                self.pin,
                self.lib_gpio.IN,
                pull_up_down=self.lib_gpio.PUD_UP,
            )
            self.last_reported_state = self.lib_gpio.input(self.pin)
            self.callback(self.pin, self.last_reported_state, self.setup)

            self.lib_gpio.add_event_detect(
                self.pin,
                self.lib_gpio.BOTH,
                callback=self.edge_detected,
            )

        elif self.setup == "output":
            # Establish the initial baseline state and report it immediately upon boot
            self.last_reported_state = (
                1 if self.lib_gpio.gpio_function(self.pin) == self.lib_gpio.OUT else 0
            )
            self.callback(self.pin, self.last_reported_state, self.setup)

    def _schedule_verification_locked(self, current_state):
        """Schedules debounced verification or updates state immediately. Must hold self.lock."""
        self._timer_gen += 1
        if self.delay > 0:
            timer = Timer(self.delay, self.verify_and_trigger, args=[self._timer_gen])
            timer.daemon = True
            self.timer = timer
            timer.start()
            return None
        self.last_reported_state = current_state
        return current_state

    def edge_detected(self, channel):
        """Cancels active timers and starts a new verification countdown upon a GPIO edge."""
        state_to_report = None
        with self.lock:
            if self.timer is not None:
                self.timer.cancel()
                self.timer = None

            current_state = self.lib_gpio.input(self.pin)
            if current_state == self.last_reported_state:
                self._timer_gen += 1
                return

            state_to_report = self._schedule_verification_locked(current_state)

        if state_to_report is not None:
            self.callback(self.pin, state_to_report, self.setup)

    def verify_and_trigger(self, timer_gen):
        """Verifies GPIO state after a delay and triggers the external callback."""
        state_to_report = None
        with self.lock:
            if timer_gen != self._timer_gen:
                return
            self.timer = None

            current_state = self.lib_gpio.input(self.pin)
            if current_state != self.last_reported_state:
                self.last_reported_state = current_state
                state_to_report = current_state

        if state_to_report is not None:
            self.callback(self.pin, state_to_report, self.setup)

    def sync_state(self):
        """Reconciles reported state with actual hardware pin state if an edge was missed."""
        state_to_report = None
        with self.lock:
            if self.setup == "input":
                if self.timer is not None:
                    return
                current_state = self.lib_gpio.input(self.pin)
                if current_state == self.last_reported_state:
                    return
                state_to_report = self._schedule_verification_locked(current_state)
            elif self.setup == "output":
                current_state = (
                    1
                    if self.lib_gpio.gpio_function(self.pin) == self.lib_gpio.OUT
                    else 0
                )
                if current_state == self.last_reported_state:
                    return
                self.last_reported_state = current_state
                state_to_report = current_state

        if state_to_report is not None:
            self.callback(self.pin, state_to_report, self.setup)

    def set_state(self, command):
        """Changes the output pin state and triggers the callback."""
        state_to_report = None
        with self.lock:
            if self.setup != "output":
                return

            cmd = command.lower()
            if cmd == "on":
                self.lib_gpio.setup(self.pin, self.lib_gpio.OUT)
                self.lib_gpio.output(self.pin, self.lib_gpio.HIGH)
                self.last_reported_state = 1
                state_to_report = 1
            elif cmd == "off":
                self.lib_gpio.setup(self.pin, self.lib_gpio.OUT)
                self.lib_gpio.output(self.pin, self.lib_gpio.LOW)
                self.lib_gpio.setup(self.pin, self.lib_gpio.IN)
                self.last_reported_state = 0
                state_to_report = 0

        if state_to_report is not None:
            self.callback(self.pin, state_to_report, self.setup)


class Addon:
    """Addon module"""

    def __init__(self, lnxlink):
        """Setup addon"""
        self.name = "gpio"
        self.lnxlink = lnxlink
        self.gpio_results = {}
        self.started = False
        self.handles = {}

        if not self._is_raspberry():
            raise SystemError("Not supported non Raspberry PI devices")
        self.lnxlink.add_settings(
            "gpio",
            {
                "inputs": [],
                "outputs": [],
            },
        )
        self.lib_gpio = import_install_package("RPi.GPIO")
        self.lib_gpio.GPIO.setmode(self.lib_gpio.GPIO.BCM)

    def get_info(self):
        """Starts only once the GPIO class for each pin and reconciles state periodically"""
        if self._is_raspberry():
            if not self.started:
                self.started = True

                for device in self.lnxlink.config["settings"]["gpio"]["inputs"]:
                    pin = device["pin"]
                    self.handles[pin] = GpioHandle(
                        self.lib_gpio.GPIO, pin, self.pin_callback, "input"
                    )

                for device in self.lnxlink.config["settings"]["gpio"]["outputs"]:
                    pin = device["pin"]
                    self.handles[pin] = GpioHandle(
                        self.lib_gpio.GPIO, pin, self.pin_callback, "output"
                    )
            else:
                for handle in self.handles.values():
                    handle.sync_state()
        return self.gpio_results.copy()

    def pin_callback(self, pin, pinvalue, pintype):
        """Sends the data to the MQTT broker asyncronous"""
        value = "ON" if pinvalue == 1 else "OFF"

        filter_input_gpio = list(
            filter(
                lambda pins: pins["pin"] == pin,
                self.lnxlink.config["settings"]["gpio"]["inputs"],
            )
        )
        filter_output_gpio = list(
            filter(
                lambda pins: pins["pin"] == pin,
                self.lnxlink.config["settings"]["gpio"]["outputs"],
            )
        )
        filter_gpio = filter_input_gpio + filter_output_gpio
        self.gpio_results[f"{pintype}_{filter_gpio[0]['name']}"] = value
        self.lnxlink.run_module(self.name, self.gpio_results.copy())

    def _is_raspberry(self):
        model = ""
        if os.path.exists("/proc/device-tree/model"):
            with open("/proc/device-tree/model", encoding="UTF-8") as f:
                model = f.read()
        if "raspberry" in model.lower():
            return True
        return False

    def exposed_controls(self):
        """Exposes to home assistant"""
        if not self._is_raspberry():
            return {}
        discovery_info = {}
        for device in self.lnxlink.config["settings"]["gpio"]["inputs"]:
            discovery_info[f"GPIO {device['name']}"] = {
                "type": "binary_sensor",
                "value_template": f"{{{{ value_json.get('input_{device['name']}') }}}}",
                "device_class": device.get("device_class", "None"),
            }
        for device in self.lnxlink.config["settings"]["gpio"]["outputs"]:
            discovery_info[f"GPIO {device['name']}"] = {
                "type": "switch",
                "value_template": f"{{{{ value_json.get('output_{device['name']}') }}}}",
                "icon": device.get("device_class", "mdi:bullhorn"),
            }
        return discovery_info

    def start_control(self, topic, data):
        """Control system"""
        outputs = self.lnxlink.config["settings"]["gpio"]["outputs"]
        outputs = {
            item["name"].lower().replace(" ", "_"): item["pin"] for item in outputs
        }

        out_key = topic[1].replace("gpio_", "")

        if out_key in outputs:
            pin = outputs[out_key]
            if pin in self.handles:
                self.handles[pin].set_state(data)
