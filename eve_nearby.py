#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
EVE 欧服（Tranquility）"哪里近、哪里便宜" 市场速查

用法示例：
    python eve_nearby.py "停滞缠绕光束 I" --from Ontorn --max-jumps 10
    python eve_nearby.py "Stasis Webifier I" --from 30002091 --max-jumps 6 --limit 10
    python eve_nearby.py 526 --from Rens --json
    python eve_nearby.py "停滞缠绕光束 I" --from Ontorn --contracts
    python eve_nearby.py "停滞缠绕光束 I" --from Ontorn --contracts-only --contract-regions 2

合同：--contracts 会用 /contracts/public/{region}/ 拉取公开合同（item_exchange + auction），
逐个拉物品明细并永久缓存；只扫最近的 --contract-regions 个星域（默认 1），因为单个大星域
可能有上千个合同、每个都要一次明细请求。玩家建筑里的合同位置 ESI 不公开（需 SSO），
能读到内容/价格但算不出跳数，会单独列为「位置未知」。

原理：拉取静态星图（Fuzzwork 的 SDE CSV，首次自动下载）建跳跃图 → 从你的星系 BFS 出
每个星系的跳数 → 只查询 max-jumps 范围内出现的星域的卖单（ESI，5 分钟缓存）→
解析空间站所在星系 → 按「价格 + 跳数」给出可买清单。

限制说明：
* 卖单来自 NPC 空间站。玩家建筑（Citadel 等）的挂单也混在星域订单接口里，但 ESI 不公开
  建筑 ID → 星系 的对应关系（需要 SSO 令牌），本工具会跳过并提示跳过数量。
* 市场按星域隔离：跨星域的单必须本人飞到该星域的空间站才能买，表中用「跨」标注。
* ESI 限流（2026-02 起）：market-orders 组 12000 token、2 token/次，缓存 5 分钟；
  本工具只按物品+星域查询，正常使用远低于限额。
