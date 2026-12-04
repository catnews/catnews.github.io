"""Tests for the incremental patch pipeline. No network or LLM access:
patchwork lists and the MiniMax client are replaced by stubs."""
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import fetch_lore_patches as lore  # noqa: E402

TODAY = datetime(2026, 12, 5, 14, 0, tzinfo=lore.BEIJING_TZ)
YESTERDAY = TODAY.date() - timedelta(days=1)
DAY_BEFORE = TODAY.date() - timedelta(days=2)
LEGACY_TEMPLATE = "《x》主要围绕“y”进行调整，修正相关实现并降低维护成本。"


def summary_for(pid):
    return f"这是补丁 {pid} 的中文摘要，说明被修改的内核对象、函数与数据结构，以及改动机制和影响。"


def entry(pid, day, state="new", content=None):
    return {
        "id": pid,
        "name": f"[PATCH net-next] net: test change {pid}",
        "date": f"{day.isoformat()}T02:00:00",
        "state": state,
        "web_url": f"https://patchwork.kernel.org/patch/{pid}/",
        "list_archive_url": f"https://lore.kernel.org/netdev/{pid}/",
        "submitter": {"name": "Dev", "email": "dev@example.com"},
        "content": content if content is not None else f"Commit message body for {pid}.\n\nSecond paragraph.",
        "diff": "diff --git a/net/x.c b/net/x.c\n",
    }


class FakeLLM:
    """Echoes each patch id back inside its summary so misattribution is detectable."""

    def __init__(self, drop=(), fail_all=False, preflight_ok=True, sleep=0.0):
        self.drop = set(drop)
        self.fail_all = fail_all
        self.preflight_ok = preflight_ok
        self.sleep = sleep
        self.calls = []

    def __call__(self, prompt, system_prompt, max_tokens=500, timeout=90, temperature=0.7):
        if '"ok"' in prompt:
            self.calls.append(("preflight", prompt))
            return '{"ok": true}' if self.preflight_ok else None
        kind = "batch" if prompt.startswith("共 ") else "single"
        self.calls.append((kind, prompt))
        if self.sleep:
            time.sleep(self.sleep)
        if self.fail_all:
            return None
        if kind == "batch":
            return self._batch(prompt)
        return self._single(prompt)

    def _summary(self, pid):
        return {"summary": summary_for(pid), "tags": ["ebpf", "XDP"], "relevance": "medium", "readingTime": 5}

    def _batch(self, prompt):
        items = []
        for position, section in enumerate(prompt.split("--- Patch #")[1:], 1):
            if position in self.drop:
                continue
            pid = int(section.split("change ")[1].split()[0])
            items.append(dict(self._summary(pid), index=position))
        return json.dumps(items, ensure_ascii=False)

    def _single(self, prompt):
        pid = int(prompt.split("change ")[1].split()[0])
        return json.dumps({"summary": summary_for(pid), "tags": ["unknown-tag", "tcp/ip"],
                           "relevance": "high", "readingTime": 99}, ensure_ascii=False)

    def count(self, kind):
        return sum(1 for call_kind, _ in self.calls if call_kind == kind)


class DeadBatchLLM(FakeLLM):
    def _batch(self, prompt):
        return None


class ExtractJsonItemsTest(unittest.TestCase):
    def test_complete_array_in_code_fence(self):
        text = '```json\n[{"index": 1}, {"index": 2}]\n```'
        self.assertEqual(lore.extract_json_items(text), [{"index": 1}, {"index": 2}])

    def test_single_object_with_prose(self):
        text = '结果如下：{"summary": "x", "tags": ["eBPF"]} 完毕'
        self.assertEqual(lore.extract_json_items(text), [{"summary": "x", "tags": ["eBPF"]}])

    def test_truncated_array_keeps_finished_items(self):
        text = '[{"index": 1, "tags": ["eBPF"], "summary": "a"},\n {"index": 2, "tags": ["XDP'
        self.assertEqual(lore.extract_json_items(text), [{"index": 1, "tags": ["eBPF"], "summary": "a"}])

    def test_prose_brackets_before_array(self):
        self.assertEqual(len(lore.extract_json_items("See [1] below: [{\"index\": 1}, {\"index\": 2}]")), 2)

    def test_garbage(self):
        for text in (None, "", "no json here", "[{broken"):
            with self.subTest(text=text):
                self.assertEqual(lore.extract_json_items(text), [])


