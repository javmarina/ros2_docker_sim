"""
Unit and integration tests for the refactored ROS 2 Simulation Launcher modules.
Can be executed with pytest: `pytest test_launcher.py`
or directly: `python test_launcher.py`
"""

import json
import os
import sys
import tempfile
import time
from pathlib import Path

import pytest
from PySide6 import QtGui, QtWidgets

import exception_dialog
import theme
import utils
from config_store import ConfigStore
from docker_service import ContainerState
from main_window import ModernSimulationLauncher
from physical_tab import PhysicalRobotTab
from robot_registry import (
    RobotId,
    ScenarioId,
    SimulationWorld,
    get_all_robots,
    get_robot_by_id,
)

# Ensure an application instance exists for Qt widgets
app = QtWidgets.QApplication.instance()
if app is None:
    app = QtWidgets.QApplication(["--platform", "offscreen"])


@pytest.fixture(autouse=True, scope="session")
def _cleanup_qt_session():
    """Ensures all Qt windows, event filters, and deferred deletes are cleanly flushed before Python exit."""
    yield
    app_inst = QtWidgets.QApplication.instance()
    if app_inst is not None:
        try:
            theme.remove_theme_event_filter()
        except Exception:
            pass
        app_inst.closeAllWindows()
        QtWidgets.QApplication.processEvents()
        try:
            from PySide6 import QtCore
            QtWidgets.QApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
        except Exception:
            pass
        QtWidgets.QApplication.processEvents()


def test_theme_palettes_and_stylesheet():
    """Validates theme palettes, stylesheet generation, and badge styling."""
    assert "light" in theme.THEME_PALETTES
    assert "dark" in theme.THEME_PALETTES

    light_qss = theme.build_global_stylesheet(is_dark=False)
    dark_qss = theme.build_global_stylesheet(is_dark=True)
    assert "QMainWindow" in light_qss
    assert "QMainWindow" in dark_qss
    assert light_qss != dark_qss

    label = QtWidgets.QLabel()
    theme.style_badge(label, "OK", "success", is_dark=False)
    assert label.text() == "OK"
    assert "color:" in label.styleSheet()

    theme.style_status_label(label, "Active", "warning", is_dark=True)
    assert label.text() == "Active"
    assert "color:" in label.styleSheet()


def test_ansi_color_parser():
    """Validates ANSI color parser rendering to QTextDocument cursor."""
    parser = utils.AnsiColorParser()
    doc = QtGui.QTextDocument()
    cursor = QtGui.QTextCursor(doc)

    ansi_text = "\x1b[32mSuccess message\x1b[0m and \x1b[31mError message\x1b[0m"
    parser.parse_to_cursor(ansi_text, cursor)
    plain = doc.toPlainText()
    assert "Success message" in plain
    assert "Error message" in plain


def test_dockerfile_sync():
    """Validates Dockerfile synchronization helper in a temporary workspace."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        ws = Path(tmp_dir)
        build_dir = utils.ensure_dockerfile_sync(ws)
        assert build_dir.is_dir()
        target_file = build_dir / "Dockerfile"
        assert target_file.is_file()
        content = target_file.read_text(encoding="utf-8")
        assert "ros:humble-desktop-full" in content
        assert "ros-humble-rmw-cyclonedds-cpp" in content
        assert "ros-humble-aruco-msgs" in content
        assert "RMW_IMPLEMENTATION=rmw_cyclonedds_cpp" in content
        assert "ROS_DOMAIN_ID=0" in content
        assert "org.nav_course.assets_digest" in content
        assert "COPY turtlebot4_nodock.launch.py" in content
        assert "COPY worlds/" in content
        assert "COPY maps/" in content
        assert (build_dir / "turtlebot4_nodock.launch.py").is_file()
        assert (build_dir / "worlds").is_dir()
        assert (build_dir / "maps").is_dir()


def test_cyclonedds_and_domain_id_configuration():
    """Validates that CycloneDDS and ROS_DOMAIN_ID=0 are configured across services and defaults."""
    from config_store import ConfigStore
    from docker_service import DockerService

    assert ConfigStore.DEFAULTS.get("ros_domain_id") == "0"
    args = DockerService.build_docker_run_args(
        "ros2-humble-nav-course:latest",
        "test_container",
        "true",
        "0",
        "turtlebot4",
        "C:/fake/ws",
    )
    assert "-e" in args and "ROS_DOMAIN_ID=0" in args
    assert "RMW_IMPLEMENTATION=rmw_cyclonedds_cpp" in args

    assert "ENV RMW_IMPLEMENTATION=rmw_cyclonedds_cpp" in utils.DOCKERFILE_CONTENT
    assert "ENV ROS_DOMAIN_ID=0" in utils.DOCKERFILE_CONTENT


def test_exception_report_builder():
    """Validates error report formatting without opening GUI dialog."""
    try:
        raise ValueError("Test calculation fault: divide by zero")
    except ValueError:
        exc_type, exc_val, exc_tb = sys.exc_info()
        report = exception_dialog.build_error_report(
            exc_type, exc_val, exc_tb, docker_info="Instalado: Sí | En ejecución: No"
        )

    assert "INFORME DE ERROR - ROS 2 SIMULATION LAUNCHER" in report
    assert "ValueError" in report
    assert "Test calculation fault: divide by zero" in report
    assert exception_dialog.SUPPORT_EMAIL in report
    assert "Instalado: Sí | En ejecución: No" in report


def test_physical_tab_widget():
    """Validates PhysicalRobotTab construction, fields, and preference storage."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        config = ConfigStore(config_dir=Path(tmp_dir))
        config.set("robot_ip", "192.168.1.55")
        config.set("robot_domain_id", "0")

        tab = PhysicalRobotTab(config, lambda: "/fake/ws")
        tab.load_preferences()

        assert tab.ent_robot_ip.text() == "192.168.1.55"
        assert tab.ent_robot_user.text() == "ubuntu"
        assert tab.ent_robot_domain_id.text() == "0"
        assert not tab.btn_robot_scp.isEnabled()
        assert tab.btn_robot_sync is tab.btn_robot_scp
        assert not tab.btn_robot_remove.isEnabled()
        assert tab.btn_robot_remove.text() == "Borrar código del robot"
        assert tab.btn_robot_remove.objectName() == "btnRobotRemove"
        assert not tab.btn_robot_rviz.isEnabled()
        assert tab.btn_robot_rviz.objectName() == "btnRobotRviz"

        # Update IP and domain and verify save
        tab.ent_robot_ip.setText("192.168.1.99")
        tab.ent_robot_domain_id.setText("42")
        tab.save_preferences()
        assert config.get("robot_ip") == "192.168.1.99"
        assert config.get("robot_domain_id") == "42"


def test_main_window_integration():
    """Validates full ModernSimulationLauncher instantiation, tab pages, and aliases."""
    win = ModernSimulationLauncher(enable_background_tasks=False)
    try:
        assert win.tab_widget.count() == 6
        assert win.cbo_robot.count() == len(get_all_robots())
        assert win.btn_launch is not None
        assert win.btn_stop is not None
        assert win.btn_terminal is not None
        assert win.btn_web is not None

        # Verify backwards-compatibility attribute aliases
        assert win.ent_robot_ip is win.physical_tab.ent_robot_ip
        assert win.btn_robot_sync is win.physical_tab.btn_robot_sync
        assert win.btn_robot_terminal is win.physical_tab.btn_robot_terminal
        assert win.btn_robot_rviz is win.physical_tab.btn_robot_rviz
        assert win.btn_robot_remove is win.physical_tab.btn_robot_remove
        assert win.ent_robot_domain_id is win.physical_tab.ent_robot_domain_id
        assert win.lbl_wifi_badge is win.physical_tab.lbl_wifi_badge

        # Verify scenario selection and world populating
        base_bot = get_robot_by_id("base")
        if base_bot:
            win._update_worlds_and_scenarios(base_bot)
            assert win.cbo_world.count() == len(base_bot.supported_worlds)
            assert win.cbo_scenario.count() == len(base_bot.scenarios)
    finally:
        win.close()
        QtWidgets.QApplication.processEvents()


