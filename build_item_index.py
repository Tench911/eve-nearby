#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""构建物品模糊搜索索引 data/items_index.json（中英文名 + 分组）。

数据来源：
  * 名称/分类：Fuzzwork 的 SDE CSV（invTypes / invGroups / invCategories）
  * 中文名：ESI /universe/types/{id}/?language=zh（只抓常用类别，一次性抓取后写入本地缓存）
用法：
  python build_item_index.py            # 增量：只补抓缺少的中文名
  python build_item_index.py --refresh-zh   # 重新抓取全部中文名
"""
import argparse
import csv
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import eve_nearby as core

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUT_PATH = os.path.join(BASE_DIR, "data", "items_index.json")

# 抓中文名的类别：舰船 / 装备 / 弹药 / 无人机 / 铁骑 / 植入体 / 材料 / 建筑装备 / 小行星 / 行星产物 / 消费品等
ZH_CATS = {"6", "7", "8", "18", "87", "20", "4", "66", "25", "41", "43", "17", "23", "16", "39", "65", "5", "32", "63", "9"}
# 不收录的类别：涂装 / 个性化 / 服饰 / 天体
EXCLUDE_CATS = {"91", "2118", "30", "2"}


def _ensure_sde():
    for name, minsize in (("invTypes.csv", 1_500_000), ("invGroups.csv", 50_000), ("invCategories.csv", 5_000)):
        path = os.path.join(core.CACHE_DIR, name)
        if not os.path.exists(path) or os.path.getsize(path) < minsize:
            print(f"下载 {name} …", file=sys.stderr)
            core.download_csv(name, path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--refresh-zh", action="store_true", help="重新抓取全部中文名")
    ap.add_argument("--workers", type=int, default=20)
    args = ap.parse_args()

    core._fix_stdio()
    core.ensure_static_data()
    _ensure_sde()
    cache = core.CACHE_DIR

    groups, cats = {}, {}
    with open(os.path.join(cache, "invGroups.csv"), encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            groups[r["groupID"]] = {"name": r["groupName"], "cat": r["categoryID"]}
    with open(os.path.join(cache, "invCategories.csv"), encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            cats[r["categoryID"]] = r["categoryName"]

    types = []
    with open(os.path.join(cache, "invTypes.csv"), encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            if str(r.get("published") or "0") != "1":
                continue
            name = (r.get("typeName") or "").strip()
            if not name:
                continue
            g = groups.get(r["groupID"], {})
            cat = g.get("cat", "")
            if cat in EXCLUDE_CATS:
                continue
            types.append({
                "id": int(r["typeID"]), "en": name, "cat": cat,
                "group": g.get("name", ""), "cat_name": cats.get(cat, ""),
            })

    # 读取已有中文名缓存
    zh = {}
    zn_path = os.path.join(cache, "type_names.json")
    if os.path.exists(zn_path) and not args.refresh_zh:
        try:
            with open(zn_path, encoding="utf-8") as f:
                zh = {int(k): v for k, v in json.load(f).items()}
        except Exception:
            zh = {}

    need = [t["id"] for t in types if t["cat"] in ZH_CATS and (args.refresh_zh or t["id"] not in zh)]
    print(f"共 {len(types)} 个物品，需要抓取中文名 {len(need)} 个 …", file=sys.stderr)

    def _one(tid):
        try:
            d, _ = core.http_json(
                f"{core.ESI}/universe/types/{tid}/?datasource=tranquility&language=zh",
                retries=2, timeout=20)
            n = (d.get("name") or "").strip()
            return tid, n
        except Exception:
            return tid, ""

    if need:
        t0 = time.time()
        done = ok = 0
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            for tid, n in pool.map(_one, need):
                done += 1
                if n:
                    zh[tid] = n
                    ok += 1
                if done % 500 == 0 or done == len(need):
                    rate = done / max(0.1, time.time() - t0)
                    print(f"  中文名 {done}/{len(need)}（成功 {ok}，{rate:.1f} 个/秒）", file=sys.stderr)
        # 回写缓存
        with open(zn_path + ".part", "w", encoding="utf-8") as f:
            json.dump({str(k): v for k, v in zh.items()}, f, ensure_ascii=False)
        os.replace(zn_path + ".part", zn_path)

    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    out = []
    for t in types:
        rec = {"i": t["id"], "z": zh.get(t["id"], ""), "e": t["en"], "g": t["group"], "c": t["cat_name"]}
        out.append(rec)
    out.sort(key=lambda x: (x["z"] or x["e"]))
    tmp = OUT_PATH + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"generated_at": time.time(), "count": len(out), "items": out}, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, OUT_PATH)
    have_zh = sum(1 for x in out if x["z"])
    print(f"已写出 {OUT_PATH}：{len(out)} 条，其中带中文名 {have_zh} 条，大小 {os.path.getsize(OUT_PATH) / 1024:.0f} KB", file=sys.stderr)


if __name__ == "__main__":
    main()
