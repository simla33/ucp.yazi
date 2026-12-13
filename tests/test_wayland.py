"""Private Sway/X11 clipboard integration; never connects to desktop displays or buses."""
import importlib.util
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import unittest

from support.integration import IntegrationTest, PNG, REPO, eventually, uri_bytes


PORTAL_TARGET = "application/vnd.portal.filetransfer"
PORTAL_KEY = b"ucp-private-transfer"
# Only the FileTransfer service is simulated. The production Python owner,
# GTK clipboard, private X server, Wayland compositor and Yazi are all real.
PRIVATE_FILETRANSFER = r'''
import os
from pathlib import Path
import sys
from gi.repository import Gio, GLib

interface = Gio.DBusNodeInfo.new_for_xml("""
<node>
  <interface name="org.freedesktop.portal.FileTransfer">
    <method name="StartTransfer">
      <arg type="a{sv}" direction="in"/><arg type="s" direction="out"/>
    </method>
    <method name="AddFiles">
      <arg type="s" direction="in"/><arg type="ah" direction="in"/>
      <arg type="a{sv}" direction="in"/>
    </method>
    <method name="StopTransfer"><arg type="s" direction="in"/></method>
  </interface>
</node>
""").interfaces[0]
connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
key = "ucp-private-transfer"

def called(connection, sender, path, interface, method, parameters, invocation):
    try:
        args = parameters.unpack()
        if method == "StartTransfer":
            assert args[0]["writable"] is False
            assert args[0]["autostop"] is False
            invocation.return_value(GLib.Variant("(s)", (key,)))
            return
        assert args[0] == key
        if method == "AddFiles":
            descriptors = invocation.get_message().get_unix_fd_list()
            assert args[1]
            for handle in args[1]:
                descriptor = descriptors.get(handle)
                try:
                    os.fstat(descriptor)
                finally:
                    os.close(descriptor)
        invocation.return_value(GLib.Variant("()", ()))
    except Exception as error:
        invocation.return_dbus_error("org.freedesktop.portal.Error.Failed", str(error))

registration = connection.register_object(
    "/org/freedesktop/portal/documents", interface, called, None, None)
owner = Gio.bus_own_name_on_connection(
    connection, "org.freedesktop.portal.Documents", Gio.BusNameOwnerFlags.NONE,
    lambda *_: Path(sys.argv[1]).write_text("ready"),
    lambda *_: sys.exit("Private FileTransfer bus name unavailable"))
GLib.MainLoop().run()
'''


def start_private_filetransfer(test):
    """Make the real X11 portal owner succeed without using the desktop bus."""
    if not shutil.which("dbus-daemon") or not importlib.util.find_spec("gi"):
        test.skipTest("dbus-daemon and PyGObject required for private portal regression")
    import gi
    try:
        gi.require_version("Gtk", "4.0")
        gi.require_version("Gdk", "4.0")
    except ValueError as error:
        test.skipTest("GTK 4 introspection required for private portal regression: " + str(error))
    address = "unix:path=" + str(test.root / "private-bus")
    test.env["DBUS_SESSION_BUS_ADDRESS"] = address
    ready = test.root / "filetransfer-ready"
    log = test.root / "filetransfer.log"
    with log.open("wb") as output:
        bus = test.processes.spawn(
            [shutil.which("dbus-daemon"), "--session", "--nofork", "--nopidfile",
             "--address=" + address],
            env=test.env, stdout=output, stderr=output,
        )

        def bus_ready():
            if bus.poll() is not None:
                raise RuntimeError("private session bus exited: " + log.read_text(errors="replace"))
            return (test.root / "private-bus").exists()

        eventually(bus_ready, "private session bus socket")
        service = test.processes.spawn(
            [sys.executable, "-c", PRIVATE_FILETRANSFER, str(ready)],
            env=test.env, stdout=output, stderr=output,
        )

    def service_ready():
        if service.poll() is not None:
            raise RuntimeError("private FileTransfer service exited: " + log.read_text(errors="replace"))
        return ready.exists()

    eventually(service_ready, "private FileTransfer service registration")


class X11PortalClipboardTests(IntegrationTest):
    def test_private_portal_owns_real_x11_clipboard(self):
        start_private_filetransfer(self)
        source = self.write(self.src / "X11 'é% portal.txt", b"private X11 portal bytes\0\xff")
        self.start(self.src)
        self.begin("copy")
        self.finish("copy")
        self.assertEqual(self.clip_read(), uri_bytes([source]))
        self.assertIn(PORTAL_TARGET.encode(), self.clip_read("TARGETS").splitlines())
        self.assertEqual(self.clip_read(PORTAL_TARGET), PORTAL_KEY)
        self.cd(self.dst)
        self.begin()
        self.finish()
        self.assertEqual((self.dst / source.name).read_bytes(), source.read_bytes())
        self.no_staging()


