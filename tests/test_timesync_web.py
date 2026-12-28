# -*- coding: utf-8 -*-
"""校时 Web 接口：探测 / 应用 / 撤销 / 二次确认 / 权限降级 / 鉴权。"""
import sys
import json
import time
import shutil
import socket
import tempfile
import http.client
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bellapp import paths, clock                     # noqa: E402
from bellapp.storage import Database                 # noqa: E402
from bellapp.player import AudioPlayer               # noqa: E402
from bellapp.scheduler import Scheduler              # noqa: E402
from bellapp.web import api as W                     # noqa: E402
from bellapp import power                            # noqa: E402


def _free_port():
    for port in range(19200, 19300):
        try:
            s = socket.socket(); s.bind(("127.0.0.1", port)); s.close()
            return port
        except OSError:
            continue
    raise RuntimeError("没有空闲端口")


class Server(object):
    def __init__(self, token=""):
        self.dir = Path(tempfile.mkdtemp(prefix="belltimeweb_"))
        self.old_cfg = paths.CONFIG_PATH
        paths.CONFIG_PATH = self.dir / "settings.json"
        clock.reload()
        self.db = Database(self.dir / "bell.db")
        self.player = AudioPlayer()
        self.scheduler = Scheduler(self.db, self.player)
        W._auth_fail_map.clear()
        W._time_rl_map.clear()
        self.port = _free_port()
        self.srv = W.BellWebServer(self.db, self.player, self.scheduler,
                                   port=self.port, token=token, on_change=lambda: None)
        self.srv.start()
        time.sleep(0.3)

    def call(self, method, path, body=None, ctype="application/json", headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=6)
        h = {}
        if ctype:
            h["Content-Type"] = ctype
        if headers:
            h.update(headers)
        conn.request(method, path, body=body, headers=h)
        r = conn.getresponse()
        raw = r.read().decode("utf-8", "replace")
        conn.close()
        try:
            return r.status, json.loads(raw)
        except ValueError:
            return r.status, raw

    def close(self):
        self.srv.stop()
        self.db.close()
        paths.CONFIG_PATH = self.old_cfg
        clock.reload()
        shutil.rmtree(str(self.dir), ignore_errors=True)


def test_probe_and_status():
    s = Server("")
    try:
        st, body = s.call("POST", "/api/time/probe", json.dumps({"client_ms": 1}))
        assert st == 200 and "server_ms" in body, body
        assert abs(body["server_ms"] - int(time.time() * 1000)) < 5000
        st, body = s.call("GET", "/api/time/status")
        assert st == 200 and body["time"]["offset_ms"] == 0, body
        assert body["time"]["level"] == "ok"
        assert "can_set_system" in body["time"]
    finally:
        s.close()


def test_apply_app_offset_and_revert():
    s = Server("")
    try:
        st, body = s.call("POST", "/api/time/sync",
                          json.dumps({"offset_ms": 1500, "source": "browser",
                                      "apply": "app", "rtt_ms": 2, "samples": 5,
                                      "est_err_ms": 1}))
        assert st == 200, (st, body)
        assert clock.get_offset_ms() == 1500
        st, body = s.call("GET", "/api/status")
        assert body["status"]["time"]["offset_ms"] == 1500
        # 应用时钟应比系统时间快约 1.5 秒
        import datetime
        assert abs((clock.now() - datetime.datetime.now()).total_seconds() - 1.5) < 0.5
        st, body = s.call("POST", "/api/time/revert", "{}")
        assert st == 200 and body["offset_ms"] == 0
        assert clock.get_offset_ms() == 0
    finally:
        s.close()


def test_danger_offset_requires_confirm():
    s = Server("")
    try:
        st, body = s.call("POST", "/api/time/sync",
                          json.dumps({"offset_ms": 10 * 60 * 1000, "apply": "app"}))
        assert st == 409, (st, body)
        assert clock.get_offset_ms() == 0
        st, body = s.call("POST", "/api/time/sync",
                          json.dumps({"offset_ms": 10 * 60 * 1000, "apply": "app",
                                      "confirm": True}))
        assert st == 200, (st, body)
    finally:
        clock.reset(persist=False)
        s.close()


def test_absurd_offset_rejected():
    s = Server("")
    try:
        st, body = s.call("POST", "/api/time/sync",
                          json.dumps({"offset_ms": 30 * 24 * 3600 * 1000, "apply": "app"}))
        assert st == 400, (st, body)
    finally:
        s.close()


def test_system_apply_without_admin_falls_back_cleanly():
    s = Server("")
    old = power.set_system_time
    power.set_system_time = lambda dt: (False, "需要管理员权限（测试模拟）")
    try:
        st, body = s.call("POST", "/api/time/sync",
                          json.dumps({"offset_ms": 1500, "apply": "system"}))
        assert st == 403, (st, body)
        assert "管理员" in body["error"], body
        assert clock.get_offset_ms() == 0, "系统级失败时不应偷偷改应用偏移"
    finally:
        power.set_system_time = old
        s.close()


def test_preview_does_not_apply():
    s = Server("")
    try:
        st, body = s.call("POST", "/api/time/sync",
                          json.dumps({"offset_ms": 999, "apply": "preview"}))
        assert st == 200 and body.get("preview") is True
        assert clock.get_offset_ms() == 0
    finally:
        s.close()


def test_time_endpoints_require_token_and_json():
    s = Server("test-token-abc123")
    try:
        st, _ = s.call("GET", "/api/time/status")
        assert st == 401, st
        st, _ = s.call("GET", "/api/time/status", headers={"X-Auth-Token": "test-token-abc123"})
        assert st == 200, st
        st, _ = s.call("POST", "/api/time/probe", "{}", ctype="text/plain")
        assert st == 415, st
    finally:
        s.close()


def test_calibrating_slow_server_moves_clock_forward():
    """端到端符号回归：服务器慢 10 秒时，用设备时间校准后应用时钟应≈设备时间（不是更慢）"""
    s = Server("")
    try:
        clock.set_offset_ms(-10000, "manual")          # 模拟"服务器慢了 10 秒"
        skew = 10000                                   # 设备时间比服务器系统时间快 10 秒
        t0 = int(time.time() * 1000) + skew
        st, p = s.call("POST", "/api/time/probe", json.dumps({"client_ms": t0}))
        assert st == 200, (st, p)
        t2 = int(time.time() * 1000) + skew
        # 应用时钟 = 系统 - 10s；设备 = 系统 + 10s → 剩余偏差 delta ≈ 20s
        delta = (t0 + t2) / 2.0 - p["app_ms"]          # 正 = 服务器慢
        new_off = p["offset_ms"] + delta               # -10000 + 20000 = +10000
        assert abs(delta - 20000) < 800, delta
        assert abs(new_off - 10000) < 800, new_off     # 旧实现会是 -10000 左右
        st, r = s.call("POST", "/api/time/sync", json.dumps({
            "offset_ms": new_off, "source": "browser", "apply": "app"}))
        assert st == 200, (st, r)
        app_now = clock.now_ms()
        assert abs(app_now - (int(time.time() * 1000) + skew)) < 800, (app_now, skew)
    finally:
        clock.reset(persist=False)
        s.close()


def test_history_endpoint():
    s = Server("")
    try:
        s.call("POST", "/api/time/sync", json.dumps({"offset_ms": 1200, "apply": "app"}))
        st, body = s.call("GET", "/api/time/history?limit=5")
        assert st == 200 and len(body["history"]) == 1, body
        assert body["history"][0]["offset_ms"] == 1200
    finally:
        clock.reset(persist=False)
        s.close()
