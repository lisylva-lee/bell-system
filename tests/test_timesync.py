# -*- coding: utf-8 -*-
"""校时：算法 / 时钟偏移持久化 / 时间回拨防重 / 迁移 v4。"""
import sys
import json
import shutil
import tempfile
import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bellapp import paths, clock, timesync          # noqa: E402
from bellapp.storage import Database                # noqa: E402
from bellapp.player import AudioPlayer              # noqa: E402
from bellapp.scheduler import Scheduler             # noqa: E402


def _tmp():
    return Path(tempfile.mkdtemp(prefix="belltime_"))


def test_compute_offset_basic():
    # t0=1000, t2=1100（RTT=100），服务器 t1=1200 → 偏移 = 1200 - 1050 = 150
    assert timesync.compute_offset_ms(1000, 1200, 1100) == 150.0
    # 对称时 RTT 不影响：t0=1000, t2=1200, t1=1100 → 0
    assert timesync.compute_offset_ms(1000, 1100, 1200) == 0.0


def test_summarize_drops_slow_samples_and_medians():
    samples = [
        {"offset_ms": 1000, "rtt_ms": 2},
        {"offset_ms": 1002, "rtt_ms": 3},
        {"offset_ms": 998, "rtt_ms": 1},
        {"offset_ms": 5000, "rtt_ms": 300},     # 慢样本，应被丢掉
        {"offset_ms": 4000, "rtt_ms": 250},     # 慢样本，应被丢掉
    ]
    out = timesync.summarize(samples)
    assert out["used"] == 3 and out["samples"] == 5
    assert out["offset_ms"] == 1000.0, out
    assert out["rtt_ms"] == 2.0, out
    assert out["est_err_ms"] >= 1.0, out


def test_summarize_small_sample_set():
    out = timesync.summarize([{"offset_ms": 10, "rtt_ms": 4},
                              {"offset_ms": 12, "rtt_ms": 6}])
    assert out["used"] == 2
    assert out["offset_ms"] == 11.0


def test_summarize_empty():
    assert timesync.summarize([]) is None


def test_browser_offset_direction():
    """回归：服务器慢 10 秒时，新偏移必须把应用时钟往前调（旧实现符号写反，越校越慢）"""
    # 服务器系统时间 100000，当前偏移 0，设备时间 110000 → 应设置 +10000
    assert timesync.browser_new_offset_ms(110000, 100000, 0) == 10000.0
    # 已经偏移过 -10000（更慢）：应用时钟 90000，设备 110000 → 新偏移 = -10000 + 20000 = +10000
    assert timesync.browser_new_offset_ms(110000, 90000, -10000) == 10000.0
    # 设备比服务器慢 5 秒 → 应把应用时钟往回拨 -5000
    assert timesync.browser_new_offset_ms(95000, 100000, 0) == -5000.0
    # 已经校准到位：delta=0 → 偏移保持不变
    assert timesync.browser_new_offset_ms(100000, 100000, 1234) == 1234.0


def test_level_thresholds():
    assert timesync.level(0) == "ok"
    assert timesync.level(59_000) == "ok"
    assert timesync.level(60_000) == "warn"
    assert timesync.level(5 * 60 * 1000) == "danger"


def test_drift_estimate_and_days_until_warn():
    hist = [
        {"ts": "2026-12-01 00:00:00", "offset_ms": 0},
        {"ts": "2026-12-11 00:00:00", "offset_ms": 2000},   # 10 天漂 2 秒
    ]
    d = timesync.estimate_drift(hist)
    assert abs(d["sec_per_day"] - 0.2) < 1e-6, d
    days = timesync.days_until_warn(0, d)
    assert days is not None and abs(days - 300.0) < 1.0, days     # 60s / 0.2s per day
    assert timesync.estimate_drift(hist[:1]) is None


def test_clock_offset_persist_and_reset():
    d = _tmp()
    old_cfg = paths.CONFIG_PATH
    try:
        paths.CONFIG_PATH = d / "settings.json"
        clock.reload()
        assert clock.get_offset_ms() == 0
        clock.set_offset_ms(2500, "browser")
        assert clock.get_offset_ms() == 2500
        assert clock.get_source() == "browser"
        saved = json.loads(open(str(paths.CONFIG_PATH), encoding="utf-8").read())
        assert saved["time_offset_ms"] == 2500
        # 重新加载（模拟重启）
        clock.reload()
        assert clock.get_offset_ms() == 2500
        # 应用时钟 = 系统时间 + 偏移
        assert abs((clock.now() - datetime.datetime.now()).total_seconds() - 2.5) < 0.5
        clock.reset()
        assert clock.get_offset_ms() == 0
        assert clock.get_source() == "system"
    finally:
        paths.CONFIG_PATH = old_cfg
        clock.reload()
        shutil.rmtree(str(d), ignore_errors=True)


def test_fired_marks_block_rollback_duplicates():
    """时间回拨后同一时刻不再重复触发（V2.4 核心防重）"""
    d = _tmp()
    try:
        db = Database(d / "bell.db")
        sch = Scheduler(db, AudioPlayer())
        sch._calendar = {}
        sch._fired_marks = set()
        row = {"id": 1, "name": "t", "schedule_type": "daily", "time_str": "08:00:00",
               "week_days": "", "date_str": "", "enabled": 1,
               "audio_file": "x.mp3", "volume": 80, "play_count": 1}
        now = datetime.datetime(2026, 12, 28, 7, 0, 0)
        t, _s = sch._calculate_next(now, [row])
        assert t == datetime.datetime(2026, 12, 28, 8, 0), t

        # 模拟到点触发（暂停态，只记录不播放）
        sch.pause()
        sch._handle_due(row, 0.0, t)
        assert sch._already_fired(row, t) is True

        # 把时间往回拨：同一时刻再次成为"未来"，必须被挡住 → 顺延到次日
        t2, _s2 = sch._calculate_next(now, [row])
        assert t2 == datetime.datetime(2026, 12, 29, 8, 0), t2

        # 重新从库里加载标记（模拟进程重启）后依然防重
        sch._fired_marks = db.get_fired_marks()
        t3, _s3 = sch._calculate_next(now, [row])
        assert t3 == datetime.datetime(2026, 12, 29, 8, 0), t3
        db.close()
    finally:
        shutil.rmtree(str(d), ignore_errors=True)


def test_migration_v4_creates_tables():
    d = _tmp()
    try:
        db = Database(d / "bell.db")
        assert db.schema_version() == 4
        names = {r[0] for r in db.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert {"time_sync_log", "fired_marks"} <= names, names
        db.add_time_sync_log("browser", 1500, 2.0, 5, 1.0, "app", 1, "127.0.0.1", "")
        hist = db.get_time_sync_history(5)
        assert len(hist) == 1 and hist[0]["offset_ms"] == 1500
        db.close()
    finally:
        shutil.rmtree(str(d), ignore_errors=True)
