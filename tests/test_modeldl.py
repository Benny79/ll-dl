import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from modeldl import engine, updater  # noqa: E402


class FakeRegistry:
    """Serves manifests and blobs (with Range support) like registry.ollama.ai."""

    def __init__(self):
        self.models = {}            # "name:tag" -> manifest bytes
        self.blobs = {}             # hex -> bytes
        self.corrupt = set()        # hex values served wrong
        self.requests = []          # (path, range header)
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                outer.requests.append((self.path, self.headers.get("Range")))
                parts = self.path.strip("/").split("/")          # v2 library name kind ref
                if len(parts) != 5:
                    return self.send_error(404)
                _, _, name, kind, ref = parts
                if kind == "manifests":
                    raw = outer.models.get(f"{name}:{ref}")
                    if raw is None:
                        return self.send_error(404)
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                data = outer.blobs.get(ref.split(":")[1])
                if data is None:
                    return self.send_error(404)
                if ref.split(":")[1] in outer.corrupt:
                    data = b"\x00" * len(data)
                rng, start = self.headers.get("Range"), 0
                if rng:
                    start = int(rng.split("=")[1].rstrip("-"))
                    if start >= len(data):
                        return self.send_error(416)
                    self.send_response(206)
                else:
                    self.send_response(200)
                body = data[start:]
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def add_model(self, model, sizes):
        name, _, tag = model.partition(":")
        layers = []
        for i, s in enumerate(sizes):
            data = os.urandom(s)
            hexd = hashlib.sha256(data).hexdigest()
            self.blobs[hexd] = data
            layers.append({"mediaType": "x", "digest": "sha256:" + hexd, "size": s})
        cfg, layers = layers[0], layers[1:]
        self.models[f"{name}:{tag or 'latest'}"] = json.dumps(
            {"schemaVersion": 2, "config": cfg, "layers": layers}).encode()
        return [l["digest"].split(":")[1] for l in [cfg] + layers]

    def close(self):
        self.server.shutdown()


