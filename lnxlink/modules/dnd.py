"""Toggle and report Do Not Disturb (DND) / notification inhibition status"""
import configparser
import logging
import os
from shutil import which
from typing import Any, Dict, Optional, Tuple

from jeepney import DBusAddress, new_method_call
from jeepney.io.blocking import open_dbus_connection

from lnxlink.modules.scripts.helpers import get_desktop_name, syscommand

logger = logging.getLogger("lnxlink")


class Addon:
    """Addon module for Do Not Disturb (DND) notification inhibition"""

    def __init__(self, lnxlink):
        """Setup addon"""
        self.name = "Do Not Disturb"
        self.lnxlink = lnxlink
        self.inhibit_cookie: Optional[int] = None
        self.conn = None

        backend_setup = self._setup_backend()
        if backend_setup is None:
            raise RuntimeError("No supported Do Not Disturb backend found")
        self.backend, self._read_state, self._set_state = backend_setup
        logger.debug("DND backend selected: %s", self.backend)

    def exposed_controls(self) -> Dict[str, Dict[str, Any]]:
        """Exposes to Home Assistant"""
        return {
            "Do Not Disturb": {
                "type": "switch",
                "icon": "mdi:minus-circle",
                "value_template": "{{ value_json.status }}",
                "attributes_template": "{{ value_json.attributes | tojson }}",
            }
        }

    def get_info(self) -> Dict[str, Any]:
        """Gather information from the system"""
        inhibited, raw = self._read_state()
        status = None
        if inhibited is True:
            status = "ON"
        elif inhibited is False:
            status = "OFF"

        return {
            "status": status,
            "attributes": {
                "inhibited": inhibited,
                "backend": self.backend,
                "raw": raw,
            },
        }

    def start_control(self, topic, data):
        """Control system"""
        enabled = self._parse_bool(data)
        if enabled is None:
            logger.error("Expected ON/OFF, received: %s", data)
            return
        self._set_state(enabled)
        # Immediately publish new state to MQTT
        self.lnxlink.run_module(self.name, self.get_info())

    def _setup_backend(self) -> Optional[Tuple[str, Any, Any]]:
        """Detect available desktop environment and return (backend, read_func, set_func)"""
        desktop_env = get_desktop_name()

        # 1. Table-driven desktop / CLI backends
        backends = {
            "kde": {
                "condition": "kde" in desktop_env or "plasma" in desktop_env,
                "bin": ("kwriteconfig6", "kwriteconfig5"),
                "read": self._read_kde,
                "set": lambda enabled, bin_path: (
                    f"{bin_path} --file plasmanotifyrc --group DoNotDisturb "
                    f'--key Until "{"2037,1,1,0,0,0.0" if enabled else ""}"'
                ),
            },
            "gnome": {
                "condition": "gnome" in desktop_env,
                "bin": "gsettings",
                "read": lambda: self._read_cli(
                    "gsettings get org.gnome.desktop.notifications show-banners",
                    lambda output: (
                        not self._parse_bool(output)
                        if self._parse_bool(output) is not None
                        else None
                    ),
                ),
                "set": lambda enabled, _: (
                    "gsettings set org.gnome.desktop.notifications show-banners "
                    + ("false" if enabled else "true")
                ),
            },
            "swaync": {
                "bin": "swaync-client",
                "read": lambda: self._read_cli("swaync-client -D", self._parse_bool),
                "set": lambda enabled, _: (
                    f"swaync-client -d {'-s' if enabled else '-u'}"
                ),
            },
            "dunst": {
                "bin": "dunstctl",
                "read": lambda: self._read_cli("dunstctl is-paused", self._parse_bool),
                "set": lambda enabled, _: (
                    f"dunstctl set-paused {'true' if enabled else 'false'}"
                ),
            },
            "mako": {
                "bin": "makoctl",
                "read": lambda: self._read_cli(
                    "makoctl mode", lambda output: "dnd" in output.lower()
                ),
                "set": lambda enabled, _: (
                    f"makoctl mode {'-a' if enabled else '-r'} dnd"
                ),
            },
            "freedesktop": {
                "condition": self._init_dbus,
                "read": self._read_freedesktop,
                "set": lambda enabled, _: self._set_freedesktop(enabled),
            },
        }

        for name, backend_config in backends.items():
            condition = backend_config.get("condition", True)
            if callable(condition):
                condition = condition()
            if not condition:
                continue

            bin_path = None
            if "bin" in backend_config:
                bins = (
                    (backend_config["bin"],)
                    if isinstance(backend_config["bin"], str)
                    else backend_config["bin"]
                )
                bin_path = next(
                    (which(binary) for binary in bins if which(binary) is not None),
                    None,
                )
                if bin_path is None:
                    continue

            return (
                name,
                backend_config["read"],
                lambda enabled, config=backend_config, path=bin_path: (
                    self._execute_set(config["set"](enabled, path))
                ),
            )

        return None

    @staticmethod
    def _execute_set(command: Optional[str]) -> None:
        """Execute a CLI set command when a backend returns one"""
        if isinstance(command, str):
            syscommand(command, ignore_errors=True)

    def _init_dbus(self) -> bool:
        """Initialize session D-Bus connection for persistent notification inhibition"""
        try:
            self.conn = open_dbus_connection(bus="SESSION")
        except Exception as err:
            logger.debug("Failed to connect to session D-Bus in DND module: %s", err)
            self.conn = None
        return self.conn is not None

    @staticmethod
    def _read_cli(command: str, parser) -> Tuple[Optional[bool], Any]:
        """Execute a CLI command and parse output"""
        stdout, _, rc = syscommand(command, ignore_errors=True)
        if rc != 0 or not stdout:
            return None, stdout
        return parser(stdout), stdout

    @staticmethod
    def _read_kde() -> Tuple[Optional[bool], Any]:
        """KDE Plasma plasmanotifyrc check"""
        plasmanotifyrc_path = os.path.expanduser("~/.config/plasmanotifyrc")
        if not os.path.exists(plasmanotifyrc_path):
            return False, ""
        try:
            config = configparser.ConfigParser()
            config.read(plasmanotifyrc_path, encoding="utf-8")
            if "DoNotDisturb" in config and "Until" in config["DoNotDisturb"]:
                until_str = config["DoNotDisturb"]["Until"].strip()
                if until_str:
                    return True, until_str
        except Exception as err:
            logger.debug("Failed to read plasmanotifyrc: %s", err)
        return False, ""

    def _read_freedesktop(self) -> Tuple[Optional[bool], Any]:
        """FreeDesktop D-Bus property 'Inhibited'"""
        if self.inhibit_cookie is not None:
            return True, str(self.inhibit_cookie)
        if self.conn is None:
            return None, ""
        try:
            prop_addr = DBusAddress(
                "/org/freedesktop/Notifications",
                bus_name="org.freedesktop.Notifications",
                interface="org.freedesktop.DBus.Properties",
            )
            msg = new_method_call(
                prop_addr,
                "Get",
                "ss",
                ("org.freedesktop.Notifications", "Inhibited"),
            )
            reply = self.conn.send_and_get_reply(msg, timeout=2.0)
            if reply.body and len(reply.body) > 0:
                val = reply.body[0][1]
                if isinstance(val, bool):
                    return val, val
        except Exception as err:
            logger.debug("Error reading Inhibited DBus property: %s", err)
        return None, ""

    def _set_freedesktop(self, enabled: bool) -> None:
        """FreeDesktop D-Bus Inhibit / UnInhibit via persistent connection"""
        if self.conn is None:
            return

        notif_addr = DBusAddress(
            "/org/freedesktop/Notifications",
            bus_name="org.freedesktop.Notifications",
            interface="org.freedesktop.Notifications",
        )

        if enabled:
            if self.inhibit_cookie is None:
                try:
                    msg = new_method_call(
                        notif_addr,
                        "Inhibit",
                        "ssa{sv}",
                        ("LNXlink", "Do Not Disturb from Home Assistant", {}),
                    )
                    reply = self.conn.send_and_get_reply(msg, timeout=2.0)
                    if reply.body and len(reply.body) > 0:
                        self.inhibit_cookie = reply.body[0]
                        logger.info(
                            "DND inhibited via D-Bus cookie %s", self.inhibit_cookie
                        )
                except Exception as err:
                    logger.debug("Failed to inhibit DND via D-Bus: %s", err)
        else:
            if self.inhibit_cookie is not None:
                try:
                    msg = new_method_call(
                        notif_addr,
                        "UnInhibit",
                        "u",
                        (self.inhibit_cookie,),
                    )
                    self.conn.send_message(msg)
                    logger.info(
                        "DND uninhibited via D-Bus cookie %s", self.inhibit_cookie
                    )
                except Exception as err:
                    logger.debug("Failed to uninhibit DND via D-Bus: %s", err)
                finally:
                    self.inhibit_cookie = None

    @staticmethod
    def _parse_bool(value) -> Optional[bool]:
        if isinstance(value, bool):
            return value
        if value is None:
            return None
        text = str(value).strip().lower()
        if text in {"1", "true", "yes", "on", "enabled", "(<true>,)"}:
            return True
        if text in {"0", "false", "no", "off", "disabled", "(<false>,)"}:
            return False
        return None
