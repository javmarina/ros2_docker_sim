"""
Non-UI utilities: process runner, ANSI color parser, network helpers,
SFTP upload, Dockerfile management, SSH terminal launcher, and guide content.
"""

import base64
import hashlib
import json
import logging
import os
import re
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PySide6 import QtCore, QtGui

logger = logging.getLogger("launcher")

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


# ---------------------------------------------------------------------------
# Process Runner (QThread wrapper for streaming subprocess output)
# ---------------------------------------------------------------------------


class ProcessRunnerSignals(QtCore.QObject):
    line_received = QtCore.Signal(str)
    progress_changed = QtCore.Signal(float, str)
    finished = QtCore.Signal(int)
    error = QtCore.Signal(str)


class ProcessRunnerThread(QtCore.QThread):
    def __init__(self, cmd: list[str], cwd: str | None = None):
        super().__init__()
        self.cmd = cmd
        self.cwd = cwd
        self.signals = ProcessRunnerSignals()
        self.proc: subprocess.Popen | None = None

    def run(self):
        try:
            self.proc = subprocess.Popen(
                self.cmd,
                cwd=self.cwd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                universal_newlines=True,
                creationflags=_NO_WINDOW,
            )
            for line in iter(self.proc.stdout.readline, ""):
                self.signals.line_received.emit(line)
            self.proc.stdout.close()
            rc = self.proc.wait()
            self.signals.finished.emit(rc)
        except Exception as e:
            self.signals.error.emit(str(e))

    def terminate_process(self):
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# ANSI escape code parser for QTextEdit (renders colors in log console)
# ---------------------------------------------------------------------------


class AnsiColorParser:
    ANSI_MAP = {
        30: QtGui.QColor("#4f5666"),
        31: QtGui.QColor("#e06c75"),
        32: QtGui.QColor("#98c379"),
        33: QtGui.QColor("#e5c07b"),
        34: QtGui.QColor("#61afef"),
        35: QtGui.QColor("#c678dd"),
        36: QtGui.QColor("#56b6c2"),
        37: QtGui.QColor("#abb2bf"),
        90: QtGui.QColor("#5c6370"),
        91: QtGui.QColor("#ff6c6b"),
        92: QtGui.QColor("#98be65"),
        93: QtGui.QColor("#da8548"),
        94: QtGui.QColor("#51afef"),
        95: QtGui.QColor("#a9a1e1"),
        96: QtGui.QColor("#46d9ff"),
        97: QtGui.QColor("#ffffff"),
    }
    REGEX = re.compile(r"(\x1b\[[0-9;]*[a-zA-Z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\))")

    def __init__(self, default_color: QtGui.QColor = QtGui.QColor("#e4e4e7")):
        self.default_color = default_color
        self.current_format = QtGui.QTextCharFormat()
        self.current_format.setForeground(self.default_color)

    def parse_to_cursor(self, text: str, cursor: QtGui.QTextCursor):
        for token in self.REGEX.split(text):
            if not token:
                continue
            if token.startswith("\x1b["):
                if token.endswith("m"):
                    params = [int(p) for p in token[2:-1].split(";") if p] if token[2:-1] else [0]
                    for code in params:
                        if code == 0:
                            self.current_format = QtGui.QTextCharFormat()
                            self.current_format.setForeground(self.default_color)
                        elif code == 1:
                            self.current_format.setFontWeight(QtGui.QFont.Weight.Bold)
                        elif code == 4:
                            self.current_format.setFontUnderline(True)
                        elif code in self.ANSI_MAP:
                            self.current_format.setForeground(self.ANSI_MAP[code])
                        elif code == 39:
                            self.current_format.setForeground(self.default_color)
            elif token.startswith("\x1b"):
                pass  # Ignore other escape sequences (e.g. OSC)
            else:
                clean = token.replace("\x07", "")
                if clean:
                    cursor.insertText(clean, self.current_format)


# ---------------------------------------------------------------------------
# Network utilities & TurtleBot 4 detection
# ---------------------------------------------------------------------------

DEFAULT_TURTLEBOT4_MAC = "e4:5f:01:bd:05:1a"


def get_connected_ssid() -> str | None:
    """Returns the currently connected Wi-Fi SSID, or None."""
    try:
        if sys.platform == "win32":
            # Try netsh first (fast)
            try:
                out = subprocess.check_output(
                    ["netsh", "wlan", "show", "interfaces"],
                    text=True,
                    errors="replace",
                    stderr=subprocess.DEVNULL,
                    creationflags=_NO_WINDOW,
                )
                for line in out.splitlines():
                    if "SSID" in line and "BSSID" not in line:
                        parts = line.split(":", 1)
                        if len(parts) == 2 and parts[1].strip():
                            return parts[1].strip()
            except Exception:
                pass
            # Fallback to PowerShell
            try:
                output = subprocess.check_output(
                    [
                        "powershell",
                        "-NoProfile",
                        "-Command",
                        "Get-NetConnectionProfile",
                    ],
                    text=True,
                    errors="replace",
                    stderr=subprocess.DEVNULL,
                    creationflags=_NO_WINDOW,
                )
                for line in output.splitlines():
                    if ":" in line:
                        key, _, value = line.partition(":")
                        if key.strip().lower() == "name" and value.strip():
                            return value.strip()
            except Exception:
                pass
        elif sys.platform == "darwin":
            cmd = [
                "/System/Library/PrivateFrameworks/Apple80211.framework/Versions/Current/Resources/airport",
                "-I",
            ]
            out = subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL)
            for line in out.splitlines():
                if "SSID:" in line and "BSSID" not in line:
                    return line.split(":", 1)[1].strip()
        else:
            for cmd in [
                ["iwgetid", "-r"],
                ["nmcli", "-t", "-f", "active,ssid", "dev", "wifi"],
            ]:
                try:
                    out = subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL)
                    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
                    if lines:
                        if cmd[0] == "nmcli":
                            for ln in lines:
                                if ln.startswith("yes:"):
                                    return ln.split(":", 1)[1]
                        else:
                            return lines[0]
                except Exception:
                    pass
    except Exception as e:
        logger.debug("Error al consultar SSID Wi-Fi: %s", e)
    return None