class MapBatchItemsTest(unittest.TestCase):
    def test_one_based(self):
        mapped = lore._map_batch_items([{"index": 2, "v": "b"}, {"index": 1, "v": "a"}], 2)
        self.assertEqual([mapped[1]["v"], mapped[2]["v"]], ["a", "b"])

    def test_zero_based_is_shifted(self):
        mapped = lore._map_batch_items([{"index": 0, "v": "a"}, {"index": 1, "v": "b"}], 2)
        self.assertEqual([mapped[1]["v"], mapped[2]["v"]], ["a", "b"])

    def test_out_of_range_and_duplicates(self):
        items = [{"index": 1, "v": "first"}, {"index": 1, "v": "dup"}, {"index": 9, "v": "far"}]
        self.assertEqual(lore._map_batch_items(items, 2), {1: {"index": 1, "v": "first"}})

    def test_unindexed_fill_free_positions(self):
        mapped = lore._map_batch_items([{"v": "a"}, {"index": 3, "v": "c"}, {"v": "d"}], 3)
        self.assertEqual([mapped[1]["v"], mapped[2]["v"], mapped[3]["v"]], ["a", "d", "c"])

    def test_positional_without_index(self):
        self.assertEqual(lore._map_batch_items([{"v": "a"}, {"v": "b"}], 3), {1: {"v": "a"}, 2: {"v": "b"}})


class ParseSummaryObjTest(unittest.TestCase):
    def test_valid(self):
        parsed = lore._parse_summary_obj({"relevance": "high", "summary": summary_for(1),
                                          "tags": ["ebpf", "tcp/ip", "XDP", "性能"], "readingTime": 4})
        self.assertEqual((parsed["relevance"], parsed["tags"], parsed["readingTime"]),
                         ("high", ["eBPF", "TCP/IP", "XDP"], 4))

    def test_none_relevance_is_kept_as_low(self):
        parsed = lore._parse_summary_obj({"relevance": "none", "summary": summary_for(1), "tags": []})
        self.assertEqual((parsed["relevance"], parsed["readingTime"]), ("low", 3))

    def test_rejects_unusable_summaries(self):
        for bad in (None, "", "太短", "x" * 50, summary_for(1) + "主要围绕相关实现进行调整",
                    "《标题》" + summary_for(1), summary_for(1) * 20):
            with self.subTest(bad=str(bad)[:30]):
                self.assertIsNone(lore._parse_summary_obj({"summary": bad}))

    def test_reading_time_is_clamped(self):
        self.assertEqual(lore._parse_summary_obj({"summary": summary_for(1), "readingTime": 99})["readingTime"], 30)


class FallbackTest(unittest.TestCase):
    def test_excerpt_drops_diffstat_and_joins_paragraphs(self):
        content = "First paragraph line one\nline two.\n\nSecond paragraph.\n\n net/x.c | 2 +-\n 1 file changed"
        self.assertEqual(lore._excerpt_from_content("t", content),
                         "First paragraph line one line two. Second paragraph.")

    def test_excerpt_is_cut(self):
        excerpt = lore._excerpt_from_content("t", "word " * 200)
        self.assertTrue(excerpt.endswith("…"))
        self.assertEqual(lore._excerpt_from_content("t", ""), "")

    def test_tags_use_word_boundaries(self):
        self.assertEqual(lore._infer_tags_from_text("ixgbe: fix multiple descriptors\nskip the reset"), [])
        self.assertEqual(lore._infer_tags_from_text("tcp: fix ip output"), ["TCP/IP"])

    def test_apply_fallback_marks_excerpt(self):
        patch = {"id": 7, "title": "[PATCH] tcp: change", "raw": {"content": "Body text."}}
        lore._apply_fallback(patch)
        self.assertEqual((patch["summarySource"], patch["relevance"], patch["summary"]),
                         ("excerpt", "low", "Body text."))


