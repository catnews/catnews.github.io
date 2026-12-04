# CatNews

CatNews 是一个基于 GitHub Pages 的学术内容精选站点，聚焦 Linux 内核网络方向的论文与期刊研究。

## 项目目标

- 聚合 Linux 内核网络相关论文、期刊与会议研究
- 对候选内容做自动筛选、摘要生成和标签归类
- 以静态页面形式展示，低成本部署与维护

## 项目结构

```text
catnews.github.io/
├── docs/                      # 每日数据输出目录（YYYY-MM-DD.json）
│   └── .patch-summaries/      # netdev 补丁的 AI 摘要缓存与运行日志
├── config/
│   ├── AGENTS.md              # 任务与领域规则说明
│   ├── fetch_papers.py        # 论文与资讯抓取、筛选、摘要脚本，也是补丁流程的入口
│   ├── fetch_lore_patches.py  # netdev 补丁抓取与增量摘要
│   └── tests/                 # 补丁流程与 MiniMax 客户端的单元测试
├── .github/workflows/
│   ├── fetch-papers.yml       # 每日抓取论文与资讯并自动提交结果
│   └── fetch-patches.yml      # 分批抓取 netdev 补丁并自动提交结果
├── index.html                 # 前端静态页面
└── README.md
```

## 数据流

1. `fetch_papers.py` 从 arXiv / Semantic Scholar / OpenAlex / Crossref 抓取论文候选内容。
2. 对候选项执行去重、关键词打分、热点加权与领域硬门槛过滤。
3. 调用 LLM 生成中文摘要、相关性评级、标签与阅读时长。
4. 写入 `docs/YYYY-MM-DD.json` 并更新 `docs/.hashes.json`。
5. 同时输出 `docs/YYYY-MM-DD.metrics.json` 用于记录筛选质量指标。
6. `index.html` 按日期加载 JSON 并展示论文与标签统计。
7. `fetch_lore_patches.py` 从 patchwork.kernel.org 抓取 netdevbpf 补丁，调用 LLM 生成中文摘要，写入 `docs/YYYY-MM-DD.patches.json`。

## 数据来源（论文/期刊）

- `arXiv`：系统与网络方向预印本，更新快。
- `Semantic Scholar`：跨会议/期刊聚合，便于补充高相关候选。
- `OpenAlex`：学术索引数据源，覆盖期刊与会议论文。
- `Crossref`：DOI 元数据源，偏向正式发表论文（当前优先 `journal-article`）。
- `DBLP`：计算机领域高质量元数据，利于追踪系统/网络顶会论文。
- `OpenReview`：前沿论文与评审讨论入口，适合发现新机制和早期创新。

## 数据来源（技术动态）

- `LWN.net`：优先抓取免费可读的内核深度文章。
- `Cloudflare Blog`：只保留明确命中 Linux 网络、eBPF/XDP 或网络性能路径的文章。
- `Cilium Blog`：聚焦 eBPF、Cilium 数据面与容器网络内核能力。
- `Phoronix` / `Kernel Newbies`：作为低数量补充源，仍需通过领域硬门槛。

说明：资讯抓取默认开启（可通过脚本配置关闭），只做少量高质量技术动态补充，不做泛资讯聚合；主流程优先保证论文与期刊研究质量。

## 当前筛选策略（已优化）

- **领域硬门槛**：必须同时满足“内核锚点 + 网络锚点”，并排除明显非内核网络语境内容。
- **两阶段筛选**：先快速过滤再精筛，降低无关内容进入最终结果的概率。
- **标签标准化**：同义标签统一映射为规范标签，减少统计噪声。
- **输出校验**：落盘前校验必填字段、类型和枚举值，避免脏数据写入。
- **中文总结兜底**：若 LLM 返回英文、空摘要或模板化短摘要，会结合标题、标签与英文摘要生成更具体的中文说明。
- **摘要质量约束**：论文摘要要求覆盖研究问题、核心方法、实验结论、Linux 内核网络关联与阅读关注点，避免只复述标题。
- **创新评分**：基于内核关键词、创新术语与实验评估信号计算 `innovationScore`（0-10）。

## 展示策略（已优化）

- **每日内容区**：按日期展示当天论文。
- **本周精选论文区**：固定展示最近 7 天内高匹配论文，缓解论文非日更导致的空档。

## 前端安全策略（已优化）

