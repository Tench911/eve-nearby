#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
捡漏专区：全宇宙公开合同索引 + 按旗舰/舰船跳跃距离筛选 + 整包估值「几折」提醒

思路：
  1. 同步（sync_universe）：把全部 K 空间星域的公开合同（一口价 + 拍卖）逐条抓取明细，
     按「全服日均价」先算出一个粗略整包估值，存进本地 SQLite（%USERPROFILE%\\.eve_nearby_cache\\deals.db）。
     明细按合同 ID 入库，已入库的合同不重复抓取，所以第一次要几十分钟，之后是增量秒级。
  2. 查询（query_deals）：从索引里筛出「起点 + 舰船跳跃范围」内的未过期合同，先按粗估值挑出候选，
     再对候选合同逐项用「合同所在星域最低可信卖单」精算整包估值，得到最终折扣（几折）。

折数：折 = 整包要价 ÷ 整包估值 × 10，例如 5.5 折 = 只卖市场估值的 55%。
  * ≤ 5 折（≤50%）→ 强力捡漏
  * ≤ 6 折（≤60%）→ 可捡漏

舰船跳跃距离：基础距离取自游戏静态数据（dgmTypeAttributes 属性 867 jumpDriveRange，单位光年）；
技能「跳跃引擎校对理论」（typeID 21611）每级 +20% 跳跃距离（属性 870 jumpDriveRangeBonus = 20），
所以校对 5 级时最大距离 = 基础距离 × (1 + 0.20 × 5) = 基础距离 × 2。
例：无畏舰 3.5 → 7.0 光年；战略货舰 5.0 → 10.0 光年。
"""
import json
import math
import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import eve_nearby as core

DB_PATH = os.path.join(core.CACHE_DIR, "deals.db")
JDC_PER_LEVEL = 0.20          # 跳跃引擎校对：每级 +20%（SDE 技能 21611 的属性 870 = 20）
REFINE_MAX = 120              # 单次查询最多精算多少条候选合同
CANDIDATE_MARGIN = 0.85       # 粗估值折扣 ≥ 15% 才进入精算候选
OUTLIER_RATIO = core.OUTLIER_RATIO
STRONG_RATIO = core.DEAL_STRONG   # ≤ 5 折：强力捡漏
GOOD_RATIO = core.DEAL_GOOD       # ≤ 6 折：可捡漏

# 舰船类型（基础跳跃距离来自游戏静态数据，属性 867 jumpDriveRange）
SHIP_CLASSES = [
    {"key": "jump_freighter", "name": "战略货舰", "base_ly": 5.0,
     "examples": "奥鸟级 / 游牧者级 / 安莎尔级 / 方舟级"},
    {"key": "black_ops", "name": "黑隐特勤舰", "base_ly": 4.0,
     "examples": "救世级 / 罪恶级 / 寡妇级 / 黑豹级 / 元帅级 / 巨蟒级"},
    {"key": "lancer_dreadnought", "name": "长矛无畏舰", "base_ly": 4.0,
     "examples": "狂徒级 / 破坏者级 / 迦楼罗级 / 血鸦级"},
    {"key": "command_carrier", "name": "指挥航母", "base_ly": 3.75,
     "examples": "拯救级 / 西莫夫级 / 盖亚级 / 伊米尔级"},
    {"key": "dreadnought", "name": "无畏舰", "base_ly": 3.5,
     "examples": "神示级 / 纳迦法级 / 莫洛级 / 凤凰级 / 泽尼塔级"},
    {"key": "carrier", "name": "航空母舰", "base_ly": 3.5,
     "examples": "执政官级 / 绝念级 / 奇美拉级 / 尼铎格尔级"},
    {"key": "force_auxiliary", "name": "力场辅助舰", "base_ly": 3.5,
     "examples": "使徒级 / 龙鸟级 / 利夫级 / 尼纳苏级"},
    {"key": "supercarrier", "name": "超级航母", "base_ly": 3.0,
     "examples": "冥府级 / 夜神级 / 飞龙级 / 万古级"},
    {"key": "titan", "name": "泰坦", "base_ly": 3.0,
     "examples": "俄洛巴斯级 / 勒维亚坦级 / 神使级 / 拉格纳洛克级"},
    {"key": "capital_industrial", "name": "旗舰级工业舰（长须鲸级）", "base_ly": 5.0,
     "examples": "长须鲸级（普通型 5.0 光年）"},
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS contracts (
  contract_id INTEGER PRIMARY KEY,
  region_id TEXT NOT NULL,
  ctype TEXT,
  price REAL, buyout REAL, deal_price REAL,
  expires REAL, issued REAL,
  station_id TEXT, title TEXT,
  lines TEXT,
  value_avg REAL, unvalued INTEGER DEFAULT 0, bp_count INTEGER DEFAULT 0,
  total_lines INTEGER DEFAULT 0,
  updated_at REAL
);
CREATE INDEX IF NOT EXISTS idx_contracts_expires ON contracts(expires);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
-- 已下架/过期合同的历史记录（用于「公开合同成交价」查询：到期前消失的合同大概率已成交）
CREATE TABLE IF NOT EXISTS history (
  contract_id INTEGER PRIMARY KEY,
  region_id TEXT, ctype TEXT,
  price REAL, buyout REAL, deal_price REAL,
  expires REAL, issued REAL,
  station_id TEXT, title TEXT,
  lines TEXT, value_avg REAL, unvalued INTEGER DEFAULT 0, bp_count INTEGER DEFAULT 0, total_lines INTEGER DEFAULT 0,
  last_seen REAL, removed_at REAL, end_reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_history_removed ON history(removed_at);
CREATE TABLE IF NOT EXISTS history_lines (
  contract_id INTEGER, type_id INTEGER, qty INTEGER, bp INTEGER
);
CREATE INDEX IF NOT EXISTS idx_history_lines_type ON history_lines(type_id);
-- 合同改价/加价事件（拍卖出价变化、改价）
CREATE TABLE IF NOT EXISTS contract_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  contract_id INTEGER, ts REAL, price REAL, buyout REAL, kind TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_contract ON contract_events(contract_id);
"""