class SummaryStoreTest(unittest.TestCase):
    def test_save_load_and_prune(self):
        with tempfile.TemporaryDirectory() as docs:
            parsed = {"summary": summary_for(1), "tags": ["eBPF"], "relevance": "high", "readingTime": 3}
            store = lore.SummaryStore()
            store.put(1, parsed, TODAY.date())
            store.save(docs, TODAY.date())
            old_day = TODAY.date() - timedelta(days=20)
            store.put(2, parsed, old_day)
            store.save(docs, old_day)

            self.assertEqual(lore.SummaryStore.load(docs, TODAY.date()).get(1)["s"], summary_for(1))
            lore.SummaryStore().prune(docs, TODAY.date())
            folder = lore.SummaryStore.folder(docs)
            self.assertEqual(os.listdir(folder), [f"{TODAY.date().isoformat()}.json"])

    def test_bad_entries_are_ignored(self):
        with tempfile.TemporaryDirectory() as docs:
            payload = {"1": {"s": "short"}, "2": "junk",
                       "3": {"s": summary_for(3), "t": [], "r": "low", "m": 3, "d": TODAY.date().isoformat()}}
            lore._atomic_write_json(os.path.join(lore.SummaryStore.folder(docs), f"{TODAY.date()}.json"), payload)
            loaded = lore.SummaryStore.load(docs, TODAY.date())
            self.assertEqual(sorted(loaded._entries), ["3"])


class DayFileTest(unittest.TestCase):
    def payload(self, day, count, source="ai"):
        patches = [{"id": i, "title": f"t{i}", "summary": "s" * 50, "summarySource": source} for i in range(count)]
        return {"date": day.isoformat(), "fetchedAt": "x", "totals": {}, "inReview": patches, "merged": []}

    def test_unchanged_content_is_not_rewritten(self):
        with tempfile.TemporaryDirectory() as docs:
            path = lore._write_day_file(docs, YESTERDAY, self.payload(YESTERDAY, 2))
            modified = os.path.getmtime(path)
            self.assertIsNone(lore._write_day_file(docs, YESTERDAY, dict(self.payload(YESTERDAY, 2), fetchedAt="later")))
            self.assertEqual(os.path.getmtime(path), modified)

    def test_changed_content_is_rewritten(self):
        with tempfile.TemporaryDirectory() as docs:
            lore._write_day_file(docs, YESTERDAY, self.payload(YESTERDAY, 2, "excerpt"))
            self.assertIsNotNone(lore._write_day_file(docs, YESTERDAY, self.payload(YESTERDAY, 2)))

    def test_shorter_list_never_replaces_a_day(self):
        with tempfile.TemporaryDirectory() as docs:
            lore._write_day_file(docs, YESTERDAY, self.payload(YESTERDAY, 5))
            self.assertIsNone(lore._write_day_file(docs, YESTERDAY, self.payload(YESTERDAY, 2)))
            with open(lore._day_path(docs, YESTERDAY), encoding="utf-8") as handle:
                self.assertEqual(len(json.load(handle)["inReview"]), 5)

    def test_day_completeness(self):
        with tempfile.TemporaryDirectory() as docs:
            self.assertFalse(lore._day_is_complete(docs, YESTERDAY))
            lore._write_day_file(docs, YESTERDAY, self.payload(YESTERDAY, 1))
            self.assertTrue(lore._day_is_complete(docs, YESTERDAY))
            lore._write_day_file(docs, YESTERDAY, self.payload(YESTERDAY, 1, "excerpt"))
            self.assertFalse(lore._day_is_complete(docs, YESTERDAY))

    def test_legacy_files_are_judged_by_their_summary_text(self):
        with tempfile.TemporaryDirectory() as docs:
            legacy = self.payload(DAY_BEFORE, 2)
            for patch in legacy["inReview"]:
                del patch["summarySource"]
            legacy["inReview"][1]["summary"] = LEGACY_TEMPLATE
            lore._write_day_file(docs, DAY_BEFORE, legacy)
            self.assertFalse(lore._day_is_complete(docs, DAY_BEFORE))
            legacy["inReview"][1]["summary"] = "s" * 50
            lore._write_day_file(docs, DAY_BEFORE, legacy)
            self.assertTrue(lore._day_is_complete(docs, DAY_BEFORE))


