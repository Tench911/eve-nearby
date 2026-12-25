#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
EVE 附近市场 / 公开合同 查询 网页服务（只用 Python 标准库，无需安装任何依赖）

启动：
    python eve_web.py                      # 默认 http://127.0.0.1:8765（仅本机）
    python eve_web.py --host 0.0.0.0 --port 8765   # 局域网/公网可访问（多用户在线）
    python eve_web.py --port 9000 --open   # 指定端口并自动打开浏览器

功能：
  * 附近查询：星门跳数 / 旗舰光年两种半径，市场卖单 + 公开合同，整包估值与捡漏
  * 捡漏专区：全宇宙公开合同索引，按舰船类型（基础跳跃距离）+ 跳跃引擎校准等级筛选，
    合同内容 / 价格 / 跳数 / 光年，并高亮「几折」
  * 合同成交记录：记录已下架/过期合同，可按物品查历史成交价（数据来自本工具定时快照）
  * 物品模糊搜索：本地物品索引（中英文名），支持子串 / 简写匹配
  * 多用户：EVE SSO 登录（设置环境变量 EVE_CLIENT_ID / EVE_CLIENT_SECRET 启用），
    每个角色有自己的关注物品列表；未配置登录时用浏览器匿名会话，同样可用
"""
import argparse
import base64
import json
import os
import secrets
import sqlite3
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import eve_deals as deals
import eve_nearby as core

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(BASE_DIR, "web")
MAX_JOBS = 30

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}

# ---------- EVE SSO 配置（环境变量） ----------
EVE_CLIENT_ID = os.environ.get("EVE_CLIENT_ID", "").strip()
EVE_CLIENT_SECRET = os.environ.get("EVE_CLIENT_SECRET", "").strip()
EVE_CALLBACK_URL = os.environ.get("EVE_CALLBACK_URL", "").strip()
EVE_SCOPE = os.environ.get("EVE_SCOPE", "").strip()  # 留空 = 仅基础登录（EVE SSO 默认 publicData）
SSO_AUTHORIZE = "https://login.eveonline.com/v2/oauth/authorize"
SSO_TOKEN = "https://login.eveonline.com/v2/oauth/token"
SESSION_DAYS = 90

SOCIAL_DB = os.path.join(core.CACHE_DIR, "sessions.db")

_jobs = {}
_jobs_lock = threading.Lock()
_scan_lock = threading.Lock()   # 附近查询任务互斥
_sync_lock = threading.Lock()   # 全宇宙同步互斥（同步期间仍可查市场/捡漏/成交记录）
_uni = None
_uni_lock = threading.Lock()


def auth_enabled():
    return bool(EVE_CLIENT_ID and EVE_CLIENT_SECRET)


def get_universe():
    """懒加载静态星图（首次会自动下载）。"""
    global _uni
    with _uni_lock:
        if _uni is None:
            core.ensure_static_data()
            _uni = core.Universe()
        return _uni


# ---------- 用户会话 / 关注列表（SQLite） ----------

SOCIAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
  sid TEXT PRIMARY KEY,
  user_key TEXT NOT NULL,
  character_id INTEGER,
  character_name TEXT,
  created REAL,
  expires REAL
);
CREATE TABLE IF NOT EXISTS watchlist (
  user_key TEXT NOT NULL,
  type_id INTEGER NOT NULL,
  name TEXT,
  added_at REAL,
  PRIMARY KEY (user_key, type_id)
);
CREATE TABLE IF NOT EXISTS sso_states (
  state TEXT PRIMARY KEY,
  ts REAL
);
"""


