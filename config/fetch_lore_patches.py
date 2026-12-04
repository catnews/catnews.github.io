#!/usr/bin/env python3
"""Incremental netdev + BPF patch feed from patchwork.kernel.org with LLM summaries.

Source: patchwork.kernel.org, project link_name "netdevbpf" (Netdev + BPF).
`?project_id=<int>` silently falls back to another project for unknown ids,
so the reliable query is `?project=<link_name>`.

The pipeline is built to run many times a day with a small per-run budget:

1. Walk the newest-first patchwork list once and bucket entries by Beijing
   calendar day: submissions still in review per day, plus the rolling
   window of accepted ("merged") patches per day.
2. Reuse every AI summary already stored under docs/.patch-summaries/ (keyed
   by patchwork patch id). Only patches without a stored summary are sent to
   the LLM, highest priority first, until the per-run budget is exhausted.
   Whatever is left over is picked up by the next run.
3. Write docs/<YYYY-MM-DD>.patches.json for yesterday and for recent days
   that are missing or still incomplete. Patches whose AI summary is not
   available yet carry an excerpt of the commit message and
   summarySource="excerpt", so filler text is never shown as a real summary.

This module is imported by fetch_papers.py, which injects the MiniMax client
(`call_minimax_fn`) and the optional domain-gate functions.
"""
import json
import os
import re
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

PATCHWORK_API = "https://patchwork.kernel.org/api/patches/"
NETDEV_PROJECT = "netdevbpf"
HTTP_USER_AGENT = "CatNews-Fetcher/2.0 (https://github.com/catnews/catnews.github.io)"
LIST_PER_PAGE = 100
MAX_LIST_PAGES = 20
STATE_MERGED = "accepted"
STATE_IN_REVIEW_STATES = {"new", "changes-requested", "superseded", "rfc"}
MERGED_WINDOW_DAYS = 5
BACKFILL_DAYS = 3
BATCH_SIZE = 6
SINGLE_MAX_TOKENS = 700
MAX_WORKERS = 2
DETAIL_WORKERS = 4
LLM_TIMEOUT = 120
LLM_TEMPERATURE = 0.3
LLM_TIME_BUDGET = 1200
LLM_MAX_PATCHES = 200
BATCH_FAILURE_LIMIT = 3
MIN_SUMMARY_CHARS = 40
MAX_SUMMARY_CHARS = 800
EXCERPT_CHARS = 400
SUMMARY_DIR = ".patch-summaries"
SUMMARY_RETENTION_DAYS = 10
RUN_LOG_FILE = "runs.json"
RUN_LOG_KEEP = 200
BEIJING_TZ = timezone(timedelta(hours=8))

ALLOWED_TAGS = (
    "eBPF", "XDP", "TCP/IP", "Socket", "Netfilter", "路由", "网桥", "驱动",
    "包处理", "虚拟化", "性能", "容器网络", "Linux内核网络",
)

_TAG_HINTS = {
    "ebpf": "eBPF", "bpf": "eBPF",
    "xdp": "XDP", "af_xdp": "XDP",
    "tcp": "TCP/IP", "udp": "TCP/IP", "ip": "TCP/IP", "ipv6": "TCP/IP",
    "socket": "Socket",
    "netfilter": "Netfilter", "nftables": "Netfilter", "iptables": "Netfilter",
    "conntrack": "Netfilter",
    "routing": "路由", "route": "路由", "forwarding": "路由", "fib": "路由",
    "bridge": "网桥", "vlan": "网桥",
    "driver": "驱动", "drv": "驱动", "nic": "驱动",
    "packet": "包处理", "skb": "包处理", "softnet": "包处理",
    "virtio": "虚拟化", "vhost": "虚拟化",
    "performance": "性能", "latency": "性能", "throughput": "性能",
    "qdisc": "性能",
    "netns": "容器网络", "veth": "容器网络", "cni": "容器网络",
}


def _tag_pattern(keyword):
    if re.fullmatch(r"[a-z0-9]+", keyword):
        return re.compile(rf"(?<![a-z0-9]){re.escape(keyword)}(?![a-z0-9])")
    return re.compile(re.escape(keyword))


_TAG_PATTERNS = [(_tag_pattern(keyword), tag) for keyword, tag in _TAG_HINTS.items()]
_TAG_BY_LOWER = {tag.lower(): tag for tag in ALLOWED_TAGS}
_FILLER_RE = re.compile(r"主要围绕|进行调整|实现与优化|建议重点关注|阅读时应重点核对|归入")
_LEGACY_TEMPLATE_RE = re.compile(r"主要围绕“|主要围绕相关实现做调整|主要调整 Linux 内核网络相关实现")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_JSON_SPAN_RE = re.compile(r"[\[{].*[\]}]", re.S)
_INDEX_KEYS = ("index", "idx", "patch_index", "number", "no", "n", "#")
_DIFFSTAT_RE = re.compile(
    r"^\s*\S+\s+\|\s*\d+|^\s*\d+ files? changed(,|$)|^\s*(create|delete|rename|mode change)\s+mode\s")