def get_local_ip() -> str:
    """Returns the local IP of the active network interface."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except Exception:
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:
            return "127.0.0.1"


def get_ip_from_mac(target_mac: str) -> str | None:
    """Scans the local ARP table for an IP associated with the given MAC address."""
    target_mac = target_mac.lower().replace("-", ":").strip()
    try:
        output = subprocess.check_output(
            ["arp", "-a"],
            text=True,
            errors="replace",
            stderr=subprocess.DEVNULL,
            creationflags=_NO_WINDOW,
        )
        for line in output.splitlines():
            if target_mac in line.lower().replace("-", ":"):
                match = re.search(r"(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})", line)
                if match:
                    return match.group(1)
    except Exception as e:
        logger.debug("Error al escanear tabla ARP: %s", e)
    return None


def _ping_cmd(ip: str, timeout: float) -> list[str]:
    """Builds a single-packet ping command for the current platform."""
    if sys.platform == "win32":
        return ["ping", "-n", "1", "-w", str(int(timeout * 1000)), ip]
    return ["ping", "-c", "1", "-W", str(max(1, int(timeout))), ip]


def ping_device(ip_address: str, timeout: float = 1.0) -> bool:
    """Checks whether a host is reachable via ICMP ping."""
    if not ip_address:
        return False
    try:
        output = subprocess.check_output(
            _ping_cmd(ip_address, timeout),
            text=True,
            errors="replace",
            stderr=subprocess.DEVNULL,
            creationflags=_NO_WINDOW,
        )
        # Windows ping.exe exits with 0 on ICMP Destination Net/Host Unreachable;
        # require an actual Echo Reply line (TTL=...) to confirm reachability.
        return bool(re.search(r"\bttl=\d+", output, re.IGNORECASE))
    except Exception:
        return False


def subnet_sweep(local_ip: str, timeout: float = 0.35) -> None:
    """Fast ICMP sweep over the local /24 subnet to populate the ARP table."""
    try:
        parts = local_ip.split(".")
        if len(parts) != 4:
            return
        prefix = ".".join(parts[:-1])
        own = int(parts[-1])
        ips = [f"{prefix}.{i}" for i in range(1, 255) if i != own]

        def _ping(ip):
            try:
                subprocess.run(
                    _ping_cmd(ip, timeout),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    creationflags=_NO_WINDOW,
                )
            except Exception:
                pass

        with ThreadPoolExecutor(max_workers=32) as executor:
            list(executor.map(_ping, ips))
    except Exception as e:
        logger.debug("Error en subnet_sweep: %s", e)


# ---------------------------------------------------------------------------
# SFTP incremental synchronization (rsync-like)
# ---------------------------------------------------------------------------

_SFTP_IGNORE_DIRS = {
    ".git",
    ".svn",
    "build",
    "install",
    "log",
    "__pycache__",
    ".vscode",
    ".idea",
    ".DS_Store",
}


class SyncStats(int):
    """
    Statistics for incremental SFTP synchronization (rsync-like).
    Inherits from int so `int(stats)` and `stats == uploaded` work seamlessly for backward compatibility.
    """

    uploaded: int
    skipped: int
    deleted: int

    def __new__(cls, uploaded: int = 0, skipped: int = 0, deleted: int = 0):
        obj = super().__new__(cls, uploaded)
        obj.uploaded = uploaded
        obj.skipped = skipped
        obj.deleted = deleted
        return obj

    @property
    def total_processed(self) -> int:
        return self.uploaded + self.skipped

    def __repr__(self) -> str:
        return (
            f"SyncStats(uploaded={self.uploaded}, skipped={self.skipped}, "
            f"deleted={self.deleted})"
        )


def _remote_mkdir_p(sftp, path: str, created_dirs: set[str] | None = None):
    """Recursively creates remote directories via SFTP, caching created paths."""
    clean = path.replace("\\", "/").rstrip("/")
    if not clean:
        return
    parts = [p for p in clean.split("/") if p]
    cur = "/" if clean.startswith("/") else ""
    for p in parts:
        cur = f"{cur.rstrip('/')}/{p}"
        if created_dirs is not None and cur in created_dirs:
            continue
        try:
            sftp.stat(cur)
        except OSError:
            try:
                sftp.mkdir(cur)
            except OSError:
                pass
        if created_dirs is not None:
            created_dirs.add(cur)


def _remote_rmtree(sftp, rpath: str) -> int:
    """Recursively removes a remote directory via SFTP. Returns count of deleted entries."""
    clean = rpath.replace("\\", "/").rstrip("/")
    count = 0
    try:
        items = sftp.listdir_attr(clean)
    except OSError:
        return count

    for attr in items:
        item_path = f"{clean}/{attr.filename}"
        if stat.S_ISDIR(attr.st_mode):
            count += _remote_rmtree(sftp, item_path)
        else:
            try:
                sftp.remove(item_path)
                count += 1
            except OSError:
                pass
    try:
        sftp.rmdir(clean)
        count += 1
    except OSError:
        pass
    return count


def sftp_upload_dir(
    sftp,
    local_dir: Path,
    remote_dir: str,
    delete_stale: bool = False,
    log_cb=None,
) -> SyncStats:
    """
    Synchronizes a local directory to a remote directory via SFTP incrementally (rsync-like).

    - Compares file size and modification time (mtime) to avoid re-uploading unchanged files.
    - Preserves file modification time on the remote server via sftp.utime().
    - If delete_stale is True, removes files/directories in remote_dir that do not exist locally.
    - Skips directories/files defined in _SFTP_IGNORE_DIRS (e.g. .git, build, install, __pycache__).

    Returns a SyncStats object (subclass of int) containing uploaded, skipped, and deleted counts.
    """
    created_dirs: set[str] = set()
    _remote_mkdir_p(sftp, remote_dir, created_dirs)

    uploaded = 0
    skipped = 0
    deleted = 0
    local_p = Path(local_dir).resolve()

    for root, dirs, files in os.walk(local_p):
        dirs[:] = [
            d for d in dirs
            if d not in _SFTP_IGNORE_DIRS and not d.startswith(".")
        ]
        rel = os.path.relpath(root, local_p).replace("\\", "/")
        dest_sub = remote_dir if rel == "." else f"{remote_dir}/{rel}"
        _remote_mkdir_p(sftp, dest_sub, created_dirs)

        # Retrieve remote directory contents for fast batch comparison
        try:
            remote_entries = {
                attr.filename: attr for attr in sftp.listdir_attr(dest_sub)
            }
        except OSError:
            remote_entries = {}

        local_files_valid = set()

        for f in files:
            if f.endswith((".pyc", ".swp", "~")) or f in _SFTP_IGNORE_DIRS or f.startswith("."):
                continue
            local_files_valid.add(f)
            src_file = os.path.join(root, f)
            dest_file = f"{dest_sub}/{f}"
            disp = f if rel == "." else f"{rel}/{f}"

            try:
                l_stat = os.stat(src_file)
                l_size = l_stat.st_size
                l_mtime = int(l_stat.st_mtime)
            except OSError as e:
                if log_cb:
                    log_cb(f"  [Advertencia] No se pudo leer {disp}: {e}\n")
                continue

            # Compare against existing remote entry
            r_attr = remote_entries.get(f)
            if r_attr and stat.S_ISREG(r_attr.st_mode):
                r_size = getattr(r_attr, "st_size", -1)
                r_mtime = getattr(r_attr, "st_mtime", 0)
                # 2-second tolerance for differing filesystem timestamp resolutions
                if r_size == l_size and abs((r_mtime or 0) - l_mtime) <= 2:
                    skipped += 1
                    continue

            action = "Actualizado" if r_attr else "Nuevo"
            if log_cb:
                log_cb(f"  -> [{action}] {disp}\n")

            sftp.put(src_file, dest_file)
            try:
                sftp.utime(dest_file, (int(l_stat.st_atime), l_mtime))
            except OSError:
                pass
            uploaded += 1

        # Delete remote files/folders that were deleted locally (rsync --delete behavior)
        if delete_stale:
            local_dirs_set = set(dirs)
            for name, r_attr in remote_entries.items():
                if name in _SFTP_IGNORE_DIRS or name.startswith("."):
                    continue
                disp = name if rel == "." else f"{rel}/{name}"
                if stat.S_ISDIR(r_attr.st_mode):
                    if name not in local_dirs_set:
                        del_cnt = _remote_rmtree(sftp, f"{dest_sub}/{name}")
                        deleted += del_cnt
                        if log_cb:
                            log_cb(f"  -> [Eliminado dir] {disp}/\n")
                elif stat.S_ISREG(r_attr.st_mode):
                    if name not in local_files_valid:
                        try:
                            sftp.remove(f"{dest_sub}/{name}")
                            deleted += 1
                            if log_cb:
                                log_cb(f"  -> [Eliminado] {disp}\n")
                        except OSError:
                            pass

    if log_cb and skipped > 0 and uploaded > 0:
        log_cb(f"  ({skipped} archivos sin cambios omitidos)\n")
    elif log_cb and skipped > 0 and uploaded == 0 and deleted == 0:
        log_cb(f"  (Todos los {skipped} archivos ya están actualizados; no fue necesario transferir nada)\n")

    return SyncStats(uploaded=uploaded, skipped=skipped, deleted=deleted)


def find_workspace_packages(ws_path: str | Path | None) -> list[tuple[str, Path]]:
    """
    Discovers valid ROS 2 package directories within the given workspace path.
    A directory qualifies if and only if it directly contains a 'package.xml' file.
    Loose files (e.g. .pdf, .zip, .txt) and directories without 'package.xml' are ignored.

    Returns a sorted list of (package_folder_name, package_path) tuples.
    """
    if not ws_path:
        return []
    p = Path(ws_path).resolve()
    if not p.is_dir():
        return []

    # 1. If the workspace root itself is a package
    if (p / "package.xml").is_file():
        return [(p.name, p)]

    search_dir = (p / "src") if (p / "src").is_dir() else p
    packages: dict[str, Path] = {}

    # 2. Check direct subdirectories under search_dir
    try:
        for entry in search_dir.iterdir():
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            if entry.name in _SFTP_IGNORE_DIRS:
                continue
            if (entry / "package.xml").is_file():
                packages[entry.name] = entry
    except Exception:
        pass

    # 3. If no direct subdirectories had package.xml, search deeper (nested packages)
    if not packages:
        try:
            for pkg_xml in search_dir.rglob("package.xml"):
                pkg_dir = pkg_xml.parent
                try:
                    rel_parts = pkg_dir.relative_to(search_dir).parts
                except ValueError:
                    continue
                if any(ign in rel_parts for ign in _SFTP_IGNORE_DIRS):
                    continue
                packages[pkg_dir.name] = pkg_dir
        except Exception:
            pass

    return sorted(packages.items(), key=lambda item: item[0])


def get_local_package_names(ws_path: str | Path | None) -> set[str]:
    """
    Scans a local workspace and returns the set of ROS 2 package folder names.
    Ignores loose files (.pdf, .zip, etc.) and folders without package.xml.
    """
    return {name for name, _ in find_workspace_packages(ws_path)}


# ---------------------------------------------------------------------------
# Robot SSH terminal launcher (platform-specific, no Qt dependency)
# ---------------------------------------------------------------------------


def _cleanup_temp_file(fpath: str, delay: float = 15.0):
    """Deletes a temp file after a delay, in a background thread."""

    def _worker():
        time.sleep(delay)
        try:
            if os.path.exists(fpath):
                os.remove(fpath)
        except Exception:
            pass

    threading.Thread(target=_worker, daemon=True).start()


def _clean_stale_askpass_files():
    """Removes orphaned askpass temp files from previous sessions."""
    try:
        for old in Path(tempfile.gettempdir()).glob("tb4_askpass_*"):
            try:
                if old.is_file():
                    old.unlink(missing_ok=True)
            except Exception:
                pass
    except Exception:
        pass


def _write_askpass(content: str, suffix: str) -> str:
    """Writes a self-deleting SSH_ASKPASS helper script and returns its path."""
    path = os.path.join(
        tempfile.gettempdir(),
        f"tb4_askpass_{os.getpid()}_{int(time.time() * 1000)}.{suffix}",
    )
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    if suffix == "sh":
        os.chmod(path, 0o700)
    _cleanup_temp_file(path)
    return path


def _close_ssh_quietly(client) -> None:
    """Closes an SSHClient instance ignoring any cleanup errors."""
    if client is None:
        return
    try:
        client.close()
    except Exception:
        pass


def _ssh_retry_loop(
    host: str,
    port: int = 22,
    username: str = "ubuntu",
    password: str | None = None,
    timeout: float = 10.0,
    banner_timeout: float = 15.0,
    auth_timeout: float = 15.0,
    max_attempts: int = 4,
    retry_delay: float = 1.0,
    keepalive_interval: int = 15,
    log_cb: Callable[[str], None] | None = None,
    log_prefix: str = "[SSH]",
    operation_cb: Callable | None = None,
    should_retry_cb: Callable[[Exception], bool] | None = None,
):
    """
    Shared retry loop for Paramiko SSH connections and operations.

    When a password is provided, agent and local key probing are disabled first so
    multiple local SSH keys cannot exhaust MaxAuthTries and cause premature
    'No existing session' disconnects; falls back once to local keys if the server
    rejects password authentication (BadAuthenticationType).
    """
    import paramiko

    def _log(msg: str) -> None:
        if log_cb:
            try:
                log_cb(msg)
            except Exception:
                pass

    attempts = max(1, int(max_attempts))
    effective_password = password if password else None
    has_password = effective_password is not None
    use_keys = not has_password
    tried_key_fallback = False
    last_exc: Exception | None = None

    attempt = 0
    while attempt < attempts:
        attempt += 1
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        connected = False
        try:
            client.connect(
                host,
                port=port,
                username=username,
                password=effective_password,
                timeout=timeout,
                banner_timeout=banner_timeout,
                auth_timeout=auth_timeout,
                allow_agent=use_keys,
                look_for_keys=use_keys,
            )
            connected = True
            transport = (
                client.get_transport() if hasattr(client, "get_transport") else None
            )
            if (
                transport is not None
                and keepalive_interval > 0
                and hasattr(transport, "set_keepalive")
            ):
                transport.set_keepalive(keepalive_interval)

            if operation_cb is None:
                return client
            try:
                return operation_cb(client)
            finally:
                _close_ssh_quietly(client)
        except paramiko.BadAuthenticationType:
            _close_ssh_quietly(client)
            if not connected and has_password and not use_keys and not tried_key_fallback:
                tried_key_fallback = True
                use_keys = True
                attempt -= 1
                _log(
                    f"{log_prefix} El servidor rechazó contraseña; "
                    "probando autenticación con claves SSH locales...\n"
                )
                continue
            raise
        except paramiko.AuthenticationException:
            _close_ssh_quietly(client)
            raise
        except Exception as e:
            _close_ssh_quietly(client)
            last_exc = e
            can_retry = should_retry_cb(e) if should_retry_cb is not None else True
            if not can_retry or attempt >= attempts:
                raise
            delay = max(0.0, float(retry_delay)) * attempt
            _log(
                f"{log_prefix} Intento {attempt}/{attempts} fallido ({e}). "
                f"Reintentando en {delay:.1f}s...\n"
            )
            if delay > 0:
                time.sleep(delay)

    assert last_exc is not None
    raise last_exc


def connect_ssh_with_retries(
    host: str,
    port: int = 22,
    username: str = "ubuntu",
    password: str | None = None,
    timeout: float = 10.0,
    banner_timeout: float = 15.0,
    auth_timeout: float = 15.0,
    max_attempts: int = 4,
    retry_delay: float = 1.0,
    keepalive_interval: int = 15,
    log_cb: Callable[[str], None] | None = None,
    log_prefix: str = "[SSH]",
):
    """Connects to an SSH server using Paramiko with automatic retries on transient errors."""
    return _ssh_retry_loop(
        host=host,
        port=port,
        username=username,
        password=password,
        timeout=timeout,
        banner_timeout=banner_timeout,
        auth_timeout=auth_timeout,
        max_attempts=max_attempts,
        retry_delay=retry_delay,
        keepalive_interval=keepalive_interval,
        log_cb=log_cb,
        log_prefix=log_prefix,
        operation_cb=None,
    )


def run_ssh_with_retries(
    host: str,
    port: int = 22,
    username: str = "ubuntu",
    password: str | None = None,
    operation_cb: Callable | None = None,
    timeout: float = 10.0,
    banner_timeout: float = 15.0,
    auth_timeout: float = 15.0,
    max_attempts: int = 4,
    retry_delay: float = 1.0,
    keepalive_interval: int = 15,
    log_cb: Callable[[str], None] | None = None,
    log_prefix: str = "[SSH]",
    should_retry_cb: Callable[[Exception], bool] | None = None,
):
    """
    Runs an operation over a fresh Paramiko SSHClient, retrying on transient
    connection/session failures (e.g. 'No existing session') and always closing
    the client afterwards.
    """
    return _ssh_retry_loop(
        host=host,
        port=port,
        username=username,
        password=password,
        timeout=timeout,
        banner_timeout=banner_timeout,
        auth_timeout=auth_timeout,
        max_attempts=max_attempts,
        retry_delay=retry_delay,
        keepalive_interval=keepalive_interval,
        log_cb=log_cb,
        log_prefix=log_prefix,
        operation_cb=operation_cb,
        should_retry_cb=should_retry_cb,
    )


def open_robot_ssh_terminal(
    ip: str, user: str, password: str, port: str, remote_ws: str
) -> tuple[bool, str]:
    """
    Opens a native SSH terminal window to the robot.
    Returns (success, message).
    """
    port_opt = f"-p {port}" if port and port != "22" else ""

    remote_init_cmd = (
        "if [ -f /opt/ros/humble/setup.bash ]; then source /opt/ros/humble/setup.bash; "
        "elif [ -f /opt/ros/jazzy/setup.bash ]; then source /opt/ros/jazzy/setup.bash; fi; "
        "if [ -f ~/turtlebot4_ws/install/setup.bash ]; then "
        "source ~/turtlebot4_ws/install/setup.bash; echo '[ROS 2] Entorno cargado: ~/turtlebot4_ws/install/setup.bash'; "
        f"elif [ -f {remote_ws}/install/setup.bash ]; then "
        f"source {remote_ws}/install/setup.bash; echo '[ROS 2] Entorno cargado: {remote_ws}/install/setup.bash'; "
        "fi; exec bash"
    )

    _clean_stale_askpass_files()
    auth_mode = "con autenticación automática" if password else "solicitando contraseña"
    auth_opts = (
        "-o PreferredAuthentications=password,keyboard-interactive,publickey "
        if password
        else ""
    )
    ssh = (
        "ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null "
        "-o ConnectTimeout=10 -o ConnectionAttempts=3 "
        "-o ServerAliveInterval=15 -o ServerAliveCountMax=3 "
        f"{auth_opts}{port_opt} -t {user}@{ip}"
    )
    sh_askpass = f"#!/bin/sh\necho '{password}'\n"

    if sys.platform == "win32":
        title = f'cmd.exe /c start "TurtleBot 4 SSH ({user}@{ip})" '
        if password:
            askpass_path = _write_askpass(
                f"@echo off\r\necho {password.replace('%', '%%')}\r\n", "cmd"
            )
            cmd = (
                f'{title}cmd.exe /c "set "SSH_ASKPASS={askpass_path}" && '
                f'set "SSH_ASKPASS_REQUIRE=force" && '
                f'{ssh} "{remote_init_cmd}" || pause"'
            )
        else:
            cmd = f'{title}{ssh} "{remote_init_cmd}"'
        subprocess.Popen(cmd, shell=True)
        return True, f"Ventana SSH iniciada para {user}@{ip} ({auth_mode})"

    elif sys.platform == "darwin":
        env = ""
        if password:
            askpass_path = _write_askpass(sh_askpass, "sh")
            env = f'export SSH_ASKPASS=\\"{askpass_path}\\" SSH_ASKPASS_REQUIRE=force; '
        script = f'tell application "Terminal" to do script "{env}{ssh} \\"{remote_init_cmd}\\""'
        subprocess.Popen(["osascript", "-e", script])
        return True, f"Terminal SSH lanzada para {user}@{ip} (macOS, {auth_mode})"

    else:  # Linux
        ssh_cmd = f"{ssh} '{remote_init_cmd}'"
        if password and shutil.which("sshpass"):
            ssh_cmd = f"sshpass -p '{password}' {ssh_cmd}"
        elif password:
            askpass_path = _write_askpass(sh_askpass, "sh")
            ssh_cmd = f"env SSH_ASKPASS='{askpass_path}' SSH_ASKPASS_REQUIRE=force {ssh_cmd}"

        for term in [
            "x-terminal-emulator",
            "gnome-terminal",
            "konsole",
            "xfce4-terminal",
            "xterm",
        ]:
            if shutil.which(term):
                subprocess.Popen([term, "-e", f'bash -c "{ssh_cmd}"'])
                return (
                    True,
                    f"Terminal SSH lanzada para {user}@{ip} (Linux, {auth_mode})",
                )

        return (
            False,
            "No se encontró ningún emulador de terminal compatible en el sistema.",
        )


# ---------------------------------------------------------------------------
# ROS 2 SSH Topic Relay (Robot <-> Docker RViz2 over single TCP/SSH stream)
# ---------------------------------------------------------------------------

_RELAY_MAGIC = b"TB4RLY01"

_REMOTE_RELAY_AGENT_PY = r'''
import json, os, struct, sys, threading
import rclpy
from rclpy.qos import DurabilityPolicy, HistoryPolicy, QoSProfile, ReliabilityPolicy
from rosidl_runtime_py.utilities import get_message

ALLOWED_TYPES = {
    "tf2_msgs/msg/TFMessage",
    "sensor_msgs/msg/LaserScan",
    "nav_msgs/msg/Odometry",
    "nav_msgs/msg/OccupancyGrid",
    "map_msgs/msg/OccupancyGridUpdate",
    "nav_msgs/msg/Path",
    "sensor_msgs/msg/JointState",
    "geometry_msgs/msg/PoseArray",
    "geometry_msgs/msg/PoseStamped",
    "geometry_msgs/msg/PoseWithCovarianceStamped",
    "geometry_msgs/msg/PolygonStamped",
    "visualization_msgs/msg/Marker",
    "visualization_msgs/msg/MarkerArray",
    "nav2_msgs/msg/ParticleCloud",
}
ALLOWED_STRING_TOPICS = {"/robot_description"}
ALLOWED_PC2_TOPICS = {"/mobile_base/sensors/bumper_pointcloud"}
REVERSE_TOPICS = {"/initialpose", "/goal_pose", "/clicked_point"}

out = sys.stdout.buffer
out_lock = threading.Lock()
out.write(b"TB4RLY01")
out.flush()


def send_reg(tid, meta):
    hdr = json.dumps({"id": tid, **meta}).encode("utf-8")
    body = struct.pack(">BH", 1, len(hdr)) + hdr
    frame = struct.pack(">I", len(body)) + body
    with out_lock:
        out.write(frame)
        out.flush()


def send_msg(tid, raw_bytes):
    body = struct.pack(">BH", 0, tid) + raw_bytes
    frame = struct.pack(">I", len(body)) + body
    with out_lock:
        out.write(frame)
        out.flush()


def recv_exact(stream, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            raise EOFError()
        buf.extend(chunk)
    return bytes(buf)


rclpy.init()
node = rclpy.create_node("_rviz_ssh_relay_remote")
subs = {}
next_tid = 1
rev_pubs = {}
rev_lock = threading.Lock()


def poll_topics():
    global next_tid
    self_name = node.get_name()
    for topic, types in node.get_topic_names_and_types():
        if not types or topic in REVERSE_TOPICS or topic.startswith("/oakd"):
            continue
        mtype = types[0]
        if not (
            mtype in ALLOWED_TYPES
            or (mtype == "std_msgs/msg/String" and topic in ALLOWED_STRING_TOPICS)
            or (mtype == "sensor_msgs/msg/PointCloud2" and topic in ALLOWED_PC2_TOPICS)
        ):
            continue
        pubs = [p for p in node.get_publishers_info_by_topic(topic) if p.node_name != self_name]
        if not pubs:
            if topic in subs:
                node.destroy_subscription(subs.pop(topic)[0])
            continue
        use_be = any(p.qos_profile.reliability == ReliabilityPolicy.BEST_EFFORT for p in pubs)
        use_tl = all(p.qos_profile.durability == DurabilityPolicy.TRANSIENT_LOCAL for p in pubs)
        rel_int = 1 if use_be else 0
        dur_int = 1 if use_tl else 2
        if topic in subs:
            old_sub, old_type, old_rel, old_dur, tid = subs[topic]
            if old_type == mtype and old_rel == rel_int and old_dur == dur_int:
                continue
            node.destroy_subscription(old_sub)
        else:
            tid = next_tid
            next_tid += 1
        try:
            cls = get_message(mtype)
        except Exception:
            continue
        is_latched = dur_int == 1 or mtype == "nav_msgs/msg/OccupancyGrid" or topic == "/robot_description"
        depth = 50 if topic in ("/tf", "/tf_static") else (1 if is_latched else 10)
        qos = QoSProfile(
            reliability=ReliabilityPolicy.BEST_EFFORT if use_be else ReliabilityPolicy.RELIABLE,
            durability=DurabilityPolicy.TRANSIENT_LOCAL if use_tl else DurabilityPolicy.VOLATILE,
            history=HistoryPolicy.KEEP_LAST,
            depth=depth,
        )
        send_reg(tid, {"topic": topic, "type": mtype, "dur": dur_int, "rel": rel_int})
        sub = node.create_subscription(cls, topic, (lambda t_id: lambda raw: send_msg(t_id, raw))(tid), qos, raw=True)
        subs[topic] = (sub, mtype, rel_int, dur_int, tid)


def stdin_loop():
    inp = sys.stdin.buffer
    try:
        while True:
            (plen,) = struct.unpack(">I", recv_exact(inp, 4))
            body = recv_exact(inp, plen)
            op, val = struct.unpack(">BH", body[:3])
            if op == 1:
                hdr = json.loads(body[3:3 + val].decode("utf-8"))
                tid = hdr["id"]
                cls = get_message(hdr["type"])
                with rev_lock:
                    if tid not in rev_pubs:
                        qos = QoSProfile(
                            reliability=ReliabilityPolicy.RELIABLE,
                            durability=DurabilityPolicy.VOLATILE,
                            history=HistoryPolicy.KEEP_LAST,
                            depth=5,
                        )
                        rev_pubs[tid] = node.create_publisher(cls, hdr["topic"], qos)
            elif op == 0:
                with rev_lock:
                    pub = rev_pubs.get(val)
                if pub is not None:
                    pub.publish(body[3:])
    except Exception:
        pass
    os._exit(0)


threading.Thread(target=stdin_loop, daemon=True).start()
node.create_timer(1.0, poll_topics)
poll_topics()
try:
    rclpy.spin(node)
except KeyboardInterrupt:
    pass
'''

_LOCAL_RELAY_CLIENT_PY = r'''
import json, socket, struct, sys, threading, time
import rclpy
from rclpy.qos import DurabilityPolicy, HistoryPolicy, QoSProfile, ReliabilityPolicy
from rosidl_runtime_py.utilities import get_message

PORT = int(sys.argv[2])
REVERSE_SPECS = {
    "/initialpose": "geometry_msgs/msg/PoseWithCovarianceStamped",
    "/goal_pose": "geometry_msgs/msg/PoseStamped",
    "/clicked_point": "geometry_msgs/msg/PointStamped",
}

rclpy.init()
node = rclpy.create_node("_rviz_ssh_relay_local")

sock = None
for _ in range(35):
    try:
        sock = socket.create_connection(("host.docker.internal", PORT), timeout=3.0)
        sock.settimeout(None)
        break
    except Exception:
        time.sleep(0.3)

if sock is None:
    sys.exit(1)

send_lock = threading.Lock()


def send_frame(body):
    frame = struct.pack(">I", len(body)) + body
    with send_lock:
        sock.sendall(frame)


def recv_exact(n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError()
        buf.extend(chunk)
    return bytes(buf)


if recv_exact(8) != b"TB4RLY01":
    sys.exit(1)

rev_tid = 1
for r_topic, r_type in REVERSE_SPECS.items():
    try:
        r_cls = get_message(r_type)
        hdr = json.dumps({"id": rev_tid, "topic": r_topic, "type": r_type}).encode("utf-8")
        send_frame(struct.pack(">BH", 1, len(hdr)) + hdr)
        r_qos = QoSProfile(
            reliability=ReliabilityPolicy.RELIABLE,
            durability=DurabilityPolicy.VOLATILE,
            history=HistoryPolicy.KEEP_LAST,
            depth=5,
        )
        node.create_subscription(
            r_cls,
            r_topic,
            (lambda tid: lambda raw: send_frame(struct.pack(">BH", 0, tid) + raw))(rev_tid),
            r_qos,
            raw=True,
        )
        rev_tid += 1
    except Exception:
        pass

stop_spin = threading.Event()


def _spin_loop():
    while not stop_spin.is_set() and rclpy.ok():
        try:
            rclpy.spin_once(node, timeout_sec=0.1)
        except Exception:
            break


spin_thread = threading.Thread(target=_spin_loop, daemon=True)
spin_thread.start()

pubs = {}
topic_pubs = {}
try:
    while rclpy.ok():
        (plen,) = struct.unpack(">I", recv_exact(4))
        body = recv_exact(plen)
        op, val = struct.unpack(">BH", body[:3])
        if op == 1:
            hdr = json.loads(body[3:3 + val].decode("utf-8"))
            tid = hdr["id"]
            topic = hdr["topic"]
            mtype = hdr["type"]
            if topic in topic_pubs and topic_pubs[topic][0] == mtype:
                pubs[tid] = topic_pubs[topic][1]
                continue
            try:
                cls = get_message(mtype)
            except Exception:
                continue
            is_latched = (
                hdr.get("dur") == 1
                or mtype == "nav_msgs/msg/OccupancyGrid"
                or topic in ("/tf_static", "/robot_description")
            )
            depth = 50 if topic in ("/tf", "/tf_static") else (1 if is_latched else 10)
            qos = QoSProfile(
                reliability=ReliabilityPolicy.RELIABLE,
                durability=DurabilityPolicy.TRANSIENT_LOCAL if is_latched else DurabilityPolicy.VOLATILE,
                history=HistoryPolicy.KEEP_LAST,
                depth=depth,
            )
            pub = node.create_publisher(cls, topic, qos)
            topic_pubs[topic] = (mtype, pub)
            pubs[tid] = pub
        elif op == 0:
            pub = pubs.get(val)
            if pub is not None:
                pub.publish(body[3:])
except EOFError:
    pass
except Exception as exc:
    sys.stderr.write(f"[relay-local] {exc}\n")
finally:
    stop_spin.set()
    spin_thread.join(timeout=1.0)
    try:
        sock.close()
    except Exception:
        pass
    try:
        node.destroy_node()
    except Exception:
        pass
    try:
        if rclpy.ok():
            rclpy.shutdown()
    except Exception:
        pass
'''


def build_local_relay_shell_cmd(relay_port: int) -> str:
    """Builds the background shell command that starts the local ROS 2 relay client inside Docker."""
    client_b64 = base64.b64encode(_LOCAL_RELAY_CLIENT_PY.encode("utf-8")).decode("ascii")
    return (
        "python3 -u -c 'import base64,sys; exec(base64.b64decode(sys.argv[1]))' "
        f"'{client_b64}' {int(relay_port)} >/tmp/ros2_relay.log 2>&1 & "
    )


class RobotTopicRelayBridge:
    """
    SSH-tunneled ROS 2 topic relay between a physical TurtleBot 4 and the Docker RViz2 container.

    Overcomes Docker Desktop bridge NAT, robot-side usb0/wlan0 binding, Create 3 private
    usb0 subnet isolation (192.168.186.2), and RViz2 Durability/Reliability QoS mismatches.
    """

    def __init__(
        self,
        robot_ip: str,
        user: str = "ubuntu",
        password: str = "turtlebot4",
        port: int = 22,
        domain_id: str = "0",
        remote_ws: str = "~/turtlebot4_ws",
        bind_host: str | None = None,
        log_cb: Callable[[str], None] | None = None,
    ):
        self.robot_ip = robot_ip
        self.user = user
        self.password = password
        self.port = int(port)
        self.domain_id = str(domain_id or "0").strip() or "0"
        self.remote_ws = remote_ws or "~/turtlebot4_ws"
        if bind_host is not None:
            self.bind_host = bind_host
        elif sys.platform.startswith("linux"):
            self.bind_host = "0.0.0.0"
        else:
            self.bind_host = "127.0.0.1"
        self.log_cb = log_cb

        self.local_port: int | None = None
        self._stop_event = threading.Event()
        self._srv_sock: socket.socket | None = None
        self._client_sock: socket.socket | None = None
        self._client_lock = threading.Lock()
        self._ssh = None
        self._chan = None
        self._exec_streams = None

        self._reg_frames: dict[int, bytes] = {}
        self._latched_tids: dict[int, str] = {}
        self._latched_frames: dict[int, bytes] = {}
        self._tf_static_frames: list[bytes] = []

    def _log(self, msg: str) -> None:
        if self.log_cb:
            try:
                self.log_cb(msg)
            except Exception:
                pass

    @staticmethod
    def _recv_exact_chan(chan, n: int, initial_buf: bytearray) -> bytes:
        while len(initial_buf) < n:
            chunk = chan.recv(max(4096, n - len(initial_buf)))
            if not chunk:
                raise EOFError("SSH relay stream closed")
            initial_buf.extend(chunk)
        out = bytes(initial_buf[:n])
        del initial_buf[:n]
        return out

    def start(self, timeout: float = 10.0) -> int:
        """Starts the SSH agent on the robot and local TCP relay server. Returns local port."""
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((self.bind_host, 0))
        srv.listen(2)
        srv.settimeout(1.0)
        self._srv_sock = srv
        self.local_port = int(srv.getsockname()[1])

        buf = bytearray()
        try:
            ssh = connect_ssh_with_retries(
                host=self.robot_ip,
                port=self.port,
                username=self.user,
                password=self.password,
                timeout=timeout,
                max_attempts=3,
                retry_delay=1.0,
                log_cb=self._log,
                log_prefix="[Relay ROS 2]",
            )
            self._ssh = ssh

            ws_candidates = ["~/turtlebot4_ws", "~/ros2_ws"]
            if self.remote_ws and self.remote_ws.rstrip("/") not in ws_candidates:
                ws_candidates.insert(0, self.remote_ws.rstrip("/"))
            ws_setup = " ".join(
                f"if [ -f {w}/install/setup.bash ]; then source {w}/install/setup.bash >/dev/null 2>&1; fi;"
                for w in ws_candidates
            )

            agent_b64 = base64.b64encode(_REMOTE_RELAY_AGENT_PY.encode("utf-8")).decode("ascii")
            remote_cmd = (
                "bash -c '"
                "if [ -f /opt/ros/humble/setup.bash ]; then source /opt/ros/humble/setup.bash >/dev/null 2>&1; "
                "elif [ -f /opt/ros/jazzy/setup.bash ]; then source /opt/ros/jazzy/setup.bash >/dev/null 2>&1; fi; "
                "if [ -f /etc/turtlebot4/setup.bash ]; then source /etc/turtlebot4/setup.bash >/dev/null 2>&1; fi; "
                f"{ws_setup} "
                f"export ROS_DOMAIN_ID={self.domain_id} RMW_IMPLEMENTATION=rmw_cyclonedds_cpp; unset CYCLONEDDS_URI; "
                f"exec python3 -u -c \"import base64,sys; exec(base64.b64decode(sys.argv[1]))\" {agent_b64}"
                "'"
            )

            transport = ssh.get_transport() if hasattr(ssh, "get_transport") else None
            if transport is not None:
                chan = transport.open_session(timeout=timeout)
                chan.exec_command(remote_cmd)
            elif hasattr(ssh, "exec_command"):
                # Keep strong references to stdin/stdout/stderr ChannelFile wrappers so GC
                # does not close stdin and trigger premature EOF on the remote agent.
                self._exec_streams = ssh.exec_command(remote_cmd)
                chan = self._exec_streams[1].channel
            else:
                raise RuntimeError("SSH transport not available")
            self._chan = chan
            chan.settimeout(timeout)

            deadline = time.monotonic() + timeout
            while True:
                idx = buf.find(_RELAY_MAGIC)
                if idx != -1:
                    del buf[: idx + len(_RELAY_MAGIC)]
                    break
                if len(buf) > 16384 or time.monotonic() > deadline:
                    raise TimeoutError("Timed out waiting for robot relay handshake")
                chunk = chan.recv(4096)
                if not chunk:
                    err_txt = ""
                    while chan.recv_stderr_ready():
                        err_txt += chan.recv_stderr(4096).decode("utf-8", errors="replace")
                    raise RuntimeError(
                        f"Robot relay agent exited prematurely{': ' + err_txt.strip() if err_txt.strip() else ''}"
                    )
                buf.extend(chunk)
        except Exception:
            self.stop()
            raise

        chan.settimeout(None)
        threading.Thread(target=self._stderr_pump, daemon=True).start()
        threading.Thread(target=self._ssh_to_client_pump, args=(buf,), daemon=True).start()
        threading.Thread(target=self._accept_loop, daemon=True).start()
        return self.local_port

    def _stderr_pump(self) -> None:
        chan = self._chan
        if not chan:
            return
        try:
            while not self._stop_event.is_set():
                data = chan.recv_stderr(4096)
                if not data:
                    break
                text = data.decode("utf-8", errors="replace").strip()
                if text:
                    logger.debug("[Relay Robot stderr] %s", text)
        except Exception:
            pass

    def _ssh_to_client_pump(self, initial_buf: bytearray) -> None:
        chan = self._chan
        if not chan:
            return
        buf = bytearray(initial_buf)
        try:
            while not self._stop_event.is_set():
                len_bytes = self._recv_exact_chan(chan, 4, buf)
                (plen,) = struct.unpack(">I", len_bytes)
                body = self._recv_exact_chan(chan, plen, buf)
                full_frame = len_bytes + body

                op, val = struct.unpack(">BH", body[:3])
                with self._client_lock:
                    if op == 1:
                        hdr = json.loads(body[3:3 + val].decode("utf-8"))
                        tid = hdr["id"]
                        topic = hdr["topic"]
                        mtype = hdr["type"]
                        self._reg_frames[tid] = full_frame
                        if (
                            hdr.get("dur") == 1
                            or mtype == "nav_msgs/msg/OccupancyGrid"
                            or topic in ("/tf_static", "/robot_description")
                        ):
                            self._latched_tids[tid] = topic
                    elif op == 0 and val in self._latched_tids:
                        if self._latched_tids[val] == "/tf_static":
                            self._tf_static_frames.append(full_frame)
                            if len(self._tf_static_frames) > 16:
                                self._tf_static_frames = self._tf_static_frames[-16:]
                        else:
                            self._latched_frames[val] = full_frame

                    sock = self._client_sock
                    if sock is not None:
                        try:
                            sock.sendall(full_frame)
                        except OSError:
                            try:
                                sock.close()
                            except OSError:
                                pass
                            self._client_sock = None
        except Exception as e:
            if not self._stop_event.is_set():
                logger.debug("Relay SSH stream ended: %s", e)

    def _accept_loop(self) -> None:
        srv = self._srv_sock
        if not srv:
            return
        while not self._stop_event.is_set():
            try:
                conn, _ = srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break

            with self._client_lock:
                if self._client_sock is not None:
                    try:
                        self._client_sock.close()
                    except OSError:
                        pass
                try:
                    conn.sendall(_RELAY_MAGIC)
                    for frame in self._reg_frames.values():
                        conn.sendall(frame)
                    for frame in self._tf_static_frames:
                        conn.sendall(frame)
                    for frame in self._latched_frames.values():
                        conn.sendall(frame)
                    self._client_sock = conn
                except OSError:
                    try:
                        conn.close()
                    except OSError:
                        pass
                    continue

            threading.Thread(target=self._client_to_ssh_pump, args=(conn,), daemon=True).start()

    def _client_to_ssh_pump(self, conn: socket.socket) -> None:
        try:
            while not self._stop_event.is_set():
                data = conn.recv(65536)
                if not data:
                    break
                chan = self._chan
                if chan is None:
                    break
                chan.sendall(data)
        except Exception:
            pass
        finally:
            with self._client_lock:
                if self._client_sock is conn:
                    self._client_sock = None
            try:
                conn.close()
            except OSError:
                pass

    def stop(self) -> None:
        """Stops the local server, closes client sockets, and terminates the remote SSH agent."""
        self._stop_event.set()
        with self._client_lock:
            if self._client_sock is not None:
                try:
                    self._client_sock.close()
                except OSError:
                    pass
                self._client_sock = None
        if self._srv_sock is not None:
            try:
                self._srv_sock.close()
            except OSError:
                pass
            self._srv_sock = None
        if self._chan is not None:
            try:
                self._chan.close()
            except Exception:
                pass
            self._chan = None
        self._exec_streams = None
        if self._ssh is not None:
            try:
                self._ssh.close()
            except Exception:
                pass
            self._ssh = None


# ---------------------------------------------------------------------------
# Dockerfile content and sync
# ---------------------------------------------------------------------------

def _assets_digest() -> str:
    """Digest of the files COPY'd into the image, so editing them changes the Dockerfile hash."""
    root = Path(__file__).parent
    files = [
        root / "turtlebot4_nodock.launch.py",
        *root.joinpath("worlds").rglob("*"),
        *root.joinpath("maps").rglob("*"),
    ]
    h = hashlib.sha256()
    for f in sorted(p for p in files if p.is_file()):
        h.update(f.relative_to(root).as_posix().encode() + f.read_bytes())
    return h.hexdigest()[:16]


