#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
EVE 欧服（Tranquility）附近市场挂单 / 公开合同 查询与捡漏分析（命令行版）

两种距离口径：
  * 星门跳跃数（普通舰船按星门跳）
  * 旗舰光年（旗舰跃迁，按星系坐标直线距离；1 光年 = 9.4607e15 米）

用法示例：
    python eve_nearby.py "停滞缠绕光束 I" --from Ontorn --max-jumps 10
    python eve_nearby.py "毒蜥级" --from Ontorn --max-ly 7 --contracts
    python eve_nearby.py 526 --from Rens --json
    python eve_nearby.py "毒蜥级" --from Ontorn --contracts-only --contract-regions 2

合同：--contracts 会用 /contracts/public/{region}/ 拉取公开合同（一口价 item_exchange + 拍卖 auction），
逐个拉物品明细并永久缓存；默认只扫最近的 --contract-regions 个星域（默认 1），因为单个大星域
可能有上千个合同、每个都要一次明细请求；--max-ly 模式下范围内可能横跨多个星域，请按需调大
（--contract-regions 0 表示范围内全部星域）。

捡漏：拉到合同内容后，按整包内所有物品逐项估值（优先用合同所在星域的最低卖单，取不到用全服
日均价），得到「整包估值」；若 整包要价 ≤ 估值的 60% 提醒「可捡漏」，≤ 50% 提醒「强力捡漏」。
（拍卖合同按买断价折算；蓝图不单独估价。）

已知限制：
* 玩家建筑（Citadel 等）的挂单/合同位置 ESI 不公开（需 SSO），算不出距离，挂单跳过并提示数量，
  合同单独列为「建筑合同」仅参考价格。
* 星系名/空间站名为游戏内原始名称（ESI 未提供中文译名）；物品名优先显示中文。
* 市场按星域隔离，跨星域的单需要本人飞到该空间站才能买，表中标注「跨星域」。
"""
import argparse
import csv
import json
import math
import os
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

ESI = "https://esi.evetech.net/latest"
DUMP = "https://www.fuzzwork.co.uk/dump/latest/csv"
UA = "eve-nearby/2.0 (personal market lookup; python-urllib)"
DATA_FILES = {
    "mapSolarSystems.csv": 1_500_000,
    "mapSolarSystemJumps.csv": 500_000,
    "mapRegions.csv": 8_000,
    "staStations.csv": 800_000,
}
ORDER_TTL = 300        # 秒：星域卖单缓存，与 ESI 的 5 分钟缓存对齐
CONTRACT_TTL = 3600    # 秒：公开合同列表缓存 1 小时；合同物品明细不可变，命中后永久复用
GLOBAL_PRICE_TTL = 1800  # 秒：全服日均价缓存 30 分钟
LY_METERS = 9.4607304725808e15  # 1 光年对应的米数（EVE 星系坐标单位为米）
JUMP_CAP = 90          # 光年模式下顺带算跳数用于展示时的 BFS 上限
OUTLIER_RATIO = 0.15   # 低于同批中位价该比例的挂单标记为可疑低价（挂错价/钓鱼单）
DEAL_STRONG = 0.50     # 整包要价 ≤ 估值 50%：强力捡漏
DEAL_GOOD = 0.60       # 整包要价 ≤ 估值 60%：可捡漏
MAX_VALUATION_FETCH = 900  # 估值时最多额外抓取多少组（星域×物品）的本地最低卖单

CACHE_DIR = os.environ.get("EVE_NEARBY_CACHE") or os.path.join(os.path.expanduser("~"), ".eve_nearby_cache")


# ---------- 基础工具 ----------

def _fix_stdio():
    """避免在非 UTF-8 终端/重定向下因个别生僻字符抛 UnicodeEncodeError。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass


def flag_outliers(rows, key="price"):
    """给明显偏离同批中位价的挂单打上 suspicious 标记（不删除，只在结论里单列提醒）。"""
    prices = sorted(r[key] for r in rows if r.get(key, 0) > 0)
    if len(prices) < 3:
        return
    median = prices[len(prices) // 2]
    if median <= 0:
        return
    for r in rows:
        r["suspicious"] = bool(r.get(key, 0) > 0 and r[key] < median * OUTLIER_RATIO)


def _width(s):
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in str(s))


def pad(s, w, right=False):
    s = str(s)
    if _width(s) > w:
        out = ""
        for ch in s:
            if _width(out) + _width(ch) > w - 1:
                break
            out += ch
        s = out + "…"
    gap = max(0, w - _width(s))
    return (" " * gap + s) if right else (s + " " * gap)