def test_robot_registry():
    """Validates robot profiles, scenarios, enums, and command building."""
    # Enum validation
    assert SimulationWorld.is_valid("empty")
    assert SimulationWorld.is_valid("wall")
    assert SimulationWorld.is_valid("classroom")
    assert not SimulationWorld.is_valid("warehouse")
    assert SimulationWorld.from_str("non_existent") == SimulationWorld.EMPTY

    assert ScenarioId.is_valid("nav2")
    assert ScenarioId.is_valid("slam")
    assert not ScenarioId.is_valid("teleport")

    assert RobotId.is_valid("base")
    assert RobotId.is_valid("generic")
    assert RobotId.is_valid("turtlebot4")
    assert not RobotId.is_valid("drone")

    robots = get_all_robots()
    assert len(robots) >= 2
    tb4 = get_robot_by_id(RobotId.TURTLEBOT4)
    assert tb4 is not None
    assert tb4.supported_worlds == ["empty", "wall", "classroom"]
    sc = tb4.get_scenario_by_id(ScenarioId.SLAM)
    assert sc is not None
    cmd = tb4.build_command(ScenarioId.SLAM, SimulationWorld.EMPTY)
    assert "turtlebot4" in cmd or "slam" in cmd
    assert "turtlebot4_nodock.launch.py" in cmd
    assert "world:=empty" in cmd

    # Verificar mundo empty
    cmd_empty = tb4.build_command(ScenarioId.SIM_ONLY, SimulationWorld.EMPTY)
    assert "turtlebot4_nodock.launch.py" in cmd_empty
    assert "world:=empty" in cmd_empty

    # Verificar mundo wall
    cmd_wall = tb4.build_command(ScenarioId.SIM_ONLY, SimulationWorld.WALL)
    assert "turtlebot4_nodock.launch.py" in cmd_wall
    assert "world:=wall" in cmd_wall

    # Verificar mundo classroom con Nav2 (mundo con mapa -> localization:=true)
    cmd_classroom = tb4.build_command(ScenarioId.NAV2, SimulationWorld.CLASSROOM)
    assert "turtlebot4_nodock.launch.py" in cmd_classroom
    assert "world:=classroom" in cmd_classroom
    assert "nav2:=true" in cmd_classroom
    assert "localization:=true" in cmd_classroom
    assert "x:=0.025 y:=1.5 yaw:=0.0" in cmd_classroom

    # Verificar mundo sin mapa con Nav2 (empty -> slam:=true dinámico)
    cmd_empty_nav2 = tb4.build_command(ScenarioId.NAV2, SimulationWorld.EMPTY)
    assert "turtlebot4_nodock.launch.py" in cmd_empty_nav2
    assert "world:=empty" in cmd_empty_nav2
    assert "slam:=true" in cmd_empty_nav2


def test_config_store_workspace_validation():
    """Validates ConfigStore workspace path check logic."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        # Non-existent path
        valid, msg = ConfigStore.validate_workspace(
            str(Path(tmp_dir) / "does_not_exist")
        )
        assert not valid

        # Empty directory
        valid, msg = ConfigStore.validate_workspace(tmp_dir)
        assert valid

        # Directory with src and a package
        pkg_dir = Path(tmp_dir) / "src" / "test_pkg"
        pkg_dir.mkdir(parents=True)
        (pkg_dir / "package.xml").write_text("<package></package>", encoding="utf-8")
        valid, msg = ConfigStore.validate_workspace(tmp_dir)
        assert valid
        assert "detectado" in msg


def test_dialog_stylesheets_and_variants():
    """Validates centralized dialog stylesheet generation, status color tokens, and button variants."""
    # Test semantic status colors
    fg_light, bg_light, border_light = theme.get_status_colors("success", is_dark=False)
    assert fg_light == "#15803d"
    assert bg_light == "#dcfce7"

    fg_dark, bg_dark, border_dark = theme.get_status_colors("error", is_dark=True)
    assert fg_dark == "#f87171"
    assert "239, 68, 68" in bg_dark

    # Test dialog stylesheets
    exc_qss = theme.build_dialog_stylesheet(is_dark=True, dialog_type="exception")
    assert "#errReportText" in exc_qss
    assert "#errHeaderFrame" in exc_qss

    updater_qss = theme.build_dialog_stylesheet(is_dark=False, dialog_type="updater")
    assert "#btnUpdate" in updater_qss
    assert "#progressBar" in updater_qss

    default_qss = theme.build_dialog_stylesheet(is_dark=False, dialog_type="default")
    assert "QDialog" in default_qss
    assert "QMessageBox" in default_qss
    assert "QMessageBox" in exc_qss
    assert "QMessageBox" in theme.build_global_stylesheet(is_dark=True)

    # Test arrow_url sanitization for Windows backslashes in QSS
    win_qss = theme.build_global_stylesheet(False, r"C:\Users\test\chevron_down.svg")
    assert r"C:\Users" not in win_qss
    assert "C:/Users/test/chevron_down.svg" in win_qss

    # Test button variant styling and rendered colors in main window
    win = ModernSimulationLauncher(enable_background_tasks=False)
    try:
        # Verify action buttons retain their distinctive brand colors
        pm = QtGui.QPixmap(win.btn_launch.size())
        win.btn_launch.render(pm)
        assert QtGui.QColor(pm.toImage().pixel(10, 10)).name() == "#2563eb"

        pm_term = QtGui.QPixmap(win.btn_terminal.size())
        win.btn_terminal.render(pm_term)
        assert QtGui.QColor(pm_term.toImage().pixel(10, 10)).name() in (
            "#0f172a",
            "#1e293b",
        )

        win._set_button_variant(win.btn_header_update, "success")
        assert win.btn_header_update.property("variant") == "success"

        win._set_button_variant(win.btn_docker, "danger")
        assert win.btn_docker.property("variant") == "danger"

        win._set_button_variant(win.btn_docker, None)
        assert win.btn_docker.property("variant") is None

        # Verify theme toggle button exists and updates theme
        assert hasattr(win, "btn_theme_toggle")
        initial_dark = win._is_dark
        expected_initial_text = "Modo claro" if initial_dark else "Modo oscuro"
        assert win.btn_theme_toggle.text() == expected_initial_text

        win._toggle_theme()
        assert win._is_dark == (not initial_dark)
        expected_toggled_text = "Modo claro" if win._is_dark else "Modo oscuro"
        assert win.btn_theme_toggle.text() == expected_toggled_text

        # Restore original theme
        win._toggle_theme()
        assert win._is_dark == initial_dark
    finally:
        win.close()
        QtWidgets.QApplication.processEvents()


def test_container_state_and_button_robustness():
    """Validates ContainerState enum, three-state lifecycle, and button disabling while starting/stopping."""
    assert ContainerState.NOT_RUNNING.is_not_running
    assert not ContainerState.NOT_RUNNING.is_busy
    assert ContainerState.STARTING.is_starting
    assert ContainerState.STARTING.is_busy
    assert ContainerState.RUNNING.is_running
    assert not ContainerState.RUNNING.is_busy
    assert ContainerState.STOPPING.is_stopping
    assert ContainerState.STOPPING.is_busy

    win = ModernSimulationLauncher(enable_background_tasks=False)
    try:
        # Initial state: NOT_RUNNING -> launch enabled, stop disabled
        win.sig_container_status.emit(ContainerState.NOT_RUNNING)
        QtWidgets.QApplication.processEvents()
        assert win.container_state == ContainerState.NOT_RUNNING
        assert win.btn_launch.isEnabled()
        assert not win.btn_stop.isEnabled()
        assert not win._is_container_running
        assert not win._is_launching_sim

        # Transition to STARTING -> BOTH buttons must be disabled
        win.sig_container_status.emit(ContainerState.STARTING)
        QtWidgets.QApplication.processEvents()
        assert win.container_state == ContainerState.STARTING
        assert not win.btn_launch.isEnabled()
        assert not win.btn_stop.isEnabled()
        assert win._is_launching_sim
        assert not win._is_container_running

        # Transition to RUNNING -> launch disabled, stop enabled
        win.sig_container_status.emit(ContainerState.RUNNING)
        QtWidgets.QApplication.processEvents()
        assert win.container_state == ContainerState.RUNNING
        assert not win.btn_launch.isEnabled()
        assert win.btn_stop.isEnabled()
        assert win._is_container_running
        assert not win._is_launching_sim

        # Transition to STOPPING -> BOTH buttons must be disabled
        win.sig_container_status.emit(ContainerState.STOPPING)
        QtWidgets.QApplication.processEvents()
        assert win.container_state == ContainerState.STOPPING
        assert not win.btn_launch.isEnabled()
        assert not win.btn_stop.isEnabled()
        assert win._is_stopping_sim
        assert not win._is_container_running

        # Transition back to NOT_RUNNING
        win.sig_container_status.emit(ContainerState.NOT_RUNNING)
        QtWidgets.QApplication.processEvents()
        assert win.container_state == ContainerState.NOT_RUNNING
        assert win.btn_launch.isEnabled()
        assert not win.btn_stop.isEnabled()
    finally:
        win.close()
        QtWidgets.QApplication.processEvents()


def test_config_store_world_fallback():
    """Validates that any obsolete world, robot, or scenario previously saved in settings defaults safely."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        config_file = Path(tmp_dir) / "config.json"
        config_file.write_text(
            json.dumps({"world_name": "warehouse"}), encoding="utf-8"
        )
        store = ConfigStore(config_dir=Path(tmp_dir))
        store._config_path = config_file
        store.load()
        assert store.get("world_name") == SimulationWorld.EMPTY.value

        config_file.write_text(json.dumps({"world_name": "depot"}), encoding="utf-8")
        store.load()
        assert store.get("world_name") == SimulationWorld.EMPTY.value

        config_file.write_text(json.dumps({"world_name": "maze"}), encoding="utf-8")
        store.load()
        assert store.get("world_name") == SimulationWorld.EMPTY.value

        # Valid worlds preserved
        config_file.write_text(json.dumps({"world_name": "wall"}), encoding="utf-8")
        store.load()
        assert store.get("world_name") == SimulationWorld.WALL.value

        config_file.write_text(
            json.dumps({"world_name": "classroom"}), encoding="utf-8"
        )
        store.load()
        assert store.get("world_name") == SimulationWorld.CLASSROOM.value

        # Fallback for invalid robot_id and scenario_id
        config_file.write_text(
            json.dumps({"robot_id": "invalid_bot", "scenario_id": "invalid_sc"}),
            encoding="utf-8",
        )
        store.load()
        assert store.get("robot_id") == RobotId.BASE.value
        assert store.get("scenario_id") == ScenarioId.CONTAINER_ONLY.value