class SummarizeBatchTest(unittest.TestCase):
    def batch(self, ids, title="[PATCH] net: test change {pid}"):
        return [(position, {"id": pid, "title": title.format(pid=pid), "raw": {}})
                for position, pid in enumerate(ids, 1)]

    def test_missing_items_are_retried_singly(self):
        llm = FakeLLM(drop={2})
        found = lore._summarize_batch(self.batch([11, 12, 13]), llm)
        self.assertEqual(sorted(found), [1, 2, 3])
        self.assertIn("12", found[2]["summary"])
        self.assertEqual(llm.count("single"), 1)
        self.assertEqual(found[1]["tags"], ["eBPF", "XDP"])

    def test_failed_batch_call_falls_back_to_single_calls(self):
        llm = DeadBatchLLM()
        found = lore._summarize_batch(self.batch([21, 22]), llm)
        self.assertEqual(sorted(found), [1, 2])
        self.assertEqual((llm.count("batch"), llm.count("single")), (1, 2))

    def test_single_call_tags_are_normalized_and_completed_from_title(self):
        found = lore._summarize_batch(self.batch([31], title="[PATCH] tcp: test change {pid}"), FakeLLM())
        self.assertEqual(found[1]["tags"], ["TCP/IP"])
        self.assertEqual(found[1]["readingTime"], 30)


class RunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.docs = self.tmp.name
        self.in_by_day = {}
        self.merged_by_day = {}
        self.walk_complete = True
        patcher = mock.patch.object(lore, "_collect_patches", side_effect=lambda earliest: (
            self.in_by_day, self.merged_by_day, self.walk_complete))
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_pipeline(self, llm, now=TODAY, strict=True, **kwargs):
        env = {"LORE_DISABLE_GATE": "1"}
        env.update(kwargs.pop("env", {}))
        with mock.patch.dict(os.environ, env):
            return lore.run(self.docs, call_minimax_fn=llm, now=now, strict=strict, **kwargs)

    def read_day(self, day):
        with open(lore._day_path(self.docs, day), encoding="utf-8") as handle:
            return json.load(handle)

    def read_runs(self):
        with open(os.path.join(self.docs, lore.SUMMARY_DIR, lore.RUN_LOG_FILE), encoding="utf-8") as handle:
            return json.load(handle)

    def sources(self, day):
        return [patch["summarySource"] for patch in self.read_day(day)["inReview"]]

    def test_first_run_writes_ai_summaries_and_reuses_them_next_run(self):
        self.in_by_day[YESTERDAY.isoformat()] = [entry(1, YESTERDAY), entry(2, YESTERDAY)]
        llm = FakeLLM()
        written = self.run_pipeline(llm)
        self.assertEqual([os.path.basename(path) for path in written], [f"{YESTERDAY}.patches.json"])
        payload = self.read_day(YESTERDAY)
        self.assertEqual(self.sources(YESTERDAY), ["ai", "ai"])
        self.assertIn("1", payload["inReview"][0]["summary"])
        self.assertIn("2", payload["inReview"][1]["summary"])
        self.assertEqual(payload["totals"]["aiSummaries"], 2)
        self.assertEqual(llm.count("batch"), 1)

        second = FakeLLM()
        self.assertEqual(self.run_pipeline(second), [])
        self.assertEqual((second.count("batch"), second.count("single")), (0, 0))

    def test_merged_window_and_proactive_day(self):
        self.in_by_day[YESTERDAY.isoformat()] = [entry(1, YESTERDAY)]
        self.merged_by_day[DAY_BEFORE.isoformat()] = [entry(5, DAY_BEFORE, state="accepted")]
        self.in_by_day[TODAY.date().isoformat()] = [entry(9, TODAY.date())]
        self.run_pipeline(FakeLLM())
        payload = self.read_day(YESTERDAY)
        self.assertEqual(([p["id"] for p in payload["inReview"]], [p["id"] for p in payload["merged"]]), ([1], [5]))
        self.assertFalse(os.path.exists(lore._day_path(self.docs, TODAY.date())))
        self.assertIsNotNone(lore.SummaryStore.load(self.docs, TODAY.date()).get(9))

    def test_failed_summaries_become_excerpts_and_are_retried_next_run(self):
        self.in_by_day[YESTERDAY.isoformat()] = [entry(1, YESTERDAY), entry(2, YESTERDAY)]
        with self.assertRaisesRegex(RuntimeError, "no summary"):
            self.run_pipeline(FakeLLM(fail_all=True))
        self.assertEqual(self.sources(YESTERDAY), ["excerpt", "excerpt"])
        self.assertTrue(self.read_day(YESTERDAY)["inReview"][0]["summary"].startswith("Commit message body for 1."))

        self.assertEqual(len(self.run_pipeline(FakeLLM())), 1)
        self.assertEqual(self.sources(YESTERDAY), ["ai", "ai"])

    def test_failed_summaries_only_warn_when_not_strict(self):
        self.in_by_day[YESTERDAY.isoformat()] = [entry(1, YESTERDAY)]
        self.assertEqual(len(self.run_pipeline(FakeLLM(fail_all=True), strict=False)), 1)
        self.assertEqual(self.sources(YESTERDAY), ["excerpt"])

    def test_per_run_limit_defers_the_rest(self):
        self.in_by_day[YESTERDAY.isoformat()] = [entry(i, YESTERDAY) for i in range(1, 5)]
        env = {"LORE_MAX_PATCHES": "2", "LORE_BATCH_SIZE": "2"}
        self.run_pipeline(FakeLLM(), env=env)
        self.assertEqual(self.sources(YESTERDAY), ["ai", "ai", "excerpt", "excerpt"])
        self.assertEqual(self.read_runs()[-1]["deferred"], 2)
        self.run_pipeline(FakeLLM(), env=env)
        self.assertEqual(self.sources(YESTERDAY), ["ai"] * 4)

    def test_time_budget_stops_the_run_and_keeps_progress(self):
        self.in_by_day[YESTERDAY.isoformat()] = [entry(i, YESTERDAY) for i in range(1, 5)]
        llm = FakeLLM(sleep=0.6)
        self.run_pipeline(llm, env={"LORE_TIME_BUDGET": "1", "LORE_BATCH_SIZE": "1", "LORE_MAX_WORKERS": "1"})
        self.assertEqual(self.sources(YESTERDAY).count("ai"), 2)
        self.assertEqual(self.read_runs()[-1]["stopReason"], "time budget exhausted")
        self.assertEqual(len(lore.SummaryStore.load(self.docs, TODAY.date())), 2)

    def test_repeated_llm_failures_stop_the_run_early(self):
        self.in_by_day[YESTERDAY.isoformat()] = [entry(i, YESTERDAY) for i in range(1, 9)]
        llm = FakeLLM(fail_all=True)
        with self.assertRaises(RuntimeError):
            self.run_pipeline(llm, env={"LORE_BATCH_SIZE": "1"})
        self.assertGreaterEqual(llm.count("single"), lore.BATCH_FAILURE_LIMIT)
        self.assertLess(llm.count("single"), 8)
        self.assertEqual(self.read_runs()[-1]["stopReason"],
                         f"{lore.BATCH_FAILURE_LIMIT} consecutive batches without a summary")

    def test_backfill_completes_a_day_with_legacy_templates(self):
        legacy = {"date": DAY_BEFORE.isoformat(), "fetchedAt": "x", "totals": {}, "merged": [],
                  "inReview": [{"id": 4, "title": "t", "summary": LEGACY_TEMPLATE}]}
        lore._atomic_write_json(lore._day_path(self.docs, DAY_BEFORE), legacy)
        self.in_by_day[DAY_BEFORE.isoformat()] = [entry(4, DAY_BEFORE)]
        self.run_pipeline(FakeLLM())
        self.assertEqual(self.sources(DAY_BEFORE), ["ai"])
        self.assertIn(DAY_BEFORE.isoformat(), self.read_runs()[-1]["days"])

    def test_backfill_never_shrinks_a_day_after_an_incomplete_walk(self):
        legacy = {"date": DAY_BEFORE.isoformat(), "fetchedAt": "x", "totals": {}, "merged": [],
                  "inReview": [{"id": 1, "title": "t", "summary": LEGACY_TEMPLATE},
                               {"id": 2, "title": "t", "summary": "s" * 50}]}
        lore._atomic_write_json(lore._day_path(self.docs, DAY_BEFORE), legacy)
        self.in_by_day[DAY_BEFORE.isoformat()] = [entry(1, DAY_BEFORE)]
        self.walk_complete = False
        with self.assertRaisesRegex(RuntimeError, "incomplete"):
            self.run_pipeline(FakeLLM())
        self.assertEqual([patch["id"] for patch in self.read_day(DAY_BEFORE)["inReview"]], [1, 2])
        self.assertIsNotNone(lore.SummaryStore.load(self.docs, TODAY.date()).get(1))

    def test_complete_walk_replaces_a_day_with_a_shorter_list(self):
        legacy = {"date": DAY_BEFORE.isoformat(), "fetchedAt": "x", "totals": {}, "merged": [],
                  "inReview": [{"id": 1, "title": "t", "summary": LEGACY_TEMPLATE},
                               {"id": 2, "title": "t", "summary": LEGACY_TEMPLATE}]}
        lore._atomic_write_json(lore._day_path(self.docs, DAY_BEFORE), legacy)
        self.in_by_day[DAY_BEFORE.isoformat()] = [entry(1, DAY_BEFORE)]
        written = self.run_pipeline(FakeLLM())
        self.assertIn(f"{DAY_BEFORE}.patches.json", [os.path.basename(path) for path in written])
        self.assertEqual([patch["id"] for patch in self.read_day(DAY_BEFORE)["inReview"]], [1])

    def test_merged_feed_runs_up_to_today(self):
        self.in_by_day[YESTERDAY.isoformat()] = [entry(1, YESTERDAY)]
        old = YESTERDAY - timedelta(days=6)
        for pid, day in enumerate((old, DAY_BEFORE, YESTERDAY, TODAY.date()), 100):
            self.merged_by_day[day.isoformat()] = [entry(pid, day, state="accepted")]
        self.run_pipeline(FakeLLM())
        merged = self.read_day(YESTERDAY)["merged"]
        self.assertEqual([patch["date"][:10] for patch in merged],
                         [TODAY.date().isoformat(), YESTERDAY.isoformat(), DAY_BEFORE.isoformat()])

    def test_a_patch_listed_on_several_days_is_summarized_once(self):
        legacy = {"date": DAY_BEFORE.isoformat(), "fetchedAt": "x", "totals": {}, "merged": [],
                  "inReview": [{"id": 1, "title": "t", "summary": LEGACY_TEMPLATE}]}
        lore._atomic_write_json(lore._day_path(self.docs, DAY_BEFORE), legacy)
        self.in_by_day[YESTERDAY.isoformat()] = [entry(1, YESTERDAY)]
        self.merged_by_day[DAY_BEFORE.isoformat()] = [entry(7, DAY_BEFORE, state="accepted")]
        llm = FakeLLM()
        self.run_pipeline(llm)
        batch_prompts = [prompt for kind, prompt in llm.calls if kind == "batch"]
        self.assertEqual(len(batch_prompts), 1)
        self.assertTrue(batch_prompts[0].startswith("共 2 个补丁："))
        for day in (YESTERDAY, DAY_BEFORE):
            self.assertEqual([patch["summarySource"] for patch in self.read_day(day)["merged"]], ["ai"])

    def test_preflight_failure(self):
        llm = FakeLLM(preflight_ok=False)
        with self.assertRaisesRegex(RuntimeError, "preflight"):
            self.run_pipeline(llm)
        self.assertEqual(self.run_pipeline(llm, strict=False), [])
        self.assertEqual(os.listdir(self.docs), [])

    def test_target_date(self):
        self.in_by_day[DAY_BEFORE.isoformat()] = [entry(4, DAY_BEFORE)]
        self.run_pipeline(FakeLLM(), target_date=DAY_BEFORE.isoformat())
        self.assertTrue(os.path.exists(lore._day_path(self.docs, DAY_BEFORE)))
        self.assertFalse(os.path.exists(lore._day_path(self.docs, YESTERDAY)))
        with self.assertRaises(ValueError):
            self.run_pipeline(FakeLLM(), target_date="2026-13-40")

    def test_empty_patchwork_raises_in_strict_mode(self):
        with self.assertRaisesRegex(RuntimeError, "no patches"):
            self.run_pipeline(FakeLLM())

    def test_run_log_records_counts_and_llm_stats(self):
        self.in_by_day[YESTERDAY.isoformat()] = [entry(1, YESTERDAY)]
        stats = {"calls": 0}
        self.run_pipeline(FakeLLM(), stats_fn=lambda: dict(stats))
        report = self.read_runs()[-1]
        self.assertEqual((report["summarized"], report["failed"], report["deferred"], report["llm"]), (1, 0, 0, {}))

    def test_gate_drops_non_networking_patches_when_enabled(self):
        self.in_by_day[YESTERDAY.isoformat()] = [entry(1, YESTERDAY), entry(2, YESTERDAY)]
        self.run_pipeline(FakeLLM(), env={"LORE_DISABLE_GATE": ""},
                          gate_fn=lambda title, text, source="": (title.endswith("change 1"), ""),
                          excluded_fn=lambda text: (False, ""))
        self.assertEqual([patch["id"] for patch in self.read_day(YESTERDAY)["inReview"]], [1])


