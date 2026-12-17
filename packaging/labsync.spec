# PyInstaller spec for LabSync. Build from the repository root:
#   pyinstaller packaging/labsync.spec --noconfirm
# Produces dist/LabSync/ (Windows, Linux) or dist/LabSync.app (macOS).
# ruff: noqa
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = Path(SPECPATH).parent
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))
from labsync._version import __version__  # noqa: E402

datas = [(str(SRC / "labsync" / "resources"), "labsync/resources")]
# The license terms and Required Notice lines travel with every copy (LICENSE.md, NOTICE).
datas += [(str(ROOT / "LICENSE.md"), "."), (str(ROOT / "NOTICE"), ".")]
datas += collect_data_files("sv_ttk")
# Mozilla root list: fallback trust store for HTTPS when Windows lacks a root (see labsync/tls.py).
datas += collect_data_files("certifi")

hiddenimports = collect_submodules("keyring.backends") + ["labsync.tools.simulator"]
hiddenimports += collect_submodules("truststore")  # imported lazily by labsync/tls.py
# Imaging module (loaded lazily, so PyInstaller cannot see it): DICOM stack and its plugins
hiddenimports += collect_submodules("labsync.imaging") + collect_submodules("labsync.plugins")
hiddenimports += collect_submodules("pynetdicom") + collect_submodules("pydicom")
datas += collect_data_files("pydicom") + collect_data_files("pynetdicom")
if sys.platform == "win32":
    hiddenimports += ["pystray._win32", "win32timezone"]

icon = str(SRC / "labsync" / "resources" / ("icon.ico" if sys.platform == "win32" else "icon.png"))
if sys.platform == "darwin" and (ROOT / "packaging" / "macos" / "LabSync.icns").exists():
    icon = str(ROOT / "packaging" / "macos" / "LabSync.icns")

a = Analysis(
    [str(ROOT / "packaging" / "entry.py")],
    pathex=[str(SRC)],
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=["numpy", "matplotlib", "pytest", "IPython"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="LabSync",
    console=False,
    icon=icon,
)
# Console twin for scripting and commissioning: labsync-cli profiles | parse | check-config | --headless
cli = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="labsync-cli",
    console=True,
    icon=icon,
)
coll = COLLECT(exe, cli, a.binaries, a.datas, name="LabSync")

if sys.platform == "darwin":
    app = BUNDLE(
        coll,
        name="LabSync.app",
        icon=icon,
        bundle_identifier="com.labsync.app",
        version=__version__,
        info_plist={
            "CFBundleShortVersionString": __version__,
            "CFBundleVersion": __version__,
            "NSHighResolutionCapable": True,
            "LSMinimumSystemVersion": "11.0",
            "NSHumanReadableCopyright": "Copyright (c) 2025-2026 Technote Consult. Author: Harrison Hammond.",
            "NSLocalNetworkUsageDescription": "LabSync listens for laboratory analyzers and imaging devices on the local network.",
        },
    )