INSERT_SQL = (
    "INSERT OR REPLACE INTO contracts (contract_id, region_id, ctype, price, buyout, deal_price, "
    "expires, issued, station_id, title, lines, value_avg, unvalued, bp_count, total_lines, updated_at) "
    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
)


# ---------- 基础 ----------

def ship_class(key):
    for s in SHIP_CLASSES:
        if s["key"] == key:
            return s
    return None


def jump_range(base_ly, jdc=5):
    """最大跳跃距离 = 基础跳跃距离 × (1 + 20% × 跳跃引擎校对等级)。
    例：无畏舰基础 3.5，校对 5 级 → 3.5 × (1 + 0.2 × 5) = 7.0 光年。"""
    jdc = max(0, min(5, int(jdc)))
    return round(float(base_ly) * (1 + JDC_PER_LEVEL * jdc), 4)


def connect():
    os.makedirs(core.CACHE_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")   # 允许同步写入时网页仍可读
        conn.execute("PRAGMA busy_timeout=15000")
    except Exception:
        pass
    conn.executescript(SCHEMA)
    return conn


def _report(progress, frac, text):
    if progress:
        try:
            progress(max(0.0, min(1.0, float(frac))), text)
        except Exception:
            pass


def _region_ids(uni):
    """全部 K 空间星域（排除 W 空间 1100xxxx）。"""
    regs = set()
    for s in uni.systems.values():
        rid = s["region"]
        if not str(rid).startswith("1100"):
            regs.add(rid)
    return sorted(regs)


def _fetch_list(region_id):
    """拉某星域全部未过期的公开合同（一口价 + 拍卖）。返回 (region_id, [合同])。"""
    all_c, page, pages = [], 1, 1
    now = time.time()
    while page <= pages:
        data, headers = core.http_json(
            f"{core.ESI}/contracts/public/{region_id}/?datasource=tranquility&page={page}")
        all_c.extend(data)
        try:
            pages = int(headers.get("X-Pages") or 1)
        except ValueError:
            pages = 1
        page += 1
    kept = []
    for c in all_c:
        if c.get("type") not in ("item_exchange", "auction"):
            continue
        exp = core.parse_esi_time(c.get("date_expired"))
        if exp and exp <= now:
            continue
        c["_exp"] = exp
        kept.append(c)
    return region_id, kept


def _build_row(c, region_id, items, gp):
    """把一条合同 + 明细压成入库行；粗略估值用全服日均价。"""
    included = [i for i in (items or []) if i.get("is_included", True)]
    lines = []
    value = 0.0
    unvalued = 0
    bp = 0
    for i in included:
        tid = int(i.get("type_id") or 0)
        qty = int(i.get("quantity") or 1)
        is_bp = bool(i.get("is_blueprint_copy"))
        lines.append([tid, qty, 1 if is_bp else 0])
        if is_bp:
            bp += 1
            continue
        g = gp.get(str(tid)) or {}
        unit = g.get("average") or g.get("adjusted") or 0
        if unit and unit > 0:
            value += float(unit) * qty
        else:
            unvalued += 1
    price = float(c.get("price") or 0)
    is_auc = c.get("type") == "auction"
    buyout = float(c["buyout"]) if (is_auc and c.get("buyout")) else None
    deal = buyout if buyout else price
    return (
        int(c["contract_id"]), region_id, c.get("type"), price, buyout, deal,
        float(c.get("_exp") or core.parse_esi_time(c.get("date_expired"))),
        core.parse_esi_time(c.get("date_issued")),
        str(c.get("start_location_id") or ""),
        (c.get("title") or "")[:80],
        json.dumps(lines, separators=(",", ":")),
        value if value > 0 else None, unvalued, bp, len(included), time.time(),
    )


def _seed_from_region_cache(conn, region_id):
    """复用之前「附近查询」留下的星域缓存（contracts/{rid}.json），避免重复抓明细。"""
    path = os.path.join(core.CACHE_DIR, "contracts", f"{region_id}.json")
    if not os.path.exists(path):
        return 0
    try:
        with open(path, encoding="utf-8") as f:
            cached = json.load(f)
    except Exception:
        return 0
    contracts = cached.get("contracts") or []
    items = cached.get("items") or {}
    gp = core.load_global_prices()
    rows = []
    for c in contracts:
        its = items.get(str(c["contract_id"]))
        if its is None:
            continue
        cc = dict(c)
        cc["_exp"] = c.get("_exp_ts") or core.parse_esi_time(c.get("date_expired"))
        rows.append(_build_row(cc, region_id, its, gp))
    if rows:
        conn.executemany(INSERT_SQL, rows)
        conn.commit()
    return len(rows)


# ---------- 合同状态对账（下架/成交/改价） ----------

def _move_to_history(conn, row, reason, now):
    """把 contracts 表里的一条记录移入 history（含 history_lines）。"""
    conn.execute(
        "INSERT OR REPLACE INTO history (contract_id, region_id, ctype, price, buyout, deal_price, expires, issued, "
        "station_id, title, lines, value_avg, unvalued, bp_count, total_lines, last_seen, removed_at, end_reason) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (row["contract_id"], row["region_id"], row["ctype"], row["price"], row["buyout"], row["deal_price"],
         row["expires"], row["issued"], row["station_id"], row["title"], row["lines"], row["value_avg"],
         row["unvalued"], row["bp_count"], row["total_lines"], row["updated_at"], now, reason))
    conn.execute("DELETE FROM history_lines WHERE contract_id=?", (row["contract_id"],))
    try:
        lines = json.loads(row["lines"] or "[]")
    except Exception:
        lines = []
    if lines:
        conn.executemany("INSERT INTO history_lines (contract_id, type_id, qty, bp) VALUES (?,?,?,?)",
                         [(row["contract_id"], int(t), int(q), int(b)) for t, q, b in lines])
    conn.execute("DELETE FROM contracts WHERE contract_id=?", (row["contract_id"],))