def fmt_isk(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return str(v)
    return f"{v:,.0f}" if abs(v - round(v)) < 1e-6 else f"{v:,.2f}"


def dist_text(d, mode):
    """把距离格式化成中文文字。"""
    if d is None:
        return "距离未知"
    if mode == "ly":
        return f"{float(d):.2f} 光年"
    return f"{int(d)} 跳"


def http_json(url, payload=None, timeout=30, retries=3):
    data = None
    headers = {"User-Agent": UA, "Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    last = None
    for attempt in range(retries):
        req = urllib.request.Request(url, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.load(resp), resp.headers
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (420, 429):
                try:
                    ra = float(e.headers.get("Retry-After") or 0)
                except Exception:
                    ra = 0
                time.sleep(ra or 5 * (attempt + 1))
                continue
            if e.code in (500, 502, 503, 504):
                time.sleep(2 * (attempt + 1))
                continue
            raise
        except Exception as e:  # 网络抖动
            last = e
            time.sleep(1 + attempt)
    raise last


def download_csv(name, dest):
    req = urllib.request.Request(f"{DUMP}/{name}", headers={"User-Agent": UA})
    tmp = dest + ".part"
    with urllib.request.urlopen(req, timeout=120) as r, open(tmp, "wb") as f:
        while True:
            chunk = r.read(65536)
            if not chunk:
                break
            f.write(chunk)
    os.replace(tmp, dest)


def ensure_static_data(force=False):
    os.makedirs(CACHE_DIR, exist_ok=True)
    for name, min_size in DATA_FILES.items():
        path = os.path.join(CACHE_DIR, name)
        if force or not os.path.exists(path) or os.path.getsize(path) < min_size:
            print(f"[数据] 下载静态星图 {name} ...", file=sys.stderr)
            download_csv(name, path)


# ---------- 静态星图 ----------

class Universe:
    def __init__(self):
        self.systems = {}      # 星系ID -> {name, sec, region, constellation}
        self.pos = {}          # 星系ID -> (x, y, z)，单位米
        self.region_names = {}
        self.stations = {}     # 空间站ID -> {name, system}
        self.adj = {}          # 星系ID -> 相邻星系集合（星门）

        p = os.path.join(CACHE_DIR, "mapRegions.csv")
        with open(p, encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                self.region_names[r["regionID"]] = r["regionName"]

        p = os.path.join(CACHE_DIR, "mapSolarSystems.csv")
        with open(p, encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                sid = r["solarSystemID"]
                self.systems[sid] = {
                    "name": r["solarSystemName"],
                    "sec": float(r["security"] or 0),
                    "region": r["regionID"],
                    "constellation": r["constellationID"],
                }
                self.pos[sid] = (float(r["x"] or 0), float(r["y"] or 0), float(r["z"] or 0))

        p = os.path.join(CACHE_DIR, "mapSolarSystemJumps.csv")
        with open(p, encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                a, b = r["fromSolarSystemID"], r["toSolarSystemID"]
                if a in self.systems and b in self.systems:
                    self.adj.setdefault(a, set()).add(b)
                    self.adj.setdefault(b, set()).add(a)

        p = os.path.join(CACHE_DIR, "staStations.csv")
        with open(p, encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                self.stations[r["stationID"]] = {
                    "name": r["stationName"],
                    "system": r["solarSystemID"],
                }


def jump_distances(uni, origin, max_jumps):
    dist = {origin: 0}
    q = deque([origin])
    while q:
        cur = q.popleft()
        d = dist[cur]
        if d >= max_jumps:
            continue
        for nxt in uni.adj.get(cur, ()):
            if nxt not in dist:
                dist[nxt] = d + 1
                q.append(nxt)
    return dist


def ly_distances(uni, origin):
    """以起点为球心，返回 {星系ID: 光年距离}（星系坐标欧氏距离）。"""
    ox, oy, oz = uni.pos[origin]
    out = {}
    for sid, (x, y, z) in uni.pos.items():
        out[sid] = math.sqrt((x - ox) ** 2 + (y - oy) ** 2 + (z - oz) ** 2) / LY_METERS
    return out


def scope_systems(uni, origin, mode="jumps", value=10):
    """返回范围内的星系：{sid: {"jumps": int|None, "ly": float}}。
    mode="jumps"：星门跳跃数 ≤ value；mode="ly"：直线光年距离 ≤ value。"""
    if mode == "ly":
        lys = ly_distances(uni, origin)
        jumps = jump_distances(uni, origin, JUMP_CAP)
        limit = float(value)
        return {sid: {"jumps": jumps.get(sid), "ly": round(d, 3)}
                for sid, d in lys.items() if d <= limit + 1e-9}
    jumps = jump_distances(uni, origin, int(value))
    lys = ly_distances(uni, origin)
    return {sid: {"jumps": d, "ly": round(lys.get(sid, 0.0), 3)} for sid, d in jumps.items()}


def _dist_key(d, mode):
    if mode == "ly":
        return (d["ly"], d["jumps"] if d["jumps"] is not None else 10 ** 6)
    return (d["jumps"] if d["jumps"] is not None else 10 ** 6, d["ly"])


def regions_in_scope(uni, scoped, mode="jumps"):
    """汇总范围内涉及到的星域，按最近距离排序。"""
    out = {}
    for sid, d in scoped.items():
        rid = uni.systems[sid]["region"]
        cur = out.get(rid)
        if cur is None:
            out[rid] = {"region_id": rid, "region_name": uni.region_names.get(rid, rid),
                        "min": dict(d), "systems": 1}
        else:
            cur["systems"] += 1
            if _dist_key(d, mode) < _dist_key(cur["min"], mode):
                cur["min"] = dict(d)
    rows = list(out.values())
    rows.sort(key=lambda r: _dist_key(r["min"], mode))
    return rows


# ---------- 名称解析 ----------

def esi_lookup_names(names, language=None):
    url = f"{ESI}/universe/ids/?datasource=tranquility"
    if language:
        url += f"&language={language}"
    data, _ = http_json(url, payload=[names])
    return data or {}


def resolve_system(uni, text):
    text = str(text).strip()
    if text.isdigit():
        if text in uni.systems:
            return text
        raise SystemExit(f"找不到星系编号：{text}（只支持 K 空间常规星系）")
    low = text.casefold()
    for sid, s in uni.systems.items():
        if s["name"].casefold() == low:
            return sid
    try:
        data = esi_lookup_names(text)
    except Exception:
        data = {}
    for s in data.get("systems", []) or []:
        if str(s["id"]) in uni.systems:
            return str(s["id"])
    # 精确名查不到：本地星系名模糊搜索兜底（如输入 Onto → Ontorn）
    hits = search_systems(uni, text, limit=3)
    if hits and hits[0]["score"] <= 4.5:
        return str(hits[0]["system_id"])
    raise SystemExit(f"找不到星系：{text}（可填星系名或数字编号，如 Ontorn 或 30002091）")


def search_systems(uni, query, limit=12):
    """星系名模糊搜索（仅 K 空间，跳过 W 空间 1100xxxx）。
    匹配顺序：编号/完整名 > 前缀 > 子串（越靠前越优先）> 按顺序逐字；返回带安全等级与星域，
    方便下拉里区分同名/相近星系。"""
    q = str(query or "").strip().lower()
    if not q:
        return []
    digits = q.isdigit()
    found = []
    for sid, s in uni.systems.items():
        if str(s["region"]).startswith("1100"):
            continue
        name = s["name"]
        low = name.lower()
        sc = None
        if digits and q == sid:
            sc = 0.0
        elif low == q:
            sc = 0.0
        elif low.startswith(q):
            sc = 1.0 + (len(low) - len(q)) * 0.05
        elif q in low:
            sc = 2.0 + low.index(q) * 0.15 + (len(low) - len(q)) * 0.03
        elif len(q) >= 3:
            pos, gaps, ok = 0, 0, True
            for ch in q:
                if ch == " ":
                    continue
                i2 = low.find(ch, pos)
                if i2 < 0:
                    ok = False
                    break
                gaps += i2 - pos
                pos = i2 + 1
            if ok:
                sc = 4.0 + gaps * 0.2
        if sc is not None and sc <= 6.5:
            found.append((sc, len(name), sid, s))
    found.sort(key=lambda x: (x[0], x[1], x[3]["name"]))
    out = []
    for sc, _, sid, s in found[:limit]:
        out.append({
            "system_id": sid,
            "name": s["name"],
            "sec": round(s["sec"], 2),
            "region_id": s["region"],
            "region_name": uni.region_names.get(s["region"], s["region"]),
            "score": round(sc, 2),
        })
    return out


def resolve_type(uni, text):
    """物品名/编号 → (type_id, 中文名)。先走 ESI 精确名，查不到再用本地物品索引模糊匹配。"""
    text = str(text).strip()
    if text.isdigit():
        try:
            data, _ = http_json(f"{ESI}/universe/types/{text}/?datasource=tranquility&language=zh")
            return int(text), data.get("name", f"物品 {text}")
        except Exception:
            return int(text), f"物品 {text}"
    for lang in ("zh", "en"):
        try:
            data = esi_lookup_names(text, lang)
        except Exception:
            data = {}
        types = data.get("inventory_types") or []
        if types:
            t = types[0]
            return int(t["id"]), t.get("name", text)
    # 精确名查不到：本地索引模糊搜索兜底（如只输入「停滞缠绕」「毒蜥」）
    hits = search_items(text, limit=3)
    if hits and hits[0].get("score", 9) <= 4.5:
        h = hits[0]
        return int(h["type_id"]), h.get("name_zh") or h.get("name_en") or text
    raise SystemExit(f"找不到物品：{text}（请用完整名称，如「停滞缠绕光束 I」或「毒蜥级」，也可以直接填物品编号）")


# ---------- 物品模糊搜索（本地索引 data/items_index.json） ----------

ITEM_INDEX_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "items_index.json")
_item_index = None
_item_index_lock = threading.Lock()


def item_index():
    """懒加载本地的物品索引（中英文名 + 分组）。file: data/items_index.json"""
    global _item_index
    with _item_index_lock:
        if _item_index is None:
            if not os.path.exists(ITEM_INDEX_PATH):
                return []   # 索引文件还没生成时不缓存空结果，生成后下一次调用即可加载
            try:
                with open(ITEM_INDEX_PATH, encoding="utf-8") as f:
                    _item_index = json.load(f).get("items") or []
            except Exception:
                return []
        return _item_index


def _norm_text(s):
    return str(s or "").strip().lower()


def _has_cjk(s):
    return any(ord(c) > 127 for c in s)


def search_items(query, limit=15):
    """模糊搜索物品名称（中/英文）。
    支持：完整名 > 前缀 > 子串 > 分词全含 > 按顺序逐字（容错/简写）。
    返回 [{type_id, name, name_zh, name_en, group, category, score}]，按匹配度排序。"""
    q = _norm_text(query)
    if not q:
        return []
    tokens = [t for t in q.split() if t]
    cjk = _has_cjk(q)
    scored = []
    for it in item_index():
        z = _norm_text(it.get("z"))
        e = _norm_text(it.get("e"))
        best = None
        for cand, is_zh in ((z, True), (e, False)):
            if not cand:
                continue
            if cand == q:
                sc = 0.0
            elif cand.startswith(q):
                sc = 1.0 + (len(cand) - len(q)) * 0.02
            elif q in cand:
                sc = 2.0 + cand.index(q) * 0.15 + (len(cand) - len(q)) * 0.01
            elif len(tokens) > 1 and all(tok in cand for tok in tokens):
                sc = 2.5 + (len(cand) - len(q)) * 0.01
            elif len(q) >= 2:
                # 逐字按顺序匹配（如「停滞光束」→ 停滞缠绕光束 I）
                pos, gaps, ok = 0, 0, True
                for ch in q:
                    if ch == " ":
                        continue
                    idx2 = cand.find(ch, pos)
                    if idx2 < 0:
                        ok = False
                        break
                    gaps += idx2 - pos
                    pos = idx2 + 1
                if not ok:
                    continue
                sc = 4.0 + gaps * 0.12 + (len(cand) - len(q)) * 0.01
            else:
                continue
            # 语言偏好
            if cjk and is_zh:
                sc -= 0.3
            elif (not cjk) and (not is_zh):
                sc -= 0.15
            if best is None or sc < best:
                best = sc
        if best is not None and best <= 7.0:
            scored.append((best, len(it.get("z") or it.get("e") or ""), it))
    scored.sort(key=lambda x: (x[0], x[1]))
    out = []
    for sc, _, it in scored[:limit]:
        out.append({
            "type_id": it["i"],
            "name": it.get("z") or it.get("e"),
            "name_zh": it.get("z", ""),
            "name_en": it.get("e", ""),
            "group": it.get("g", ""),
            "category": it.get("c", ""),
            "score": round(sc, 2),
        })
    return out


_type_names = {}
_type_names_loaded = False
_type_names_lock = threading.Lock()


def type_names(type_ids, lang="zh"):
    """批量取物品中文名（带磁盘缓存）。返回 {type_id: 名称}。"""
    global _type_names_loaded
    ids = [int(t) for t in set(type_ids)]
    path = os.path.join(CACHE_DIR, "type_names.json")
    with _type_names_lock:
        if not _type_names_loaded:
            if os.path.exists(path):
                try:
                    with open(path, encoding="utf-8") as f:
                        _type_names.update({int(k): v for k, v in json.load(f).items()})
                except Exception:
                    pass
            _type_names_loaded = True
        missing = [t for t in ids if t not in _type_names]

    def _one(tid):
        try:
            d, _ = http_json(f"{ESI}/universe/types/{tid}/?datasource=tranquility&language={lang}", retries=2)
            if d.get("name"):
                return tid, d["name"]
        except Exception:
            pass
        return tid, f"物品 {tid}"

    if missing:
        with ThreadPoolExecutor(max_workers=8) as pool:
            for tid, name in pool.map(_one, missing):
                _type_names[tid] = name
        try:
            with _type_names_lock:
                tmp = path + ".part"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump({str(k): v for k, v in _type_names.items()}, f, ensure_ascii=False)
                os.replace(tmp, path)
        except Exception:
            pass
    return {t: _type_names.get(t, f"物品 {t}") for t in ids}


# ---------- 市场查询 ----------

def fetch_region_sell_orders(region_id, type_id, force=False):
    cache_dir = os.path.join(CACHE_DIR, "orders")
    os.makedirs(cache_dir, exist_ok=True)
    path = os.path.join(cache_dir, f"{region_id}_{type_id}.json")
    now = time.time()
    if not force and os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                c = json.load(f)
            if now - c.get("ts", 0) < ORDER_TTL:
                return c["orders"], c["ts"]
        except Exception:
            pass
    orders, page, pages = [], 1, 1
    while page <= pages:
        url = (f"{ESI}/markets/{region_id}/orders/?datasource=tranquility"
               f"&order_type=sell&type_id={type_id}&page={page}")
        data, headers = http_json(url)
        orders.extend(data)
        try:
            pages = int(headers.get("X-Pages") or 1)
        except ValueError:
            pages = 1
        page += 1
    tmp = path + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"ts": now, "orders": orders}, f)
    os.replace(tmp, path)
    return orders, now


def scan(uni, origin, type_id, mode="jumps", value=10, force=False):
    """查附近 NPC 空间站的市场卖单。"""
    scoped = scope_systems(uni, origin, mode, value)
    regions = sorted({uni.systems[s]["region"] for s in scoped})
    origin_region = uni.systems[origin]["region"]

    groups = {}          # 空间站 -> 该站最低卖价那一档的汇总
    skipped_structures = 0
    fetched_at = 0.0
    raw_valid = 0

    def _fetch(rid):
        return fetch_region_sell_orders(rid, type_id, force=force)

    with ThreadPoolExecutor(max_workers=6) as pool:
        region_orders = list(pool.map(_fetch, regions))

    for (orders, ts) in region_orders:
        fetched_at = max(fetched_at, ts)
        for o in orders:
            if o.get("is_buy_order"):
                continue
            loc = str(o.get("location_id") or "")
            if not (loc.isdigit() and 60000000 <= int(loc) < 65000000):  # 玩家建筑/其他，位置不公开
                skipped_structures += 1
                continue
            st = uni.stations.get(loc)
            if not st:
                continue
            sid = st["system"]
            d = scoped.get(sid)
            if d is None:
                continue
            raw_valid += 1
            g = groups.get(loc)
            price = float(o["price"])
            vol = int(o.get("volume_remain", 0))
            sysd = uni.systems[sid]
            if g is None:
                g = groups[loc] = {
                    "price": price, "vol": vol,
                    "station": st["name"], "station_id": loc, "system": sid,
                    "system_name": sysd["name"], "sec": sysd["sec"],
                    "region": sysd["region"],
                    "region_name": uni.region_names.get(sysd["region"], sysd["region"]),
                    "jumps": d["jumps"], "ly": d["ly"],
                    "cross_region": sysd["region"] != origin_region,
                    "orders": 0,
                }
            if price < g["price"]:
                g["price"], g["vol"] = price, vol
                g["orders"] = 1
            elif price == g["price"]:
                g["vol"] += vol
                g["orders"] += 1

    rows = sorted(groups.values(), key=lambda r: (r["price"], _dist_key(r, mode)))
    flag_outliers(rows)  # 可疑低价直接随结果返回，网页端和命令行共用同一套标记
    return {
        "origin": origin,
        "origin_name": uni.systems[origin]["name"],
        "origin_region": origin_region,
        "origin_region_name": uni.region_names.get(origin_region, origin_region),
        "origin_sec": uni.systems[origin]["sec"],
        "type_id": type_id,
        "mode": mode,
        "value": value,
        "max_jumps": value if mode == "jumps" else None,
        "regions": [(r, uni.region_names.get(r, r)) for r in regions],
        "systems_count": len(scoped),
        "rows": rows,
        "valid_orders": raw_valid,
        "skipped_structures": skipped_structures,
        "fetched_at": fetched_at,
    }


# ---------- 公开合同 ----------

def parse_esi_time(s):
    try:
        return datetime.strptime(str(s), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except Exception:
        return 0.0


def _fetch_contract_items(cid):
    try:
        data, _ = http_json(f"{ESI}/contracts/public/items/{cid}/?datasource=tranquility", retries=5)
        return cid, data, None
    except Exception as e:
        return cid, None, str(e)


def fetch_region_contracts(region_id, force=False, ttl=CONTRACT_TTL, progress=None):
    """返回 (contracts, items, ts, errors)：
    contracts 为该星域未过期的一口价/拍卖公开合同；items 为 {合同ID: 明细列表}。
    progress: 可选回调 progress(已抓取, 总数)，用于报告合同明细抓取进度。"""
    cache_dir = os.path.join(CACHE_DIR, "contracts")
    os.makedirs(cache_dir, exist_ok=True)
    path = os.path.join(cache_dir, f"{region_id}.json")
    now = time.time()
    cached = None
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                cached = json.load(f)
        except Exception:
            cached = None
    if not force and cached and now - cached.get("ts", 0) < ttl:
        return cached["contracts"], cached.get("items", {}), cached["ts"], 0

    all_contracts, page, pages = [], 1, 1
    while page <= pages:
        data, headers = http_json(
            f"{ESI}/contracts/public/{region_id}/?datasource=tranquility&page={page}")
        all_contracts.extend(data)
        try:
            pages = int(headers.get("X-Pages") or 1)
        except ValueError:
            pages = 1
        page += 1

    kept = []
    for c in all_contracts:
        if c.get("type") not in ("item_exchange", "auction"):
            continue
        exp = parse_esi_time(c.get("date_expired"))
        if exp and exp <= now:
            continue
        c["_exp_ts"] = exp
        kept.append(c)

    old_items = (cached or {}).get("items", {})
    items = {str(c["contract_id"]): old_items[str(c["contract_id"])]
             for c in kept if str(c["contract_id"]) in old_items}
    todo = [c["contract_id"] for c in kept if str(c["contract_id"]) not in items]
    errors = 0
    if todo:
        print(f"[合同] 星域 {region_id}：抓取 {len(todo)} 个合同明细 ...", file=sys.stderr)
        done, total = 0, len(todo)
        with ThreadPoolExecutor(max_workers=12) as pool:
            futs = [pool.submit(_fetch_contract_items, cid) for cid in todo]
            for fut in as_completed(futs):
                cid, data, err = fut.result()
                if data is not None:
                    items[str(cid)] = data
                else:
                    errors += 1
                done += 1
                if progress and (done % 10 == 0 or done == total):
                    try:
                        progress(done, total)
                    except Exception:
                        pass
    tmp = path + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"ts": now, "contracts": kept, "items": items}, f)
    os.replace(tmp, path)
    return kept, items, now, errors


def scan_contracts(uni, origin, type_id, mode="jumps", value=10, region_limit=None,
                   region_ids=None, force=False, ttl=CONTRACT_TTL, progress=None):
    """扫公开合同。
    region_ids：指定要扫的星域（必须在范围内才有效）；未指定时按距离取前 region_limit 个星域，
    region_limit 为 None 表示范围内全部星域。
    progress：可选回调 progress(阶段, 已完成, 总数, 说明文字)。"""
    scoped = scope_systems(uni, origin, mode, value)
    origin_region = uni.systems[origin]["region"]
    reg_info = regions_in_scope(uni, scoped, mode)
    ordered = [r["region_id"] for r in reg_info]
    if region_ids is not None:
        wanted = {str(r) for r in region_ids}
        selected = [r for r in ordered if r in wanted]
        if wanted and not selected:  # 给的星域都不在范围内时，退回起点所在星域
            selected = ordered[:1]
    elif region_limit:
        selected = ordered[:max(1, int(region_limit))]
    else:
        selected = list(ordered)
    skipped_regions = [r for r in ordered if r not in selected]

    rows, struct_rows = [], []
    total_contracts, item_errors, fetched_at = 0, 0, 0.0
    type_s = str(type_id)

    for idx, rid in enumerate(selected):
        rname = uni.region_names.get(rid, rid)
        if progress:
            try:
                progress("region", idx, len(selected), f"读取星域 {rname} 的公开合同列表")
            except Exception:
                pass
        contracts, items, ts, errs = fetch_region_contracts(
            rid, force=force, ttl=ttl,
            progress=(lambda d, t, n=rname: progress("items", d, t, f"抓取 {n} 星域合同明细 {d}/{t}"))
            if progress else None)
        fetched_at = max(fetched_at, ts)
        total_contracts += len(contracts)
        item_errors += errs
        for c in contracts:
            its = items.get(str(c["contract_id"]))
            if not its:
                continue
            included = [i for i in its if i.get("is_included", True)]
            tgt = [i for i in included if str(i.get("type_id")) == type_s]
            if not tgt:
                continue
            qty = sum(int(i.get("quantity") or 1) for i in tgt)
            if qty <= 0:
                continue
            price = float(c.get("price") or 0)
            is_auction = c.get("type") == "auction"
            buyout = c.get("buyout")
            buyout = float(buyout) if (is_auction and buyout) else None
            # 拍卖的 price 是当前出价，只有 buyout 才是能立刻成交的价格；
            # 折合单价优先用买断价，没有买断才退回当前出价。
            deal_price = buyout if buyout else price
            extra_lines = max(0, len(included) - len(tgt))
            lines = [{"type_id": int(i.get("type_id") or 0),
                      "qty": int(i.get("quantity") or 1),
                      "blueprint": bool(i.get("is_blueprint_copy"))} for i in included]
            row = {
                "contract_id": c["contract_id"],
                "type": c.get("type"),
                "price": price,
                "buyout": buyout,
                "deal_price": deal_price,
                "qty": qty,
                "unit_price": deal_price / qty,
                "unit_bid": price / qty if is_auction else None,
                "extra_lines": extra_lines,
                "blueprint_copy": any(i.get("is_blueprint_copy") for i in tgt),
                "expires": c.get("_exp_ts") or 0,
                "title": (c.get("title") or "")[:60],
                "region": rid,
                "region_name": rname,
                "lines": lines,
            }
            loc = str(c.get("start_location_id") or "")
            if loc.isdigit() and 60000000 <= int(loc) < 65000000:
                st = uni.stations.get(loc)
                if not st:
                    continue
                sid = st["system"]
                d = scoped.get(sid)
                if d is None:
                    continue
                row.update({
                    "station": st["name"], "station_id": loc, "system": sid,
                    "system_name": uni.systems[sid]["name"],
                    "sec": uni.systems[sid]["sec"],
                    "jumps": d["jumps"], "ly": d["ly"],
                    "cross_region": uni.systems[sid]["region"] != origin_region,
                })
                rows.append(row)
            else:
                row["structure_id"] = loc
                row["jumps"] = None
                row["ly"] = None
                row["cross_region"] = rid != origin_region
                struct_rows.append(row)

    rows.sort(key=lambda r: (r["unit_price"], _dist_key(r, mode)))
    struct_rows.sort(key=lambda r: r["unit_price"])
    flag_outliers(rows, "unit_price")
    flag_outliers(struct_rows, "unit_price")
    if progress:
        try:
            progress("region", len(selected), len(selected), "合同列表读取完成")
        except Exception:
            pass

    def _rg(r):
        return (r["region_id"], r["region_name"],
                r["min"]["jumps"] if mode == "jumps" else round(r["min"]["ly"], 2))

    return {
        "origin": origin,
        "origin_name": uni.systems[origin]["name"],
        "type_id": type_id,
        "mode": mode,
        "value": value,
        "max_jumps": value if mode == "jumps" else None,
        "selected_regions": [_rg(r) for r in reg_info if r["region_id"] in selected],
        "skipped_regions": [_rg(r) for r in reg_info if r["region_id"] in skipped_regions],
        "contracts_listed": total_contracts,
        "item_errors": item_errors,
        "rows": rows,
        "structure_rows": struct_rows[:10],
        "structure_count": len(struct_rows),
        "fetched_at": fetched_at,
    }


# ---------- 合同整包估值 / 捡漏 ----------

def load_global_prices(force=False):
    """全服日均价（ESI /markets/prices/），带 30 分钟磁盘缓存。"""
    path = os.path.join(CACHE_DIR, "global_prices.json")
    now = time.time()
    if not force and os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                c = json.load(f)
            if now - c.get("ts", 0) < GLOBAL_PRICE_TTL and c.get("prices"):
                return c["prices"]
        except Exception:
            pass
    data, _ = http_json(f"{ESI}/markets/prices/?datasource=tranquility", timeout=60)
    prices = {}
    for x in data:
        a = float(x.get("average_price") or 0)
        adj = float(x.get("adjusted_price") or 0)
        if a > 0 or adj > 0:
            prices[str(x["type_id"])] = {"average": a, "adjusted": adj}
    os.makedirs(CACHE_DIR, exist_ok=True)
    tmp = path + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"ts": now, "prices": prices}, f)
    os.replace(tmp, path)
    return prices


def robust_sell_price(orders):
    """从卖单里取「最低可信卖价」：先剔除低于中位价 15% 的疑似钓鱼单。"""
    prices = sorted(float(o["price"]) for o in orders if not o.get("is_buy_order"))
    if not prices:
        return None
    if len(prices) >= 5:
        median = prices[len(prices) // 2]
        kept = [p for p in prices if p >= median * OUTLIER_RATIO]
        if kept:
            prices = kept
    return prices[0]


def _local_min_sell(region_id, type_id, force=False):
    try:
        orders, _ = fetch_region_sell_orders(region_id, type_id, force=force)
    except Exception:
        return None
    return robust_sell_price(orders)


def _deal_level(ratio):
    if ratio is None:
        return "无法估价"
    if ratio <= DEAL_STRONG:
        return "强力捡漏"
    if ratio <= DEAL_GOOD:
        return "可捡漏"
    if ratio < 0.9:
        return "偏低"
    if ratio <= 1.1:
        return "接近市价"
    return "偏贵"


def value_contracts(rows, force=False, progress=None):
    """给合同整包估值并标记捡漏（原地写入 row["valuation"] 等字段）。

    估值口径：整包里每个物品按「合同所在星域最低可信卖单价」计；该物品在本星域没有卖单时，
    退回 ESI 全服日均价。整包估值 = Σ 单价 × 数量；折扣率 = 1 − 整包要价 ÷ 整包估值。
    蓝图不单独估值，标记为「蓝图不估价」。"""
    if not rows:
        return
    gp = load_global_prices(force=force)

    combos = set()
    for r in rows:
        for ln in r.get("lines", []):
            if ln.get("blueprint"):
                continue
            combos.add((r["region"], ln["type_id"]))
    combos = sorted(combos)

    local = {}
    fetch_list = combos[:MAX_VALUATION_FETCH]
    if fetch_list:
        total, done = len(fetch_list), 0
        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = {pool.submit(_local_min_sell, reg, tid, force): (reg, tid) for reg, tid in fetch_list}
            for fut in as_completed(futs):
                key = futs[fut]
                try:
                    local[key] = fut.result()
                except Exception:
                    local[key] = None
                done += 1
                if progress and (done % 5 == 0 or done == total):
                    try:
                        progress("valuation", done, total, f"拉取整包物品价格 {done}/{total}")
                    except Exception:
                        pass

    need_names = set()
    for r in rows:
        for ln in r.get("lines", []):
            need_names.add(ln["type_id"])
    names = type_names(need_names) if need_names else {}

    for r in rows:
        deal_price = float(r.get("deal_price") or 0)
        out_lines = []
        market_value = 0.0
        valued = unvalued = bp = 0
        for ln in r.get("lines", []):
            tid = ln["type_id"]
            qty = ln["qty"]
            name = names.get(tid, f"物品 {tid}")
            if ln.get("blueprint"):
                bp += 1
                out_lines.append({"type_id": tid, "name": name, "qty": qty, "blueprint": True,
                                  "unit": None, "value": None, "source": "蓝图不估价"})
                continue
            unit = local.get((r["region"], tid))
            source = "本星域最低卖单"
            if not unit:
                g = gp.get(str(tid)) or {}
                unit = g.get("average") or g.get("adjusted") or None
                source = "全服日均价" if unit else "无报价"
            if unit and unit > 0:
                val = unit * qty
                market_value += val
                valued += 1
                out_lines.append({"type_id": tid, "name": name, "qty": qty, "blueprint": False,
                                  "unit": unit, "value": val, "source": source})
            else:
                unvalued += 1
                out_lines.append({"type_id": tid, "name": name, "qty": qty, "blueprint": False,
                                  "unit": None, "value": None, "source": "无报价"})
        out_lines.sort(key=lambda x: (x["value"] if x["value"] is not None else -1), reverse=True)

        ratio = (deal_price / market_value) if market_value > 0 else None
        discount_pct = (1 - ratio) * 100 if ratio is not None else None
        level = _deal_level(ratio)
        r["lines"] = out_lines
        r["valuation"] = {
            "market_value": market_value if market_value > 0 else None,
            "ratio": ratio,
            "discount_pct": discount_pct,
            "level": level,
            "good_deal": bool(ratio is not None and ratio <= DEAL_GOOD),
            "strong_deal": bool(ratio is not None and ratio <= DEAL_STRONG),
            "lines_valued": valued,
            "lines_unvalued": unvalued,
            "lines_blueprint": bp,
            "lines_total": len(out_lines),
        }
        r["market_value"] = market_value if market_value > 0 else None
        r["ratio"] = ratio
        r["discount_pct"] = discount_pct
        r["deal_level"] = level
        r["good_deal"] = bool(ratio is not None and ratio <= DEAL_GOOD)
        r["strong_deal"] = bool(ratio is not None and ratio <= DEAL_STRONG)


# ---------- 输出（命令行） ----------

def band_best(rows, value, mode="jumps"):
    """按距离分档的最低价。"""
    if mode == "ly":
        points = [x for x in (1, 2, 3, 5, 8, 10, 15) if x < value] + [value]
    else:
        points = sorted(set([x for x in (2, 4, 8) if x < value] + [int(value)]))
    bands = []
    for b in points:
        if mode == "ly":
            cand = [r for r in rows if r.get("ly") is not None and r["ly"] <= b + 1e-9]
        else:
            cand = [r for r in rows if r.get("jumps") is not None and r["jumps"] <= b]
        if cand:
            key = "ly" if mode == "ly" else "jumps"
            bands.append((b, min(cand, key=lambda r: (r["price"], r[key]))))
    return bands


def print_report(res, type_label):
    rows = res["rows"]
    mode = res.get("mode") or "jumps"
    value = res.get("value", res.get("max_jumps"))
    ts = res["fetched_at"]
    tstr = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) if ts else "?"
    print()
    print(f"物品：{type_label}（编号 {res['type_id']}）")
    print(f"起点：{res['origin_name']}（{res['origin']}）  |  星域 {res['origin_region_name']}  |  安全 {res['origin_sec']:.2f}")
    print(f"范围：{dist_text(value, mode)}以内  |  覆盖星系 {res.get('systems_count', '?')} 个  |  星域：" +
          "、".join(f"{n}({rid})" for rid, n in res["regions"]))
    print(f"卖单快照：{tstr}  |  有效 NPC 站卖单 {res['valid_orders']} 条  |  "
          f"跳过建筑挂单 {res['skipped_structures']} 条（建筑位置不公开）")
    print()

    if not rows:
        print("范围内没有可买的 NPC 站卖单。可以加大范围，或确认物品名称。")
        return

    flag_outliers(rows)
    core = [r for r in rows if not r.get("suspicious")] or rows
    cheapest = min(core, key=lambda r: (r["price"], r["ly"] if mode == "ly" else r["jumps"]))
    nearest = min(core, key=lambda r: ((r["ly"] if mode == "ly" else r["jumps"]), r["price"]))
    print("【结论】")
    print(f"  最近有货：{dist_text(nearest['ly'] if mode == 'ly' else nearest['jumps'], mode)} → "
          f"{nearest['system_name']}（{nearest['sec']:.2f}） {nearest['station']}，"
          f"{fmt_isk(nearest['price'])} ISK × {nearest['vol']}")
    print(f"  最便宜  ：{dist_text(cheapest['ly'] if mode == 'ly' else cheapest['jumps'], mode)} → "
          f"{cheapest['system_name']}（{cheapest['sec']:.2f}） {cheapest['station']}，"
          f"{fmt_isk(cheapest['price'])} ISK × {cheapest['vol']}")
    if nearest["price"] > 0 and cheapest["price"] < nearest["price"]:
        print(f"  更远可省：{fmt_isk(nearest['price'] - cheapest['price'])} ISK/个"
              f"（{(1 - cheapest['price'] / nearest['price']) * 100:.1f}%）")
    odd = [r for r in rows if r.get("suspicious")]
    if odd:
        odd.sort(key=lambda r: (r["price"], r["ly"] if mode == "ly" else r["jumps"]))
        preview = "；".join(
            f"{fmt_isk(r['price'])} ISK × {r['vol']}（{r['system_name']}，"
            f"{dist_text(r['ly'] if mode == 'ly' else r['jumps'], mode)}）" for r in odd[:3])
        print(f"  [注意] 另有 {len(odd)} 条远低于行情的挂单未计入上面结论：{preview}"
              + (" …" if len(odd) > 3 else ""))
        print("         这类单通常是挂错价或钓鱼单（数量极少），下单前务必看清价格与数量。")
    print()

    print("【按距离分档的最低价】")
    for b, r in band_best(core, value, mode):
        d = r["ly"] if mode == "ly" else r["jumps"]
        label = f"≤{b:.0f} 光年" if mode == "ly" else f"≤{int(b):<2} 跳"
        print(f"  {label}：{pad(fmt_isk(r['price']), 12, True)} ISK  "
              f"{pad(r['system_name'], 14)}  {pad(r['station'], 44)}  {dist_text(d, mode)}")
    print()

    print("【全部候选（按价格升序，同站取最低价档）】")
    dhead = "光年" if mode == "ly" else "跳数"
    head = (pad("#", 3) + pad("价格(ISK)", 13, True) + "  " + pad("数量", 10, True) + "  "
            + pad(dhead, 6, True) + "  " + pad("星系", 15) + pad("安全", 5, True) + "  "
            + pad("空间站", 44) + "  " + pad("星域", 16) + "  " + "备注")
    print(head)
    print("-" * _width(head))
    limit = res.get("limit") or 15
    for i, r in enumerate(rows[:limit], 1):
        notes = []
        if r.get("cross_region"):
            notes.append("跨星域")
        if r.get("suspicious"):
            notes.append("疑低价")
        dv = r["ly"] if mode == "ly" else (r["jumps"] if r["jumps"] is not None else "?")
        dstr = f"{dv:.2f}" if mode == "ly" else str(dv)
        print(pad(i, 3) + pad(fmt_isk(r["price"]), 13, True) + "  "
              + pad(f"{r['vol']:,}", 10, True) + "  "
              + pad(dstr, 6, True) + "  "
              + pad(r["system_name"], 15) + pad(f"{r['sec']:.2f}", 5, True) + "  "
              + pad(r["station"], 44) + "  " + pad(r["region_name"], 16) + "  " + "、".join(notes))
    if len(rows) > limit:
        print(f"... 还有 {len(rows) - limit} 个站点，用 --limit 调整显示数量")
    print()
    print("提示：市场按星域隔离，标「跨星域」的单需要本人飞到该空间站才能买；")
    print("      玩家建筑（Citadel）的便宜单未纳入，如需纳入需要 ESI SSO 令牌解析建筑位置。")


def fmt_remaining(exp_ts):
    if not exp_ts:
        return "?"
    d = exp_ts - time.time()
    if d <= 0:
        return "已过期"
    if d >= 86400:
        return f"{int(d // 86400)}天"
    if d >= 3600:
        return f"{int(d // 3600)}小时"
    return f"{max(1, int(d // 60))}分"


def contract_kind_label(r):
    if r["type"] == "item_exchange":
        return "一口价"
    return "拍卖·买断" if r.get("buyout") else "拍卖·出价"


def print_contract_report(cres, market_res=None, type_label="", limit=10):
    rows = cres["rows"]
    mode = cres.get("mode") or "jumps"
    value = cres.get("value", cres.get("max_jumps"))
    tstr = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(cres["fetched_at"])) if cres["fetched_at"] else "?"
    print()
    if market_res is None:
        print(f"物品：{type_label}（编号 {cres['type_id']}）")
        print(f"起点：{cres['origin_name']}（{cres['origin']}）  |  范围 {dist_text(value, mode)}以内")
    print("【公开合同：一口价 + 拍卖】")
    print("  扫描星域：" + "、".join(
        f"{n}({rid}，最近 {dist_text(d, mode)})" for rid, n, d in cres["selected_regions"]))
    print(f"  合同快照：{tstr}  |  未过期公开合同 {cres['contracts_listed']} 条  |  "
          f"含目标的 NPC 站合同 {len(rows)} 条  |  建筑合同 {cres['structure_count']} 条（位置无法解析）"
          + (f"  |  明细抓取失败 {cres['item_errors']} 条" if cres["item_errors"] else ""))
    if cres["skipped_regions"]:
        print("  未扫描星域（--contract-regions 调大可覆盖）：" +
              "、".join(f"{n}(最近 {dist_text(d, mode)})" for _, n, d in cres["skipped_regions"][:8]) +
              (" ..." if len(cres["skipped_regions"]) > 8 else ""))
    print()

    if not rows:
        print("这些星域的 NPC 站合同里没有包含该物品的公开合同。")
        print("可以加大 --contract-regions，或看下面的建筑合同。")
    else:
        flag_outliers(rows, "unit_price")
        core = [r for r in rows if not r.get("suspicious")] or rows
        cheapest = min(core, key=lambda r: (r["unit_price"], r["ly"] if mode == "ly" else r["jumps"]))
        nearest = min(core, key=lambda r: ((r["ly"] if mode == "ly" else r["jumps"]), r["unit_price"]))
        print("【合同结论】")
        for label, r in (("最近合同", nearest), ("最便宜  ", cheapest)):
            if r["type"] == "item_exchange":
                pay = f"一口价 {fmt_isk(r['price'])} ISK"
            elif r.get("buyout"):
                pay = f"拍卖 当前出价 {fmt_isk(r['price'])} / 买断 {fmt_isk(r['buyout'])} ISK"
            else:
                pay = f"拍卖 当前出价 {fmt_isk(r['price'])} ISK（无买断价）"
            d = r["ly"] if mode == "ly" else r["jumps"]
            print(f"  {label}：{dist_text(d, mode)} → {r['system_name']}（{r['sec']:.2f}） {r['station']}")
            print(f"            折合 {fmt_isk(r['unit_price'])} ISK/个 | 目标 ×{r['qty']} | {pay}"
                  f" | 到期剩 {fmt_remaining(r['expires'])}"
                  + (f" | 另含 {r['extra_lines']} 行其它物品" if r["extra_lines"] else " | 仅目标物品")
                  + (" | 蓝图" if r["blueprint_copy"] else ""))
        odd = [r for r in rows if r.get("suspicious")]
        if odd:
            odd.sort(key=lambda r: r["unit_price"])
            preview = "；".join(
                f"{fmt_isk(r['unit_price'])} ISK/个（{r['system_name']}，"
                f"{dist_text(r['ly'] if mode == 'ly' else r['jumps'], mode)}）" for r in odd[:3])
            print(f"  [注意] 另有 {len(odd)} 条折合单价远低于其它合同的单未计入结论：{preview}"
                  + (" …" if len(odd) > 3 else ""))
            print("         多为整包含别的物品/拍卖起拍价，买前核对内容。")
        if market_res and market_res.get("rows"):
            mrows = [x for x in market_res["rows"] if not x.get("suspicious")] or market_res["rows"]
            m = min(mrows, key=lambda x: (x["price"], x["ly"] if mode == "ly" else x["jumps"]))
            print(f"  对比市场最低卖单：{fmt_isk(m['price'])} ISK/个（{m['system_name']}，"
                  f"{dist_text(m['ly'] if mode == 'ly' else m['jumps'], mode)}）")
            if m["price"] > 0 and cheapest["unit_price"] < m["price"]:
                print(f"  → 合同最优比市场最低便宜 {(1 - cheapest['unit_price'] / m['price']) * 100:.1f}%")
            elif m["price"] > 0:
                print(f"  → 合同最优反而比市场最低贵 {(cheapest['unit_price'] / m['price'] - 1) * 100:.1f}%")
        print()

        print("【NPC 站合同（按折合单价升序）】")
        head = (pad("#", 3) + pad("折合单价", 12, True) + "  " + pad("类型", 10) + "  "
                + pad("目标数", 6, True) + "  " + pad("整包价", 12, True) + "  "
                + pad("折扣", 7, True) + "  "
                + pad("跳数", 4, True) + "  " + pad("星系", 14) + pad("安全", 5, True) + "  "
                + pad("空间站", 40) + "  " + pad("星域", 14) + "  " + pad("包内", 10) + "  "
                + "到期")
        print(head)
        print("-" * _width(head))
        for i, r in enumerate(rows[:limit], 1):
            kind = contract_kind_label(r)
            bundle = "仅目标" if not r["extra_lines"] else f"另{r['extra_lines']}行"
            if r["blueprint_copy"]:
                bundle += "/蓝图"
            disc = f"-{r['discount_pct']:.0f}%" if r.get("discount_pct") is not None else "—"
            if r.get("strong_deal"):
                disc = "★" + disc
            elif r.get("good_deal"):
                disc = "+" + disc
            d = r["ly"] if mode == "ly" else r["jumps"]
            dstr = f"{d:.2f}" if mode == "ly" else str(d)
            print(pad(i, 3) + pad(fmt_isk(r["unit_price"]), 12, True) + "  " + pad(kind, 10) + "  "
                  + pad(r["qty"], 6, True) + "  " + pad(fmt_isk(r["deal_price"]), 12, True) + "  "
                  + pad(disc, 7, True) + "  "
                  + pad(dstr, 4, True) + "  "
                  + pad(r["system_name"], 14) + pad(f"{r['sec']:.2f}", 5, True) + "  "
                  + pad(r["station"], 40) + "  " + pad(r["region_name"], 14) + "  "
                  + pad(bundle, 10) + "  " + fmt_remaining(r["expires"]))
        if len(rows) > limit:
            print(f"... 还有 {len(rows) - limit} 条，用 --contract-limit 调整显示数量")
        print()

        deals = [r for r in rows if r.get("good_deal")]
        if deals:
            deals.sort(key=lambda r: (r["ratio"], r["unit_price"]))
            print(f"【捡漏提醒：整包要价 ≤ 整包估值的 {DEAL_GOOD * 100:.0f}%（★ 为 ≤ {DEAL_STRONG * 100:.0f}%）】")
            for r in deals[:8]:
                star = "★ 强力捡漏" if r.get("strong_deal") else "+ 可捡漏"
                v = r["valuation"]
                d = r["ly"] if mode == "ly" else r["jumps"]
                print(f"  {star}  合同 #{r['contract_id']} | {contract_kind_label(r)} | "
                      f"整包价 {fmt_isk(r['deal_price'])} ISK | 整包估值 {fmt_isk(v['market_value'])} ISK | "
                      f"折扣 -{v['discount_pct']:.1f}%")
                print(f"      位置：{dist_text(d, mode)} → {r['system_name']}（{r['sec']:.2f}） {r['station']} | "
                      f"到期剩 {fmt_remaining(r['expires'])}")
                top = [x for x in r["lines"] if x.get("value")][:3]
                if top:
                    print("      主要物品：" + "；".join(
                        f"{x['name']} ×{x['qty']} ≈ {fmt_isk(x['value'])}（{x['source']}）" for x in top))
                if v["lines_unvalued"] or v["lines_blueprint"]:
                    print(f"      另：{v['lines_unvalued']} 行无报价物品、{v['lines_blueprint']} 行蓝图未计入估值")
            if len(deals) > 8:
                print(f"  ... 还有 {len(deals) - 8} 条捡漏合同，见网页端或 --json 输出")
            print()
        else:
            print(f"【捡漏提醒】没有整包要价低于估值 {DEAL_GOOD * 100:.0f}% 的合同。")
            print()

    print("【合同表说明】折扣 = 1 − 整包要价 ÷ 整包估值；整包估值按合同所在星域最低卖单逐项计"
          "（无卖单用全服日均价）。")
    print("      拍卖优先按买断价折算（无买断价才用当前出价，标「拍卖·出价」）；"
          "整包可能有其它物品，买前核对明细；private/公司合同不公开。")

    if cres["structure_rows"]:
        print()
        print("【建筑合同（位置无法公开解析，仅参考价格）】")
        head = (pad("#", 3) + pad("折合单价", 12, True) + "  " + pad("类型", 10) + "  "
                + pad("目标数", 6, True) + "  " + pad("整包价", 12, True) + "  "
                + pad("星域", 14) + "  " + pad("到期", 7) + "  " + "标题")
        print(head)
        for i, r in enumerate(cres["structure_rows"][:5], 1):
            kind = contract_kind_label(r)
            print(pad(i, 3) + pad(fmt_isk(r["unit_price"]), 12, True) + "  " + pad(kind, 10) + "  "
                  + pad(r["qty"], 6, True) + "  " + pad(fmt_isk(r["deal_price"]), 12, True) + "  "
                  + pad(r["region_name"], 14) + "  " + pad(fmt_remaining(r["expires"]), 7) + "  "
                  + pad(r["title"], 40))
        print("  （只知星域、不知具体星系/距离；要算距离需 ESI SSO 令牌）")


