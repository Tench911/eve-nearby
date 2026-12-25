#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
EVE 附近市场 / 公开合同 查询 网页服务（只用 Python 标准库，无需安装任何依赖）

启动：
    python eve_web.py            # 默认 http://127.0.0.1:8765
    python eve_web.py --port 9000 --open   # 指定端口并自动打开浏览器

页面功能：
  * 按「星门跳跃数」或「旗舰光年」为半径查询附近市场卖单与公开合同
  * 合同整包估值 + 捡漏提醒（整包要价 ≤ 估值的 60% 可捡漏，≤ 50% 强力捡漏）
  * 价格分析：最低/中位/均价、按距离分档最低价、各星域最低价、价格分布、合同与市场对比
"""
import argparse
import json
import os
import sys
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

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

_jobs = {}
_jobs_lock = threading.Lock()
_scan_lock = threading.Lock()
_uni = None
_uni_lock = threading.Lock()


def get_universe():
    """懒加载静态星图（首次会自动下载）。"""
    global _uni
    with _uni_lock:
        if _uni is None:
            core.ensure_static_data()
            _uni = core.Universe()
        return _uni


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


def _new_job(params):
    jid = uuid.uuid4().hex[:12]
    job = {
        "id": jid,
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
        # 只保留最近的若干任务
        if len(_jobs) > MAX_JOBS:
            for k in sorted(_jobs, key=lambda k: _jobs[k]["created"])[: len(_jobs) - MAX_JOBS]:
                _jobs.pop(k, None)
    return job


def _run_job(job):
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


def _worker(job):
    with _scan_lock:
        _run_job(job)


class Handler(BaseHTTPRequestHandler):
    server_version = "eve-nearby-web/2.0"

    def log_message(self, fmt, *args):
        # 精简日志：轮询进度、健康检查不刷屏，只打印其它接口请求
        line = fmt % args if args else fmt
        if "/api/job" in line or "/api/health" in line:
            return
        if "/api/" in line:
            sys.stderr.write("[网页服务] %s %s\n" % (self.address_string(), line))

    # ---------- 工具 ----------
    def _send(self, code, body, ctype="application/json; charset=utf-8", extra_headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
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

    def _query(self):
        u = urlparse(self.path)
        return u.path, {k: v[0] for k, v in parse_qs(u.query).items()}

    # ---------- GET ----------
    def do_GET(self):
        path, q = self._query()
        try:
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

    def _api_get(self, path, q):
        if path == "/api/health":
            return self._json(200, {"ok": True, "time": time.time()})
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
                snap = {k: job[k] for k in ("id", "status", "percent", "text", "error", "result", "created")}
            return self._json(200, snap)
        return self._err(404, "未知接口")

    # ---------- POST ----------
    def do_POST(self):
        path, _ = self._query()
        try:
            if path == "/api/scan":
                length = int(self.headers.get("Content-Length") or 0)
                if length > 1024 * 1024:
                    return self._err(413, "请求内容过大")
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    body = json.loads(raw.decode("utf-8") or "{}")
                except Exception:
                    return self._err(400, "请求格式不是合法的 JSON")
                item = str(body.get("item") or "").strip()
                if not item:
                    return self._err(400, "请填写物品名称或编号")
                if not body.get("market", True) and not body.get("contracts", True):
                    return self._err(400, "请至少勾选「市场挂单」或「公开合同」中的一项")
                if _scan_lock.locked():
                    return self._err(429, "已有查询正在进行，请等待本次完成后再试")
                job = _new_job(body)
                t = threading.Thread(target=_worker, args=(job,), daemon=True)
                t.start()
                return self._json(200, {"job_id": job["id"]})
            return self._err(404, "未知接口")
        except Exception as e:
            self._err(500, f"服务器内部错误：{e}")


def main():
    ap = argparse.ArgumentParser(description="EVE 附近市场 / 公开合同 查询网页服务")
    ap.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1，仅本机访问）")
    ap.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    ap.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    ap.add_argument("--refresh-static", action="store_true", help="重新下载静态星图 CSV 后再启动")
    args = ap.parse_args()

    core._fix_stdio()
    print("正在准备静态星图数据（首次运行会自动下载约 4MB）…", file=sys.stderr)
    core.ensure_static_data(force=args.refresh_static)
    get_universe()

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
    print("=" * 56)
    print("  EVE 附近市场 / 公开合同 查询已启动")
    print(f"  打开浏览器访问：{url}")
    print("  按 Ctrl+C 停止服务")
    print("=" * 56)
    print()
    if args.open:
        try:
            webbrowser.open(url)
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
