#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""核心函数单元测试（不联网）：python test_eve_nearby.py 或 python -m unittest test_eve_nearby"""
import os
import unittest

import eve_nearby as core


class TestHelpers(unittest.TestCase):
    def test_flag_outliers_marks_lowball(self):
        rows = [{"price": p} for p in (1.01, 45000, 48000, 50000, 60000, 80000)]
        core.flag_outliers(rows)
        self.assertTrue(rows[0]["suspicious"])
        self.assertFalse(rows[1]["suspicious"])
        self.assertEqual(sum(1 for r in rows if r["suspicious"]), 1)

    def test_flag_outliers_needs_enough_samples(self):
        rows = [{"price": 1.01}, {"price": 50000}]
        core.flag_outliers(rows)
        self.assertFalse(any(r.get("suspicious") for r in rows))

    def test_robust_sell_price_drops_bait(self):
        orders = [{"price": p, "is_buy_order": False} for p in (1.01, 45000, 48000, 50000, 60000, 80000)]
        self.assertEqual(core.robust_sell_price(orders), 45000)

    def test_robust_sell_price_empty(self):
        self.assertIsNone(core.robust_sell_price([]))
        self.assertIsNone(core.robust_sell_price([{"price": 5, "is_buy_order": True}]))

    def test_deal_level_thresholds(self):
        self.assertEqual(core._deal_level(None), "无法估价")
        self.assertEqual(core._deal_level(0.50), "强力捡漏")
        self.assertEqual(core._deal_level(0.5001), "可捡漏")
        self.assertEqual(core._deal_level(0.60), "可捡漏")
        self.assertEqual(core._deal_level(0.85), "偏低")
        self.assertEqual(core._deal_level(1.0), "接近市价")
        self.assertEqual(core._deal_level(1.2), "偏贵")

    def test_fmt_isk(self):
        self.assertEqual(core.fmt_isk(1500000), "1,500,000")
        self.assertEqual(core.fmt_isk(1234.567), "1,234.57")

    def test_dist_text(self):
        self.assertEqual(core.dist_text(5, "jumps"), "5 跳")
        self.assertEqual(core.dist_text(3.456, "ly"), "3.46 光年")
        self.assertEqual(core.dist_text(None, "jumps"), "距离未知")

    def test_contract_kind_label(self):
        self.assertEqual(core.contract_kind_label({"type": "item_exchange"}), "一口价")
        self.assertEqual(core.contract_kind_label({"type": "auction", "buyout": 100}), "拍卖·买断")
        self.assertEqual(core.contract_kind_label({"type": "auction", "buyout": None}), "拍卖·出价")


class TestDistance(unittest.TestCase):
    """需要本机已有静态星图缓存（先跑过一次 eve_nearby.py / eve_web.py）。"""

    @classmethod
    def setUpClass(cls):
        core.ensure_static_data()
        cls.uni = core.Universe()
        cls.origin = cls.uni.adj and core.resolve_system(cls.uni, "Ontorn")

    def test_ly_zero_at_origin(self):
        lys = core.ly_distances(self.uni, self.origin)
        self.assertAlmostEqual(lys[self.origin], 0.0, places=6)

    def test_scope_jumps_vs_ly(self):
        scoped_j = core.scope_systems(self.uni, self.origin, "jumps", 5)
        scoped_l = core.scope_systems(self.uni, self.origin, "ly", 5)
        self.assertIn(self.origin, scoped_j)
        self.assertIn(self.origin, scoped_l)
        for sid, d in scoped_j.items():
            self.assertLessEqual(d["jumps"], 5)
            self.assertGreaterEqual(d["ly"], 0.0)
        for sid, d in scoped_l.items():
            self.assertLessEqual(d["ly"], 5 + 1e-6)
            self.assertTrue(d["jumps"] is None or d["jumps"] >= 0)

    def test_regions_in_scope_sorted(self):
        scoped = core.scope_systems(self.uni, self.origin, "ly", 7)
        regs = core.regions_in_scope(self.uni, scoped, "ly")
        self.assertGreater(len(regs), 0)
        self.assertEqual(regs[0]["region_id"], self.uni.systems[self.origin]["region"])
        lys = [r["min"]["ly"] for r in regs]
        self.assertEqual(lys, sorted(lys))




