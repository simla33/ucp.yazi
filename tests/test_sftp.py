"""Real localhost SFTP selections, refusal safety, and native transfers."""
import re
import shutil
import subprocess
import unittest

from support.integration import IntegrationTest, PNG, eventually, tree, uri_bytes
from support.sftp import LocalSftp


class SftpTransfers(IntegrationTest):
    def setUp(self):
        super().setUp()
        version = subprocess.run([shutil.which("yazi"), "--version"], env=self.env,
                                 capture_output=True, text=True, timeout=5)
        match = re.search(r"Version:\s+(\d+)\.(\d+)\.(\d+)", version.stdout)
        if not match or tuple(map(int, match.groups())) < (26, 9, 1):
            self.skipTest("real SFTP coverage requires Yazi 26.9.1+ with vfs.toml")
        self.sftp = LocalSftp(self)

    def sandbox(self, command, mounts=()):
        # Keep filesystem/PID isolation. Only this test needs host loopback to
        # reach the private, key-only sshd; the base harness unshares networking.
        argv = super().sandbox(command, mounts)
        argv.remove("--unshare-net")
        return argv

    def remote(self):
        self.start(self.dst)
        try:
            self.cd(self.sftp.url)
            self.state(lambda s: s[0] == self.sftp.url and s[1].startswith(self.sftp.url + "/"),
                       "real remote directory did not acquire a hover")
        except AssertionError as exc:
            raise AssertionError("%s\nsshd:\n%s\nYazi:\n%s" % (
                exc, self.sftp.diagnostics(), self.yazi.text()[-6000:].decode(errors="replace"))) from exc
        self.sftp.assert_authenticated()

    def refuse_and_native_paste(self, count, expected):
        previous = self.write(self.root / "previous-clipboard-file", b"keep the old clipboard")
        self.files_clip([previous])
        original = self.clip_read()
        before = tree(self.sftp.files)
        self.begin("copy")
        self.finish("copy")
        self.assertEqual(self.clip_read(), original, "remote refusal replaced the external clipboard")
        self.state(lambda s: int(s[3]) == count and s[4] == "false", "real remote native yank retained")
        # Verify the native state, not notification text: Yazi may truncate or
        # repaint the toast before its full contents reach the PTY transcript.
        self.cd(self.dst)
        # Deliberately use Yazi's native paste, not ucp's external-clipboard
        # precedence: the preserved clipboard still contains a different file.
        self.emit("paste")
        try:
            eventually(lambda: all((self.dst / name).read_bytes() == data for name, data in expected.items()),
                       "native SFTP download did not reproduce source bytes", timeout=20)
        except AssertionError as exc:
            raise AssertionError("%s\nsshd:\n%s\nYazi:\n%s" % (
                exc, self.sftp.diagnostics(), self.yazi.text()[-6000:].decode(errors="replace"))) from exc
        self.assertFalse((self.dst / previous.name).exists())
        self.assertEqual(self.clip_read(), original)
        self.assertEqual(tree(self.sftp.files), before)
        self.no_staging()

    def test_remote_hover_refuses_external_export_and_native_paste_downloads(self):
        name = "O'Brien-ü-文-%25.txt"
        data = b"real SFTP bytes\0\xff\n"
        self.write(self.sftp.files / name, data)
        self.remote()
        self.refuse_and_native_paste(1, {name: data})

    def test_remote_selection_refuses_external_export_and_native_paste_downloads_tree(self):
        files = {"space name": b"first remote payload", "literal%25": b"second\0payload",
                 "directory/nested-ü": bytes(range(256))}
        for name, data in files.items():
            self.write(self.sftp.files / name, data)
        (self.sftp.files / "directory" / "empty").mkdir()
        self.remote()
        self.select_all(3)
        self.refuse_and_native_paste(3, files)
        self.assertTrue((self.dst / "directory" / "empty").is_dir())

    def native_upload(self, cut=False):
        files = {
            "O'Brien-ü-文-%25.txt": b"native local upload\0\xff\n",
            "space name": bytes(range(256)),
            "directory/nested-ü": b"nested native upload",
        }
        for name, data in files.items():
            self.write(self.src / name, data)
        (self.src / "directory" / "empty").mkdir()
        sentinel = self.write(self.sftp.files / "remote-existing", b"keep remote bytes")
        external = self.write(self.root / "external-source" / "clipboard-only", b"must not upload")
        source_before = tree(self.src)
        self.start(self.src)
        self.select_all(3)
        if cut:
            self.yank(cut=True)
        else:
            self.begin("copy")
            self.finish("copy")
            self.state(lambda s: int(s[3]) == 3 and s[4] == "false",
                       "ucp copy did not retain the local native yank")
            self.assertEqual(set(self.clip_read().splitlines()),
                             set(uri_bytes(sorted(self.src.iterdir())).splitlines()),
                             "ucp copy did not publish the real local file URIs")
        # A usable but different external file proves that a virtual destination
        # must use the retained native yank, not external-clipboard precedence.
        self.files_clip([external])
        clipboard_before = self.clip_read()
        self.cd(self.sftp.url)
        self.state(lambda s: s[1].startswith(self.sftp.url + "/"),
                   "real upload destination did not acquire a hover")
        self.sftp.assert_authenticated()
        self.begin()
        self.finish()
        try:
            eventually(lambda: all((self.sftp.files / name).read_bytes() == data
                                   for name, data in files.items())
                       and (self.sftp.files / "directory" / "empty").is_dir()
                       and (not cut or not any(self.src.iterdir())),
                       "native SFTP upload did not reproduce/move source bytes", timeout=20)
        except AssertionError as exc:
            raise AssertionError("%s\nsshd:\n%s\nYazi:\n%s" % (
                exc, self.sftp.diagnostics(), self.yazi.text()[-6000:].decode(errors="replace"))) from exc
        self.assertEqual(set(p.name for p in self.sftp.files.iterdir()),
                         {"remote-existing", "O'Brien-ü-文-%25.txt", "space name", "directory"})
        self.assertEqual(sentinel.read_bytes(), b"keep remote bytes")
        self.assertTrue((self.sftp.files / "directory" / "empty").is_dir())
        self.assertFalse((self.sftp.files / external.name).exists())
        self.assertEqual(external.read_bytes(), b"must not upload")
        self.assertEqual(self.clip_read(), clipboard_before)
        self.assertEqual(tree(self.src), {} if cut else source_before)
        self.no_staging()

    def test_local_ucp_copy_pastes_native_yank_into_sftp_not_external_replacement(self):
        self.native_upload()

    def test_local_native_cut_pastes_into_sftp_not_external_replacement(self):
        self.native_upload(cut=True)

    def refuse_external_upload(self, payload, target):
        self.write(self.sftp.files / "remote-existing", b"remote bytes must survive")
        before = tree(self.sftp.files)
        local_before = (tree(self.src), tree(self.dst))
        requests = self.root / "clipboard-requests.log"
        with requests.open("wb") as log:
            self.clip(payload, target, log=log)
        # clip() checks ownership by requesting the offered target once. Wait
        # until the real owner records completing that request before comparing.
        eventually(lambda: b"Waiting for selection request number 2" in requests.read_bytes(),
                   "clipboard owner did not record its readiness request")
        self.remote()
        self.state(lambda s: int(s[3]) == 0, "test requires an empty native yank")
        requests_before = requests.read_bytes()
        self.begin()
        self.finish()
        # Animated toast frames omit unchanged cells (including spaces).
        # Observe the warning's visible fragments without replacing ya.notify.
        self.yazi.wait(re.compile(rb"External\s*paste.*supports\s*local.*directories\s*only",
                                  re.DOTALL), self.offset)
        self.state(lambda s: s[0] == self.sftp.url and int(s[3]) == 0,
                   "external refusal changed the virtual destination or native yank")
        output = self.yazi.text(self.offset)
        self.assertNotIn(b"Enter file name", output)
        self.assertNotIn(b"Overwrite", output)
        self.assertFalse((self.root / "result").exists(),
                         "unsupported external destination returned a paste outcome")
        self.assertEqual(requests.read_bytes(), requests_before,
                         "virtual-destination refusal probed the real clipboard owner")
        self.assertEqual(tree(self.sftp.files), before)
        self.assertEqual((tree(self.src), tree(self.dst)), local_before)
        self.assertEqual(self.clip_read(target), payload)
        self.no_staging()

    def test_sftp_without_yank_refuses_file_clipboard_before_reading_it(self):
        external = self.write(self.root / "external-source" / "clipboard-only", b"must not upload")
        self.refuse_external_upload(uri_bytes([external]), "text/uri-list")
        self.assertEqual(external.read_bytes(), b"must not upload")

    def test_sftp_without_yank_refuses_image_clipboard_without_save_prompt(self):
        self.refuse_external_upload(PNG, "image/png")

    def test_sftp_without_yank_refuses_text_clipboard_without_filename_prompt(self):
        self.refuse_external_upload("external text\nUnicode: 文\n".encode(), "text/plain")

    def test_lua_fs_copy_materializes_actual_remote_hover_without_clipboard_export(self):
        name = "api-download-%25-ü"
        data = bytes(range(256)) * 4096
        self.write(self.sftp.files / name, data)
        plugin = self.config / "plugins" / "sftp-proof.yazi"
        plugin.mkdir()
        (plugin / "main.lua").write_text(r'''
local hovered = ya.sync(function() return cx.active.current.hovered.url end)
return { entry = function()
    local source = hovered()
    local size, err = fs.copy(source, Url(os.getenv("UCP_SFTP_DOWNLOAD")))
    assert(fs.write(Url(os.getenv("UCP_SFTP_RESULT")), tostring(size) .. "\0" .. tostring(err)))
end }
''')
        destination = self.dst / name
        result = self.root / "sftp-copy-result"
        self.env.update(UCP_SFTP_DOWNLOAD=str(destination), UCP_SFTP_RESULT=str(result))
        self.remote()
        self.emit("plugin", "sftp-proof")
        observed = eventually(lambda: result.read_bytes(), "real remote fs.copy API did not return", timeout=20)
        self.assertEqual(observed, (str(len(data)) + "\0nil").encode(), self.sftp.diagnostics())
        self.assertEqual(destination.read_bytes(), data)
        self.assertEqual((self.sftp.files / name).read_bytes(), data)
        self.no_staging()