def main():
    _fix_stdio()
    ap = argparse.ArgumentParser(
        description="EVE 欧服附近市场挂单 / 公开合同 查询与捡漏分析：给定物品和当前位置，列出附近可买的卖单与合同。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="例子：\n"
               "  python eve_nearby.py \"停滞缠绕光束 I\" --from Ontorn --max-jumps 10\n"
               "  python eve_nearby.py \"毒蜥级\" --from Ontorn --max-ly 7 --contracts\n"
               "  python eve_nearby.py 526 --from Rens --json",
    )
    ap.add_argument("item", help="物品名（中文/英文全名）或物品编号")
    ap.add_argument("--from", dest="origin", default="Ontorn", help="你的当前位置：星系名或星系编号（默认 Ontorn 昂托恩）")
    ap.add_argument("--mode", choices=("jumps", "ly"), default=None,
                    help="距离口径：jumps=星门跳跃数（默认），ly=旗舰光年（直线距离）")
    ap.add_argument("--max-jumps", type=int, default=None, help="最大星门跳跃数（默认 10）")
    ap.add_argument("--max-ly", type=float, default=None, help="最大光年距离（旗舰跃迁，如 7）")
    ap.add_argument("--limit", type=int, default=15, help="市场结果最多显示多少个站点（默认 15）")
    ap.add_argument("--json", action="store_true", help="输出 JSON，便于脚本处理")
    ap.add_argument("--refresh", action="store_true", help="忽略缓存强制重拉")
    ap.add_argument("--refresh-static", action="store_true", help="重新下载静态星图 CSV")
    ap.add_argument("--contracts", action="store_true", help="同时扫描公开合同（并做整包估价与捡漏判定）")
    ap.add_argument("--contracts-only", action="store_true", help="只扫公开合同，不查市场挂单")
    ap.add_argument("--contract-regions", type=int, default=1,
                    help="只扫最近的 N 个星域的合同（默认 1；0 表示范围内全部星域）")
    ap.add_argument("--contract-ttl", type=int, default=CONTRACT_TTL,
                    help="合同列表缓存秒数（默认 3600；合同物品明细命中后永久复用）")
    ap.add_argument("--contract-limit", type=int, default=10, help="合同表最多显示行数（默认 10）")
    ap.add_argument("--no-valuation", action="store_true", help="跳过合同整包估价与捡漏判定（更快）")
    args = ap.parse_args()

    if args.max_ly is not None:
        mode, value = "ly", float(args.max_ly)
    elif args.mode == "ly":
        mode, value = "ly", float(args.max_jumps if args.max_jumps is not None else 7)
    else:
        mode, value = "jumps", int(args.max_jumps if args.max_jumps is not None else 10)

    ensure_static_data(force=args.refresh_static)
    uni = Universe()
    try:
        origin = resolve_system(uni, args.origin)
        type_id, type_name = resolve_type(uni, args.item)
    except SystemExit as e:
        print(str(e), file=sys.stderr)
        sys.exit(1)
    type_label = type_name if not str(type_name).startswith("物品") else args.item

    market_res, cres = None, None
    if not args.contracts_only:
        market_res = scan(uni, origin, type_id, mode, value, force=args.refresh)
        market_res["limit"] = args.limit
    if args.contracts or args.contracts_only:
        cres = scan_contracts(uni, origin, type_id, mode, value,
                              region_limit=args.contract_regions or None,
                              force=args.refresh, ttl=args.contract_ttl)
        if cres["rows"] and not args.no_valuation:
            value_contracts(cres["rows"], force=args.refresh)

    if market_res is not None:
        res = market_res
    else:
        oreg = uni.systems[origin]["region"]
        res = {
            "origin": origin, "origin_name": uni.systems[origin]["name"],
            "origin_region": oreg, "origin_region_name": uni.region_names.get(oreg, oreg),
            "origin_sec": uni.systems[origin]["sec"],
            "type_id": type_id, "mode": mode, "value": value,
        }
    if cres is not None:
        res["contracts"] = cres

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        if market_res is not None:
            print_report(market_res, type_label)
        if cres is not None:
            print_contract_report(cres, market_res=market_res, type_label=type_label,
                                  limit=args.contract_limit)


if __name__ == "__main__":
    main()
