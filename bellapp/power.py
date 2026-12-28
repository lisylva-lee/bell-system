# -*- coding: utf-8 -*-
"""Windows 系统集成：开机自启 + 防休眠

V2.3 起「防止休眠」不再用 `powercfg -change` 永久改写系统电源策略
（旧实现只在取消勾选时改回 30 分钟，且不恢复电池/休眠设置，属于对用户系统的持久副作用），
改为 `SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)`：
只在**本进程存活期间**生效，程序退出/崩溃后系统自动恢复默认策略。
"""
import os
import sys
import time
import ctypes
import logging
import subprocess

logger = logging.getLogger("BellSystem.Power")

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002

_sleep_held = False


def set_prevent_sleep(enable: bool) -> bool:
    """启用/禁用"运行期间禁止系统休眠"。仅 Windows 生效，失败只记日志不抛异常。"""
    global _sleep_held
    if os.name != "nt":
        logger.info("非 Windows 平台，跳过防休眠设置")
        return False
    try:
        kernel32 = ctypes.windll.kernel32
        if enable:
            flags = ES_CONTINUOUS | ES_SYSTEM_REQUIRED
            if kernel32.SetThreadExecutionState(ctypes.c_uint(flags)):
                _sleep_held = True
                logger.info("已禁止系统休眠（仅本进程运行期间有效）")
                return True
            logger.warning("SetThreadExecutionState 调用失败")
            return False
        if kernel32.SetThreadExecutionState(ctypes.c_uint(ES_CONTINUOUS)):
            _sleep_held = False
            logger.info("已恢复系统默认休眠策略")
            return True
        return False
    except Exception as e:
        logger.warning("设置防休眠失败: %s", e)
        return False


def is_admin() -> bool:
    """当前进程是否以管理员身份运行"""
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _enable_privilege(name: str) -> bool:
    """为当前进程启用某个特权（如 SeSystemtimePrivilege）"""
    try:
        from ctypes import wintypes
        advapi32 = ctypes.windll.advapi32
        kernel32 = ctypes.windll.kernel32
        TOKEN_ADJUST_PRIVILEGES = 0x0020
        TOKEN_QUERY = 0x0008
        SE_PRIVILEGE_ENABLED = 0x00000002

        class LUID(ctypes.Structure):
            _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]

        class LUID_AND_ATTRIBUTES(ctypes.Structure):
            _fields_ = [("Luid", LUID), ("Attributes", wintypes.DWORD)]

        class TOKEN_PRIVILEGES(ctypes.Structure):
            _fields_ = [("PrivilegeCount", wintypes.DWORD),
                        ("Privileges", LUID_AND_ATTRIBUTES * 1)]

        token = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(),
                                         TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY,
                                         ctypes.byref(token)):
            return False
        try:
            luid = LUID()
            if not advapi32.LookupPrivilegeValueW(None, name, ctypes.byref(luid)):
                return False
            tp = TOKEN_PRIVILEGES()
            tp.PrivilegeCount = 1
            tp.Privileges[0].Luid = luid
            tp.Privileges[0].Attributes = SE_PRIVILEGE_ENABLED
            if not advapi32.AdjustTokenPrivileges(token, False, ctypes.byref(tp), 0, None, None):
                return False
            return ctypes.GetLastError() == 0
        finally:
            kernel32.CloseHandle(token)
    except Exception as e:
        logger.warning("启用特权 %s 失败: %s", name, e)
        return False


def set_system_time(dt):
    """把系统本地时间设为 dt（需要管理员 + SeSystemtimePrivilege）。

    返回 (ok, message)。这是**可选的高级模式**：默认校时只改应用内偏移，不动系统时钟。
    """
    if os.name != "nt":
        return False, "仅支持 Windows"
    if not is_admin():
        return False, "需要管理员权限（请以管理员身份运行本程序）"
    try:
        if not _enable_privilege("SeSystemtimePrivilege"):
            return False, "无法获取修改系统时间的权限（请以管理员身份运行本程序）"

        class SYSTEMTIME(ctypes.Structure):
            _fields_ = [("wYear", ctypes.c_ushort), ("wMonth", ctypes.c_ushort),
                        ("wDayOfWeek", ctypes.c_ushort), ("wDay", ctypes.c_ushort),
                        ("wHour", ctypes.c_ushort), ("wMinute", ctypes.c_ushort),
                        ("wSecond", ctypes.c_ushort), ("wMilliseconds", ctypes.c_ushort)]

        st = SYSTEMTIME(int(dt.year), int(dt.month), int((dt.weekday() + 1) % 7),
                        int(dt.day), int(dt.hour), int(dt.minute), int(dt.second),
                        int(dt.microsecond // 1000))
        ok = ctypes.windll.kernel32.SetLocalTime(ctypes.byref(st))
        if ok:
            return True, "系统时间已修改"
        return False, "SetLocalTime 失败（错误码 %s）" % ctypes.GetLastError()
    except Exception as e:
        return False, "修改系统时间失败: %s" % e


_w32_cache = {"at": 0.0, "data": None}


def w32time_status(max_age: float = 60.0) -> dict:
    """只读查询 Windows 时间服务状态（失败/非 Windows 返回 available=False）"""
    if os.name != "nt":
        return {"available": False, "reason": "非 Windows"}
    now = time.time()
    if _w32_cache["data"] is not None and now - _w32_cache["at"] < max_age:
        return _w32_cache["data"]
    data = {"available": False, "reason": ""}
    try:
        from .paths import SUBPROCESS_FLAGS
        out = subprocess.run(["w32tm", "/query", "/status"], capture_output=True,
                             timeout=5, creationflags=SUBPROCESS_FLAGS)
        text = (out.stdout or b"").decode("mbcs", "replace")
        if out.returncode != 0 or not text.strip():
            data["reason"] = "w32tm 不可用或时间服务未运行"
        else:
            fields = {}
            for line in text.splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    fields[k.strip().lower()] = v.strip()
            data.update({
                "available": True,
                "source": fields.get("source", ""),
                "last_sync": fields.get("last successful sync time", ""),
                "poll_interval": fields.get("poll interval", ""),
            })
    except Exception as e:
        data["reason"] = str(e)
    _w32_cache["at"] = now
    _w32_cache["data"] = data
    return data


def set_auto_start(enable: bool) -> bool:
    """开机自启（HKCU\\...\\Run），失败只记日志"""
    if os.name != "nt":
        return False
    try:
        import winreg
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                             r"Software\Microsoft\Windows\CurrentVersion\Run",
                             0, winreg.KEY_SET_VALUE)
        try:
            if enable:
                exe_path = sys.executable if getattr(sys, "frozen", False) else sys.argv[0]
                winreg.SetValueEx(key, "BellSystem", 0, winreg.REG_SZ, '"%s"' % exe_path)
                logger.info("已设置开机自启: %s", exe_path)
            else:
                try:
                    winreg.DeleteValue(key, "BellSystem")
                    logger.info("已取消开机自启")
                except FileNotFoundError:
                    pass
            return True
        finally:
            winreg.CloseKey(key)
    except Exception as e:
        logger.warning("设置开机自启失败: %s", e)
        return False
