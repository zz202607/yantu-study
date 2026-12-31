# 全景版面：整体计划 + 现在的位置 + 题库覆盖（2026-12-31）

## 问题

「数据」页原来默认是统计，计划页是操作台（基线 / 复测 / 模拟 / 训练 / 打印）；
想看「整年怎么走、我现在走到哪、题库覆盖了多少」要凑好几个页面的数字，
没有一个版面能一眼建立整体感。

## 改了什么

- **`Store.covered_qids()`**：把「真正做过」的证据并成一个集合（qid → 来源）：
  已归档且未被顶替的打印卷 items、错题本 attempts、`done_questions`（做对的新题记忆）、
  `baseline_items`（2025 基线逐题）、`drill_items`（限时拆解/认题卡）、
  `review_log`、外库 `ext_questions.done_at` 非空。
  未核对（open）和被顶替（superseded）的卷不算；只入库没做过的 2026 真题不算。
- **`app/overview.py`**（只读）：`build(store, data_dir, settings, lookup, *, baseline,
  retest, reading, now)` 汇总一个 JSON：
  - `countdown`（`analytics.countdown`）、`phase`、`week`、`phase_summary`、`targets`、
    `advice` 都复用 `plan.overview`，不另算一套；
  - `phases`：五阶段时间线，每段 done / current / upcoming、天数、周题量
    （按 `weekly_hours` 用 `plan.weekly_target` 换算）；当前阶段带 week / weeks / week_start；
  - `goal`：过线算术（50 题 × 2 分 = 100 分，60 过线 = 做对 30 题，7.2 分钟/题）
    + 三档（必拿 25 @95% / 争取 18 @70% / 视情况 7 → 期望 36 题 ≈ 73 分），
    常量来自 `docs/study-plan.md` §1–2 与 `docs/exam-blueprint.md`；
  - `coverage`：索引题库 8,826 题里 `covered_total` 与占比；按族（C/Z/A/K/M）
    各自 total/covered；C1–C10 按篇 total/covered + 权重 + 必拿标记；
    案例真题按年份；外库 88（每日作业 38 + 2026 真题 50）；
  - `evidence`：卷子（已归档张数 / 题次 / 对错弃超时）、错题本（total/mastered/active/stuck）、
    复习次数与正确率、练习台账、规范伴读站数/分钟；
  - `milestones`：2025 基线（done / partial / todo）与 2024 整卷复测
    （计划日 2026-12-15：upcoming / due / overdue / done）。
- **`GET /api/overview`**：组装 `reading.overview`、2024 retest summary、baseline_view，
  调 `overview.build`。
- **前端「全景」版面**：
  - 数据页 tab 第一位新增「全景」，并把数据页默认 view 改为 `overview`
    （`state.data.view` 默认、`?tab=data` 默认、无效 view 回退，都改为 overview）；
    `?tab=data&view=overview` 可深链。
  - 首页 hero 底部新增「全景 ›」小按钮（`data-open-data="overview"`）。
  - 版面从上到下：位置 hero（倒计时 / 备考时间进度 / 现在第几周 + 本周、本阶段进度）→
    五阶段路线 → 怎么过线（三档）→ 题库覆盖（总数 + 族卡片 + 按篇进度条 + 真题年份 +
    外库）→ 学习证据 → 阶段目标（手动打勾项）→ 里程碑（去复测直达）→ 下一步（plan.advice）
    → 去计划页。
  - 按篇行点击 → `openData("standards", key)` 看该篇规范地图；
    里程碑「去复测」→ 切到计划页并滚动到 `#planRetest`；
    保存基线 / 练习记录后若正在看全景会一并刷新。
- 新增测试 `tests/test_overview.py` 12 条：covered 来源并集（open/superseded 不算、
  ext 未标结果不算）、按族/篇/年份/外库覆盖数、时间线状态与周目标按小时缩放、
  里程碑四态（done/partial/due/overdue/upcoming）、build 组合与 evidence 复习计数。

## 真实数据（2026-12-31）

- 覆盖 **132 / 8,826（2%）**：案例习题 82（浅基础 62、深基础 10、地基处理 10）、
  案例真题 50（2025 两半）；知识/模拟/外库 0。
- 学习证据：21 张卷 · 297 题次（对 225 / 错 46 / 弃 17 / 超时 9）；
  错题本 67（掌握 51 / 未掌握 16 / 顽固 2）；复习 172 次 78%；
  练习台账 160 题 / 19 次 / 361 分钟；规范伴读 19 / 67 站 · 189 分钟。
- 位置：303 天 · 基础期第 8/16 周（还剩 59 天）· 本阶段 121/160 题（76%）· 本周 0/20。
- 里程碑：2025 基线 done（38/100 · 11-02）；2024 整卷复测 overdue（已过 16 天）。

## 验证

- pytest **466 全绿**（+12）。
- `/api/overview` TestClient（副本库）200，字段齐全。
- CDP 无头 Edge 390×844 **42 项 PASS**，0 JS 异常、无横向溢出：
  深链、五阶段状态/文案、三档、覆盖数（132 / 8,826 / 82 / 50 / 62 / 273 / 10 / 227）、
  真题年份、外库、五项证据、两个里程碑、按篇点击 → 规范地图、
  去复测 → 计划页 `#planRetest`、首页「全景 ›」入口、`?tab=data` 默认全景、统计 tab 仍可用；
  截图 `overview_390.png` 检查版式；1440 桌面无溢出。
- 已重启 8000 服务并确认 `/api/overview` 200。

## 限制 / 下一步

- 覆盖只认 App 里写下的记录：纸上做过没录入的不算（如 2026 真题 50 题在外库、未做）；
  基线题只在有逐题 items 时计入（2025 两半 50 题有）。
- 「阶段目标」三项（原型卡 / 土力学 / 核心规范）仍是计划页手动打勾，0/25 等如实显示。
- 2024 复测计划日固定在 2026-12-15；做完并录入后里程碑自动变 done。
- 知识题（Z/K）和模拟题（M）目前覆盖 0，后续按强化期开始后再看覆盖增长。
