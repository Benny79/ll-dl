"""Settings, stored in ~/.config so updating the app never touches them."""
import json
import os
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("MODELDL_CONFIG_DIR", Path.home() / ".config" / "llm-model-downloader"))
CONFIG_FILE = CONFIG_DIR / "config.json"

DEFAULTS = {
    "download_dir": "",          # folder that gets blobs/ and manifests/ (Ollama's own layout)
    "disk_label": "F",           # used by "Find disk" in Settings
    "speed_limit_mb": 0.0,       # MB/s, 0 = no limit
    "verify": True,              # check each file's checksum when it finishes
    "registry": "https://registry.ollama.ai",
    "update_branch": "main",
    "user_models": [],           # models you added with "Add model"
    "sort_col": -1,              # table column last sorted by (-1 = list order)
    "sort_asc": True,
}


def load() -> dict:
    cfg = dict(DEFAULTS)
    try:
        cfg.update(json.loads(CONFIG_FILE.read_text()))
    except (OSError, ValueError):
        pass
    return cfg


def save(cfg: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2))
    os.replace(tmp, CONFIG_FILE)