DOCKERFILE_CONTENT = r"""# Dockerfile for University Course on Navigation and ROS 2 Humble
FROM osrf/ros:humble-desktop-full

ENV DEBIAN_FRONTEND=noninteractive
ENV RCUTILS_COLORIZED_OUTPUT=1
ENV RMW_IMPLEMENTATION=rmw_cyclonedds_cpp
ENV ROS_DOMAIN_ID=0

# Install Navigation2, SLAM Toolbox, TurtleBot4 dependencies, and Ignition Gazebo
RUN echo "=== [1/3] Actualizando repositorios APT ===" && \
    apt-get update && \
    echo "=== [2/3] Instalando dependencias de ROS 2 y utilidades del sistema ===" && \
    apt-get install -y --no-install-recommends \
        --verbose-versions \
        -o Dpkg::Use-Pty=0 \
        ros-humble-navigation2 \
        ros-humble-nav2-bringup \
        ros-humble-slam-toolbox \
        ros-humble-robot-localization \
        ros-humble-turtlebot4-simulator \
        ros-humble-turtlebot4-desktop \
        ros-humble-turtlebot4-navigation \
        ros-humble-turtlebot4-description \
        ros-humble-turtlebot4-viz \
        ros-humble-irobot-create-nodes \
        ros-humble-teleop-twist-keyboard \
        ros-humble-joint-state-publisher-gui \
        ros-humble-xacro \
        ros-humble-twist-mux \
        ros-humble-controller-manager \
        ros-humble-ros2-control \
        ros-humble-ros2-controllers \
        ros-humble-rmw-cyclonedds-cpp \
        ros-humble-aruco-msgs \
        python3-colcon-common-extensions \
        python3-rosdep \
        x11-apps \
        mesa-utils \
        libgl1 \
        libglx-mesa0 \
        libgl1-mesa-dri \
        novnc \
        websockify \
        xvfb \
        x11vnc \
        openbox \
        nano \
        gedit \
        git \
        wget \
        curl \
        net-tools \
    && echo "=== [3/3] Limpiando cache de APT ===" \
    && rm -rf /var/lib/apt/lists/*

ENV ROBOT_MODEL=turtlebot4
ENV LP_NUM_THREADS=8
ENV IGN_GAZEBO_RESOURCE_PATH=/opt/ros/humble/share/turtlebot4_ignition_bringup/worlds:/opt/ros/humble/share/irobot_create_ignition_bringup/worlds:/opt/ros/humble/share
ENV GZ_SIM_RESOURCE_PATH=/opt/ros/humble/share/turtlebot4_ignition_bringup/worlds:/opt/ros/humble/share/irobot_create_ignition_bringup/worlds:/opt/ros/humble/share
ENV IGN_GUI_PLUGIN_PATH=/opt/ros/humble/share/turtlebot4_ignition_gui_plugins/lib:/opt/ros/humble/share/irobot_create_ignition_plugins/lib

# Configurar Ignition Fuel en modo local/offline para evitar latencias de red y chequeos DNS externos
RUN mkdir -p /root/.ignition/fuel && \
    printf -- "---\nservers: []\ncache:\n  path: /root/.ignition/fuel\n" > /root/.ignition/fuel/config.yaml

# Launch file sin dock, mundos (SDF) y mapas (YAML/PNG) de la asignatura
COPY turtlebot4_nodock.launch.py /opt/ros/humble/share/turtlebot4_ignition_bringup/launch/
COPY worlds/ /opt/ros/humble/share/turtlebot4_ignition_bringup/worlds/
COPY maps/ /opt/ros/humble/share/turtlebot4_navigation/maps/
# Eliminar panel HMI innecesario en la GUI de Gazebo
RUN sed -i '/<plugin filename=.*Hmi/,/<\/plugin>/d' /opt/ros/humble/share/turtlebot4_ignition_bringup/gui/*/gui.config
LABEL org.nav_course.assets_digest="@ASSETS_DIGEST@"

EXPOSE 6080
WORKDIR /ros2_ws

RUN echo "source /opt/ros/humble/setup.bash" >> /root/.bashrc \
    && echo "if [ -f /ros2_ws/install/setup.bash ]; then source /ros2_ws/install/setup.bash; fi" >> /root/.bashrc

CMD ["/bin/bash"]
""".replace("@ASSETS_DIGEST@", _assets_digest())


