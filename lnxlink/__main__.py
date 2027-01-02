#!/usr/bin/env python3
"""Start the LNXlink service"""
# pylint: disable=import-outside-toplevel

import argparse
import copy
import inspect
import json
import logging
import os
import platform
import sys
import threading
import time
import traceback
from collections import OrderedDict

from lnxlink.modules.scripts import helpers

version, path = helpers.get_version()
logger = logging.getLogger("lnxlink")


class UniqueQueue:
    """
    A queue that coalesces named items by default, with a maximum size limit.
    Non-coalescing items keep their original names when yielded.
    When full, the oldest item is discarded to make room.
    """

    def __init__(self, max_size=200):
        """Initializes the UniqueQueue"""
        self.queue = OrderedDict()
        self.max_size = max_size
        self._lock = threading.Lock()
        self._condition = threading.Condition(self._lock)
        self._sequence = 0

    def __repr__(self):
        """Returns a string representation of the queue."""
        return f"<{self.__class__.__name__} queue: {repr(self.queue)}>"

    def __iter__(self):
        """Returns an iterator that yields and removes items from the queue in FIFO order"""
        with self._condition:
            remaining = len(self.queue)
        for _ in range(remaining):
            with self._condition:
                if not self.queue:
                    break
                _, item = self.queue.popitem(last=False)
            name, value, retain, force_publish = item
            yield name, (value, retain, force_publish)

    def add_item(self, name, value, retain=True, force_publish=False, **kwargs):
        """Add an item, replacing its named predecessor unless coalescing is off."""
        coalesce = kwargs.get("coalesce", True)
        with self._condition:
            key = name
            if not coalesce:
                self._sequence += 1
                key = (name, self._sequence)
            if key in self.queue:
                del self.queue[key]
            elif len(self.queue) >= self.max_size:
                self.queue.popitem(last=False)
            self.queue[key] = (name, value, retain, force_publish)
            self._condition.notify()

    def get_item(self, timeout=None):
        """Retrieves and removes the next item from the queue (FIFO)"""
        with self._condition:
            if not self.queue and timeout is not None:
                self._condition.wait(timeout=timeout)
            if self.queue:
                _, item = self.queue.popitem(last=False)
                name, value, retain, force_publish = item
                return name, (value, retain, force_publish)
        return None, None

    def notify_all(self):
        """Wakes up all threads waiting on the queue"""
        with self._condition:
            self._condition.notify_all()

    def clear(self):
        """Clears all items from the queue"""
        with self._condition:
            self.queue.clear()


