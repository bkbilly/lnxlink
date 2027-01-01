"""Stream microphone audio to Home Assistant Assist using a local wake word"""
import asyncio
import copy
import io
import json
import logging
import math
import os
import shlex
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import wave

import aiohttp
import requests

from lnxlink.modules.scripts.helpers import import_install_package

logger = logging.getLogger("lnxlink")

SAMPLE_RATE = 16000
CHANNELS = 1
CHUNK_SAMPLES = 1280  # 80 ms at 16 kHz
CHUNK_BYTES = CHUNK_SAMPLES * 2  # 16-bit (2 bytes) signed PCM
WAKE_WORD_MODELS = [
    "okay_nabu",
    "hey_jarvis",
    "hey_mycroft",
    "alexa",
]


class Addon:
    """Addon module"""

    DEFAULT_SETTINGS = {
        "enabled": True,
        "wake_word": "okay_nabu",
        "sensitivity": 0.85,
        "pipeline": "",
        "source": "",
        "max_listen_seconds": 15,
        "chime_command": "",
        "player_command": "",
    }

    def __init__(self, lnxlink):
        """Setup addon"""
        self.name = "Voice Assistant"
        self.lnxlink = lnxlink
        if shutil.which("parec") is None:
            raise SystemError(
                "System command 'parec' (pulseaudio-utils or pipewire-pulse) not found"
            )

        ha_url, ha_token, verify_ssl = self._get_ha_config()
        if not ha_url or not ha_token:
            raise SystemError(
                "Home Assistant URL and token "
                "(mqtt.homeassistant.url / mqtt.homeassistant.token) are not configured"
            )
        self._verify_ha_connection(ha_url, ha_token, verify_ssl)

        self._requirements()
        self.lnxlink.add_settings(
            "voice_assistant", copy.deepcopy(self.DEFAULT_SETTINGS)
        )
        self.settings = self.lnxlink.config["settings"]["voice_assistant"]

        enabled = bool(self.settings.get("enabled", True))
        wake_word = self.settings.get("wake_word", "okay_nabu")
        if wake_word not in WAKE_WORD_MODELS:
            wake_word = WAKE_WORD_MODELS[0]

        self._status = {
            "enabled": enabled,
            "listening": False,
            "state": "idle" if enabled else "disabled",
            "wake_word": wake_word,
            "sensitivity": self._clamp_sensitivity(
                self.settings.get("sensitivity", 0.85)
            ),
            "last_speech": "",
            "last_response": "",
            "error": "",
        }
        self._runtime = {
            "stop_event": threading.Event(),
            "trigger_event": threading.Event(),
            "reload_model_event": threading.Event(),
            "state_lock": threading.Lock(),
            "mww": None,
            "mww_features": None,
            "parec_proc": None,
            "chime_wav": self._build_chime_wav(),
        }

        threading.Thread(target=self._worker_loop, daemon=True).start()

    def _requirements(self):
        """Install and import optional Python dependencies"""
        self.lib = {
            "pymicro_wakeword": import_install_package(
                "pymicro-wakeword", ">=2.0.0", "pymicro_wakeword"
            ),
        }
        if self.lib["pymicro_wakeword"] is None:
            raise ModuleNotFoundError(
                "Could not import required package 'pymicro-wakeword'"
            )

    @staticmethod
    def _clamp_sensitivity(value):
        """Clamp wake word sensitivity to [0.1, 0.95]"""
        try:
            val = float(value)
        except (TypeError, ValueError):
            val = 0.85
        return round(max(0.1, min(0.95, val)), 2)

    def exposed_controls(self):
        """Exposes to home assistant"""
        return {
            "Voice Assistant": {
                "type": "switch",
                "icon": "mdi:assistant",
                "value_template": "{{ value_json.enabled }}",
            },
            "Voice Assistant Listening": {
                "type": "binary_sensor",
                "icon": "mdi:microphone",
                "value_template": "{{ value_json.listening }}",
            },
            "Voice Assistant State": {
                "type": "sensor",
                "icon": "mdi:account-voice",
                "value_template": "{{ value_json.state }}",
                "attributes_template": "{{ value_json | tojson }}",
            },
            "Start Voice Assistant": {
                "type": "button",
                "icon": "mdi:microphone-plus",
            },
            "Wake Word": {
                "type": "select",
                "icon": "mdi:waveform",
                "options": WAKE_WORD_MODELS,
                "value_template": "{{ value_json.wake_word }}",
            },
            "Wake Word Sensitivity": {
                "type": "number",
                "icon": "mdi:tune-vertical",
                "min": 0.1,
                "max": 0.95,
                "step": 0.05,
                "value_template": "{{ value_json.sensitivity }}",
            },
        }

    def get_info(self):
        """Gather information from the system"""
        with self._runtime["state_lock"]:
            return {
                "enabled": "ON" if self._status["enabled"] else "OFF",
                "listening": "ON" if self._status["listening"] else "OFF",
                "state": self._status["state"],
                "wake_word": self._status["wake_word"],
                "sensitivity": self._status["sensitivity"],
                "last_speech": self._status["last_speech"],
                "last_response": self._status["last_response"],
                "error": self._status["error"],
            }

    def start_control(self, topic, data):
        """Control system"""
        control = topic[1]
        if control == "voice_assistant":
            enabled = str(data).upper() == "ON"
            self.settings["enabled"] = enabled
            with self._runtime["state_lock"]:
                self._status["enabled"] = enabled
                if not self._status["listening"]:
                    self._status["state"] = "idle" if enabled else "disabled"
        elif control == "start_voice_assistant":
            self._runtime["trigger_event"].set()
        elif control == "wake_word":
            if data in WAKE_WORD_MODELS:
                self.settings["wake_word"] = data
                with self._runtime["state_lock"]:
                    self._status["wake_word"] = data
                self._runtime["reload_model_event"].set()
        elif control == "wake_word_sensitivity":
            sensitivity = self._clamp_sensitivity(data)
            self.settings["sensitivity"] = sensitivity
            with self._runtime["state_lock"]:
                self._status["sensitivity"] = sensitivity

    def stop(self):
        """Stop background capture and worker thread"""
        self._runtime["stop_event"].set()
        self._stop_parec()

    def _get_ha_config(self):
        """Read Home Assistant URL, token, and SSL settings"""
        ha_config = self.lnxlink.config.get("mqtt", {}).get("homeassistant", {})
        url = str(ha_config.get("url", "")).rstrip("/")
        token = str(ha_config.get("token", "")).strip()
        if token:
            token_path = os.path.expanduser(token)
            if os.path.isfile(token_path):
                try:
                    with open(token_path, encoding="UTF-8") as file:
                        token = file.read().strip()
                except OSError as err:
                    logger.error("Could not read Home Assistant token file: %s", err)
                    token = ""
        verify_ssl = ha_config.get("verify_ssl", True)
        if isinstance(verify_ssl, str):
            verify_ssl = verify_ssl.lower() in ["1", "true", "yes", "on"]
        return url, token, bool(verify_ssl)

    @staticmethod
    def _verify_ha_connection(ha_url, ha_token, verify_ssl):
        """Verify Home Assistant API is reachable and token is valid"""
        try:
            resp = requests.get(
                f"{ha_url}/api/",
                headers={"Authorization": f"Bearer {ha_token}"},
                timeout=5,
                verify=verify_ssl,
            )
        except requests.RequestException as err:
            raise SystemError(
                f"Cannot connect to Home Assistant at {ha_url}: {err}"
            ) from err
        if resp.status_code != 200:
            raise SystemError(
                f"Home Assistant API authentication failed at {ha_url} "
                f"(HTTP {resp.status_code})"
            )

    def _load_wakeword_model(self):
        """Load the configured pymicro-wakeword model"""
        wake_word = self._status["wake_word"]
        pmw = self.lib["pymicro_wakeword"]
        model_enum = pmw.Model[wake_word.upper()]
        if self._runtime["mww"] is not None:
            try:
                self._runtime["mww"].close()
            except Exception:
                pass
        self._runtime["mww"] = pmw.MicroWakeWord.from_builtin(model_enum)
        self._runtime["mww_features"] = pmw.MicroWakeWordFeatures()
        self._runtime["reload_model_event"].clear()
        logger.info("Loaded wake word model: %s", wake_word)

    def _start_parec(self):
        """Start parec subprocess for 16 kHz mono s16le PCM capture"""
        proc = self._runtime["parec_proc"]
        if proc is not None and proc.poll() is None:
            return proc

        cmd = [
            "parec",
            f"--rate={SAMPLE_RATE}",
            f"--channels={CHANNELS}",
            "--format=s16le",
            "--raw",
        ]
        source = str(self.settings.get("source", "")).strip()
        if source:
            cmd.append(f"--device={source}")

        # pylint: disable=consider-using-with
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self._runtime["parec_proc"] = proc
        return proc

    def _stop_parec(self):
        """Terminate parec subprocess if running"""
        proc = self._runtime["parec_proc"]
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            self._runtime["parec_proc"] = None

    def _read_audio_chunk(self):
        """Read one 80 ms PCM chunk from parec"""
        proc = self._start_parec()
        if proc.stdout is None:
            return b""
        data = proc.stdout.read(CHUNK_BYTES)
        if not data or len(data) < CHUNK_BYTES:
            self._stop_parec()
            return b""
        return data

    def _worker_loop(self):
        """Background loop listening for wake word or manual trigger"""
        cooldown_until = 0.0
        stop_event = self._runtime["stop_event"]
        trigger_event = self._runtime["trigger_event"]

        while not stop_event.is_set():
            if trigger_event.is_set():
                trigger_event.clear()
                self._handle_assist_session()
                cooldown_until = time.monotonic() + 1.5
                continue

            if not self._status["enabled"]:
                self._stop_parec()
                time.sleep(0.25)
                continue

            if (
                self._runtime["mww"] is None
                or self._runtime["reload_model_event"].is_set()
            ):
                try:
                    self._load_wakeword_model()
                except Exception as err:
                    logger.error("Failed to load wake word model: %s", err)
                    with self._runtime["state_lock"]:
                        self._status["error"] = str(err)
                        self._status["state"] = "error"
                    time.sleep(5)
                    continue

            chunk = self._read_audio_chunk()
            if not chunk:
                time.sleep(0.2)
                continue
            if time.monotonic() < cooldown_until:
                continue

            mww = self._runtime["mww"]
            features = self._runtime["mww_features"]
            for feat in features.process_streaming(chunk):
                prob = mww.process_streaming_prob(feat)
                if prob >= self._status["sensitivity"]:
                    logger.info(
                        "Wake word '%s' detected (prob=%.2f)",
                        self._status["wake_word"],
                        float(prob),
                    )
                    mww.reset()
                    features.reset()
                    self._handle_assist_session()
                    cooldown_until = time.monotonic() + 1.5
                    break

    @staticmethod
    def _build_chime_wav():
        """Generate a short two-tone WAV chime in memory"""
        buf = io.BytesIO()
        with wave.Wave_write(buf) as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(SAMPLE_RATE)
            frames = bytearray()
            for freq in (523.25, 783.99):  # C5 -> G5
                n_samples = int(SAMPLE_RATE * 0.08)
                for idx in range(n_samples):
                    env = 1.0 - (idx / n_samples)
                    sample = int(
                        12000 * env * math.sin(2 * math.pi * freq * idx / SAMPLE_RATE)
                    )
                    frames.extend(struct.pack("<h", sample))
            wav.writeframes(bytes(frames))
        return buf.getvalue()

    def _play_chime(self):
        """Play configured chime command or built-in two-tone chime"""
        chime_cmd = str(self.settings.get("chime_command", "")).strip()
        if chime_cmd.lower() in {"none", "off", "false"}:
            return
        if chime_cmd:
            try:
                # pylint: disable=consider-using-with
                subprocess.Popen(
                    shlex.split(chime_cmd),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception as err:
                logger.warning("Failed to run chime_command: %s", err)
            return

        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
            tmp.write(self._runtime["chime_wav"])
            tmp_path = tmp.name

        def _play_and_cleanup():
            try:
                self._play_audio_file(tmp_path)
            finally:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

        threading.Thread(target=_play_and_cleanup, daemon=True).start()

    def _handle_assist_session(self):
        """Run a Home Assistant Assist pipeline session"""
        ha_cfg = self._get_ha_config()
        if not ha_cfg[0] or not ha_cfg[1]:
            msg = "mqtt.homeassistant.url and mqtt.homeassistant.token are required"
            logger.error("Voice Assistant: %s", msg)
            with self._runtime["state_lock"]:
                self._status["error"] = msg
                self._status["state"] = "error"
            return

        self._play_chime()
        with self._runtime["state_lock"]:
            self._status["listening"] = True
            self._status["state"] = "listening"
            self._status["error"] = ""

        try:
            asyncio.run(self._run_assist_pipeline(*ha_cfg))
            logger.info("Assist session finished")
        except Exception as err:
            logger.error("Voice Assistant pipeline error: %s", err)
            with self._runtime["state_lock"]:
                self._status["error"] = str(err)
                self._status["state"] = "error"
        finally:
            with self._runtime["state_lock"]:
                self._status["listening"] = False
                if self._status["state"] != "error":
                    self._status["state"] = (
                        "idle" if self._status["enabled"] else "disabled"
                    )

    async def _ws_authenticate(self, ws, ha_token):
        """Authenticate against Home Assistant WebSocket API"""
        hello = await ws.receive_json()
        if hello.get("type") != "auth_required":
            raise RuntimeError(f"Unexpected HA websocket hello: {hello}")

        await ws.send_json({"type": "auth", "access_token": ha_token})
        auth_result = await ws.receive_json()
        if auth_result.get("type") != "auth_ok":
            raise RuntimeError(f"HA websocket auth failed: {auth_result}")

    async def _run_assist_pipeline(self, ha_url, ha_token, verify_ssl):
        """Stream audio to Home Assistant Assist WebSocket and play TTS response"""
        max_listen = float(self.settings.get("max_listen_seconds", 15))
        pipeline_id = str(self.settings.get("pipeline", "")).strip()

        logger.info("Starting Assist pipeline (pipeline=%s)", pipeline_id or "default")
        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(
                f"{ha_url}/api/websocket",
                heartbeat=30,
                ssl=verify_ssl,
            ) as ws:
                await self._ws_authenticate(ws, ha_token)
                logger.debug("Assist WebSocket authenticated")
                run_msg = {
                    "id": 1,
                    "type": "assist_pipeline/run",
                    "start_stage": "stt",
                    "end_stage": "tts",
                    "input": {"sample_rate": SAMPLE_RATE},
                }
                if pipeline_id:
                    run_msg["pipeline"] = pipeline_id
                await ws.send_json(run_msg)

                ctx = {
                    "stop_streaming": asyncio.Event(),
                    "stream_task": None,
                    "tts_url": "",
                    "max_listen": max_listen,
                }
                try:
                    await self._process_assist_events(ws, ctx)
                finally:
                    ctx["stop_streaming"].set()
                    if ctx["stream_task"] is not None:
                        await ctx["stream_task"]

                if ctx["tts_url"]:
                    await self._play_tts_url(
                        session, (ha_url, ha_token, verify_ssl), ctx["tts_url"]
                    )

    async def _process_assist_events(self, ws, ctx):
        """Receive and handle Assist pipeline events until run-end"""
        while not self._runtime["stop_event"].is_set():
            msg = await ws.receive(timeout=ctx["max_listen"] + 15)
            if msg.type != aiohttp.WSMsgType.TEXT:
                if msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                    logger.warning("Assist WebSocket %s", msg.type.name.lower())
                    break
                continue

            data = json.loads(msg.data)
            if data.get("type") == "result" and not data.get("success"):
                raise RuntimeError(f"Assist pipeline failed: {data}")
            if data.get("type") != "event":
                continue

            if self._handle_assist_event(ws, data.get("event", {}), ctx):
                break

    def _handle_assist_event(self, ws, event, ctx):
        """Handle a single Assist event; return True when pipeline finishes"""
        event_type = event.get("type")
        event_data = event.get("data", {})
        logger.debug("Assist event: %s", event_type)

        if event_type == "run-start":
            handler_id = event_data.get("runner_data", {}).get("stt_binary_handler_id")
            if handler_id is None:
                raise RuntimeError(
                    f"Missing stt_binary_handler_id in run-start: {event}"
                )
            logger.info("Assist listening (handler_id=%s)", handler_id)
            ctx["stream_task"] = asyncio.create_task(
                self._stream_audio(
                    ws, int(handler_id), ctx["stop_streaming"], ctx["max_listen"]
                )
            )
        elif event_type == "stt-end":
            ctx["stop_streaming"].set()
            speech = event_data.get("stt_output", {}).get("text", "") or ""
            logger.info("Assist STT: %s", speech)
            with self._runtime["state_lock"]:
                self._status["listening"] = False
                self._status["state"] = "processing"
                self._status["last_speech"] = speech
        elif event_type == "intent-end":
            speech_resp = (
                event_data.get("intent_output", {})
                .get("response", {})
                .get("speech", {})
                .get("plain", {})
                .get("speech", "")
            )
            if speech_resp:
                logger.info("Assist response: %s", speech_resp)
                with self._runtime["state_lock"]:
                    self._status["last_response"] = speech_resp
        elif event_type == "tts-end":
            ctx["tts_url"] = event_data.get("tts_output", {}).get("url", "")
        elif event_type == "error":
            raise RuntimeError(event_data.get("message", "Unknown Assist error"))
        elif event_type == "run-end":
            ctx["stop_streaming"].set()
            return True
        return False

    async def _stream_audio(self, ws, handler_id, stop_streaming, max_listen):
        """Stream 16 kHz PCM frames prefixed with stt_binary_handler_id"""
        prefix = bytes([handler_id])
        deadline = time.monotonic() + max_listen
        while not stop_streaming.is_set() and not self._runtime["stop_event"].is_set():
            if time.monotonic() >= deadline:
                # Empty payload with handler_id signals end of audio stream
                await ws.send_bytes(prefix)
                break
            chunk = await asyncio.to_thread(self._read_audio_chunk)
            if not chunk:
                await asyncio.sleep(0.05)
                continue
            await ws.send_bytes(prefix + chunk)

    async def _play_tts_url(self, session, ha_cfg, tts_url):
        """Download and play TTS audio from Home Assistant"""
        ha_url, ha_token, verify_ssl = ha_cfg
        full_url = tts_url if tts_url.startswith("http") else f"{ha_url}{tts_url}"
        headers = {"Authorization": f"Bearer {ha_token}"}
        with self._runtime["state_lock"]:
            self._status["state"] = "responding"

        async with session.get(full_url, headers=headers, ssl=verify_ssl) as resp:
            if resp.status != 200:
                logger.warning(
                    "Failed to fetch TTS audio (%s): HTTP %s", full_url, resp.status
                )
                return
            audio_bytes = await resp.read()

        suffix = ".mp3"
        content_type = resp.headers.get("Content-Type", "")
        if "wav" in content_type:
            suffix = ".wav"
        elif "ogg" in content_type:
            suffix = ".ogg"

        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
            tmp.write(audio_bytes)
            tmp_path = tmp.name

        try:
            logger.info("Playing Assist TTS response")
            await asyncio.to_thread(self._play_audio_file, tmp_path)
        finally:
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    def _play_audio_file(self, file_path):
        """Play an audio file using configured player or available system player"""
        custom_cmd = str(self.settings.get("player_command", "")).strip()
        if custom_cmd:
            cmd = shlex.split(custom_cmd.replace("{file}", file_path))
            if "{file}" not in custom_cmd:
                cmd.append(file_path)
        elif shutil.which("mpv"):
            cmd = ["mpv", "--no-video", "--really-quiet", file_path]
        elif shutil.which("ffplay"):
            cmd = ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", file_path]
        elif shutil.which("paplay"):
            cmd = ["paplay", file_path]
        else:
            logger.warning("No audio player found (mpv, ffplay, or paplay)")
            return

        subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
