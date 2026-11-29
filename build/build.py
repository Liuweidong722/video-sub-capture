# -*- coding: utf-8 -*-
"""一键构建：PyInstaller 打包 -> 同步到 dist -> Inno Setup 生成 setup.exe

沙箱注意：直接对旧 dist 做删除可能被 safe-delete 拦截，
因此构建到 %TEMP% 的独立目录，再用 copytree(overwrite) 同步回项目 dist。
"""
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent   # 项目根
BUILD = ROOT / "build"
PY = sys.executable
ISCC = r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe"


def run(cmd, **kw):
    print(">>", " ".join(str(c) for c in cmd), flush=True)
    r = subprocess.run(cmd, **kw)
    if r.returncode != 0:
        print(f"FAILED (exit {r.returncode})", flush=True)
        sys.exit(r.returncode)
    return r


def sync_version():
    """把 core/config.py 的 APP_VERSION 同步到 setup.iss，避免版本号写死不一致。"""
    import re
    try:
        cfg = (ROOT / "core" / "config.py").read_text(encoding="utf-8")
        m = re.search(r'APP_VERSION\s*=\s*"([^"]+)"', cfg)
        if not m:
            return
        ver = m.group(1)
        iss = BUILD / "setup.iss"
        s = iss.read_text(encoding="utf-8")
        s2 = re.sub(r'#define MyAppVersion "[^"]*"',
                    f'#define MyAppVersion "{ver}"', s)
        if s2 != s:
            iss.write_text(s2, encoding="utf-8")
        print(f"    setup.iss 版本号 = {ver}", flush=True)
    except Exception as e:
        print(f"    版本号同步跳过：{e}", flush=True)


def main():
    ts = time.strftime("%Y%m%d_%H%M%S")
    tmp = Path(os.environ.get("TEMP", ".")) / f"vsc_build_{ts}"
    dist_tmp = tmp / "dist"
    work_tmp = tmp / "work"
    dist_tmp.mkdir(parents=True, exist_ok=True)
    work_tmp.mkdir(parents=True, exist_ok=True)

    print(f"[1/3] PyInstaller 构建（临时目录 {tmp}）", flush=True)
    run([PY, "-m", "PyInstaller", "--noconfirm", "--clean",
         "--distpath", str(dist_tmp), "--workpath", str(work_tmp),
         str(BUILD / "subcapture.spec")], cwd=str(ROOT))

    src = dist_tmp / "VideoSubCapture"
    if not (src / "VideoSubCapture.exe").exists():
        print("构建产物缺失：VideoSubCapture.exe", flush=True)
        sys.exit(1)

    print("[2/3] 同步到项目 dist/", flush=True)
    dst = ROOT / "dist" / "VideoSubCapture"
    shutil.copytree(src, dst, dirs_exist_ok=True)
    size = sum(f.stat().st_size for f in dst.rglob("*") if f.is_file())
    print(f"    dist/VideoSubCapture  total = {size/1024/1024:.1f} MB", flush=True)

    print("[3/3] Inno Setup 编译安装包", flush=True)
    sync_version()
    run([ISCC, str(BUILD / "setup.iss")], cwd=str(BUILD))

    setup = ROOT / "dist" / "VideoSubCapture-Setup.exe"
    if setup.exists():
        print(f"OK -> {setup} ({setup.stat().st_size/1024/1024:.1f} MB)", flush=True)
    else:
        print("未生成 setup.exe", flush=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
