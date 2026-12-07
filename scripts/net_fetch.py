#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""net_fetch.py — 所有联网请求的唯一入口：节流 + 重试 + 源健康。

为什么要有这一层
----------------
采集线现在有公告、定期报告、调研、问询、财务、一致预期、价格、PDF 八类请求，
原来每个适配器各自 `urllib.urlopen`：没有间隔、没有重试、失败只打一行 warning，
下一次还会用同样的方式再打一次。上游一限频，表现是“某些公司偶尔少几条”，
而不是一个明确的错误——这比直接失败更难查。

这一层只做四件事，且**不碰业务判断**：

1. **统一入口**：`fetch()`，GET/POST 都在这里；
2. **按 host 节流**：默认 0.4 秒最小间隔，巨潮/东财研报更慢；
3. **瞬态重试**：429/5xx/超时/连接中断退避重试，4xx 永久错误不重试；
4. **源健康落库**：成功/失败/连续失败/延迟写 `source_health`，用
   `prospect_db.py source-health` 查看。

设计边界
--------
- 只用标准库；不引入 requests。
- 不在这里解析业务 JSON，也不写业务表。
- 健康记录失败不影响请求本身：库忙/表坏了只跳过记录。
- `fetch` 返回 `Result`（body/status/headers/final_url），适配器拿 `.body` 即可。
"""

from __future__ import annotations

import gzip
import http.client
import socket
import sqlite3
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

DEFAULT_TIMEOUT = 30.0
DEFAULT_RETRIES = 2
DEFAULT_MIN_INTERVAL = 0.4
DEFAULT_BACKOFF = 0.8
MAX_BACKOFF = 30.0

TRANSIENT_STATUS = frozenset({429, 500, 502, 503, 504})

#: 不同站点的默认最小间隔（秒）。宁可慢一点，也不要被整段掐连接。
HOST_INTERVALS = {
    "www.cninfo.com.cn": 0.6,
    "static.cninfo.com.cn": 0.5,
    "emweb.securities.eastmoney.com": 0.5,
    "reportapi.eastmoney.com": 0.6,
    "np-anotice-stock.eastmoney.com": 0.4,
    "pdf.dfcfw.com": 0.3,
}

#: host → 人读的来源名。适配器显式传 source 时以显式值为准。
SOURCE_BY_HOST = {
    "np-anotice-stock.eastmoney.com": "东财公告",
    "www.cninfo.com.cn": "巨潮",
    "static.cninfo.com.cn": "巨潮PDF",
    "hq.sinajs.cn": "新浪行情",
    "push2.eastmoney.com": "东财行情",
    "push2his.eastmoney.com": "东财行情",
    "emweb.securities.eastmoney.com": "东财F10",
    "reportapi.eastmoney.com": "东财研报",
    "pdf.dfcfw.com": "东财PDF",
    "datacenter.eastmoney.com": "东财数据中心",
    "datacenter-web.eastmoney.com": "东财数据中心",
}

HEALTH_SCHEMA = """
CREATE TABLE IF NOT EXISTS source_health (
    source          TEXT NOT NULL,
    host            TEXT NOT NULL,
    ok              INTEGER NOT NULL DEFAULT 0,
    attempts        INTEGER NOT NULL DEFAULT 0,
    last_status     INTEGER,
    last_error      TEXT,
    last_ok_at      TEXT,
    last_fail_at    TEXT,
    consecutive_fail INTEGER NOT NULL DEFAULT 0,
    total_ok        INTEGER NOT NULL DEFAULT 0,
    total_fail      INTEGER NOT NULL DEFAULT 0,
    avg_ms          REAL,
    updated_at      TEXT,
    UNIQUE(source, host)
);
"""


class FetchError(RuntimeError):
    """网络请求最终失败。`transient` 表示“再试可能好”，不是“源永久坏了”。"""

    def __init__(self, message, *, url="", status=None, transient=False, attempts=1):
        super().__init__(message)
        self.url = url
        self.status = status
        self.transient = transient
        self.attempts = attempts


@dataclass
class Result:
    url: str
    final_url: str
    status: int
    body: bytes
    headers: object
    elapsed_ms: float
    attempts: int

    def text(self, encoding="utf-8", errors="replace"):
        return self.body.decode(encoding, errors)


@dataclass
class _HostState:
    next_at: float = 0.0


def _now_text():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _host_of(url):
    try:
        return (urllib.parse.urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def _source_of(host):
    return SOURCE_BY_HOST.get(host, host or "未知")


def _header(headers, name, default=None):
    if headers is None:
        return default
    try:
        return headers.get(name, default)
    except AttributeError:
        return default


def _retry_after(headers):
    raw = _header(headers, "Retry-After")
    if not raw:
        return 0.0
    try:
        return max(0.0, float(str(raw).strip()))
    except (TypeError, ValueError):
        return 0.0


def _decode_body(raw, headers):
    enc = (_header(headers, "Content-Encoding") or "").lower()
    if "gzip" in enc:
        try:
            return gzip.decompress(raw)
        except OSError:
            return raw
    return raw


class Fetcher:
    """一个进程一个实例即可；`configure()` 会替换全局默认实例。"""

    def __init__(self, conn=None, *, min_interval=DEFAULT_MIN_INTERVAL,
                 retries=DEFAULT_RETRIES, timeout=DEFAULT_TIMEOUT,
                 backoff=DEFAULT_BACKOFF, health=True, insecure=False,
                 opener=None, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic):
        self.conn = conn
        self.min_interval = max(0.0, float(min_interval))
        self.retries = max(0, min(5, int(retries)))
        self.timeout = max(1.0, float(timeout))
        self.backoff = max(0.0, float(backoff))
        self.health = health
        self.insecure = insecure
        self._opener = opener or urllib.request.urlopen
        self._sleep = sleep
        self._clock = clock
        self._lock = threading.Lock()
        self._hosts = {}
        self._health_ready = False
        self._ctx_cache = None

    # ---- 基础设施 ----

    def _context(self):
        if not self.insecure:
            return None
        if self._ctx_cache is None:
            c = ssl.create_default_context()
            c.check_hostname = False
            c.verify_mode = ssl.CERT_NONE
            self._ctx_cache = c
        return self._ctx_cache

    def _interval(self, host):
        base = HOST_INTERVALS.get(host, self.min_interval)
        return max(self.min_interval, base)

    def _wait_turn(self, host):
        """按 host 串行，保证最小间隔。睡眠在锁外，避免阻塞其他 host。"""
        with self._lock:
            now = self._clock()
            due = max(self._hosts.get(host, _HostState()).next_at, now)
            st = self._hosts.setdefault(host, _HostState())
            st.next_at = due + self._interval(host)
        if due > now:
            self._sleep(due - now)

    def _cooldown(self, host, seconds):
        if seconds <= 0:
            return
        with self._lock:
            st = self._hosts.setdefault(host, _HostState())
            st.next_at = max(st.next_at, self._clock() + seconds)

    # ---- 源健康 ----

    def _ensure_health(self):
        if not self.health or self.conn is None or self._health_ready:
            return
        try:
            self.conn.executescript(HEALTH_SCHEMA)
            self.conn.commit()
            self._health_ready = True
        except sqlite3.Error:
            self._health_ready = False

    def _record(self, *, source, host, ok, attempts, status=None,
                error=None, elapsed_ms=None):
        if not self.health or self.conn is None:
            return
        self._ensure_health()
        try:
            old = self.conn.execute(
                "SELECT total_ok,total_fail,avg_ms,last_fail_at,consecutive_fail "
                "FROM source_health WHERE source=? AND host=?", (source, host)
            ).fetchone()
            old_ok = int(old[0] or 0) if old else 0
            old_fail = int(old[1] or 0) if old else 0
            old_avg = old[2] if old else None
            old_fail_at = old[3] if old else None
            old_consec = int(old[4] or 0) if old else 0
            now = _now_text()
            if ok:
                total_ok = old_ok + 1
                avg = ((float(old_avg or 0) * old_ok + float(elapsed_ms or 0)) / total_ok
                       if total_ok else (elapsed_ms or 0))
                self.conn.execute(
                    """INSERT INTO source_health
                       (source,host,ok,attempts,last_status,last_error,last_ok_at,
                        last_fail_at,consecutive_fail,total_ok,total_fail,avg_ms,updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(source,host) DO UPDATE SET
                         ok=1, attempts=excluded.attempts,
                         last_status=excluded.last_status,
                         last_error=COALESCE(excluded.last_error, source_health.last_error),
                         last_ok_at=excluded.last_ok_at,
                         consecutive_fail=0, total_ok=excluded.total_ok,
                         avg_ms=excluded.avg_ms, updated_at=excluded.updated_at""",
                    (source, host, 1, attempts, status, None, now, old_fail_at,
                     0, total_ok, old_fail, round(avg, 1), now))
            else:
                total_fail = old_fail + 1
                self.conn.execute(
                    """INSERT INTO source_health
                       (source,host,ok,attempts,last_status,last_error,last_ok_at,
                        last_fail_at,consecutive_fail,total_ok,total_fail,avg_ms,updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(source,host) DO UPDATE SET
                         ok=0, attempts=excluded.attempts,
                         last_status=excluded.last_status,
                         last_error=excluded.last_error,
                         last_fail_at=excluded.last_fail_at,
                         consecutive_fail=source_health.consecutive_fail+1,
                         total_fail=excluded.total_fail,
                         updated_at=excluded.updated_at""",
                    (source, host, 0, attempts, status, (error or "")[:300], None,
                     now, old_consec + 1, old_ok, total_fail,
                     old_avg, now))
            self.conn.commit()
        except sqlite3.Error:
            # 健康记录是旁路，不能因为它失败而让采集失败
            pass

    # ---- 主入口 ----

    def fetch(self, url, *, method="GET", data=None, headers=None,
              timeout=None, source="", retries=None, insecure=None):
        host = _host_of(url)
        src = source or _source_of(host)
        max_attempts = (self.retries if retries is None else max(0, int(retries))) + 1
        timeout = self.timeout if timeout is None else max(1.0, float(timeout))
        hdrs = {"User-Agent": UA, "Accept": "*/*",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}
        hdrs.update(headers or {})
        ctx = self._context() if insecure is None else (
            self._context() if insecure else None)
        last_error = ""
        last_status = None

        for attempt in range(1, max_attempts + 1):
            self._wait_turn(host)
            t0 = self._clock()
            try:
                req = urllib.request.Request(url, data=data, headers=hdrs,
                                             method=method)
                resp = self._opener(req, timeout=timeout, context=ctx)
                status = int(getattr(resp, "status", None)
                             or getattr(resp, "code", 200) or 200)
                raw = resp.read()
                hdrs_resp = getattr(resp, "headers", None)
                body = _decode_body(raw, hdrs_resp)
                final = resp.geturl() if hasattr(resp, "geturl") else url
                elapsed = (self._clock() - t0) * 1000.0
                try:
                    resp.close()
                except Exception:  # noqa: BLE001
                    pass
                self._record(source=src, host=host, ok=True, attempts=attempt,
                             status=status, elapsed_ms=elapsed)
                return Result(url=url, final_url=final, status=status, body=body,
                              headers=hdrs_resp, elapsed_ms=elapsed,
                              attempts=attempt)
            except urllib.error.HTTPError as e:
                last_status = e.code
                last_error = f"HTTP {e.code} {e.reason}"
                transient = e.code in TRANSIENT_STATUS
                if transient and attempt < max_attempts:
                    delay = min(MAX_BACKOFF, self.backoff * (2 ** (attempt - 1)))
                    delay = max(delay, min(MAX_BACKOFF, _retry_after(e.headers)))
                    self._cooldown(host, delay)
                    self._sleep(delay)
                    continue
                self._record(source=src, host=host, ok=False, attempts=attempt,
                             status=e.code, error=last_error)
                raise FetchError(last_error, url=url, status=e.code,
                                 transient=transient, attempts=attempt) from e
            except (urllib.error.URLError, http.client.HTTPException, OSError,
                    socket.timeout, ssl.SSLError) as e:
                last_error = f"{type(e).__name__}: {e}"
                if attempt < max_attempts:
                    delay = min(MAX_BACKOFF, self.backoff * (2 ** (attempt - 1)))
                    self._cooldown(host, delay)
                    self._sleep(delay)
                    continue
                self._record(source=src, host=host, ok=False, attempts=attempt,
                             error=last_error)
                raise FetchError(last_error, url=url, transient=True,
                                 attempts=attempt) from e

        # 理论不可达；保底给一个明确错误
        self._record(source=src, host=host, ok=False, attempts=max_attempts,
                     status=last_status, error=last_error or "未知网络错误")
        raise FetchError(last_error or "未知网络错误", url=url,
                         transient=True, attempts=max_attempts)


_DEFAULT = Fetcher()


def configure(conn=None, **kwargs):
    """配置全局默认实例。collect / ingest 在拿到数据库连接后调用。"""
    global _DEFAULT
    if conn is not None:
        _DEFAULT.conn = conn
        _DEFAULT._health_ready = False
    for key in ("min_interval", "retries", "timeout", "backoff", "health", "insecure"):
        if key in kwargs and kwargs[key] is not None:
            setattr(_DEFAULT, key, kwargs[key])
    if kwargs.get("insecure") is not None:
        _DEFAULT._ctx_cache = None
    return _DEFAULT


def fetch(url, **kwargs):
    """统一入口。返回 `Result`；失败抛 `FetchError`。"""
    return _DEFAULT.fetch(url, **kwargs)


def get(url, **kwargs):
    """只要 body 的快捷方式，给不关心 headers 的适配器用。"""
    return _DEFAULT.fetch(url, **kwargs).body


__all__ = ["Fetcher", "FetchError", "Result", "configure", "fetch", "get",
           "DEFAULT_TIMEOUT", "DEFAULT_RETRIES", "DEFAULT_MIN_INTERVAL",
           "HEALTH_SCHEMA", "SOURCE_BY_HOST"]
