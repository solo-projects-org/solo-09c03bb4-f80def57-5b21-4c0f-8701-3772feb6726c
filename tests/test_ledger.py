from __future__ import annotations

import io
import os
import tempfile
import unittest
from pathlib import Path

import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from meal_subsidy import create_app  # noqa: E402
from meal_subsidy.ledger import (  # noqa: E402
    NO_RECORD,
    NOT_RECEIVED,
    PENDING,
    RECEIVED,
    LedgerEntry,
    adjudicate_household,
    merge_entries,
    parse_ledger_csv,
)
from meal_subsidy.services import (  # noqa: E402
    BatchRejected,
    import_ledger,
    ledger_state,
    reconcile_street,
    submit_callbacks,
)


HEADER = "流水号,样本户号,发放或全额冲销,原发放号\n"


class AdjudicationPureTests(unittest.TestCase):
    def test_four_book_statuses(self):
        entries = [
            LedgerEntry("F1", "H1", "issue"),
            LedgerEntry("F2", "H2", "issue"),
            LedgerEntry("C2", "H2", "reversal", "F2"),
            LedgerEntry("C3", "H3", "reversal", "F404"),
        ]
        self.assertEqual(adjudicate_household("H1", entries)["status"], RECEIVED)
        self.assertEqual(adjudicate_household("H1", entries)["status"], "账面已领")
        self.assertEqual(adjudicate_household("H2", entries)["status"], NOT_RECEIVED)
        self.assertEqual(adjudicate_household("H2", entries)["status"], "账面未领")
        h3 = adjudicate_household("H3", entries)
        self.assertEqual(h3["status"], PENDING)
        self.assertEqual(h3["missing_originals"], ["F404"])
        h4 = adjudicate_household("H4", entries)
        self.assertEqual(h4["status"], NO_RECORD)
        self.assertEqual(h4["status_label"], "无记录")

    def test_unreversed_issue_wins_over_orphan_reversal(self):
        entries = [
            LedgerEntry("F1", "H9", "issue"),
            LedgerEntry("C9", "H9", "reversal", "MISSING"),
        ]
        verdict = adjudicate_household("H9", entries)
        self.assertEqual(verdict["status"], RECEIVED)
        self.assertEqual(verdict["received"], 1)

    def test_parse_canonical_and_english_headers(self):
        text = (
            "serial,household_id,kind,original_serial\n"
            "S1,H1,issue,\nS2,H1,reversal,S1\n"
        )
        entries, errors = parse_ledger_csv(text)
        self.assertEqual(errors, [])
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[1].original_serial, "S1")

    def test_merge_detects_all_four_rules(self):
        # 同号异文
        merge = merge_entries(
            [LedgerEntry("S1", "H1", "issue")],
            [LedgerEntry("S1", "H2", "issue")],
        )
        self.assertTrue(any("同号异文" in e for e in merge.errors))

        # 跨户配对
        merge = merge_entries(
            [
                LedgerEntry("F1", "H1", "issue"),
                LedgerEntry("C1", "H2", "reversal", "F1"),
            ],
            [],
        )
        self.assertTrue(any("跨户配对" in e for e in merge.errors))

        # 冲销非发放流水
        merge = merge_entries(
            [
                LedgerEntry("X1", "H1", "reversal", "X2"),
                LedgerEntry("X2", "H1", "reversal", "X3"),
            ],
            [],
        )
        self.assertTrue(any("冲销非发放流水" in e for e in merge.errors))

        # 两张冲销单指向同一笔发放
        merge = merge_entries(
            [
                LedgerEntry("F1", "H1", "issue"),
                LedgerEntry("R1", "H1", "reversal", "F1"),
                LedgerEntry("R2", "H1", "reversal", "F1"),
            ],
            [],
        )
        self.assertTrue(any("两张冲销单指向同一笔发放" in e for e in merge.errors))

        # 原单未到时，两张冲销单指向同一缺号同样要拦
        merge = merge_entries(
            [],
            [
                LedgerEntry("Q1", "H1", "reversal", "D9"),
                LedgerEntry("Q2", "H1", "reversal", "D9"),
            ],
        )
        self.assertTrue(any("两张冲销单指向同一笔发放" in e for e in merge.errors))


