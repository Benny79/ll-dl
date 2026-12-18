"""Download engine. No Qt in here, so it can be tested on its own.

Fetches the same files `ollama pull` would, straight from the Ollama registry, and saves them
in Ollama's own folder layout (blobs/ and manifests/), so the folder can be copied to the LLM box.
"""
import errno
import hashlib
import http.client
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_REGISTRY = "https://registry.ollama.ai"
UA = "llm-model-downloader"
ACCEPT = "application/vnd.docker.distribution.manifest.v2+json"
CHUNK = 64 * 1024
MARGIN = 2 * 1024 ** 3          # keep this much free on the disk

_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


class Cancelled(Exception):
    pass


class DownloadError(Exception):
    pass


def split_model(model: str) -> tuple:
    name, _, tag = model.partition(":")
    tag = tag or "latest"
    parts = name.split("/")        # "llama3.1" or a community "user/model"
    if (len(parts) > 2 or not all(_NAME_RE.match(x) and x not in (".", "..") for x in parts)
            or not _NAME_RE.match(tag)):
        raise DownloadError(f"'{model}' is not a valid model name.")
    return name, tag


def repo_path(name: str) -> str:
    """Where the registry keeps a model: official ones sit under 'library/'."""
    return name if "/" in name else f"library/{name}"


class Throttle:
    """Shared speed limit. Can be changed while downloads are running."""

    def __init__(self, mb_per_s: float = 0.0):
        self._lock = threading.Lock()
        self.set_rate(mb_per_s)

    def set_rate(self, mb_per_s: float) -> None:
        with self._lock:
            self.rate = max(0.0, float(mb_per_s)) * 1048576
            self._tokens = 0.0
            self._last = time.monotonic()

    def wait(self, n: int, cancel: threading.Event = None) -> None:
        with self._lock:
            rate = self.rate
            if rate <= 0:
                return
            now = time.monotonic()
            self._tokens = min(rate * 0.25, self._tokens + (now - self._last) * rate)
            self._last = now
            self._tokens -= n
            delay = -self._tokens / rate if self._tokens < 0 else 0.0
        end = time.monotonic() + delay
        while True:
            left = end - time.monotonic()
            if left <= 0:
                return
            if cancel is not None and cancel.wait(min(left, 0.1)):
                raise Cancelled()
            elif cancel is None:
                time.sleep(min(left, 0.1))


class Store:
    """The download folder, laid out the way Ollama keeps its models."""

    def __init__(self, root):
        self.root = Path(root)

    def blob(self, hexd: str) -> Path:
        return self.root / "blobs" / f"sha256-{hexd}"

    def manifest(self, name: str, tag: str) -> Path:
        return self.root / "manifests" / "registry.ollama.ai" / repo_path(name) / tag

    def cache(self, name: str, tag: str) -> Path:
        return self.root / ".modeldl" / f"{name.replace('/', '~')}__{tag}.json"

    def save_plan(self, name: str, tag: str, raw: bytes) -> None:
        p = self.cache(name, tag)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_bytes(raw)
        os.replace(tmp, p)

    def load_plan(self, name: str, tag: str):
        try:
            return parse_plan(self.cache(name, tag).read_bytes())
        except (OSError, DownloadError):
            return None

    def status(self, model: str) -> dict:
        """What is on disk for this model: state is 'done', 'partial' or 'none'."""
        name, tag = split_model(model)
        plan = self.load_plan(name, tag)
        if not plan:
            return {"state": "none", "have": 0, "total": None}
        total = sum(s for _, s in plan)
        have, complete = 0, True
        for h, s in plan:
            f = self.blob(h)
            try:
                if f.exists() and f.stat().st_size == s:
                    have += s
                    continue
                complete = False
                part = f.with_name(f.name + ".part")
                if part.exists():
                    have += min(part.stat().st_size, s)
            except OSError:
                complete = False
        if complete and self.manifest(name, tag).exists():
            return {"state": "done", "have": total, "total": total}
        return {"state": "partial" if have else "none", "have": have, "total": total}


