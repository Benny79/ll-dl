"""Windowed front end. Plain Qt widgets with no stylesheet, so it takes on the desktop's own
theme (KDE Plasma colors, icons and fonts, light or dark) automatically."""
import collections
import json
import os
import re
import sys
import threading
import time
from pathlib import Path

from PyQt6.QtCore import QThread, QTimer, Qt, QUrl, pyqtSignal
from PyQt6.QtGui import QDesktopServices, QIcon
from PyQt6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QDoubleSpinBox, QFileDialog, QFormLayout, QHBoxLayout,
    QHeaderView, QInputDialog, QLabel, QLineEdit, QMainWindow, QMenu, QMessageBox, QPlainTextEdit,
    QProgressBar, QProgressDialog, QPushButton, QTableWidget, QTableWidgetItem, QTabWidget, QToolBar,
    QVBoxLayout, QWidget,
)

from . import PKG, ROOT, config, engine, get_version, updater

COLS = ["Model", "Type", "Size", "Status", "Progress", ""]
TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(/[A-Za-z0-9][A-Za-z0-9._-]*)?(:[A-Za-z0-9._-]+)?$")


def icon(name: str) -> QIcon:
    return QIcon.fromTheme(name)


def fmt_size(b) -> str:
    if b is None:
        return "?"
    if b >= 0.1 * 1024 ** 3:
        return f"{b / 1024 ** 3:.1f} GB"
    return f"{b / 1024 ** 2:.0f} MB"


def fmt_eta(secs: float) -> str:
    if secs < 0 or secs > 99 * 3600:
        return ""
    if secs < 90:
        return f"{secs:.0f} s left"
    if secs < 5400:
        return f"{secs / 60:.0f} min left"
    return f"{secs / 3600:.1f} h left"


class TaskThread(QThread):
    """Runs one function in the background; fn(step) reports stages as step(i, n, message)."""
    step = pyqtSignal(int, int, str)
    done = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self.fn = fn

    def run(self):
        try:
            self.done.emit(self.fn(lambda i, n, m: self.step.emit(i, n, m)))
        except Exception as e:        # shown to the person, never swallowed
            self.failed.emit(str(e))


class DownloadThread(QThread):
    progress = pyqtSignal(str, object, object, str, float)   # model, done, total (object: sizes pass 2 GB), text, bytes/s
    log = pyqtSignal(str)
    finished_model = pyqtSignal(str, bool, str)           # model, ok, message

    def __init__(self, model, store, registry, throttle, verify, parent=None):
        super().__init__(parent)
        self.model, self.store, self.registry = model, store, registry
        self.throttle, self.verify = throttle, verify
        self.cancel = threading.Event()

    def run(self):
        samples = collections.deque()

        def cb(done, total, text):
            now = time.monotonic()
            samples.append((now, done))
            while len(samples) > 2 and now - samples[0][0] > 4:
                samples.popleft()
            t0, d0 = samples[0]
            speed = (done - d0) / (now - t0) if now > t0 else 0.0
            self.progress.emit(self.model, done, total, text, speed)

        try:
            engine.download_model(self.store, self.model, self.registry, self.throttle, cb,
                                  self.cancel, self.verify, lambda m: self.log.emit(m))
            self.finished_model.emit(self.model, True, "")
        except engine.Cancelled:
            self.finished_model.emit(self.model, False, "Stopped")
        except Exception as e:
            self.finished_model.emit(self.model, False, str(e))


