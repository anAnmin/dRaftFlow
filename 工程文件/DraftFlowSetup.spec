# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['C:/Users/jiuzhou/WorkBuddy/2026-11-04-17-15-59/huagao-paidan/installer.py'],
    pathex=[],
    binaries=[],
    datas=[('C:/Users/jiuzhou/WorkBuddy/2026-11-04-17-15-59/huagao-paidan/dist/DraftFlow.exe', '.'), ('C:/Users/jiuzhou/WorkBuddy/2026-11-04-17-15-59/huagao-paidan/icon.png', '.'), ('C:/Users/jiuzhou/WorkBuddy/2026-11-04-17-15-59/huagao-paidan/icon.ico', '.')],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='DraftFlowSetup',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['C:/Users/jiuzhou/WorkBuddy/2026-11-04-17-15-59/huagao-paidan/icon.ico'],
)