def test_docker_startup_progress_timer():
    """Validates Docker startup elapsed timer, UI badge formatting, and timer cleanup on state change."""
    import time

    from docker_service import DockerState

    win = ModernSimulationLauncher(enable_background_tasks=False)
    try:
        # 1. Direct progress slot test
        win._on_docker_poll_progress(12, 90)
        assert "12s" in win.lbl_docker_badge.text()
        assert "12s / 90s" in win.lbl_progress.text()

        # 2. Timer tick logic test
        win._docker_state = DockerState.STARTING
        win._docker_start_time = time.monotonic() - 5.0
        win._docker_start_max_seconds = 90
        win._start_docker_progress_timer()
        assert win._docker_poll_timer is not None
        assert win._docker_poll_timer.isActive()

        # Emulate timer tick
        win._on_docker_progress_tick()
        QtWidgets.QApplication.processEvents()
        assert (
            "5s" in win.lbl_docker_badge.text() or "6s" in win.lbl_docker_badge.text()
        )

        # 3. State transition to RUNNING should stop the progress timer
        win._set_docker_state(DockerState.RUNNING)
        assert not win._docker_poll_timer.isActive()

        # 4. Starting state transition to NOT_RUNNING should also stop timer
        win._docker_state = DockerState.STARTING
        win._start_docker_progress_timer()
        assert win._docker_poll_timer.isActive()
        win._set_docker_state(DockerState.NOT_RUNNING)
        assert not win._docker_poll_timer.isActive()
    finally:
        win.close()
        QtWidgets.QApplication.processEvents()


def test_docker_service_detection():
    """Validates DockerService fast detection, version extraction, and state enum mapping."""
    import time

    from docker_service import DockerService, DockerState

    installed, ver_info = DockerService.check_docker_installed()
    assert isinstance(installed, bool)
    assert isinstance(ver_info, str)

    t0 = time.monotonic()
    running, daemon_msg = DockerService.check_docker_running(timeout=5.0)
    elapsed = time.monotonic() - t0

    assert isinstance(running, bool)
    assert isinstance(daemon_msg, str)
    # The optimized query must complete well within the timeout
    assert elapsed < 5.0

    state = DockerService.get_docker_state()
    if running:
        assert state == DockerState.RUNNING
        assert "Docker activo" in daemon_msg
    else:
        assert state in (DockerState.NOT_RUNNING, DockerState.STARTING)

    status_state, status_msg = DockerService.get_docker_status(timeout=5.0)
    assert isinstance(status_state, DockerState)
    assert isinstance(status_msg, str)
    assert status_state == state

    # Validar que los métodos de proceso y canal IPC funcionen y retornen booleanos
    assert isinstance(DockerService.is_docker_desktop_process_running(), bool)
    assert isinstance(DockerService.is_docker_pipe_ready(), bool)

    # Validar que _apply_docker_status acepte directamente el enum DockerState sin hackeos de strings
    win = ModernSimulationLauncher(enable_background_tasks=False)
    try:
        win._apply_docker_status(True, DockerState.STARTING, "Arrancando...")
        assert win.docker_state == DockerState.STARTING
        assert "Arrancando" in win.lbl_docker_badge.text()

        win._apply_docker_status(True, DockerState.RUNNING, "Docker activo (v29.0)")
        assert win.docker_state == DockerState.RUNNING
        assert "activo" in win.lbl_docker_badge.text()

        win._apply_docker_status(True, DockerState.NOT_RUNNING, "Detenido")
        assert win.docker_state == DockerState.NOT_RUNNING
        assert "detenido" in win.lbl_docker_badge.text()
    finally:
        win.close()
        QtWidgets.QApplication.processEvents()


def test_docker_command_length_windows_limits():
    """Verifica que ningún comando de Docker generado supere el límite de Windows CreateProcess (32,767 caracteres)."""
    from docker_service import DockerService

    max_len = 0
    worst_case = ""
    for robot in get_all_robots():
        for world in robot.supported_worlds:
            for sc in robot.scenarios:
                cmd = robot.build_command(sc.id, world)
                docker_cmd = DockerService.build_docker_run_args(
                    "ros2-humble-nav-course:latest",
                    "test_container",
                    cmd,
                    "42",
                    robot.id,
                    "C:/fake/ws",
                )
                cmd_str = " ".join(docker_cmd)
                length = len(cmd_str)
                if length > max_len:
                    max_len = length
                    worst_case = f"{robot.id} / {world} / {sc.id}"
                # Must be strictly below Windows CreateProcessW 32,767 character ceiling
                assert length < 32767, (
                    f"Comando demasiado largo ({length} caracteres) para {worst_case}"
                )

    # Incluso en el peor caso (classroom con mapas y launch sin dock), debe ser < 20,000 chars
    assert max_len < 20000, (
        f"El peor caso ({worst_case}) es {max_len} caracteres, esperado < 20000"
    )


