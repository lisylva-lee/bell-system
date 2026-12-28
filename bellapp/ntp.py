# -*- coding: utf-8 -*-
"""最小 SNTP 客户端（纯标准库，UDP 123）

只用于「NTP 可选仲裁」：**只有用户显式点击才会发请求**，程序不会偷偷联网。
"""
import socket
import struct
import time
import logging

logger = logging.getLogger("BellSystem.NTP")

NTP_EPOCH_DELTA = 2208988800          # 1900-01-01 → 1970-01-01 的秒数
DEFAULT_SERVERS = ["ntp.aliyun.com", "time.windows.com", "pool.ntp.org"]


def query(server, timeout=1.5):
    """查询单个服务器，返回 (offset_ms, rtt_ms, stratum)；offset = 服务器 - 本机"""
    pkt = b"\x1b" + 47 * b"\0"
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    try:
        t0 = time.time()
        sock.sendto(pkt, (server, 123))
        data, _addr = sock.recvfrom(1024)
        t3 = time.time()
    finally:
        sock.close()
    if len(data) < 48:
        raise ValueError("NTP 响应长度不足")
    secs, frac = struct.unpack("!II", data[40:48])
    server_time = (secs - NTP_EPOCH_DELTA) + frac / 2.0 ** 32
    offset_ms = (server_time - (t0 + t3) / 2.0) * 1000.0
    rtt_ms = (t3 - t0) * 1000.0
    return offset_ms, rtt_ms, data[1]


def query_best(servers=None, timeout=1.5):
    """依次尝试多个服务器，返回第一个成功结果；全部失败抛出最后一个异常"""
    servers = servers or DEFAULT_SERVERS
    last_err = None
    for srv in servers:
        try:
            off, rtt, stratum = query(srv, timeout)
            return {"server": srv, "offset_ms": off, "rtt_ms": rtt, "stratum": stratum}
        except Exception as e:
            last_err = e
            logger.info("NTP %s 失败: %s", srv, e)
    raise last_err or RuntimeError("没有可用的 NTP 服务器")