def reconcile_region(conn, region_id, contracts, now=None):
    """把最新拉到的星域未过期公开合同清单与库内记录对账：
    * 库里有、清单没有 → 移入 history：到期前消失记「ended_early」（大概率已成交，也可能被撤单），
      已过期才消失记「expired」；
    * 两边都有但价格/买断价变了 → 记一条 price_change 事件并更新价格。
    返回 (到期前下架数, 过期数, 改价数)。"""
    now = now or time.time()
    listed = {}
    for c in contracts:
        exp = float(c.get("_exp") or core.parse_esi_time(c.get("date_expired")))
        price = float(c.get("price") or 0)
        is_auc = c.get("type") == "auction"
        buyout = float(c["buyout"]) if (is_auc and c.get("buyout")) else None
        deal = buyout if buyout else price
        listed[int(c["contract_id"])] = (price, buyout, deal)
    rows = conn.execute("SELECT * FROM contracts WHERE region_id=?", (region_id,)).fetchall()
    early = expired = changed = 0
    for r in rows:
        cid = r["contract_id"]
        if cid not in listed:
            if (r["expires"] or 0) > now + 60:
                _move_to_history(conn, r, "ended_early", now)
                early += 1
            else:
                _move_to_history(conn, r, "expired", now)
                expired += 1
            continue
        price, buyout, deal = listed[cid]
        if abs((deal or 0) - (r["deal_price"] or 0)) > 1e-6 or abs((price or 0) - (r["price"] or 0)) > 1e-6:
            conn.execute("INSERT INTO contract_events (contract_id, ts, price, buyout, kind) VALUES (?,?,?,?,?)",
                         (cid, now, price, buyout, "price_change"))
            conn.execute("UPDATE contracts SET price=?, buyout=?, deal_price=?, updated_at=? WHERE contract_id=?",
                         (price, buyout, deal, now, cid))
            changed += 1
    return early, expired, changed