def test_dialog_and_message_box_dark_mode():
    """Validates that modal dialogs and QMessageBox correctly respect dark mode with dark background and legible text."""
    dark_pal = theme.create_theme_palette(is_dark=True)
    assert dark_pal.color(QtGui.QPalette.ColorRole.Window).name() == "#0f172a"
    assert dark_pal.color(QtGui.QPalette.ColorRole.WindowText).name() == "#f8fafc"

    light_pal = theme.create_theme_palette(is_dark=False)
    assert light_pal.color(QtGui.QPalette.ColorRole.Window).name() == "#f8fafc"
    assert light_pal.color(QtGui.QPalette.ColorRole.WindowText).name() == "#0f172a"

    try:
        # Test dark mode application
        theme.apply_theme_to_application(is_dark=True)
        assert theme.get_active_theme_mode() is True

        msg_dark = QtWidgets.QMessageBox()
        msg_dark.setWindowTitle("Simulación")
        msg_dark.setText("Contenedor detenido correctamente.")
        msg_dark.setIcon(QtWidgets.QMessageBox.Icon.Information)
        msg_dark.setStandardButtons(QtWidgets.QMessageBox.StandardButton.Ok)
        msg_dark.show()
        try:
            pm_dark = QtGui.QPixmap(msg_dark.size())
            msg_dark.render(pm_dark)
            assert pm_dark.toImage().pixelColor(10, 10).name() == "#0f172a"

            label_dark = msg_dark.findChild(QtWidgets.QLabel, "qt_msgbox_label")
            assert label_dark is not None
            assert (
                label_dark.palette().color(label_dark.foregroundRole()).name() == "#f8fafc"
            )
        finally:
            msg_dark.close()
            msg_dark.deleteLater()
            QtWidgets.QApplication.processEvents()

        # Test light mode application
        theme.apply_theme_to_application(is_dark=False)
        assert theme.get_active_theme_mode() is False

        msg_light = QtWidgets.QMessageBox()
        msg_light.setText("Texto en modo claro")
        msg_light.show()
        try:
            pm_light = QtGui.QPixmap(msg_light.size())
            msg_light.render(pm_light)
            assert pm_light.toImage().pixelColor(10, 10).name() == "#f8fafc"

            label_light = msg_light.findChild(QtWidgets.QLabel, "qt_msgbox_label")
            assert label_light is not None
            assert (
                label_light.palette().color(label_light.foregroundRole()).name()
                == "#0f172a"
            )
        finally:
            msg_light.close()
            msg_light.deleteLater()
            QtWidgets.QApplication.processEvents()
    finally:
        theme.remove_theme_event_filter()
        QtWidgets.QApplication.closeAllWindows()
        QtWidgets.QApplication.processEvents()


def test_physical_robot_rviz_launch_configuration():
    """
    Validates physical robot RViz2 launcher integration:
    - Docker run arguments include CycloneDDS unicast peer configuration.
    - ROS_DOMAIN_ID is properly propagated to the container environment.
    - Physical tab button triggers launch signal with correct IP and Domain ID.
    - Empty IP triggers warning without launching container.
    """
    from docker_service import DockerService

    # 1. Test build_docker_run_args with peer_ip and custom domain_id
    args = DockerService.build_docker_run_args(
        image_name="ros2-humble-nav-course:latest",
        container_name="test_physical_rviz",
        ros_cmd="ros2 launch turtlebot4_viz view_robot.launch.py",
        domain_id="15",
        robot_model="turtlebot4",
        ws_path="C:/dummy/ws",
        web_port="6080",
        peer_ip="192.168.1.142",
    )

    args_str = " ".join(args)
    assert "-e ROS_DOMAIN_ID=15" in args_str
    assert "-e CYCLONEDDS_URI=file:///etc/cyclonedds.xml" in args_str
    assert "-e FASTRTPS_DEFAULT_PROFILES_FILE" not in args_str
    assert "Peer address=\\\"192.168.1.142\\\"" in args_str or 'Peer address="192.168.1.142"' in args_str
    assert "turtlebot4_viz view_robot.launch.py" in args_str

    # 2. Test PhysicalRobotTab on_launch_rviz signal routing
    with tempfile.TemporaryDirectory() as tmp_dir:
        config = ConfigStore(config_dir=Path(tmp_dir))
        tab = PhysicalRobotTab(config, lambda: "/test/ws")

        received_signal = []
        tab.sig_launch_physical_rviz.connect(lambda ip, dom: received_signal.append((ip, dom)))
        warning_shown = []
        tab.sig_show_warning.connect(lambda title, msg: warning_shown.append((title, msg)))

        # Empty IP -> warning shown, no launch
        tab.ent_robot_ip.setText("")
        tab.on_launch_rviz()
        assert len(warning_shown) == 1
        assert len(received_signal) == 0

        # Valid IP & Domain ID -> signal emitted
        tab.ent_robot_ip.setText("192.168.1.142")
        tab.ent_robot_domain_id.setText("15")
        tab.on_launch_rviz()
        assert len(received_signal) == 1
        assert received_signal[0] == ("192.168.1.142", "15")

    # 3. Test ModernSimulationLauncher physical RViz method validation
    win = ModernSimulationLauncher(enable_background_tasks=False)
    try:
        warnings = []
        win._show_warning_box = lambda title, msg: warnings.append((title, msg))
        # If IP is empty, launch_physical_robot_rviz aborts cleanly
        win.physical_tab.ent_robot_ip.setText("")
        win.launch_physical_robot_rviz()
        assert len(warnings) == 1
        assert win.container_state.is_not_running

        # Test physical_tab update_container_state reflection
        win.physical_tab.ent_robot_ip.setText("192.168.1.142")
        win.physical_tab._robot_detected = True
        win.physical_tab.update_container_state(is_running=True, is_physical_rviz=True)
        assert "noVNC" in win.physical_tab.btn_robot_rviz.text()
        win.physical_tab.update_container_state(is_running=False, is_physical_rviz=False)
        assert "Abrir RViz2" in win.physical_tab.btn_robot_rviz.text()
    finally:
        win.close()
        QtWidgets.QApplication.processEvents()


def test_sftp_incremental_sync():
    """Validates SyncStats behavior, incremental upload skipping, mtime preservation, and deletion."""
    from utils import SyncStats, sftp_upload_dir

    # 1. Test SyncStats properties and integer backwards-compatibility
    stats = SyncStats(uploaded=3, skipped=5, deleted=1)
    assert int(stats) == 3
    assert stats == 3
    assert stats.uploaded == 3
    assert stats.skipped == 5
    assert stats.deleted == 1
    assert stats.total_processed == 8

    # 2. Mock SFTP client to test incremental synchronization
    class MockSFTPAttr:
        def __init__(self, filename, size, mtime, is_dir=False):
            self.filename = filename
            self.st_size = size
            self.st_mtime = mtime
            self.st_mode = 0o040755 if is_dir else 0o100644

    class MockSFTPClient:
        def __init__(self):
            self.remote_fs = {}  # path -> (size, mtime, is_dir)
            self.uploaded_files = []
            self.removed_files = []
            self.utime_calls = []

        def stat(self, path):
            p = path.replace("\\", "/").rstrip("/")
            if p in self.remote_fs:
                s, m, is_dir = self.remote_fs[p]
                return MockSFTPAttr(p.split("/")[-1], s, m, is_dir)
            raise OSError("No such file or directory")

        def mkdir(self, path):
            p = path.replace("\\", "/").rstrip("/")
            self.remote_fs[p] = (0, 0, True)

        def listdir_attr(self, path):
            p = path.replace("\\", "/").rstrip("/")
            results = []
            prefix = p if p == "/" else p + "/"
            for k, (s, m, is_dir) in self.remote_fs.items():
                if k.startswith(prefix):
                    rel = k[len(prefix):]
                    if "/" not in rel and rel:
                        results.append(MockSFTPAttr(rel, s, m, is_dir))
            return results

        def put(self, src, dest):
            p = dest.replace("\\", "/").rstrip("/")
            sz = os.path.getsize(src)
            mt = int(os.path.getmtime(src))
            self.remote_fs[p] = (sz, mt, False)
            self.uploaded_files.append((src, p))

        def utime(self, path, times):
            p = path.replace("\\", "/").rstrip("/")
            if p in self.remote_fs:
                sz, _, is_dir = self.remote_fs[p]
                self.remote_fs[p] = (sz, times[1], is_dir)
            self.utime_calls.append((p, times))

        def remove(self, path):
            p = path.replace("\\", "/").rstrip("/")
            self.remote_fs.pop(p, None)
            self.removed_files.append(p)

        def rmdir(self, path):
            p = path.replace("\\", "/").rstrip("/")
            self.remote_fs.pop(p, None)

    with tempfile.TemporaryDirectory() as tmp_dir:
        src = Path(tmp_dir) / "src"
        src.mkdir()
        file1 = src / "node.py"
        file1.write_text("print('hello')", encoding="utf-8")
        file2 = src / "params.yaml"
        file2.write_text("param: 42", encoding="utf-8")

        mock_sftp = MockSFTPClient()

        # Initial sync: both files should be uploaded
        res1 = sftp_upload_dir(mock_sftp, src, "/home/ubuntu/ws/src")
        assert res1.uploaded == 2
        assert res1.skipped == 0
        assert len(mock_sftp.uploaded_files) == 2

        # Second sync: neither file changed, so both must be skipped
        mock_sftp.uploaded_files.clear()
        res2 = sftp_upload_dir(mock_sftp, src, "/home/ubuntu/ws/src")
        assert res2.uploaded == 0
        assert res2.skipped == 2
        assert len(mock_sftp.uploaded_files) == 0

        # Modify one file: only the modified file should be uploaded
        time.sleep(1.1)
        file1.write_text("print('hello modified')", encoding="utf-8")
        mock_sftp.uploaded_files.clear()
        res3 = sftp_upload_dir(mock_sftp, src, "/home/ubuntu/ws/src")
        assert res3.uploaded == 1
        assert res3.skipped == 1
        assert len(mock_sftp.uploaded_files) == 1
        assert "node.py" in mock_sftp.uploaded_files[0][0]

        # Add a remote file not in local directory, test delete_stale=True
        mock_sftp.remote_fs["/home/ubuntu/ws/src/obsolete.py"] = (10, 100, False)
        res4 = sftp_upload_dir(mock_sftp, src, "/home/ubuntu/ws/src", delete_stale=True)
        assert res4.deleted == 1
        assert "/home/ubuntu/ws/src/obsolete.py" in mock_sftp.removed_files


