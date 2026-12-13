"""Entry point and the optional desktop shortcut."""
import argparse
import os
import sys
from pathlib import Path

from . import ROOT, get_version


def install_shortcut() -> None:
    apps = Path.home() / ".local" / "share" / "applications"
    apps.mkdir(parents=True, exist_ok=True)
    target = apps / "llm-model-downloader.desktop"
    launcher = ROOT / "modeldl.sh"
    target.write_text(
        "[Desktop Entry]\nType=Application\nName=LLM Model Downloader\n"
        "Comment=Download Ollama models to another disk\n"
        f'Exec="{launcher}"\nIcon=folder-download\nTerminal=false\nCategories=Utility;\n')
    print(f"Shortcut written: {target}")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="modeldl")
    p.add_argument("command", nargs="?", default="gui", choices=["gui", "install-shortcut"])
    p.add_argument("--version", action="store_true")
    args = p.parse_args(argv)
    if args.version:
        print(get_version())
        return 0
    if args.command == "install-shortcut":
        install_shortcut()
        return 0
    from .gui import run
    return run()