def parse_plan(raw: bytes) -> list:
    """[(sha256 hex, size), ...] for the config and every layer in a manifest."""
    try:
        m = json.loads(raw)
        items = [m["config"]] + list(m["layers"])
        plan = []
        for it in items:
            hexd = it["digest"].split(":", 1)[1]
            size = int(it["size"])
            if not _HEX_RE.match(hexd) or size < 0:
                raise ValueError("bad digest")
            plan.append((hexd, size))
        return plan
    except (ValueError, KeyError, TypeError, IndexError):
        raise DownloadError("The registry sent a file list this app can't read.")


def _sleep(cancel: threading.Event, secs: float) -> None:
    if cancel.wait(secs):
        raise Cancelled()


def fetch_manifest(registry: str, name: str, tag: str, timeout: int = 20) -> bytes:
    req = urllib.request.Request(f"{registry}/v2/{repo_path(name)}/manifests/{tag}",
                                 headers={"Accept": ACCEPT, "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        e.close()
        if e.code == 404:
            raise DownloadError(f"'{name}:{tag}' was not found on the registry. "
                                "The name may have changed on ollama.com.")
        raise DownloadError(f"The registry answered with error {e.code}.")
    except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
        raise ConnectionError(f"Couldn't reach the registry: {e}")


def find_disk_label(label: str, mount: bool = False):
    """(mount point or None, device) for the disk with this filesystem label, or None."""
    try:
        out = subprocess.run(["lsblk", "-J", "-l", "-o", "KNAME,LABEL,MOUNTPOINT"],
                             capture_output=True, text=True, timeout=10).stdout
        for d in json.loads(out).get("blockdevices", []):
            if (d.get("label") or "").lower() == label.lower():
                mp, dev = d.get("mountpoint"), "/dev/" + d["kname"]
                if not mp and mount and shutil.which("udisksctl"):
                    r = subprocess.run(["udisksctl", "mount", "-b", dev], capture_output=True, text=True, timeout=30)
                    m = re.search(r" at (.+?)\.?\s*$", r.stdout.strip())
                    mp = m.group(1) if m else None
                return mp, dev
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


def _complete(f: Path, size: int) -> bool:
    try:
        return f.exists() and f.stat().st_size == size
    except OSError:
        return False


def download_model(store: Store, model: str, registry: str, throttle: Throttle, progress,
                   cancel: threading.Event, verify: bool = True, log=lambda m: None) -> None:
    """Downloads one model. progress(done_bytes, total_bytes, text) is called about 5 times a second.
    Safe to stop and start again: unfinished files resume where they stopped."""
    name, tag = split_model(model)
    if not store.root.parent.exists():
        raise DownloadError(f"The disk for {store.root} isn't available. Plug it in or mount it, "
                            "or pick another folder in Settings.")
    store.root.mkdir(parents=True, exist_ok=True)
    (store.root / "blobs").mkdir(exist_ok=True)

    log(f"{model}: reading the file list")
    raw = None
    for attempt in range(1, 4):
        try:
            raw = fetch_manifest(registry, name, tag)
            break
        except ConnectionError as e:
            if attempt == 3:
                raise DownloadError(str(e))
            log(f"{model}: {e} (retrying)")
            _sleep(cancel, 2 * attempt)
    plan = parse_plan(raw)
    store.save_plan(name, tag, raw)
    total = sum(s for _, s in plan)

    done0, remaining = 0, 0
    for h, s in plan:
        f = store.blob(h)
        if _complete(f, s):
            done0 += s
        else:
            part = f.with_name(f.name + ".part")
            got = min(part.stat().st_size, s) if part.exists() else 0
            done0 += got
            remaining += s - got
    free = shutil.disk_usage(store.root).free
    if free < remaining + MARGIN:
        raise DownloadError(f"Not enough free space: need {(remaining + MARGIN) / 1024**3:.1f} GB, "
                            f"the disk has {free / 1024**3:.1f} GB free.")

    state = {"done": done0, "last": 0.0}

    def tick(text="Downloading", force=False):
        now = time.monotonic()
        if force or now - state["last"] >= 0.2:
            state["last"] = now
            progress(state["done"], total, text)

    tick(force=True)
    for h, s in plan:
        if _complete(store.blob(h), s):
            continue
        _fetch_blob(f"{registry}/v2/{repo_path(name)}/blobs/sha256:{h}", store.blob(h), s, h,
                    throttle, cancel, state, tick, verify, log, model)

    mp = store.manifest(name, tag)
    mp.parent.mkdir(parents=True, exist_ok=True)
    tmp = mp.with_name(tag + ".tmp")
    tmp.write_bytes(raw)
    os.replace(tmp, mp)
    tick("Done", force=True)
    log(f"{model}: finished")


def _fetch_blob(url, f: Path, size: int, hexd: str, throttle, cancel, state, tick, verify, log, model) -> None:
    part = f.with_name(f.name + ".part")
    mine = min(part.stat().st_size, size) if part.exists() else 0   # bytes of this file already counted

    def discard():
        nonlocal mine
        state["done"] -= mine
        mine = 0
        part.unlink(missing_ok=True)

    last_err = "unknown error"
    for attempt in range(1, 7):
        if cancel.is_set():
            raise Cancelled()
        got = part.stat().st_size if part.exists() else 0
        if got > size:
            discard()
            got = 0
        if got < size:
            headers = {"User-Agent": UA}
            if got:
                headers["Range"] = f"bytes={got}-"
            try:
                resp = urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30)
            except urllib.error.HTTPError as e:
                e.close()
                if e.code == 416:            # our partial file doesn't fit: start this file over
                    discard()
                    continue
                if e.code == 404:
                    raise DownloadError(f"{model}: a file is missing on the registry (404).")
                last_err = f"error {e.code}"
                log(f"{model}: {last_err}, retrying")
                _sleep(cancel, min(2 * attempt, 10))
                continue
            except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
                last_err = str(e)
                log(f"{model}: {last_err}, retrying")
                _sleep(cancel, min(2 * attempt, 10))
                continue
            try:
                with resp:
                    if got and resp.status != 206:     # the server ignored our resume request
                        discard()
                        got = 0
                    with open(part, "ab" if got else "wb") as out:
                        while True:
                            data = resp.read(CHUNK)
                            if not data:
                                break
                            throttle.wait(len(data), cancel)
                            out.write(data)
                            state["done"] += len(data)
                            mine += len(data)
                            tick()
                            if cancel.is_set():
                                raise Cancelled()
            except Cancelled:
                raise
            except OSError as e:
                if e.errno == errno.ENOSPC:
                    raise DownloadError("The disk is full.")
                last_err = str(e)
                log(f"{model}: {last_err}, retrying")
                _sleep(cancel, min(2 * attempt, 10))
                continue
            except http.client.HTTPException as e:
                last_err = str(e)
                log(f"{model}: {last_err}, retrying")
                _sleep(cancel, min(2 * attempt, 10))
                continue
        got = part.stat().st_size if part.exists() else 0
        if got == size:
            if verify:
                h, hashed = hashlib.sha256(), 0
                with open(part, "rb") as fh:
                    while True:
                        chunk = fh.read(1 << 20)
                        if not chunk:
                            break
                        if cancel.is_set():
                            raise Cancelled()
                        h.update(chunk)
                        hashed += len(chunk)
                        tick(f"Verifying checksum {hashed * 100 // max(size, 1)}%")
                if h.hexdigest() != hexd:
                    log(f"{model}: a file failed its checksum, downloading it again")
                    last_err = "a file failed its checksum"
                    discard()
                    continue
            os.replace(part, f)
            return
        if got > size:
            discard()
    raise DownloadError(f"{model}: couldn't finish a file ({last_err}). Try again; it resumes where it stopped.")