def test_remove_robot_packages_logic():
    """Validates get_local_package_names scanning and PhysicalRobotTab on_remove_robot_files guards."""
    from utils import get_local_package_names

    with tempfile.TemporaryDirectory() as tmp_dir:
        root = Path(tmp_dir)

        # 1. Workspace with src/ containing packages
        ws_src = root / "src"
        ws_src.mkdir()
        (ws_src / "nav_package").mkdir()
        (ws_src / "nav_package" / "package.xml").write_text(
            "<package><name>nav_package</name></package>", encoding="utf-8"
        )
        (ws_src / "vision_package").mkdir()
        (ws_src / "vision_package" / "package.xml").write_text(
            "<package><name>vision_package</name></package>", encoding="utf-8"
        )

        # Fake build and install folders that shouldn't be picked up as package names
        (root / "build").mkdir()
        (root / "build" / "fake_build_pkg").mkdir()
        (root / "build" / "fake_build_pkg" / "package.xml").write_text(
            "<package></package>", encoding="utf-8"
        )

        pkgs = get_local_package_names(root)
        assert "nav_package" in pkgs
        assert "vision_package" in pkgs
        assert "fake_build_pkg" not in pkgs
        assert "build" not in pkgs

        # 2. Test empty or non-existent path
        assert get_local_package_names("") == set()
        assert get_local_package_names(None) == set()
        assert get_local_package_names(root / "non_existent") == set()

        # 3. Test PhysicalRobotTab on_remove_robot_files guards
        config = ConfigStore(config_dir=root / "config")
        tab = PhysicalRobotTab(config, lambda: str(root))

        warnings = []
        tab.sig_show_warning.connect(lambda t, m: warnings.append((t, m)))

        # Empty IP -> warning
        tab.ent_robot_ip.setText("")
        tab.on_remove_robot_files(confirm=False)
        assert len(warnings) == 1
        assert "IP" in warnings[0][1]

        # Valid IP but empty workspace path -> warning
        tab_empty_ws = PhysicalRobotTab(config, lambda: "")
        warnings.clear()
        tab_empty_ws.sig_show_warning.connect(lambda t, m: warnings.append((t, m)))
        tab_empty_ws.ent_robot_ip.setText("192.168.1.142")
        tab_empty_ws.on_remove_robot_files(confirm=False)
        assert len(warnings) == 1
        assert "workspace" in warnings[0][1]


def test_image_missing_prompt_cross_thread_dispatch(monkeypatch):
    """
    Validates that when the course image is missing, the preparation prompt
    is dispatched safely to the main Qt GUI thread using run_on_main_thread,
    preventing launcher hangs caused by QTimer.singleShot from worker threads.
    """
    import threading
    from docker_service import DockerService

    win = ModernSimulationLauncher(enable_background_tasks=False)
    try:
        # Verify run_on_main_thread directly from background thread
        results = []
        def _bg_worker():
            win.run_on_main_thread(lambda: results.append(("direct", threading.current_thread().name)))
            win.run_on_main_thread(lambda: results.append(("delayed", threading.current_thread().name)), delay_ms=20)

        t = threading.Thread(target=_bg_worker)
        t.start()
        t.join()

        # Process Qt events to flush queued slot and timer
        for _ in range(10):
            QtWidgets.QApplication.processEvents()
            time.sleep(0.01)

        assert len(results) == 2
        assert results[0][0] == "direct"
        assert results[1][0] == "delayed"

        # Verify _on_launch_simulation with missing image triggers _prompt_initial_image_build
        monkeypatch.setattr(DockerService, "check_docker_running", lambda timeout=4.0: (True, ""))
        monkeypatch.setattr(DockerService, "is_image_available", lambda image_name=None, timeout=5.0: False)

        prompt_called = []
        monkeypatch.setattr(win, "_prompt_initial_image_build", lambda on_continue_callback=None: prompt_called.append(True))

        win._on_launch_simulation()

        # Wait for worker thread to execute and queue prompt
        for _ in range(20):
            QtWidgets.QApplication.processEvents()
            if prompt_called:
                break
            time.sleep(0.02)

        assert len(prompt_called) == 1

        # Verify launch_physical_robot_rviz with missing image also triggers _prompt_initial_image_build
        prompt_called_rviz = []
        monkeypatch.setattr(
            win,
            "_prompt_initial_image_build",
            lambda on_continue_callback=None: prompt_called_rviz.append(on_continue_callback),
        )

        win.launch_physical_robot_rviz(robot_ip="192.168.1.142", domain_id="0")

        for _ in range(20):
            QtWidgets.QApplication.processEvents()
            if prompt_called_rviz:
                break
            time.sleep(0.02)

        assert len(prompt_called_rviz) == 1
        assert callable(prompt_called_rviz[0])
    finally:
        win.close()
        QtWidgets.QApplication.processEvents()


def test_workspace_packages_filtering_and_loose_files():
    """
    Validates that:
    1. Only folders containing package.xml directly below workspace (or in src/) are discovered.
    2. Loose files like .pdf, .zip, .txt are completely excluded.
    3. Non-package folders without package.xml are completely excluded.
    4. PhysicalRobotTab.on_send_code alerts and aborts if no valid packages exist.
    """
    from utils import find_workspace_packages

    with tempfile.TemporaryDirectory() as tmp_dir:
        ws = Path(tmp_dir)

        # Loose files in workspace
        (ws / "guide.pdf").write_bytes(b"%PDF-1.4 dummy")
        (ws / "archive.zip").write_bytes(b"PK\x03\x04 dummy")
        (ws / "readme.txt").write_text("notes", encoding="utf-8")

        # Non-package folder
        (ws / "notes_folder").mkdir()
        (ws / "notes_folder" / "document.pdf").write_bytes(b"%PDF")

        # Valid package folders
        pkg1 = ws / "pkg_navegacion_p1"
        pkg1.mkdir()
        (pkg1 / "package.xml").write_text(
            "<package><name>pkg_navegacion_p1</name></package>", encoding="utf-8"
        )
        (pkg1 / "setup.py").write_text("# setup", encoding="utf-8")
        # Package internal asset/pdf should not prevent package from qualifying
        (pkg1 / "resource.pdf").write_bytes(b"%PDF")

        pkg2 = ws / "pkg_navegacion_p2"
        pkg2.mkdir()
        (pkg2 / "package.xml").write_text(
            "<package><name>pkg_navegacion_p2</name></package>", encoding="utf-8"
        )

        pkgs = find_workspace_packages(ws)
        pkg_names = [name for name, _ in pkgs]
        assert pkg_names == ["pkg_navegacion_p1", "pkg_navegacion_p2"]
        assert "guide.pdf" not in pkg_names
        assert "archive.zip" not in pkg_names
        assert "notes_folder" not in pkg_names

        # Test single package directory
        single_pkgs = find_workspace_packages(pkg1)
        assert len(single_pkgs) == 1
        assert single_pkgs[0][0] == "pkg_navegacion_p1"

        # Test PhysicalRobotTab on_send_code when workspace has NO packages (only loose files)
        with tempfile.TemporaryDirectory() as empty_pkg_dir:
            empty_ws = Path(empty_pkg_dir)
            (empty_ws / "only_pdf.pdf").write_bytes(b"%PDF")
            (empty_ws / "random_folder").mkdir()

            config = ConfigStore(config_dir=empty_ws / "config")
            tab = PhysicalRobotTab(config, lambda: str(empty_ws))
            tab.ent_robot_ip.setText("192.168.1.142")

            warnings = []
            tab.sig_show_warning.connect(lambda t, m: warnings.append((t, m)))
            tab.on_send_code()

            assert len(warnings) == 1
            assert "package.xml" in warnings[0][1]


