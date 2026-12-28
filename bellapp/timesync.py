# -*- coding: utf-8 -*-
"""校时算法（纯函数，便于单测）

- compute_offset_ms：NTP 式偏移估计
- summarize：多次采样 → 剔除高 RTT → 中位数 + 误差估计
- estimate_drift：由校准历史估算漂移速率（秒/天）
- level：偏差分级（ok / warn / danger）
"""
import datetime

MAX_OFFSET_MS = 7 * 24 * 3600 * 1000   # 单次校准上限 ±7 天，超过视为异常输入
WARN_OFFSET_MS = 60 * 1000             # 偏差 > 60 秒：强警告
DANGER_OFFSET_MS = 5 * 60 * 1000       # 偏差 > 5 分钟：要求二次确认
CRITICAL_WINDOW_SEC = 5.0              # 距下一任务 ≤5 秒时推迟应用
MIN_OFFSET_MS = 1                      # 小于 1ms 的偏移视为噪声，不写入


def compute_offset_ms(t0_ms, t1_ms, t2_ms):
    """NTP 式偏移估计：offset = t1 - (t0 + t2) / 2（服务器 - 客户端）"""
    return float(t1_ms) - (float(t0_ms) + float(t2_ms)) / 2.0


def browser_new_offset_ms(client_mid_ms, app_ms, current_offset_ms):
    """浏览器端校准换算：应设置的「绝对偏移」（毫秒）。

    client_mid_ms : 设备时钟在 t0/t2 的中点（UTC epoch ms）
    app_ms        : 服务器返回的应用时钟（= 系统时间 + 当前偏移）
    current_offset_ms : 服务器当前偏移
    delta = client_mid - app_ms（正 = 服务器慢，需要往前调）
    new_offset = current_offset + delta = client_mid - 服务器系统时间

    注意方向：旧实现用 (server - client) 直接当偏移，服务器慢时反而把时间调得更慢。
    """
    return float(current_offset_ms) + (float(client_mid_ms) - float(app_ms))


def _median(values):
    vals = sorted(float(v) for v in values)
    n = len(vals)
    if n == 0:
        return 0.0
    mid = n // 2
    if n % 2:
        return vals[mid]
    return (vals[mid - 1] + vals[mid]) / 2.0


def summarize(samples, drop=2):
    """汇总多次采样 → dict(offset_ms, rtt_ms, est_err_ms, used, samples) 或 None

    samples: [{"offset_ms": float, "rtt_ms": float}, ...]
    规则：按 RTT 升序，丢掉最慢的 drop 个（样本数不足 3 时不丢），
          剩余取 offset 中位数；est_err = max(剩余离散度/2, 最小 RTT/2, 0.5ms)。
    """
    usable = [s for s in samples
              if s.get("offset_ms") is not None and s.get("rtt_ms") is not None]
    if not usable:
        return None
    usable = sorted(usable, key=lambda s: s["rtt_ms"])
    if len(usable) > drop + 1:
        kept = usable[:len(usable) - drop]
    else:
        kept = usable
    offsets = [float(s["offset_ms"]) for s in kept]
    rtts = [float(s["rtt_ms"]) for s in kept]
    spread = (max(offsets) - min(offsets)) / 2.0 if len(offsets) > 1 else 0.0
    err = max(spread, min(rtts) / 2.0, 0.5)
    return {
        "offset_ms": _median(offsets),
        "rtt_ms": _median(rtts),
        "est_err_ms": err,
        "used": len(kept),
        "samples": len(usable),
    }


def level(offset_ms):
    """偏差分级：ok / warn / danger"""
    a = abs(float(offset_ms))
    if a >= DANGER_OFFSET_MS:
        return "danger"
    if a >= WARN_OFFSET_MS:
        return "warn"
    return "ok"


def estimate_drift(history):
    """由校准历史估算漂移速率（秒/天）。

    history: 按时间升序的 [{"ts": "YYYY-MM-DD HH:MM:SS", "offset_ms": int}, ...]
    返回 {"sec_per_day": float, "days": float, "from": ts, "to": ts} 或 None
    """
    rows = [r for r in history if r.get("ts") and r.get("offset_ms") is not None]
    if len(rows) < 2:
        return None
    rows = sorted(rows, key=lambda r: r["ts"])
    first, last = rows[0], rows[-1]
    try:
        t0 = datetime.datetime.strptime(first["ts"], "%Y-%m-%d %H:%M:%S")
        t1 = datetime.datetime.strptime(last["ts"], "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return None
    days = (t1 - t0).total_seconds() / 86400.0
    if days < 0.05:
        return None
    delta = (float(last["offset_ms"]) - float(first["offset_ms"])) / 1000.0
    return {"sec_per_day": delta / days, "days": days,
            "from": first["ts"], "to": last["ts"]}


def days_until_warn(offset_ms, drift):
    """按当前漂移速率，还有多少天会超过 WARN 阈值；无法估算返回 None"""
    if not drift or abs(drift.get("sec_per_day") or 0) < 1e-6:
        return None
    rate = abs(float(drift["sec_per_day"])) * 1000.0   # ms / day
    cur = abs(float(offset_ms))
    remain = WARN_OFFSET_MS - cur
    if remain <= 0:
        return 0.0
    return remain / rate