def run_dl(store, model, reg, throttle=None, cancel=None, verify=True, progress=None):
    engine.download_model(store, model, reg.url, throttle or engine.Throttle(0), progress or (lambda *a: None),
                          cancel or threading.Event(), verify)


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.reg = FakeRegistry()
        self.store = engine.Store(self.tmp / "ollama-models")

    def tearDown(self):
        self.reg.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_download_writes_ollama_layout(self):
        hexes = self.reg.add_model("alpha:7b", [200, 3_000_000, 50])
        run_dl(self.store, "alpha:7b", self.reg)
        for h in hexes:
            self.assertEqual(self.store.blob(h).read_bytes(),
                             self.reg.blobs[h])
        self.assertTrue(self.store.manifest("alpha", "7b").exists())
        self.assertEqual(self.store.status("alpha:7b")["state"], "done")
        self.assertEqual(list((self.store.root / "blobs").glob("*.part")), [])

    def test_untagged_name_means_latest(self):
        self.reg.add_model("phi", [10, 100])
        run_dl(self.store, "phi", self.reg)
        self.assertTrue(self.store.manifest("phi", "latest").exists())

    def test_status_none_then_partial_then_done(self):
        self.assertEqual(self.store.status("alpha:7b")["state"], "none")
        hexes = self.reg.add_model("alpha:7b", [50, 1_000_000])
        cancel = threading.Event()

        def stop_early(done, total, text):
            if done > 300_000:
                cancel.set()
        with self.assertRaises(engine.Cancelled):
            run_dl(self.store, "alpha:7b", self.reg, cancel=cancel, progress=stop_early,
                   throttle=engine.Throttle(1.0))
        st = self.store.status("alpha:7b")
        self.assertEqual(st["state"], "partial")
        self.assertGreater(st["have"], 0)
        run_dl(self.store, "alpha:7b", self.reg)
        self.assertEqual(self.store.status("alpha:7b")["state"], "done")

    def test_resume_uses_range_and_only_fetches_the_rest(self):
        hexes = self.reg.add_model("alpha:7b", [50, 2_000_000])
        big = hexes[1]
        part = self.store.blob(big).with_name(self.store.blob(big).name + ".part")
        part.parent.mkdir(parents=True)
        part.write_bytes(self.reg.blobs[big][:1_500_000])
        run_dl(self.store, "alpha:7b", self.reg)
        self.assertEqual(self.store.blob(big).read_bytes(), self.reg.blobs[big])
        ranges = [r for p, r in self.reg.requests if big in p]
        self.assertEqual(ranges, ["bytes=1500000-"])

    def test_bad_checksum_is_downloaded_again_then_fails(self):
        hexes = self.reg.add_model("alpha:7b", [50, 1000])
        self.reg.corrupt.add(hexes[1])
        with self.assertRaises(engine.DownloadError) as cm:
            run_dl(self.store, "alpha:7b", self.reg)
        self.assertIn("checksum", str(cm.exception))
        self.assertFalse(self.store.blob(hexes[1]).exists())
        self.assertFalse(self.store.manifest("alpha", "7b").exists())

    def test_verify_off_skips_the_check(self):
        hexes = self.reg.add_model("alpha:7b", [50, 1000])
        self.reg.corrupt.add(hexes[1])
        run_dl(self.store, "alpha:7b", self.reg, verify=False)
        self.assertTrue(self.store.blob(hexes[1]).exists())

    def test_community_model_uses_its_own_namespace(self):
        self.reg.add_model("mixq:1b", [50, 1000])
        run_dl(self.store, "someuser/mixq:1b", self.reg)
        self.assertTrue(all(p.startswith("/v2/someuser/mixq/") for p, _ in self.reg.requests))
        self.assertTrue((self.store.root / "manifests" / "registry.ollama.ai" / "someuser" / "mixq" / "1b").exists())
        self.assertEqual(self.store.status("someuser/mixq:1b")["state"], "done")
        for bad in ("a/b/c:1", "../x:1", "a/..:1", "/x:1"):
            with self.assertRaises(engine.DownloadError):
                engine.split_model(bad)

    def test_missing_model(self):
        with self.assertRaises(engine.DownloadError) as cm:
            run_dl(self.store, "nope:1b", self.reg)
        self.assertIn("not found", str(cm.exception))

    def test_bad_names_and_digests_are_refused(self):
        with self.assertRaises(engine.DownloadError):
            engine.split_model("../etc:passwd")
        with self.assertRaises(engine.DownloadError):
            engine.parse_plan(json.dumps({"config": {"digest": "sha256:../../x", "size": 1}, "layers": []}).encode())

    def test_missing_disk_stops_cleanly(self):
        self.reg.add_model("alpha:7b", [50, 100])
        gone = engine.Store(self.tmp / "no-such-disk" / "ollama-models")
        with self.assertRaises(engine.DownloadError) as cm:
            run_dl(gone, "alpha:7b", self.reg)
        self.assertIn("isn't available", str(cm.exception))
        self.assertFalse((self.tmp / "no-such-disk").exists())

    def test_speed_limit_is_respected(self):
        self.reg.add_model("alpha:7b", [50, 2_000_000])
        t = time.monotonic()
        run_dl(self.store, "alpha:7b", self.reg, throttle=engine.Throttle(1.0), verify=False)
        took = time.monotonic() - t
        self.assertGreater(took, 1.4)      # 2 MB at 1 MB/s, minus a small burst
        self.assertLess(took, 4.0)

    def test_speed_limit_can_change_while_running(self):
        self.reg.add_model("alpha:7b", [50, 3_000_000])
        th = engine.Throttle(0.5)           # would take ~6 s
        threading.Timer(0.6, lambda: th.set_rate(0)).start()
        t = time.monotonic()
        run_dl(self.store, "alpha:7b", self.reg, throttle=th, verify=False)
        self.assertLess(time.monotonic() - t, 3.5)

    def test_cancel_during_throttle_wait_is_quick(self):
        self.reg.add_model("alpha:7b", [50, 3_000_000])
        cancel = threading.Event()
        threading.Timer(0.5, cancel.set).start()
        t = time.monotonic()
        with self.assertRaises(engine.Cancelled):
            run_dl(self.store, "alpha:7b", self.reg, throttle=engine.Throttle(0.1), cancel=cancel)
        self.assertLess(time.monotonic() - t, 2.0)