# ---------- 同步全宇宙合同 ----------

def sync_universe(uni, progress=None, only_regions=None, workers=16):
    """同步全宇宙公开合同到本地索引。返回统计信息。"""
    conn = connect()
    gp = core.load_global_prices()
    regions = only_regions or _region_ids(uni)
    total_regions = len(regions)

    # 0) 用已有星域缓存种子化
    _report(progress, 0.0, "载入本地已有星域缓存…")
    for rid in regions:
        try:
            _seed_from_region_cache(conn, rid)
        except Exception:
            pass
    _report(progress, 0.03, "合同清单读取准备中…")

    # 1) 并行拉取各星域合同清单
    lists = {}
    failed_regions = set()
    done = 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = {pool.submit(_fetch_list, rid): rid for rid in regions}
        for fut in as_completed(futs):
            rid = futs[fut]
            try:
                _, cs = fut.result()
            except Exception:
                cs = []
                failed_regions.add(rid)
            lists[rid] = cs
            done += 1
            _report(progress, 0.03 + 0.07 * done / max(1, total_regions),
                    f"读取各星域合同清单 {done}/{total_regions}")

    # 1.5) 对账：下架（疑似成交）/过期 / 改价，写入历史与事件
    _report(progress, 0.095, "对账合同状态（下架/成交/改价）…")
    early_n = expired_n = changed_n = 0
    for rid, cs in lists.items():
        if rid in failed_regions:
            continue
        try:
            e, x, c = reconcile_region(conn, rid, cs)
            early_n += e
            expired_n += x
            changed_n += c
        except Exception:
            pass
    conn.commit()

    known = {r[0] for r in conn.execute("SELECT contract_id FROM contracts")}
    todo = []
    active_total = 0
    for rid, cs in lists.items():
        active_total += len(cs)
        for c in cs:
            if c["contract_id"] not in known:
                todo.append((rid, c))
    total_todo = len(todo)
    _report(progress, 0.10, f"合同清单完成：有效公开合同 {active_total} 条，其中新合同 {total_todo} 条需抓取明细")

    # 2) 并发抓明细并入库
    fetched = 0
    batch = []
    errors = 0
    if todo:
        with ThreadPoolExecutor(max_workers=int(workers)) as pool:
            futs = {pool.submit(core._fetch_contract_items, c["contract_id"]): (rid, c)
                    for rid, c in todo}
            for fut in as_completed(futs):
                rid, c = futs[fut]
                try:
                    cid, data, err = fut.result()
                except Exception:
                    data = None
                if data is not None:
                    batch.append(_build_row(c, rid, data, gp))
                else:
                    errors += 1
                fetched += 1
                if len(batch) >= 200:
                    conn.executemany(INSERT_SQL, batch)
                    conn.commit()
                    batch.clear()
                if fetched % 40 == 0 or fetched == total_todo:
                    _report(progress, 0.10 + 0.89 * fetched / max(1, total_todo),
                            f"抓取合同明细 {fetched}/{total_todo}")
    if batch:
        conn.executemany(INSERT_SQL, batch)
        conn.commit()

    # 3) 清理过期很久的旧记录，减小索引体积（保留最近 1 天的过期合同用于排查）
    conn.execute("DELETE FROM contracts WHERE expires < ?", (time.time() - 86400,))
    conn.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('last_sync', ?)", (str(time.time()),))
    conn.commit()
    active_now = conn.execute("SELECT COUNT(*) FROM contracts WHERE expires > ?", (time.time(),)).fetchone()[0]
    index_total = conn.execute("SELECT COUNT(*) FROM contracts").fetchone()[0]
    conn.close()
    return {
        "regions": total_regions,
        "contracts_listed": active_total,
        "new_fetched": total_todo,
        "errors": errors,
        "ended_early": early_n,
        "expired": expired_n,
        "price_changed": changed_n,
        "active_indexed": active_now,
        "index_total": index_total,
        "finished_at": time.time(),
    }