class ListWalkTest(unittest.TestCase):
    def walk(self, pages):
        with mock.patch.object(lore, "_http_get_json", side_effect=pages), \
                mock.patch.object(lore.time, "sleep"):
            return lore._fetch_paginated("https://example.org/api?page=", 3, stop_date_utc="2026-12-01T00:00:00")

    def page(self, oldest):
        return [{"id": 1, "date": oldest}]

    def test_stops_at_the_boundary(self):
        entries, cap, failed = self.walk([self.page("2026-12-03T00:00:00"), self.page("2026-11-30T00:00:00")])
        self.assertEqual((len(entries), cap, failed), (2, False, False))

    def test_empty_page_ends_the_walk_cleanly(self):
        self.assertEqual(self.walk([self.page("2026-12-03T00:00:00"), []]), (self.page("2026-12-03T00:00:00"), False, False))

    def test_failed_page_marks_the_walk_incomplete(self):
        entries, cap, failed = self.walk([self.page("2026-12-03T00:00:00"), None])
        self.assertEqual((len(entries), cap, failed), (1, False, True))

    def test_page_cap(self):
        pages = [self.page("2026-12-03T00:00:00")] * 3
        self.assertEqual(self.walk(pages)[1:], (True, False))


class MiscTest(unittest.TestCase):
    def test_beijing_day(self):
        self.assertEqual(lore._beijing_day("2026-12-03T16:32:18"), "2026-12-04")
        self.assertEqual(lore._beijing_day("2026-12-03T15:59:59"), "2026-12-03")
        self.assertIsNone(lore._beijing_day("bad"))
        self.assertIsNone(lore._beijing_day(None))

    def test_utc_boundary(self):
        self.assertEqual(lore._utc_boundary(YESTERDAY), "2026-12-03T16:00:00")

    def test_beijing_now_accepts_shifted_utc_clock(self):
        shifted = datetime(2026, 12, 5, 14, 0, tzinfo=lore.timezone.utc)
        self.assertEqual(lore._beijing_now(shifted).strftime("%Y-%m-%dT%H:%M:%S%z"), "2026-12-05T14:00:00+0800")


if __name__ == "__main__":
    unittest.main()