def social_conn():
    os.makedirs(core.CACHE_DIR, exist_ok=True)
    conn = sqlite3.connect(SOCIAL_DB, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.executescript(SOCIAL_SCHEMA)
    return conn


def create_session():
    sid = secrets.token_urlsafe(24)
    now = time.time()
    conn = social_conn()
    conn.execute("INSERT INTO sessions (sid, user_key, created, expires) VALUES (?,?,?,?)",
                 (sid, "anon:" + sid, now, now + SESSION_DAYS * 86400))
    conn.commit()
    conn.close()
    return {"sid": sid, "user_key": "anon:" + sid, "character_id": None, "character_name": None}


def load_session(sid):
    if not sid:
        return None
    conn = social_conn()
    row = conn.execute("SELECT * FROM sessions WHERE sid=? AND expires>?", (sid, time.time())).fetchone()
    conn.close()
    if not row:
        return None
    return {"sid": row["sid"], "user_key": row["user_key"],
            "character_id": row["character_id"], "character_name": row["character_name"]}


def watchlist_items(user_key):
    conn = social_conn()
    rows = conn.execute("SELECT type_id, name, added_at FROM watchlist WHERE user_key=? ORDER BY added_at DESC",
                        (user_key,)).fetchall()
    conn.close()
    return [{"type_id": r["type_id"], "name": r["name"], "added_at": r["added_at"]} for r in rows]


def watchlist_add(user_key, type_id, name):
    conn = social_conn()
    conn.execute("INSERT OR REPLACE INTO watchlist (user_key, type_id, name, added_at) VALUES (?,?,?,?)",
                 (user_key, int(type_id), name, time.time()))
    conn.commit()
    conn.close()


def watchlist_remove(user_key, type_id):
    conn = social_conn()
    conn.execute("DELETE FROM watchlist WHERE user_key=? AND type_id=?", (user_key, int(type_id)))
    conn.commit()
    conn.close()


def _sso_exchange(code):
    """用授权码换 access_token，并解析 JWT 载荷拿到角色 ID / 名字。"""
    basic = base64.b64encode(f"{EVE_CLIENT_ID}:{EVE_CLIENT_SECRET}".encode()).decode()
    body = urllib.parse.urlencode({"grant_type": "authorization_code", "code": code}).encode()
    req = urllib.request.Request(SSO_TOKEN, data=body, headers={
        "Authorization": "Basic " + basic,
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": core.UA,
        "Accept": "application/json",
    })
    with urllib.request.urlopen(req, timeout=20) as r:
        tok = json.load(r)
    at = tok.get("access_token") or ""
    if not at:
        raise RuntimeError("登录失败：未拿到访问令牌")
    try:
        payload = at.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        info = json.loads(base64.urlsafe_b64decode(payload).decode("utf-8"))
    except Exception:
        info = {}
    sub = info.get("sub") or ""
    cid = None
    if sub.startswith("CHARACTER:EVE:"):
        try:
            cid = int(sub.split(":")[-1])
        except ValueError:
            cid = None
    name = info.get("name") or ""
    return cid, name


# ---------- 通用 ----------

def origin_info(uni, system_id):
    sid = uni.systems[system_id]
    return {
        "system_id": system_id,
        "name": sid["name"],
        "sec": round(sid["sec"], 2),
        "region_id": sid["region"],
        "region_name": uni.region_names.get(sid["region"], sid["region"]),
    }


def scope_payload(uni, origin, mode, value):
    scoped = core.scope_systems(uni, origin, mode, value)
    regs = core.regions_in_scope(uni, scoped, mode)
    out_regions = []
    now = time.time()
    for r in regs:
        rid = r["region_id"]
        cached = False
        cached_count = 0
        path = os.path.join(core.CACHE_DIR, "contracts", f"{rid}.json")
        try:
            if os.path.exists(path) and now - os.path.getmtime(path) < core.CONTRACT_TTL:
                with open(path, encoding="utf-8") as f:
                    c = json.load(f)
                cached = True
                cached_count = len(c.get("contracts") or [])
        except Exception:
            pass
        out_regions.append({
            "region_id": rid,
            "region_name": r["region_name"],
            "min_jumps": r["min"]["jumps"],
            "min_ly": round(r["min"]["ly"], 2),
            "systems": r["systems"],
            "contracts_cached": cached,
            "cached_contracts_count": cached_count,
        })
    return {
        "origin": origin_info(uni, origin),
        "mode": mode,
        "range": value,
        "systems_count": len(scoped),
        "regions": out_regions,
    }


def deals_meta():
    return {
        "ships": deals.SHIP_CLASSES,
        "jdc": {"per_level": deals.JDC_PER_LEVEL, "levels": [0, 1, 2, 3, 4, 5], "default": 5},
        "thresholds": {"strong": deals.STRONG_RATIO, "good": deals.GOOD_RATIO},
        "status": deals.index_status(),
        "auth_enabled": auth_enabled(),
    }


# ---------- 任务 ----------

def _new_job(params, kind="scan"):
    jid = secrets.token_hex(6)
    job = {
        "id": jid,
        "kind": kind,
        "status": "queued",
        "percent": 0,
        "text": "排队中…",
        "error": None,
        "result": None,
        "created": time.time(),
        "params": params,
    }
    with _jobs_lock:
        _jobs[jid] = job
        if len(_jobs) > MAX_JOBS:
            for k in sorted(_jobs, key=lambda k: _jobs[k]["created"])[: len(_jobs) - MAX_JOBS]:
                _jobs.pop(k, None)
    return job


def _worker(job):
    try:
        kind = job.get("kind") or "scan"
        if kind == "scan":
            with _scan_lock:
                _run_job(job)
        elif kind == "deals_sync":
            with _sync_lock:
                _run_deals_sync(job)
        elif kind == "deals_query":
            _run_deals_query(job)   # 读索引 + 少量卖单查询，可与同步并行
        else:
            raise RuntimeError("未知任务类型")
    except Exception as e:
        job["status"] = "error"
        job["error"] = str(e) or e.__class__.__name__
        job["text"] = "任务失败"


def _run_deals_sync(job):
    uni = get_universe()
    job["status"] = "running"

    def on_prog(frac, text):
        job["percent"] = int(max(0, min(100, frac * 100)))
        job["text"] = text

    res = deals.sync_universe(uni, progress=on_prog)
    job["result"] = res
    job["percent"] = 100
    job["text"] = "全宇宙合同同步完成"
    job["status"] = "done"


def _run_deals_query(job):
    uni = get_universe()
    p = job["params"]
    job["status"] = "running"

    def on_prog(frac, text):
        job["percent"] = int(max(0, min(100, frac * 100)))
        job["text"] = text

    origin_text = (p.get("origin") or "Ontorn").strip() or "Ontorn"
    try:
        origin = core.resolve_system(uni, origin_text)
    except SystemExit as e:
        raise RuntimeError(str(e))

    ship = deals.ship_class(p.get("ship")) or deals.SHIP_CLASSES[4]
    try:
        jdc = int(p.get("jdc", 5))
    except (TypeError, ValueError):
        jdc = 5
    jdc = max(0, min(5, jdc))
    base_ly = ship["base_ly"]
    auto_ly = deals.jump_range(base_ly, jdc)
    override = p.get("range")
    use_override = False
    max_ly = auto_ly
    if override not in (None, ""):
        try:
            v = float(override)
            if v > 0:
                max_ly = v
                use_override = True
        except (TypeError, ValueError):
            pass

    max_ratio = p.get("max_ratio", deals.GOOD_RATIO)
    try:
        max_ratio = float(max_ratio)
        if max_ratio <= 0 or max_ratio > 5:
            max_ratio = deals.GOOD_RATIO
    except (TypeError, ValueError):
        max_ratio = deals.GOOD_RATIO

    item_type_id = None
    item_info = None
    item_text = (p.get("item") or "").strip()
    if item_text:
        try:
            item_type_id, item_name = core.resolve_type(uni, item_text)
        except SystemExit as e:
            raise RuntimeError(str(e))
        item_info = {"type_id": item_type_id, "name": item_name}

    res = deals.query_deals(uni, origin, max_ly, max_ratio=max_ratio, item_type_id=item_type_id,
                            include_out_of_range=bool(p.get("include_out_of_range", False)),
                            limit=120, refine=True, progress=on_prog)
    res["ship"] = {"key": ship["key"], "name": ship["name"], "base_ly": base_ly, "jdc": jdc,
                   "auto_ly": auto_ly, "override": use_override}
    res["item"] = item_info
    res["thresholds"] = {"strong": deals.STRONG_RATIO, "good": deals.GOOD_RATIO}
    job["result"] = res
    job["percent"] = 100
    job["text"] = "捡漏扫描完成"
    job["status"] = "done"


def _run_job(job):
    """附近查询任务（原逻辑）。"""
    started = time.time()
    try:
        uni = get_universe()
        params = job["params"]
        origin_text = (params.get("origin") or "Ontorn").strip()
        try:
            origin = core.resolve_system(uni, origin_text)
        except SystemExit as e:
            raise RuntimeError(str(e))
        try:
            type_id, type_name = core.resolve_type(uni, params.get("item") or "")
        except SystemExit as e:
            raise RuntimeError(str(e))

        mode = params.get("mode") if params.get("mode") in ("jumps", "ly") else "jumps"
        range_val = params.get("range")
        if mode == "ly":
            range_val = float(range_val if range_val not in (None, "") else 7)
        else:
            range_val = int(range_val if range_val not in (None, "") else 10)
            if range_val < 1:
                range_val = 1
        want_market = bool(params.get("market", True))
        want_contracts = bool(params.get("contracts", True))
        want_valuation = bool(params.get("valuation", True)) and want_contracts
        refresh = bool(params.get("refresh", False))
        region_ids = params.get("regions")
        if region_ids is not None:
            region_ids = [str(x) for x in region_ids]
            if not region_ids:
                raise RuntimeError("请至少勾选一个要扫描合同的星域，或取消勾选「公开合同」")

        job["status"] = "running"

        def set_progress(pct, text):
            job["percent"] = int(max(0, min(100, pct)))
            job["text"] = text

        market_res, cres = None, None
        if want_market:
            set_progress(4, "查询附近星域的市场卖单…")
            market_res = core.scan(uni, origin, type_id, mode, range_val, force=refresh)
        set_progress(15, "市场卖单查询完成" if want_market else "跳过市场挂单查询")

        if want_contracts:
            n_reg = {"total": 1, "idx": 0}

            def on_contract_progress(stage, done, total, text):
                if stage == "region":
                    n_reg["total"] = max(1, total)
                    n_reg["idx"] = done
                    frac = done / max(1, total)
                else:
                    frac = (n_reg["idx"] + (done / max(1, total))) / n_reg["total"]
                    frac = min(frac, 1.0)
                set_progress(15 + 55 * frac, text)

            set_progress(15, "开始读取公开合同…")
            cres = core.scan_contracts(uni, origin, type_id, mode, range_val,
                                       region_ids=region_ids, force=refresh,
                                       progress=on_contract_progress)
            set_progress(70, f"合同扫描完成，含目标的 NPC 站合同 {len(cres['rows'])} 条")

            if want_valuation and cres["rows"]:
                def on_val_progress(stage, done, total, text):
                    set_progress(70 + 28 * (done / max(1, total)), text)

                core.value_contracts(cres["rows"], force=refresh, progress=on_val_progress)
                set_progress(98, "整包估值完成")

        scoped = core.scope_systems(uni, origin, mode, range_val)
        regs = core.regions_in_scope(uni, scoped, mode)
        coverage = {
            "systems_count": len(scoped),
            "regions": [{
                "region_id": r["region_id"], "region_name": r["region_name"],
                "min_jumps": r["min"]["jumps"], "min_ly": round(r["min"]["ly"], 2),
                "systems": r["systems"],
            } for r in regs],
        }
        result = {
            "item": {"type_id": type_id, "name": type_name},
            "origin": origin_info(uni, origin),
            "mode": mode,
            "range": range_val,
            "range_label": f"{range_val:.2f} 光年" if mode == "ly" else f"{range_val} 跳",
            "coverage": coverage,
            "market": market_res,
            "contracts": cres,
            "thresholds": {"good": core.DEAL_GOOD, "strong": core.DEAL_STRONG},
            "generated_at": time.time(),
            "elapsed": round(time.time() - started, 1),
            "cache_dir": core.CACHE_DIR,
        }
        job["result"] = result
        job["percent"] = 100
        job["text"] = "查询完成"
        job["status"] = "done"
    except Exception as e:
        job["status"] = "error"
        job["error"] = str(e) or e.__class__.__name__
        job["text"] = "查询失败"


class Handler(BaseHTTPRequestHandler):
    server_version = "eve-nearby-web/3.0"

    def log_message(self, fmt, *args):
        line = fmt % args if args else fmt
        if "/api/job" in line or "/api/health" in line:
            return
        if "/api/" in line or "/auth/" in line:
            sys.stderr.write("[网页服务] %s %s\n" % (self.address_string(), line))

    # ---------- 响应 ----------
    def _send(self, code, body, ctype="application/json; charset=utf-8", extra_headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if getattr(self, "_set_cookie", None):
            self.send_header("Set-Cookie", self._set_cookie)
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _err(self, code, msg):
        self._json(code, {"error": msg})

    def _redirect(self, location):
        self._send(302, b"", "text/plain; charset=utf-8", {"Location": location})

    def _query(self):
        u = urlparse(self.path)
        return u.path, {k: v[0] for k, v in parse_qs(u.query).items()}

    # ---------- 会话 ----------
    def _cookie_sid(self):
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            part = part.strip()
            if part.startswith("eve_sid="):
                return part[len("eve_sid="):]
        return None

    def _ensure_user(self):
        self._set_cookie = None
        sid = self._cookie_sid()
        sess = load_session(sid) if sid else None
        if not sess:
            sess = create_session()
        self._set_cookie = f"eve_sid={sess['sid']}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_DAYS * 86400}"
        self._user = sess
        return sess

    # ---------- GET ----------
    def do_GET(self):
        path, q = self._query()
        try:
            if path.startswith("/auth/"):
                return self._handle_auth_get(path)
            self._ensure_user()
            if path in ("/", "/index.html"):
                return self._serve_file("index.html")
            if path.startswith("/api/"):
                return self._api_get(path, q)
            rel = path.lstrip("/")
            if rel.startswith("static/"):
                rel = rel[len("static/"):]
            return self._serve_file(rel)
        except Exception as e:
            self._err(500, f"服务器内部错误：{e}")

    def _serve_file(self, rel):
        rel = rel.replace("\\", "/").lstrip("/")
        full = os.path.abspath(os.path.join(WEB_DIR, rel))
        if not full.startswith(os.path.abspath(WEB_DIR)) or not os.path.isfile(full):
            return self._send(404, "找不到页面", "text/plain; charset=utf-8")
        ext = os.path.splitext(full)[1].lower()
        with open(full, "rb") as f:
            data = f.read()
        return self._send(200, data, CONTENT_TYPES.get(ext, "application/octet-stream"))

    def _me_payload(self):
        u = self._user
        conn = social_conn()
        n = conn.execute("SELECT COUNT(*) FROM watchlist WHERE user_key=?", (u["user_key"],)).fetchone()[0]
        conn.close()
        return {
            "auth_enabled": auth_enabled(),
            "logged_in": bool(u.get("character_id")),
            "character": ({"id": u["character_id"], "name": u["character_name"]}
                          if u.get("character_id") else None),
            "watchlist_count": n,
        }

    def _api_get(self, path, q):
        if path == "/api/health":
            return self._json(200, {"ok": True, "time": time.time()})

        if path == "/api/me":
            return self._json(200, self._me_payload())

        if path == "/api/items/search":
            qtext = (q.get("q") or "").strip()
            if not qtext:
                return self._json(200, {"items": []})
            try:
                limit = max(1, min(30, int(q.get("limit") or 12)))
            except ValueError:
                limit = 12
            hits = core.search_items(qtext, limit=limit)
            return self._json(200, {"items": hits, "total_index": len(core.item_index())})

        if path == "/api/systems/search":
            uni = get_universe()
            qtext = (q.get("q") or "").strip()
            if not qtext:
                return self._json(200, {"systems": []})
            try:
                limit = max(1, min(20, int(q.get("limit") or 12)))
            except ValueError:
                limit = 12
            return self._json(200, {"systems": core.search_systems(uni, qtext, limit=limit)})

        if path == "/api/watchlist":
            return self._json(200, {"items": watchlist_items(self._user["user_key"])})

        if path == "/api/deals/meta":
            data = deals_meta()
            data["me"] = self._me_payload()
            return self._json(200, data)

        if path == "/api/history":
            uni = get_universe()
            item_text = (q.get("item") or "").strip()
            if not item_text:
                return self._err(400, "请填写要查询成交记录的物品名称")
            try:
                tid, tname = core.resolve_type(uni, item_text)
            except SystemExit as e:
                return self._err(404, str(e))
            try:
                days = max(1, min(365, int(float(q.get("days") or 30))))
            except ValueError:
                days = 30
            try:
                limit = max(1, min(200, int(float(q.get("limit") or 60))))
            except ValueError:
                limit = 60
            res = deals.query_history(uni, tid, days=days, limit=limit)
            res["item"] = {"type_id": tid, "name": tname}
            return self._json(200, res)

        if path == "/api/scope":
            uni = get_universe()
            origin_text = (q.get("origin") or "Ontorn").strip() or "Ontorn"
            mode = q.get("mode") if q.get("mode") in ("jumps", "ly") else "jumps"
            try:
                origin = core.resolve_system(uni, origin_text)
            except SystemExit as e:
                return self._err(400, str(e))
            try:
                if mode == "ly":
                    value = float(q.get("range") or 7)
                    if value <= 0:
                        raise ValueError
                else:
                    value = int(float(q.get("range") or 10))
                    if value < 1:
                        raise ValueError
            except ValueError:
                return self._err(400, "范围格式不正确，请填正数")
            return self._json(200, scope_payload(uni, origin, mode, value))

        if path == "/api/item":
            uni = get_universe()
            name = (q.get("q") or "").strip()
            if not name:
                return self._err(400, "请填写物品名称")
            try:
                tid, tname = core.resolve_type(uni, name)
            except SystemExit as e:
                return self._err(404, str(e))
            return self._json(200, {"type_id": tid, "name": tname})

        if path == "/api/job":
            jid = (q.get("id") or "").strip()
            with _jobs_lock:
                job = _jobs.get(jid)
                if not job:
                    return self._err(404, "任务不存在或已过期")
                snap = {k: job[k] for k in ("id", "kind", "status", "percent", "text", "error", "result", "created")}
            return self._json(200, snap)
        return self._err(404, "未知接口")

    # ---------- POST ----------
    def do_POST(self):
        path, _ = self._query()
        try:
            if path == "/auth/logout":
                return self._handle_logout()
            self._ensure_user()
            length = int(self.headers.get("Content-Length") or 0)
            if length > 2 * 1024 * 1024:
                return self._err(413, "请求内容过大")
            raw = self.rfile.read(length) if length else b"{}"
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                return self._err(400, "请求格式不是合法的 JSON")

            if path == "/api/watchlist/add":
                uni = get_universe()
                if body.get("type_id"):
                    tid = int(body["type_id"])
                    name = str(body.get("name") or "").strip()
                    if not name:
                        try:
                            _, name = core.resolve_type(uni, str(tid))
                        except SystemExit:
                            name = f"物品 {tid}"
                else:
                    try:
                        tid, name = core.resolve_type(uni, str(body.get("name") or ""))
                    except SystemExit as e:
                        return self._err(400, str(e))
                watchlist_add(self._user["user_key"], tid, name)
                return self._json(200, {"ok": True, "items": watchlist_items(self._user["user_key"])})

            if path == "/api/watchlist/remove":
                try:
                    tid = int(body.get("type_id"))
                except (TypeError, ValueError):
                    return self._err(400, "缺少物品编号")
                watchlist_remove(self._user["user_key"], tid)
                return self._json(200, {"ok": True, "items": watchlist_items(self._user["user_key"])})

            if path == "/api/scan":
                item = str(body.get("item") or "").strip()
                if not item:
                    return self._err(400, "请填写物品名称或编号")
                if not body.get("market", True) and not body.get("contracts", True):
                    return self._err(400, "请至少勾选「市场挂单」或「公开合同」中的一项")
                if _scan_lock.locked():
                    return self._err(429, "已有任务正在进行（同步/查询），请等待本次完成后再试")
                job = _new_job(body, "scan")
                threading.Thread(target=_worker, args=(job,), daemon=True).start()
                return self._json(200, {"job_id": job["id"]})

            if path == "/api/deals/sync":
                if _sync_lock.locked():
                    return self._err(429, "全宇宙合同同步已在进行中，请等本次同步完成")
                job = _new_job({}, "deals_sync")
                threading.Thread(target=_worker, args=(job,), daemon=True).start()
                return self._json(200, {"job_id": job["id"]})

            if path == "/api/deals/query":
                job = _new_job(body, "deals_query")
                threading.Thread(target=_worker, args=(job,), daemon=True).start()
                return self._json(200, {"job_id": job["id"]})

            return self._err(404, "未知接口")
        except Exception as e:
            self._err(500, f"服务器内部错误：{e}")

    # ---------- EVE SSO 登录 ----------
    def _callback_url(self):
        if EVE_CALLBACK_URL:
            return EVE_CALLBACK_URL
        host = self.headers.get("Host") or "127.0.0.1:8765"
        return f"http://{host}/auth/callback"

    def _handle_auth_get(self, path):
        if path == "/auth/login":
            if not auth_enabled():
                return self._redirect("/?auth=disabled")
            state = secrets.token_urlsafe(16)
            conn = social_conn()
            conn.execute("INSERT OR REPLACE INTO sso_states (state, ts) VALUES (?,?)", (state, time.time()))
            conn.execute("DELETE FROM sso_states WHERE ts < ?", (time.time() - 600,))
            conn.commit()
            conn.close()
            q = {
                "response_type": "code",
                "redirect_uri": self._callback_url(),
                "client_id": EVE_CLIENT_ID,
                "state": state,
            }
            if EVE_SCOPE:
                q["scope"] = EVE_SCOPE
            return self._redirect(f"{SSO_AUTHORIZE}?{urllib.parse.urlencode(q)}")

        if path == "/auth/callback":
            if not auth_enabled():
                return self._redirect("/?auth=disabled")
            u = urlparse(self.path)
            qs = {k: v[0] for k, v in parse_qs(u.query).items()}
            state = qs.get("state") or ""
            code = qs.get("code") or ""
            if qs.get("error"):
                return self._redirect("/?auth=error")
            conn = social_conn()
            row = conn.execute("SELECT ts FROM sso_states WHERE state=?", (state,)).fetchone()
            conn.execute("DELETE FROM sso_states WHERE state=?", (state,))
            conn.commit()
            conn.close()
            if not row or time.time() - row["ts"] > 600 or not code:
                return self._redirect("/?auth=expired")
            try:
                cid, cname = _sso_exchange(code)
            except Exception:
                return self._redirect("/?auth=error")
            if not cid:
                return self._redirect("/?auth=error")
            self._set_cookie = None
            sid = self._cookie_sid()
            sess = load_session(sid)
            if not sess:
                sess = create_session()
            new_key = f"eve:{cid}"
            conn = social_conn()
            # 把匿名会话期间的关注列表并入角色名下
            if sess["user_key"] != new_key:
                conn.execute("INSERT OR IGNORE INTO watchlist (user_key, type_id, name, added_at) "
                             "SELECT ?, type_id, name, added_at FROM watchlist WHERE user_key=?",
                             (new_key, sess["user_key"]))
                conn.execute("DELETE FROM watchlist WHERE user_key=?", (sess["user_key"],))
            conn.execute("UPDATE sessions SET user_key=?, character_id=?, character_name=? WHERE sid=?",
                         (new_key, cid, cname, sess["sid"]))
            conn.commit()
            conn.close()
            self._set_cookie = f"eve_sid={sess['sid']}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_DAYS * 86400}"
            return self._redirect("/?login=ok")

        return self._err(404, "未知登录接口")

    def _handle_logout(self):
        self._set_cookie = None
        sid = self._cookie_sid()
        sess = load_session(sid)
        new_cookie = None
        if sess:
            conn = social_conn()
            conn.execute("UPDATE sessions SET user_key=?, character_id=NULL, character_name=NULL WHERE sid=?",
                         ("anon:" + sess["sid"], sess["sid"]))
            conn.commit()
            conn.close()
            new_cookie = f"eve_sid={sess['sid']}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_DAYS * 86400}"
        self._set_cookie = new_cookie
        return self._redirect("/")


def main():
    ap = argparse.ArgumentParser(description="EVE 附近市场 / 公开合同 / 捡漏 网页服务")
    ap.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1 仅本机；多人在线用 0.0.0.0）")
    ap.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    ap.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    ap.add_argument("--refresh-static", action="store_true", help="重新下载静态星图 CSV 后再启动")
    args = ap.parse_args()

    core._fix_stdio()
    print("正在准备静态星图数据（首次运行会自动下载约 4MB）…", file=sys.stderr)
    core.ensure_static_data(force=args.refresh_static)
    get_universe()
    social_conn().close()
    deals.connect().close()

    url = f"http://{args.host}:{args.port}/"
    try:
        httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    except OSError as e:
        print()
        print(f"启动失败：端口 {args.port} 已被占用（{e}）。")
        print(f"如果网页版已经在运行，直接用浏览器打开 {url} 即可；")
        print(f"否则换一个端口启动，例如：python eve_web.py --port {args.port + 1} --open")
        sys.exit(1)

    print()
    print("=" * 60)
    print("  EVE 附近市场 / 公开合同 / 捡漏专区 已启动")
    print(f"  打开浏览器访问：http://{'127.0.0.1' if args.host == '0.0.0.0' else args.host}:{args.port}/")
    if args.host == "0.0.0.0":
        print("  已监听所有网卡：同网段/公网用户可通过本机 IP 访问（多人在线）")
    print("  ESI 登录：" + ("已配置（EVE_CLIENT_ID 已设置）" if auth_enabled()
                           else "未配置（设置 EVE_CLIENT_ID / EVE_CLIENT_SECRET 后启用角色登录）"))
    print("  按 Ctrl+C 停止服务")
    print("=" * 60)
    print()
    if args.open:
        try:
            webbrowser.open(f"http://127.0.0.1:{args.port}/")
        except Exception:
            pass
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止服务。")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