def index_status():
    """索引状态：有效合同数、总行数、最近同步时间。"""
    if not os.path.exists(DB_PATH):
        return {"indexed": False, "active": 0, "total": 0, "last_sync": 0, "regions": 0}
    try:
        conn = connect()
        now = time.time()
        active = conn.execute("SELECT COUNT(*) FROM contracts WHERE expires > ?", (now,)).fetchone()[0]
        total = conn.execute("SELECT COUNT(*) FROM contracts").fetchone()[0]
        regions = conn.execute("SELECT COUNT(DISTINCT region_id) FROM contracts").fetchone()[0]
        row = conn.execute("SELECT v FROM meta WHERE k='last_sync'").fetchone()
        hist_total = conn.execute("SELECT COUNT(*) FROM history").fetchone()[0]
        hist_early = conn.execute("SELECT COUNT(*) FROM history WHERE end_reason='ended_early'").fetchone()[0]
        conn.close()
        return {"indexed": total > 0, "active": active, "total": total,
                "last_sync": float(row["v"]) if row else 0, "regions": regions,
                "history_total": hist_total, "history_ended_early": hist_early,
                "db_bytes": os.path.getsize(DB_PATH) if os.path.exists(DB_PATH) else 0}
    except Exception:
        return {"indexed": False, "active": 0, "total": 0, "last_sync": 0, "regions": 0,
                "history_total": 0, "history_ended_early": 0}


# ---------- 查询捡漏 ----------

def _deal_level(ratio):
    if ratio is None:
        return "无法估价"
    if ratio <= STRONG_RATIO:
        return "强力捡漏"
    if ratio <= GOOD_RATIO:
        return "可捡漏"
    if ratio < 0.9:
        return "偏低"
    if ratio <= 1.1:
        return "接近市价"
    return "偏贵"


def _refine_price(rows, gp, progress=None):
    """对候选合同逐项用本星域最低可信卖单精算；返回 {(region,tid): price} 与统计。"""
    combos = set()
    for r in rows:
        for tid, qty, bp in r["lines"]:
            if not bp:
                combos.add((r["region_id"], tid))
    combos = sorted(combos)
    local = {}
    if not combos:
        return local
    total, done = len(combos), 0
    with ThreadPoolExecutor(max_workers=12) as pool:
        futs = {pool.submit(core._local_min_sell, reg, tid): (reg, tid) for reg, tid in combos}
        for fut in as_completed(futs):
            key = futs[fut]
            try:
                local[key] = fut.result()
            except Exception:
                local[key] = None
            done += 1
            if progress and (done % 10 == 0 or done == total):
                _report(progress, 0.55 + 0.35 * done / total, f"精算候选合同估值（拉取星域卖价 {done}/{total}）")
    return local


