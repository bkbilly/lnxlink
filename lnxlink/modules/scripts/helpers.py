"""A collection of helper functions"""
import importlib.metadata
import inspect
import logging
import os
import shutil
import subprocess
import sys

logger = logging.getLogger("lnxlink")


def _get_installer():
    """Get the installer tool name from package metadata"""
    try:
        dist = importlib.metadata.distribution("lnxlink")
        installer_file = dist.read_text("INSTALLER")
        if installer_file:
            return installer_file.strip()
    except Exception:
        pass
    return ""


def get_install_method():
    """Detect how lnxlink was installed"""
    path = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
    installer = _get_installer()
    if os.environ.get("FLATPAK_ID"):
        method = "flatpak"
    elif os.path.exists("/.dockerenv"):
        method = "docker"
    elif "pipx" in path:
        method = "pipx"
    elif "/uv/" in path or installer == "uv":
        method = "uv"
    elif (
        path.startswith("/usr/lib")
        and syscommand("pacman -Qq python-lnxlink", ignore_errors=True)[2] == 0
    ):
        method = "aur"
    elif path.startswith("/usr/lib"):
        method = "system"
    else:
        method = "pip"

    if os.path.exists(os.path.join(path, "lnxlink/edit.txt")):
        method += "_edit"

    return method


def get_version():
    """Get the current version and the path of the app"""
    pkg_name = __package__.split(".", maxsplit=1)[0] if __package__ else __name__
    try:
        version = importlib.metadata.version(pkg_name)
    except importlib.metadata.PackageNotFoundError:
        version = importlib.metadata.version("lnxlink")
    path = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
    if os.path.exists(os.path.join(path, "lnxlink/edit.txt")):
        version += "+edit"
        git_hash, _, return_code = syscommand(
            f"git -c safe.directory=* -C {path} rev-parse --short HEAD",
            ignore_errors=True,
        )
        if return_code == 0:
            version += f"-{git_hash}"
    return version, path


def _get_caller_file():
    """Find the filename of the caller outside helpers.py"""
    frame = inspect.currentframe()
    current_file = globals().get("__file__")
    while frame:
        if frame.f_code.co_filename != current_file:
            return os.path.basename(frame.f_code.co_filename)
        frame = frame.f_back
    return ""


# pylint: disable=consider-using-with,too-many-arguments,too-many-locals
def syscommand(
    command, ignore_errors=False, timeout=3, background=False, stdin=None, env=None
):
    """Global subprocess command"""
    caller = _get_caller_file()
    prefix = f"[{caller}] " if caller else ""
    logger.debug("%sExecuting command: %s", prefix, command)

    shell = not isinstance(command, list)

    if isinstance(stdin, str):
        stdin = stdin.encode("UTF-8")

    if background:
        proc = subprocess.Popen(
            command,
            shell=shell,
            stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        )
        if stdin is not None:
            try:
                proc.stdin.write(stdin)
                proc.stdin.close()
            except Exception:
                pass
        return "", "", 0

    stdout = b""
    stderr = b""
    returncode = 0
    timed_out = False

    try:
        result = subprocess.run(
            command,
            input=stdin,
            shell=shell,
            check=False,
            capture_output=True,
            timeout=timeout,
            env=env,
        )
        stdout = result.stdout
        stderr = result.stderr
        returncode = result.returncode

    except subprocess.TimeoutExpired as err:
        stdout = err.stdout or b""
        stderr = err.stderr or b""
        returncode = -1
        timed_out = True

    except FileNotFoundError as err:
        stdout = b""
        stderr = str(err).encode("UTF-8")
        returncode = 127

    stdout = stdout.decode("UTF-8", errors="replace").strip()
    stderr = stderr.decode("UTF-8", errors="replace").strip()

    if timed_out:
        stderr = f"{stderr}\nCommand timed out after {timeout} seconds".strip()

    if returncode != 0 and ignore_errors is False:
        if timed_out:
            logger.error("%sTimeout with command: %s (%s)", prefix, command, stderr)
        else:
            logger.error("%sError with command: %s (%s)", prefix, command, stderr)

    return stdout, stderr, returncode


def find_uv_bin():
    """Find the path to the uv binary, checking PATH, SUDO_USER, sys.executable, and user home dirs"""
    uv_path = shutil.which("uv")
    if uv_path:
        return uv_path

    homes = [os.path.expanduser("~")]

    # Check SUDO_USER home if running under sudo/root
    sudo_user = os.environ.get("SUDO_USER")
    if sudo_user:
        homes.append(os.path.expanduser(f"~{sudo_user}"))
        homes.append(f"/home/{sudo_user}")

    # Infer home directory from sys.executable if located under /home/
    if sys.executable.startswith("/home/"):
        parts = sys.executable.split("/")
        if len(parts) >= 3:
            homes.append(f"/home/{parts[2]}")

    # Check user directories under /home/
    if os.path.exists("/home"):
        try:
            for user in os.listdir("/home"):
                homes.append(os.path.join("/home", user))
        except Exception:
            pass

    candidates = []
    for home in homes:
        candidates.extend(
            [
                os.path.join(home, ".local", "bin", "uv"),
                os.path.join(home, ".cargo", "bin", "uv"),
            ]
        )
    candidates.extend(
        [
            "/usr/local/bin/uv",
            "/usr/bin/uv",
        ]
    )

    for candidate in candidates:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def import_install_package(package, req_version="", syspackage=None):
    """Imports a system package and if it doesn't exist, it gets installed"""
    if syspackage is None:
        syspackage = package

    try:
        current_version = importlib.metadata.version(package)
    except importlib.metadata.PackageNotFoundError:
        current_version = None

    if current_version is None or needs_update(current_version, req_version):
        package_version = f"{package}{req_version}"
        logger.info("Installing %s...", package_version)
        if not install_package(package_version, upgrade=True, quiet=True):
            try:
                if isinstance(syspackage, tuple):
                    return __import__(syspackage[0], fromlist=syspackage[1])
                return __import__(syspackage)
            except ModuleNotFoundError:
                logger.error("Can't install package %s", package)
                return None

    try:
        if isinstance(syspackage, tuple):
            return __import__(syspackage[0], fromlist=syspackage[1])
        return __import__(syspackage)
    except Exception as err:
        logger.error("Can't import package %s: %s", package, err)
        return None


