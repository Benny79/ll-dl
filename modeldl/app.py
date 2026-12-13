"""Entry point and the optional desktop shortcut."""
import argparse
import os
import sys
from pathlib import Path

from . import ROOT, get_version


DESKTOP_NAME = "llm-model-downloader.desktop"


def desktop_text(root: Path) -> str:
    return ("[Desktop Entry]\nType=Application\nName=LLM Model Downloader\n"
            "Comment=Download Ollama models to another disk\n"
            f"Exec={root / 'modeldl.sh'}\nPath={root}\nIcon=folder-download\n"
            "Terminal=false\nCategories=Utility;\nStartupWMClass=llm-model-downloader\n")


def add_to_homebrew_menu(menu_file: Path, desktop_name: str = DESKTOP_NAME) -> str:
    """Puts the launcher in the KDE application menu's "Homebrew" group, the way the Menu Editor does:
    listed in Homebrew, and excluded from Utilities so it isn't shown twice.
    Returns "added", "already there", or a reason it couldn't."""
    import re
    if not menu_file.exists():
        return "no menu file"
    text = menu_file.read_text()
    entry = f"<Filename>{desktop_name}</Filename>"
    m = re.search(r"<Menu>\s*<Name>Homebrew</Name>.*?</Menu>", text, re.S)
    if not m:
        return "no Homebrew group"
    block, changed = m.group(0), False

    def put(src: str, tag: str) -> str:
        nonlocal changed
        sec = re.search(rf"<{tag}>.*?</{tag}>", src, re.S)
        if not sec or entry in sec.group(0):
            return src
        mm = re.search(rf"([ \t]*)</{tag}>", src)
        changed = True
        return src[:mm.start()] + f"{mm.group(1)} {entry}\n" + src[mm.start():]

    new_block = put(put(block, "Layout"), "Include")
    text = text[:m.start()] + new_block + text[m.end():]

    u = re.search(r"<Menu>\s*<Name>Utilities</Name>.*?</Menu>", text, re.S)
    if u:
        ublock = u.group(0)
        if "<Exclude>" in ublock:
            if entry not in re.search(r"<Exclude>.*?</Exclude>", ublock, re.S).group(0):
                mm = re.search(r"([ \t]*)</Exclude>", ublock)
                ublock = ublock[:mm.start()] + f"{mm.group(1)} {entry}\n" + ublock[mm.start():]
                changed = True
        else:
            mm = re.search(r"([ \t]*)</Menu>\s*$", ublock)
            ublock = ublock[:mm.start()] + f"  <Exclude>\n   {entry}\n  </Exclude>\n" + ublock[mm.start():]
            changed = True
        text = text[:u.start()] + ublock + text[u.end():]

    if not changed:
        return "already there"
    backup = menu_file.with_name(menu_file.name + ".bak")
    if not backup.exists():
        backup.write_text(menu_file.read_text())
    menu_file.write_text(text)
    return "added"


def install_shortcut() -> None:
    """Adds the launcher to the application menu, in the Homebrew group if you have one."""
    import shutil
    import subprocess
    steps = 3
    print(f"[1/{steps}] Writing the launcher entry")
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    apps = data / "applications"
    apps.mkdir(parents=True, exist_ok=True)
    target = apps / DESKTOP_NAME
    target.write_text(desktop_text(ROOT.resolve()))
    target.chmod(0o755)
    print(f"[2/{steps}] Adding it to the Homebrew menu group")
    cfg = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    result = add_to_homebrew_menu(cfg / "menus" / "applications-kmenuedit.menu")
    print(f"      {result}")
    print(f"[3/{steps}] Refreshing the application menu")
    for cmd in (["update-desktop-database", str(apps)], ["kbuildsycoca6", "--noincremental"]):
        if shutil.which(cmd[0]):
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print(f"Done. Open your application menu and look in Homebrew for LLM Model Downloader.")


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