def test_robot_topic_relay_bridge_and_docker_args(monkeypatch):
    """
    Validates:
    - DockerService.build_docker_run_args cleanly handles relay_port vs standalone peer_ip.
    - build_local_relay_shell_cmd produces a command well below Windows 32,767 char ceiling.
    - RobotTopicRelayBridge caches topic registrations and latched messages (/my_map, /tf_static)
      and replays them to late-joining Docker relay clients, plus forwards reverse frames.
    """
    import socket
    import struct
    import threading

    from docker_service import DockerService
    from utils import _RELAY_MAGIC, RobotTopicRelayBridge, build_local_relay_shell_cmd

    # 1. Verify relay_port Docker args and Windows command length limit
    relay_cmd = build_local_relay_shell_cmd(18888)
    args_relay = DockerService.build_docker_run_args(
        image_name="ros2-humble-nav-course:latest",
        container_name="test_relay_rviz",
        ros_cmd=f"{relay_cmd}ros2 launch turtlebot4_viz view_robot.launch.py",
        domain_id="0",
        robot_model="turtlebot4",
        ws_path="C:/fake/ws",
        web_port="6080",
        peer_ip="192.168.1.142",
        relay_port=18888,
    )
    args_relay_str = " ".join(args_relay)
    assert "<NetworkInterfaceAddress>" not in args_relay_str
    assert '<NetworkInterface autodetermine="true"/>' in args_relay_str
    assert "7410-7429:7410-7429/udp" not in args_relay_str
    assert len(args_relay_str) < 32767

    # 2. Verify standalone peer_ip adds ExternalNetworkAddress & UDP ports on non-Linux hosts
    monkeypatch.setattr(DockerService, "get_host_os", staticmethod(lambda: "windows"))
    monkeypatch.setattr(DockerService, "get_host_ip_for_target", staticmethod(lambda _ip: "192.168.1.50"))
    args_nat = DockerService.build_docker_run_args(
        image_name="ros2-humble-nav-course:latest",
        container_name="test_nat_rviz",
        ros_cmd="ros2 launch turtlebot4_viz view_robot.launch.py",
        domain_id="2",
        robot_model="turtlebot4",
        ws_path="C:/fake/ws",
        web_port="6080",
        peer_ip="192.168.1.142",
    )
    args_nat_str = " ".join(args_nat)
    assert "7910-7929:7910-7929/udp" in args_nat_str
    assert "<ExternalNetworkAddress>192.168.1.50</ExternalNetworkAddress>" in args_nat_str
    assert "<AllowMulticast>false</AllowMulticast>" in args_nat_str

    # 3. Verify RobotTopicRelayBridge frame caching, replay, and bidirectional forwarding
    def make_reg_frame(tid: int, topic: str, mtype: str, dur: int = 2) -> bytes:
        hdr = json.dumps({"id": tid, "topic": topic, "type": mtype, "dur": dur, "rel": 0}).encode("utf-8")
        body = struct.pack(">BH", 1, len(hdr)) + hdr
        return struct.pack(">I", len(body)) + body

    def make_msg_frame(tid: int, payload: bytes) -> bytes:
        body = struct.pack(">BH", 0, tid) + payload
        return struct.pack(">I", len(body)) + body

    reg_map = make_reg_frame(1, "/my_map", "nav_msgs/msg/OccupancyGrid", dur=2)
    msg_map = make_msg_frame(1, b"\x00\x01MAP_DATA")
    reg_tf_static = make_reg_frame(2, "/tf_static", "tf2_msgs/msg/TFMessage", dur=1)
    msg_tf_1 = make_msg_frame(2, b"TF1")
    msg_tf_2 = make_msg_frame(2, b"TF2")

    # Fake Paramiko SSH channel & client feeding pre-connect latched frames
    class FakeChannel:
        def __init__(self, stream_bytes: bytes):
            self._buf = bytearray(stream_bytes)
            self._lock = threading.Lock()
            self._closed = False
            self.sent_reverse: list[bytes] = []

        def settimeout(self, _t):
            pass

        def recv(self, n: int) -> bytes:
            for _ in range(100):
                with self._lock:
                    if self._buf:
                        chunk = bytes(self._buf[:n])
                        del self._buf[:n]
                        return chunk
                    if self._closed:
                        return b""
                time.sleep(0.01)
            return b""

        def recv_stderr_ready(self) -> bool:
            return False

        def recv_stderr(self, _n: int) -> bytes:
            while not self._closed:
                time.sleep(0.02)
            return b""

        def sendall(self, data: bytes) -> None:
            self.sent_reverse.append(data)

        def close(self) -> None:
            with self._lock:
                self._closed = True

    class FakeOut:
        def __init__(self, chan):
            self.channel = chan

    class FakeStdin:
        def __init__(self, chan):
            self._chan = chan

        def close(self) -> None:
            self._chan.shutdown_write_called = True

        def __del__(self):
            self.close()

    class FakeTransport:
        def __init__(self, chan):
            self._chan = chan

        def open_session(self, timeout=None):  # noqa: ARG002
            return self._chan

    class FakeSSHClient:
        def __init__(self, chan, use_transport: bool = True):
            self._chan = chan
            self._use_transport = use_transport

        def set_missing_host_key_policy(self, _p):
            pass

        def connect(self, *_a, **_kw):
            pass

        def get_transport(self):
            return FakeTransport(self._chan) if self._use_transport else None

        def exec_command(self, _cmd):
            return FakeStdin(self._chan), FakeOut(self._chan), None

        def close(self):
            self._chan.close()

    # Add exec_command & shutdown_write_called tracking on FakeChannel
    FakeChannel.shutdown_write_called = False
    FakeChannel.exec_command = lambda self, _cmd: setattr(self, "exec_called", True)

    initial_stream = b"noise\n" + _RELAY_MAGIC + reg_map + msg_map + reg_tf_static + msg_tf_1 + msg_tf_2
    fake_chan = FakeChannel(initial_stream)
    import paramiko

    monkeypatch.setattr(paramiko, "SSHClient", lambda: FakeSSHClient(fake_chan, use_transport=True))

    bridge = RobotTopicRelayBridge("192.168.1.142", bind_host="127.0.0.1")
    port = bridge.start(timeout=5.0)
    try:
        assert getattr(fake_chan, "exec_called", False)
        assert not fake_chan.shutdown_write_called
        # Allow pump thread to cache initial frames BEFORE Docker client connects
        time.sleep(0.15)
        with socket.create_connection(("127.0.0.1", port), timeout=3.0) as client:
            client.settimeout(3.0)
            received = bytearray()
            expected = _RELAY_MAGIC + reg_map + reg_tf_static + msg_tf_1 + msg_tf_2 + msg_map
            while len(received) < len(expected):
                chunk = client.recv(4096)
                assert chunk
                received.extend(chunk)
            assert received[:8] == _RELAY_MAGIC
            # Verify all reg + latched frames were replayed
            for part in (reg_map, reg_tf_static, msg_tf_1, msg_tf_2, msg_map):
                assert part in received

            # Verify reverse message forwarding (RViz2 -> robot)
            rev_frame = make_msg_frame(9, b"GOAL_POSE")
            client.sendall(rev_frame)
            for _ in range(30):
                if fake_chan.sent_reverse:
                    break
                time.sleep(0.02)
            assert b"".join(fake_chan.sent_reverse) == rev_frame
    finally:
        bridge.stop()

    # 4. Verify ModernSimulationLauncher.launch_physical_robot_rviz uses RobotTopicRelayBridge and falls back cleanly
    import utils as utils_mod
    from docker_service import DockerState

    win = ModernSimulationLauncher(enable_background_tasks=False)
    try:
        win._docker_state = DockerState.RUNNING
        win.physical_tab.ent_robot_ip.setText("192.168.1.142")
        win.physical_tab.ent_robot_user.setText("ubuntu")
        win.physical_tab.ent_robot_password.setText("turtlebot4")
        win.physical_tab.ent_robot_domain_id.setText("0")

        monkeypatch.setattr(DockerService, "check_docker_running", lambda timeout=4.0: (True, ""))
        monkeypatch.setattr(DockerService, "is_image_available", lambda image_name=None, timeout=5.0: True)
        monkeypatch.setattr(DockerService, "is_image_up_to_date", lambda *a, **kw: True)
        monkeypatch.setattr(DockerService, "stop_container", lambda *a, **kw: (True, ""))
        monkeypatch.setattr(DockerService, "is_container_running", lambda *a, **kw: False)

        captured_cmds: list[list[str]] = []

        class FakeRunner:
            def __init__(self, cmd):
                captured_cmds.append(cmd)
                self.signals = utils_mod.ProcessRunnerSignals()
                self._running = False

            def start(self):
                self._running = False
                self.signals.finished.emit(0)

            def isRunning(self):
                return self._running

        class FakeBridge:
            stopped = 0

            def __init__(self, **kwargs):
                self.kwargs = kwargs

            def start(self, timeout=10.0):
                return 23456

            def stop(self):
                FakeBridge.stopped += 1

        monkeypatch.setattr("main_window.ProcessRunnerThread", FakeRunner)
        monkeypatch.setattr("main_window.RobotTopicRelayBridge", FakeBridge)

        win.launch_physical_robot_rviz(robot_ip="192.168.1.142", domain_id="0")
        for _ in range(30):
            QtWidgets.QApplication.processEvents()
            if captured_cmds:
                break
            time.sleep(0.02)

        assert len(captured_cmds) == 1
        cmd_str = " ".join(captured_cmds[0])
        assert "23456" in cmd_str
        assert "base64.b64decode" in cmd_str
        assert FakeBridge.stopped >= 1
    finally:
        win.close()
        QtWidgets.QApplication.processEvents()


