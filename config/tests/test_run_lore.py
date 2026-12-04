"""Integration test for the --lore-only entry point. Everything from
fetch_papers.run_lore down to the real call_minimax runs; only the HTTP
layer and the patchwork list are replaced."""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import fetch_lore_patches as lore  # noqa: E402
import fetch_papers as fp  # noqa: E402

NOW = datetime(2026, 12, 4, 14, 0, tzinfo=lore.BEIJING_TZ)
YESTERDAY = (NOW.date() - lore.timedelta(days=1)).isoformat()
SUMMARY = "这是针对该补丁的中文摘要，说明被修改的内核对象、函数与数据结构，以及改动机制和影响。"


class FakeResponse:
    def __init__(self, body):
        self._body = json.dumps(body).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeMiniMax:
    """Answers the requests call_minimax sends, recording their payloads."""

    def __init__(self):
        self.payloads = []

    def __call__(self, request, timeout):
        payload = json.loads(request.data)
        self.payloads.append((payload, timeout))
        prompt = payload["messages"][1]["content"]
        if '"ok"' in prompt:
            content = '{"ok": true}'
            usage = {"prompt_tokens": 1, "completion_tokens": 1}
        elif prompt.startswith("共 "):
            count = len(prompt.split("--- Patch #")) - 1
            content = json.dumps([{"index": i, "relevance": "high", "summary": SUMMARY,
                                   "tags": ["eBPF"], "readingTime": 6} for i in range(1, count + 1)])
            usage = {"prompt_tokens": 100 * count, "completion_tokens": 20 * count}
        else:
            content = json.dumps({"relevance": "medium", "summary": SUMMARY, "tags": [], "readingTime": 2})
            usage = {"prompt_tokens": 10, "completion_tokens": 5}
        return FakeResponse({"base_resp": {"status_code": 0}, "choices": [
            {"finish_reason": "stop", "message": {"content": content}}], "usage": usage})


def patch_list(day, count):
    entries = []
    for pid in range(1, count + 1):
        entries.append({"id": pid, "name": f"[PATCH net-next] net: change {pid}", "date": f"{day}T02:00:00",
                        "state": "new", "submitter": {"name": "Dev"}, "content": f"Body of {pid}."})
    return {day: entries}, {}, True


class RunLoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.docs = self.tmp.name
        for patcher in (mock.patch.dict(os.environ, {"MINIMAX_API_KEY": "key", "LORE_DISABLE_GATE": "1",
                                                     "LORE_DATE": ""}),
                        mock.patch.object(fp, "MINIMAX_STATS", {}),
                        mock.patch.object(fp, "_MINIMAX_THROTTLE_UNTIL", 0.0),
                        mock.patch.object(fp, "_MINIMAX_NEXT_START", 0.0),
                        mock.patch.object(fp.time, "sleep")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_full_chain_writes_summaries_and_reports_llm_usage(self):
        self.minimax = FakeMiniMax()
        with mock.patch.object(lore, "_collect_patches", return_value=patch_list(YESTERDAY, 3)), \
                mock.patch.object(fp.urllib.request, "urlopen", side_effect=self.minimax):
            written = fp.run_lore(self.docs, NOW, strict=True)
        self.assertEqual([os.path.basename(path) for path in written], [f"{YESTERDAY}.patches.json"])
        with open(written[0], encoding="utf-8") as handle:
            payload = json.load(handle)
        self.assertEqual([patch["summarySource"] for patch in payload["inReview"]], ["ai"] * 3)
        self.assertEqual(payload["inReview"][0]["readingTime"], 6)
        kinds = ["batch" if entry["messages"][1]["content"].startswith("共 ") else "single"
                 for entry, _ in self.minimax.payloads]
        self.assertEqual(kinds, ["single", "batch"])
        batch_entry, timeout = self.minimax.payloads[1]
        self.assertEqual((timeout, batch_entry["max_tokens"], batch_entry["temperature"]),
                         (lore.LLM_TIMEOUT, lore.SINGLE_MAX_TOKENS * 3, lore.LLM_TEMPERATURE))
        with open(os.path.join(self.docs, lore.SUMMARY_DIR, lore.RUN_LOG_FILE), encoding="utf-8") as handle:
            report = json.load(handle)[-1]
        self.assertEqual(report["llm"]["ok"], 2)
        self.assertEqual(report["llm"]["prompt_tokens"], 301)

    def test_target_date_comes_from_env_or_argv(self):
        self.minimax = FakeMiniMax()
        other = (NOW.date() - lore.timedelta(days=3)).isoformat()
        with mock.patch.object(lore, "_collect_patches", return_value=patch_list(other, 1)), \
                mock.patch.object(fp.urllib.request, "urlopen", side_effect=self.minimax), \
                mock.patch.dict(os.environ, {"LORE_DATE": other}):
            written = fp.run_lore(self.docs, NOW, strict=True)
        self.assertEqual([os.path.basename(path) for path in written], [f"{other}.patches.json"])
        self.assertFalse(os.path.exists(lore._day_path(self.docs, NOW.date() - lore.timedelta(days=1))))
        with mock.patch.object(sys, "argv", ["fetch_papers.py", "--lore-only", "--date", "2026-12-01"]):
            self.assertEqual(fp._lore_target_date(), "2026-12-01")
        with mock.patch.object(sys, "argv", ["fetch_papers.py", "--lore-only"]), \
                mock.patch.dict(os.environ, {"LORE_DATE": ""}):
            self.assertEqual(fp._lore_target_date(), "")


if __name__ == "__main__":
    unittest.main()