def install_package(package, upgrade=True, editable=False, quiet=True, timeout=None):
    """Installs or upgrades a Python package using uv or pip with fallback"""
    uv_bin = find_uv_bin()
    returncode = -1

    flags = []
    if editable:
        flags.append("-e")
    if upgrade:
        flags.append("-U")
    if quiet:
        flags.append("--quiet")

    if uv_bin:
        args = (
            [
                uv_bin,
                "pip",
                "install",
                "--python",
                sys.executable,
                "--break-system-packages",
            ]
            + flags
            + [package]
        )
        _, _, returncode = syscommand(args, ignore_errors=True, timeout=timeout)

    if returncode != 0:
        args = (
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--break-system-packages",
            ]
            + flags
            + [package]
        )
        _, _, returncode = syscommand(args, ignore_errors=True, timeout=timeout)

    if returncode != 0:
        args = [sys.executable, "-m", "pip", "install"] + flags + [package]
        _, _, returncode = syscommand(args, ignore_errors=True, timeout=timeout)

    return returncode == 0


def needs_update(current_version, request_version):
    """Compares two version strings"""
    current_version = str(current_version).strip("><=~")
    request_version = str(request_version).strip("><=~")
    try:
        current_versions = [int(version) for version in current_version.split(".")]
    except (TypeError, ValueError):
        current_versions = [0]
    if request_version is None or request_version == "":
        return False
    try:
        request_versions = [int(version) for version in request_version.split(".")]
    except (TypeError, ValueError):
        return False
    for num in range(max(len(current_versions), len(request_versions))):
        cur_version = current_versions[num] if num < len(current_versions) else 0
        req_version = request_versions[num] if num < len(request_versions) else 0
        if req_version > cur_version:
            return True
        if req_version < cur_version:
            return False
    return False


def get_display_variable():
    """Get the DISPLAY variable"""
    display_var = os.environ.get("DISPLAY")
    if display_var:
        return display_var
    display_var, _, _ = syscommand("echo $DISPLAY")
    if display_var:
        return display_var
    other_displays, _, _ = syscommand(
        "sed -zn 's/^DISPLAY=//p' /proc/*/environ 2> /dev/null | LC_ALL=C sort -zu | tr '\\0' '\\n'"
    )
    other_displays = other_displays.split("\n")
    if len(other_displays) > 0:
        if other_displays[0] == "":
            other_displays[0] = None
        return other_displays[0]
    return None


def get_desktop_environment():
    """Return environment dict enriched with desktop session variables for GUI commands."""
    env = os.environ.copy()
    if env.get("XDG_CURRENT_DESKTOP") and (
        env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")
    ):
        return env

    desktop_keys = {
        "XDG_CURRENT_DESKTOP",
        "XDG_SESSION_DESKTOP",
        "XDG_SESSION_TYPE",
        "XDG_DATA_DIRS",
        "XDG_CONFIG_DIRS",
        "XDG_MENU_PREFIX",
        "DESKTOP_SESSION",
        "GNOME_DESKTOP_SESSION_ID",
        "KDE_FULL_SESSION",
        "KDE_SESSION_VERSION",
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "DBUS_SESSION_BUS_ADDRESS",
        "XAUTHORITY",
    }

    stdout, _, returncode = syscommand(
        ["systemctl", "--user", "show-environment"], ignore_errors=True
    )
    if returncode == 0 and stdout:
        for line in stdout.splitlines():
            key, sep, value = line.partition("=")
            if sep and key in desktop_keys and value:
                env[key] = value

    if not env.get("DISPLAY"):
        display_var = get_display_variable()
        if display_var:
            env["DISPLAY"] = display_var

    return env


def get_desktop_name():
    """Return lowercased desktop environment name from session environment variables."""
    env = get_desktop_environment()
    desktop_env = env.get("XDG_CURRENT_DESKTOP", "").lower()
    if not desktop_env:
        desktop_env = env.get("DESKTOP_SESSION", "").lower()
    return desktop_env or "unknown"


def get_session_type():
    """Return lowercased session type (e.g. 'x11', 'wayland') from environment."""
    env = get_desktop_environment()
    session_type = env.get("XDG_SESSION_TYPE", "").lower()
    if not session_type:
        if env.get("WAYLAND_DISPLAY"):
            return "wayland"
        if env.get("DISPLAY"):
            return "x11"
    return session_type or "unknown"


def text_to_topic(text):
    """Used for setting a text to be sent to mqtt topic"""
    text = text.lower()
    text = text.replace(" ", "_")
    text = text.replace("+", "")
    text = text.replace("*", "")
    text = text.replace("(", "")
    text = text.replace(")", "")
    text = text.replace("@", "")
    text = text.replace(":", "")
    text = text.replace("'", "")
    text = text.replace(".", "")
    return text
