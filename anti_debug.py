#!/usr/bin/env python3
"""
运行时反调试与防逆向保护模块
- 仅在打包后的冻结态 (PyInstaller / Nuitka) 或设置 MATDAO_STRICT_GUARD=1 时强制拦截，
  方便本地开发测试，同时保护分发后的 .exe 不被动态调试与注入分析。
"""
import ctypes
import os
import subprocess
import sys


_BAD_ENV_KEYS = (
    "PYTHONINSPECT",
    "PYTHONBREAKPOINT",
    "DYLD_INSERT_LIBRARIES",
    "LD_PRELOAD",
)

_BAD_PROCS_WIN = (
    "x64dbg.exe",
    "x32dbg.exe",
    "ollydbg.exe",
    "ida.exe",
    "ida64.exe",
    "cheatengine-x86_64.exe",
    "httpdebuggerui.exe",
    "fiddler.exe",
    "charles.exe",
    "wireshark.exe",
    "processhacker.exe",
)


def is_protected_runtime() -> bool:
    """是否为需要启用强保护的分发运行态"""
    return bool(
        getattr(sys, "frozen", False)
        or "__compiled__" in globals()
        or os.environ.get("MATDAO_STRICT_GUARD") == "1"
    )


def _check_python_tracer() -> str | None:
    if sys.gettrace() is not None:
        return "检测到 Python 调试器跟踪 (sys.gettrace)"
    # Python 3.12+ sys.monitoring
    mon = getattr(sys, "monitoring", None)
    if mon is not None:
        try:
            for tool_id in range(6):
                if mon.get_tool(tool_id) is not None:
                    return f"检测到字节码监控工具 (tool_id={tool_id})"
        except Exception:
            pass
    return None


def _check_env_injection() -> str | None:
    for k in _BAD_ENV_KEYS:
        if os.environ.get(k):
            return f"检测到异常注入环境变量 ({k})"
    return None


def _check_windows_debugger() -> str | None:
    if sys.platform != "win32":
        return None
    try:
        k32 = ctypes.windll.kernel32
        if k32.IsDebuggerPresent():
            return "检测到原生调试器 (IsDebuggerPresent)"
        remote = ctypes.c_bool(False)
        k32.CheckRemoteDebuggerPresent(k32.GetCurrentProcess(), ctypes.byref(remote))
        if remote.value:
            return "检测到远程调试器 (CheckRemoteDebuggerPresent)"
    except Exception:
        pass
    return None


def _check_suspicious_processes() -> str | None:
    if sys.platform != "win32":
        return None
    try:
        out = subprocess.check_output(
            ["tasklist", "/NH", "/FO", "CSV"],
            stderr=subprocess.DEVNULL,
            creationflags=0x08000000,  # CREATE_NO_WINDOW
            timeout=2,
        ).decode("mbcs", errors="ignore").lower()
        for pname in _BAD_PROCS_WIN:
            if f'"{pname}"' in out:
                return f"检测到受限分析工具正在运行 ({pname})"
    except Exception:
        pass
    return None


def check_runtime_security(force: bool = False, fast: bool = False) -> tuple[bool, str]:
    """
    执行运行时安全检查。
    fast=True 时跳过耗时的外部 tasklist 进程扫描，避免阻塞 asyncio 心跳。
    """
    if not force and not is_protected_runtime():
        return True, "dev-mode"

    checks = (
        _check_python_tracer,
        _check_env_injection,
        _check_windows_debugger,
    ) if fast else (
        _check_python_tracer,
        _check_env_injection,
        _check_windows_debugger,
        _check_suspicious_processes,
    )
    for fn in checks:
        reason = fn()
        if reason:
            return False, reason
    return True, "ok"


def enforce_or_exit():
    """在冻结发布态下，若检测到调试/分析环境则立即退出"""
    ok, reason = check_runtime_security()
    if not ok:
        os._exit(1)
