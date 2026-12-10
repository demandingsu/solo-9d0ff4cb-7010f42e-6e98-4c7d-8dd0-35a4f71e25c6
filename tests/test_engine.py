"""引擎层单元测试（不依赖 HTTP / 第三方库）。

运行：``python3 -m unittest discover -s tests -v``
"""

import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.engine import Engine  # noqa: E402


def wait_until(predicate, timeout=3.0, interval=0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class EngineScenarioTests(unittest.TestCase):
    def setUp(self):
        self.engine = Engine(stroke_delay=0.0)

    def tearDown(self):
        self.engine.stop()

    def test_seed_topology_has_two_machines_and_three_queues(self):
        self.assertEqual(set(self.engine.machines), {"M1", "M2"})
        self.assertEqual(set(self.engine.queues), {"jia", "yi", "bing"})
        self.assertEqual(self.engine.queues["jia"].machine_id, "M1")
        self.assertEqual(self.engine.queues["yi"].machine_id, "M1")
        self.assertEqual(self.engine.queues["bing"].machine_id, "M2")
        self.assertEqual(self.engine.mode, "original")

    def test_cross_diagnosis_and_repair_redraw_barrier(self):
        e = self.engine
        a = e.submit("jia", {
            "artwork_id": "A", "pause_after": 1,
            "strokes": [[0, 0, 10, 0], [10, 0, 10, 10],
                        [10, 10, 0, 10], [0, 10, 0, 0]],
        })
        self.assertTrue(wait_until(
            lambda: e.get_job(a.id)["state"] == "paused"))
        b = e.submit("yi", {
            "artwork_id": "B", "pause_after": 0,
            "strokes": [{"x1": 2, "y1": 2, "x2": 4, "y2": 2},
                        {"x1": 4, "y1": 2, "x2": 4, "y2": 4}],
        })
        self.assertTrue(wait_until(
            lambda: e.get_job(b.id)["state"] == "paused"))

        diag = e.diagnosis()
        self.assertEqual(diag["incident_count"], 1)
        inc = diag["latest"]
        self.assertEqual(inc["machine_id"], "M1")
        self.assertEqual(inc["paper_id"], a.paper_id)
        self.assertEqual(a.paper_id, b.paper_id)
        self.assertEqual(inc["involved_artwork_ids"], ["A", "B"])
        self.assertEqual(inc["first_cross_stroke"]["artwork_id"], "B")
        self.assertEqual(inc["first_cross_position"], {"x": 2.0, "y": 2.0})
        self.assertTrue(inc["primary_unfinished_when_crossed"])

        result = e.enable_repair(wait_timeout=5)
        self.assertEqual(result["mode"], "repaired")
        self.assertEqual([p["paper_id"] for p in result["scrapped_papers"]],
                         [a.paper_id])
        redraw = {j["artwork_id"]: j for j in result["redraw_jobs"]}
        self.assertEqual(set(redraw), {"A", "B"})
        for art, count in (("A", 4), ("B", 2)):
            rj = redraw[art]
            self.assertEqual(rj["state"], "done")
            self.assertEqual(rj["drawn_count"], count)
            paper = e.get_paper(rj["paper_id"])
            self.assertEqual(paper["status"], "complete")
            self.assertEqual(paper["artwork_ids"], [art])
            self.assertEqual(
                [r["stroke_index"] for r in paper["records"]],
                list(range(count)))
            self.assertNotIn(rj["paper_id"], (a.paper_id, b.paper_id))

        # 旧排队笔画全部被屏障拦截，且没有出现在任何新纸上
        # A 剩 index 2/3 两笔，B（2 笔、pause_after=0）剩 index 1 一笔 -> 共 3
        self.assertTrue(wait_until(lambda: len(e.blocked) >= 3))
        self.assertEqual(len(e.blocked), 3)
        blocked_papers = {ev.paper_id for ev in e.blocked}
        self.assertTrue(blocked_papers <= {a.paper_id, b.paper_id})
        for r in e.records:
            if r.paper_id in {rj["paper_id"] for rj in redraw.values()}:
                self.assertNotIn(r.job_id, {a.id, b.id})

        # 同机修复后并发新稿 -> 各一张干净图
        d = e.submit("jia", {"artwork_id": "D", "pause_after": 0,
                             "strokes": [[0, 0, 1, 0], [1, 0, 1, 1]]})
        self.assertTrue(wait_until(
            lambda: e.get_job(d.id)["state"] == "paused"))
        ev = e.submit("yi", {"artwork_id": "E",
                             "strokes": [[5, 5, 6, 5], [6, 5, 6, 6]]})
        self.assertTrue(wait_until(
            lambda: e.get_job(ev.id)["state"] == "done"))
        e.resume_job(d.id)
        self.assertTrue(wait_until(
            lambda: e.get_job(d.id)["state"] == "done"))
        self.assertNotEqual(d.paper_id, ev.paper_id)
        self.assertEqual(e.get_paper(d.paper_id)["artwork_ids"], ["D"])
        self.assertEqual(e.get_paper(ev.paper_id)["artwork_ids"], ["E"])

    def test_clean_machine_two_job_stays_on_original_paper(self):
        e = self.engine
        c = e.submit("bing", {"artwork_id": "C", "pause_after": 0,
                              "strokes": [[0, 0, 3, 0], [3, 0, 3, 3]]})
        self.assertTrue(wait_until(
            lambda: e.get_job(c.id)["state"] == "paused"))
        original_paper = c.paper_id
        e.enable_repair(wait_timeout=5)  # 只处置 M1（本测试未制造串稿 -> 0 起）
        e.resume_job(c.id)
        self.assertTrue(wait_until(
            lambda: e.get_job(c.id)["state"] == "done"))
        self.assertEqual(e.get_job(c.id)["paper_id"], original_paper)
        paper = e.get_paper(original_paper)
        self.assertEqual(paper["artwork_ids"], ["C"])
        self.assertEqual([r["stroke_index"] for r in paper["records"]],
                         [0, 1])

    def test_switch_back_reproduces_cross_with_new_artworks(self):
        e = self.engine
        e.set_mode("repaired")  # 无串稿可处置
        e.set_mode("original")
        new_shared = e.machines["M1"].shared_paper_id
        a2 = e.submit("jia", {"artwork_id": "A2", "pause_after": 0,
                              "strokes": [[0, 0, 8, 0], [8, 0, 8, 8]]})
        self.assertTrue(wait_until(
            lambda: e.get_job(a2.id)["state"] == "paused"))
        b2 = e.submit("yi", {"artwork_id": "B2", "pause_after": 0,
                             "strokes": [[3, 3, 4, 3], [4, 3, 4, 4]]})
        self.assertTrue(wait_until(
            lambda: e.get_job(b2.id)["state"] == "paused"))
        self.assertEqual(b2.paper_id, new_shared)
        self.assertEqual(a2.paper_id, new_shared)
        inc = e.diagnosis()["latest"]
        self.assertEqual(inc["incident_id"], f"X-{new_shared}")
        self.assertEqual(inc["involved_artwork_ids"], ["A2", "B2"])
        self.assertEqual(inc["first_cross_position"], {"x": 3.0, "y": 3.0})

    def test_pause_after_last_stroke_waits_then_resume_completes(self):
        e = self.engine
        e.set_mode("repaired")  # 修复模式下作业绑定独立纸，收尾时纸张 complete
        j = e.submit("jia", {"artwork_id": "LAST", "pause_after": 1,
                             "strokes": [[0, 0, 1, 0], [1, 0, 1, 1]]})
        self.assertTrue(wait_until(
            lambda: e.get_job(j.id)["state"] == "paused"))
        detail = e.get_job(j.id)
        self.assertEqual(detail["drawn_count"], 2)
        self.assertEqual(detail["paused_after"]["stroke_index"], 1)
        paper_id = j.paper_id
        self.assertEqual(e.get_paper(paper_id)["status"], "active")
        e.resume_job(j.id)
        self.assertTrue(wait_until(
            lambda: e.get_job(j.id)["state"] == "done"))
        self.assertEqual(e.get_paper(paper_id)["status"], "complete")

    def test_reset_restores_seed(self):
        e = self.engine
        e.submit("jia", {"strokes": [[0, 0, 1, 1]]})
        self.assertTrue(wait_until(lambda: len(e.records) == 1))
        e.reset()
        self.assertEqual(len(e.records), 0)
        self.assertEqual(len(e.jobs), 0)
        self.assertEqual(e.mode, "original")
        self.assertEqual(set(e.queues), {"jia", "yi", "bing"})

    # ------------------------------------------------------------------ #
    # 修复批次回执（制版员凭回执取图）任务条款回归
    # ------------------------------------------------------------------ #

    def _cross_draft(self, e):
        a = e.submit("jia", {
            "artwork_id": "A", "pause_after": 1,
            "strokes": [[0, 0, 10, 0], [10, 0, 10, 10],
                        [10, 10, 0, 10], [0, 10, 0, 0]],
        })
        self.assertTrue(wait_until(
            lambda: e.get_job(a.id)["state"] == "paused"))
        b = e.submit("yi", {
            "artwork_id": "B", "pause_after": 0,
            "strokes": [[2, 2, 4, 2], [4, 2, 4, 4]],
        })
        self.assertTrue(wait_until(
            lambda: e.get_job(b.id)["state"] == "paused"))
        return a, b

    def test_paused_machine_repair_reports_partial_not_fake_done(self):
        """M1 暂停时两张新纸都没落笔，回执不得谎报画完，并列出待完成作业。"""
        e = self.engine
        self._cross_draft(e)
        e.machine_pause("M1")
        r = e.enable_repair(wait_timeout=0.3)
        self.assertEqual(r["status"], "partial")
        self.assertFalse(r["complete"])
        self.assertTrue(r["timed_out"])
        self.assertEqual(len(r["redraw_jobs"]), 2)
        for j in r["redraw_jobs"]:
            self.assertEqual(j["drawn_count"], 0)
            self.assertFalse(j["complete"])
            self.assertEqual(j["pending_strokes"], j["total_strokes"])
        self.assertEqual(
            {j["job_id"] for j in r["pending_jobs"]},
            {j["job_id"] for j in r["redraw_jobs"]})
        # 只出一套图
        self.assertEqual(
            sum(1 for p in e.papers.values() if p.kind == "redraw"), 2)

        # 续画后凭原作业号查到实际落笔，再次调用取同批次完成回执
        e.machine_resume("M1")
        for j in r["redraw_jobs"]:
            self.assertTrue(wait_until(
                lambda jid=j["job_id"]: e.get_job(jid)["state"] == "done"))
            detail = e.get_job(j["job_id"])
            self.assertEqual(len(detail["records"]), detail["total_strokes"])
        r2 = e.enable_repair(wait_timeout=3.0)
        self.assertEqual(r2["batch_id"], r["batch_id"])
        self.assertTrue(r2["reused_existing_batch"])
        self.assertEqual(r2["status"], "complete")
        self.assertTrue(all(j["complete"] for j in r2["redraw_jobs"]))
        # 仍然只有一套重画纸
        self.assertEqual(
            sum(1 for p in e.papers.values() if p.kind == "redraw"), 2)

    def test_concurrent_enable_calls_share_one_batch_and_one_set_of_papers(self):
        """同批重画在途时再次调用：同一批作业号，只出一套图。"""
        import threading
        e = Engine(stroke_delay=0.05)
        self.addCleanup(e.stop)
        self._cross_draft(e)
        results = []

        def call(tag, delay):
            time.sleep(delay)
            results.append(e.enable_repair(wait_timeout=5.0))

        threads = [threading.Thread(target=call, args=(tag, delay))
                   for tag, delay in (("t1", 0.0), ("t2", 0.02),
                                      ("t3", 0.05))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(results), 3)
        self.assertEqual(len({r["batch_id"] for r in results}), 1)
        job_sets = {tuple(sorted(j["job_id"] for j in r["redraw_jobs"]))
                    for r in results}
        self.assertEqual(len(job_sets), 1)
        self.assertEqual(
            sum(1 for j in e.jobs.values() if j.kind == "redraw"), 2)
        self.assertEqual(
            sum(1 for p in e.papers.values() if p.kind == "redraw"), 2)
        self.assertTrue(all(r["status"] == "complete" for r in results))

    def test_reset_aborts_in_flight_batch_and_returns_aborted_receipt(self):
        """等待中 /api/reset 重开演练：旧请求报本批已中止且立即返回。"""
        import threading
        e = self.engine
        self._cross_draft(e)
        e.machine_pause("M1")
        holder = {}

        def long_enable():
            holder["resp"] = e.enable_repair(wait_timeout=10.0)

        t = threading.Thread(target=long_enable)
        t.start()
        time.sleep(0.2)
        old_batch_id = next(iter(e.remediation_batches))
        e.reset()
        t.join(timeout=3.0)
        self.assertFalse(t.is_alive())  # 不允许傻等满 10s
        resp = holder["resp"]
        self.assertTrue(resp["aborted"])
        self.assertEqual(resp["status"], "aborted")
        self.assertEqual(resp["batch_id"], old_batch_id)
        self.assertNotEqual(resp["generation"], resp["current_generation"])
        self.assertIn("中止", resp["message"])

    def test_old_batch_receipt_never_references_reused_job_id_new_strokes(self):
        """reset 后新稿复用作业号：旧批次回执只反映旧批次笔数；
        新一轮修复记录只记本轮操作。"""
        e = self.engine
        self._cross_draft(e)
        e.machine_pause("M1")
        first = e.enable_repair(wait_timeout=0.3)
        old_ids = {j["job_id"]: j["total_strokes"]
                   for j in first["redraw_jobs"]}
        old_batch_id = first["batch_id"]
        e.reset()
        self.assertEqual(e.remediation_log, [])  # 新一轮只记本轮

        # 新演练从 job-00001 重新编号；连续提交直到占用旧重画作业号，
        # 且刻意用 7 笔新稿（旧稿为 4/2 笔），撞号即可暴露串读数问题
        reused_id = next(iter(old_ids))
        reused = None
        for k in range(6):
            job = e.submit("jia", {
                "artwork_id": f"NEW-{k}", "strokes": [[0, 0, 1, 1]] * 7})
            if job.id == reused_id:
                reused = job
                break
        self.assertIsNotNone(reused, "应能在新一轮复用到旧作业号")
        self.assertTrue(wait_until(
            lambda: e.get_job(reused.id)["state"] == "done"))
        self.assertEqual(e.get_job(reused.id)["total_strokes"], 7)

        old_receipt = e.get_remediation_batch(old_batch_id)
        self.assertTrue(old_receipt["aborted"])
        for j in old_receipt["redraw_jobs"]:
            self.assertEqual(j["total_strokes"], old_ids[j["job_id"]])
            self.assertNotEqual(j["total_strokes"], 7)
            self.assertTrue(j.get("stale"))

        # 新一轮启用修复产生新批次，修复日志只含本轮一条
        new_resp = e.enable_repair(wait_timeout=2.0)
        self.assertNotEqual(new_resp["batch_id"], old_batch_id)
        self.assertEqual(len(e.remediation_log), 1)
        self.assertEqual(e.remediation_log[0]["batch_id"],
                         new_resp["batch_id"])

    def test_historical_batches_stay_aborted_across_multiple_resets(self):
        """连续多次 reset：所有历史代的批次都保持 aborted + stale 快照。"""
        e = self.engine
        self._cross_draft(e)
        e.machine_pause("M1")
        first = e.enable_repair(wait_timeout=0.3)
        bid1 = first["batch_id"]
        e.reset()  # 第 1 次重开 -> 批次 1 中止

        self._cross_draft(e)
        e.machine_pause("M1")
        second = e.enable_repair(wait_timeout=0.3)
        bid2 = second["batch_id"]
        self.assertNotEqual(bid1, bid2)
        e.reset()  # 第 2 次重开 -> 批次 2 中止，批次 1 仍须保持中止

        for bid in (bid1, bid2):
            view = e.get_remediation_batch(bid)
            self.assertTrue(view["aborted"], bid)
            self.assertEqual(view["status"], "aborted")
            self.assertTrue(all(j.get("stale")
                                for j in view["redraw_jobs"]))
        # 当代没有在途批次
        self.assertIsNone(e.repair_status()["active_batch_id"])

    def test_m2_keeps_drawing_while_m1_paused(self):
        """M1 暂停期间 M2 照常接稿出图，原进程不中断。"""
        e = self.engine
        self._cross_draft(e)
        e.machine_pause("M1")
        e.enable_repair(wait_timeout=0.3)  # M1 重画在途但无法落笔
        before = len(e.records)
        c = e.submit("bing", {
            "artwork_id": "C",
            "strokes": [[0, 0, 5, 0], [5, 0, 5, 5], [5, 5, 0, 5]]})
        self.assertTrue(wait_until(
            lambda: e.get_job(c.id)["state"] == "done"))
        self.assertTrue(c.paper_id.startswith("P-M2-"))
        self.assertEqual(len(e.records) - before, 3)
        # M1 的重画作业一笔未动
        for j in e.jobs.values():
            if j.machine_id == "M1" and j.kind == "redraw":
                self.assertEqual(j.drawn_count, 0)

    def test_each_redraw_paper_must_be_fully_drawn_to_complete(self):
        """本批每张纸都按原稿画全才能报完成。"""
        e = self.engine
        self._cross_draft(e)
        r = e.enable_repair(wait_timeout=3.0)
        self.assertEqual(r["status"], "complete")
        for j in r["redraw_jobs"]:
            paper = e.get_paper(j["paper_id"])
            self.assertEqual(paper["status"], "complete")
            self.assertEqual(
                [rec["stroke_index"] for rec in paper["records"]],
                list(range(j["total_strokes"])))
            self.assertEqual(paper["artwork_ids"], [j["artwork_id"]])
            self.assertEqual(len(paper["records"]), j["total_strokes"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