def ensure_dockerfile_sync(workspace_dir: Path) -> Path:
    """
    Ensures the on-disk Dockerfile is in sync with DOCKERFILE_CONTENT.
    Returns the build directory path.
    """
    from docker_service import DockerService  # deferred to avoid circular imports

    dockerfile_root = workspace_dir / "Dockerfile"
    if dockerfile_root.exists():
        build_dir = workspace_dir
        target_file = dockerfile_root
    else:
        build_dir = workspace_dir / ".docker_build"
        build_dir.mkdir(parents=True, exist_ok=True)
        target_file = build_dir / "Dockerfile"

    content_hash = DockerService.compute_dockerfile_hash(DOCKERFILE_CONTENT)
    effective_content = DOCKERFILE_CONTENT
    label_line = f'LABEL {DockerService.DOCKERFILE_HASH_LABEL}="{content_hash}"'
    if label_line not in effective_content:
        cmd_marker = 'CMD ["/bin/bash"]'
        if cmd_marker in effective_content:
            effective_content = effective_content.replace(
                cmd_marker, f"{label_line}\n\n{cmd_marker}"
            )
        else:
            effective_content += f"\n{label_line}\n"

    try:
        current = target_file.read_text(encoding="utf-8") if target_file.exists() else ""
        if current.strip() != effective_content.strip():
            target_file.write_text(effective_content, encoding="utf-8")
        if build_dir != workspace_dir:
            src_root = Path(__file__).parent
            for item in ["turtlebot4_nodock.launch.py", "worlds", "maps"]:
                src = src_root / item
                dst = build_dir / item
                if src.is_file():
                    shutil.copy2(src, dst)
                elif src.is_dir():
                    if dst.exists():
                        shutil.rmtree(dst)
                    shutil.copytree(src, dst)
    except Exception as e:
        logger.warning("No se pudo sincronizar Dockerfile en %s: %s", target_file, e)

    return build_dir


