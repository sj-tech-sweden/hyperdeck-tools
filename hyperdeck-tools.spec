# PyInstaller recipe for the macOS and Windows downloads.
# Build with: pyinstaller hyperdeck-tools.spec
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

# Plugins are loaded from their source files while the app runs. They are listed
# as imports too, so that PyInstaller also packs the libraries they need.
plugins = [
    ".".join(path.with_suffix("").parts)
    for path in sorted(Path("app/backend/plugins").rglob("*.py"))
    if path.stem != "__init__"
]

# Windows shares need sspilib on Windows. Its parts are compiled, so PyInstaller cannot see what they import.
if sys.platform == "win32":
    plugins += collect_submodules("sspilib")

a = Analysis(
    ["standalone.py"],
    pathex=["."],
    datas=[
        ("app/frontend", "app/frontend"),
        ("app/backend/plugins", "app/backend/plugins"),
        (".release-please-manifest.json", "."),
        ("app/backend/model_capability_profiles.json", "app/backend"),
    ],
    hiddenimports=plugins,
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, a.binaries, a.datas, name="hyperdeck-tools", console=True)