def query_deals(uni, origin, max_ly, max_ratio=GOOD_RATIO, item_type_id=None,
                include_out_of_range=False, limit=120, refine=True, progress=None):
    """从全宇宙索引里筛出符合「起点 + 最大光年」的便宜合同。"""
    t0 = time.time()
    conn = connect()
    now = time.time()
    db_rows = conn.execute(
        "SELECT contract_id, region_id, ctype, price, buyout, deal_price, expires, station_id, title, "
        "lines, value_avg, unvalued, bp_count, total_lines FROM contracts "
        "WHERE expires > ? AND value_avg > 0", (now,)).fetchall()
    conn.close()
    _report(progress, 0.05, f"读取合同索引（有效合同 {len(db_rows)} 条）…")

    jumps = core.jump_distances(uni, origin, 250)
    ox, oy, oz = uni.pos[origin]

    pool_rows = []
    unknown_pos = 0
    out_range = 0
    _report(progress, 0.12, "计算距离并粗筛…")
    for r in db_rows:
        st = uni.stations.get(r["station_id"])
        if not st:
            unknown_pos += 1
            continue
        sid = st["system"]
        pos = uni.pos.get(sid)
        if not pos:
            unknown_pos += 1
            continue
        ly = math.sqrt((pos[0] - ox) ** 2 + (pos[1] - oy) ** 2 + (pos[2] - oz) ** 2) / core.LY_METERS
        in_range = ly <= max_ly + 1e-9
        if not in_range:
            out_range += 1
            if not include_out_of_range:
                continue
        ratio0 = r["deal_price"] / r["value_avg"] if r["value_avg"] else None
        if ratio0 is None:
            continue
        pool_rows.append({
            "contract_id": r["contract_id"], "region_id": r["region_id"], "type": r["ctype"],
            "price": r["price"], "buyout": r["buyout"], "deal_price": r["deal_price"],
            "expires": r["expires"], "station_id": r["station_id"], "title": r["title"],
            "lines": json.loads(r["lines"]), "value_avg": r["value_avg"],
            "ratio0": ratio0, "ly": round(ly, 3), "jumps": jumps.get(sid),
            "system_id": sid, "in_range": in_range,
        })

    # 物品筛选
    if item_type_id is not None:
        pool_rows = [r for r in pool_rows if any(ln[0] == item_type_id for ln in r["lines"])]

    # 粗筛候选：粗估值折扣够大
    cands = [r for r in pool_rows if r["ratio0"] <= CANDIDATE_MARGIN]
    cands.sort(key=lambda r: r["ratio0"])
    truncated = len(cands) > REFINE_MAX
    cands = cands[:REFINE_MAX]
    _report(progress, 0.2, f"候选合同 {len(cands)} 条（范围内 {len(pool_rows)} 条），开始逐项精算…")

    gp = core.load_global_prices()
    local = _refine_price(cands, gp, progress=progress) if (refine and cands) else {}

    rows = []
    for r in cands:
        lines_out = []
        market_value = 0.0
        unvalued = ng_bp = 0
        for tid, qty, bp in r["lines"]:
            if bp:
                ng_bp += 1
                lines_out.append({"type_id": tid, "qty": qty, "blueprint": True,
                                  "unit": None, "value": None, "source": "蓝图不估价"})
                continue
            unit = local.get((r["region_id"], tid)) if refine else None
            source = "本星域最低卖单"
            if not unit:
                g = gp.get(str(tid)) or {}
                unit = g.get("average") or g.get("adjusted") or None
                source = "全服日均价" if unit else "无报价"
            if unit and unit > 0:
                val = float(unit) * qty
                market_value += val
                lines_out.append({"type_id": tid, "qty": qty, "blueprint": False,
                                  "unit": float(unit), "value": val, "source": source})
            else:
                unvalued += 1
                lines_out.append({"type_id": tid, "qty": qty, "blueprint": False,
                                  "unit": None, "value": None, "source": "无报价"})
        if market_value <= 0:
            continue
        ratio = r["deal_price"] / market_value
        if max_ratio is not None and ratio > max_ratio + 1e-9:
            continue
        lines_out.sort(key=lambda x: (x["value"] if x["value"] is not None else -1), reverse=True)
        r["lines"] = lines_out
        r["market_value"] = market_value
        r["ratio"] = ratio
        r["zhe"] = round(ratio * 10, 2)
        r["discount_pct"] = (1 - ratio) * 100
        r["saved"] = market_value - r["deal_price"]
        r["level"] = _deal_level(ratio)
        r["good_deal"] = ratio <= GOOD_RATIO
        r["strong_deal"] = ratio <= STRONG_RATIO
        r["lines_total"] = len(lines_out)
        r["lines_unvalued"] = unvalued
        r["lines_blueprint"] = ng_bp
        rows.append(r)

    rows.sort(key=lambda r: (r["ratio"], -(r["saved"] or 0)))
    total_matched = len(rows)
    rows = rows[:limit]

    # 附上地点 / 物品中文名
    _report(progress, 0.93, "整理结果与物品名称…")
    need_names = set()
    for r in rows:
        for ln in r["lines"]:
            need_names.add(ln["type_id"])
    names = core.type_names(need_names) if need_names else {}
    out = []
    for r in rows:
        st = uni.stations.get(r["station_id"]) or {}
        sid = st.get("system")
        sysd = uni.systems.get(sid, {}) if sid else {}
        rid = r["region_id"]
        for ln in r["lines"]:
            ln["name"] = names.get(ln["type_id"], f"物品 {ln['type_id']}")
        out.append({
            "contract_id": r["contract_id"],
            "type": r["type"],
            "price": r["price"],
            "buyout": r["buyout"],
            "deal_price": r["deal_price"],
            "expires": r["expires"],
            "title": r["title"],
            "station": st.get("name", ""),
            "station_id": r["station_id"],
            "system_id": sid,
            "system_name": sysd.get("name", ""),
            "sec": sysd.get("sec", 0.0),
            "region_id": rid,
            "region_name": uni.region_names.get(rid, rid),
            "jumps": r["jumps"],
            "ly": r["ly"],
            "in_range": r["in_range"],
            "lines": r["lines"],
            "lines_total": r["lines_total"],
            "lines_unvalued": r["lines_unvalued"],
            "lines_blueprint": r["lines_blueprint"],
            "market_value": r["market_value"],
            "ratio": r["ratio"],
            "zhe": r["zhe"],
            "discount_pct": r["discount_pct"],
            "saved": r["saved"],
            "level": r["level"],
            "good_deal": r["good_deal"],
            "strong_deal": r["strong_deal"],
            "value_avg": r["value_avg"],
        })

    within = sum(1 for r in pool_rows if r["in_range"])
    _report(progress, 1.0, "捡漏结果整理完成")
    return {
        "origin": {
            "system_id": origin, "name": uni.systems[origin]["name"],
            "sec": round(uni.systems[origin]["sec"], 2),
            "region_id": uni.systems[origin]["region"],
            "region_name": uni.region_names.get(uni.systems[origin]["region"],
                                                uni.systems[origin]["region"]),
        },
        "max_ly": round(float(max_ly), 3),
        "max_ratio": max_ratio,
        "include_out_of_range": bool(include_out_of_range),
        "index": {
            "active_contracts": len(db_rows),
            "within_range": within,
            "out_of_range_skipped": 0 if include_out_of_range else out_range,
            "unknown_position": unknown_pos,
            "candidates_refined": len(cands),
            "candidates_truncated": truncated,
        },
        "matched": total_matched,
        "returned": len(out),
        "rows": out,
        "generated_at": time.time(),
        "elapsed": round(time.time() - t0, 1),
    }