# pylint: disable=too-many-instance-attributes
class LNXlink:
    """Start LNXlink service that loads all modules and connects to MQTT"""

    version = version
    path = path
    install_method = None

    def __init__(self, config):
        if LNXlink.install_method is None:
            LNXlink.install_method = helpers.get_install_method()
        self.install_method = LNXlink.install_method

        from lnxlink.discovery_registry import DiscoveryRegistry
        from lnxlink.mqtt import MQTT

        logger.info(
            "LNXlink %s, Python %s, Install method: %s",
            self.version,
            platform.python_version(),
            self.install_method,
        )
        logger.debug("Path=%s", self.path)
        config["version"] = version
        self.config = config
        self.config_path = config["config_path"]
        self.kill = True
        self.display = None
        self.inference_times = {}
        self.module_failures = {}
        self.addons = {}
        self.prev_publish = {}
        self.prev_publish_transport = {}
        self.monitor_topics = {}
        self.saved_publish = {}
        self.update_change_interval = 900
        self.discovery_registry = DiscoveryRegistry(self.config)
        self.excluded_modules = set()

        # Read configuration from yaml file
        self.publ_queue = UniqueQueue()
        self.mqtt = MQTT(self.config)
        self.stop_event = threading.Event()

    def start(self, exclude_modules_arg):
        """Run each addon included in the modules folder"""
        from lnxlink import modules

        conf_exclude = self.config["exclude"]
        conf_exclude = [] if conf_exclude is None else list(conf_exclude)
        conf_exclude.extend(exclude_modules_arg)
        conf_exclude = [
            module.strip().lower().replace("-", "_")
            for module in conf_exclude
            if isinstance(module, str) and module.strip()
        ]
        self.excluded_modules = set(conf_exclude)
        loaded_modules = modules.parse_modules(
            self.config["modules"], self.config["custom_modules"], conf_exclude
        )
        for _, addon in loaded_modules.items():
            try:
                tmp_addon = addon(self)
                self.addons[addon.service] = tmp_addon
            except Exception as err:
                logger.error(
                    "Error with addon %s, please remove it from your config: %s",
                    addon.service,
                    err,
                )
                logger.debug(
                    traceback.format_exc(),
                )
        loaded = list(self.addons.keys())
        loaded.sort()
        logger.info("Loaded addons: %s", ", ".join(loaded))

        mqtt_status = self.mqtt.setup_mqtt(
            self.on_connect,
            self.on_message,
            self.invalidate_publish_cache,
        )
        threading.Thread(target=self.monitor_run, daemon=True).start()
        threading.Thread(target=self.monitor_queue, daemon=True).start()
        return mqtt_status

    def add_settings(self, name, settings, replace_empty=False):
        """Adds missing configuration under settings"""
        from lnxlink import config_setup

        self.config = config_setup.add_settings(
            self.config, name, settings, replace_empty
        )

    def publish_monitor_data(self, name, pub_data, retain=True, force_publish=False):
        """Publish info data to mqtt in the correct format"""
        subtopic = helpers.text_to_topic(name)
        topic = f"{self.config['pref_topic']}/monitor_controls/{subtopic}"
        if pub_data is None:
            return
        saved_data = copy.deepcopy(pub_data)
        if isinstance(pub_data, bool):
            if pub_data is True:
                pub_data = "ON"
            if pub_data is False:
                pub_data = "OFF"
        if isinstance(pub_data, dict):
            if all(v is None for v in pub_data.values()):
                return
        if isinstance(pub_data, list):
            if all(v is None for v in pub_data):
                return
        if isinstance(pub_data, (dict, list)):
            pub_data = json.dumps(pub_data)

        # User option that checks and sends only the updated sensors
        update_change_time = time.time() - self.prev_publish.get("last_update", 0)
        if update_change_time > self.update_change_interval:
            self.prev_publish = {"last_update": time.time()}
            self.prev_publish_transport = {}
        if (
            (self.config["update_on_change"] or isinstance(pub_data, bytes))
            and self.prev_publish.get(topic) == pub_data
            and self.prev_publish_transport.get(topic) is self.mqtt.delivery_token
            and not force_publish
        ):
            return

        self.saved_publish[subtopic.replace("/", "_")] = saved_data
        self._publish_monitor_message(topic, pub_data, retain)

    def invalidate_publish_cache(self):
        """Force current monitor values to publish again after transport failover."""
        self.prev_publish = {}
        self.prev_publish_transport = {}
        media_addon = getattr(self, "addons", {}).get("media")
        if media_addon is not None and hasattr(media_addon, "invalidate_cache"):
            media_addon.invalidate_cache()

    def _publish_monitor_message(self, topic, pub_data, retain):
        """Publish a monitor value and cache only transport-accepted data."""
        if retain:
            self.monitor_topics[topic] = pub_data
        delivery_token = self.mqtt.delivery_token
        msg_info = self.mqtt.publish(topic, pub_data, retain)
        if self.mqtt.publish_accepted(msg_info):
            self.prev_publish[topic] = pub_data
            self.prev_publish_transport[topic] = delivery_token
        else:
            self.prev_publish.pop(topic, None)
            self.prev_publish_transport.pop(topic, None)

    def run_module(self, name, method, retain=True, force_update=False, **kwargs):
        """Runs the method of a module"""
        coalesce = kwargs.get("coalesce", True)
        max_failures = 5
        if self.module_failures.get(name, 0) >= max_failures:
            return
        try:
            start_time = time.time()
            if isinstance(method, (dict, list, bool, bytes, int, str, float)):
                pub_data = method
            else:
                if "force_update" in inspect.signature(method).parameters:
                    pub_data = method(force_update=force_update)
                else:
                    pub_data = method()
                diff_time = round(time.time() - start_time, 5)
                self.inference_times[name] = diff_time
            self.module_failures[name] = 0
            self.publ_queue.add_item(
                name,
                pub_data,
                retain,
                force_update,
                coalesce=coalesce,
            )
        except Exception as err:
            self.module_failures[name] = self.module_failures.get(name, 0) + 1
            if self.module_failures[name] >= max_failures:
                logger.error(
                    "Module %s disabled after %d consecutive failures. Last error: %s",
                    name,
                    max_failures,
                    err,
                )
            else:
                logger.error(
                    "Error with addon %s: %s, %s",
                    name,
                    err,
                    traceback.format_exc(),
                )

    def run_modules(self, name=None, force_update=False):
        """Runs all methods of the modules"""
        methods_to_run = []
        for _, addon in self.addons.items():
            if hasattr(addon, "get_info"):
                if name is None:
                    methods_to_run.append(
                        {
                            "name": addon.name,
                            "method": addon.get_info,
                        }
                    )
                elif addon.name == name:
                    methods_to_run.append(
                        {
                            "name": addon.name,
                            "method": addon.get_info,
                        }
                    )
        self.mqtt.send_lwt("ON")
        for method in methods_to_run:
            self.run_module(
                method["name"],
                method["method"],
                force_update=force_update,
            )

    def monitor_run(self):
        """Gets information from each Addon and adds it to the queue"""
        while not self.stop_event.is_set():
            if not self.kill:
                self.run_modules()
                if self.stop_event.wait(timeout=self.config["update_interval"]):
                    break
            elif self.stop_event.wait(timeout=0.1):
                break
        logger.info("Stopped monitor_run")

    def monitor_queue(self):
        """Loop through the queue list and publish data to MQTT broker"""
        while not self.stop_event.is_set():
            if not self.kill:
                name, queue_data = self.publ_queue.get_item(timeout=0.5)
                if name is not None and queue_data is not None:
                    pub_data, retain, force_publish = queue_data
                    self.publish_monitor_data(name, pub_data, retain, force_publish)
            elif self.stop_event.wait(timeout=0.2):
                break
        self.mqtt.send_lwt("OFF")
        logger.info("Stopped monitor_queue")

    def on_connect(self, client, userdata, flags, rcode, *args):
        """Callback for MQTT connect which reports the connection status
        back to MQTT server"""
        logger.info("MQTT connection: %s", self.mqtt.get_rcode_name(rcode))
        self.invalidate_publish_cache()
        client.subscribe(f"{self.config['pref_topic']}/commands/#")
        self.mqtt.send_lwt("ON")
        if self.config["mqtt"]["discovery"]["enabled"]:
            self.setup_discovery()
        self.kill = False
        self.publ_queue.notify_all()

    def disconnect(self, *args):
        """Service has stopped"""
        self.kill = True
        self.mqtt.disconnect()
        self.stop_event.set()
        self.publ_queue.notify_all()

    def replace_values_with_none(self, data):
        """Replaces specified values with None recursively"""
        if isinstance(data, bytes):
            try:
                data = data.decode("utf-8")
            except Exception:
                data = None
        if isinstance(data, str):
            try:
                parsed = json.loads(data)
                if isinstance(parsed, (dict, list)):
                    return json.dumps(self.replace_values_with_none(parsed))
            except (json.JSONDecodeError, TypeError):
                pass
            return None
        if isinstance(data, dict):
            return {
                key: self.replace_values_with_none(value) for key, value in data.items()
            }
        if isinstance(data, list):
            return [self.replace_values_with_none(item) for item in data]
        return None

    def temp_connection_callback(self, status):
        """Report the connection status to MQTT server"""
        logger.info("Got Temp Connection Callback with status %s", status)
        self.kill = True
        if status:
            logger.info("Power Down detected.")
            self.mqtt.is_disconnecting = True
            if hasattr(self.mqtt.client, "is_disconnecting"):
                self.mqtt.client.is_disconnecting = True
            self.mqtt.send_lwt("OFF")
            if self.config["mqtt"]["clear_on_off"]:
                update_topics = getattr(self.mqtt, "update_topics", set())
                for topic, message in self.monitor_topics.items():
                    if topic in update_topics:
                        continue
                    message = self.replace_values_with_none(message)
                    self.mqtt.publish(topic, message)
        else:
            logger.info("Power Up detected.")
            self.invalidate_publish_cache()
            self.mqtt.is_disconnecting = False
            if hasattr(self.mqtt.client, "is_disconnecting"):
                self.mqtt.client.is_disconnecting = False
            if self.kill:
                self.kill = False
            self.mqtt.send_lwt("ON")
            self.publ_queue.notify_all()

    def on_message(self, client, userdata, msg):
        """MQTT message is received with a module command to execute"""
        command_prefix = f"{self.config['pref_topic']}/commands/"
        if not msg.topic.startswith(command_prefix):
            logger.debug("Ignoring MQTT message outside command prefix: %s", msg.topic)
            return

        topic = msg.topic.replace(command_prefix, "")
        message = msg.payload
        logger.info("Message received %s: %s", topic, message)
        try:
            message = json.loads(message)
        except json.decoder.JSONDecodeError:
            message = message.decode()
        except Exception as err:
            logger.debug("Error reading message: %s", err)

        service = topic.split("/")
        addon = self.addons.get(service[0])
        if addon is not None:
            if hasattr(addon, "start_control"):
                threading.Thread(
                    target=self.start_control_bg,
                    args=(addon, topic, service, message),
                    daemon=True,
                ).start()

    def start_control_bg(self, addon, topic, service, message):
        """Starts the start_control method of a module in the background"""
        try:
            result = addon.start_control(service, message)
            if result is not None:
                result_topic = (
                    f"{self.config['pref_topic']}/command_result/{topic.strip('/')}"
                )
                self.mqtt.publish(result_topic, result)
        except Exception as err:
            logger.error(
                "Couldn't run command for module %s: %s, %s",
                addon,
                err,
                traceback.format_exc(),
            )

    def setup_discovery(self, filter_name=None):
        """First time setup of discovery for Home Assistant"""
        for service, addon in self.addons.items():
            if filter_name is not None and filter_name != service:
                continue
            if hasattr(addon, "exposed_controls"):
                try:
                    exposed_controls = addon.exposed_controls()
                except Exception as err:
                    logger.error(
                        "Could not prepare discovery for %s: %s, %s",
                        service,
                        err,
                        traceback.format_exc(),
                    )
                    continue

                current_topics = set()
                discovery_ok = True
                for exp_name, options in exposed_controls.items():
                    try:
                        discovery_topic = self.mqtt.setup_discovery_entities(
                            addon, service, exp_name, options
                        )
                        if discovery_topic is not None:
                            current_topics.add(discovery_topic)
                    except Exception as err:
                        discovery_ok = False
                        logger.error(
                            "%s: %s, %s", exp_name, err, traceback.format_exc()
                        )
                self.discovery_registry.sync(
                    service,
                    current_topics,
                    getattr(addon, "prune_stale_discovery", False)
                    if discovery_ok
                    else False,
                    self.mqtt,
                )
        if filter_name is None:
            self.discovery_registry.clear_excluded(self.excluded_modules, self.mqtt)

    def restart_script(self):
        """Restarts itself"""
        logger.info("Restarting LNXlink...")
        os.execv(sys.executable, [sys.executable] + sys.argv)