def _env_int(name, default):
    try:
        return max(1, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


def _settings():
    return {
        "batch_size": _env_int("LORE_BATCH_SIZE", BATCH_SIZE),
        "workers": _env_int("LORE_MAX_WORKERS", MAX_WORKERS),
        "time_budget": _env_int("LORE_TIME_BUDGET", LLM_TIME_BUDGET),
        "max_patches": _env_int("LORE_MAX_PATCHES", LLM_MAX_PATCHES),
        "disable_gate": os.environ.get("LORE_DISABLE_GATE", "").lower() in ("1", "true", "yes"),
    }


def _beijing_now(now):
    """Accept the Beijing wall-clock time used by fetch_papers.py (a UTC
    datetime shifted by +8h) and label it with the Beijing offset."""
    if now is None:
        return datetime.now(BEIJING_TZ)
    if now.utcoffset() == timedelta(hours=8):
        return now
    return now.replace(tzinfo=BEIJING_TZ)


def _utc_boundary(day):
    """Midnight of a Beijing day, formatted like a patchwork 'date' (UTC)."""
    start = datetime(day.year, day.month, day.day, tzinfo=BEIJING_TZ)
    return start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def _previous_days(day, start, count):
    return [day - timedelta(days=offset) for offset in range(start, start + count)]


def _try_json(text):
    try:
        return json.loads(text)
    except ValueError:
        return None


def _http_get_json(url, timeout=60, retries=3):
    last_err = None
    attempts = 0
    for attempt in range(1, retries + 1):
        attempts = attempt
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": HTTP_USER_AGENT,
                "Accept": "application/json",
            })
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as e:
            last_err = f"HTTP {e.code} {e.reason}"
            if 400 <= e.code < 500 and e.code != 429:
                break
            pause = (15 + 10 * attempt) if e.code == 429 else (3 + 3 * attempt)
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
            pause = 3 + 3 * attempt
        if attempt < retries:
            time.sleep(pause)
    print(f"  [lore] GET {url} failed after {attempts} attempts: {last_err}", flush=True)
    return None


def _fetch_paginated(url_base, max_pages, stop_date_utc=None):
    """Walk a patchwork list newest-first. Returns (entries, hit_page_cap,
    walk_failed); `walk_failed` means a page could not be read, so the
    result may be missing patches."""
    out = []
    for page in range(1, max_pages + 1):
        sep = "&" if "?" in url_base else "?"
        data = _http_get_json(f"{url_base}{sep}per_page={LIST_PER_PAGE}&page={page}")
        if data is None or not isinstance(data, list):
            return out, False, True
        if not data:
            return out, False, False
        out.extend(data)
        if page == max_pages:
            return out, True, False
        if stop_date_utc:
            last_date = str(data[-1].get("date") or "")[:19]
            if last_date and last_date < stop_date_utc:
                break
        time.sleep(0.5)
    return out, False, False


def fetch_in_review_submissions(stop_date_utc=None):
    """Recent submissions across all states, sorted by date descending."""
    return _fetch_paginated(f"{PATCHWORK_API}?project={NETDEV_PROJECT}&order=-date",
                            MAX_LIST_PAGES, stop_date_utc=stop_date_utc)


def fetch_accepted_merges(stop_date_utc=None):
    """Recent accepted patches (treated as merged), sorted by date descending."""
    return _fetch_paginated(
        f"{PATCHWORK_API}?project={NETDEV_PROJECT}&state={STATE_MERGED}&order=-date",
        MAX_LIST_PAGES, stop_date_utc=stop_date_utc)


