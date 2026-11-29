"""Collect bundled dependency notices for the installed distribution."""
import shutil
import sys
from importlib.metadata import distribution
from pathlib import Path


def main(destination):
    packages = (
        "PySide6-Essentials", "shiboken6", "pyqtgraph", "numpy",
        "python-can", "openpyxl", "et-xmlfile", "packaging",
        "typing_extensions", "colorama", "wrapt", "uptime", "pyinstaller",
    )
    destination.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(Path(sys.base_prefix) / "LICENSE.txt", destination / "Python-LICENSE.txt")
    for name in packages:
        package = distribution(name)
        folder = destination / name
        folder.mkdir(exist_ok=True)
        (folder / "METADATA.txt").write_text(package.read_text("METADATA"), encoding="utf-8")
        for item in package.files or ():
            parts = item.parts[1:]
            if parts and item.parts[0].endswith(".dist-info") and (
                parts[0].lower() == "licenses"
                or item.name.lower().startswith(("license", "licence", "copying", "notice", "authors"))
            ) and item.locate().is_file():
                target = folder.joinpath(*parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(item.locate(), target)


if __name__ == "__main__":
    main(Path(sys.argv[1]))