"""
import argparse
import csv
import json
import os
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

ESI = "https://esi.evetech.net/latest"
DUMP = "https://www.fuzzwork.co.uk/dump/latest/csv"
UA = "eve-nearby-market/1.0 (personal market lookup; python-urllib)"
DATA_FILES = {
    "mapSolarSystems.csv": 1_500_000,
    "mapSolarSystemJumps.csv": 500_000,
    "mapRegions.csv": 8_000,
    "staStations.csv": 800_000,
}
ORDER_TTL = 300  # 秒，与 ESI 的 5 分钟缓存对齐
CONTRACT_TTL = 3600  # 秒：公开合同列表缓存 1 小时；合同物品明细不可变，命中后永久复用
CACHE_DIR = os.environ.get("EVE_NEARBY_CACHE") or os.path.join(os.path.expanduser("~"), ".eve_nearby_cache")
OUTLIER_RATIO = 0.15  # 低于同批中位价该比例的挂单标记为可疑低价（挂错价/钓鱼单）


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
        self.systems = {}      # sid -> {name, sec, region, constellation}
        self.region_names = {}
        self.stations = {}     # station_id -> {name, system}
        self.adj = defaultdict(set)

        p = os.path.join(CACHE_DIR, "mapRegions.csv")
        with open(p, encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                self.region_names[r["regionID"]] = r["regionName"]

        p = os.path.join(CACHE_DIR, "mapSolarSystems.csv")
        with open(p, encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                self.systems[r["solarSystemID"]] = {
                    "name": r["solarSystemName"],
                    "sec": float(r["security"] or 0),
                    "region": r["regionID"],
                    "constellation": r["constellationID"],
                }

        p = os.path.join(CACHE_DIR, "mapSolarSystemJumps.csv")
        with open(p, encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                a, b = r["fromSolarSystemID"], r["toSolarSystemID"]
                if a in self.systems and b in self.systems:
                    self.adj[a].add(b)
                    self.adj[b].add(a)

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


# ---------- ESI 解析 ----------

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
        raise SystemExit(f"找不到星系 ID：{text}（只支持 K 空间常规星系）")
    low = text.casefold()
    for sid, s in uni.systems.items():
        if s["name"].casefold() == low:
            return sid
    data = esi_lookup_names(text)
    for s in data.get("systems", []) or []:
        if str(s["id"]) in uni.systems:
            return str(s["id"])
    raise SystemExit(f"找不到星系：{text}")


def resolve_type(uni, text):
    text = str(text).strip()
    if text.isdigit():
        try:
            data, _ = http_json(f"{ESI}/universe/types/{text}/?datasource=tranquility")
            return int(text), data.get("name", f"type_id {text}")
        except Exception:
            return int(text), f"type_id {text}"
    for lang in ("zh", "en"):
        data = esi_lookup_names(text, lang)
        types = data.get("inventory_types") or []
        if types:
            t = types[0]
            return int(t["id"]), t.get("name", text)
    raise SystemExit(f"找不到物品：{text}（试试完整名称，如「停滞缠绕光束 I」，或直接给 type_id）")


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
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"ts": now, "orders": orders}, f)
    return orders, now


def scan(uni, origin, type_id, max_jumps, force=False, quiet=False):
    dist = jump_distances(uni, origin, max_jumps)
    regions = sorted({uni.systems[s]["region"] for s in dist})
    origin_region = uni.systems[origin]["region"]

    groups = {}          # station_id -> 该站最低卖价那一档的汇总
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
            if not (loc.isdigit() and 60000000 <= int(loc) < 65000000):  # 玩家建筑/其他，无法公开解析位置
                skipped_structures += 1
                continue
            st = uni.stations.get(loc)
            if not st:
                continue
            sid = st["system"]
            d = dist.get(sid)
            if d is None or d > max_jumps:
                continue
            raw_valid += 1
            g = groups.get(loc)
            price = float(o["price"])
            vol = int(o.get("volume_remain", 0))
            if g is None:
                g = groups[loc] = {
                    "price": price, "vol": vol,
                    "station": st["name"], "system": sid,
                    "system_name": uni.systems[sid]["name"],
                    "sec": uni.systems[sid]["sec"],
                    "region": uni.systems[sid]["region"],
                    "region_name": uni.region_names.get(uni.systems[sid]["region"], uni.systems[sid]["region"]),
                    "jumps": d,
                    "cross_region": uni.systems[sid]["region"] != origin_region,
                    "orders": 0,
                }
            if price < g["price"]:
                g["price"], g["vol"] = price, vol
                g["orders"] = 1
            elif price == g["price"]:
                g["vol"] += vol
                g["orders"] += 1

    rows = sorted(groups.values(), key=lambda r: (r["price"], r["jumps"]))
    for r in rows:
        r["station_id"] = ""
    return {
        "origin": origin,
        "origin_name": uni.systems[origin]["name"],
        "origin_region": origin_region,
        "origin_region_name": uni.region_names.get(origin_region, origin_region),
        "origin_sec": uni.systems[origin]["sec"],
        "type_id": type_id,
        "max_jumps": max_jumps,
        "regions": [(r, uni.region_names.get(r, r)) for r in regions],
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


def fetch_region_contracts(region_id, force=False, ttl=CONTRACT_TTL):
    """返回 (contracts, items, ts, errors)：
    contracts 为该星域未过期的 item_exchange/auction 公开合同；items 为 {contract_id: 明细列表}。"""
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
        with ThreadPoolExecutor(max_workers=6) as pool:
            for cid, data, err in pool.map(_fetch_contract_items, todo):
                if data is not None:
                    items[str(cid)] = data
                else:
                    errors += 1
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"ts": now, "contracts": kept, "items": items}, f)
    return kept, items, now, errors


def scan_contracts(uni, origin, type_id, max_jumps, region_limit=1, force=False, ttl=CONTRACT_TTL):
    dist = jump_distances(uni, origin, max_jumps)
    origin_region = uni.systems[origin]["region"]
    reg_min = {}
    for sid in dist:
        rid = uni.systems[sid]["region"]
        reg_min[rid] = min(reg_min.get(rid, 10 ** 9), dist[sid])
    ordered = [rid for rid, _ in sorted(reg_min.items(), key=lambda kv: (kv[1], kv[0]))]
    selected = ordered[:max(1, region_limit)]
    skipped_regions = [r for r in ordered if r not in selected]

    rows, struct_rows = [], []
    total_contracts, item_errors, fetched_at = 0, 0, 0.0
    type_s = str(type_id)

    for rid in selected:
        contracts, items, ts, errs = fetch_region_contracts(rid, force=force, ttl=ttl)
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
                "region_name": uni.region_names.get(rid, rid),
            }
            loc = str(c.get("start_location_id") or "")
            if loc.isdigit() and 60000000 <= int(loc) < 65000000:
                st = uni.stations.get(loc)
                if not st:
                    continue
                sid = st["system"]
                d = dist.get(sid)
                if d is None or d > max_jumps:
                    continue
                row.update({
                    "station": st["name"], "system": sid,
                    "system_name": uni.systems[sid]["name"],
                    "sec": uni.systems[sid]["sec"],
                    "jumps": d,
                    "cross_region": uni.systems[sid]["region"] != origin_region,
                })
                rows.append(row)
            else:
                row["structure_id"] = loc
                struct_rows.append(row)

    rows.sort(key=lambda r: (r["unit_price"], r["jumps"]))
    struct_rows.sort(key=lambda r: r["unit_price"])
    flag_outliers(rows, "unit_price")
    flag_outliers(struct_rows, "unit_price")
    return {
        "origin": origin,
        "origin_name": uni.systems[origin]["name"],
        "type_id": type_id,
        "max_jumps": max_jumps,
        "selected_regions": [(r, uni.region_names.get(r, r), reg_min[r]) for r in selected],
        "skipped_regions": [(r, uni.region_names.get(r, r), reg_min[r]) for r in skipped_regions],
        "contracts_listed": total_contracts,
        "item_errors": item_errors,
        "rows": rows,
        "structure_rows": struct_rows[:10],
        "structure_count": len(struct_rows),
        "fetched_at": fetched_at,
    }


# ---------- 输出 ----------

def band_best(rows, max_jumps):
    bands = []
    for b in sorted(set([x for x in (2, 4, 8) if x < max_jumps] + [max_jumps])):
        cand = [r for r in rows if r["jumps"] <= b]
        if cand:
            bands.append((b, min(cand, key=lambda r: (r["price"], r["jumps"]))))
    return bands


def print_report(res, type_label):
    rows = res["rows"]
    ts = res["fetched_at"]
    tstr = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) if ts else "?"
    print()
    print(f"物品：{type_label} (type_id {res['type_id']})")
    print(f"起点：{res['origin_name']} ({res['origin']})  |  星域 {res['origin_region_name']}  |  安全 {res['origin_sec']:.2f}")
    print(f"范围：≤{res['max_jumps']} 跳  |  覆盖星域：" +
          "、".join(f"{n}({rid})" for rid, n in res["regions"]))
    print(f"卖单快照：{tstr}  |  有效 NPC 站卖单 {res['valid_orders']} 条  |  "
          f"跳过建筑挂单 {res['skipped_structures']} 条（无法公开解析位置）")
    print()

    if not rows:
        print("范围内没有可买的 NPC 站卖单。可以加大 --max-jumps，或确认物品名称。")
        return

    flag_outliers(rows)
    core = [r for r in rows if not r.get("suspicious")] or rows
    cheapest = min(core, key=lambda r: (r["price"], r["jumps"]))
    nearest = min(core, key=lambda r: (r["jumps"], r["price"]))
    print("【结论】")
    print(f"  最近有货：{nearest['jumps']} 跳 → {nearest['system_name']}（{nearest['sec']:.2f}）"
          f" {nearest['station']}，{fmt_isk(nearest['price'])} ISK × {nearest['vol']}")
    print(f"  最便宜  ：{cheapest['jumps']} 跳 → {cheapest['system_name']}（{cheapest['sec']:.2f}）"
          f" {cheapest['station']}，{fmt_isk(cheapest['price'])} ISK × {cheapest['vol']}")
    if nearest["price"] > 0 and cheapest["price"] < nearest["price"]:
        print(f"  多跑 {cheapest['jumps'] - nearest['jumps']} 跳可省 "
              f"{fmt_isk(nearest['price'] - cheapest['price'])} ISK/个"
              f"（{(1 - cheapest['price'] / nearest['price']) * 100:.1f}%）")
    odd = [r for r in rows if r.get("suspicious")]
    if odd:
        odd.sort(key=lambda r: (r["price"], r["jumps"]))
        preview = "；".join(f"{fmt_isk(r['price'])} ISK × {r['vol']}（{r['system_name']}，{r['jumps']} 跳）"
                           for r in odd[:3])
        print(f"  [注意] 另有 {len(odd)} 条远低于行情的挂单未计入上面结论：{preview}"
              + (" …" if len(odd) > 3 else ""))
        print("     这类单通常是挂错价或钓鱼单（数量极少、无成交），下单前务必看清价格与数量。")
    print()

    print("【按距离分档的最低价】")
    for b, r in band_best(core, res["max_jumps"]):
        print(f"  ≤{b:<2} 跳：{pad(fmt_isk(r['price']), 12, True)} ISK  "
              f"{pad(r['system_name'], 14)}  {pad(r['station'], 44)}  {r['jumps']} 跳")
    print()

    print("【全部候选（按价格升序，同站取最低价档）】")
    head = (pad("#", 3) + pad("价格(ISK)", 13, True) + "  " + pad("数量", 10, True) + "  "
            + pad("跳数", 4, True) + "  " + pad("星系", 15) + pad("安全", 5, True) + "  "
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
        note = "、".join(notes)
        print(pad(i, 3) + pad(fmt_isk(r["price"]), 13, True) + "  "
              + pad(f"{r['vol']:,}", 10, True) + "  "
              + pad(r["jumps"], 4, True) + "  "
              + pad(r["system_name"], 15) + pad(f"{r['sec']:.2f}", 5, True) + "  "
              + pad(r["station"], 44) + "  " + pad(r["region_name"], 16) + "  " + note)
    if len(rows) > limit:
        print(f"... 还有 {len(rows) - limit} 个站点，用 --limit 调整显示数量")
    print()
    print("提示：市场按星域隔离，标「跨星域」的单需要本人飞到该空间站所在星域才能买；")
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


def print_contract_report(cres, market_res=None, type_label="", limit=10):
    rows = cres["rows"]
    tstr = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(cres["fetched_at"])) if cres["fetched_at"] else "?"
    print()
    if market_res is None:
        print(f"物品：{type_label} (type_id {cres['type_id']})")
        print(f"起点：{cres['origin_name']} ({cres['origin']})  |  最大跳跃 {cres['max_jumps']}")
    print("【公开合同：item_exchange + auction】")
    print("  扫描星域：" + "、".join(f"{n}({rid}, 最近 {d} 跳)" for rid, n, d in cres["selected_regions"]))
    print(f"  合同快照：{tstr}  |  未过期公开合同 {cres['contracts_listed']} 条  |  "
          f"含目标的 NPC 站合同 {len(rows)} 条  |  建筑合同 {cres['structure_count']} 条（位置未解析）"
          + (f"  |  明细抓取失败 {cres['item_errors']} 条" if cres["item_errors"] else ""))
    if cres["skipped_regions"]:
        print("  未扫描星域（--contract-regions 调大可覆盖）：" +
              "、".join(f"{n}(最近 {d} 跳)" for _, n, d in cres["skipped_regions"][:8]) +
              (" ..." if len(cres["skipped_regions"]) > 8 else ""))
    print()

    if not rows:
        print("这些星域的 NPC 站合同里没有包含该物品的公开合同。")
        print("可以加大 --contract-regions / --max-jumps，或看下面的建筑合同。")
    else:
        flag_outliers(rows, "unit_price")
        core = [r for r in rows if not r.get("suspicious")] or rows
        cheapest = min(core, key=lambda r: (r["unit_price"], r["jumps"]))
        nearest = min(core, key=lambda r: (r["jumps"], r["unit_price"]))
        print("【合同结论】")
        for label, r in (("最近合同", nearest), ("最便宜  ", cheapest)):
            if r["type"] == "item_exchange":
                pay = f"一口价 {fmt_isk(r['price'])} ISK"
            elif r.get("buyout"):
                pay = f"拍卖 当前出价 {fmt_isk(r['price'])} / 买断 {fmt_isk(r['buyout'])} ISK"
            else:
                pay = f"拍卖 当前出价 {fmt_isk(r['price'])} ISK（无买断价）"
            print(f"  {label}：{r['jumps']} 跳 → {r['system_name']}（{r['sec']:.2f}） {r['station']}")
            print(f"            折合 {fmt_isk(r['unit_price'])} ISK/个 | 目标 ×{r['qty']} | {pay}"
                  f" | 到期剩 {fmt_remaining(r['expires'])}"
                  + (f" | 另含 {r['extra_lines']} 行其它物品" if r["extra_lines"] else " | 仅目标物品")
                  + (" | 蓝图" if r["blueprint_copy"] else ""))
        odd = [r for r in rows if r.get("suspicious")]
        if odd:
            odd.sort(key=lambda r: r["unit_price"])
            preview = "；".join(f"{fmt_isk(r['unit_price'])} ISK/个（{r['system_name']}，{r['jumps']} 跳）"
                               for r in odd[:3])
            print(f"  [注意] 另有 {len(odd)} 条折合单价远低于其它合同的单未计入结论：{preview}"
                  + (" …" if len(odd) > 3 else ""))
            print("         多为整包含别的物品/拍卖起拍价，买前核对内容。")
        if market_res and market_res.get("rows"):
            mrows = [x for x in market_res["rows"] if not x.get("suspicious")] or market_res["rows"]
            m = min(mrows, key=lambda x: (x["price"], x["jumps"]))
            print(f"  对比市场最低卖单：{fmt_isk(m['price'])} ISK/个（{m['system_name']}，{m['jumps']} 跳）")
            if m["price"] > 0 and cheapest["unit_price"] < m["price"]:
                print(f"  → 合同最优比市场最低便宜 {(1 - cheapest['unit_price'] / m['price']) * 100:.1f}%")
            elif m["price"] > 0:
                print(f"  → 合同最优反而比市场最低贵 {(cheapest['unit_price'] / m['price'] - 1) * 100:.1f}%")
        print()

        print("【NPC 站合同（按折合单价升序）】")
        head = (pad("#", 3) + pad("折合单价", 12, True) + "  " + pad("类型", 10) + "  "
                + pad("目标数", 6, True) + "  " + pad("整包价", 12, True) + "  "
                + pad("跳数", 4, True) + "  " + pad("星系", 14) + pad("安全", 5, True) + "  "
                + pad("空间站", 40) + "  " + pad("星域", 14) + "  " + pad("包内", 10) + "  "
                + "到期")
        print(head)
        print("-" * _width(head))
        for i, r in enumerate(rows[:limit], 1):
            kind = ("一口价" if r["type"] == "item_exchange"
                    else ("拍卖·买断" if r.get("buyout") else "拍卖·出价"))
            bundle = "仅目标" if not r["extra_lines"] else f"另{r['extra_lines']}行"
            if r["blueprint_copy"]:
                bundle += "/蓝图"
            print(pad(i, 3) + pad(fmt_isk(r["unit_price"]), 12, True) + "  " + pad(kind, 10) + "  "
                  + pad(r["qty"], 6, True) + "  " + pad(fmt_isk(r["deal_price"]), 12, True) + "  "
                  + pad(r["jumps"], 4, True) + "  "
                  + pad(r["system_name"], 14) + pad(f"{r['sec']:.2f}", 5, True) + "  "
                  + pad(r["station"], 40) + "  " + pad(r["region_name"], 14) + "  "
                  + pad(bundle, 10) + "  " + fmt_remaining(r["expires"]))
        if len(rows) > limit:
            print(f"... 还有 {len(rows) - limit} 条，用 --contract-limit 调整显示数量")
        print()

    if cres["structure_rows"]:
        print("【建筑合同（同星域但位置无法公开解析，仅参考价格）】")
        head = (pad("#", 3) + pad("折合单价", 12, True) + "  " + pad("类型", 10) + "  "
                + pad("目标数", 6, True) + "  " + pad("整包价", 12, True) + "  "
                + pad("星域", 14) + "  " + pad("到期", 7) + "  " + "标题")
        print(head)
        for i, r in enumerate(cres["structure_rows"][:5], 1):
            kind = ("一口价" if r["type"] == "item_exchange"
                    else ("拍卖·买断" if r.get("buyout") else "拍卖·出价"))
            print(pad(i, 3) + pad(fmt_isk(r["unit_price"]), 12, True) + "  " + pad(kind, 10) + "  "
                  + pad(r["qty"], 6, True) + "  " + pad(fmt_isk(r["deal_price"]), 12, True) + "  "
                  + pad(r["region_name"], 14) + "  " + pad(fmt_remaining(r["expires"]), 7) + "  "
                  + pad(r["title"], 40))
        print("  （只知星域、不知具体星系/跳数；要算距离需 ESI SSO 令牌）")
        print()
    print("提示：合同 private/corp 不公开；"
          "拍卖优先按买断价折算（无买断价才用当前出价，表里标「拍卖·出价」）；")
    print("      「折合单价 = 整包价 ÷ 目标物品数量」，整包还可能有其它物品，买前看清明细。")


def main():
    _fix_stdio()
    ap = argparse.ArgumentParser(
        description="EVE 欧服「哪里近又便宜」市场查询：给定物品和当前位置，列出附近可买的卖单。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="例子：\n  python eve_nearby.py \"停滞缠绕光束 I\" --from Ontorn --max-jumps 10\n"
               "  python eve_nearby.py \"Stasis Webifier I\" --from 30002091 --max-jumps 6 --limit 10",
    )
    ap.add_argument("item", help="物品名（中文/英文）或 type_id")
    ap.add_argument("--from", dest="origin", default="Ontorn", help="你的当前位置：星系名或 system_id（默认 Ontorn）")
    ap.add_argument("--max-jumps", type=int, default=10, help="最大跳跃数（默认 10）")
    ap.add_argument("--limit", type=int, default=15, help="最多显示多少个站点（默认 15）")
    ap.add_argument("--json", action="store_true", help="输出 JSON，便于脚本处理")
    ap.add_argument("--refresh", action="store_true", help="忽略 5 分钟缓存，强制重新拉取卖单")
    ap.add_argument("--refresh-static", action="store_true", help="重新下载静态星图 CSV")
    ap.add_argument("--contracts", action="store_true", help="同时扫描公开合同（item_exchange/auction）")
    ap.add_argument("--contracts-only", action="store_true", help="只扫公开合同，不查市场挂单")
    ap.add_argument("--contract-regions", type=int, default=1,
                    help="扫合同的最远星域数：只扫最近的 N 个星域（默认 1，即当前星域）")
    ap.add_argument("--contract-ttl", type=int, default=CONTRACT_TTL,
                    help="合同列表缓存秒数（默认 3600；物品明细命中后永久复用）")
    ap.add_argument("--contract-limit", type=int, default=10, help="合同表最多显示行数（默认 10）")
    args = ap.parse_args()

    ensure_static_data(force=args.refresh_static)
    uni = Universe()
    origin = resolve_system(uni, args.origin)
    type_id, type_name = resolve_type(uni, args.item)
    type_label = type_name if not type_name.startswith("type_id") else args.item

    market_res, cres = None, None
    if not args.contracts_only:
        market_res = scan(uni, origin, type_id, args.max_jumps, force=args.refresh)
        market_res["limit"] = args.limit
    if args.contracts or args.contracts_only:
        cres = scan_contracts(uni, origin, type_id, args.max_jumps,
                              region_limit=args.contract_regions,
                              force=args.refresh, ttl=args.contract_ttl)

    if market_res is not None:
        res = market_res
    else:
        oreg = uni.systems[origin]["region"]
        res = {
            "origin": origin, "origin_name": uni.systems[origin]["name"],
            "origin_region": oreg, "origin_region_name": uni.region_names.get(oreg, oreg),
            "origin_sec": uni.systems[origin]["sec"],
            "type_id": type_id, "max_jumps": args.max_jumps,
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