class TestFuzzyAndDeals(unittest.TestCase):
    """物品模糊搜索与捡漏折扣口径（需要 data/items_index.json）。"""

    def test_search_items_fuzzy_cn(self):
        if not os.path.exists(core.ITEM_INDEX_PATH):
            self.skipTest("尚未构建物品索引")
        hits = core.search_items("毒蜥", limit=5)
        self.assertTrue(hits)
        self.assertEqual(hits[0]["type_id"], 17715)  # 毒蜥级

    def test_search_items_substring_commodity(self):
        if not os.path.exists(core.ITEM_INDEX_PATH):
            self.skipTest("尚未构建物品索引")
        hits = core.search_items("帝国战略", limit=5)
        self.assertTrue(hits)
        self.assertEqual(hits[0]["type_id"], 97551)  # 帝国战略情报

    def test_search_items_english(self):
        if not os.path.exists(core.ITEM_INDEX_PATH):
            self.skipTest("尚未构建物品索引")
        hits = core.search_items("stasis web", limit=5)
        self.assertTrue(hits)
        self.assertEqual(hits[0]["type_id"], 526)

    def test_ship_jump_range(self):
        # 跳跃引擎校对（Jump Drive Calibration）每级 +20%（SDE 技能 21611 属性 870 = 20）
        import eve_deals as deals
        self.assertAlmostEqual(deals.JDC_PER_LEVEL, 0.20, places=6)
        self.assertAlmostEqual(deals.jump_range(3.5, 5), 7.0, places=3)   # 无畏舰 校对5 = 7 光年
        self.assertAlmostEqual(deals.jump_range(3.5, 0), 3.5, places=3)
        self.assertAlmostEqual(deals.jump_range(5.0, 5), 10.0, places=3)  # 战略货舰 校对5 = 10 光年
        self.assertAlmostEqual(deals.jump_range(3.0, 5), 6.0, places=3)   # 泰坦 校对5 = 6 光年
        self.assertEqual(deals.ship_class("dreadnought")["base_ly"], 3.5)
        self.assertIsNone(deals.ship_class("不存在"))

    def test_search_items_variants_shenshi(self):
        if not os.path.exists(core.ITEM_INDEX_PATH):
            self.skipTest("尚未构建物品索引")
        hits = core.search_items("神示", limit=12)
        names = [h["name"] for h in hits]
        self.assertTrue(any("神示级" == n for n in names), names)
        self.assertTrue(any("神示级蓝图" in n for n in names), names)
        self.assertTrue(any("神示级海军型" in n for n in names), names)
        # 神示级 应排在前面（短名/精确前缀优先）
        self.assertEqual(hits[0]["name"], "神示级")

    def test_search_systems_fuzzy(self):
        uni = core.Universe()
        hits = core.search_systems(uni, "Onto", limit=6)
        self.assertEqual(hits[0]["name"], "Ontorn")
        self.assertTrue(all("region_name" in h and "sec" in h for h in hits))
        jita = core.search_systems(uni, "jita", limit=3)
        self.assertEqual(jita[0]["name"], "Jita")
        self.assertEqual(core.resolve_system(uni, "Onto"), "30002091")
        # 数字编号也能直接搜
        by_id = core.search_systems(uni, "30002091", limit=3)
        self.assertEqual(by_id[0]["name"], "Ontorn")

    def test_strong_good_thresholds(self):
        import eve_deals as deals
        self.assertEqual(deals._deal_level(0.5), "强力捡漏")
        self.assertEqual(deals._deal_level(0.55), "可捡漏")
        self.assertEqual(deals._deal_level(0.7), "偏低")


if __name__ == "__main__":
    unittest.main(verbosity=2)
