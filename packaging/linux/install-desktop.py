#!/usr/bin/env python3
"""Register this extracted package for the current user's application menu."""
from pathlib import Path
import os


def desktop_quote(value: str) -> str:
    # Desktop Entry string escaping happens before Exec argument parsing.
    value = value.replace("%", "%%")
    for character in ("\\", '"', "`", "$"):
        value = value.replace(character, "\\" + character)
    return '"' + value.replace("\\", "\\\\") + '"'


def main() -> None:
    package = Path(__file__).resolve().parent
    if not (package / "Ogygia").is_file():
        raise SystemExit("Run the installer from an extracted Ogygia package.")
    data = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share"))
    applications = data / "applications"
    applications.mkdir(parents=True, exist_ok=True)
    # Icon is not an Exec field: no shell/argument interpretation applies.
    icon = str(package / "ogygia.png").replace("\\", "\\\\")
    content = (
        "[Desktop Entry]\nType=Application\nName=Ogygia Mail Vault\n"
        "Comment=Encrypted local mail vault and remote server client\n"
        + "Exec=" + desktop_quote(str(package / "Ogygia")) + " %f\n"
        + "Icon=" + icon + "\nTerminal=false\nCategories=Network;Email;\n"
        "StartupWMClass=Ogygia\n"
    )
    target = applications / "ogygia.desktop"
    target.write_text(content, encoding="utf-8")
    print(f"Registered application menu entry: {target}")


if __name__ == "__main__":
    main()