def test_ssh_connection_retries_and_resilience(monkeypatch):
    """
    Validates SSH reliability improvements:
    - connect_ssh_with_retries retries transient 'No existing session' errors,
      disables key/agent probing when a password is given, and enables keepalive.
    - Falls back once to key auth on BadAuthenticationType.
    - Fails fast without retrying on AuthenticationException.
    - PhysicalRobotTab.on_compile recovers cleanly from transient SSH session failures.
    - open_robot_ssh_terminal passes ConnectTimeout, ConnectionAttempts, ServerAliveInterval,
      and UserKnownHostsFile=/dev/null.
    """
    import paramiko
    import utils as utils_mod

    # 1. Transient "No existing session" recovered on 3rd attempt
    attempts_log = []
    closed_clients = []
    keepalives = []

    class FlakyTransport:
        def set_keepalive(self, interval):
            keepalives.append(interval)

    class FlakySSHClient:
        def __init__(self):
            self.closed = False

        def set_missing_host_key_policy(self, _p):
            pass

        def connect(self, host, **kwargs):
            attempts_log.append((host, kwargs))
            if len(attempts_log) < 3:
                raise paramiko.SSHException("No existing session")

        def get_transport(self):
            return FlakyTransport()

        def close(self):
            self.closed = True
            closed_clients.append(self)

    monkeypatch.setattr(paramiko, "SSHClient", FlakySSHClient)
    logs = []
    client = utils_mod.connect_ssh_with_retries(
        host="192.168.1.142",
        port=22,
        username="ubuntu",
        password="turtlebot4",
        max_attempts=4,
        retry_delay=0.0,
        log_cb=logs.append,
    )
    assert len(attempts_log) == 3
    assert len(closed_clients) == 2
    assert keepalives == [15]
    assert attempts_log[0][1]["allow_agent"] is False
    assert attempts_log[0][1]["look_for_keys"] is False
    assert any("No existing session" in msg for msg in logs)
    assert client is not None

    # 2. BadAuthenticationType falls back once to local SSH keys without consuming retry budget
    key_fallback_calls = []

    class KeyFallbackSSHClient:
        def set_missing_host_key_policy(self, _p):
            pass

        def connect(self, _host, **kwargs):
            key_fallback_calls.append((kwargs["allow_agent"], kwargs["look_for_keys"]))
            if not kwargs["allow_agent"]:
                raise paramiko.BadAuthenticationType("Password auth disabled", ["publickey"])

        def get_transport(self):
            return None

        def close(self):
            pass

    monkeypatch.setattr(paramiko, "SSHClient", KeyFallbackSSHClient)
    utils_mod.connect_ssh_with_retries(
        host="192.168.1.142",
        username="ubuntu",
        password="turtlebot4",
        max_attempts=2,
        retry_delay=0.0,
    )
    assert key_fallback_calls == [(False, False), (True, True)]

    # 3. AuthenticationException fails immediately without retries
    bad_pw_calls = []

    class BadPasswordSSHClient:
        def set_missing_host_key_policy(self, _p):
            pass

        def connect(self, _host, **_kwargs):
            bad_pw_calls.append(1)
            raise paramiko.AuthenticationException("Authentication failed.")

        def close(self):
            pass

    monkeypatch.setattr(paramiko, "SSHClient", BadPasswordSSHClient)
    with pytest.raises(paramiko.AuthenticationException):
        utils_mod.connect_ssh_with_retries(
            host="192.168.1.142",
            username="ubuntu",
            password="wrong",
            max_attempts=4,
            retry_delay=0.0,
        )
    assert len(bad_pw_calls) == 1

    # 4. PhysicalRobotTab.on_compile retries when exec_command hits "No existing session"
    exec_attempts = []

    class FakeStdout:
        def __init__(self, lines, rc=0):
            self._lines = list(lines)
            self.channel = type("Chan", (), {"recv_exit_status": staticmethod(lambda: rc)})()

        def readline(self):
            return self._lines.pop(0) if self._lines else ""

    class CompileSSHClient:
        def set_missing_host_key_policy(self, _p):
            pass

        def connect(self, *_a, **_kw):
            pass

        def get_transport(self):
            return FlakyTransport()

        def exec_command(self, _cmd, get_pty=False):  # noqa: ARG002
            exec_attempts.append(1)
            if len(exec_attempts) == 1:
                raise paramiko.SSHException("No existing session")
            return None, FakeStdout(["Starting build...\n", "Summary: 1 package finished\n"], rc=0), None

        def close(self):
            pass

    monkeypatch.setattr(paramiko, "SSHClient", CompileSSHClient)
    monkeypatch.setattr(utils_mod.time, "sleep", lambda _s: None)

    with tempfile.TemporaryDirectory() as tmp_dir:
        config = ConfigStore(config_dir=Path(tmp_dir))
        tab = PhysicalRobotTab(config, lambda: tmp_dir)
        tab.ent_robot_ip.setText("192.168.1.142")

        compile_logs = []
        compile_info = []
        compile_warnings = []
        tab.sig_log_message.connect(compile_logs.append)
        tab.sig_show_info.connect(lambda t, m: compile_info.append((t, m)))
        tab.sig_show_warning.connect(lambda t, m: compile_warnings.append((t, m)))

        tab.on_compile()
        for _ in range(50):
            QtWidgets.QApplication.processEvents()
            if compile_info or compile_warnings:
                break
            time.sleep(0.02)

        assert not compile_warnings
        assert len(compile_info) == 1
        assert len(exec_attempts) == 2
        assert any("Reintentando" in line for line in compile_logs)

    # 5. open_robot_ssh_terminal includes robust OpenSSH options
    launched_cmds = []
    monkeypatch.setattr(
        utils_mod.subprocess,
        "Popen",
        lambda cmd, **_kw: launched_cmds.append(cmd),
    )
    ok, _msg = utils_mod.open_robot_ssh_terminal(
        ip="192.168.1.142",
        user="ubuntu",
        password="turtlebot4",
        port="22",
        remote_ws="~/ros2_ws",
    )
    assert ok is True
    assert len(launched_cmds) == 1
    cmd_repr = launched_cmds[0] if isinstance(launched_cmds[0], str) else " ".join(launched_cmds[0])
    for expected_flag in (
        "ConnectTimeout=10",
        "ConnectionAttempts=3",
        "ServerAliveInterval=15",
        "UserKnownHostsFile=/dev/null",
    ):
        assert expected_flag in cmd_repr