def _beijing_day(date_str):
    """Beijing calendar day of a patchwork 'date' (naive UTC), or None."""
    if not isinstance(date_str, str) or len(date_str) < 19:
        return None
    try:
        parsed = datetime.strptime(date_str[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc).astimezone(BEIJING_TZ).strftime("%Y-%m-%d")


def _is_rfc(p):
    tags = p.get("tags") or {}
    if isinstance(tags, dict) and any("rfc" in str(k).lower() for k in tags.keys()):
        return True
    if re.match(r"^\s*\[RFC\b", p.get("name") or "", re.IGNORECASE):
        return True
    return any("rfc" in str(prefix).lower() for prefix in (p.get("prefixes") or []))


def _has_series_marker(p):
    return any(re.match(r"^\d+/\d+$", str(pfx).strip()) for pfx in (p.get("prefixes") or []))


def _is_in_review_state(p):
    return (p.get("state") or "") in STATE_IN_REVIEW_STATES


def _normalize_patch(p):
    """Flatten a patchwork patch dict for downstream processing."""
    prefixes = p.get("prefixes") or []
    submitter = p.get("submitter") or {}
    return {
        "id": p.get("id"),
        "title": p.get("name") or "",
        "url": p.get("list_archive_url") or p.get("web_url"),
        "patchworkUrl": p.get("web_url"),
        "mbox": p.get("mbox"),
        "hash": p.get("hash"),
        "commitRef": p.get("commit_ref"),
        "version": ",".join(prefixes),
        "prefixes": prefixes,
        "isRfc": _is_rfc(p),
        "isSeries": _has_series_marker(p),
        "state": p.get("state"),
        "submitter": submitter.get("name") or submitter.get("email") or "",
        "date": p.get("date"),
        "raw": p,
    }


def _load_patch_detail(patch):
    """Fetch the patch detail (commit message and diff) unless the list
    payload already carries it."""
    raw = patch.get("raw") or {}
    if raw.get("content") or raw.get("diff") or not patch.get("id"):
        return raw
    detail = _http_get_json(f"{PATCHWORK_API}{patch['id']}/")
    if isinstance(detail, dict):
        patch["raw"] = detail
        return detail
    return raw


def _load_details(patches):
    if not patches:
        return
    with ThreadPoolExecutor(max_workers=DETAIL_WORKERS) as executor:
        for patch, error in zip(patches, executor.map(_safe_load_detail, patches)):
            if error:
                print(f"  [lore] detail fetch failed for {patch.get('id')}: {error}", flush=True)


def _safe_load_detail(patch):
    try:
        _load_patch_detail(patch)
    except Exception as e:
        return e
    return None


def passes_domain(patch, gate_fn, excluded_fn):
    """Run the domain gate on title + text; returns (passed, reason)."""
    text = f"{patch.get('title', '')} {patch.get('summary', '')}".strip()
    if not text:
        return False, "empty-text"
    try:
        excluded, reason = excluded_fn(text)
        if excluded:
            return False, reason or "hard-excluded"
        passed, reason = gate_fn(patch.get("title", ""), text, source="lore.kernel.org")
    except TypeError:
        excluded = bool(excluded_fn(text))
        if excluded:
            return False, "hard-excluded"
        passed = bool(gate_fn(patch.get("title", ""), text, source="lore.kernel.org"))
        reason = ""
    if not passed:
        return False, reason or "gate-failed"
    return True, ""


def _is_store_entry(entry):
    return (isinstance(entry, dict) and isinstance(entry.get("s"), str)
            and len(entry["s"]) >= MIN_SUMMARY_CHARS and isinstance(entry.get("t"), list)
            and isinstance(entry.get("r"), str) and isinstance(entry.get("d"), str))


class SummaryStore:
    """AI summaries keyed by patch id, sharded by the day they were created."""

    def __init__(self):
        self._entries = {}

    def __len__(self):
        return len(self._entries)

    @classmethod
    def load(cls, docs_dir, today):
        store = cls()
        keep_from = (today - timedelta(days=SUMMARY_RETENTION_DAYS)).isoformat()
        for name in sorted(os.listdir(store.folder(docs_dir))) if os.path.isdir(store.folder(docs_dir)) else []:
            if not name.endswith(".json") or name == RUN_LOG_FILE or name[:10] < keep_from:
                continue
            try:
                with open(os.path.join(store.folder(docs_dir), name), encoding="utf-8") as handle:
                    data = json.load(handle)
            except (OSError, ValueError) as e:
                print(f"  [lore] skipping unreadable summary shard {name}: {e}", flush=True)
                continue
            if isinstance(data, dict):
                store._entries.update({str(pid): entry for pid, entry in data.items()
                                       if _is_store_entry(entry)})
        return store

    @staticmethod
    def folder(docs_dir):
        return os.path.join(docs_dir, SUMMARY_DIR)

    def get(self, patch_id):
        return self._entries.get(str(patch_id))

    def put(self, patch_id, parsed, day):
        self._entries[str(patch_id)] = {
            "s": parsed["summary"],
            "t": parsed["tags"],
            "r": parsed["relevance"],
            "m": parsed["readingTime"],
            "d": day.isoformat(),
        }

    def save(self, docs_dir, day):
        """Persist the entries created on `day` (a checkpoint after each batch)."""
        shard = {pid: entry for pid, entry in self._entries.items() if entry["d"] == day.isoformat()}
        path = os.path.join(self.folder(docs_dir), f"{day.isoformat()}.json")
        _atomic_write_json(path, shard)

    def prune(self, docs_dir, today):
        """Delete shard files older than the retention window."""
        keep_from = (today - timedelta(days=SUMMARY_RETENTION_DAYS)).isoformat()
        folder = self.folder(docs_dir)
        if not os.path.isdir(folder):
            return
        for name in os.listdir(folder):
            if name.endswith(".json") and name != RUN_LOG_FILE and name[:10] < keep_from:
                os.remove(os.path.join(folder, name))


def _atomic_write_json(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


def _is_valid_summary(text):
    if not isinstance(text, str):
        return False
    summary = text.strip()
    if not MIN_SUMMARY_CHARS <= len(summary) <= MAX_SUMMARY_CHARS:
        return False
    if summary.startswith("《") or _FILLER_RE.search(summary):
        return False
    return len(_CJK_RE.findall(summary)) >= 10


def _scan_json_objects(text):
    """Collect the complete JSON objects that sit directly inside a
    top-level array, so a response cut off mid-array still yields the items
    finished before the cut."""
    out = []
    stack = []
    element_start = 0
    element_depth = 0
    in_string = False
    escaped = False
    for i, ch in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "{[":
            if not stack or (len(stack) == 1 and stack[0] == "[" and ch == "{"):
                element_start = i
                element_depth = len(stack) + 1
            stack.append(ch)
        elif stack and ch in "}]":
            if ch != ("}" if stack[-1] == "{" else "]"):
                stack.clear()
                continue
            stack.pop()
            if ch == "}" and len(stack) + 1 == element_depth:
                value = _try_json(text[element_start:i + 1])
                if isinstance(value, dict):
                    out.append(value)
    return out


def extract_json_items(text):
    """Extract the JSON objects from a model response, tolerating prose,
    code fences and truncated output."""
    if not isinstance(text, str) or not text.strip():
        return []
    match = _JSON_SPAN_RE.search(text)
    if match:
        value = _try_json(match.group(0))
        if isinstance(value, dict):
            return [value]
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    starts = [pos for pos in (text.find("{"), text.find("[")) if pos != -1]
    if not starts:
        return []
    return _scan_json_objects(text[min(starts):])


def _index_hint(item):
    for key in _INDEX_KEYS:
        value = item.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            return value
        if isinstance(value, str) and re.fullmatch(r"\s*#?\d+\s*", value):
            return int(value.strip().lstrip("#"))
    return None


def _map_batch_items(items, batch_size):
    """Map the objects of a batch response to 1-based batch positions.

    Indexed items follow their index (0-based indexes are shifted when the
    hints show the model counted from zero); unindexed items fill the
    remaining positions in order of appearance."""
    indexed = {}
    unindexed = []
    for item in items:
        hint = _index_hint(item)
        if hint is None:
            unindexed.append(item)
        else:
            indexed.setdefault(hint, item)
    shift = 1 if 0 in indexed and batch_size not in indexed else 0
    mapped = {}
    for hint, item in indexed.items():
        position = hint + shift
        if 1 <= position <= batch_size:
            mapped.setdefault(position, item)
    free = [position for position in range(1, batch_size + 1) if position not in mapped]
    for position, item in zip(free, unindexed):
        mapped[position] = item
    return mapped


def _parse_summary_obj(obj):
    """Validate one summary object; returns None when it is unusable.
    A "none" relevance is kept as "low": patches from netdevbpf are shown
    regardless, the LLM only ranks them."""
    if not isinstance(obj, dict) or not _is_valid_summary(obj.get("summary")):
        return None
    relevance = obj.get("relevance")
    if relevance not in ("high", "medium", "low"):
        relevance = "low"
    tags = obj.get("tags")
    if isinstance(tags, str):
        tags = re.split(r"[,，、]", tags)
    if not isinstance(tags, list):
        tags = []
    tags = _dedupe(_TAG_BY_LOWER[str(tag).strip().lower()]
                   for tag in tags if str(tag).strip().lower() in _TAG_BY_LOWER)[:3]
    try:
        minutes = int(obj.get("readingTime", 3))
    except (TypeError, ValueError):
        minutes = 3
    return {
        "relevance": relevance,
        "summary": obj["summary"].strip(),
        "tags": tags,
        "readingTime": max(1, min(minutes, 30)),
    }


def _dedupe(values):
    out = []
    for value in values:
        if value not in out:
            out.append(value)
    return out


def _infer_tags_from_text(text, max_tags=3):
    lower = (text or "").lower()
    out = []
    for pattern, tag in _TAG_PATTERNS:
        if tag not in out and pattern.search(lower):
            out.append(tag)
            if len(out) >= max_tags:
                break
    return out


def _strip_title_prefix(title):
    return re.sub(r"^\s*(\[[^\]]*\]\s*)+", "", str(title or "")).strip()


def _excerpt_from_content(title, content):
    """Excerpt of the commit message: Patchwork stores the message body
    without the subject line and appends the diffstat, which is dropped."""
    text = str(content or "").replace("\r\n", "\n").strip()
    if not text:
        return ""
    lines = []
    for line in text.split("\n"):
        if _DIFFSTAT_RE.match(line):
            break
        line = line.strip()
        if line and line != _strip_title_prefix(title):
            lines.append(line)
    excerpt = " ".join(lines).strip()
    if len(excerpt) > EXCERPT_CHARS:
        excerpt = excerpt[:EXCERPT_CHARS].rstrip() + "…"
    return excerpt


def _apply_fallback(patch):
    """Present a patch whose AI summary is not available yet."""
    content = (patch.get("raw") or {}).get("content") or ""
    patch["summary"] = _excerpt_from_content(patch.get("title", ""), content)
    patch["tags"] = _infer_tags_from_text(f"{patch.get('title', '')}\n{content[:600]}")
    patch["relevance"] = "low"
    patch["readingTime"] = 3
    patch["summarySource"] = "excerpt"


PATCH_SUMMARY_PROMPT = """你是 Linux 内核网络补丁分析助手。阅读给定的 patch 标题与正文片段，
判断它是否属于 Linux 内核网络子系统（TCP/IP 协议栈 / eBPF / XDP / Netfilter /
网络驱动 / 路由网桥 / virtio-net / 网络性能优化等）。

如果属于，用 100-200 字中文总结它改动的核心点：必须具体到被修改的内核对象 /
函数 / 数据结构（如 sk_buff、napi、qdisc、conntrack、tcp_sock、virtio_net、
bpf_prog、xdp_buff 等）、改动机制（新增 / 替换 / 移除 / 优化）、要解决的问题、
对性能或正确性的影响。如果补丁正文给出测试数据、benchmark 或具体数值，必须引用。

强约束：
1. summary 严禁复述、引用或翻译 patch 标题；不要以《标题》、
   "本补丁"、"该补丁"等开头提及标题；摘要直接陈述改动的对象与机制。
2. summary 严禁空泛套话，例如"主要围绕...进行调整"、"实现与优化"、
   "建议重点关注"、"参考信息："、"归入"、"被归入"、"阅读时重点核对三点"等。
3. 如果补丁正文信息不足，必须直说"补丁正文未提供 X 信息"，禁止用模板凑字数。

如果补丁不属于 Linux 内核网络，relevance 设为 'none'。

直接输出一个 JSON 对象，不要输出思考过程、解释或 Markdown 代码块：
{"relevance": "high/medium/low/none", "summary": "中文总结，不复述标题", "tags": ["从下列标签中选 2-3 个：eBPF, XDP, TCP/IP, Socket, Netfilter, 路由, 网桥, 驱动, 包处理, 虚拟化, 性能, 容器网络, Linux内核网络"], "readingTime": 整数分钟数}"""

PATCH_BATCH_SUMMARY_PROMPT = """你是 Linux 内核网络补丁分析助手。下面给你 N 个 patch，请为每个 patch 单独生成摘要。

对每个 patch，判断是否属于 Linux 内核网络子系统（TCP/IP 协议栈 / eBPF / XDP / Netfilter / 网络驱动 / 路由网桥 / virtio-net / 网络性能优化等）。

强约束：
1. 每条 summary 必须具体到内核对象 / 函数 / 数据结构（如 sk_buff、napi、qdisc、conntrack、tcp_sock、virtio_net、bpf_prog、xdp_buff 等）、改动机制（新增 / 替换 / 移除 / 优化）、要解决的问题、对性能或正确性的影响。如果补丁正文给出测试数据、benchmark 或具体数值，必须引用。
2. summary 严禁复述、引用或翻译 patch 标题；不要以《标题》、"本补丁"、"该补丁"等开头提及标题；摘要直接陈述改动的对象与机制。
3. summary 严禁空泛套话，例如"主要围绕...进行调整"、"实现与优化"、"建议重点关注"等。
4. 如果补丁正文信息不足，必须直说"补丁正文未提供 X 信息"，禁止用模板凑字数。
5. 每条 summary 80-200 字中文。
6. 如果 patch 不属于 Linux 内核网络，relevance 设为 'none'（输出数组仍需包含该条）。
7. tags 从下列标签中选 2-3 个：eBPF, XDP, TCP/IP, Socket, Netfilter, 路由, 网桥, 驱动, 包处理, 虚拟化, 性能, 容器网络, Linux内核网络。

直接输出一个 JSON 数组（长度必须等于 N，每行一个元素，不要换行缩进），不要输出思考过程、解释或 Markdown 代码块。index 必须对应输入的 Patch #N 编号（从 1 开始）：
[{"index": 1, "relevance": "high/medium/low/none", "summary": "中文总结", "tags": ["..."], "readingTime": 3},
 {"index": 2, "relevance": "...", "summary": "...", "tags": ["..."], "readingTime": 3}]"""


def _format_patch_for_prompt(patch):
    raw = patch.get("raw") or {}
    parts = [f"标题：{patch.get('title', '')}"]
    if patch.get("version"):
        parts.append(f"前缀：[{patch['version']}]")
    content = (raw.get("content") or "").strip()
    if content:
        parts.append(f"补丁内容（前 1500 字）：\n{content[:1500]}")
    diff = (raw.get("diff") or "").strip()
    if diff:
        parts.append(f"diff（前 1200 字）：\n{diff[:1200]}")
    parts.append(f"提交者：{patch.get('submitter', '')}")
    parts.append(f"链接：{patch.get('url', '')}")
    if patch.get("commitRef"):
        parts.append(f"合并 commit：{patch['commitRef']}")
    return "\n\n".join(parts)


def _call_llm(call_minimax_fn, prompt, system_prompt, max_tokens):
    try:
        return call_minimax_fn(prompt, system_prompt, max_tokens=max_tokens,
                               timeout=LLM_TIMEOUT, temperature=LLM_TEMPERATURE)
    except Exception as e:
        print(f"  [lore] LLM call failed: {e}", flush=True)
        return None


def _summarize_batch(batch, call_minimax_fn, deadline=None):
    """Summarize one batch of (position, patch) tuples with a single LLM
    call, then retry the positions that are still missing one by one until
    `deadline` (epoch seconds) passes. Returns {position: parsed_summary}."""
    found = {}
    if len(batch) > 1:
        sections = [f"--- Patch #{position} ---\n{_format_patch_for_prompt(patch)}"
                    for position, patch in batch]
        prompt = f"共 {len(batch)} 个补丁：\n\n" + "\n\n".join(sections)
        response = _call_llm(call_minimax_fn, prompt, PATCH_BATCH_SUMMARY_PROMPT,
                             SINGLE_MAX_TOKENS * len(batch))
        mapped = _map_batch_items(extract_json_items(response), len(batch))
        for position, obj in mapped.items():
            parsed = _parse_summary_obj(obj)
            if parsed:
                found[position] = parsed
    for position, patch in batch:
        if position in found:
            continue
        if deadline and time.time() > deadline:
            break
        response = _call_llm(call_minimax_fn, _format_patch_for_prompt(patch),
                             PATCH_SUMMARY_PROMPT, SINGLE_MAX_TOKENS)
        for obj in extract_json_items(response):
            parsed = _parse_summary_obj(obj)
            if parsed:
                found[position] = parsed
                break
    for position, patch in batch:
        if position in found and not found[position]["tags"]:
            found[position]["tags"] = _infer_tags_from_text(patch.get("title", ""))
    return found


def _run_batch(batch, call_minimax_fn, deadline):
    try:
        return _summarize_batch(batch, call_minimax_fn, deadline)
    except Exception as e:
        print(f"  [lore] batch worker error: {e}", flush=True)
        return {}


def _summarize_pending(patches, call_minimax_fn, store, day, settings, checkpoint):
    """Send patches to the LLM in parallel batches until the per-run budget
    is exhausted. Returns (summarized, failed, stop_reason)."""
    size = settings["batch_size"]
    batches = [[(position, patch) for position, patch in enumerate(patches[start:start + size], 1)]
               for start in range(0, len(patches), size)]
    if not batches:
        return 0, 0, None
    workers = min(settings["workers"], len(batches))
    deadline = time.time() + settings["time_budget"]
    summarized = failed = empty_batches = 0
    stop_reason = None
    with ThreadPoolExecutor(max_workers=workers) as executor:
        for start in range(0, len(batches), workers):
            if time.time() > deadline:
                stop_reason = "time budget exhausted"
                break
            if empty_batches >= BATCH_FAILURE_LIMIT:
                stop_reason = f"{BATCH_FAILURE_LIMIT} consecutive batches without a summary"
                break
            wave = batches[start:start + workers]
            for batch, found in zip(wave, executor.map(
                    lambda batch: _run_batch(batch, call_minimax_fn, deadline), wave)):
                hits = 0
                for position, patch in batch:
                    parsed = found.get(position)
                    if parsed:
                        store.put(patch["id"], parsed, day)
                        hits += 1
                summarized += hits
                failed += len(batch) - hits
                empty_batches = 0 if hits else empty_batches + 1
            checkpoint()
    return summarized, failed, stop_reason


def _day_path(docs_dir, day):
    return os.path.join(docs_dir, f"{day.isoformat()}.patches.json")


def _entry_has_ai_summary(entry):
    if "summarySource" in entry:
        return entry["summarySource"] == "ai"
    summary = entry.get("summary") or ""
    return bool(summary) and not _LEGACY_TEMPLATE_RE.search(summary)


def _day_is_complete(docs_dir, day):
    """True when the day file exists and every entry has an AI summary."""
    path = _day_path(docs_dir, day)
    if not os.path.exists(path):
        return False
    try:
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return False
    if not isinstance(payload, dict):
        return False
    entries = (payload.get("inReview") or []) + (payload.get("merged") or [])
    return all(_entry_has_ai_summary(entry) for entry in entries)


def _decorate(patch, store):
    entry = store.get(patch.get("id"))
    if entry:
        patch["summary"] = entry["s"]
        patch["tags"] = list(entry["t"])
        patch["relevance"] = entry["r"]
        patch["readingTime"] = entry["m"]
        patch["summarySource"] = "ai"
    else:
        _apply_fallback(patch)
    patch.pop("raw", None)


def _build_day_payload(day, in_review, merged, store, now):
    for patch in in_review + merged:
        _decorate(patch, store)
    return {
        "date": day.isoformat(),
        "fetchedAt": now.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "totals": {
            "inReview": len(in_review),
            "merged": len(merged),
            "rfc": sum(1 for patch in in_review if patch.get("isRfc")),
            "aiSummaries": sum(1 for patch in in_review + merged if patch["summarySource"] == "ai"),
            "excerpts": sum(1 for patch in in_review + merged if patch["summarySource"] != "ai"),
        },
        "inReview": in_review,
        "merged": merged,
    }


def _write_day_file(docs_dir, day, payload, allow_shrink=False):
    """Write the day file when its content changed. Unless `allow_shrink` is
    set, an existing file is never replaced by one with fewer patches, which
    would otherwise wipe a day whenever the patchwork walk came back short.
    Returns the path or None."""
    path = _day_path(docs_dir, day)
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as handle:
                previous = json.load(handle)
        except (OSError, ValueError):
            previous = {}
        if isinstance(previous, dict):
            for key in ("inReview", "merged"):
                if not allow_shrink and len(payload[key]) < len(previous.get(key) or []):
                    print(f"  [lore] keeping {os.path.basename(path)}: the new list is shorter "
                          f"({len(payload['inReview'])}+{len(payload['merged'])} vs "
                          f"{len(previous.get('inReview') or [])}+{len(previous.get('merged') or [])})",
                          flush=True)
                    return None
            previous.pop("fetchedAt", None)
            current = dict(payload)
            current.pop("fetchedAt", None)
            if previous == current:
                return None
    _atomic_write_json(path, payload)
    return path


def _append_run_log(docs_dir, report):
    path = os.path.join(docs_dir, SUMMARY_DIR, RUN_LOG_FILE)
    try:
        with open(path, encoding="utf-8") as handle:
            log = json.load(handle)
        if not isinstance(log, list):
            log = []
    except (OSError, ValueError):
        log = []
    log.append(report)
    _atomic_write_json(path, log[-RUN_LOG_KEEP:])


def _remove_stale_temp_files(docs_dir):
    folder = SummaryStore.folder(docs_dir)
    if os.path.isdir(folder):
        for name in os.listdir(folder):
            if name.endswith(".tmp"):
                os.remove(os.path.join(folder, name))
    for name in os.listdir(docs_dir):
        if name.endswith(".patches.json.tmp"):
            os.remove(os.path.join(docs_dir, name))


def _preflight(call_minimax_fn, strict):
    response = _call_llm(call_minimax_fn, '仅返回 JSON：{"ok": true}', "只返回 JSON。", 200)
    if any(obj.get("ok") for obj in extract_json_items(response)):
        return True
    message = "MiniMax preflight failed; check API key, model, quota and preceding API errors"
    if strict:
        raise RuntimeError(message)
    print(f"[lore] {message}", flush=True)
    return False


def _collect_patches(earliest_day):
    """Bucket the newest patchwork entries by Beijing day. The walk goes back
    to `earliest_day` for submissions in review and to the start of the
    merged window for accepted patches. Returns (in_by_day, merged_by_day,
    walk_complete)."""
    in_by_day, merged_by_day = {}, {}
    raw_in_review, cap_in_review, failed_in_review = fetch_in_review_submissions(
        stop_date_utc=_utc_boundary(earliest_day))
    raw_merged, cap_merged, failed_merged = fetch_accepted_merges(
        stop_date_utc=_utc_boundary(earliest_day - timedelta(days=MERGED_WINDOW_DAYS)))
    if cap_in_review or cap_merged:
        print(f"  [lore] warning: list walk hit the page cap ({MAX_LIST_PAGES} pages); "
              f"older patches may be missing", flush=True)
    for patch in raw_in_review:
        if patch.get("id") and _is_in_review_state(patch):
            day = _beijing_day(patch.get("date"))
            if day:
                in_by_day.setdefault(day, []).append(patch)
    for patch in raw_merged:
        if patch.get("id") and patch.get("state") == STATE_MERGED:
            day = _beijing_day(patch.get("date"))
            if day:
                merged_by_day.setdefault(day, []).append(patch)
    return in_by_day, merged_by_day, not (failed_in_review or failed_merged)


def _day_patches(day, in_by_day, merged_by_day, today):
    """Patches shown on `day`: its in-review submissions and the accepted
    patches submitted in the window that starts MERGED_WINDOW_DAYS before
    `day` and runs up to `today`, newest first."""
    in_review = [_normalize_patch(patch) for patch in in_by_day.get(day.isoformat(), [])]
    window_start = day - timedelta(days=MERGED_WINDOW_DAYS)
    window = [today - timedelta(days=offset) for offset in range((today - window_start).days + 1)]
    merged = [_normalize_patch(patch) for window_day in window
              for patch in merged_by_day.get(window_day.isoformat(), [])]
    return in_review, merged


def _stats_delta(before, after):
    return {key: after[key] - before.get(key, 0) for key in after
            if isinstance(after[key], (int, float)) and after[key] != before.get(key, 0)}


def run(docs_dir, *, call_minimax_fn, gate_fn=None, excluded_fn=None,
        now=None, strict=False, target_date=None, stats_fn=None):
    """Run one incremental pass and return the day files written or updated.

    `now` is the Beijing wall-clock time. `target_date` (YYYY-MM-DD) rebuilds
    a single day instead of the usual yesterday/backfill selection. With
    `strict` the failures that would leave a day silently unsummarized are
    raised instead of printed.
    """
    settings = _settings()
    docs_dir = os.path.abspath(docs_dir)
    now = _beijing_now(now)
    today = now.date()
    stats_before = dict(stats_fn()) if stats_fn else {}

    if not _preflight(call_minimax_fn, strict):
        return []
    _remove_stale_temp_files(docs_dir)
    store = SummaryStore.load(docs_dir, today)

    if target_date:
        try:
            file_days = [datetime.strptime(target_date, "%Y-%m-%d").date()]
        except ValueError:
            raise ValueError(f"invalid target date {target_date!r}; expected YYYY-MM-DD") from None
        proactive_day = None
    else:
        file_days = [today - timedelta(days=1)]
        file_days += [day for day in _previous_days(today, 2, BACKFILL_DAYS)
                      if not _day_is_complete(docs_dir, day)]
        proactive_day = today
    all_days = file_days + ([proactive_day] if proactive_day else [])

    in_by_day, merged_by_day, walk_complete = _collect_patches(min(all_days))
    day_lists = {day: _day_patches(day, in_by_day, merged_by_day, today) for day in all_days}
    if not walk_complete:
        print("  [lore] warning: the patchwork list walk failed part-way; "
              "existing day files are only replaced when they grow", flush=True)
    if strict and not in_by_day and not merged_by_day:
        raise RuntimeError("patchwork returned no patches; nothing to write")
    for day in all_days:
        in_review, merged = day_lists[day]
        label = " (proactive, not written)" if day == proactive_day else ""
        print(f"[lore] {day}: in-review={len(in_review)} merged={len(merged)}{label}", flush=True)

    pending = {}
    reused = set()
    for day in all_days:
        for patches in day_lists[day]:
            for patch in patches:
                patch_id = patch["id"]
                if store.get(patch_id):
                    reused.add(patch_id)
                    continue
                in_file = day != proactive_day
                known = pending.get(patch_id)
                pending[patch_id] = (patch, in_file or bool(known and known[1]))
    pending = list(pending.values())

    if settings["disable_gate"]:
        gated = pending
    else:
        _load_details([patch for patch, _ in pending])
        gated = []
        rejected = set()
        for patch, in_file in pending:
            content = (patch.get("raw") or {}).get("content") or ""
            gate_text = f"{patch.get('title', '')}\n{content[:600]}"
            passed, reason = passes_domain({"title": patch.get("title", ""), "summary": gate_text},
                                           gate_fn, excluded_fn)
            if passed:
                gated.append((patch, in_file))
            else:
                rejected.add(patch["id"])
                print(f"  [lore] skip (gate) {patch.get('id')} reason={reason or '?'}", flush=True)
        day_lists = {day: ([patch for patch in in_review if patch["id"] not in rejected],
                           [patch for patch in merged if patch["id"] not in rejected])
                     for day, (in_review, merged) in day_lists.items()}

    selected = gated[:settings["max_patches"]]
    need_details = {patch["id"]: patch for patch, in_file in gated if in_file}
    for patch, _ in selected:
        need_details.setdefault(patch["id"], patch)
    _load_details(list(need_details.values()))
    ready = [patch for patch, _ in selected if ((patch.get("raw") or {}).get("content") or "").strip()]

    def checkpoint():
        store.save(docs_dir, today)

    summarized, failed, stop_reason = _summarize_pending(ready, call_minimax_fn, store, today,
                                                         settings, checkpoint)

    written = []
    for day in file_days:
        in_review, merged = day_lists[day]
        if not in_review and not merged and not os.path.exists(_day_path(docs_dir, day)):
            continue
        path = _write_day_file(docs_dir, day, _build_day_payload(day, in_review, merged, store, now),
                               allow_shrink=walk_complete)
        if path:
            written.append(path)
    store.prune(docs_dir, today)

    llm_stats = _stats_delta(stats_before, dict(stats_fn()) if stats_fn else {})
    report = {
        "at": now.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "days": [day.isoformat() for day in file_days],
        "patchDays": [day.isoformat() for day in all_days],
        "filesWritten": [os.path.basename(path) for path in written],
        "seen": sum(len(in_review) + len(merged) for in_review, merged in day_lists.values()),
        "reused": len(reused),
        "attempted": len(ready),
        "summarized": summarized,
        "failed": failed,
        "deferred": len(gated) - len(ready),
        "stopReason": stop_reason,
        "llm": llm_stats,
    }
    _append_run_log(docs_dir, report)
    print(f"[lore] seen={report['seen']} reused={len(reused)} summarized={summarized} "
          f"failed={failed} deferred={report['deferred']} llm={llm_stats}", flush=True)
    if stop_reason:
        print(f"[lore] stopped early: {stop_reason}; the rest is left for the next run", flush=True)
    for path in written:
        print(f"[lore] wrote {path}", flush=True)

    if strict and not walk_complete:
        raise RuntimeError("the patchwork list walk was incomplete; see the warning above")
    if strict and ready and not summarized:
        raise RuntimeError(f"LLM produced no summary for {len(ready)} patches; see the stats above")
    return written
