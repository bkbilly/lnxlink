"""Control and show information of currently playing media"""
import base64
import hashlib
import logging
import math
import os
import re
import shlex
import subprocess
import threading
import traceback
from io import BytesIO
from shutil import which

from lnxlink.modules.scripts.helpers import import_install_package, syscommand

logger = logging.getLogger("lnxlink")

# Base64 adds about one third, leaving headroom below 128 KiB broker limits.
MAX_THUMBNAIL_BYTES = 64 * 1024
MAX_THUMBNAIL_PIXELS = 16 * 1024 * 1024
THUMBNAIL_PROFILES = (
    (512, 85),
    (384, 80),
    (256, 70),
    (128, 60),
    (96, 55),
    (64, 50),
)


# pylint: disable=too-many-instance-attributes
class Addon:
    """Addon module"""

    def __init__(self, lnxlink):
        """Setup addon"""
        self.name = "Media Info"
        self.lnxlink = lnxlink
        self.players = []
        self._requirements()
        self.prev_info = {}
        self.thumbnail_cache = (None, b" ")
        self.playmedia_thread = None
        self.process = None
        self.prev_volume = None
        self.volume_monitor_thread = None
        self.audio_system = self._get_audio_system()
        self.mediavolume = "OFF"
        if self.audio_system is None:
            self.mediavolume = "ON"
        self.media_player = self.dbus_mediaplayer.DBusMediaPlayers(self.media_callback)
        self.local_players = {
            "gst-play-1.0": {
                "supported_media": ["audio", "video", "image"],
                "opt_static": "--wait-on-eos",
                "opt_foreground": "",
                "opt_background": "",
            },
            "ffplay": {
                "supported_media": ["audio", "video", "image"],
                "opt_static": "",
                "opt_foreground": "-autoexit",
                "opt_background": "-nodisp -autoexit",
            },
            "mpv": {
                "supported_media": ["audio", "video", "image", "playlist", "other"],
                "opt_static": "--pause",
                "opt_foreground": "--force-window",
                "opt_background": "",
            },
            "cvlc": {
                "supported_media": ["audio"],
                "opt_static": "--play-and-exit",
                "opt_foreground": "--play-and-exit",
                "opt_background": "--play-and-exit",
            },
            "vlc": {
                "supported_media": ["audio", "video", "playlist", "other"],
                "opt_static": "--play-and-exit",
                "opt_foreground": "--play-and-exit",
                "opt_background": "--play-and-exit",
            },
        }
        self.lnxlink.add_settings(
            "media",
            {
                "order": list(self.local_players.keys()),
                "max_volume": 1.0,
            },
        )
        # Desktops that allow over-amplification go past 100%: GNOME and
        # KDE both stop at 150%. The default stays at 1.0, so nothing
        # changes for anyone who does not ask for it.
        try:
            self.max_volume = float(
                self.lnxlink.config["settings"]["media"]["max_volume"]
            )
        except (TypeError, ValueError):
            self.max_volume = float("nan")
        # A NaN would survive min() and max() untouched and blow up
        # later, when the percentage is rounded to an int.
        if not math.isfinite(self.max_volume):
            logger.error("Invalid media max_volume setting, using 1.0")
            self.max_volume = 1.0
        self.max_volume = min(max(self.max_volume, 1.0), 2.0)
        order = self.lnxlink.config["settings"]["media"]["order"]
        self.local_players = dict(
            sorted(
                self.local_players.items(),
                key=lambda x: order.index(x[0]) if x[0] in order else len(order),
            )
        )
        logger.debug("Media players loaded: %s", list(self.local_players.keys()))

    def _requirements(self):
        self.dbus_mediaplayer = import_install_package(
            "dbus-mediaplayer", ">=2026.7.0", "dbus_mediaplayer"
        )
        pillow = import_install_package(
            "Pillow", ">=10.4.0", ("PIL", ["Image", "ImageOps"])
        )
        self.image = pillow.Image
        self.image_ops = pillow.ImageOps

    def exposed_controls(self):
        """Exposes to home assistant"""
        return {
            "Media Info": {
                "type": "sensor",
                "icon": "mdi:music",
                "value_template": "{{ value_json.status }}",
                "attributes_template": "{{ value_json | tojson }}",
                "enabled": False,
            },
            "Media Player": {
                "type": "media_player",
            },
            "Stop Media": {
                "type": "button",
                "icon": "mdi:stop",
                "enabled": False,
            },
            "PlayPause": {
                "type": "button",
                "icon": "mdi:play-pause",
                "enabled": False,
            },
            "Previous": {
                "type": "button",
                "icon": "mdi:skip-previous",
                "enabled": False,
            },
            "Next": {
                "type": "button",
                "icon": "mdi:skip-next",
                "enabled": False,
            },
            "Volume Set": {
                "type": "number",
                "icon": "mdi:volume-high",
                "min": 0,
                "max": self.max_volume,
                "step": 0.01,
                "enabled": True,
                "value_template": "{{ value_json.volume }}",
            },
            "Thumbnail": {
                "type": "image",
                "encoding": "b64",
                "enabled": False,
                "subtopic": True,
            },
            "Media Volume": {
                "type": "switch",
                "icon": "mdi:volume-source",
                "value_template": "{{ value_json.mediavolume }}",
            },
        }

    # pylint: disable=too-many-branches
    def start_control(self, topic, data):
        """Control system"""
        if topic[-1] in ["set_volume", "volume_set"]:
            try:
                volume = float(data)
            except (ValueError, TypeError):
                logger.error("Invalid volume value: %s", data)
                return
            # A value inside the slider's own range is a fraction; a
            # larger one is already a percentage.
            if volume <= self.max_volume:
                volume *= 100
            volume = int(min(max(volume, 0), round(self.max_volume * 100)))
            self._set_volume(volume)
        elif len(self.players) > 0 and topic[-1] == "playpause":
            self.media_player.control_media("PlayPause")
        elif len(self.players) > 0 and topic[-1] == "play":
            self.media_player.control_media("Play")
        elif len(self.players) > 0 and topic[-1] == "pause":
            self.media_player.control_media("Pause")
            self.stop_playmedia()
        elif len(self.players) > 0 and topic[-1] == "previous":
            self.media_player.control_media("Previous")
        elif len(self.players) > 0 and topic[-1] == "next":
            self.media_player.control_media("Next")
        elif topic[-1] == "play_media":
            self.play_media(data)
        elif len(self.players) > 0 and topic[-1] in ["seek", "set_position"]:
            try:
                position = round(float(data))
                self.media_player.control_setposition(position)
            except (ValueError, TypeError):
                logger.error("Invalid seek position value: %s", data)
        elif topic[-1] in ["stop_media", "pause"]:
            self.stop_playmedia()
        elif topic[-1] == "media_volume":
            self.mediavolume = data

    def get_info(self):
        """Gather information from the system"""
        info = {
            "title": "",
            "artist": "",
            "album": "",
            "status": "idle",
            "volume": self._get_volume(),
            "playing": False,
            "position": None,
            "duration": None,
            "mediavolume": self.mediavolume,
        }
        if self.process is not None and self.process.poll() is None:
            if self.prev_info != info:
                self.prev_info = info
                info["status"] = "playing"
                info["title"] = "Remote Message"
                self.lnxlink.run_module(f"{self.name}/volume", info["volume"])
                self.lnxlink.run_module(f"{self.name}/state", info["status"])
                self.lnxlink.run_module(f"{self.name}/title", info["title"])
                self.lnxlink.run_module(f"{self.name}/albumart", "")
        elif len(self.players) > 0:
            player = self.players[0]
            info["playing"] = True
            info["title"] = player["title"]
            info["album"] = player["album"]
            info["artist"] = player["artist"]
            info["position"] = player["position"]
            info["duration"] = player["duration"]
            info["status"] = player["status"].lower()
            if self.mediavolume == "ON":
                info["volume"] = player["volume"]
            if self.process is not None and self.process.poll() is None:
                info["status"] = "playing"
            if self.prev_info != info:
                self.prev_info = info
                self.lnxlink.run_module(f"{self.name}/volume", info["volume"])
                self.lnxlink.run_module(f"{self.name}/state", info["status"])
                self.lnxlink.run_module(f"{self.name}/title", info["title"])
                self.lnxlink.run_module(f"{self.name}/artist", info["artist"])
                self.lnxlink.run_module(f"{self.name}/album", info["album"])
                self.lnxlink.run_module(f"{self.name}/duration", info["duration"])
                self.lnxlink.run_module(f"{self.name}/position", info["position"])
                self.lnxlink.run_module(f"{self.name}/albumart", self.get_thumbnail())
        else:
            info["status"] = "off"
            if self.prev_info != info:
                self.prev_info = info
                self.lnxlink.run_module(f"{self.name}/state", info["status"])
                self.lnxlink.run_module(f"{self.name}/volume", info["volume"])
                self.lnxlink.run_module(f"{self.name}/albumart", "")
        return info

    def invalidate_cache(self):
        """Force media state to be queued again after reconnecting."""
        self.prev_info = {}

    def media_callback(self, players):
        """Callback function to update media information"""
        self.players = players
        self.get_info()

    def get_thumbnail(self):
        """Returns the thumbnail if it exists as a base64 string"""
        if len(self.players) > 0:
            player = self.players[0]
            try:
                arturl = player["arturl"].replace("file://", "")
                with open(arturl, "rb") as image_file:
                    file_stat = os.fstat(image_file.fileno())
                    cache_key = (
                        arturl,
                        file_stat.st_dev,
                        file_stat.st_ino,
                        file_stat.st_size,
                        file_stat.st_mtime_ns,
                    )
                    if self.thumbnail_cache[0] == cache_key:
                        return self.thumbnail_cache[1]
                    image_data = image_file.read(MAX_THUMBNAIL_BYTES + 1)
                if len(image_data) <= MAX_THUMBNAIL_BYTES:
                    thumbnail = base64.b64encode(image_data)
                else:
                    thumbnail = self._resize_thumbnail(arturl)
                self.thumbnail_cache = (cache_key, thumbnail)
                return thumbnail
            except Exception as err:
                logger.debug(
                    "Can't create thumbnail: %s, %s", err, traceback.format_exc()
                )
        return b" "

    def _resize_thumbnail(self, arturl):
        """Resize and recompress artwork to stay below the MQTT payload limit."""
        with self.image.open(arturl) as source_image:
            if source_image.width * source_image.height > MAX_THUMBNAIL_PIXELS:
                logger.warning(
                    "Refusing to decode %dx%d media thumbnail: %s",
                    source_image.width,
                    source_image.height,
                    arturl,
                )
                return b" "
            source_image.load()
            source_image = self.image_ops.exif_transpose(source_image)
            has_transparency = source_image.mode in ("RGBA", "LA") or (
                "transparency" in source_image.info
            )
            image = source_image.convert("RGBA" if has_transparency else "RGB")
            for max_dimension, quality in THUMBNAIL_PROFILES:
                image.thumbnail(
                    (max_dimension, max_dimension), self.image.Resampling.LANCZOS
                )
                output = BytesIO()
                if has_transparency:
                    image.save(output, format="PNG", optimize=True)
                else:
                    image.save(output, format="JPEG", quality=quality, optimize=True)
                image_data = output.getvalue()
                if len(image_data) <= MAX_THUMBNAIL_BYTES:
                    logger.debug(
                        "Resized media thumbnail to %dx%d and %d bytes: %s",
                        image.width,
                        image.height,
                        len(image_data),
                        arturl,
                    )
                    return base64.b64encode(image_data)
        logger.warning(
            "Can't resize media thumbnail below %d bytes: %s",
            MAX_THUMBNAIL_BYTES,
            arturl,
        )
        return b" "

    def stop_playmedia(self):
        """Stops the background media process if it's running"""
        if self.process is not None and self.process.poll() is None:
            try:
                self.playmedia_thread.join(0)
                self.process.kill()
                self.playmedia_thread = None
            except Exception:
                self.playmedia_thread = None
        self.get_info()

    # pylint: disable=too-many-branches
    def play_media(self, data):
        """Finds an plays media using one of the supported players"""
        self.stop_playmedia()
        audio_extentions = [".mp3", ".wav", ".ogg", ".wma", ".aac"]
        video_extentions = [".mp4", ".avi", ".mov", ".mkv", ".mpg", ".mpeg"]
        image_extentions = [".jpg", ".jpeg", ".png", ".gif", ".ico"]
        url = data["media_id"]
        media_type = "other"
        if ".mpegurl" in data["media_type"]:
            media_type = "video"
        elif ".m3u" in url:
            media_type = "playlist"
        elif any(ext in url for ext in audio_extentions):
            media_type = "audio"
        elif any(ext in url for ext in video_extentions):
            media_type = "video"
        elif any(ext in url for ext in image_extentions):
            media_type = "image"
        elif "audio" in data["media_type"]:
            media_type = "audio"
        elif "music" in data["media_type"]:
            media_type = "audio"
        elif "video" in data["media_type"]:
            media_type = "video"
        elif "image" in data["media_type"]:
            media_type = "image"

        for player, options in self.local_players.items():
            if which(player) is not None:
                if media_type not in options["supported_media"]:
                    continue
                self.playmedia_thread = threading.Thread(
                    target=self.run_playmedia_thread,
                    args=(player, options, url, media_type),
                    daemon=True,
                )
                self.playmedia_thread.start()
                return
        logger.error(
            "You don't have any player installed on your system: %s",
            self.local_players.keys(),
        )

    def run_playmedia_thread(self, player, options, url, media_type):
        """Runs in the background"""
        logger.info("Playing %s using app %s", media_type, player)
        commands = [player]
        if media_type == "image":
            commands.extend(shlex.split(options["opt_static"]))
        elif media_type == "audio":
            commands.extend(shlex.split(options["opt_background"]))
        elif media_type in ["video", "playlist", "other"]:
            commands.extend(shlex.split(options["opt_foreground"]))
        commands.append(url)
        # pylint: disable=consider-using-with
        self.process = subprocess.Popen(
            commands,
            shell=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
        )
        self.process.wait()
        logger.info("Ended playing media...")

    def _get_audio_system(self):
        """Get system volume type"""
        if which("pactl") is not None:
            _, _, returncode = syscommand(
                ["pactl", "get-sink-volume", "@DEFAULT_SINK@"], ignore_errors=True
            )
            if returncode == 0:
                return "pactl"

        if which("amixer") is not None:
            _, _, returncode = syscommand(
                ["amixer", "get", "Master"], ignore_errors=True
            )
            if returncode == 0:
                return "amixer"

        return None

    def _start_volume_monitor(self):
        """Start thread to monitor system volume events"""
        if self.audio_system == "pactl" and (
            self.volume_monitor_thread is None
            or not self.volume_monitor_thread.is_alive()
        ):
            self.volume_monitor_thread = threading.Thread(
                target=self._monitor_volume_events,
                daemon=True,
            )
            self.volume_monitor_thread.start()

    def _monitor_volume_events(self):
        """Listens for real-time audio server volume events"""
        try:
            with subprocess.Popen(
                ["pactl", "subscribe"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            ) as proc:
                logger.debug("Started monitoring volume events")
                for line in iter(proc.stdout.readline, ""):
                    if not line:
                        break
                    if "sink" in line.lower() or "server" in line.lower():
                        prev_vol = self.prev_volume
                        current_volume = self._get_volume()
                        if current_volume != prev_vol:
                            self.lnxlink.run_module(
                                f"{self.name}/volume", current_volume
                            )
        except Exception as err:
            logger.debug("Error in volume monitor: %s", err)

    def _get_volume(self):
        """Get system volume"""
        logger.debug("Using audio system: %s", self.audio_system)
        if self.audio_system is None:
            self.audio_system = self._get_audio_system()
            if self.audio_system is not None:
                self.mediavolume = "OFF"
        if self.audio_system is not None:
            self._start_volume_monitor()

        volume = 100
        if self.audio_system == "pactl":
            result, _, _ = syscommand(
                ["pactl", "get-sink-volume", "@DEFAULT_SINK@"], ignore_errors=True
            )
            match = re.search(r"(\d+)%", result)
            if match:
                volume = int(match.group(1))
        elif self.audio_system == "amixer":
            result, _, _ = syscommand(["amixer", "get", "Master"], ignore_errors=True)
            match = re.search(r"(\d+)%", result)
            if match:
                volume = int(match.group(1))
        # The sink can be over-amplified (up to 150%), but the Volume Set
        # entity and _set_volume() only accept 0-100%.
        self.prev_volume = round(min(volume, 100) / 100, 2)
        return self.prev_volume

    def _set_volume(self, volume):
        """Set system volume"""
        if self.audio_system is None:
            self.audio_system = self._get_audio_system()
            if self.audio_system is not None:
                self.mediavolume = "OFF"
        if self.audio_system is not None:
            self._start_volume_monitor()

        if self.mediavolume == "ON":
            self.media_player.control_volume(volume / 100)
        elif self.audio_system == "pactl":
            syscommand(["pactl", "set-sink-volume", "@DEFAULT_SINK@", f"{volume}%"])
        elif self.audio_system == "amixer":
            syscommand(["amixer", "set", "Master", f"{volume}%"])
        else:
            logger.error("Can't find pactl or amixer commands")

    def _filter_title(self, title):
        """Returns Title if it contains specific words"""
        if title is None:
            return title
        filter_md5 = [
            "89e55d4f580dd044088b9a003110b37a",
            "7f55a0ed8b021080de00960cc73768fb",
            "912897db01678cc0d2147154dddba25b",
            "2dfc97e5e093b4b339ad510433d2e9ff",
            "0fa9d94de8921144b76e47749b4a168b",
            "c2fc2f64438b1eb36b7e244bdb7bd535",
            "2e1056defdb4eac51954b37a93608628",
            "139ae12f7d434595aa7822bd16b031e2",
            "6e11873b9d9d94a44058bef5747735ce",
            "3c88b51b66c95449d21f55eb9425deff",
            "efde81f569ccb7211e56a522b8b55e5b",
            "1dea8427d5f6f77f13a6b4019b8ae6c1",
            "acc6f2779b808637d04c71e3d8360eeb",
            "347341c085ab1ff63e8409ac9073da9f",
            "cf9a879316551295f08c3b7a94d45598",
            "3c3662bcb661d6de679c636744c66b62",
            "5928db5ba6fb5071370c3ffc22a518a6",
            "348a448a51d1e0f0f5eee42337d12adc",
            "823299e0dbcad6c1e15131c322905248",
            "99754106633f94d350db34d548d6091a",
            "788da20fc6ffb6e232511322ee663555",
            "509ee77f6b418321a66bfd21b64eaac4",
            "fe325cf304ee9155d513be1044bf064b",
            "c34fd2bbae2c55fbb73a23ea25e4769d",
            "ee2a23af409b352d8f1819405bc770b2",
            "d0a87b4018d6521b0f5a49e5e03adb6d",
            "a11c1e7006223a2a80bd295e96566d6e",
            "98a72e2b19d0b3cc63c92a492ded60b3",
            "fd75d7be0587677990a94b446c72b97f",
            "2047a58fb1c23f36d9b74d689bcc495b",
            "c34c8b2c24e2aa2e45d62f1e15967bd2",
            "738615305e5f421c74d2d25b5e9b6620",
            "3221031e8ed5a17ec9a57271de7fadfe",
            "5ffedc3384099eba61237f0a6ee6c9b5",
            "ad0e9d5ed077db5266ff315985114a4f",
            "102ec827703eeb509f12a2a0eb5b4e2d",
            "b6325a80293eb8e2c510a7a8e8468bc1",
            "1841804c061e6f1890f1c7703f2d1bb3",
            "9268d0b2d17670598c70045b0c7abf38",
            "d12761d2356ddb5659c1bad9d46ebec0",
            "36c029068925a76bbaa77670d6754841",
            "f7c35a9cfd54951862e895bbebef145f",
            "2b6d39e4dc4cdf1ebe3f1a2e80f18202",
            "7bc66d4625c71a3bd3dd6e1505050616",
            "6a1fccefbc7f074b5017884743cde766",
            "fe81a4f28e6bd176efc8184d58544e66",
        ]
        words = re.split(r";|,|\*|\n| +|you|\.|\/|ing", title.strip().lower())
        for word in words:
            md5_word = hashlib.md5(word.encode("UTF-8")).hexdigest()
            if md5_word in filter_md5:
                return "Title"
        return title