class SizeThread(QThread):
    """Fetches each model's exact file list (a few KB) so the real sizes show before you download."""
    got = pyqtSignal(str)

    def __init__(self, models, store, registry, parent=None):
        super().__init__(parent)
        self.models, self.store, self.registry = models, store, registry
        self.stop = False

    def run(self):
        for m in self.models:
            if self.stop:
                return
            try:
                name, tag = engine.split_model(m)
                if self.store.load_plan(name, tag) is None:
                    self.store.save_plan(name, tag, engine.fetch_manifest(self.registry, name, tag, timeout=10))
                    self.got.emit(m)
            except Exception:
                continue


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.cfg = config.load()
        self.throttle = engine.Throttle(self.cfg["speed_limit_mb"])
        self.rows = {}
        self.queue = []
        self.thread = None
        self.current = None
        self.size_thread = None
        self.task = None
        self.setWindowTitle(f"LLM Model Downloader {get_version()}")
        self.resize(1000, 560)
        self._auto_pick_folder()
        self._build_ui()
        self.fill_table()
        self.update_footer()
        QTimer.singleShot(400, self.start_size_fetch)

    # ------------------------------------------------------------------ setup
    def _auto_pick_folder(self):
        if self.cfg["download_dir"]:
            return
        found = engine.find_disk_label(self.cfg["disk_label"])
        if found and found[0]:
            self.cfg["download_dir"] = str(Path(found[0]) / "ollama-models")
            config.save(self.cfg)

    def _build_ui(self):
        bar = QToolBar()
        bar.setMovable(False)
        self.addToolBar(bar)
        self.act_dl_all = bar.addAction(icon("download"), "Download all", self.download_all)
        self.act_stop = bar.addAction(icon("process-stop"), "Stop all", self.stop_all)
        bar.addSeparator()
        bar.addAction(icon("list-add"), "Add model", self.add_model)
        bar.addAction(icon("folder-open"), "Open folder", self.open_folder)
        bar.addSeparator()
        bar.addAction(icon("view-refresh"), "Check updates", self.check_updates)

        self.tabs = QTabWidget()
        self.setCentralWidget(self.tabs)

        self.table = QTableWidget(0, len(COLS))
        self.table.setHorizontalHeaderLabels(COLS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self.table_menu)
        h = self.table.horizontalHeader()
        h.setSectionsClickable(True)
        h.sectionClicked.connect(self.on_header_click)
        h.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        h.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        h.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        h.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        h.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        h.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        models_tab = QWidget()
        lay = QVBoxLayout(models_tab)
        lay.setContentsMargins(0, 4, 0, 0)
        top = QHBoxLayout()
        top.addWidget(QLabel("Saving to:"))
        self.path_label = QLabel()
        self.path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        top.addWidget(self.path_label, 1)
        change = QPushButton("Change folder…")
        change.setIcon(icon("folder-open"))
        change.clicked.connect(self.browse_dir)
        top.addWidget(change)
        lay.addLayout(top)
        lay.addWidget(self.table)
        self.tabs.addTab(models_tab, "Models")

        self.tabs.addTab(self._build_settings(), "Settings")

        self.log_box = QPlainTextEdit()
        self.log_box.setReadOnly(True)
        self.tabs.addTab(self.log_box, "Log")

        self.footer = QLabel()
        self.statusBar().addPermanentWidget(self.footer)

    def _build_settings(self) -> QWidget:
        w = QWidget()
        form = QFormLayout(w)

        row = QHBoxLayout()
        self.dir_edit = QLineEdit(self.cfg["download_dir"])
        self.dir_edit.setPlaceholderText("Choose where the models are saved")
        self.dir_edit.editingFinished.connect(self.on_dir_edited)
        browse = QPushButton("Browse…")
        browse.clicked.connect(self.browse_dir)
        find = QPushButton("Find disk labeled…")
        find.clicked.connect(self.find_disk)
        row.addWidget(self.dir_edit, 1)
        row.addWidget(browse)
        row.addWidget(find)
        rw = QWidget()
        rw.setLayout(row)
        form.addRow("Download folder", rw)
        self.free_label = QLabel()
        form.addRow("", self.free_label)

        self.speed = QDoubleSpinBox()
        self.speed.setRange(0, 10000)
        self.speed.setDecimals(1)
        self.speed.setSingleStep(1)
        self.speed.setSuffix(" MB/s")
        self.speed.setSpecialValueText("No limit")
        self.speed.setValue(self.cfg["speed_limit_mb"])
        self.speed.valueChanged.connect(self.on_speed)
        form.addRow("Download speed limit", self.speed)
        form.addRow("", QLabel("Takes effect right away, even for a download that is already running.\n"
                               "Set it to 0 for no limit."))

        self.verify = QCheckBox("Check every file's checksum when it finishes (recommended)")
        self.verify.setChecked(self.cfg["verify"])
        self.verify.toggled.connect(self.on_verify)
        form.addRow("", self.verify)
        form.addRow("", QLabel("Files are saved in Ollama's own layout (blobs and manifests folders), so the\n"
                               "whole folder can be copied to the LLM box."))
        return w

    # ------------------------------------------------------------------ models and rows
    def all_models(self):
        try:
            base = json.loads((PKG / "models.json").read_text())
        except (OSError, ValueError):
            base = []
        mine = [{"tag": t, "type": "Custom", "size_gb": None, "note": "Added by you", "custom": True}
                for t in self.cfg.get("user_models", [])]
        return base + mine

    def store(self):
        d = self.cfg["download_dir"].strip()
        return engine.Store(d) if d else None

    def sort_key(self, m):
        """Sort key for a model under the current column, or None when it has no value (those go last)."""
        col, tag = self.cfg["sort_col"], m["tag"]
        info = self.rows.get(tag, {})
        st = {"state": "none", "have": 0, "total": None}
        store = self.store()
        if store:
            try:
                st = store.status(tag)
            except Exception:
                pass
        if col == 0:
            return tag.lower()
        if col == 1:
            return (m["type"].lower(), tag.lower())
        if col == 2:
            if st["total"]:
                return st["total"]
            return m["size_gb"] * 1024 ** 3 if m.get("size_gb") else None
        if col == 3:
            busy = info.get("busy")
            rank = 0 if busy == "running" else 1 if busy == "queued" else 4 if st["state"] == "done" \
                else 2 if st["state"] == "partial" else 3
            return (rank, tag.lower())
        if col == 4:
            if info.get("busy") == "running" and info.get("last"):
                done, total = info["last"][0], info["last"][1]
                return done / max(total, 1)
            if st["state"] == "done":
                return 1.0
            return st["have"] / st["total"] if st["total"] else 0.0
        return None

    def sorted_models(self):
        models = self.all_models()
        col = self.cfg["sort_col"]
        if col < 0 or col >= 5:
            return models
        keyed = [(self.sort_key(m), m) for m in models]
        have = sorted((k for k in keyed if k[0] is not None), key=lambda k: k[0],
                      reverse=not self.cfg["sort_asc"])
        return [m for _, m in have] + [m for k, m in keyed if k is None]

    def update_sort_indicator(self):
        h = self.table.horizontalHeader()
        col = self.cfg["sort_col"]
        if 0 <= col < 5:
            h.setSortIndicatorShown(True)
            h.setSortIndicator(col, Qt.SortOrder.AscendingOrder if self.cfg["sort_asc"]
                               else Qt.SortOrder.DescendingOrder)
        else:
            h.setSortIndicatorShown(False)

    def on_header_click(self, col):
        if col >= 5:                      # the button column
            return
        if self.cfg["sort_col"] == col:
            self.cfg["sort_asc"] = not self.cfg["sort_asc"]
        else:
            self.cfg["sort_col"], self.cfg["sort_asc"] = col, True
        config.save(self.cfg)
        self.fill_table()

    def fill_table(self):
        """(Re)builds the rows in the current sort order, keeping the state of anything queued or running."""
        old = self.rows
        models = self.sorted_models()
        self.table.setRowCount(0)
        self.rows = {}
        for m in models:
            r = self.table.rowCount()
            self.table.insertRow(r)
            self.table.setRowHeight(r, 38)
            name = QTableWidgetItem(m["tag"])
            name.setToolTip(m.get("note", ""))
            name.setData(Qt.ItemDataRole.UserRole, bool(m.get("custom")))
            self.table.setItem(r, 0, name)
            self.table.setItem(r, 1, QTableWidgetItem(m["type"]))
            self.table.setItem(r, 2, QTableWidgetItem(""))
            self.table.setItem(r, 3, QTableWidgetItem(""))
            bar = QProgressBar()
            bar.setRange(0, 1000)
            bar.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.table.setCellWidget(r, 4, bar)
            btn = QPushButton("Download")
            btn.clicked.connect(lambda _=False, t=m["tag"]: self.on_button(t))
            self.table.setCellWidget(r, 5, btn)
            prev = old.get(m["tag"], {})
            self.rows[m["tag"]] = {"row": r, "bar": bar, "btn": btn, "approx": m.get("size_gb"),
                                   "busy": prev.get("busy"), "error": prev.get("error"), "last": prev.get("last")}
            self.refresh_row(m["tag"])
        self.update_sort_indicator()

    def refresh_row(self, tag):
        info = self.rows.get(tag)
        if not info:
            return
        r, bar, btn = info["row"], info["bar"], info["btn"]
        st = {"state": "none", "have": 0, "total": None}
        store = self.store()
        if store:
            try:
                st = store.status(tag)
            except Exception:
                pass
        total = st["total"]
        if total:
            self.table.item(r, 2).setText(fmt_size(total))
        elif info["approx"]:
            self.table.item(r, 2).setText(f"~{info['approx']:g} GB")
        else:
            self.table.item(r, 2).setText("?")
        busy = info["busy"]
        if busy == "queued":
            status, text, label = "Queued", "Waiting for its turn", "Cancel"
        elif busy == "running":
            btn.setText("Stop")
            btn.setIcon(icon("process-stop"))
            btn.setEnabled(True)
            if info.get("last"):
                self.render_progress(tag, *info["last"])
            else:
                self.table.item(r, 3).setText("Starting")
                bar.setFormat("Reading the file list…")
            return
        elif st["state"] == "done":
            status, text, label = "Downloaded", "Complete", "Downloaded"
            bar.setValue(1000)
        elif st["state"] == "partial":
            status, text, label = "Partial", f"{fmt_size(st['have'])} of {fmt_size(total)}", "Resume"
            bar.setValue(max(0, min(1000, int(st["have"] * 1000 // max(total, 1)))))
        else:
            status, text, label = "Not downloaded", "", "Download"
            bar.setValue(0)
        if info.get("error"):
            status = "Failed"
            text = info["error"]
        self.table.item(r, 3).setText(status)
        bar.setFormat(text)
        btn.setText(label)
        btn.setEnabled(st["state"] != "done" or busy == "queued")
        btn.setIcon(icon("download") if label in ("Download", "Resume") else QIcon())

    def refresh_all(self):
        for t in self.rows:
            self.refresh_row(t)
        self.update_footer()

    def update_footer(self):
        lim = self.cfg["speed_limit_mb"]
        store = self.store()
        free = ""
        if store and store.root.parent.exists():
            try:
                probe = store.root if store.root.exists() else store.root.parent
                import shutil
                free = f"   |   Free on disk: {fmt_size(shutil.disk_usage(probe).free)}"
            except OSError:
                pass
        where = str(store.root) if store else "no folder chosen (open Settings)"
        self.path_label.setText(where)
        self.footer.setText(f"Folder: {where}   |   Speed limit: {'none' if lim <= 0 else f'{lim:g} MB/s'}{free}")
        self.free_label.setText(free.replace("   |   ", "") if free else "")

    # ------------------------------------------------------------------ downloads
    def log(self, msg):
        self.log_box.appendPlainText(f"{time.strftime('%H:%M:%S')}  {msg}")

    def on_button(self, tag):
        info = self.rows[tag]
        if info["busy"]:
            self.stop_model(tag)
        else:
            self.enqueue(tag)

    def enqueue(self, tag) -> bool:
        if not self.store():
            QMessageBox.information(self, "Choose a folder", "Pick a download folder in Settings first.")
            self.tabs.setCurrentIndex(1)
            return False
        info = self.rows[tag]
        if info["busy"]:
            return True
        info["error"] = None
        info["busy"] = "queued"
        self.queue.append(tag)
        self.refresh_row(tag)
        self.start_next()
        return True

    def start_next(self):
        if self.thread is not None or not self.queue:
            return
        tag = self.queue.pop(0)
        info = self.rows.get(tag)
        if not info:
            return self.start_next()
        info["busy"] = "running"
        info["last"] = None
        self.current = tag
        info["btn"].setText("Stop")
        info["btn"].setIcon(icon("process-stop"))
        info["btn"].setEnabled(True)
        self.table.item(info["row"], 3).setText("Starting")
        info["bar"].setFormat("Reading the file list…")
        self.thread = DownloadThread(tag, self.store(), self.cfg["registry"], self.throttle, self.cfg["verify"])
        self.thread.progress.connect(self.on_progress)
        self.thread.log.connect(self.log)
        self.thread.finished_model.connect(self.on_finished)
        self.log(f"{tag}: starting")
        self.thread.start()

    def on_progress(self, tag, done, total, text, speed):
        info = self.rows.get(tag)
        if not info:
            return
        info["last"] = (done, total, text, speed)
        self.render_progress(tag, done, total, text, speed)

    def render_progress(self, tag, done, total, text, speed):
        info = self.rows[tag]
        info["bar"].setValue(max(0, min(1000, int(done * 1000 // max(total, 1)))))
        verifying = text.startswith("Verifying")
        self.table.item(info["row"], 3).setText("Verifying" if verifying else "Downloading")
        self.table.item(info["row"], 2).setText(fmt_size(total))
        if verifying:
            info["bar"].setFormat(f"{fmt_size(done)} of {fmt_size(total)}   {text}")
        else:
            pct = done * 100 / max(total, 1)
            eta = fmt_eta((total - done) / speed) if speed > 1024 else ""
            bits = [f"{fmt_size(done)} of {fmt_size(total)}  ({pct:.0f}%)"]
            if speed > 1024:
                bits.append(f"{speed / 1048576:.1f} MB/s")
            if eta:
                bits.append(eta)
            info["bar"].setFormat("   ·   ".join(bits))

    def on_finished(self, tag, ok, msg):
        if self.thread:
            self.thread.wait()
            self.thread = None
        self.current = None
        info = self.rows.get(tag)
        if info:
            info["busy"] = None
            info["last"] = None
            info["error"] = None if ok or msg == "Stopped" else msg
            self.refresh_row(tag)
            if self.cfg["sort_col"] in (3, 4):        # status/progress order just changed
                self.fill_table()
        self.log(f"{tag}: {'finished' if ok else (msg or 'stopped')}")
        if not ok and msg and msg != "Stopped":
            self.statusBar().showMessage(f"{tag}: {msg}", 15000)
        self.update_footer()
        self.start_next()

    def stop_model(self, tag):
        info = self.rows[tag]
        if tag == self.current and self.thread:
            self.thread.cancel.set()
            self.table.item(info["row"], 3).setText("Stopping")
        elif tag in self.queue:
            self.queue.remove(tag)
            info["busy"] = None
            self.refresh_row(tag)

    def download_all(self):
        for tag, info in self.rows.items():
            st = self.store().status(tag)["state"] if self.store() else "none"
            if st != "done" and not info["busy"]:
                if not self.enqueue(tag):
                    return

    def stop_all(self):
        for tag in list(self.queue):
            self.stop_model(tag)
        if self.current:
            self.stop_model(self.current)

    # ------------------------------------------------------------------ list editing
    def add_model(self):
        tag, ok = QInputDialog.getText(self, "Add model",
                                       "Ollama model name, for example llama3.2:3b\nor a community one like user/model:tag (see ollama.com):")
        tag = tag.strip()
        if not ok or not tag:
            return
        if not TAG_RE.match(tag):
            QMessageBox.warning(self, "Add model", "That doesn't look like a model name.")
            return
        if tag in self.rows:
            QMessageBox.information(self, "Add model", "It's already in the list.")
            return
        self.cfg["user_models"].append(tag)
        config.save(self.cfg)
        self.fill_table()
        self.start_size_fetch()

    def table_menu(self, pos):
        item = self.table.itemAt(pos)
        if not item or not self.table.item(item.row(), 0).data(Qt.ItemDataRole.UserRole):
            return
        tag = self.table.item(item.row(), 0).text()
        menu = QMenu(self)
        act = menu.addAction("Remove from the list")
        if menu.exec(self.table.viewport().mapToGlobal(pos)) is act:
            if self.rows[tag]["busy"]:
                self.stop_model(tag)
            self.cfg["user_models"] = [t for t in self.cfg["user_models"] if t != tag]
            config.save(self.cfg)
            self.fill_table()

    def open_folder(self):
        s = self.store()
        if not s or not s.root.exists():
            QMessageBox.information(self, "Open folder", "The download folder doesn't exist yet.")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(s.root)))

    # ------------------------------------------------------------------ settings
    def on_speed(self, value):
        self.cfg["speed_limit_mb"] = float(value)
        config.save(self.cfg)
        self.throttle.set_rate(value)
        self.update_footer()
        self.log("Speed limit: " + ("none" if value <= 0 else f"{value:g} MB/s"))

    def on_verify(self, on):
        self.cfg["verify"] = bool(on)
        config.save(self.cfg)

    def set_dir(self, path: str):
        if self.thread or self.queue:
            QMessageBox.information(self, "Download folder",
                                    "Stop the running downloads first, then change the folder.")
            self.dir_edit.setText(self.cfg["download_dir"])
            return
        self.cfg["download_dir"] = path.strip()
        config.save(self.cfg)
        self.dir_edit.setText(self.cfg["download_dir"])
        self.refresh_all()
        self.start_size_fetch()

    def on_dir_edited(self):
        if self.dir_edit.text().strip() != self.cfg["download_dir"]:
            self.set_dir(self.dir_edit.text())

    def browse_dir(self):
        d = QFileDialog.getExistingDirectory(self, "Choose the download folder", self.cfg["download_dir"] or str(Path.home()))
        if d:
            self.set_dir(d)

    def find_disk(self):
        label, ok = QInputDialog.getText(self, "Find disk", "Filesystem label of the disk:", text=self.cfg["disk_label"])
        label = label.strip()
        if not ok or not label:
            return
        self.cfg["disk_label"] = label
        found = engine.find_disk_label(label, mount=True)
        if not found:
            QMessageBox.warning(self, "Find disk", f"No disk labeled \"{label}\" was found.")
        elif not found[0]:
            QMessageBox.warning(self, "Find disk", f"The disk is {found[1]} but it isn't mounted and couldn't be mounted "
                                                   "automatically. Mount it, then try again.")
        else:
            self.set_dir(str(Path(found[0]) / "ollama-models"))
        config.save(self.cfg)

    # ------------------------------------------------------------------ sizes
    def start_size_fetch(self):
        store = self.store()
        if not store or not store.root.exists() or (self.size_thread and self.size_thread.isRunning()):
            return
        self.size_thread = SizeThread(list(self.rows), store, self.cfg["registry"])
        self.size_thread.got.connect(lambda m: self.refresh_row(m))
        self.size_thread.start()

    # ------------------------------------------------------------------ updates
    def run_task(self, title, fn, on_done):
        dlg = QProgressDialog(title, None, 0, 3, self)
        dlg.setWindowTitle(title)
        dlg.setWindowModality(Qt.WindowModality.WindowModal)
        dlg.setMinimumDuration(0)
        dlg.setValue(0)
        t = TaskThread(fn, self)

        def on_step(i, n, msg):
            dlg.setMaximum(n)
            dlg.setValue(i - 1)
            dlg.setLabelText(f"Step {i} of {n}: {msg}")

        def finish():
            dlg.close()
            t.wait()
            self.task = None

        t.step.connect(on_step)
        t.done.connect(lambda r: (finish(), on_done(r)))
        t.failed.connect(lambda m: (finish(), QMessageBox.warning(self, title, m)))
        self.task = t
        t.start()

    def check_updates(self):
        if self.task:
            return
        branch = self.cfg["update_branch"]
        self.run_task("Checking for updates", lambda step: updater.fetch_status(step, branch), self.after_check)

    def after_check(self, st):
        if st["behind"] <= 0:
            QMessageBox.information(self, "Check updates", f"You're up to date (version {st['local_version']}).")
            return
        ans = QMessageBox.question(
            self, "Update available",
            f"{st['behind']} new change(s) are on GitHub (app version {st['remote_version']}, you have "
            f"{st['local_version']}).\n\nPull them now?")
        if ans == QMessageBox.StandardButton.Yes:
            self.run_task("Updating", updater.apply_update, self.after_update)

    def after_update(self, new_version):
        ans = QMessageBox.question(self, "Updated", f"Updated to version {new_version}.\n\nRestart the app now?")
        if ans == QMessageBox.StandardButton.Yes:
            self.restart()

    def restart(self):
        if self.thread:
            self.thread.cancel.set()
            self.thread.wait(5000)
        os.chdir(ROOT)
        os.execv(sys.executable, [sys.executable, "-m", "modeldl"])

    # ------------------------------------------------------------------ closing
    def closeEvent(self, e):
        if self.thread and self.thread.isRunning():
            ans = QMessageBox.question(self, "Downloads running",
                                       "A download is running. Stop it and close?\n(It resumes where it stopped next time.)")
            if ans != QMessageBox.StandardButton.Yes:
                e.ignore()
                return
            self.queue.clear()
            self.thread.cancel.set()
            self.thread.wait(8000)
        if self.size_thread and self.size_thread.isRunning():
            self.size_thread.stop = True
            self.size_thread.wait(3000)
        e.accept()


def _install_crash_guard():
    """PyQt6 aborts the whole program when a slot raises. Log it and keep the window open instead."""
    import traceback

    def hook(kind, value, tb):
        text = "".join(traceback.format_exception(kind, value, tb))
        sys.stderr.write(text)
        try:
            config.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            with open(config.CONFIG_DIR / "crash.log", "a") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}\n{text}\n")
        except OSError:
            pass
    sys.excepthook = hook


def run() -> int:
    _install_crash_guard()
    app = QApplication(sys.argv)
    app.setApplicationName("LLM Model Downloader")
    w = MainWindow()
    w.show()
    return app.exec()