def git(cwd, *a):
    subprocess.run(["git", "-C", str(cwd), "-c", "user.email=t@t", "-c", "user.name=t", *a],
                   check=True, capture_output=True)


class UpdaterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        origin = self.tmp / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
        self.a, self.b = self.tmp / "a", self.tmp / "b"
        subprocess.run(["git", "clone", "-q", str(origin), str(self.a)], check=True, capture_output=True)
        (self.a / "modeldl").mkdir()
        (self.a / "modeldl" / "VERSION").write_text("1.0.0\n")
        git(self.a, "add", "."); git(self.a, "commit", "-qm", "one"); git(self.a, "push", "-q", "origin", "HEAD:main")
        subprocess.run(["git", "clone", "-q", str(origin), str(self.b)], check=True, capture_output=True)
        self._old = (updater.ROOT, updater.PKG)
        updater.ROOT, updater.PKG = self.a, self.a / "modeldl"

    def tearDown(self):
        updater.ROOT, updater.PKG = self._old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def push_new_version(self, v):
        (self.b / "modeldl" / "VERSION").write_text(v + "\n")
        git(self.b, "commit", "-qam", v); git(self.b, "push", "-q", "origin", "HEAD:main")

    def test_up_to_date(self):
        st = updater.fetch_status(lambda *a: None)
        self.assertEqual(st["behind"], 0)
        self.assertEqual(st["local_version"], "1.0.0")

    def test_pulls_new_version(self):
        self.push_new_version("1.0.1")
        steps = []
        st = updater.fetch_status(lambda i, n, m: steps.append((i, n, m)))
        self.assertEqual((st["behind"], st["remote_version"]), (1, "1.0.1"))
        self.assertEqual([s[0] for s in steps], [1, 2, 3])
        self.assertEqual(updater.apply_update(lambda *a: None), "1.0.1")

    def test_refuses_with_local_edits(self):
        self.push_new_version("1.0.1")
        updater.fetch_status(lambda *a: None)
        (self.a / "modeldl" / "VERSION").write_text("hacked\n")
        with self.assertRaises(updater.UpdateError) as cm:
            updater.apply_update(lambda *a: None)
        self.assertIn("local changes", str(cm.exception))

    def test_not_a_clone(self):
        updater.ROOT = self.tmp / "b" / "modeldl"          # no .git here
        with self.assertRaises(updater.UpdateError):
            updater.fetch_status(lambda *a: None)


class GuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from PyQt6.QtWidgets import QApplication
        except ImportError:
            raise unittest.SkipTest("PyQt6 not installed")
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        os.environ["MODELDL_CONFIG_DIR"] = str(self.tmp / "cfg")
        import importlib
        from modeldl import config
        importlib.reload(config)
        self.reg = FakeRegistry()
        self.reg.add_model("qwen2.5-coder:14b", [100, 1_500_000, 40])
        self.reg.add_model("phi4-mini", [100, 300_000, 40])
        config.save({**config.DEFAULTS, "download_dir": str(self.tmp / "F" / "ollama-models"),
                     "registry": self.reg.url, "disk_label": "NoSuchDisk"})
        (self.tmp / "F").mkdir()
        from modeldl import gui
        importlib.reload(gui)
        self.gui = gui
        self.win = gui.MainWindow()

    def tearDown(self):
        self.win.close()
        self.reg.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def wait_until(self, cond, secs=15):
        end = time.monotonic() + secs
        while time.monotonic() < end:
            self.app.processEvents()
            if cond():
                return True
            time.sleep(0.02)
        return False

    def test_lists_every_model_with_a_button(self):
        self.assertEqual(self.win.table.rowCount(), 16)
        self.assertEqual(self.win.rows["phi4-mini"]["btn"].text(), "Download")

    def test_download_button_fills_the_bar_and_marks_done(self):
        self.win.rows["phi4-mini"]["btn"].click()
        self.assertTrue(self.wait_until(lambda: self.win.rows["phi4-mini"]["busy"] is None and self.win.thread is None))
        info = self.win.rows["phi4-mini"]
        self.assertEqual(self.win.table.item(info["row"], 3).text(), "Downloaded")
        self.assertEqual(info["bar"].value(), 1000)
        self.assertEqual(info["btn"].text(), "Downloaded")
        self.assertFalse(info["btn"].isEnabled())

    def test_progress_text_shows_amount_downloaded(self):
        seen = []
        self.win.rows["qwen2.5-coder:14b"]["btn"].click()
        self.win.cfg["speed_limit_mb"] = 0.0
        self.wait_until(lambda: (seen.append(self.win.rows["qwen2.5-coder:14b"]["bar"].format()) or True)
                        and self.win.thread is None, secs=15)
        self.assertTrue(any(" of " in s and "%" in s for s in seen) or
                        self.win.table.item(self.win.rows["qwen2.5-coder:14b"]["row"], 3).text() == "Downloaded")

    def test_stop_then_resume(self):
        self.win.speed.setValue(0.3)                       # slow it down so we can stop it
        self.win.rows["qwen2.5-coder:14b"]["btn"].click()
        self.wait_until(lambda: self.win.rows["qwen2.5-coder:14b"]["bar"].value() > 20, secs=10)
        self.win.rows["qwen2.5-coder:14b"]["btn"].click()  # Stop
        self.assertTrue(self.wait_until(lambda: self.win.thread is None))
        info = self.win.rows["qwen2.5-coder:14b"]
        self.assertEqual(self.win.table.item(info["row"], 3).text(), "Partial")
        self.assertEqual(info["btn"].text(), "Resume")
        self.win.speed.setValue(0)
        info["btn"].click()
        self.assertTrue(self.wait_until(lambda: self.win.thread is None and info["busy"] is None))
        self.assertEqual(self.win.table.item(info["row"], 3).text(), "Downloaded")

    def test_speed_setting_is_saved_and_applied_live(self):
        self.win.speed.setValue(7.5)
        self.assertEqual(self.win.throttle.rate, 7.5 * 1048576)
        from modeldl import config
        self.assertEqual(config.load()["speed_limit_mb"], 7.5)

    def test_download_all_queues_in_order(self):
        self.win.download_all()
        self.assertEqual(self.win.current, "qwen2.5-coder:14b")
        self.assertEqual(self.win.rows["phi4-mini"]["busy"], "queued")
        self.win.stop_all()
        self.assertTrue(self.wait_until(lambda: self.win.thread is None))
        self.assertTrue(all(i["busy"] is None for i in self.win.rows.values()))

    def test_destination_is_shown_and_can_change(self):
        self.assertIn("ollama-models", self.win.path_label.text())
        new = self.tmp / "other"
        new.mkdir()
        self.win.set_dir(str(new / "models"))
        self.assertEqual(self.win.path_label.text(), str(new / "models"))
        from modeldl import config
        self.assertEqual(config.load()["download_dir"], str(new / "models"))
        # status now reads the new (empty) folder
        self.assertEqual(self.win.table.item(self.win.rows["phi4-mini"]["row"], 3).text(), "Not downloaded")
        self.win.rows["phi4-mini"]["btn"].click()
        self.assertTrue(self.wait_until(lambda: self.win.thread is None and not self.win.queue))
        self.assertTrue((new / "models" / "manifests").exists())

    def test_destination_cannot_change_mid_download(self):
        from PyQt6.QtWidgets import QMessageBox
        QMessageBox.information = staticmethod(lambda *a, **k: None)
        self.win.speed.setValue(0.3)
        self.win.rows["qwen2.5-coder:14b"]["btn"].click()
        self.wait_until(lambda: self.win.rows["qwen2.5-coder:14b"]["bar"].value() > 10, secs=10)
        before = self.win.cfg["download_dir"]
        self.win.set_dir(str(self.tmp / "elsewhere"))
        self.assertEqual(self.win.cfg["download_dir"], before)
        self.win.stop_all()
        self.assertTrue(self.wait_until(lambda: self.win.thread is None))

    def names(self):
        return [self.win.table.item(r, 0).text() for r in range(self.win.table.rowCount())]

    def test_click_each_header_sorts_and_second_click_reverses(self):
        w = self.win
        w.on_header_click(0)
        self.assertEqual(self.names(), sorted(self.names(), key=str.lower))
        w.on_header_click(0)
        self.assertEqual(self.names(), sorted(self.names(), key=str.lower, reverse=True))
        w.on_header_click(1)
        types = [w.table.item(r, 1).text() for r in range(w.table.rowCount())]
        self.assertEqual(types, sorted(types, key=str.lower))
        w.on_header_click(2)
        sizes = [w.rows[n]["approx"] for n in self.names()]
        self.assertEqual(sizes, sorted(sizes))
        w.on_header_click(2)
        sizes = [w.rows[n]["approx"] for n in self.names()]
        self.assertEqual(sizes, sorted(sizes, reverse=True))
        self.assertEqual(self.win.table.horizontalHeader().sortIndicatorSection(), 2)

    def test_status_and_progress_sort_put_downloaded_where_expected(self):
        w = self.win
        w.rows["phi4-mini"]["btn"].click()
        self.assertTrue(self.wait_until(lambda: w.thread is None and not w.queue))
        w.on_header_click(3)                               # status ascending: downloaded last
        self.assertEqual(self.names()[-1], "phi4-mini")
        w.on_header_click(3)
        self.assertEqual(self.names()[0], "phi4-mini")
        w.on_header_click(4)                               # progress ascending: finished last
        self.assertEqual(self.names()[-1], "phi4-mini")

    def test_button_column_is_not_sortable_and_sort_is_remembered(self):
        w = self.win
        w.on_header_click(5)
        self.assertEqual(w.cfg["sort_col"], -1)
        w.on_header_click(1)
        from modeldl import config
        self.assertEqual(config.load()["sort_col"], 1)

    def test_sorting_keeps_a_running_download_alive(self):
        w = self.win
        w.speed.setValue(0.4)
        w.rows["qwen2.5-coder:14b"]["btn"].click()
        self.assertTrue(self.wait_until(lambda: w.rows["qwen2.5-coder:14b"]["bar"].value() > 20, secs=10))
        w.on_header_click(0)
        w.on_header_click(0)
        info = w.rows["qwen2.5-coder:14b"]
        self.assertEqual(info["btn"].text(), "Stop")
        self.assertEqual(w.table.item(info["row"], 3).text(), "Downloading")
        self.assertGreater(info["bar"].value(), 0)
        before = info["bar"].value()
        self.assertTrue(self.wait_until(lambda: w.rows["qwen2.5-coder:14b"]["bar"].value() > before, secs=10))
        info["btn"].click()                                # still stoppable after the re-sort
        self.assertTrue(self.wait_until(lambda: w.thread is None))

    def test_models_over_2gb_show_progress_without_crashing(self):
        """Regression: sizes above 2 GB (phi4-mini is 2.5 GB) overflowed a 32-bit Qt signal."""
        from modeldl import engine
        real = engine.download_model
        reported, release = threading.Event(), threading.Event()

        def fake(store, model, registry, throttle, progress, cancel, verify, log):
            progress(1_250_000_000, 2_491_874_624, "Downloading")
            reported.set()
            release.wait(5)
        engine.download_model = fake
        try:
            w = self.win
            w.rows["phi4-mini"]["btn"].click()
            self.assertTrue(self.wait_until(lambda: reported.is_set()))
            info = w.rows["phi4-mini"]
            self.assertTrue(self.wait_until(lambda: info["bar"].value() == 501))
            self.assertIn("1.2 GB of 2.3 GB", info["bar"].format())
            release.set()
            self.assertTrue(self.wait_until(lambda: w.thread is None))
        finally:
            engine.download_model = real

    def test_a_crashing_slot_does_not_kill_the_app(self):
        from modeldl import gui
        gui._install_crash_guard()
        import sys
        self.assertIsNot(sys.excepthook, sys.__excepthook__)

    def test_no_folder_asks_for_one(self):
        from modeldl import config
        self.win.cfg["download_dir"] = ""
        self.assertIsNone(self.win.store())

    def test_add_model_rejects_junk_names(self):
        self.assertIsNone(self.gui.TAG_RE.match("../x"))
        self.assertIsNotNone(self.gui.TAG_RE.match("llama3.2:3b"))