# ---------- 公开合同「成交价」历史查询 ----------

def _median(vals):
    if not vals:
        return None
    a = sorted(vals)
    m = len(a) // 2
    return a[m] if len(a) % 2 else (a[m - 1] + a[m]) / 2.0


def query_history(uni, item_type_id, days=30, limit=60):
    """查某个物品在历史合同里的出现记录（已下架/过期合同）。
    end_reason='ended_early' 表示合同到期前就从公开列表消失 → 大概率已成交（也可能是发行人撤单/改价）；
    'expired' 表示挂到自然过期。单价 = 整包价 ÷ 该物品数量（整包可能还含别的物品）。"""
    t0 = time.time()
    conn = connect()
    since = time.time() - float(days) * 86400
    rows = conn.execute(
        "SELECT h.*, hl.qty AS hit_qty FROM history h JOIN history_lines hl ON h.contract_id = hl.contract_id "
        "WHERE hl.type_id = ? AND h.removed_at >= ? ORDER BY h.removed_at DESC",
        (int(item_type_id), since)).fetchall()
    conn.close()

    gp = core.load_global_prices() if rows else {}
    early_units = []
    all_units = []
    for r in rows:
        qty = r["hit_qty"] or 1
        unit = (r["deal_price"] or 0) / qty if qty else None
        if unit:
            all_units.append(unit)
            if r["end_reason"] == "ended_early":
                early_units.append(unit)

    shown = rows[:max(1, int(limit))]
    need_names = set()
    parsed = []
    for r in shown:
        try:
            lines = json.loads(r["lines"] or "[]")
        except Exception:
            lines = []
        parsed.append((r, lines))
        for tid, q, bp in lines:
            need_names.add(int(tid))
    names = core.type_names(need_names) if need_names else {}

    out = []
    for r, lines in parsed:
        qty = r["hit_qty"] or 1
        deal = float(r["deal_price"] or 0)
        enriched = []
        for tid, q, bp in lines:
            tid = int(tid)
            g = gp.get(str(tid)) or {}
            unit_avg = (g.get("average") or g.get("adjusted") or None) if not bp else None
            enriched.append({
                "type_id": tid, "name": names.get(tid, f"物品 {tid}"), "qty": int(q),
                "blueprint": bool(bp), "unit": unit_avg,
                "value": (unit_avg * int(q)) if unit_avg else None,
                "source": "全服日均价" if unit_avg else ("蓝图不估价" if bp else "无报价"),
            })
        enriched.sort(key=lambda x: (x["value"] if x["value"] is not None else -1), reverse=True)
        st = uni.stations.get(r["station_id"]) or {}
        sid = st.get("system")
        sysd = uni.systems.get(sid, {}) if sid else {}
        rid = r["region_id"]
        out.append({
            "contract_id": r["contract_id"],
            "type": r["ctype"],
            "title": r["title"] or "",
            "price": r["price"],
            "buyout": r["buyout"],
            "deal_price": deal,
            "qty_target": int(qty),
            "unit_price": deal / qty if qty else None,
            "lines": enriched,
            "lines_total": r["total_lines"] or len(lines),
            "station": st.get("name", ""),
            "system_id": sid,
            "system_name": sysd.get("name", ""),
            "sec": sysd.get("sec", 0.0),
            "region_name": uni.region_names.get(rid, rid),
            "removed_at": r["removed_at"],
            "end_reason": r["end_reason"],
            "end_label": "到期前下架（疑似成交/撤单）" if r["end_reason"] == "ended_early" else "自然过期",
            "expires": r["expires"],
            "value_avg": r["value_avg"],
            "ratio_avg": (deal / r["value_avg"]) if r["value_avg"] else None,
        })

    def _stats(vals):
        if not vals:
            return None
        return {"count": len(vals), "min": min(vals), "max": max(vals),
                "median": _median(vals), "avg": sum(vals) / len(vals)}

    return {
        "item": {"type_id": int(item_type_id)},
        "days": days,
        "total": len(rows),
        "ended_early": sum(1 for r in rows if r["end_reason"] == "ended_early"),
        "expired": sum(1 for r in rows if r["end_reason"] != "ended_early"),
        "returned": len(out),
        "stats_ended": _stats(early_units),
        "stats_all": _stats(all_units),
        "rows": out,
        "elapsed": round(time.time() - t0, 1),
    }