def _run_setup_wizard(args, config_path):
    """Handle setup wizard CLI flags"""
    from lnxlink import config_setup

    try:
        log_directory = (
            args.log_directory if args.log_directory else os.path.dirname(config_path)
        )
        config_setup.setup_logger(log_directory, args.logging)
        if not os.path.exists(config_path):
            logger.info("Config file not found.")
            if not config_setup.setup_config(config_path):
                sys.exit()
            config_setup.validate_config(config_path)
            config_setup.setup_mqtt(config_path)
            if args.setup:
                sys.exit()
        elif args.setup:
            logger.info("The configuration exists under the file: %s", config_path)
            config_setup.setup_mqtt(config_path)
            sys.exit()
        elif args.moduleselector:
            config_setup.setup_modules(config_path)
            sys.exit()

        if not args.ignore_systemd:
            config_setup.setup_systemd(config_path)
        else:
            logger.info(
                "By not setting up the SystemD, LNXlink won't be able to start on boot..."
            )
    except KeyboardInterrupt:
        print("\nSetup cancelled.")
        sys.exit(0)


def main():
    """Starts the app with some arguments"""
    description = (
        f"LNXlink {version} bridges this OS with Home Assistant through an MQTT broker."
    )
    parser = argparse.ArgumentParser(prog="lnxlink", description=description)
    parser.add_argument(
        "-c",
        "--config",
        default="lnxlink_config/lnxlink.yaml",
        help="Configuration file",
    )
    parser.add_argument(
        "-e",
        "--exclude",
        help="Exclude modules from running",
        default=[],
        type=lambda t: [s.strip() for s in t.split(",")],
    )
    parser.add_argument(
        "-l",
        "--logging",
        help="Set the logging level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
    )
    parser.add_argument(
        "-d",
        "--log-directory",
        help="Directory where lnxlink.log will be stored",
    )
    parser.add_argument(
        "-r",
        "--registry-path",
        help="Path to the Home Assistant discovery topic registry file",
    )
    parser.add_argument(
        "-i",
        "--ignore-systemd",
        help="Runs without setting up SystemD service",
        action="store_true",
    )
    parser.add_argument(
        "-s",
        "--setup",
        help="Runs only the setup configuration workflow",
        action="store_true",
    )
    parser.add_argument(
        "-m",
        "--moduleselector",
        help="Runs the module selection wizard",
        action="store_true",
    )
    parser.add_argument(
        "-v",
        "--version",
        help="Shows current version of LNXlink",
        action="store_true",
    )
    args = parser.parse_args()

    if args.version:
        print(version)
        sys.exit()
    if args.config is None:
        parser.print_help()
        parser.exit("\nSomething went wrong, --config condition was not set")
    config_path = os.path.abspath(args.config)
    try:
        _run_setup_wizard(args, config_path)
    except KeyboardInterrupt:
        print("\nSetup cancelled.")
        sys.exit(0)

    from lnxlink import config_setup
    from lnxlink.system_monitor import GracefulKiller, MonitorSuspend

    config = config_setup.read_config(config_path)
    if args.registry_path:
        config["registry_path"] = os.path.abspath(
            os.path.expanduser(args.registry_path)
        )
    lnxlink = LNXlink(config)

    # Monitor for system changes (Shutdown/Suspend/Sleep)
    monitor_suspend = MonitorSuspend(lnxlink.temp_connection_callback)
    monitor_suspend.start()
    monitor_gracefulkiller = GracefulKiller(lnxlink.temp_connection_callback)

    # Starts the main app
    start_status = lnxlink.start(args.exclude)
    if start_status:
        while not monitor_gracefulkiller.kill_now:
            time.sleep(1.0)
        monitor_suspend.stop()
        lnxlink.disconnect()
    else:
        monitor_suspend.stop()
        logger.error(
            "LNXlink failed to start because the MQTT transport could not connect."
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