class LedgerServiceTests(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(prefix="ledger-test-", suffix=".db")
        os.close(fd)
        os.unlink(self.db_path)
        self.app = create_app({"DATABASE_PATH": self.db_path, "TESTING": True})
        self.client = self.app.test_client()
        self.client.post("/api/sample/load")

    def tearDown(self):
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(self.db_path + suffix)
            except FileNotFoundError:
                pass

    def _count(self):
        return ledger_state(self.db_path)["total_entries"]

    def test_reversal_first_then_original(self):
        first = import_ledger(
            self.db_path, HEADER + "C1,H003,全额冲销,F1\n"
        )
        self.assertEqual(first["inserted"], 1)
        verdict = ledger_state(self.db_path)["by_household"]["H003"]
        self.assertEqual(verdict["status"], PENDING)
        self.assertEqual(verdict["missing_originals"], ["F1"])

        second = import_ledger(self.db_path, HEADER + "F1,H003,发放,\n")
        self.assertEqual(second["inserted"], 1)
        verdict = ledger_state(self.db_path)["by_household"]["H003"]
        self.assertEqual(verdict["status"], NOT_RECEIVED)
        self.assertEqual(verdict["missing_originals"], [])

    def test_exact_same_serial_content_is_idempotent(self):
        text = HEADER + "F1,H1,发放,\nF1,H1,发放,\n"
        result = import_ledger(self.db_path, text)
        self.assertEqual(result["inserted"], 1)
        self.assertEqual(result["duplicates"], 1)
        again = import_ledger(self.db_path, text)
        self.assertEqual(again["inserted"], 0)
        self.assertGreaterEqual(again["duplicates"], 1)
        self.assertTrue(again["idempotent_repeat"])
        self.assertEqual(self._count(), 1)

    def test_same_serial_different_content_rejects_whole_upload(self):
        import_ledger(self.db_path, HEADER + "F1,H1,发放,\n")
        before = self._count()
        with self.assertRaises(BatchRejected) as ctx:
            import_ledger(self.db_path, HEADER + "F1,H2,发放,\nF2,H3,发放,\n")
        self.assertTrue(any("同号异文" in e for e in ctx.exception.errors))
        self.assertEqual(self._count(), before)  # 同批合法新行也不部分入库

    def test_cross_household_pair_rejected(self):
        import_ledger(self.db_path, HEADER + "F1,H1,发放,\n")
        with self.assertRaises(BatchRejected):
            import_ledger(self.db_path, HEADER + "C1,H2,全额冲销,F1\n")
        self.assertEqual(self._count(), 1)

    def test_late_original_with_wrong_household_rejected(self):
        import_ledger(self.db_path, HEADER + "C1,H1,全额冲销,F1\n")
        self.assertEqual(
            ledger_state(self.db_path)["by_household"]["H1"]["status"], PENDING
        )
        with self.assertRaises(BatchRejected) as ctx:
            import_ledger(self.db_path, HEADER + "F1,H9,发放,\n")
        self.assertTrue(any("跨户配对" in e for e in ctx.exception.errors))
        verdict = ledger_state(self.db_path)["by_household"]["H1"]
        self.assertEqual(verdict["status"], PENDING)  # 旧账不变，仍待核

    def test_late_original_that_is_reversal_rejected(self):
        import_ledger(self.db_path, HEADER + "R1,H1,全额冲销,X1\n")
        with self.assertRaises(BatchRejected) as ctx:
            import_ledger(self.db_path, HEADER + "X1,H1,全额冲销,X2\n")
        self.assertTrue(any("冲销非发放流水" in e for e in ctx.exception.errors))

    def test_two_reversals_same_issue_rejected_across_uploads(self):
        import_ledger(self.db_path, HEADER + "F1,H1,发放,\n")
        import_ledger(self.db_path, HEADER + "R1,H1,全额冲销,F1\n")
        before = self._count()
        with self.assertRaises(BatchRejected) as ctx:
            import_ledger(self.db_path, HEADER + "R2,H1,全额冲销,F1\n")
        self.assertTrue(any("两张冲销单指向同一笔发放" in e for e in ctx.exception.errors))
        self.assertEqual(self._count(), before)

    def test_missing_original_number_is_listed(self):
        import_ledger(
            self.db_path,
            HEADER + "C1,H1,全额冲销,F1\nC2,H1,全额冲销,F2\n",
        )
        verdict = ledger_state(self.db_path)["by_household"]["H1"]
        self.assertEqual(verdict["status"], PENDING)
        self.assertEqual(verdict["missing_originals"], ["F1", "F2"])

    def test_callback_does_not_change_ledger(self):
        import_ledger(self.db_path, HEADER + "F1,H003,发放,\n")
        batch_before = ledger_state(self.db_path)["batch_id"]
        submit_callbacks(
            self.db_path,
            {"answers": [{"household_id": "H003", "received": "否"}]},
        )
        state = ledger_state(self.db_path)
        self.assertEqual(state["batch_id"], batch_before)
        self.assertEqual(state["total_entries"], 1)
        self.assertEqual(state["by_household"]["H003"]["status"], RECEIVED)

    def test_survey_reimport_clears_ledger_and_stale_batch_rejected(self):
        result = self.client.post("/api/sample/load").get_json()
        batch_id = result["batch_id"]
        self.assertGreaterEqual(batch_id, 1)
        import_ledger(self.db_path, HEADER + "F1,H1,发放,\n")
        self.assertEqual(self._count(), 1)

        reimport = self.client.post(
            "/api/import",
            json={
                "csv": "户号,街道,是否有资格,是否领取\nN1,测试街,是,否\n",
                "district_total": 1,
            },
        )
        self.assertEqual(reimport.status_code, 200)
        state = ledger_state(self.db_path)
        self.assertEqual(state["total_entries"], 0)
        self.assertNotEqual(state["batch_id"], batch_id)

        stale = self.client.post(
            "/api/ledger/import",
            json={"csv": HEADER + "F1,H1,发放,\n", "batch_id": batch_id},
        )
        self.assertEqual(stale.status_code, 400)
        self.assertIn("旧批", stale.get_json()["message"])
        self.assertEqual(ledger_state(self.db_path)["total_entries"], 0)

    def test_reconcile_marks_only_decisive_mismatches_in_street(self):
        # H002 答“否”，却有未冲销发放 -> 不符
        # H004 答“否”，发放已冲销 -> 一致
        # H005 待核 -> 不标
        # H006 无流水 -> 无记录，不标
        import_ledger(
            self.db_path,
            HEADER
            + "F2,H002,发放,\n"
            + "F4,H004,发放,\nC4,H004,全额冲销,F4\n"
            + "C5,H005,全额冲销,MISS\n",
        )
        result = reconcile_street(self.db_path, "人民路街道")
        ids = [m["household_id"] for m in result["mismatches"]]
        self.assertEqual(ids, ["H002"])
        self.assertEqual(result["mismatches"][0]["answer_received"], 0)

        # 答案没有被修改
        rows = {h["household_id"]: h for h in self.client.get("/api/households").get_json()["households"]}
        self.assertEqual(rows["H002"]["received"], 0)

        # 街道快照不扫其他街道：建设路户不在结果中
        self.assertTrue(all(h["household_id"].startswith("H0") for h in result["households"]))
        self.assertFalse(any(h["household_id"] == "H101" for h in result["households"]))

        other = reconcile_street(self.db_path, "建设路街道")
        self.assertEqual(other["mismatches"], [])

    def test_reverse_direction_mismatch_answer_yes_book_not_received(self):
        # H002 明确答“否”，改用一户答“是”的 H001：发放已被全额冲销 -> 不符。
        import_ledger(
            self.db_path,
            HEADER + "F1,H001,发放,\nC1,H001,全额冲销,F1\n",
        )
        result = reconcile_street(self.db_path, "人民路街道")
        ids = [m["household_id"] for m in result["mismatches"]]
        self.assertIn("H001", ids)
        h001 = next(m for m in result["mismatches"] if m["household_id"] == "H001")
        self.assertEqual(h001["answer_received"], 1)
        self.assertEqual(h001["book_received"], 0)


class LedgerHttpTests(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(prefix="ledger-http-", suffix=".db")
        os.close(fd)
        os.unlink(self.db_path)
        self.app = create_app({"DATABASE_PATH": self.db_path, "TESTING": True})
        self.client = self.app.test_client()

    def tearDown(self):
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(self.db_path + suffix)
            except FileNotFoundError:
                pass

    def test_ledger_page_empty_and_upload_html(self):
        page = self.client.get("/ledger")
        self.assertEqual(page.status_code, 200)
        self.assertIn("台账", page.text)

        response = self.client.post(
            "/ledger/import",
            data={"csv_text": HEADER + "F1,H002,发放,\n"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("ledger-success", response.text)
        self.assertIn("H002", response.text)

    def test_multipart_upload_and_api_state(self):
        csv_bytes = ("serial,household_id,kind,original_serial\nF1,H1,issue,\n").encode()
        response = self.client.post(
            "/api/ledger/import",
            data={"file": (io.BytesIO(csv_bytes), "ledger.csv")},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["ok"])
        state = self.client.get("/api/ledger/status")
        self.assertEqual(state.status_code, 200)
        self.assertEqual(state.get_json()["total_entries"], 1)

    def test_rejected_upload_returns_400_and_keeps_old_book(self):
        self.client.post(
            "/api/ledger/import", json={"csv": HEADER + "F1,H1,发放,\n"}
        )
        bad = self.client.post(
            "/api/ledger/import",
            json={"csv": HEADER + "F1,H2,发放,\n"},
        )
        self.assertEqual(bad.status_code, 400)
        self.assertFalse(bad.get_json()["ok"])
        state = self.client.get("/api/ledger").get_json()
        self.assertEqual(state["total_entries"], 1)
        self.assertEqual(state["entries"][0]["household_id"], "H1")

    def test_sample_ledger_and_page_reconcile(self):
        self.client.post("/api/sample/load")
        loaded = self.client.post("/api/ledger/sample/load")
        self.assertEqual(loaded.status_code, 200)
        self.assertGreaterEqual(loaded.get_json()["total_entries"], 8)

        page = self.client.get("/reconcile?street=人民路街道")
        self.assertEqual(page.status_code, 200)
        self.assertIn("mismatch-row", page.text)
        self.assertIn('data-household="H002"', page.text)
        # 待核户列出缺号
        self.assertIn("LS-F905", page.text)

        api = self.client.get("/api/street-check?street=建设路街道")
        self.assertEqual(api.status_code, 200)
        self.assertEqual(
            [m["household_id"] for m in api.get_json()["mismatches"]], ["H101"]
        )

    def test_demo_reversal_first_flow_over_http(self):
        r1 = self.client.post(
            "/api/ledger/import",
            json={"csv": HEADER + "LS-DEMO-C1,H006,全额冲销,LS-DEMO-F1\n"},
        )
        self.assertEqual(r1.status_code, 200)
        hh = self.client.get("/api/ledger/household/H006").get_json()
        self.assertEqual(hh["status_label"], "待核")
        self.assertEqual(hh["missing_originals"], ["LS-DEMO-F1"])

        r2 = self.client.post(
            "/api/ledger/import",
            json={"csv": HEADER + "LS-DEMO-F1,H006,发放,\n"},
        )
        self.assertEqual(r2.status_code, 200)
        hh = self.client.get("/api/ledger/household/H006").get_json()
        self.assertEqual(hh["status_label"], "账面未领")

    def test_home_links_to_ledger(self):
        home = self.client.get("/")
        self.assertEqual(home.status_code, 200)
        self.assertIn("goto-ledger", home.text)

    def test_path_param_reconcile_and_alias(self):
        self.client.post("/api/sample/load")
        self.client.post("/api/ledger/sample/load")
        r = self.client.get("/api/reconcile/人民路街道")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["mismatch_count"], 1)
        r2 = self.client.post("/api/street-check", json={"street": "建设路街道"})
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(
            [m["household_id"] for m in r2.get_json()["mismatches"]], ["H101"]
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
