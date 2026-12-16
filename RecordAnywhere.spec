# PyInstaller build for Record Anywhere: pyinstaller --noconfirm RecordAnywhere.spec
from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs

datas = [("recorder/sounds/*.wav", "recorder/sounds")]
datas += collect_data_files("soundfile")
datas += collect_data_files("soundcard")
binaries = collect_dynamic_libs("soundfile")

a = Analysis(
    ["run.pyw"],
    pathex=["."],
    binaries=binaries,
    datas=datas,
    hiddenimports=["comtypes.stream", "comtypes.gen"],
    excludes=["pytest", "tkinter"],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="RecordAnywhere",
    console=False,
)
coll = COLLECT(exe, a.binaries, a.datas, name="RecordAnywhere")