def test_arp_lookup_and_ping_reachability(monkeypatch):
    """
    Validates ARP table parsing under non-UTF-8 locales (e.g. Spanish Windows CP850)
    and ensures ping_device rejects ICMP Destination Net/Host Unreachable responses
    where Windows ping.exe exits with code 0.
    """
    import subprocess
    import utils as utils_mod

    # 1. get_ip_from_mac must request errors="replace" and parse CP850-decoded ARP output
    arp_cp850_bytes = (
        b"Interfaz: 192.168.1.145 --- 0xc\r\n"
        b"  Direcci\xa2n de Internet          Direcci\xa2n f\xa1sica      Tipo\r\n"
        b"  192.168.1.1           00-22-6b-6e-41-d3     din\xa0mico\r\n"
        b"  192.168.1.142         e4-5f-01-bd-05-1a     din\xa0mico\r\n"
    )
    captured_arp_kwargs = {}

    def fake_arp_check_output(cmd, **kwargs):
        if cmd[:2] == ["arp", "-a"]:
            captured_arp_kwargs.update(kwargs)
            assert kwargs.get("text") is True
            assert kwargs.get("errors") == "replace"
            return arp_cp850_bytes.decode("utf-8", errors=kwargs["errors"])
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(utils_mod.subprocess, "check_output", fake_arp_check_output)
    assert utils_mod.get_ip_from_mac("e4:5f:01:bd:05:1a") == "192.168.1.142"
    assert utils_mod.get_ip_from_mac("E4-5F-01-BD-05-1A") == "192.168.1.142"
    assert utils_mod.get_ip_from_mac("aa:bb:cc:dd:ee:ff") is None
    assert captured_arp_kwargs.get("errors") == "replace"

    # 2. ping_device must reject exit-code-0 ICMP unreachable replies and accept TTL replies
    ping_responses = [
        (
            "Haciendo ping a 192.168.1.142 con 32 bytes de datos:\n"
            "Respuesta desde 172.16.18.1: Red de destino inaccesible.\n"
            "Paquetes: enviados = 1, recibidos = 1, perdidos = 0\n"
        ),
        (
            "Pinging 192.168.1.142 with 32 bytes of data:\n"
            "Reply from 172.16.18.1: Destination net unreachable.\n"
            "Packets: Sent = 1, Received = 1, Lost = 0 (0% loss),\n"
        ),
        "Respuesta desde 192.168.1.142: bytes=32 tiempo=3ms TTL=64\n",
        "64 bytes from 192.168.1.142: icmp_seq=1 ttl=64 time=2.1 ms\n",
    ]

    def fake_ping_check_output(cmd, **kwargs):
        assert kwargs.get("text") is True
        assert kwargs.get("errors") == "replace"
        return ping_responses.pop(0)

    monkeypatch.setattr(utils_mod.subprocess, "check_output", fake_ping_check_output)
    assert utils_mod.ping_device("192.168.1.142", timeout=0.5) is False
    assert utils_mod.ping_device("192.168.1.142", timeout=0.5) is False
    assert utils_mod.ping_device("192.168.1.142", timeout=0.5) is True
    assert utils_mod.ping_device("192.168.1.142", timeout=0.5) is True

    def fake_ping_fail(cmd, **kwargs):
        raise subprocess.CalledProcessError(returncode=1, cmd=cmd)

    monkeypatch.setattr(utils_mod.subprocess, "check_output", fake_ping_fail)
    assert utils_mod.ping_device("192.168.1.142", timeout=0.5) is False
    assert utils_mod.ping_device("", timeout=0.5) is False

    # 3. PhysicalRobotTab scan behavior on eduroam vs HriLabRobots
    import physical_tab as physical_tab_mod

    with tempfile.TemporaryDirectory() as tmp_dir:
        config = ConfigStore(config_dir=Path(tmp_dir))
        config.set("robot_ip", "192.168.1.142")
        tab = PhysicalRobotTab(config, lambda: "/fake/ws")
        tab.load_preferences()

        results = []
        tab.sig_scan_finished.connect(
            lambda wifi_ok, ssid, found, ip, msg: results.append(
                (wifi_ok, ssid, found, ip, msg)
            )
        )

        # Case A: eduroam with saved 192.168.1.142 -> not falsely detected
        monkeypatch.setattr(physical_tab_mod, "get_connected_ssid", lambda: "eduroam")
        monkeypatch.setattr(physical_tab_mod, "get_local_ip", lambda: "172.16.19.46")
        monkeypatch.setattr(physical_tab_mod, "get_ip_from_mac", lambda _mac: None)
        monkeypatch.setattr(physical_tab_mod, "ping_device", lambda _ip, timeout=0.5: False)

        tab.start_robot_scan(deep_sweep=False)
        for _ in range(50):
            QtWidgets.QApplication.processEvents()
            if results:
                break
            time.sleep(0.02)

        assert len(results) == 1
        assert results[0][:4] == (False, "eduroam", False, "")

        # Case B: HriLabRobots where ARP lookup finds robot IP
        results.clear()
        monkeypatch.setattr(physical_tab_mod, "get_connected_ssid", lambda: "HriLabRobots")
        monkeypatch.setattr(physical_tab_mod, "get_local_ip", lambda: "192.168.1.145")
        monkeypatch.setattr(
            physical_tab_mod, "get_ip_from_mac", lambda _mac: "192.168.1.142"
        )

        tab.start_robot_scan(deep_sweep=False)
        for _ in range(50):
            QtWidgets.QApplication.processEvents()
            if results:
                break
            time.sleep(0.02)

        assert len(results) == 1
        assert results[0][:4] == (True, "HriLabRobots", True, "192.168.1.142")


if __name__ == "__main__":
    print("Running tests...")
    test_theme_palettes_and_stylesheet()
    print("[OK] test_theme_palettes_and_stylesheet passed")
    test_ansi_color_parser()
    print("[OK] test_ansi_color_parser passed")
    test_dockerfile_sync()
    print("[OK] test_dockerfile_sync passed")
    test_cyclonedds_and_domain_id_configuration()
    print("[OK] test_cyclonedds_and_domain_id_configuration passed")
    test_exception_report_builder()
    print("[OK] test_exception_report_builder passed")
    test_physical_tab_widget()
    print("[OK] test_physical_tab_widget passed")
    test_main_window_integration()
    print("[OK] test_main_window_integration passed")
    test_robot_registry()
    print("[OK] test_robot_registry passed")
    test_config_store_workspace_validation()
    print("[OK] test_config_store_workspace_validation passed")
    test_config_store_world_fallback()
    print("[OK] test_config_store_world_fallback passed")
    test_dialog_stylesheets_and_variants()
    print("[OK] test_dialog_stylesheets_and_variants passed")
    test_container_state_and_button_robustness()
    print("[OK] test_container_state_and_button_robustness passed")
    test_docker_startup_progress_timer()
    print("[OK] test_docker_startup_progress_timer passed")
    test_docker_service_detection()
    print("[OK] test_docker_service_detection passed")
    test_docker_command_length_windows_limits()
    print("[OK] test_docker_command_length_windows_limits passed")
    test_dialog_and_message_box_dark_mode()
    print("[OK] test_dialog_and_message_box_dark_mode passed")
    test_physical_robot_rviz_launch_configuration()
    print("[OK] test_physical_robot_rviz_launch_configuration passed")
    test_sftp_incremental_sync()
    print("[OK] test_sftp_incremental_sync passed")
    test_remove_robot_packages_logic()
    print("[OK] test_remove_robot_packages_logic passed")
    test_workspace_packages_filtering_and_loose_files()
    print("[OK] test_workspace_packages_filtering_and_loose_files passed")
    test_image_missing_prompt_cross_thread_dispatch(pytest.MonkeyPatch())
    print("[OK] test_image_missing_prompt_cross_thread_dispatch passed")
    test_robot_topic_relay_bridge_and_docker_args(pytest.MonkeyPatch())
    print("[OK] test_robot_topic_relay_bridge_and_docker_args passed")
    test_ssh_connection_retries_and_resilience(pytest.MonkeyPatch())
    print("[OK] test_ssh_connection_retries_and_resilience passed")
    test_arp_lookup_and_ping_reachability(pytest.MonkeyPatch())
    print("[OK] test_arp_lookup_and_ping_reachability passed")
    print("\nAll 24 test suites passed successfully!")