- 使用 DOM API + `textContent` 构建动态内容，避免直接拼接外部 HTML。
- 外链统一使用 `target="_blank"` + `rel="noopener noreferrer"`。

## 输出数据格式

示例：

```json
{
  "date": "2026-04-22",
  "categories": {
    "papers": [
      {
        "title": "...",
        "url": "...",
        "summary": "...",
        "summary_en": "...",
        "source": "arXiv",
        "tags": ["eBPF", "性能"],
        "readingTime": 5,
        "relevance": "high"
      }
    ],
    "news": []
  },
  "tagStats": {
    "eBPF": 2
  }
}
```

## 自动化任务

论文和补丁由两个独立的 workflow 抓取，一个失败不会影响另一个。

### 论文与资讯：`.github/workflows/fetch-papers.yml`

- 每天 UTC `18:00`（北京时间次日 `02:00`）自动运行
- 支持手动触发 `workflow_dispatch`

### netdev 补丁：`.github/workflows/fetch-patches.yml`

- 北京时间 `12:00` 至次日 `06:00`，每 2 小时运行一次（cron `0 4-22/2 * * *`，UTC `04:00`–`22:00`）
- 支持手动触发，可指定日期（`YYYY-MM-DD`，北京时间）只重建某一天
- 采用增量方式，每次运行只做有限的一部分工作，剩下的留给下一次：
  - 已生成过的 AI 摘要按 patch id 保存在 `docs/.patch-summaries/`，之后直接复用，不重复调用 LLM
  - 每次运行最多向 LLM 发送 200 条补丁，LLM 阶段最长 20 分钟
  - 当天的补丁会提前分批生成摘要，跨天后写入日文件
  - 最近 3 天内缺失或仍缺 AI 摘要的日文件会被自动补齐
- 没有生成 AI 摘要的补丁会显示提交说明的原文摘录，并在页面上标注“AI 摘要暂缺”；下一次运行会继续重试
- 每次运行的统计（复用、新生成、失败、结转数量，以及 LLM 的失败原因和 token 用量）记录在 `docs/.patch-summaries/runs.json`
- 运行结束时无论成功与否，已完成的 AI 摘要都会被提交；MiniMax 预检失败、patchwork 没有返回数据或整次运行没有生成任何摘要时，任务会标记为失败

## 本地开发说明

### 1) 手动执行抓取

```bash
MINIMAX_API_KEY=your_key python config/fetch_papers.py
```

只抓取论文和资讯使用 `--skip-lore`，只抓取补丁使用 `--lore-only`。补丁流程可以用 `--date YYYY-MM-DD` 指定只处理某一天。

补丁流程的可调参数（环境变量）：

| 变量 | 默认值 | 含义 |
|------|--------|------|
| `LORE_MAX_PATCHES` | `200` | 每次运行最多向 LLM 发送的补丁数 |
| `LORE_TIME_BUDGET` | `1200` | 每次 LLM 阶段的时间预算（秒） |
| `LORE_BATCH_SIZE` | `6` | 每次 LLM 调用包含的补丁数 |
| `LORE_MAX_WORKERS` | `2` | 并发 LLM 调用数 |
| `LORE_DISABLE_GATE` | 未设置 | 设为 `1` 时跳过领域门槛，保留 netdevbpf 的全部补丁（定时任务使用此设置） |

各论文数据源并行运行，同一数据源内仍保留请求间隔，每个数据源在开始下一次查询前检查 5 分钟预算；补丁摘要批量请求失败时保留兜底结果，返回内容缺项时仍会逐条补试。
论文抓取前先检查 MiniMax 是否可用；批量分析缺失或摘要不合格时最多逐篇补试 8 次。只有具备可用中文 AI 摘要的论文才会发布；如果所有分析都失败，任务报错且不会覆盖已有数据。MiniMax 单次请求最多尝试两次。

### 2) 运行测试

```bash
python -m unittest discover -s config/tests
```

测试使用桩函数代替 patchwork 和 MiniMax，不需要网络和 API key。

### 3) 本地查看页面

可使用任意静态文件服务器在仓库根目录启动，例如：

```bash
python -m http.server 8000
```

然后访问 `http://localhost:8000`。

## 后续优化建议

- 增加可配置白名单/黑名单词库，支持更细粒度领域控制。
- 为 `docs` 数据增加 Schema 文件，并在 CI 中独立校验。
- 引入简单质量报表（命中率、过滤率、标签分布变化）。
