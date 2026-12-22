# -*- mode: python ; coding: utf-8 -*-
# PyInstaller 冻结配置（Windows）。在工程目录下执行：
#   pyinstaller song-keeper-win.spec --noconfirm
import os
from PyInstaller.utils.hooks import collect_submodules

PROJ = os.path.abspath('.')

hidden = (collect_submodules('mutagen')
          + collect_submodules('musicdl')
          + collect_submodules('bs4')
          + ['PIL', 'PIL.Image'])

datas = [(os.path.join(PROJ, 'web'), 'web')]

a = Analysis(
    [os.path.join(PROJ, 'launcher.py')],
    pathex=[PROJ],
    binaries=[],
    datas=datas,
    hiddenimports=hidden,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['matplotlib', 'numpy', 'pandas', 'scipy', 'PyQt5', 'tkinter'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='音乐标签优选',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name='音乐标签优选',
)