class WaylandClipboardTests(IntegrationTest):
    use_x11 = False

    def setUp(self):
        missing = [name for name in ("sway", "wl-copy", "wl-paste") if not shutil.which(name)]
        if missing:
            self.skipTest("native Wayland tools missing: " + ", ".join(missing))
        super().setUp()
        config = self.root / "sway.conf"
        config.write_text("xwayland disable\noutput * mode 1280x720\nseat seat0 fallback true\n")
        compositor_env = dict(self.env)
        compositor_env.pop("WAYLAND_DISPLAY", None)
        compositor_env.pop("DISPLAY", None)
        compositor_env.pop("SWAYSOCK", None)
        compositor_env.update(
            WLR_BACKENDS="headless", WLR_RENDERER="pixman", WLR_HEADLESS_OUTPUTS="1",
            WLR_LIBINPUT_NO_DEVICES="1", XDG_SESSION_TYPE="wayland",
            DBUS_SESSION_BUS_ADDRESS="unix:path=" + str(self.root / "no-session-bus"),
        )
        log = self.root / "sway.log"
        with log.open("wb") as output:
            self.compositor = self.processes.spawn(
                [shutil.which("sway"), "--config", str(config)], env=compositor_env,
                stdout=output, stderr=output,
            )

        def socket_ready():
            if self.compositor.poll() is not None:
                raise RuntimeError("isolated Sway exited: " + log.read_text(errors="replace"))
            return next((p for p in (self.root / "runtime").glob("wayland-*")
                         if stat.S_ISSOCK(p.stat().st_mode)), None)

        socket = eventually(socket_ready, "private headless Wayland socket")
        self.env.update(WAYLAND_DISPLAY=socket.name, XDG_SESSION_TYPE="wayland")

    def clip(self, data, target="text/uri-list"):
        owner = self.processes.spawn(
            [shutil.which("wl-copy"), "--foreground", "--type", target],
            env=self.env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        owner.stdin.write(data)
        owner.stdin.close()
        self.owners.append(owner)
        eventually(lambda: self.clip_read(target) == data, "private Wayland clipboard ownership")

    def clip_read(self, target="text/uri-list"):
        try:
            output = subprocess.run(
                [shutil.which("wl-paste"), "--no-newline", "--type", target],
                env=self.env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=2,
            )
        except subprocess.TimeoutExpired:
            return None
        return output.stdout if output.returncode == 0 else None

    def test_copy_multiple_local_files_and_paste_exact_bytes(self):
        sources = [self.write(self.src / "a space 'é%.txt", b"one"),
                   self.write(self.src / "b.txt", b"two")]
        self.start(self.src)
        self.select_all(2)
        self.begin("copy")
        self.finish("copy")
        self.assertEqual(self.clip_read(), uri_bytes(sources))
        self.cd(self.dst)
        self.begin()
        self.finish()
        self.assertEqual([(self.dst / p.name).read_bytes() for p in sources], [b"one", b"two"])
        self.assertEqual((self.root / "result").read_bytes(), b"2\x000\x000\x00false")
        self.no_staging()

    def _copy_with_successful_x11_portal(self, search):
        self._start_xvfb()
        start_private_filetransfer(self)
        # Xvfb has no Wayland bridge: a successful X11 owner must not preempt
        # wl-copy. The X11 control above proves that missing portal services
        # cannot accidentally turn this into an ordinary fallback test.
        relative = "nested/O'Brien-ü-文-%25.pdf" if search else "O'Brien-ü-文-%25.txt"
        source = self.write(self.src / relative, b"native Wayland bytes\r\n\0\xff")
        previous = self.write(self.root / "previous.txt", b"previous clipboard")
        self.clip(uri_bytes([previous]))
        self.start(self.src)
        if search:
            self.emit("search_do", "pdf", "--via=fd")
            self.state(lambda s: s[0].startswith("search://") and s[1].startswith("search://"),
                       "mixed-display search result hover")
        self.begin("copy")
        self.finish("copy")
        self.assertEqual(self.clip_read(), uri_bytes([source]))
        self.cd(self.dst)
        self.begin()
        self.finish()
        self.assertEqual((self.dst / source.name).read_bytes(), source.read_bytes())
        self.assertEqual((self.root / "result").read_bytes(), b"1\x000\x000\x00false")
        self.no_staging()

    def test_hover_copy_with_successful_x11_portal_reaches_wayland(self):
        self._copy_with_successful_x11_portal(search=False)

    @unittest.skipUnless(shutil.which("fd"), "fd required for real search-view coverage")
    def test_search_copy_with_successful_x11_portal_reaches_wayland(self):
        self._copy_with_successful_x11_portal(search=True)

    def test_image_text_and_cancel_preserve_native_yank(self):
        saved = self.write(self.src / "native.txt", b"native")
        self.start(self.src)
        self.yank()
        self.cd(self.dst)
        self.clip(b"private text\r\ntrailing  ", "text/plain;charset=utf-8")
        self.begin()
        self.yazi.wait(b"Enter file name", self.offset)
        self.yazi.send(b"\x03")
        self.finish()
        self.assertEqual((self.root / "result").read_bytes(), b"0\x001\x000\x00true")
        self.state(lambda s: s[3] == "1", "cancelled Wayland paste retains yank")
        self.assertFalse(any(self.dst.iterdir()))
        self.begin()
        self.yazi.wait(b"Enter file name", self.offset)
        self.yazi.send(b"note.txt\r")
        self.finish()
        self.assertEqual((self.dst / "note.txt").read_bytes(), b"private text\r\ntrailing  ")
        self.clip(PNG, "image/png")
        self.begin()
        self.finish()
        image = next(self.dst.glob("pasted_*.png"))
        self.assertEqual(image.read_bytes(), PNG)
        self.assertEqual(saved.read_bytes(), b"native")
        self.no_staging()

    def test_cli_doctor_reads_wayland_metadata_without_changing_clipboard(self):
        payload = b"private synthetic Wayland text"
        self.clip(payload, "text/plain;charset=utf-8")
        result = subprocess.run(
            self.sandbox([sys.executable, str(REPO / "ucp"), "doctor"]),
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        self.assertIn(b"wayland (readable metadata)", result.stdout)
        self.assertIn(b"text/plain", result.stdout)
        self.assertNotIn(payload, result.stdout)
        self.assertEqual(self.clip_read("text/plain;charset=utf-8"), payload)
