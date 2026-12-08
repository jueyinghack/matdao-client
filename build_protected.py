#!/usr/bin/env python3
"""
防逆向发布打包脚本（Windows .exe / macOS 通用）
支持两种高强度防逆向模式：
  1) --mode nuitka  （推荐）：将全部 Python 源码编译为原生 C 机器码，无 .pyc 字节码可反编译
  2) --mode pyarmor ：先用 PyArmor 加密核心模块，再用 PyInstaller 封装为单文件 exe

安全保证：
  - 严禁打包 private_keys/ 与 keygen.py，脚本仅包含客户端必需模块与 proto/
"""
import argparse
import os
import shutil
import subprocess
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CORE_FILES = [
    "matdao_gui.py",
    "cloud_client.py",
    "license_mgr.py",
    "anti_debug.py",
]


def run(cmd, cwd=BASE_DIR):
    print("\n>>>", " ".join(cmd))
    res = subprocess.run(cmd, cwd=cwd)
    if res.returncode != 0:
        raise SystemExit(f"命令执行失败 (exit={res.returncode})")


def build_nuitka():
    """Nuitka 原生机器码编译（薄客户端：不含策略算法、不含 proto 文件、不含私钥）"""
    out_dir = os.path.join(BASE_DIR, "dist_nuitka")
    cmd = [
        sys.executable, "-m", "nuitka",
        "--standalone",
        "--onefile",
        "--enable-plugin=pyqt6",
        "--assume-yes-for-downloads",
        "--include-package=websockets",
        "--include-package=certifi",
        "--nofollow-import-to=keygen,vec_hold,fast_hold,play_matdao,exact_hold",
        "--remove-output",
        f"--output-dir={out_dir}",
        "--output-filename=MatDaoPro.exe" if sys.platform == "win32" else "--output-filename=MatDaoPro",
    ]
    if sys.platform == "win32":
        cmd.append("--windows-console-mode=disable")
    cmd.append("matdao_gui.py")
    run(cmd)
    print(f"\n[DONE] Native protected client built at: {out_dir}")


def build_pyarmor():
    """PyArmor 字节码加密 + PyInstaller 单文件封装（薄客户端）"""
    stage = os.path.join(BASE_DIR, "_build_stage")
    if os.path.exists(stage):
        shutil.rmtree(stage)
    os.makedirs(stage)

    run(["pyarmor", "gen", "-O", stage, *CORE_FILES])

    dist_dir = os.path.join(BASE_DIR, "dist_pyarmor")
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "-F", "-w",
        "--name", "MatDaoPro",
        "--distpath", dist_dir,
        "matdao_gui.py",
    ]
    run(cmd, cwd=stage)
    shutil.rmtree(stage, ignore_errors=True)
    print(f"\n[DONE] PyArmor protected client built at: {dist_dir}")


def main():
    ap = argparse.ArgumentParser(description="马到成功防逆向打包工具")
    ap.add_argument("--mode", choices=("nuitka", "pyarmor"), default="nuitka")
    args = ap.parse_args()

    if args.mode == "nuitka":
        build_nuitka()
    else:
        build_pyarmor()


if __name__ == "__main__":
    main()
