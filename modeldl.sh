#!/usr/bin/env bash
# Launcher: always runs from the app folder, so it works from anywhere.
cd "$(dirname "$(readlink -f "$0")")" || exit 1
step() { printf '[%s/4] %s\n' "$1" "$2"; }

step 1 "Looking for Python"
command -v python3 >/dev/null 2>&1 || { echo "python3 was not found."; exit 1; }

step 2 "Looking for PyQt6 (the window toolkit Deal Hunter also uses)"
python3 -c "import PyQt6.QtWidgets" 2>/dev/null || {
  echo "PyQt6 is missing. This script does not install anything. To add it yourself:"
  echo "  cd ~ && sudo pacman -S python-pyqt6"
  exit 1
}

step 3 "Checking the model list"
python3 -c "import json; json.load(open('modeldl/models.json'))" || { echo "models.json is broken."; exit 1; }

step 4 "Opening the window"
exec python3 -m modeldl "$@"