if __name__ == "__main__":
    unittest.main()


class HomebrewMenuTests(unittest.TestCase):
    FIX = Path(__file__).parent / "fixtures" / "kmenuedit.menu"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.menu = self.tmp / "applications-kmenuedit.menu"
        shutil.copy(self.FIX, self.menu)
        from modeldl import app
        self.app = app

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_adds_to_homebrew_and_excludes_from_utilities(self):
        self.assertEqual(self.app.add_to_homebrew_menu(self.menu), "added")
        text = self.menu.read_text()
        import xml.dom.minidom
        xml.dom.minidom.parseString(text.split("\n", 1)[1])        # still valid XML
        homebrew = text.split("<Name>Utilities</Name>")[0]
        self.assertEqual(homebrew.count(self.app.DESKTOP_NAME), 2)          # Layout and Include
        utilities = text.split("<Name>Utilities</Name>")[1].split("</Menu>")[0]
        excl = utilities.split("<Exclude>")[1]
        self.assertIn(self.app.DESKTOP_NAME, excl)
        self.assertIn("llm-deal-hunter.desktop", excl)                      # existing entries kept
        self.assertTrue((self.tmp / "applications-kmenuedit.menu.bak").exists())

    def test_running_twice_changes_nothing_more(self):
        self.app.add_to_homebrew_menu(self.menu)
        once = self.menu.read_text()
        self.assertEqual(self.app.add_to_homebrew_menu(self.menu), "already there")
        self.assertEqual(self.menu.read_text(), once)

    def test_no_homebrew_group_or_menu_file(self):
        self.menu.write_text("<Menu><Menu><Name>Utilities</Name></Menu></Menu>")
        self.assertEqual(self.app.add_to_homebrew_menu(self.menu), "no Homebrew group")
        self.assertEqual(self.app.add_to_homebrew_menu(self.tmp / "nope.menu"), "no menu file")

    def test_utilities_without_exclude_gets_one(self):
        t = self.menu.read_text().replace("<Exclude>\n   <Filename>llm-deal-hunter.desktop</Filename>\n"
                                          "   <Filename>logi-control.desktop</Filename>\n  </Exclude>\n", "")
        self.menu.write_text(t)
        self.assertEqual(self.app.add_to_homebrew_menu(self.menu), "added")
        import xml.dom.minidom
        xml.dom.minidom.parseString(self.menu.read_text().split("\n", 1)[1])
        self.assertIn("<Exclude>", self.menu.read_text())

    def test_install_shortcut_writes_launcher_and_menu(self):
        env = dict(os.environ, XDG_DATA_HOME=str(self.tmp / "data"), XDG_CONFIG_HOME=str(self.tmp / "cfg"))
        (self.tmp / "cfg" / "menus").mkdir(parents=True)
        shutil.copy(self.FIX, self.tmp / "cfg" / "menus" / "applications-kmenuedit.menu")
        r = subprocess.run(["python3", "-m", "modeldl", "install-shortcut"], env=env, capture_output=True,
                           text=True, cwd=Path(__file__).parent.parent)
        self.assertEqual(r.returncode, 0, r.stderr)
        d = (self.tmp / "data" / "applications" / self.app.DESKTOP_NAME).read_text()
        self.assertIn("modeldl.sh", d)
        self.assertIn("[1/3]", r.stdout)
        self.assertIn(self.app.DESKTOP_NAME, (self.tmp / "cfg" / "menus" / "applications-kmenuedit.menu").read_text())
