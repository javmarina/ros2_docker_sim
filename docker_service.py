"""
Servicio Docker para el Launcher de ROS 2 Humble.
Gestiona el ciclo de vida del contenedor, volúmenes, descarga/construcción de imágenes
y la apertura de terminales interactivas (Windows Terminal / PowerShell / CMD).
"""

import hashlib
import logging
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
from collections.abc import Callable
from enum import Enum
from pathlib import Path

logger = logging.getLogger("docker_service")


class DockerState(Enum):
    """Estados del ciclo de vida del servicio de Docker."""

    NOT_RUNNING = "NOT_RUNNING"
    STARTING = "STARTING"
    RUNNING = "RUNNING"

    @property
    def is_running(self) -> bool:
        return self == DockerState.RUNNING

    @property
    def is_starting(self) -> bool:
        return self == DockerState.STARTING

    @property
    def is_not_running(self) -> bool:
        return self == DockerState.NOT_RUNNING


class ContainerState(Enum):
    """Estados del ciclo de vida del contenedor de simulación."""

    NOT_RUNNING = "NOT_RUNNING"
    STARTING = "STARTING"
    RUNNING = "RUNNING"
    STOPPING = "STOPPING"

    @property
    def is_running(self) -> bool:
        return self == ContainerState.RUNNING

    @property
    def is_starting(self) -> bool:
        return self == ContainerState.STARTING

    @property
    def is_stopping(self) -> bool:
        return self == ContainerState.STOPPING

    @property
    def is_not_running(self) -> bool:
        return self == ContainerState.NOT_RUNNING

    @property
    def is_busy(self) -> bool:
        """Indica si el contenedor está en un estado de transición (iniciando o deteniéndose)."""
        return self in (ContainerState.STARTING, ContainerState.STOPPING)


DEFAULT_CONTAINER_NAME = "ros2_humble_nav_sim"
DOCKERFILE_HASH_LABEL = "org.nav_course.dockerfile_hash"
COURSE_IMAGE_NAME = "ros2-humble-nav-course:latest"
DEFAULT_NOVNC_PORT = 6080
# Named volumes persisting colcon output -> mount point inside the container
BUILD_CACHE_VOLUMES = {
    "ros2_humble_build_cache": "/ros2_ws/build",
    "ros2_humble_install_cache": "/ros2_ws/install",
    "ros2_humble_log_cache": "/ros2_ws/log",
}
WIN32_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
WIN32_NEW_CONSOLE = subprocess.CREATE_NEW_CONSOLE if sys.platform == "win32" else 0


def _run(args: list[str], timeout: float) -> subprocess.CompletedProcess:
    """Runs a docker CLI command capturing text output, never raising on non-zero exit."""
    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
        creationflags=WIN32_NO_WINDOW,
    )


