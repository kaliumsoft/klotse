from PySide6.QtCore import QSettings, Qt
import pytest
from PySide6.QtGui import QColor, QImage

from klotse.ui import branding


def make_image(path, width=1280, height=768, fmt="JPG"):
    image = QImage(width, height, QImage.Format_RGB32)
    image.fill(QColor("#224466"))
    assert image.save(str(path), fmt)


@pytest.fixture
def assets(tmp_path, monkeypatch):
    monkeypatch.setattr(branding, "ASSETS", tmp_path)
    return tmp_path


def test_without_a_logo_nothing_is_shown_and_nothing_fails(qtbot, assets):
    assert branding.logo_path() is None
    assert branding.app_icon().isNull()
    assert branding.square_logo().isNull()


def test_logo_is_cropped_to_a_centered_square(qtbot, assets):
    image = QImage(1408, 768, QImage.Format_RGB32)
    image.fill(QColor("white"))
    for x in range(320, 1088):  # the artwork occupies the centered 768x768 square
        for y in range(768):
            image.setPixelColor(x, y, QColor("#2255bb"))
    assert image.save(str(assets / "klotse_logo.jpg"), "JPG")
    assert branding.logo_path() == assets / "klotse_logo.jpg"
    assert not branding.app_icon().isNull()
    square = branding.square_logo()
    assert (square.width(), square.height()) == (768, 768)
    corner = square.toImage().pixelColor(5, 5)
    assert corner.blue() > 150 and corner.red() < 80  # no white margin
    scaled = branding.square_logo(128)
    assert (scaled.width(), scaled.height()) == (128, 128)


def test_small_logo_is_not_enlarged(qtbot, assets):
    make_image(assets / "logo.jpg", 300, 200)
    small = branding.square_logo(512)
    assert (small.width(), small.height()) == (200, 200)


def test_png_is_preferred_and_a_corrupt_file_is_ignored(qtbot, assets):
    make_image(assets / "logo.jpg")
    make_image(assets / "klotse_logo.png", 100, 100, "PNG")
    assert branding.logo_path() == assets / "klotse_logo.png"
    (assets / "klotse_logo.png").write_bytes(b"not an image")
    assert branding.square_logo().isNull() and branding.app_icon().isNull()  # unreadable: no icon, no crash


@pytest.mark.parametrize(("backend", "message"), [
    (None, None),
    ("python", "Kubernetes reads and writes use Python."),
    ("go-helper", "Go backend enabled: Kubernetes resources, metrics, logs and resource writes."),
])
def test_startup_shows_a_splash_until_the_window_is_up(qtbot, monkeypatch, tmp_path, capsys, backend, message):
    import klotse.__main__ as entry

    events = []

    class Signal:
        def connect(self, fn):
            pass

    class FakeApp:
        aboutToQuit = Signal()

        def __init__(self, argv):
            pass

        def setApplicationName(self, name):
            events.append(("name", name))

        def setDesktopFileName(self, name):
            events.append(("desktop file", name))

        def setFont(self, font):
            events.append("font")

        def setWindowIcon(self, icon):
            events.append("icon")

        def processEvents(self):
            events.append("process")

        def exec(self):
            return 0

    class FakeWindow:
        closing = Signal()

        def __init__(self, factory):
            events.append("window.init")

        def restore_clusters(self, progress=None):
            events.append("window.restore")
            progress("Reconnecting a (1/1)…")

        def show(self):
            events.append("window.show")

        def shutdown(self):
            pass

        def statusBar(self):
            return self

        def showMessage(self, text, timeout):
            events.append(text)

    if backend is None:
        monkeypatch.delenv("KLOTSE_OVERVIEW_BACKEND", raising=False)
    else:
        monkeypatch.setenv("KLOTSE_OVERVIEW_BACKEND", backend)
    monkeypatch.setattr(entry, "QApplication", FakeApp)
    monkeypatch.setattr(entry, "MainWindow", FakeWindow)
    monkeypatch.setattr(entry, "collect_garbage_on_gui_thread", lambda: events.append("gc.gui"))
    monkeypatch.setattr(entry.theme, "apply", lambda app, chosen=None: None)
    monkeypatch.setattr(entry, "default_store", lambda: QSettings(str(tmp_path / "Klotse.ini"), QSettings.IniFormat))
    class FakeSplash:
        def finish(self, window):
            events.append("splash.finish")

    def make_splash():
        events.append("splash.show")
        return FakeSplash()

    monkeypatch.setattr(entry.branding, "make_splash", make_splash)
    monkeypatch.setattr(entry.branding, "splash_message", lambda splash, text: events.append(("splash", text)))
    with pytest.raises(SystemExit):
        entry.main([])  # no command-line arguments, whatever pytest was started with
    expected = ["gc.gui", "font", ("name", "Klotse"), ("desktop file", "klotse"), "icon", "splash.show", "window.init", "window.restore",
                ("splash", "Reconnecting a (1/1)…"), "window.show", "splash.finish"]
    if message:
        expected.append(message)
        assert message in capsys.readouterr().err
    assert events == expected


def test_splash_shows_the_logo_and_the_latest_message(qtbot):
    splash = branding.make_splash()
    qtbot.addWidget(splash)
    assert splash.pixmap().size().toTuple() == (440, 400) and splash.message() == "Starting Klotse…"
    assert splash.windowFlags() & Qt.WindowStaysOnTopHint  # a terminal-started macOS app is behind the terminal
    branding.splash_message(splash, "Reconnecting a (1/2)…")
    assert splash.message() == "Reconnecting a (1/2)…"


def test_macos_app_name_is_only_attempted_for_a_source_run_on_a_mac(monkeypatch):
    monkeypatch.setattr(branding.sys, "platform", "win32")
    assert branding.set_macos_app_name() is False  # other platforms: nothing to do
    monkeypatch.setattr(branding.sys, "platform", "darwin")
    monkeypatch.setattr(branding.sys, "frozen", True, raising=False)
    assert branding.set_macos_app_name() is False  # a packaged app is named by its Info.plist


def test_macos_app_name_never_raises_when_the_objc_runtime_is_unavailable(monkeypatch):
    import ctypes.util  # before sys.platform is faked: on Python 3.14 the module runs macOS-only code at import when it says darwin
    monkeypatch.setattr(branding.sys, "platform", "darwin")
    monkeypatch.delattr(branding.sys, "frozen", raising=False)
    monkeypatch.setattr(ctypes.util, "find_library", lambda name: None)
    assert branding.set_macos_app_name() is False


def test_garbage_is_collected_only_on_the_gui_thread(qtbot):
    import gc
    import threading
    import weakref

    import klotse.__main__ as entry

    class Node:
        pass

    threads = []
    record = lambda phase, info: threads.append(threading.current_thread()) if phase == "start" else None  # noqa: E731
    gc.callbacks.append(record)
    timer = entry.collect_garbage_on_gui_thread()
    try:
        assert not gc.isenabled()  # worker threads never start a collection by themselves
        cycle = Node()
        cycle.me = cycle
        gone = weakref.ref(cycle)
        del cycle
        worker = threading.Thread(target=lambda: [[Node() for _ in range(2000)] for _ in range(20)])
        worker.start()
        worker.join()  # allocates far past the automatic threshold, yet collects nothing
        assert gone() is not None
        qtbot.waitUntil(lambda: gone() is None, timeout=3000)  # the timer's young-generation pass frees the cycle
        assert threads and all(thread is threading.main_thread() for thread in threads)
    finally:
        timer.stop()
        gc.callbacks.remove(record)
        gc.enable()
