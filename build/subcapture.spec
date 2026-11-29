# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 规格文件：VideoSubCapture onedir 打包"""
import os

from PyInstaller.utils.hooks import collect_all

root = os.path.dirname(SPECPATH)  # 项目根目录

datas = [
    (os.path.join(root, "ui", "index.html"), "ui"),
    (os.path.join(root, "ui", "mini.html"), "ui"),
    (os.path.join(root, "ui", "app.css"), "ui"),
    (os.path.join(root, "ui", "app.js"), "ui"),
]
binaries = []
# miniaudio 内部以 C 扩展 `_miniaudio` 实现，PyInstaller 静态分析可能漏掉
hiddenimports = ["miniaudio", "_miniaudio"]

# soundcard 无官方钩子，平台模块可能被动态导入，手动收集
for pkg in ("soundcard",):
    d, b, h = collect_all(pkg)
    datas += d
    binaries += b
    hiddenimports += h

# webview / pythonnet(clr) 由 hooks-contrib 提供钩子（hook-webview / hook-clr）

a = Analysis(
    [os.path.join(root, "main.py")],
    pathex=[root],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib", "PyQt5", "PySide2", "PySide6"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="VideoSubCapture",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    icon=os.path.join(root, "app_icon.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="VideoSubCapture",
)
