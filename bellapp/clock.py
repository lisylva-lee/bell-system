# -*- coding: utf-8 -*-
"""可校准的应用时钟（V2.4）

调度器、界面、Web 接口统一通过 `clock.now()` 取「应用时间」：

    应用时间 = 系统时间 + offset_ms

默认 offset_ms=0（与之前行为完全一致）。**校时默认只改这个偏移，不动系统时钟**
（可选的高级模式才改系统时钟，见 power.set_system_time）。
"""
import time
import datetime
import threading
import logging

from . import settings

logger = logging.getLogger("BellSystem.Clock")

_lock = threading.RLock()
_offset_ms = 0
_source = "system"
_last_sync = ""
_loaded = False


def _load_locked():
    global _offset_ms, _source, _last_sync, _loaded
    if _loaded:
        return
    try:
        s = settings.load_settings()
        _offset_ms = int(s.get("time_offset_ms", 0) or 0)
        _source = str(s.get("time_sync_source", "system") or "system")
        _last_sync = str(s.get("time_sync_last_at", "") or "")
    except Exception:
        _offset_ms, _source, _last_sync = 0, "system", ""
    _loaded = True


def _ensure():
    if not _loaded:
        with _lock:
            _load_locked()


def reload():
    """重新从设置读取偏移（测试/外部改配置后调用）"""
    global _loaded
    with _lock:
        _loaded = False
    _ensure()


def now() -> datetime.datetime:
    """应用时间（本地 naive datetime）= 系统时间 + 偏移"""
    _ensure()
    with _lock:
        off = _offset_ms
    base = datetime.datetime.now()
    if off:
        base += datetime.timedelta(milliseconds=off)
    return base


def system_now_ms() -> int:
    """系统时间（不含偏移）的 UTC epoch 毫秒"""
    return int(time.time() * 1000)


def now_ms() -> int:
    """应用时间的 UTC epoch 毫秒"""
    _ensure()
    with _lock:
        off = _offset_ms
    return int(time.time() * 1000) + off


def get_offset_ms() -> int:
    _ensure()
    with _lock:
        return _offset_ms


def get_source() -> str:
    _ensure()
    with _lock:
        return _source


def get_last_sync() -> str:
    _ensure()
    with _lock:
        return _last_sync


def set_offset_ms(ms, source="browser", persist=True):
    """设置应用时钟偏移（毫秒）。返回实际生效的偏移。"""
    global _offset_ms, _source, _last_sync
    _ensure()
    ms = int(round(float(ms)))
    with _lock:
        _offset_ms = ms
        _source = source or "browser"
        _last_sync = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if persist:
            try:
                s = settings.load_settings()
                s["time_offset_ms"] = _offset_ms
                s["time_sync_source"] = _source
                s["time_sync_last_at"] = _last_sync
                settings.save_settings(s)
            except Exception as e:
                logger.warning("保存校时偏移失败: %s", e)
    return _offset_ms


def reset(persist=True):
    """撤销校准（偏移归零）"""
    return set_offset_ms(0, "system", persist)


def snapshot() -> dict:
    """给状态接口/界面用的快照"""
    _ensure()
    with _lock:
        return {"offset_ms": _offset_ms, "source": _source, "last_sync": _last_sync}
