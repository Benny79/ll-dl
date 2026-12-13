"""LLM Model Downloader: downloads Ollama models straight from the registry to a disk of your choice."""
from pathlib import Path

PKG = Path(__file__).resolve().parent
ROOT = PKG.parent          # the git clone (it also holds Deal Hunter)


def get_version() -> str:
    try:
        return (PKG / "VERSION").read_text().strip()
    except OSError:
        return "0.0.0"
