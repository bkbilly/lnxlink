"""Track pending packages and update availability in real-time"""
import time
from shutil import which

from lnxlink.modules.scripts.helpers import syscommand

# Keeps only the "name.arch" of the packages that yum/dnf check-update lists
CHECK_UPDATE_NAMES = " | awk '/^Obsoleting/ {exit} /^[^ ]+\\.[^ .]+( |$)/ {print $1}'"


class Addon:
    """Addon module"""

    def __init__(self, lnxlink):
        """Setup addon"""
        self.name = "System Updates"
        self.last_time = 0
        self.update_interval = 360  # Check for updates every 6 minutes
        self.updates = {
            "needs_update": "OFF",
            "packages": {"updates": []},
        }
        self.package_manager = None
        if which("apt") is not None:
            self.package_manager = {
                "command": (
                    "LC_ALL=C apt list --upgradable"
                    " | grep -v '.*\\.\\.\\.'"
                    " | awk -F '/' '{print $1}'"
                ),
                "largerthan": 0,
            }
        elif which("yum") is not None:
            self.package_manager = {
                "command": f"LC_ALL=C yum -q check-update{CHECK_UPDATE_NAMES}",
                "largerthan": 0,
            }
        elif which("pacman") is not None:
            self.package_manager = {
                "command": "pacman -Qu",
                "largerthan": 0,
            }
        elif which("dnf") is not None:
            self.package_manager = {
                "command": f"LC_ALL=C dnf -q check-update{CHECK_UPDATE_NAMES}",
                "largerthan": 0,
            }
        else:
            raise SystemError("System commands not found for package manager")

    def exposed_controls(self):
        """Exposes to home assistant"""
        return {
            "System Updates": {
                "type": "binary_sensor",
                "icon": "mdi:package-variant",
                "entity_category": "diagnostic",
                "value_template": "{{ value_json.needs_update }}",
            },
            "System Updates Count": {
                "type": "sensor",
                "icon": "mdi:package-variant",
                "entity_category": "diagnostic",
                "value_template": "{{ value_json.packages.updates | count }}",
                "attributes_template": "{{ value_json.packages | tojson }}",
                "enabled": False,
            },
        }

    def get_info(self, force_update=False):
        """Gather information from the system"""
        cur_time = time.time()
        if force_update or cur_time - self.last_time > self.update_interval:
            self.last_time = cur_time
            # yum/dnf may have to download the repository metadata first
            stdout, _, _ = syscommand(self.package_manager["command"], timeout=30)
            if len(stdout) == 0:
                self.updates["needs_update"] = "OFF"
                self.updates["packages"]["updates"] = []
            else:
                current_updates = sorted(set(filter(None, stdout.split("\n"))))
                needs_update = len(current_updates) > self.package_manager["largerthan"]
                self.updates["needs_update"] = "ON" if needs_update else "OFF"
                self.updates["packages"]["updates"] = current_updates
        return self.updates
