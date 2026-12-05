"""核心数据路径测试：隔离临时目录，不碰真实账本。

运行：
    python -m unittest discover -s tools/tests -v
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
import http.client
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TEST_DIR = Path(tempfile.mkdtemp(prefix="ff14-unittest-"))
os.environ["FF14_STOCK_DATA"] = str(TEST_DIR)
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app  # noqa: E402
import datasource  # noqa: E402
import market  # noqa: E402
import ocr_assist  # noqa: E402


class CoreDataTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        app.init_db()
        if not app.INDEX.load():
            raise unittest.SkipTest("物品表未加载")
        cls.conn = app.connect()
        row = cls.conn.execute(
            "INSERT INTO character(owner, account, name, world, created_at)"
            " VALUES(?,?,?,?,?)",
            (app.OWNER, "test", "测试角色", "红玉海", app.now_iso()),
        )
        cls.char_id = int(row.lastrowid)
        cls.conn.commit()
        cls.conn.close()

    @classmethod
    def tearDownClass(cls):
        pass

    def setUp(self):
        c = app.connect()
        try:
            for table in ("stock", "ledger", "purchase", "alias", "stock_safety_line",
                          "recipe_list", "retainer_map", "ocr_commit_log"):
                c.execute(f"DELETE FROM {table} WHERE owner = ?", (app.OWNER,))
            c.commit()
        finally:
            c.close()
        app.load_aliases()
        ocr_assist.HELPER_POOL.set_mock_handler(None)

    def tearDown(self):
        ocr_assist.HELPER_POOL.set_mock_handler(None)

    def add(self, name="青铜锭", qty=100, loc="背包", hq=0, **kw):
        return app.record_stock(self.char_id, name, loc, qty, hq, **kw)

    def stock_id(self) -> int:
        c = app.connect()
        try:
            return int(c.execute("SELECT id FROM stock LIMIT 1").fetchone()["id"])
        finally:
            c.close()

    def _list_payload(self, qty=10, hq=False):
        item_id, _ = app.resolve_item("青铜锭")
        return {
            "schema": 1,
            "targets": [{
                "item_id": item_id, "name": "青铜锭", "quantity": qty,
                "hq": hq, "can_hq": True,
            }],
            "overrides": {},
            "stockOn": True,
            "targetStock": True,
            "priceOn": False,
        }

    # ---- 库存 / 并发 ----
    def test_add_then_take_keeps_total(self):
        self.assertTrue(self.add(qty=100)["ok"])
        res = app.record_take(self.stock_id(), 40)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["remaining"], 60)
        self.assertEqual(res["total"], 60)

    def test_take_more_than_stock_is_rejected(self):
        self.add(qty=10)
        res = app.record_take(self.stock_id(), 11)
        self.assertFalse(res["ok"])
        self.assertIn("只有", res["error"])

    def test_move_merges_target(self):
        self.add(qty=100)
        first = app.move_stock(self.stock_id(), 20, self.char_id, "雇员1")
        self.assertTrue(first["ok"], first)
        second = app.move_stock(self.stock_id(), 10, self.char_id, "雇员1")
        self.assertTrue(second["ok"], second)
        self.assertEqual(second["target_qty"], 30)
        self.assertTrue(second["merged"])

    def test_undo_removes_purchase_batch(self):
        self.add(qty=10, unit_price=50)
        c = app.connect()
        try:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM purchase").fetchone()[0], 1)
        finally:
            c.close()
        res = app.undo_last()
        self.assertTrue(res["ok"], res)
        c = app.connect()
        try:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM stock").fetchone()[0], 0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM purchase").fetchone()[0], 0)
        finally:
            c.close()

    # ---- 安全线 ----
    def test_safety_line_boundaries(self):
        item_id, _ = app.resolve_item("青铜锭")
        self.add(qty=999)
        res = app.safety_line_set(item_id, 1000)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["line"]["status"], "low")
        self.assertEqual(res["line"]["short_qty"], 1)
        res = app.safety_line_set(item_id, 999)
        self.assertEqual(res["line"]["status"], "ok")

    def test_safety_line_zero_stock_still_listed(self):
        item_id, _ = app.resolve_item("水之水晶")
        self.assertTrue(app.safety_line_set(item_id, 500)["ok"])
        payload = app.safety_lines()
        line = next(x for x in payload["lines"] if x["item_id"] == item_id)
        self.assertEqual(line["status"], "empty")
        self.assertEqual(line["current_qty"], 0)

    def test_safety_line_rejects_zero(self):
        item_id, _ = app.resolve_item("青铜锭")
        res = app.safety_line_set(item_id, 0)
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("invalid"))

    # ---- 别名 ----
    def test_alias_merges_stock_and_purchase(self):
        alias = "旧名测试"
        self.add(name=alias, qty=10, allow_unbound=True, unit_price=10)
        self.add(qty=5)
        res = app.set_alias(alias, app.resolve_item("青铜锭")[0])
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["merged"], 1)
        c = app.connect()
        try:
            rows = c.execute(
                "SELECT item_name, SUM(qty) AS q FROM stock GROUP BY item_name"
            ).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["q"], 15)
            purchase = c.execute("SELECT item_name FROM purchase").fetchall()
            self.assertEqual(len(purchase), 1)
            self.assertEqual(purchase[0]["item_name"], "青铜锭")
        finally:
            c.close()

    # ---- 快照 ----
    def test_snapshot_restore_roundtrip(self):
        self.add(qty=100)
        snap = app.create_snapshot("manual", "unit-test")
        self.add(qty=50)  # set 覆盖为 50
        res = app.restore_snapshot(snap["name"])
        self.assertTrue(res["ok"], res)
        c = app.connect()
        try:
            self.assertEqual(c.execute("SELECT SUM(qty) FROM stock").fetchone()[0], 100)
        finally:
            c.close()

    # ---- 市场 ----
    def test_buy_plan_flags_truncation(self):
        old = market._fetch_listings
        market._fetch_listings = lambda region, ids, hq: {
            5057: {
                "rows": [{"price": 10, "qty": 5, "world": "银泪湖"}],
                "count": 200,
                "upload": 1793540212996,
            }
        }
        try:
            res = market.buy_plan("豆豆柴", False, [{"item_id": 5057, "quantity": 10}])
        finally:
            market._fetch_listings = old
        self.assertEqual(res["coverage"]["listings_truncated"], 1)
        self.assertEqual(res["items"][0]["short"], 5)
        self.assertTrue(res["freshness"]["oldest_upload"])

    def test_selftest_refuses_without_isolated_env(self):
        old = os.environ.pop("FF14_STOCK_DATA", None)
        try:
            self.assertFalse(app._selftest_allowed())
        finally:
            if old is not None:
                os.environ["FF14_STOCK_DATA"] = old

    # ---- CSV / 审计 ----
    def test_csv_cell_neutralizes_formulas(self):
        self.assertEqual(app._csv_cell("=1+1"), "'=1+1")
        self.assertEqual(app._csv_cell("@cmd"), "'@cmd")
        self.assertEqual(app._csv_cell("-5"), "-5")
        self.assertEqual(app._csv_cell("5,000"), '"5,000"')

    def test_audit_totals_match_stock_and_void_count(self):
        self.add(qty=100)
        self.add(qty=20)
        app.record_take(self.stock_id(), 30)
        app.undo_last()
        summary = app.audit_summary()
        self.assertTrue(summary["ok"], summary)
        c = app.connect()
        try:
            stock_total = c.execute("SELECT COALESCE(SUM(qty),0) FROM stock").fetchone()[0]
        finally:
            c.close()
        self.assertEqual(summary["totals"]["net"], stock_total)
        self.assertEqual(summary["void_count"], 1)

    # ---- 导入 / 成本 / 撤销搬移 ----
    def test_import_append_accumulates_same_cell(self):
        csv = ("material,character,world,account,location,hq,qty\n"
               "青铜锭,导入角色,红玉海,acc,背包,NQ,10\n"
               "青铜锭,导入角色,红玉海,acc,背包,NQ,5\n")
        res = app.import_apply(csv, "append")
        self.assertTrue(res["ok"], res)
        c = app.connect()
        try:
            total = c.execute(
                "SELECT COALESCE(SUM(qty),0) FROM stock WHERE item_name='青铜锭'"
            ).fetchone()[0]
            chars = c.execute(
                "SELECT COUNT(*) FROM character WHERE name='导入角色'"
            ).fetchone()[0]
        finally:
            c.close()
        self.assertEqual(total, 15)
        self.assertEqual(chars, 1)

    def test_import_preview_counts_duplicate_cell_as_update(self):
        csv = ("material,character,world,account,location,hq,qty\n"
               "青铜锭,预览角色,红玉海,acc,背包,NQ,10\n"
               "青铜锭,预览角色,红玉海,acc,背包,NQ,5\n"
               "黄铜锭,预览角色,红玉海,acc,背包,NQ,7\n")
        prep = app.prepare_import(csv)
        self.assertTrue(prep["ok"], prep)
        self.assertEqual(prep["will_add"], 2)
        self.assertEqual(prep["will_update"], 1)

    def test_set_cost_refuses_when_batches_exist(self):
        self.add(qty=10, unit_price=50)
        res = app.set_cost("青铜锭", 0, 99)
        self.assertFalse(res["ok"])
        self.assertIn("采购批次", res["error"])

    def test_undo_move_is_refused(self):
        self.add(qty=100)
        move = app.move_stock(self.stock_id(), 20, self.char_id, "雇员1")
        self.assertTrue(move["ok"], move)
        res = app.undo_last()
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "unsupported_move")
        self.assertIn("搬移", res["error"])

    def test_undo_position_edit_is_refused_even_after_note_edit(self):
        self.add(qty=100)
        sid = self.stock_id()
        edit = app.update_stock(sid, 100, self.char_id, "雇员1")
        self.assertTrue(edit["ok"], edit)
        c = app.connect()
        try:
            latest = c.execute(
                "SELECT id FROM ledger WHERE owner = ? ORDER BY id DESC LIMIT 1",
                (app.OWNER,),
            ).fetchone()["id"]
        finally:
            c.close()
        app.set_ledger_note(latest, "随便改备注")
        res = app.undo_last()
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "unsupported_move")

    def test_undo_does_not_cross_pending_ops(self):
        self.add(qty=50)
        self.add(qty=100)  # set 覆盖成 100
        pending = app.delete_location_stock(self.char_id, "背包")
        self.assertTrue(pending["ok"], pending)
        res = app.undo_last()
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "unsupported_op")
        c = app.connect()
        try:
            total = c.execute("SELECT COALESCE(SUM(qty),0) FROM stock").fetchone()[0]
        finally:
            c.close()
        self.assertEqual(total, 100)

    def test_import_ambiguous_account_is_rejected_batch(self):
        c = app.connect()
        try:
            for acc, qty in (("A", 10), ("B", 20)):
                row = c.execute(
                    "INSERT INTO character(owner, account, name, world, created_at)"
                    " VALUES(?,?,?,?,?)",
                    (app.OWNER, acc, "双胞胎", "红玉海", app.now_iso()),
                )
                cid = int(row.lastrowid)
                c.execute(
                    "INSERT INTO stock(owner, item_id, item_name, character_id,"
                    " location, hq, qty, source, updated_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?)",
                    (app.OWNER, app.resolve_item("青铜锭")[0], "青铜锭", cid,
                     "背包", 0, qty, "manual", app.now_iso()),
                )
            c.commit()
        finally:
            c.close()
        csv = ("material,character,world,account,location,hq,qty\n"
               "青铜锭,双胞胎,红玉海,,背包,NQ,10\n")
        prep = app.prepare_import(csv)
        self.assertEqual(len(prep["ambiguous"]), 1)
        res = app.import_apply(csv, "append")
        self.assertFalse(res["ok"])
        self.assertIn("歧义", res["error"])
        c = app.connect()
        try:
            total = c.execute(
                "SELECT COALESCE(SUM(qty),0) FROM stock WHERE item_name='青铜锭'"
            ).fetchone()[0]
        finally:
            c.close()
        self.assertEqual(total, 30)

    def test_import_with_account_keeps_two_characters(self):
        csv = ("material,character,world,account,location,hq,qty\n"
               "青铜锭,双胞胎,红玉海,A,背包,NQ,10\n"
               "青铜锭,双胞胎,红玉海,B,背包,NQ,20\n")
        res = app.import_apply(csv, "overwrite")
        self.assertTrue(res["ok"], res)
        c = app.connect()
        try:
            rows = c.execute(
                "SELECT qty FROM stock WHERE item_name='青铜锭' ORDER BY qty"
            ).fetchall()
        finally:
            c.close()
        self.assertEqual([r["qty"] for r in rows], [10, 20])

    def test_fc_stock_does_not_follow_character_after_switch(self):
        c = app.connect()
        try:
            ids = {}
            for name in ("A队", "B队"):
                row = c.execute(
                    "INSERT INTO fc(owner, name, world, created_at) VALUES(?,?,?,?)",
                    (app.OWNER, name, "红玉海", app.now_iso()),
                )
                ids[name] = int(row.lastrowid)
            c.execute("UPDATE character SET fc_id = ? WHERE id = ?",
                      (ids["A队"], self.char_id))
            c.commit()
        finally:
            c.close()
        self.add(qty=90, loc="部队柜")
        self.assertTrue(app.set_character_fc(self.char_id, ids["B队"])["ok"])
        try:
            a_total = sum(x["total"] for x in app.fc_stock(ids["A队"])["items"])
            b_total = sum(x["total"] for x in app.fc_stock(ids["B队"])["items"])
            self.assertEqual(a_total, 90)
            self.assertEqual(b_total, 0)
        finally:
            app.set_character_fc(self.char_id, 0)

    def test_reconcile_reports_missing_stock_row(self):
        self.add(qty=100)
        c = app.connect()
        try:
            c.execute("DELETE FROM stock WHERE owner = ?", (app.OWNER,))
            c.commit()
        finally:
            c.close()
        res = app.reconcile()
        self.assertTrue(any(i["type"] == "ledger_only" for i in res["issues"]), res)

    # ---- 成本总览 / 数量边界 ----
    def test_cost_overview_sums_all_stock(self):
        self.add(qty=100)
        self.assertEqual(app.set_cost("青铜锭", 0, 5)["ok"], True)
        res = app.cost_overview()
        self.assertTrue(res["ok"])
        self.assertEqual(res["items_total"], 1)
        self.assertEqual(res["items_with_cost"], 1)
        self.assertAlmostEqual(res["total_value"], 500.0)

    def test_qty_rejects_float_zero_and_negative(self):
        for bad in (2.5, "12", -1, None, True):
            res = self.add(qty=bad)
            self.assertFalse(res["ok"], bad)
            self.assertTrue(res.get("invalid"), bad)
        res = self.add(qty=0, mode="add")
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("invalid"))
        c = app.connect()
        try:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM stock").fetchone()[0], 0)
        finally:
            c.close()

    def test_set_zero_clears_row(self):
        self.add(qty=100)
        res = self.add(qty=0)
        self.assertTrue(res["ok"], res)
        c = app.connect()
        try:
            self.assertEqual(c.execute("SELECT qty FROM stock").fetchone()[0], 0)
        finally:
            c.close()

    def test_qty_rejects_above_max_and_merge_overflow(self):
        res = self.add(qty=app.MAX_ITEM_QTY + 1)
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("invalid"))
        self.assertTrue(self.add(qty=app.MAX_ITEM_QTY, mode="add")["ok"])
        res = self.add(qty=2, mode="add")
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("invalid"))
        c = app.connect()
        try:
            self.assertEqual(c.execute("SELECT qty FROM stock").fetchone()[0],
                             app.MAX_ITEM_QTY)
        finally:
            c.close()

    def test_take_move_update_reject_non_integer_qty(self):
        self.add(qty=100)
        sid = self.stock_id()
        for res in (
            app.record_take(sid, 2.5),
            app.move_stock(sid, 2.5, self.char_id, "雇员1"),
            app.update_stock(sid, 2.5, self.char_id, "背包"),
        ):
            self.assertFalse(res["ok"])
            self.assertTrue(res.get("invalid"))
        c = app.connect()
        try:
            self.assertEqual(c.execute("SELECT qty FROM stock").fetchone()[0], 100)
        finally:
            c.close()

    def test_expand_recipe_rejects_float_target(self):
        saved = app.RECIPES
        app.RECIPES = {"1": [{"row": 1, "amount": 1, "level": 1, "ingredients": []}]}
        try:
            res = app.expand_recipe([{"item_id": 1, "quantity": 2.5}])
        finally:
            app.RECIPES = saved
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("invalid"))

    def test_import_skips_row_above_max(self):
        csv = ("material,character,world,account,location,hq,qty\n"
               f"青铜锭,测试角色,红玉海,test,背包,NQ,{app.MAX_ITEM_QTY + 1}\n")
        prep = app.prepare_import(csv)
        self.assertEqual(len(prep["skipped"]), 1)
        self.assertIn("上限", prep["skipped"][0]["reason"])

    # ---- 位置 / 批量 / 单实例 / 备注 ----
    def test_record_stock_rejects_unknown_new_location(self):
        res = self.add(qty=10, loc="月球基地")
        self.assertFalse(res["ok"])
        self.assertIn("位置不合法", res["error"])

    def test_record_stock_keeps_legacy_custom_location(self):
        c = app.connect()
        try:
            c.execute(
                "INSERT INTO stock(owner, item_id, item_name, character_id,"
                " location, hq, qty, source, updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (app.OWNER, app.resolve_item("青铜锭")[0], "青铜锭", self.char_id,
                 "旧位置", 0, 3, "manual", app.now_iso()),
            )
            c.commit()
        finally:
            c.close()
        res = self.add(qty=8, loc="旧位置")
        self.assertTrue(res["ok"], res)

    def test_batch_accepts_employee_6_to_10(self):
        res = app._record_batch_line(self.char_id, "青铜锭 5 雇员7", "背包")
        self.assertTrue(res["ok"], res)
        c = app.connect()
        try:
            row = c.execute(
                "SELECT location, qty FROM stock WHERE owner = ?", (app.OWNER,)
            ).fetchone()
        finally:
            c.close()
        self.assertEqual((row["location"], row["qty"]), ("雇员7", 5))

    @unittest.skipUnless(os.name == "nt", "Windows 文件锁")
    def test_second_instance_is_rejected(self):
        import msvcrt
        app._release_data_lock()
        path = app.DATA_DIR / "stock.lock"
        path.touch(exist_ok=True)
        fh = open(path, "r+b")
        try:
            if fh.seek(0, os.SEEK_END) == 0:
                fh.write(b"x")
                fh.flush()
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            self.assertIn("占用", app._acquire_data_lock())
        finally:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            fh.close()
            app._release_data_lock()

    def test_void_with_empty_note_keeps_original(self):
        self.add(qty=10)
        c = app.connect()
        try:
            lid = int(c.execute(
                "SELECT id FROM ledger WHERE owner = ? ORDER BY id DESC LIMIT 1",
                (app.OWNER,),
            ).fetchone()["id"])
        finally:
            c.close()
        app.set_ledger_note(lid, "原备注")
        self.assertTrue(app.set_ledger_void(lid, True, "")["ok"])
        c = app.connect()
        try:
            row = c.execute("SELECT note, void FROM ledger WHERE id = ?", (lid,)).fetchone()
        finally:
            c.close()
        self.assertEqual((row["note"], row["void"]), ("原备注", 1))

    # ---- 发布前复核 V01–V04 ----
    def test_legacy_move_undo_blocked_after_note_edit(self):
        self.add(qty=100)
        self.assertTrue(app.move_stock(self.stock_id(), 30, self.char_id, "雇员1")["ok"])
        c = app.connect()
        try:
            c.execute("ALTER TABLE ledger DROP COLUMN op_group")
            c.execute("UPDATE ledger SET note = '普通备注'")
            c.commit()
        finally:
            c.close()
        app.init_db()  # 旧结构升级
        res = app.undo_last()
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "unsupported_move")
        c = app.connect()
        try:
            total = c.execute("SELECT COALESCE(SUM(qty),0) FROM stock").fetchone()[0]
        finally:
            c.close()
        self.assertEqual(total, 100)

    def test_legacy_pair_without_group_is_refused_by_same_second_guard(self):
        self.add(qty=100)
        self.assertTrue(app.move_stock(self.stock_id(), 30, self.char_id, "雇员1")["ok"])
        c = app.connect()
        try:
            c.execute("UPDATE ledger SET op_group = '', note = '普通备注'")
            c.commit()
        finally:
            c.close()
        res = app.undo_last()
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "unsupported_move")

    def test_restore_migrates_missing_stock_updated_at(self):
        self.add(qty=100)
        snap = app.create_snapshot("manual", "v02-updated-at")
        self.add(qty=150)
        bad = TEST_DIR / "candidate-no-updated-at.db"
        shutil.copyfile(app.SNAP_DIR / snap["name"], bad)
        c = sqlite3.connect(bad)
        try:
            c.execute("ALTER TABLE stock DROP COLUMN updated_at")
            c.commit()
        finally:
            c.close()
        info = app.inspect_db_file(bad)
        self.assertTrue(info["ok"], info)
        res = app._install_db(bad, info)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["replaced"])
        c = app.connect()
        try:
            row = c.execute("SELECT qty, updated_at FROM stock").fetchone()
        finally:
            c.close()
        self.assertEqual(row["qty"], 100)

    def test_restore_migrates_missing_stock_item_id(self):
        self.add(qty=100)
        snap = app.create_snapshot("manual", "v02-item-id")
        self.add(qty=150)
        bad = TEST_DIR / "candidate-no-item-id.db"
        shutil.copyfile(app.SNAP_DIR / snap["name"], bad)
        c = sqlite3.connect(bad)
        try:
            c.execute("DROP INDEX IF EXISTS idx_stock_owner_item")
            c.execute("ALTER TABLE stock DROP COLUMN item_id")
            c.commit()
        finally:
            c.close()
        info = app.inspect_db_file(bad)
        self.assertTrue(info["ok"], info)
        res = app._install_db(bad, info)
        self.assertTrue(res["ok"], res)
        c = app.connect()
        try:
            row = c.execute("SELECT item_name, item_id FROM stock").fetchone()
        finally:
            c.close()
        self.assertEqual(row["item_name"], "青铜锭")
        self.assertEqual(row["item_id"], 0)

    def test_restore_rejects_missing_core_column(self):
        self.add(qty=100)
        snap = app.create_snapshot("manual", "v02-core")
        self.add(qty=150)
        bad = TEST_DIR / "candidate-no-qty.db"
        shutil.copyfile(app.SNAP_DIR / snap["name"], bad)
        c = sqlite3.connect(bad)
        try:
            c.execute("ALTER TABLE stock DROP COLUMN qty")
            c.commit()
        finally:
            c.close()
        info = app.inspect_db_file(bad)
        self.assertFalse(info["ok"])
        res = app._install_db(bad, info)
        self.assertFalse(res["ok"])
        self.assertEqual(res["stage"], "not_replaced")
        c = app.connect()
        try:
            self.assertEqual(c.execute("SELECT qty FROM stock").fetchone()["qty"], 150)
        finally:
            c.close()

    def test_reconcile_clean_after_pending_drop(self):
        self.add(qty=100, loc="雇员1")
        self.assertTrue(app.delete_location_stock(self.char_id, "雇员1")["ok"])
        self.assertEqual(app.reconcile()["issues"], [])
        c = app.connect()
        try:
            pid = int(c.execute(
                "SELECT id FROM stock WHERE owner = ? AND location = ?",
                (app.OWNER, app.PENDING_LOC),
            ).fetchone()["id"])
        finally:
            c.close()
        self.assertTrue(app.pending_drop(pid)["ok"], "pending_drop")
        self.assertEqual(app.reconcile()["issues"], [])

    def test_reconcile_clean_after_pending_move_back(self):
        self.add(qty=100, loc="雇员1")
        self.assertTrue(app.delete_location_stock(self.char_id, "雇员1")["ok"])
        c = app.connect()
        try:
            pid = int(c.execute(
                "SELECT id FROM stock WHERE owner = ? AND location = ?",
                (app.OWNER, app.PENDING_LOC),
            ).fetchone()["id"])
        finally:
            c.close()
        self.assertTrue(app.pending_move(pid, self.char_id, "背包")["ok"])
        self.assertEqual(app.reconcile()["issues"], [])

    def test_reconcile_clean_after_fc_disband(self):
        fc_id, char2 = self._make_two_fc_rows()
        self.assertTrue(app.fc_delete(fc_id, "void")["ok"])
        self.assertEqual(app.reconcile()["issues"], [])
        app.set_character_fc(char2, 0)

    def _make_two_fc_rows(self):
        import time as _time
        tag = str(_time.time_ns())
        c = app.connect()
        try:
            row = c.execute(
                "INSERT INTO fc(owner, name, world, created_at) VALUES(?,?,?,?)",
                (app.OWNER, f"测试部队-{tag}", "红玉海", app.now_iso()),
            )
            fc_id = int(row.lastrowid)
            row = c.execute(
                "INSERT INTO character(owner, account, name, world, created_at)"
                " VALUES(?,?,?,?,?)",
                (app.OWNER, f"test2-{tag}", f"测试角色2-{tag}", "红玉海", app.now_iso()),
            )
            char2 = int(row.lastrowid)
            c.execute("UPDATE character SET fc_id = ? WHERE id IN (?, ?)",
                      (fc_id, self.char_id, char2))
            c.commit()
        finally:
            c.close()
        self.add(qty=90, loc="部队柜")
        self.assertTrue(app.record_stock(char2, "青铜锭", "部队柜", 90)["ok"])
        return fc_id, char2

    def test_reconcile_clean_after_fc_merge(self):
        fc_id, char2 = self._make_two_fc_rows()
        c = app.connect()
        try:
            keep = int(c.execute(
                "SELECT id FROM stock WHERE character_id = ?", (self.char_id,)
            ).fetchone()["id"])
        finally:
            c.close()
        res = app.fc_merge_apply(fc_id, [{
            "item_name": "青铜锭", "hq": 0, "qty": 90, "keep_stock_id": keep,
        }])
        self.assertTrue(res["ok"], res)
        self.assertEqual(app.reconcile()["issues"], [])
        app.set_character_fc(char2, 0)

    def test_reconcile_accepts_legacy_fc_merged_summary(self):
        fc_id, char2 = self._make_two_fc_rows()
        c = app.connect()
        try:
            c.execute("DELETE FROM stock WHERE character_id = ?", (char2,))
            c.execute(
                "INSERT INTO ledger(owner, ts, action, item_id, item_name, character_id,"
                " location, hq, fc_id, delta, qty_after, note)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (app.OWNER, app.now_iso(), "fc_merged",
                 app.resolve_item("青铜锭")[0], "青铜锭", self.char_id, "", 0,
                 fc_id, -90, 90, "旧版归并汇总"),
            )
            c.commit()
        finally:
            c.close()
        self.assertEqual(app.reconcile()["issues"], [])
        app.set_character_fc(char2, 0)

    def test_pending_move_merge_over_max_is_rejected(self):
        self.add(qty=app.MAX_ITEM_QTY)
        self.add(qty=1, loc="雇员1")
        self.assertTrue(app.delete_location_stock(self.char_id, "雇员1")["ok"])
        c = app.connect()
        try:
            pid = int(c.execute(
                "SELECT id FROM stock WHERE owner = ? AND location = ?",
                (app.OWNER, app.PENDING_LOC),
            ).fetchone()["id"])
        finally:
            c.close()
        res = app.pending_move(pid, self.char_id, "背包")
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("invalid"))
        c = app.connect()
        try:
            bag = c.execute(
                "SELECT qty FROM stock WHERE location = '背包'"
            ).fetchone()["qty"]
            pending = c.execute(
                "SELECT COUNT(*) FROM stock WHERE location = ?", (app.PENDING_LOC,)
            ).fetchone()[0]
            rows = c.execute(
                "SELECT COUNT(*) FROM ledger WHERE action = 'pending_move'"
            ).fetchone()[0]
        finally:
            c.close()
        self.assertEqual(bag, app.MAX_ITEM_QTY)
        self.assertEqual(pending, 1)
        self.assertEqual(rows, 0)

    def test_delete_location_pending_merge_over_max_is_rejected(self):
        self.add(qty=app.MAX_ITEM_QTY, loc="雇员1")
        self.assertTrue(app.delete_location_stock(self.char_id, "雇员1")["ok"])
        self.add(qty=1, loc="雇员1")
        res = app.delete_location_stock(self.char_id, "雇员1")
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("invalid"))
        c = app.connect()
        try:
            pending = c.execute(
                "SELECT qty FROM stock WHERE location = ?", (app.PENDING_LOC,)
            ).fetchone()["qty"]
            source = c.execute(
                "SELECT qty FROM stock WHERE location = '雇员1'"
            ).fetchone()["qty"]
        finally:
            c.close()
        self.assertEqual(pending, app.MAX_ITEM_QTY)
        self.assertEqual(source, 1)

    def test_security_guards_reject_bad_host_and_missing_csrf(self):
        import http.client
        import threading

        httpd = app.FastHTTPServer(("127.0.0.1", 0), app.Handler)
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request("GET", "/api/state")
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(data["ok"])
            self.assertIs(data["local"], True)
            conn.close()

            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request("GET", "/api/state", headers={"Host": "evil.example"})
            resp = conn.getresponse()
            self.assertEqual(resp.status, 403)
            resp.read()
            conn.close()

            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request(
                "POST", "/api/db/restore", body=b"",
                headers={"Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            self.assertEqual(resp.status, 403)
            resp.read()
            conn.close()
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_local_only_routes_are_declared(self):
        for route in ("/api/db/preview", "/api/db/restore",
                      "/api/snapshot/restore", "/api/snapshot/delete",
                      "/api/snapshot/cleanup", "/api/data/backup",
                      "/api/ocr/retainers", "/api/ocr/recognize", "/api/ocr/commit"):
            self.assertIn(route, app.LOCAL_ONLY_POST)
        for route in ("/api/snapshot/download", "/api/data-dir",
                      "/api/ocr/status", "/api/ocr/retainers"):
            self.assertIn(route, app.LOCAL_ONLY_GET)
        handler = app.Handler.__new__(app.Handler)
        handler.client_address = ("192.168.1.50", 1234)
        self.assertFalse(handler._is_local_client())

    def _serve_http(self, handler_cls):
        httpd = app.FastHTTPServer(("127.0.0.1", 0), handler_cls)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        return httpd, thread, port

    def _stop_http(self, httpd, thread):
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)

    def _http(self, port, method, path, headers=None, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def _remote_handler(self):
        class RemoteHandler(app.Handler):
            def setup(self):
                super().setup()
                # 测试替身：只模拟服务端识别到的对端地址，不伪造 Host / X-Forwarded-For
                self.client_address = ("192.0.2.50", 54321)

        return RemoteHandler

    def _headers(self, port):
        return {
            "Host": f"127.0.0.1:{port}",
            "Origin": f"http://127.0.0.1:{port}",
            "Content-Type": "application/json",
            "X-CSRF-Token": app.CSRF_TOKEN,
        }

    def test_remote_api_blocked_when_lan_disabled(self):
        saved = app.LAN_ENABLED
        app.LAN_ENABLED = False
        httpd, thread, port = self._serve_http(self._remote_handler())
        try:
            status, _ = self._http(port, "GET", "/api/state",
                                   {"Host": f"127.0.0.1:{port}"})
            self.assertEqual(status, 403)
        finally:
            app.LAN_ENABLED = saved
            self._stop_http(httpd, thread)

    def test_remote_local_only_routes_blocked(self):
        saved = app.LAN_ENABLED
        app.LAN_ENABLED = True
        httpd, thread, port = self._serve_http(self._remote_handler())
        patched = ("set_lan", "backup_now", "build_recipe_index",
                   "build_npc_shop_index", "restore_snapshot",
                   "cleanup_legacy_snapshots", "delete_snapshot",
                   "preview_db_file", "_install_db")
        originals = {name: getattr(app, name) for name in patched}
        calls: list[str] = []

        def no_side_effect(name):
            def call(*_args, **_kwargs):
                calls.append(name)
                return {"ok": True}

            return call

        startfile = getattr(app.os, "startfile", None)
        try:
            for name in patched:
                setattr(app, name, no_side_effect(name))
            if startfile is not None:
                app.os.startfile = no_side_effect("startfile")
            headers = self._headers(port)
            for route in sorted(app.LOCAL_ONLY_GET):
                status, _ = self._http(port, "GET", route, headers)
                self.assertEqual(status, 403, route)
            for route in sorted(app.LOCAL_ONLY_POST):
                status, _ = self._http(port, "POST", route, headers, b"{}")
                self.assertEqual(status, 403, route)
            self.assertEqual(calls, [], "危险处理被执行")
        finally:
            for name, func in originals.items():
                setattr(app, name, func)
            if startfile is not None:
                app.os.startfile = startfile
            app.LAN_ENABLED = saved
            self._stop_http(httpd, thread)

    def test_remote_early_403_drains_body(self):
        httpd, thread, port = self._serve_http(self._remote_handler())
        try:
            headers = self._headers(port)
            body = b'{"pad":"' + b"x" * 32768 + b'"}'
            for _ in range(25):
                status, _ = self._http(
                    port, "POST", "/api/data/backup", headers, body
                )
                self.assertEqual(status, 403)
        finally:
            self._stop_http(httpd, thread)

    def test_security_guards_host_origin_csrf(self):
        httpd, thread, port = self._serve_http(app.Handler)
        try:
            headers = self._headers(port)
            status, _ = self._http(port, "GET", "/api/state",
                                   {"Host": "evil.example"})
            self.assertEqual(status, 403)

            bad_origin = dict(headers, Origin="http://evil.example")
            status, _ = self._http(port, "POST", "/api/undo", bad_origin, b"{}")
            self.assertEqual(status, 403)

            body = json.dumps({
                "character_id": self.char_id,
                "item_name": "青铜锭",
                "location": "背包",
                "qty": 1,
            }).encode("utf-8")
            csrf_calls: list[int] = []
            saved_record = app.record_stock
            app.record_stock = lambda *a, **k: csrf_calls.append(1) or {"ok": True}
            try:
                for token in (None, "wrong-token"):
                    hdrs = dict(headers)
                    if token is None:
                        hdrs.pop("X-CSRF-Token")
                    else:
                        hdrs["X-CSRF-Token"] = token
                    status, _ = self._http(port, "POST", "/api/stock", hdrs, body)
                    self.assertEqual(status, 403)
                self.assertEqual(csrf_calls, [])
            finally:
                app.record_stock = saved_record

            status, data = self._http(port, "POST", "/api/undo", headers, b"{}")
            self.assertEqual(status, 200)
            self.assertFalse(json.loads(data.decode("utf-8"))["ok"])
        finally:
            self._stop_http(httpd, thread)

    def test_root_serves_v2_and_v1_direct_urls(self):
        httpd, thread, port = self._serve_http(app.Handler)
        try:
            status, body = self._http(port, "GET", "/", {"Host": f"127.0.0.1:{port}"})
            self.assertEqual(status, 200)
            self.assertIn(b"refreshAfterWrite", body)
            self.assertIn(b"mgr-drawer", body)

            status, body = self._http(port, "GET", "/index.html", {"Host": f"127.0.0.1:{port}"})
            self.assertEqual(status, 200)
            self.assertIn(b"qty-mode", body)

            status, body = self._http(port, "GET", "/calculator.html", {"Host": f"127.0.0.1:{port}"})
            self.assertEqual(status, 200)
            self.assertIn(b"dragListeners", body)
        finally:
            self._stop_http(httpd, thread)

    def test_lan_state_uses_actual_port(self):
        saved = app._PORT
        try:
            app._PORT = 9123
            self.assertEqual(app.lan_state()["port"], 9123)
        finally:
            app._PORT = saved

    def test_data_sources_are_pinned(self):
        self.assertEqual(datasource.SAINT_GH, "thewakingsands/ffxiv-datamining-cn")
        self.assertRegex(datasource.SAINT_REF, r"^[0-9a-f]{40}$")
        for url in (app.ITEMS_URL, app.RECIPE_URL, app.RECIPE_LEVEL_URL):
            self.assertIn(datasource.SAINT_GH, url)
            self.assertIn(datasource.SAINT_REF, url)
            self.assertNotIn("@master", url)
        for url in datasource.saint_mirrors("Recipe.csv"):
            self.assertIn(datasource.SAINT_GH, url)
            self.assertIn(datasource.SAINT_REF, url)
            self.assertNotIn("/master/", url)

    # ---- 清单同步 S2 ----
    def test_recipe_list_save_create_update_and_meta(self):
        res = app.recipe_list_save("清单A", 0, self._list_payload())
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["revision"], 1)
        got = app.recipe_list_get("清单A")
        self.assertTrue(got["ok"], got)
        self.assertEqual(got["payload"]["targets"][0]["quantity"], 10)

        res = app.recipe_list_save("清单A", 1, self._list_payload(20), "phone")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["revision"], 2)
        got = app.recipe_list_get("清单A")
        self.assertEqual(got["payload"]["targets"][0]["quantity"], 20)
        meta = app.recipe_list_meta()
        self.assertEqual(meta["lists"], [{
            "name": "清单A", "revision": 2,
            "updated_at": meta["lists"][0]["updated_at"], "updated_by": "phone",
        }])

    def test_recipe_list_conflict_returns_server_payload(self):
        self.assertTrue(app.recipe_list_save("冲突清单", 0, self._list_payload(10))["ok"])
        res = app.recipe_list_save("冲突清单", 0, self._list_payload(99))
        self.assertFalse(res["ok"])
        self.assertTrue(res["conflict"])
        self.assertEqual(res["name"], "冲突清单")
        self.assertTrue(res["error"])
        self.assertTrue(res["updated_at"])
        self.assertEqual(res["revision"], 1)
        self.assertEqual(res["payload"]["targets"][0]["quantity"], 10)
        self.assertEqual(
            app.recipe_list_get("冲突清单")["payload"]["targets"][0]["quantity"], 10
        )

    def test_recipe_list_delete_idempotent_and_working_protected(self):
        self.assertTrue(app.recipe_list_save("删我", 0, self._list_payload())["ok"])
        self.assertTrue(app.recipe_list_delete("删我", 1)["ok"])
        self.assertTrue(app.recipe_list_delete("删我")["ok"])
        self.assertFalse(app.recipe_list_get("删我")["ok"])

        self.assertTrue(app.recipe_list_save("__working__", 0, self._list_payload())["ok"])
        res = app.recipe_list_delete("__working__")
        self.assertFalse(res["ok"])
        self.assertIn("不可删除", res["error"])

    def test_recipe_list_delete_conflict_returns_server_payload(self):
        self.assertTrue(app.recipe_list_save("删冲突", 0, self._list_payload())["ok"])
        res = app.recipe_list_delete("删冲突", 0)
        self.assertFalse(res["ok"])
        self.assertTrue(res["conflict"])
        self.assertEqual(res["name"], "删冲突")
        self.assertTrue(res["error"])
        self.assertTrue(res["updated_at"])
        self.assertEqual(res["revision"], 1)
        self.assertEqual(res["payload"]["targets"][0]["quantity"], 10)

    def test_recipe_list_validation_rejects_bad_payloads(self):
        good = self._list_payload()
        bad_payloads = []
        p = dict(good, schema=2)
        bad_payloads.append(p)
        p = dict(good, targets=[dict(good["targets"][0], quantity=0)])
        bad_payloads.append(p)
        p = dict(good, targets=[dict(good["targets"][0], quantity=2.5)])
        bad_payloads.append(p)
        p = dict(good, targets=[dict(good["targets"][0], hq=1)])
        bad_payloads.append(p)
        p = dict(good, overrides={"5056": "foo"})
        bad_payloads.append(p)
        p = dict(good, overrides={"x": "buy"})
        bad_payloads.append(p)
        p = dict(good, targets=[dict(good["targets"][0], name="x" * 300000)])
        bad_payloads.append(p)
        for payload in bad_payloads:
            res = app.recipe_list_save("校验", 0, payload)
            self.assertFalse(res["ok"], payload)
            self.assertTrue(res.get("invalid"), res)
        self.assertFalse(app.recipe_list_save("x" * 61, 0, good)["ok"])
        self.assertFalse(app.recipe_list_save("", 0, good)["ok"])
        self.assertFalse(app.recipe_list_save("校验", 0, good, "x" * 65)["ok"])

    def test_recipe_list_http_conflict_is_409(self):
        self.assertTrue(app.recipe_list_save("HTTP冲突", 0, self._list_payload())["ok"])
        httpd, thread, port = self._serve_http(app.Handler)
        try:
            body = json.dumps({
                "name": "HTTP冲突",
                "base_revision": 0,
                "payload": self._list_payload(99),
            }).encode("utf-8")
            status, data = self._http(
                port, "POST", "/api/recipe/list/save", self._headers(port), body
            )
            self.assertEqual(status, 409)
            result = json.loads(data.decode("utf-8"))
            self.assertTrue(result["conflict"])
            self.assertEqual(result["name"], "HTTP冲突")
            self.assertTrue(result["error"])
            self.assertTrue(result["updated_at"])
            self.assertEqual(result["revision"], 1)
            self.assertEqual(result["payload"]["targets"][0]["quantity"], 10)
        finally:
            self._stop_http(httpd, thread)

    def test_recipe_list_http_routes(self):
        httpd, thread, port = self._serve_http(app.Handler)
        try:
            headers = self._headers(port)
            body = json.dumps({
                "name": "HTTPList",
                "base_revision": 0,
                "payload": self._list_payload(),
            }).encode("utf-8")
            status, data = self._http(
                port, "POST", "/api/recipe/list/save", headers, body
            )
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(data.decode("utf-8"))["revision"], 1)

            status, data = self._http(port, "GET", "/api/recipe/lists", headers)
            self.assertEqual(status, 200)
            names = [x["name"] for x in json.loads(data.decode("utf-8"))["lists"]]
            self.assertIn("HTTPList", names)

            status, data = self._http(
                port, "GET", "/api/recipe/list?name=HTTPList", headers
            )
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(data.decode("utf-8"))["payload"]["schema"], 1)

            body = json.dumps({"name": "HTTPList", "base_revision": 1}).encode("utf-8")
            status, data = self._http(
                port, "POST", "/api/recipe/list/delete", headers, body
            )
            self.assertEqual(status, 200)
            self.assertTrue(json.loads(data.decode("utf-8"))["ok"])

            status, data = self._http(
                port, "GET", "/api/recipe/list?name=HTTPList", headers
            )
            self.assertEqual(status, 200)
            self.assertFalse(json.loads(data.decode("utf-8"))["ok"])
        finally:
            self._stop_http(httpd, thread)

    def test_recipe_list_survives_snapshot_restore(self):
        self.assertTrue(app.recipe_list_save("快照清单", 0, self._list_payload(10))["ok"])
        snap = app.create_snapshot("manual", "recipe-list-test")
        self.assertTrue(app.recipe_list_save("快照清单", 1, self._list_payload(20))["ok"])
        self.assertTrue(app.restore_snapshot(snap["name"])["ok"])
        got = app.recipe_list_get("快照清单")
        self.assertTrue(got["ok"], got)
        self.assertEqual(got["revision"], 1)
        self.assertEqual(got["payload"]["targets"][0]["quantity"], 10)

    def test_recipe_list_table_is_created_for_old_db(self):
        c = app.connect()
        try:
            c.execute("DROP TABLE recipe_list")
            c.commit()
        finally:
            c.close()
        app.init_db()
        c = app.connect()
        try:
            count = c.execute("SELECT COUNT(*) FROM recipe_list").fetchone()[0]
        finally:
            c.close()
        self.assertEqual(count, 0)
        self.assertTrue(app.inspect_db_file(app.DB_PATH, strict=True)["ok"])

    # ---- 恢复 ----
    def test_restore_rejects_incomplete_schema(self):
        self.add(qty=100)
        bad = TEST_DIR / "bad-schema.db"
        bad.unlink(missing_ok=True)
        c = sqlite3.connect(bad)
        try:
            c.execute("CREATE TABLE character(id INTEGER)")
            c.execute("CREATE TABLE stock(id INTEGER)")
            c.execute("CREATE TABLE ledger(id INTEGER)")
            c.commit()
        finally:
            c.close()
        info = app.inspect_db_file(bad)
        self.assertFalse(info["ok"])
        res = app._install_db(bad, info)
        self.assertFalse(res["ok"])
        self.assertFalse(res["replaced"])
        self.assertEqual(res["stage"], "not_replaced")
        c = app.connect()
        try:
            self.assertEqual(c.execute("SELECT COALESCE(SUM(qty),0) FROM stock").fetchone()[0], 100)
        finally:
            c.close()

    def test_restore_rolls_back_if_init_fails_after_replace(self):
        self.add(qty=100)
        snap = app.create_snapshot("manual", "r02-test")
        self.add(qty=150)
        original = app.init_db
        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            if calls["n"] == 1:
                raise sqlite3.Error("injected init failure")
            return original()

        app.init_db = flaky
        try:
            res = app.restore_snapshot(snap["name"])
        finally:
            app.init_db = original
        self.assertFalse(res["ok"])
        self.assertTrue(res["replaced"])
        self.assertTrue(res["rolled_back"])
        self.assertEqual(res["stage"], "rolled_back")
        c = app.connect()
        try:
            self.assertEqual(c.execute("SELECT COALESCE(SUM(qty),0) FROM stock").fetchone()[0], 150)
        finally:
            c.close()

    # ---- 截图辅助录入（本地 OCR，Mock RPC 隔离测试）----
    def _make_test_png(self, path: Path, width: int = 680, height: int = 580,
                       dark_rect: tuple[int, int, int, int] | None = None) -> Path:
        bg_row = bytes((40, 48, 66)) * width
        rows = [bytearray(bg_row) for _ in range(height)]
        if dark_rect is not None:
            dx0, dy0, dw, dh = dark_rect
            for yy in range(max(0, dy0), min(height, dy0 + dh)):
                for xx in range(max(0, dx0), min(width, dx0 + dw)):
                    rows[yy][xx * 3 : xx * 3 + 3] = b"\x10\x10\x12"
        ocr_assist.save_png_rgb(path, width, height, rows)
        return path

    @staticmethod
    def _ocr_line(text: str, x: float, y: float, w: float, h: float = 16.0,
                  words: list[tuple[str, float, float, float, float]] | None = None) -> dict:
        if words is None:
            words = [(text, x, y, w, h)]
        return {
            "text": text,
            "box": [x, y, w, h],
            "words": [{"text": wt, "box": [wx, wy, ww, wh]} for wt, wx, wy, ww, wh in words],
        }

    def _mock_holding_rpc(
        self,
        *,
        item_name: str = "青铜锭",
        total_raw: str = "3,938",
        row_specs: list[dict] | None = None,
        hover_line: dict | None = None,
    ):
        """构造完整两遍 recognize + probe 的确定性假替身，无须本机装有 ff14-ocr-helper.exe。"""
        if row_specs is None:
            row_specs = [
                {"label": "背包", "qty": "285", "status": "diamond", "block": True},
                {"label": "兵装库", "qty": "0", "status": "diamond", "block": False},
                {"label": "装备中", "qty": "0", "status": "diamond", "block": False},
                {"label": "陆行鸟鞍囊", "qty": "666", "status": "check", "block": False},
                {"label": "收藏柜", "qty": "0", "status": "question", "block": False},
                {"label": "投影台", "qty": "0", "status": "question", "block": False},
                {"label": "小库洛", "qty": "0", "status": "question", "block": False, "float_tail": "2,987"},
                {"label": "风丸", "qty": "999+", "status": "check", "block": True},
            ]

        full_lines = [
            self._ocr_line("道具名", 40, 42, 48, 16),
            self._ocr_line("总数", 560, 42, 36, 16),
            self._ocr_line(item_name, 42, 70, 64, 16),
            self._ocr_line(total_raw, 536, 70, 60, 16),
            self._ocr_line("搜索范围", 40, 108, 64, 16),
            self._ocr_line("搜索结果", 280, 108, 64, 16),
            self._ocr_line("位置", 470, 108, 36, 16),
        ]
        for idx, spec in enumerate(row_specs):
            ry = 140.0 + idx * 30.0
            full_lines.append(self._ocr_line(spec["label"], 40, ry, max(32.0, len(spec["label"]) * 16.0), 16.0))
            if spec.get("block"):
                full_lines.append(self._ocr_line("区块[1]", 470, ry, 56, 16))
        if hover_line is not None:
            full_lines.append(hover_line)
        full_lines.append(self._ocr_line("部分位置显示的是旧情报", 40, 140.0 + len(row_specs) * 30.0 + 18.0, 180, 15))

        # 计算与 build_adaptive_anchored_canvas 一致的行带中心 y 与结果列起点 dst_rx0
        rh = 16.0
        row_step = 30.0
        half_h = max(9, int(round(row_step * 0.38)))
        patch_h = half_h * 2
        band_pad = max(6, int(round(rh * 0.45)))
        band_h = patch_h + band_pad
        pad_y = max(8, int(round(rh * 0.6)))
        pad_x = max(8, int(round(rh * 0.6)))
        bridge_w = max(7, int(round(rh * 0.52)))
        max_sw = max(int(round(40 + max(32.0, len(s["label"]) * 16.0))) + 2 - 38 for s in row_specs)
        dst_rx0 = pad_x + max_sw + bridge_w

        anch_lines = []
        for idx, spec in enumerate(row_specs):
            bcy = pad_y + idx * band_h + band_h / 2.0
            wy = round(bcy - 8.0, 1)
            wlist = [(spec["label"], 12.0, wy, 48.0, 16.0)]
            if spec["qty"] != "":
                wlist.append((spec["qty"], float(dst_rx0 + 2), wy, 42.0, 16.0))
            if spec.get("float_tail"):
                # 模拟距离超过 1.35 * rh 的右侧悬停残影词，验证连续词链截断
                wlist.append((spec["float_tail"], float(dst_rx0 + 92), wy, 46.0, 16.0))
            anch_lines.append(self._ocr_line(spec["label"] + " " + spec["qty"], 12.0, wy, 180.0, 16.0, words=wlist))

        def handler(req: dict) -> dict:
            rtype = req.get("type")
            rid = str(req.get("id") or "r0")
            if rtype == "diagnose":
                return {
                    "id": rid, "ok": True, "version": "0.13.0-mock",
                    "packaged": False, "apiStatus": "ready",
                    "zhHansReady": True, "languages": ["zh-Hans-CN"], "message": "",
                }
            if rtype == "to_png":
                out_p = Path(req["outPath"])
                self._make_test_png(out_p)
                return {"id": rid, "ok": True, "width": 680, "height": 580, "outPath": str(out_p)}
            if rtype == "probe":
                probes = []
                for idx, bx in enumerate(req.get("boxes") or []):
                    st_kind = row_specs[idx]["status"] if idx < len(row_specs) else "unknown"
                    probes.append({
                        "id": bx.get("id", f"r{idx}"),
                        "box": [0, 0, 20, 20],
                        "whiteNeutralCount": 24 if st_kind == "diamond" else 0,
                        "greenCheckCount": 36 if st_kind == "check" else 0,
                        "redWarmCount": 40 if st_kind == "question" else 0,
                        "darkTooltipCount": 0,
                        "maxRedOverBlue": 120 if st_kind == "question" else 0,
                        "maxGreenOverRed": 95 if st_kind == "check" else 0,
                    })
                return {"id": rid, "ok": True, "width": 680, "height": 580, "probes": probes}
            if rtype == "recognize":
                if rid == "full":
                    return {"id": rid, "ok": True, "width": 680, "height": 580, "scale": 2.0, "lines": full_lines}
                if rid == "anch":
                    return {"id": rid, "ok": True, "width": 260, "height": 340, "scale": 2.3, "lines": anch_lines}
                if rid.startswith("tip"):
                    return {
                        "id": rid, "ok": True, "width": 200, "height": 48, "scale": 3.0,
                        "lines": [self._ocr_line("背包 2,987", 10, 12, 150, 18,
                                                 words=[("背包", 10, 14, 36, 16), ("2,987", 110, 12, 54, 16)])],
                    }
            return {"id": rid, "ok": False, "error": {"code": "bad_request", "message": f"unexpected {rtype}"}}

        return handler

    def test_ocr_parser_nq_plus_status_saddlebag_and_hover_tooltip(self):
        # 在小库洛（y=320）右侧放一块纯黑悬停提示框（对应下一行风丸的 999+），首遍故意误读为 '乙 987' 触发 3x 局部重读
        hover_ln = self._ocr_line("乙 987", 345, 320, 56, 16)
        img_path = self._make_test_png(TEST_DIR / "mock_holding.png", dark_rect=(340, 316, 66, 24))
        ocr_assist.HELPER_POOL.set_mock_handler(self._mock_holding_rpc(hover_line=hover_ln))

        res = app.ocr_recognize_file(img_path, self.char_id)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["ocr_name"], "青铜锭")
        self.assertTrue(res["item"]["matched"])
        self.assertEqual(res["item"]["item_name"], "青铜锭")
        self.assertEqual(res["total_check"], "lower_bound_ok")
        self.assertTrue(res["fixed_rows_complete"])

        rows = {r["label"]: r for r in res["rows"]}
        # 背包：白 ♦ fresh + 非零 285 → 默认勾选
        self.assertEqual(rows["背包"]["location"], "背包")
        self.assertEqual(rows["背包"]["status_detail"], "fresh_diamond")
        self.assertEqual(rows["背包"]["nq"], 285)
        self.assertTrue(rows["背包"]["default_checked"])

        # 兵装库 / 装备中 / 收藏柜 / 投影台：不支持仓位，跳过且默认不勾选
        for skip_lbl in ("兵装库", "装备中", "收藏柜", "投影台"):
            self.assertFalse(rows[skip_lbl]["supported"], skip_lbl)
            self.assertEqual(rows[skip_lbl]["skip_reason"], "unsupported_location")
            self.assertFalse(rows[skip_lbl]["default_checked"])

        # 陆行鸟鞍囊：绿 ✔ fresh + 666 无区块不误报矛盾 → 映射鞍囊并默认勾选
        self.assertEqual(rows["陆行鸟鞍囊"]["location"], "鞍囊")
        self.assertEqual(rows["陆行鸟鞍囊"]["status_detail"], "fresh_check")
        self.assertEqual(rows["陆行鸟鞍囊"]["nq"], 666)
        self.assertNotIn("区块与数量矛盾", rows["陆行鸟鞍囊"]["flags"])
        self.assertTrue(rows["陆行鸟鞍囊"]["default_checked"])

        # 小库洛：红 ? stale + 数量 0 + 右侧漂浮词被截断不污染 → nq=0，默认不勾选
        self.assertEqual(rows["小库洛"]["status"], "stale")
        self.assertEqual(rows["小库洛"]["nq"], 0)
        self.assertFalse(rows["小库洛"]["default_checked"])

        # 风丸：999+ 留空（nq=None），关联到悬停提示框候选 2987，但不自动勾选入账
        self.assertTrue(rows["风丸"]["plus"])
        self.assertIsNone(rows["风丸"]["nq"])
        self.assertEqual(rows["风丸"]["tooltip_nq"], 2987)
        self.assertFalse(rows["风丸"]["default_checked"])

    def test_ocr_parser_hq_icon_strip_and_total_check(self):
        q1 = ocr_assist.parse_qty("２１１ / 60")
        self.assertTrue(q1["ok"])
        self.assertTrue(q1["hq_icon_stripped"])
        self.assertEqual((q1["nq"], q1["hq"], q1["plus"]), (211, 0, False))

        q2 = ocr_assist.parse_qty("46 / G5")
        self.assertEqual((q2["nq"], q2["hq"]), (46, 5))

        # 非 999 的加号（如竖边干扰产生的 '99+'）必须拒绝，不能误当合法 999+
        q_bad = ocr_assist.parse_qty("99+")
        self.assertFalse(q_bad["ok"])

        # 模拟可 HQ 物品整图识别核对
        specs = [
            {"label": "背包", "qty": "211 / 60", "status": "diamond", "block": True},
            {"label": "兵装库", "qty": "0 / 60", "status": "diamond", "block": False},
            {"label": "装备中", "qty": "0 / 60", "status": "diamond", "block": False},
            {"label": "陆行鸟鞍囊", "qty": "0 / 60", "status": "question", "block": False},
            {"label": "收藏柜", "qty": "0", "status": "question", "block": False},
            {"label": "投影台", "qty": "0 / 60", "status": "question", "block": False},
            {"label": "小库洛", "qty": "46 / 60", "status": "question", "block": True},
        ]
        img_path = self._make_test_png(TEST_DIR / "mock_hq.png")
        ocr_assist.HELPER_POOL.set_mock_handler(
            self._mock_holding_rpc(item_name="青铜锭", total_raw="257 / 60", row_specs=specs)
        )
        res = app.ocr_recognize_file(img_path, self.char_id)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["has_hq_col"])
        self.assertEqual((res["total"]["nq"], res["total"]["hq"]), (257, 0))
        self.assertEqual(res["total_check"], "ok")
        bag = res["rows"][0]
        self.assertEqual((bag["nq"], bag["hq"]), (211, 0))
        self.assertTrue(bag["default_checked_nq"])
        self.assertFalse(bag["default_checked_hq"])
        # 小库洛虽有 46，但属于红 ? 旧情报，默认不自动勾选
        self.assertEqual(res["rows"][6]["nq"], 46)
        self.assertFalse(res["rows"][6]["default_checked"])

    def test_ocr_recognize_non_holding_image_jpeg_bmp_and_cleanup(self):
        # 1. 非图片格式字节 → invalid: true
        bad_file = TEST_DIR / "not_an_image.bin"
        bad_file.write_bytes(b"hello world not an image")
        res = app.ocr_recognize_file(bad_file, self.char_id)
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("invalid"))

        # 2. 合法 PNG 但并非「查看持有情况」窗口 → 友好返回 ok:false，不崩溃
        plain_png = self._make_test_png(TEST_DIR / "plain.png", 200, 120)
        ocr_assist.HELPER_POOL.set_mock_handler(
            lambda req: {"id": req.get("id", "r0"), "ok": True, "width": 200, "height": 120,
                         "scale": 2.0, "lines": [self._ocr_line("聊天窗口普通截图", 10, 10, 120, 16)]}
        )
        res = app.ocr_recognize_file(plain_png, self.char_id)
        self.assertFalse(res["ok"])
        self.assertIn("查看持有情况", res["error"])

        # 3. JPEG 头输入自动经 helper `to_png` 转临时 PNG 并清理临时文件
        jpg_file = TEST_DIR / "fake.jpg"
        jpg_file.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 64)
        converted_paths: list[Path] = []
        base_mock = self._mock_holding_rpc()

        def track_conv(req: dict) -> dict:
            if req.get("type") == "to_png":
                converted_paths.append(Path(req["outPath"]))
            return base_mock(req)

        ocr_assist.HELPER_POOL.set_mock_handler(track_conv)
        res = app.ocr_recognize_file(jpg_file, self.char_id)
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(converted_paths), 1)
        self.assertFalse(converted_paths[0].exists(), "临时转码 PNG 必须在 finally 中删除")

    def test_ocr_status_degradation_and_subprocess_lifecycle(self):
        # 1. 组件缺失降级
        saved_env = os.environ.get("FF14_OCR_HELPER")
        try:
            os.environ["FF14_OCR_HELPER"] = str(TEST_DIR / "nonexistent-helper.exe")
            st = app.ocr_status()
            self.assertTrue(st["ok"])
            self.assertFalse(st["available"])
            self.assertFalse(st["helper_found"])
            self.assertIn("ff14-ocr-helper.exe", st["message"])

            png = self._make_test_png(TEST_DIR / "missing_helper.png", 120, 120)
            rec = app.ocr_recognize_file(png, self.char_id)
            self.assertFalse(rec["ok"])
            self.assertEqual(rec.get("code"), "missing_helper")

            # 2. 跨平台 Python 假 helper 子进程测试：验证常驻池拉起、超时强杀恢复与空闲自动回收
            fake_helper = TEST_DIR / "fake_ocr_helper.py"
            fake_helper.write_text(
                "import json, sys, time\n"
                "if '--diagnose' in sys.argv:\n"
                "    print(json.dumps({'id':'diag','ok':False,'version':'0.13.0-py','packaged':False,"
                "'apiStatus':'language_unavailable','zhHansReady':False,'languages':['en-US'],'message':''}), flush=True)\n"
                "    raise SystemExit(0)\n"
                "for line in sys.stdin:\n"
                "    req = json.loads(line)\n"
                "    if req.get('type') == 'quit':\n"
                "        print(json.dumps({'id':req.get('id','q'),'type':'bye','ok':True}), flush=True)\n"
                "        break\n"
                "    if req.get('type') == 'hang':\n"
                "        time.sleep(5)\n"
                "        continue\n"
                "    print(json.dumps({'id':req.get('id','r'),'ok':True,'width':10,'height':10,'scale':2.0,'lines':[]}), flush=True)\n",
                encoding="utf-8",
            )
            os.environ["FF14_OCR_HELPER"] = str(fake_helper)
            st_no_zh = app.ocr_status()
            self.assertTrue(st_no_zh["ok"])
            self.assertTrue(st_no_zh["helper_found"])
            self.assertFalse(st_no_zh["zh_hans_ready"])
            self.assertFalse(st_no_zh["available"])
            self.assertIn("简体中文", st_no_zh["message"])

            mgr = ocr_assist.OcrHelperManager(rpc_timeout=0.35, idle_timeout=0.25)
            try:
                r1 = mgr.rpc({"type": "recognize", "path": "x"}, res_dir=app.RES_DIR, app_dir=app.APP_DIR)
                self.assertTrue(r1["ok"])
                with self.assertRaises(ocr_assist.OcrHelperError) as ctx:
                    mgr.rpc({"type": "hang"}, res_dir=app.RES_DIR, app_dir=app.APP_DIR)
                self.assertEqual(ctx.exception.code, "timeout")
                # 超时强杀后下一次请求自动拉起新进程恢复正常
                r2 = mgr.rpc({"type": "recognize", "path": "x"}, res_dir=app.RES_DIR, app_dir=app.APP_DIR)
                self.assertTrue(r2["ok"])
                # 等待空闲定时器自动回收子进程
                import time as _t
                _t.sleep(0.45)
                self.assertIsNone(mgr._proc)
            finally:
                mgr.close()
        finally:
            if saved_env is None:
                os.environ.pop("FF14_OCR_HELPER", None)
            else:
                os.environ["FF14_OCR_HELPER"] = saved_env

    def test_ocr_retainer_mapping_auto_saved_reordered_and_unmapped(self):
        img_path = self._make_test_png(TEST_DIR / "retainer_map.png")

        # 1. 首次使用且 6 个固定行齐全 → 按顺序预填 雇员1、雇员2 (auto_order)
        ocr_assist.HELPER_POOL.set_mock_handler(self._mock_holding_rpc())
        res1 = app.ocr_recognize_file(img_path, self.char_id)
        self.assertTrue(res1["ok"], res1)
        ret_rows1 = [r for r in res1["rows"] if r["row_kind"] == "retainer"]
        self.assertEqual(
            [(r["label"], r["location"], r["mapping_source"], r["needs_mapping"]) for r in ret_rows1],
            [("小库洛", "雇员1", "auto_order", False), ("风丸", "雇员2", "auto_order", False)],
        )

        # 2. 半截截图（缺少前 6 固定行）且无绑定记录 → 绝不盲目顺延，置空要求人工选择
        cropped_specs = [
            {"label": "投影台", "qty": "0", "status": "question", "block": False},
            {"label": "小库洛", "qty": "15", "status": "check", "block": True},
        ]
        ocr_assist.HELPER_POOL.set_mock_handler(self._mock_holding_rpc(row_specs=cropped_specs))
        res_crop = app.ocr_recognize_file(img_path, self.char_id)
        self.assertTrue(res_crop["ok"])
        self.assertFalse(res_crop["fixed_rows_complete"])
        r_kuro = res_crop["rows"][1]
        self.assertEqual((r_kuro["location"], r_kuro["mapping_source"], r_kuro["needs_mapping"]),
                         ("", "unmapped", True))
        self.assertFalse(r_kuro["default_checked"])

        # 3. 保存雇员绑定后：乱序/子集按真名精确匹配，新出现的雇员名标 unmapped
        save_res = app.ocr_save_retainers(
            self.char_id,
            [
                {"game_name": "小库洛", "location": "雇员1"},
                {"game_name": "风丸", "location": "雇员2"},
                {"game_name": "赛希", "location": "雇员6"},
            ],
        )
        self.assertTrue(save_res["ok"], save_res)

        mixed_specs = [
            {"label": "背包", "qty": "0", "status": "diamond", "block": False},
            {"label": "兵装库", "qty": "0", "status": "diamond", "block": False},
            {"label": "装备中", "qty": "0", "status": "diamond", "block": False},
            {"label": "陆行鸟鞍囊", "qty": "0", "status": "diamond", "block": False},
            {"label": "收藏柜", "qty": "0", "status": "question", "block": False},
            {"label": "投影台", "qty": "0", "status": "question", "block": False},
            {"label": "赛希", "qty": "88", "status": "check", "block": True},
            {"label": "新雇员甲", "qty": "50", "status": "check", "block": True},
            {"label": "小库洛", "qty": "12", "status": "check", "block": True},
        ]
        ocr_assist.HELPER_POOL.set_mock_handler(
            self._mock_holding_rpc(total_raw="150", row_specs=mixed_specs)
        )
        res_saved = app.ocr_recognize_file(img_path, self.char_id)
        self.assertTrue(res_saved["ok"], res_saved)
        by_lbl = {r["label"]: r for r in res_saved["rows"]}
        self.assertEqual((by_lbl["赛希"]["location"], by_lbl["赛希"]["mapping_source"]), ("雇员6", "saved"))
        self.assertTrue(by_lbl["赛希"]["default_checked"])
        self.assertEqual((by_lbl["小库洛"]["location"], by_lbl["小库洛"]["mapping_source"]), ("雇员1", "saved"))
        self.assertEqual(
            (by_lbl["新雇员甲"]["location"], by_lbl["新雇员甲"]["mapping_source"], by_lbl["新雇员甲"]["needs_mapping"]),
            ("", "unmapped", True),
        )
        self.assertFalse(by_lbl["新雇员甲"]["default_checked"])

    def test_ocr_retainer_save_conflict_rebind_clear_demo_and_old_db_restore(self):
        # 同一请求将两个不同名字绑到同一雇员槽位 → 拒绝
        bad = app.ocr_save_retainers(
            self.char_id,
            [
                {"game_name": "小库洛", "location": "雇员1"},
                {"game_name": "风丸", "location": "雇员1"},
            ],
        )
        self.assertFalse(bad["ok"])
        self.assertTrue(bad.get("invalid"))

        # 非法位置或把系统固定仓位当雇员名 → 拒绝
        for bad_item in (
            [{"game_name": "小库洛", "location": "背包"}],
            [{"game_name": "小库洛", "location": "雇员11"}],
            [{"game_name": "陆行鸟鞍囊", "location": "雇员1"}],
        ):
            r = app.ocr_save_retainers(self.char_id, bad_item)
            self.assertFalse(r["ok"], bad_item)
            self.assertTrue(r.get("invalid"))

        # 换绑与互换槽位优雅处理
        self.assertTrue(
            app.ocr_save_retainers(
                self.char_id,
                [{"game_name": "小库洛", "location": "雇员1"}, {"game_name": "风丸", "location": "雇员2"}],
            )["ok"]
        )
        rebind = app.ocr_save_retainers(
            self.char_id,
            [{"game_name": "新雇员", "location": "雇员1"}],
            replace=False,
        )
        self.assertTrue(rebind["ok"], rebind)
        self.assertEqual(rebind["unbound_previous"], ["小库洛"])
        got = app.ocr_get_retainers(self.char_id)
        self.assertEqual(
            [(r["game_name"], r["location"]) for r in got["retainers"]],
            [("风丸", "雇员2"), ("新雇员", "雇员1")],
        )

        # clear_demo 同步清理示例角色的 retainer_map
        self.assertTrue(app.add_character("示例账号OCR", "示例角色OCR", "豆豆柴")["ok"])
        demo_char = next(c for c in app.list_characters() if c["name"] == "示例角色OCR")
        self.assertTrue(
            app.ocr_save_retainers(demo_char["id"], [{"game_name": "示例雇员", "location": "雇员1"}])["ok"]
        )
        self.assertGreaterEqual(app.clear_demo(), 1)
        c = app.connect()
        try:
            left = c.execute(
                "SELECT COUNT(*) FROM retainer_map WHERE character_id = ?", (demo_char["id"],)
            ).fetchone()[0]
        finally:
            c.close()
        self.assertEqual(left, 0)

        # 旧版 .db（无 retainer_map / ocr_commit_log 表）恢复兼容性测试
        self.add(qty=77)
        snap = app.create_snapshot("manual", "pre-ocr-schema")
        old_db = TEST_DIR / "legacy-no-ocr-tables.db"
        shutil.copyfile(app.SNAP_DIR / snap["name"], old_db)
        c = sqlite3.connect(old_db)
        try:
            c.execute("DROP TABLE retainer_map")
            c.execute("DROP TABLE ocr_commit_log")
            c.commit()
        finally:
            c.close()
        info = app.inspect_db_file(old_db)
        self.assertTrue(info["ok"], info)
        installed = app._install_db(old_db, info)
        self.assertTrue(installed["ok"], installed)
        self.assertTrue(app.inspect_db_file(app.DB_PATH, strict=True)["ok"])

    def test_ocr_commit_set_add_zero_guard_and_reconcile(self):
        self.assertTrue(self.add(name="青铜锭", qty=100, loc="背包", hq=0)["ok"])
        self.assertTrue(self.add(name="青铜锭", qty=50, loc="鞍囊", hq=0)["ok"])
        self.assertTrue(self.add(name="青铜锭", qty=30, loc="雇员1", hq=0)["ok"])
        self.assertTrue(self.add(name="青铜锭", qty=20, loc="背包", hq=1)["ok"])

        # 1. set qty=0 未带 confirm_zero: true 必须整批拒绝回滚
        no_confirm = app.ocr_commit({
            "request_id": "req-no-confirm",
            "character_id": self.char_id,
            "item_name": "青铜锭",
            "items": [
                {"location": "背包", "hq": 0, "mode": "set", "qty": 250},
                {"location": "鞍囊", "hq": 0, "mode": "set", "qty": 0},
            ],
        })
        self.assertFalse(no_confirm["ok"])
        self.assertTrue(no_confirm.get("invalid"))
        self.assertEqual(app.stock_lookup(self.char_id, "背包", "青铜锭", 0)["qty"], 100)
        self.assertEqual(app.stock_lookup(self.char_id, "鞍囊", "青铜锭", 0)["qty"], 50)

        # 2. 各类非法输入边界拦截（未知位置、重复同格、'999+' 字符串、负数、超上限）
        invalid_batches = [
            [{"location": "兵装库", "hq": 0, "mode": "set", "qty": 10}],
            [{"location": "部队柜", "hq": 0, "mode": "set", "qty": 10}],
            [{"location": "背包", "hq": 0, "mode": "set", "qty": 10},
             {"location": "背包", "hq": 0, "mode": "add", "qty": 5}],
            [{"location": "背包", "hq": 0, "mode": "set", "qty": "999+"}],
            [{"location": "背包", "hq": 0, "mode": "set", "qty": -1}],
            [{"location": "背包", "hq": 0, "mode": "set", "qty": app.MAX_ITEM_QTY + 1}],
            [{"location": "背包", "hq": 0, "mode": "add", "qty": app.MAX_ITEM_QTY}],
        ]
        for idx, batch in enumerate(invalid_batches):
            bad_res = app.ocr_commit({
                "request_id": f"req-bad-{idx}",
                "character_id": self.char_id,
                "item_name": "青铜锭",
                "items": batch,
            })
            self.assertFalse(bad_res["ok"], batch)
            self.assertTrue(bad_res.get("invalid"), batch)

        # 3. 合法混合提交（含 set 覆盖、confirm_zero 清零、add 累加、add 0 跳过 + 雇员映射保存）
        ok_res = app.ocr_commit({
            "request_id": "req-valid-mix-1",
            "character_id": self.char_id,
            "item_name": "青铜锭",
            "retainer_mappings": [{"game_name": "小库洛", "location": "雇员1"}],
            "items": [
                {"location": "背包", "hq": 0, "mode": "set", "qty": 250},
                {"location": "鞍囊", "hq": 0, "mode": "set", "qty": 0, "confirm_zero": True},
                {"location": "背包", "hq": 1, "mode": "set", "qty": 0, "confirm_zero": True},
                {"location": "雇员1", "hq": 0, "mode": "add", "qty": 15},
                {"location": "雇员2", "hq": 0, "mode": "add", "qty": 0},
            ],
        })
        self.assertTrue(ok_res["ok"], ok_res)
        self.assertEqual(ok_res["applied"], 4)
        self.assertEqual(ok_res["cleared"], 2)
        self.assertEqual(ok_res["unchanged_count"], 1)
        self.assertEqual(ok_res["total"], 295)
        self.assertEqual(ok_res["retainers_saved"], 1)

        self.assertEqual(app.stock_lookup(self.char_id, "背包", "青铜锭", 0)["qty"], 250)
        self.assertFalse(app.stock_lookup(self.char_id, "鞍囊", "青铜锭", 0)["found"])
        self.assertFalse(app.stock_lookup(self.char_id, "背包", "青铜锭", 1)["found"])
        self.assertEqual(app.stock_lookup(self.char_id, "雇员1", "青铜锭", 0)["qty"], 45)

        # 关键校验：清零与混合记账后对账（reconcile）与审计汇总 100% 零差异！
        rec_check = app.reconcile()
        self.assertEqual(rec_check["issues"], [], rec_check)
        audit = app.audit_summary()
        self.assertEqual(audit["totals"]["net"], 295)

    def test_ocr_commit_idempotency_and_single_auto_snapshot_http(self):
        # 同步化 auto_snapshot 以便在 HTTP 测试里精确统计触发次数与备注，无竞态等待
        snaps_created: list[str] = []
        saved_auto = app.auto_snapshot
        app.auto_snapshot = lambda reason: snaps_created.append(reason) or app.create_snapshot("auto", reason)

        httpd, thread, port = self._serve_http(app.Handler)
        try:
            headers = self._headers(port)
            payload = {
                "request_id": "idem-http-001",
                "character_id": self.char_id,
                "item_name": "青铜锭",
                "items": [
                    {"location": "背包", "hq": 0, "mode": "add", "qty": 25},
                    {"location": "鞍囊", "hq": 0, "mode": "add", "qty": 30},
                    {"location": "雇员1", "hq": 0, "mode": "add", "qty": 45},
                ],
            }
            body = json.dumps(payload).encode("utf-8")

            status1, raw1 = self._http(port, "POST", "/api/ocr/commit", headers, body)
            self.assertEqual(status1, 200)
            res1 = json.loads(raw1.decode("utf-8"))
            self.assertTrue(res1["ok"], res1)
            self.assertFalse(res1["deduplicated"])
            self.assertEqual(res1["total"], 100)
            # 整批 3 行改动仅生成 1 份自动快照
            self.assertEqual(snaps_created, ["截图录入 青铜锭（3 处）"])

            # 网络抖动重复提交相同 request_id → 幂等返回，绝不翻倍累加、不重复打快照
            status2, raw2 = self._http(port, "POST", "/api/ocr/commit", headers, body)
            self.assertEqual(status2, 200)
            res2 = json.loads(raw2.decode("utf-8"))
            self.assertTrue(res2["ok"], res2)
            self.assertTrue(res2["deduplicated"])
            self.assertEqual(res2["total"], 100)
            self.assertEqual(app.stock_lookup(self.char_id, "背包", "青铜锭", 0)["qty"], 25)
            self.assertEqual(len(snaps_created), 1)
            self.assertEqual(app.reconcile()["issues"], [])
        finally:
            app.auto_snapshot = saved_auto
            self._stop_http(httpd, thread)

    def test_ocr_http_routes_blocked_on_remote_and_upload_guards(self):
        saved_lan = app.LAN_ENABLED
        app.LAN_ENABLED = True
        httpd_rem, thread_rem, port_rem = self._serve_http(self._remote_handler())
        try:
            json_hdr = self._headers(port_rem)
            png_hdr = dict(json_hdr, **{"Content-Type": "image/png"})
            for path in ("/api/ocr/status", f"/api/ocr/retainers?character_id={self.char_id}"):
                st, _ = self._http(port_rem, "GET", path, json_hdr)
                self.assertEqual(st, 403, path)
            for path, hdr, body in (
                ("/api/ocr/retainers", json_hdr, b"{}"),
                (f"/api/ocr/recognize?character_id={self.char_id}", png_hdr, b"\x89PNG\r\n\x1a\n"),
                ("/api/ocr/commit", json_hdr, b"{}"),
            ):
                st, _ = self._http(port_rem, "POST", path, hdr, body)
                self.assertEqual(st, 403, path)
        finally:
            app.LAN_ENABLED = saved_lan
            self._stop_http(httpd_rem, thread_rem)

        # 本机上传 Content-Type 与正常识别端到端检查
        ocr_assist.HELPER_POOL.set_mock_handler(self._mock_holding_rpc())
        img_bytes = self._make_test_png(TEST_DIR / "http_upload.png").read_bytes()
        httpd_loc, thread_loc, port_loc = self._serve_http(app.Handler)
        try:
            bad_ct = dict(self._headers(port_loc), **{"Content-Type": "text/plain"})
            st_415, _ = self._http(
                port_loc, "POST", f"/api/ocr/recognize?character_id={self.char_id}", bad_ct, img_bytes
            )
            self.assertEqual(st_415, 415)

            good_ct = dict(self._headers(port_loc), **{"Content-Type": "image/png"})
            st_200, data = self._http(
                port_loc, "POST", f"/api/ocr/recognize?character_id={self.char_id}", good_ct, img_bytes
            )
            self.assertEqual(st_200, 200)
            parsed = json.loads(data.decode("utf-8"))
            self.assertTrue(parsed["ok"], parsed)
            self.assertEqual(parsed["item"]["item_name"], "青铜锭")
        finally:
            self._stop_http(httpd_loc, thread_loc)


    def test_ocr_hardening_char_id_replace_corrupt_png_and_mapping_snapshot(self):
        snaps: list[str] = []
        saved_auto = app.auto_snapshot
        app.auto_snapshot = lambda note="": (snaps.append(note), {"ok": True})[1]
        try:
            httpd, thread, port = self._serve_http(app.Handler)
            try:
                headers = self._headers(port)

                # 超大位数 / 非法 character_id 一律 400，不允许 500 或 int() 溢出
                for bad in ("9" * 30, "abc", "-5", "0"):
                    st, raw = self._http(
                        port, "GET", f"/api/ocr/retainers?character_id={bad}", headers
                    )
                    self.assertEqual(st, 400, bad)
                    self.assertTrue(json.loads(raw.decode("utf-8"))["invalid"], bad)

                # replace 必须是布尔：字符串 "false" 不能被当成全量替换
                bad_body = json.dumps({
                    "character_id": self.char_id,
                    "mappings": [{"game_name": "测试雇员A", "location": "雇员1"}],
                    "replace": "false",
                }).encode("utf-8")
                st, raw = self._http(port, "POST", "/api/ocr/retainers", headers, bad_body)
                self.assertEqual(st, 400)
                self.assertIn("replace", json.loads(raw.decode("utf-8"))["error"])
                self.assertEqual(snaps, [])

                # 正常保存雇员绑定会打 1 份快照
                ok_body = json.dumps({
                    "character_id": self.char_id,
                    "mappings": [{"game_name": "测试雇员A", "location": "雇员1"}],
                }).encode("utf-8")
                st, raw = self._http(port, "POST", "/api/ocr/retainers", headers, ok_body)
                self.assertEqual(st, 200)
                self.assertTrue(json.loads(raw.decode("utf-8"))["ok"])
                self.assertEqual(snaps, ["截图录入 雇员绑定（1 条）"])

                # 坏 PNG 走 400 invalid，不把 zlib/struct 异常泄漏成 500
                png_hdr = dict(headers, **{"Content-Type": "image/png"})
                st, raw = self._http(
                    port, "POST",
                    f"/api/ocr/recognize?character_id={self.char_id}", png_hdr,
                    b"\x89PNG\r\n\x1a\n" + b"\x00" * 64,
                )
                self.assertEqual(st, 400)
                self.assertTrue(json.loads(raw.decode("utf-8"))["invalid"])

                # 只改雇员绑定、库存无改动：unchanged=false 且照常打快照
                snaps.clear()
                commit_body = json.dumps({
                    "request_id": "mapping-only-1",
                    "character_id": self.char_id,
                    "item_name": "青铜锭",
                    "items": [{"location": "背包", "qty": 0, "confirm_zero": True}],
                    "retainer_mappings": [{"game_name": "测试雇员B", "location": "雇员2"}],
                }).encode("utf-8")
                st, raw = self._http(port, "POST", "/api/ocr/commit", headers, commit_body)
                self.assertEqual(st, 200)
                res = json.loads(raw.decode("utf-8"))
                self.assertTrue(res["ok"], res)
                self.assertFalse(res["unchanged"], res)
                self.assertEqual(res["applied"], 0)
                self.assertEqual(res["retainers_saved"], 1)
                self.assertEqual(len(snaps), 1)
                self.assertIn("雇员绑定", snaps[0])
            finally:
                self._stop_http(httpd, thread)
        finally:
            app.auto_snapshot = saved_auto


if __name__ == "__main__":
    unittest.main()