class DockerService:
    """Encapsula todas las operaciones con el daemon de Docker y ejecución de procesos."""

    DOCKERFILE_HASH_LABEL = DOCKERFILE_HASH_LABEL

    @staticmethod
    def get_host_os() -> str:
        system = platform.system().lower()
        if "darwin" in system:
            return "mac"
        elif "windows" in system:
            return "windows"
        return "linux"

    @staticmethod
    def get_host_ip_for_target(target_ip: str = "8.8.8.8") -> str:
        """Obtiene la IP local de la máquina anfitriona usada para alcanzar target_ip."""
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect((target_ip, 80))
                return s.getsockname()[0]
        except Exception:
            return "127.0.0.1"

    @classmethod
    def get_host_ip(cls) -> str:
        """Obtiene la IP local de la máquina anfitriona."""
        return cls.get_host_ip_for_target("8.8.8.8")

    @staticmethod
    def _windows_docker_dirs() -> list[Path]:
        """Standard Docker Desktop install directories on Windows."""
        local = Path(os.environ.get("LOCALAPPDATA", ""))
        pf = Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
        pf86 = Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"))
        pdata = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData"))
        return [
            local / "Programs" / "DockerDesktop",
            local / "Programs" / "Docker",
            pf / "Docker" / "Docker",
            Path(r"C:\Program Files\Docker\Docker"),
            pf86 / "Docker" / "Docker",
            pdata / "DockerDesktop",
        ]

    @classmethod
    def ensure_docker_in_path(cls) -> None:
        """
        Asegura que el ejecutable de docker esté disponible en PATH.
        Si no se encuentra (habitual en instalaciones per-user sin admin en Windows
        o consolas abiertas antes de la instalación), busca en las rutas estándar conocidas
        y añade dinámicamente la carpeta 'resources/bin' a os.environ['PATH'].
        """
        if shutil.which("docker"):
            return

        host_os = cls.get_host_os()
        if host_os == "windows":
            candidates_bin = [d / "resources" / "bin" for d in cls._windows_docker_dirs()]
            for p in candidates_bin:
                if (p / "docker.exe").is_file():
                    logger.info(
                        "Auto-detectada ruta bin de Docker en Windows: %s. Añadiendo a PATH.",
                        p,
                    )
                    os.environ["PATH"] = f"{p}{os.pathsep}{os.environ.get('PATH', '')}"
                    return

            # Si encontramos Docker Desktop.exe mediante registro u otras rutas, probar su subcarpeta resources/bin
            desktop_exe = cls.find_docker_desktop_path()
            if desktop_exe:
                fallback_bin = desktop_exe.parent / "resources" / "bin"
                if (fallback_bin / "docker.exe").is_file():
                    logger.info(
                        "Auto-detectada ruta bin de Docker desde Desktop.exe: %s. Añadiendo a PATH.",
                        fallback_bin,
                    )
                    os.environ["PATH"] = f"{fallback_bin}{os.pathsep}{os.environ.get('PATH', '')}"
                    return

        elif host_os == "mac":
            mac_bins = [
                Path("/usr/local/bin"),
                Path("/opt/homebrew/bin"),
                Path("/Applications/Docker.app/Contents/Resources/bin"),
                Path.home() / ".docker" / "bin",
            ]
            for p in mac_bins:
                if (p / "docker").is_file():
                    os.environ["PATH"] = f"{p}:{os.environ.get('PATH', '')}"
                    return

    @classmethod
    def check_docker_installed(cls, timeout: float = 4.0) -> tuple[bool, str]:
        """Comprueba si el binario de docker está instalado y en el PATH."""
        cls.ensure_docker_in_path()
        try:
            res = _run(["docker", "--version"], timeout)
            if res.returncode == 0:
                return True, res.stdout.strip()
            return False, "Docker no está instalado o no se encuentra en el PATH."
        except subprocess.TimeoutExpired:
            return False, "Tiempo de espera agotado al verificar Docker en el PATH."
        except FileNotFoundError:
            return False, "Docker no encontrado en el PATH del sistema."
        except Exception as e:
            return False, str(e)

    @classmethod
    def is_docker_desktop_process_running(cls) -> bool:
        """
        Comprueba de forma no bloqueante (en ~3-10ms) si los procesos de Docker Desktop
        o del daemon de Docker están activos en el sistema operativo anfitrión.
        """
        host_os = cls.get_host_os()
        if host_os == "windows":
            try:
                import ctypes
                from ctypes import wintypes

                TH32CS_SNAPPROCESS = 0x00000002

                class PROCESSENTRY32(ctypes.Structure):
                    _fields_ = [
                        ("dwSize", wintypes.DWORD),
                        ("cntUsage", wintypes.DWORD),
                        ("th32ProcessID", wintypes.DWORD),
                        ("th32DefaultHeapID", ctypes.c_void_p),
                        ("th32ModuleID", wintypes.DWORD),
                        ("cntThreads", wintypes.DWORD),
                        ("th32ParentProcessID", wintypes.DWORD),
                        ("pcPriClassBase", wintypes.LONG),
                        ("dwFlags", wintypes.DWORD),
                        ("szExeFile", ctypes.c_char * 260),
                    ]

                hSnap = ctypes.windll.kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
                if hSnap == -1 or not hSnap:
                    return True
                pe = PROCESSENTRY32()
                pe.dwSize = ctypes.sizeof(PROCESSENTRY32)
                found = False
                target_names = (
                    b"docker desktop.exe",
                    b"com.docker.backend.exe",
                    b"com.docker.proxy.exe",
                    b"dockerd.exe",
                )
                if ctypes.windll.kernel32.Process32First(hSnap, ctypes.byref(pe)):
                    while True:
                        name_lower = pe.szExeFile.lower()
                        if any(t in name_lower for t in target_names):
                            found = True
                            break
                        if not ctypes.windll.kernel32.Process32Next(hSnap, ctypes.byref(pe)):
                            break
                ctypes.windll.kernel32.CloseHandle(hSnap)
                return found
            except Exception:
                return True
        elif host_os == "mac":
            try:
                res = subprocess.run(
                    ["pgrep", "-i", "docker"],
                    stdout=subprocess.PIPE,
                    check=False,
                    timeout=1.0,
                )
                return res.returncode == 0
            except Exception:
                return True
        else:
            try:
                res = subprocess.run(
                    ["pgrep", "-x", "dockerd"],
                    stdout=subprocess.PIPE,
                    check=False,
                    timeout=1.0,
                )
                return res.returncode == 0
            except Exception:
                return True

    @classmethod
    def is_docker_pipe_ready(cls) -> bool:
        """
        En Windows, comprueba de forma instantánea (< 1ms) si el canal IPC (Named Pipe)
        de Docker Desktop ('\\\\.\\pipe\\docker_engine') ya existe y está escuchando.
        Evita que 'docker version' se cuelgue esperando un pipe inexistente durante el arranque.
        """
        host_os = cls.get_host_os()
        if host_os != "windows" or os.environ.get("DOCKER_HOST"):
            return True
        try:
            import ctypes

            res = ctypes.windll.kernel32.WaitNamedPipeW(r"\\.\pipe\docker_engine", 50)
            if res != 0:
                return True
            # ERROR_FILE_NOT_FOUND (2): el pipe no ha sido creado aún
            return ctypes.windll.kernel32.GetLastError() != 2
        except Exception:
            return True

    @classmethod
    def get_docker_status(cls, timeout: float = 2.5) -> tuple[DockerState, str]:
        """
        Determina de forma rápida, robusta y tipada el estado del servicio Docker
        (RUNNING, STARTING, NOT_RUNNING) junto con un mensaje descriptivo.
        """
        cls.ensure_docker_in_path()

        # 1. Comprobación instantánea de procesos del sistema (~3-10ms)
        process_running = cls.is_docker_desktop_process_running()
        if not process_running:
            return DockerState.NOT_RUNNING, "Docker Desktop no está en ejecución."

        # 2. En Windows, si el proceso corre pero el Named Pipe no existe aún, el motor está arrancando (< 1ms)
        if not cls.is_docker_pipe_ready():
            return (
                DockerState.STARTING,
                "Docker Desktop se está iniciando (arrancando motor)...",
            )

        # 3. El Named Pipe existe: verificar si el daemon responde con la versión
        try:
            res = _run(["docker", "version", "--format", "{{.Server.Version}}"], timeout)
            v = res.stdout.strip()
            if res.returncode == 0 and v and "<no value>" not in v:
                return DockerState.RUNNING, f"Docker activo (v{v})"

            if res.returncode == 0:
                return DockerState.RUNNING, "Docker activo"

            # El proceso de Docker Desktop está activo (comprobado arriba) pero el daemon aún no responde
            return DockerState.STARTING, "Docker Desktop se está iniciando..."
        except subprocess.TimeoutExpired:
            if cls.is_docker_desktop_process_running():
                return (
                    DockerState.STARTING,
                    "Docker Desktop se está iniciando (el motor aún no responde)...",
                )
            return (
                DockerState.NOT_RUNNING,
                "Tiempo de espera agotado al conectar con el daemon de Docker.",
            )
        except Exception as e:
            return DockerState.NOT_RUNNING, str(e)

    @classmethod
    def check_docker_running(cls, timeout: float = 2.5) -> tuple[bool, str]:
        """
        Comprueba de forma rápida si el daemon de Docker está activo.
        Mantiene compatibilidad devolviendo (bool, str).
        """
        state, msg = cls.get_docker_status(timeout=timeout)
        return state.is_running, msg

    @classmethod
    def is_docker_installed(cls, timeout: float = 4.0) -> bool:
        """Comprueba de forma rápida si Docker está instalado."""
        installed, _ = cls.check_docker_installed(timeout=timeout)
        return installed

    @classmethod
    def is_docker_running(cls, timeout: float = 2.5) -> bool:
        """Comprueba de forma rápida si el daemon de Docker está en ejecución."""
        running, _ = cls.check_docker_running(timeout=timeout)
        return running

    @classmethod
    def get_docker_state(cls, timeout: float = 2.5) -> DockerState:
        """Determina el estado actual de Docker como DockerState enum (RUNNING, STARTING, NOT_RUNNING)."""
        installed = cls.is_docker_installed(timeout=1.5)
        if not installed:
            return DockerState.NOT_RUNNING
        state, _ = cls.get_docker_status(timeout=timeout)
        return state

    @classmethod
    def find_docker_desktop_path(cls) -> Path | None:
        """Busca la ruta del ejecutable de Docker Desktop en el sistema."""
        host_os = cls.get_host_os()
        if host_os == "windows":
            candidates = [d / "Docker Desktop.exe" for d in cls._windows_docker_dirs()]
            for p in candidates:
                if p.is_file():
                    return p

            # Buscar en PATH
            which_p = shutil.which("Docker Desktop.exe") or shutil.which("Docker Desktop")
            if which_p:
                p = Path(which_p)
                if p.is_file():
                    return p

            # Buscar ruta en el registro de Windows
            reg_cand = cls._find_docker_in_windows_registry()
            if reg_cand:
                return reg_cand

        elif host_os == "mac":
            mac_cand = Path("/Applications/Docker.app")
            if mac_cand.exists():
                return mac_cand

        return None

    @staticmethod
    def _find_docker_in_windows_registry() -> Path | None:
        """Consulta directa en el registro de desinstalación de Windows."""
        try:
            import winreg

            sub_keys = [
                r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Docker Desktop",
                r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\DockerDesktop",
            ]
            for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                for sub_key in sub_keys:
                    try:
                        with winreg.OpenKey(root, sub_key) as k:
                            loc, _ = winreg.QueryValueEx(k, "InstallLocation")
                            cand = Path(loc) / "Docker Desktop.exe"
                            if cand.is_file():
                                return cand
                    except OSError:
                        continue
        except Exception:
            pass
        return None

    @classmethod
    def start_docker_desktop(cls) -> tuple[bool, str]:
        """
        Inicia Docker Desktop en el sistema anfitrión si no está corriendo.
        Retorna (éxito, mensaje).
        """
        state, _ = cls.get_docker_status(timeout=2.0)
        if state == DockerState.RUNNING:
            return True, "Docker Desktop ya se encuentra en ejecución."

        if state == DockerState.STARTING or cls.is_docker_desktop_process_running():
            return True, "Docker Desktop ya se encuentra iniciando."

        host_os = cls.get_host_os()
        if host_os == "windows":
            exe_path = cls.find_docker_desktop_path()
            if not exe_path:
                return False, (
                    "No se encontró el ejecutable de Docker Desktop en las ubicaciones estándar.\n"
                    "Por favor comprueba que Docker Desktop esté instalado en tu sistema Windows."
                )

            logger.info("Iniciando Docker Desktop desde: %s", exe_path)
            try:
                # Usar os.startfile para ejecución no bloqueante desacoplada de la consola
                if hasattr(os, "startfile"):
                    os.startfile(str(exe_path))
                else:
                    subprocess.Popen([str(exe_path)], close_fds=True)
                logger.info("Comando de arranque de Docker Desktop enviado al sistema.")
                return True, "Arrancando Docker Desktop en Windows..."
            except Exception as e:
                logger.warning("Fallo al iniciar con startfile, intentando con Popen: %s", e)
                try:
                    subprocess.Popen([str(exe_path)], close_fds=True)
                    logger.info("Comando de arranque de Docker Desktop enviado vía Popen.")
                    return True, "Arrancando Docker Desktop en Windows..."
                except Exception as e2:
                    logger.error("Error al arrancar Docker Desktop: %s", e2, exc_info=True)
                    return False, f"No se pudo arrancar Docker Desktop: {e2}"

        elif host_os == "mac":
            try:
                subprocess.Popen(["open", "-a", "Docker"])
                return True, "Arrancando Docker en macOS..."
            except Exception as e:
                return False, f"Error al arrancar Docker en macOS: {e}"

        else:
            # Linux: intentar iniciar el servicio docker
            try:
                subprocess.Popen(["sudo", "systemctl", "start", "docker"])
                return True, "Iniciando servicio Docker (systemctl)..."
            except Exception as e:
                return False, f"Error al iniciar servicio Docker en Linux: {e}"

    @staticmethod
    def is_container_running(
        container_name: str = DEFAULT_CONTAINER_NAME, timeout: float = 3.0
    ) -> bool:
        """Verifica si el contenedor especificado está actualmente en ejecución."""
        try:
            res = _run(["docker", "ps", "-q", "-f", f"name=^{container_name}$"], timeout)
            return bool(res.stdout.strip())
        except Exception:
            return False

    @classmethod
    def get_container_state(
        cls, container_name: str = DEFAULT_CONTAINER_NAME, timeout: float = 3.0
    ) -> ContainerState:
        """Determina el estado actual del contenedor como ContainerState enum."""
        return (
            ContainerState.RUNNING
            if cls.is_container_running(container_name, timeout=timeout)
            else ContainerState.NOT_RUNNING
        )

    @staticmethod
    def is_image_available(image_name: str = COURSE_IMAGE_NAME, timeout: float = 5.0) -> bool:
        """Verifica si la imagen existe localmente en Docker."""
        try:
            res = _run(["docker", "image", "inspect", image_name], timeout)
            return res.returncode == 0
        except Exception:
            return False

    @staticmethod
    def compute_dockerfile_hash(content: str) -> str:
        """
        Calcula un hash SHA256 determinista del contenido del Dockerfile.
        Normaliza saltos de línea (CRLF/LF) y descarta líneas en blanco
        y comentarios iniciales para evitar falsos positivos de reconstrucción.
        """
        normalized_lines = []
        for line in content.splitlines():
            line = line.strip()
            if (
                not line
                or line.startswith("#")
                or line.startswith(f"LABEL {DOCKERFILE_HASH_LABEL}")
            ):
                continue
            normalized_lines.append(line)
        normalized_text = "\n".join(normalized_lines)
        return hashlib.sha256(normalized_text.encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def get_image_label(image_name: str, label_name: str, timeout: float = 5.0) -> str | None:
        """Obtiene el valor de una etiqueta de metadatos de una imagen Docker."""
        try:
            cmd = [
                "docker",
                "inspect",
                "--format",
                f'{{{{index .Config.Labels "{label_name}"}}}}',
                image_name,
            ]
            result = _run(cmd, timeout)
            if result.returncode == 0:
                val = result.stdout.strip()
                if val and val != "<no value>":
                    return val
            return None
        except Exception:
            return None

    @classmethod
    def is_image_up_to_date(
        cls,
        image_name: str = COURSE_IMAGE_NAME,
        expected_hash: str = "",
        fallback_hash: str | None = None,
    ) -> bool:
        """
        Verifica si la imagen Docker local existe y contiene todas las capas esperadas.
        Comprueba la etiqueta de metadatos embebida en la imagen Docker
        o, alternativamente, el fallback_hash guardado en la configuración.
        """
        if not expected_hash:
            return cls.is_image_available(image_name)
        if not cls.is_image_available(image_name):
            return False

        # Comprobar etiqueta Docker de la imagen
        actual_label = cls.get_image_label(image_name, DOCKERFILE_HASH_LABEL)
        if actual_label and actual_label == expected_hash:
            return True

        # Fallback a hash persistido en la configuración local
        return bool(fallback_hash) and fallback_hash == expected_hash

    @staticmethod
    def stop_container(
        container_name: str = DEFAULT_CONTAINER_NAME, timeout: float = 15.0
    ) -> tuple[bool, str]:
        """Detiene y elimina de forma inmediata el contenedor para evitar bloqueos."""
        logger.info("Deteniendo contenedor '%s'...", container_name)
        try:
            res = _run(["docker", "rm", "-f", container_name], timeout)
            if res.returncode == 0:
                logger.debug("Contenedor '%s' detenido y eliminado.", container_name)
                return True, f"Contenedor '{container_name}' detenido correctamente."
            logger.debug("No había contenedor '%s' activo.", container_name)
            return True, "No había contenedor activo para detener."
        except Exception as e:
            logger.error("Error al detener contenedor '%s': %s", container_name, e, exc_info=True)
            return False, str(e)

    @staticmethod
    def build_cache_mount_args() -> list[str]:
        """Argumentos '-v' de docker para los volúmenes de caché de colcon."""
        return [arg for vol, dest in BUILD_CACHE_VOLUMES.items() for arg in ("-v", f"{vol}:{dest}")]

    @staticmethod
    def workspace_mount_args(ws_path: str) -> list[str]:
        """Argumentos '-v' para montar el workspace del usuario (vacío si no existe)."""
        if ws_path and os.path.exists(ws_path):
            return ["-v", f"{Path(ws_path).resolve().as_posix()}:/ros2_ws/src:rw"]
        return []

    @staticmethod
    def clean_build_volumes(timeout: float = 10.0) -> tuple[bool, str]:
        """Elimina los volúmenes persistentes de caché de compilación de colcon."""
        logger.info("Eliminando volúmenes de caché ros2_humble_*...")
        try:
            volumes = list(BUILD_CACHE_VOLUMES)
            for v in volumes:
                _run(["docker", "volume", "rm", "-f", v], timeout)
            logger.debug("Volúmenes de caché eliminados.")
            return True, "Caché de compilación eliminada correctamente."
        except Exception as e:
            logger.error("Error al limpiar volúmenes: %s", e, exc_info=True)
            return False, str(e)

    @classmethod
    def open_container_terminal(
        cls, container_name: str = DEFAULT_CONTAINER_NAME
    ) -> tuple[bool, str]:
        """
        Abre una terminal interactiva nativa conectada al contenedor con el entorno ROS 2 ya cargado.
        """
        logger.info(
            "[Terminal] Solicitud recibida para abrir terminal interactiva en contenedor '%s'",
            container_name,
        )
        running = cls.is_container_running(container_name)
        logger.info("[Terminal] Estado del contenedor '%s': running=%s", container_name, running)
        if not running:
            logger.warning("[Terminal] Contenedor '%s' no está corriendo", container_name)
            return (
                False,
                f"El contenedor '{container_name}' no está en ejecución. Inicia la simulación primero.",
            )

        host_os = cls.get_host_os()
        logger.info("[Terminal] Sistema operativo detectado: %s", host_os)

        bash_init = (
            "source /opt/ros/humble/setup.bash && "
            "test ! -f /ros2_ws/install/setup.bash || source /ros2_ws/install/setup.bash && "
            "cd /ros2_ws && exec bash"
        )

        try:
            if host_os == "windows":
                # Al pasar la orden como string simple a subprocess.Popen, Python no introduce barras de escape (\")
                # con list2cmdline, permitiendo que 'start' reconozca correctamente el título y ejecute docker.
                cmd = f'cmd.exe /c start "ROS 2 Humble - {container_name}" docker exec -it {container_name} bash'
                logger.info("[Terminal] Comando a ejecutar en Windows: %s", cmd)
                proc = subprocess.Popen(cmd)
                logger.info("[Terminal] Proceso lanzado con éxito. PID: %s", proc.pid)
                return True, f"Terminal abierta en nueva ventana (PID: {proc.pid})."

            elif host_os == "mac":
                script = (
                    f'tell application "Terminal" to do script '
                    f'"docker exec -it {container_name} bash -c \\"{bash_init}\\""'
                )
                logger.info("[Terminal] Ejecutando osascript en macOS...")
                proc = subprocess.Popen(["osascript", "-e", script])
                logger.info("[Terminal] osascript lanzado con PID: %s", proc.pid)
                return True, "Terminal abierta en Terminal de macOS."

            else:
                # Linux: intentar emuladores de terminal comunes
                for term in [
                    "x-terminal-emulator",
                    "gnome-terminal",
                    "konsole",
                    "xfce4-terminal",
                    "xterm",
                ]:
                    term_path = shutil.which(term)
                    if term_path:
                        logger.info("[Terminal] Emulador Linux encontrado: %s", term_path)
                        proc = subprocess.Popen(
                            [
                                term_path,
                                "-e",
                                f'docker exec -it {container_name} bash -c "{bash_init}"',
                            ]
                        )
                        logger.info("[Terminal] Terminal lanzada con PID: %s", proc.pid)
                        return True, f"Terminal abierta en {term}."
                logger.error(
                    "[Terminal] No se encontró ningún emulador de terminal compatible en Linux"
                )
                return (
                    False,
                    "No se encontró ningún emulador de terminal compatible en el sistema.",
                )

        except Exception as e:
            logger.exception("[Terminal] Excepción al intentar abrir la terminal: %s", e)
            return False, f"Error al abrir la terminal: {str(e)}"

    @classmethod
    def get_container_exec_args(cls, container_name: str, command_str: str) -> list[str]:
        """
        Construye la lista de argumentos para ejecutar un comando dentro del contenedor
        cargando de forma segura el entorno de ROS 2 y el workspace.
        """
        full_cmd = (
            "source /opt/ros/humble/setup.bash && "
            "test ! -f /ros2_ws/install/setup.bash || source /ros2_ws/install/setup.bash; "
            f"{command_str}"
        )
        return ["docker", "exec", container_name, "/bin/bash", "-c", full_cmd]

    @classmethod
    def execute_in_container_stream(
        cls, container_name: str, command_str: str, log_cb: Callable[[str], None]
    ) -> subprocess.Popen | None:
        """
        Ejecuta un comando no interactivo dentro del contenedor y transmite su salida.
        Útil para botones de comandos rápidos (ros2 topic list, colcon build, etc.).
        """
        docker_cmd = cls.get_container_exec_args(container_name, command_str)

        try:
            proc = subprocess.Popen(
                docker_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                universal_newlines=True,
                creationflags=WIN32_NO_WINDOW,
            )
            return proc
        except Exception as e:
            log_cb(f"Error al iniciar comando: {e}\n")
            return None

    @classmethod
    def build_docker_run_args(
        cls,
        image_name: str,
        container_name: str,
        ros_cmd: str,
        domain_id: str,
        robot_model: str,
        ws_path: str,
        web_port: str = "6080",
        peer_ip: str | None = None,
        relay_port: int | None = None,
    ) -> list[str]:
        """
        Construye la lista de argumentos para ejecutar el contenedor de simulación
        garantizando un montaje de volúmenes seguro en Windows y variables de visualización virtual.
        Si se especifica peer_ip, configura el descubrimiento DDS por unicast directo (CycloneDDS)
        con ExternalNetworkAddress/mapeo de puertos UDP cuando opera sin puente TCP, o prepara
        host.docker.internal si se usa el puente de topics sobre SSH (relay_port).
        """
        docker_cmd = [
            "docker",
            "run",
            "--rm",
            "--name",
            container_name,
            "-p",
            f"{web_port}:6080",
            "--ipc=host",
            "-e",
            f"ROS_DOMAIN_ID={domain_id}",
            "-e",
            "RMW_IMPLEMENTATION=rmw_cyclonedds_cpp",
            "-e",
            f"ROBOT_MODEL={robot_model}",
            "-e",
            "RCUTILS_COLORIZED_OUTPUT=1",
            "-e",
            "PYTHONUNBUFFERED=1",
            "-e",
            "DISPLAY=:99",
            "-e",
            "QT_X11_NO_MITSHM=1",
            "-e",
            "LIBGL_ALWAYS_SOFTWARE=1",
            "-e",
            "MESA_GL_VERSION_OVERRIDE=3.3",
            "-e",
            "GALLIUM_DRIVER=llvmpipe",
            "-e",
            "QT_QPA_PLATFORM=xcb",
            "-e",
            "OGRE_RTT_MODE=Copy",
            "-e",
            f"LP_NUM_THREADS={os.cpu_count() or 4}",
            "-e",
            "IGN_GAZEBO_RESOURCE_PATH=/opt/ros/humble/share/turtlebot4_ignition_bringup/worlds:/opt/ros/humble/share/irobot_create_ignition_bringup/worlds:/opt/ros/humble/share",
            "-e",
            "GZ_SIM_RESOURCE_PATH=/opt/ros/humble/share/turtlebot4_ignition_bringup/worlds:/opt/ros/humble/share/irobot_create_ignition_bringup/worlds:/opt/ros/humble/share",
            "-e",
            "IGN_GUI_PLUGIN_PATH=/opt/ros/humble/share/turtlebot4_ignition_gui_plugins/lib:/opt/ros/humble/share/irobot_create_ignition_plugins/lib",
        ]

        dds_setup_cmd = ""
        host_os = cls.get_host_os()
        if relay_port is not None and host_os == "linux":
            docker_cmd.extend(["--add-host=host.docker.internal:host-gateway"])

        if peer_ip and peer_ip.strip():
            clean_ip = peer_ip.strip()
            docker_cmd.extend([
                "-e",
                "CYCLONEDDS_URI=file:///etc/cyclonedds.xml",
            ])
            ext_addr_xml = ""
            allow_multicast = "true"
            if relay_port is None:
                if host_os == "linux":
                    docker_cmd.append("--network=host")
                else:
                    host_ip = cls.get_host_ip_for_target(clean_ip)
                    if host_ip and host_ip != "127.0.0.1":
                        dom_idx = int(domain_id) if str(domain_id).strip().isdigit() else 0
                        base_port = 7400 + 250 * dom_idx
                        docker_cmd.extend([
                            "-p",
                            f"{base_port + 10}-{base_port + 29}:{base_port + 10}-{base_port + 29}/udp",
                        ])
                        ext_addr_xml = f"<ExternalNetworkAddress>{host_ip}</ExternalNetworkAddress>"
                        allow_multicast = "false"

            cyclone_xml = (
                '<?xml version="1.0" encoding="UTF-8" ?>'
                '<CycloneDDS xmlns="https://cdds.io/config">'
                '<Domain id="any">'
                '<General>'
                '<Interfaces><NetworkInterface autodetermine="true"/></Interfaces>'
                f"{ext_addr_xml}"
                f"<AllowMulticast>{allow_multicast}</AllowMulticast>"
                '</General>'
                '<Discovery>'
                '<Peers>'
                f'<Peer address="{clean_ip}"/>'
                '</Peers>'
                '<ParticipantIndex>auto</ParticipantIndex>'
                '</Discovery>'
                '</Domain>'
                '</CycloneDDS>'
            )
            dds_setup_cmd = (
                f"printf -- '%s' '{cyclone_xml}' > /etc/cyclonedds.xml 2>/dev/null || printf -- '%s' '{cyclone_xml}' > /tmp/cyclonedds.xml; "
                "echo 'export CYCLONEDDS_URI=file:///etc/cyclonedds.xml' >> /etc/bash.bashrc 2>/dev/null || true; "
            )

        docker_cmd.extend([
            "-v",
            "ros2_humble_ign_cache:/root/.ignition",
            *cls.build_cache_mount_args(),
            *cls.workspace_mount_args(ws_path),
        ])

        # Comando interno de inicialización de display virtual + servidor noVNC + ROS2
        final_shell_cmd = (
            f"{dds_setup_cmd}"
            "mkdir -p /root/.ignition/fuel && printf -- '---\\nservers: []\\ncache:\\n  path: /root/.ignition/fuel\\n' > /root/.ignition/fuel/config.yaml; "
            "Xvfb :99 -screen 0 1600x900x24 >/dev/null 2>&1 & "
            "sleep 1 && "
            "openbox >/dev/null 2>&1 & "
            "x11vnc -display :99 -forever -shared -nopw -rfbport 5900 >/dev/null 2>&1 & "
            "websockify --web=/usr/share/novnc 6080 localhost:5900 >/dev/null 2>&1 & "
            f"echo '=== Servidor Web noVNC listo en http://localhost:{web_port}/vnc.html ===' && "
            f"{ros_cmd}"
        )

        docker_cmd.append(image_name)
        docker_cmd.extend(["/bin/bash", "-c", final_shell_cmd])
        return docker_cmd

    @staticmethod
    def pull_image_stream(
        image_name: str,
        progress_cb: Callable[[float, str], None],
        log_cb: Callable[[str], None],
    ) -> tuple[bool, str]:
        """Descarga una imagen de Docker analizando el progreso capa a capa."""
        cmd = ["docker", "pull", image_name]
        log_cb(f"Ejecutando: {' '.join(cmd)}\n")

        layers = {}
        try:
            process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                universal_newlines=True,
                creationflags=WIN32_NO_WINDOW,
            )

            for line in iter(process.stdout.readline, ""):
                clean_line = line.strip()
                if clean_line:
                    log_cb(clean_line + "\n")

                match = re.match(
                    r"^([a-f0-9]+):\s+([^\[]+)(?:\[.*?\]\s*([0-9\.]+)(?:kB|MB|GB)?/([0-9\.]+)(?:kB|MB|GB)?)?",
                    clean_line,
                    re.IGNORECASE,
                )
                if match:
                    layer_id, status, cur_str, tot_str = match.groups()
                    status = status.strip()
                    if "complete" in status.lower() or "already exists" in status.lower():
                        layers[layer_id] = 100.0
                    elif cur_str and tot_str:
                        try:
                            cur_val = float(cur_str)
                            tot_val = float(tot_str)
                            if tot_val > 0:
                                layers[layer_id] = min(99.0, (cur_val / tot_val) * 100.0)
                        except ValueError:
                            pass

                if layers:
                    avg_progress = sum(layers.values()) / max(1, len(layers))
                    progress_cb(
                        avg_progress,
                        f"Descargando {image_name}... ({avg_progress:.1f}%)",
                    )
                else:
                    progress_cb(-1, f"Descargando {image_name}...")

            process.stdout.close()
            return_code = process.wait()
            if return_code == 0:
                progress_cb(100.0, f"Imagen '{image_name}' lista.")
                return True, "Descarga completada con éxito."
            else:
                progress_cb(0.0, "Fallo en la descarga.")
                return False, f"El proceso terminó con código {return_code}."
        except Exception as e:
            return False, str(e)

    @staticmethod
    def build_image_stream(
        dockerfile_dir: str,
        tag_name: str,
        progress_cb: Callable[[float, str], None],
        log_cb: Callable[[str], None],
        labels: dict[str, str] | None = None,
    ) -> tuple[bool, str]:
        """Construye una imagen Docker a partir de un Dockerfile con estimación de progreso y caché inteligente."""
        cmd = ["docker", "build", "--progress=plain", "-t", tag_name]

        # Nota: Docker BuildKit aprovecha automáticamente la caché de capas local existente para la imagen.
        if labels:
            for k, v in labels.items():
                cmd.extend(["--label", f"{k}={v}"])

        cmd.append(dockerfile_dir)
        log_cb(f"Ejecutando: {' '.join(cmd)}\n")

        total_steps = 10
        current_step = 0

        def safe_log(text: str):
            try:
                log_cb(text)
            except Exception:
                pass

        def safe_progress(pct: float, text: str):
            try:
                progress_cb(pct, text)
            except Exception:
                pass

        try:
            process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                universal_newlines=True,
                creationflags=WIN32_NO_WINDOW,
            )

            for line in iter(process.stdout.readline, ""):
                clean_line = line.strip()
                if clean_line:
                    safe_log(clean_line + "\n")

                step_match = re.search(r"Step\s+(\d+)/(\d+)", clean_line, re.IGNORECASE)
                if step_match:
                    current_step = int(step_match.group(1))
                    total_steps = int(step_match.group(2))
                    pct = (current_step / total_steps) * 100.0
                    safe_progress(
                        pct,
                        f"Construyendo imagen - Paso {current_step}/{total_steps}...",
                    )
                elif clean_line.startswith("#"):
                    bk_match = re.search(r"\[(\d+)/(\d+)\]", clean_line)
                    if bk_match:
                        current_step = int(bk_match.group(1))
                        total_steps = int(bk_match.group(2))
                        pct = (current_step / total_steps) * 100.0
                        safe_progress(pct, f"BuildKit - Paso {current_step}/{total_steps}...")
                    elif current_step > 0:
                        pct = (current_step / total_steps) * 100.0
                        if "===" in clean_line:
                            stage = (
                                clean_line.split("===")[1].strip()
                                if len(clean_line.split("===")) > 1
                                else clean_line
                            )
                            safe_progress(pct, f"Paso {current_step}/{total_steps} - {stage}")
                        elif any(
                            k in clean_line
                            for k in ("Unpacking", "Setting up", "Preparing to unpack")
                        ):
                            tokens = clean_line.split()
                            pkg = tokens[-1].strip("().") if tokens else ""
                            safe_progress(
                                pct,
                                f"Paso {current_step}/{total_steps} - Instalando: {pkg}",
                            )
                        elif "Get:" in clean_line or "Fetch" in clean_line:
                            safe_progress(
                                pct,
                                f"Paso {current_step}/{total_steps} - Descargando paquetes...",
                            )

            process.stdout.close()
            return_code = process.wait()
            if return_code == 0:
                safe_progress(100.0, f"Imagen '{tag_name}' construida con éxito.")
                return True, "Construcción completada."
            else:
                safe_progress(0.0, "Fallo en la construcción.")
                return False, f"La construcción finalizó con código {return_code}."
        except Exception as e:
            return False, str(e)


# Inicialización: verificar e inyectar Docker en el PATH si está instalado en rutas estándar
DockerService.ensure_docker_in_path()