# ---------------------------------------------------------------------------
# Student guide (Markdown content)
# ---------------------------------------------------------------------------

GUIDE_MARKDOWN = """# Guía de Simulación y Navegación ROS 2 Humble

Este entorno ejecuta **ROS 2 Humble**, **Ignition Gazebo** y **Navigation2 (Nav2)** dentro de un contenedor Docker con interfaz gráfica accesible directamente desde el navegador web (noVNC).

---

### 1. Interfaz Gráfica Web (Gazebo y RViz2)
- No necesitas instalar servidores X11 (XQuartz o VcXsrv) en tu ordenador.
- Al iniciar la simulación, el navegador se abrirá automáticamente en:
  **`http://localhost:6080/vnc.html`**
- En esa pestaña interactuarás con el escritorio virtual con Gazebo Sim y RViz2.

---

### 2. Terminal Docker Nativo (Windows Terminal / PowerShell)
- Pulsa el botón **"Abrir Terminal Docker"** en la barra de acciones superior.
- Se abrirá automáticamente una ventana de terminal conectada al contenedor.
- El entorno de ROS 2 ya está cargado con los paquetes del sistema y tu workspace:
  - `ros2 topic list`
  - `ros2 run teleop_twist_keyboard teleop_twist_keyboard`
  - `ros2 topic echo /odom`

---

### 3. Espacio de Trabajo (Workspace en Windows)
- La carpeta seleccionada en "Espacio de Trabajo" se monta automáticamente en:
  **`/ros2_ws/src`**
- Puedes editar tus paquetes y nodos de ROS 2 en Windows usando tu editor preferido (VS Code, etc.).
- Cualquier cambio en Windows se sincroniza instantáneamente con Docker.
- Para compilar tus paquetes, pulsa **"Compilar Workspace"** o escribe `colcon build` en la terminal. Para limpiar una compilación anterior y reconstruir desde cero, pulsa **"Limpiar compilación"** en la pestaña de Comandos rápidos.

---

### 4. Modo Solo Contenedor (Modo Libre / Sin Simulación)
- Si deseas desarrollar, compilar o ejecutar tus propios launch files y nodos sin la sobrecarga de una simulación completa de Gazebo o Nav2:
  - Selecciona el escenario: **"Solo contenedor (sin procesos / modo libre)"**.
  - Pulsa el botón **"Iniciar contenedor"**.
  - El contenedor arrancará con el workspace montado en `/ros2_ws/src` y abrirá automáticamente una terminal interactiva nativa.
  - El servidor gráfico noVNC permanece disponible en segundo plano: si ejecutas `rviz2` o cualquier herramienta GUI desde la consola, podrás interactuar con ella pulsando **"Interfaz web (noVNC)"**.

---

### 5. Guía Rápida de Prácticas

#### A. Mapeo con SLAM Toolbox
1. Selecciona el escenario: **"Gazebo Sim + SLAM Toolbox (Modo mapeo)"**.
2. Pulsa **"Iniciar Simulación"**.
3. Abre una terminal con **"Abrir Terminal Docker"** y pilota el robot:
   `ros2 run teleop_twist_keyboard teleop_twist_keyboard`
4. Una vez completado el mapa, guárdalo desde el plugin de SLAM en RViz2 o desde la terminal.

#### B. Navegación Autónoma con Nav2
1. Selecciona el escenario: **"Gazebo Sim + Nav2 (Navegación completa y RViz2)"**.
2. Pulsa **"Iniciar Simulación"**.
3. En RViz2, fija la posición inicial estimada con la herramienta **"2D Pose Estimate"**.
4. Envía metas de navegación pulsando **"Nav2 Goal"** en el mapa.
"""
