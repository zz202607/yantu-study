# 新题去重 + 「时间多」加量（2026-12-25）

## 问题

1. 每次打印「今日卷」都出现 C3-12。`plan.week_drill()` 的「新题池」= 题号范围里
   **不在错题本 attempts 表**的题；做对的新题不入错题本、也没有任何落库记录，所以
   永远留在池子最前面（A1 的 C3-12/18/19/21/22…），原型没勾完成就一直从 A1 重发。
   12-13 第 5 周任务卷做对的 24 题，12-25 又原样被挑了出来。
2. 每次题越来越少：每次核对归档把该卷的「新题」整批计入本周 `practice_sessions.attempted`
   → 周目标 20 的剩余变小 → `daily_new_quota = ceil(剩余 / 剩余天数)` 跟着变小；
   同一批 qid 还会被重复计数：12-25 三张卷 7 + 5 + 3 = 15「已做」，实际唯一新题只 7 道。
3. 一天时间多时没有「多打一些」的入口，配额把空闲时间卡死。

## 改了什么

- **schema 15 `done_questions`**（qid / first_at / last_at / times）：做对的新题落库。
  `_migrate` 从已归档 day_packs 一次性回填（role=new 且 result 为 correct/overtime；
  superseded 卷无 result 不进），真实库回填 28 题（C3-12 times=14）。
  `Store.done_questions()` / `mark_done_questions(qids, at)`（返回首次记下的 qid）。
- **`plan.week_drill`**：新题池排除 done_questions；新题用尽才回退到 active 错题本
  （原逻辑）。今天起新题从 C3-23 开始，不再有 C3-12。
- **`daypack.apply_results`**：归档时把 new 且对/超时的题记 done（错题仍入错题本，
  没做的不记）；已在 done 的重复题只进 `summary["repeat_new"]`，**不计入练习台账**：
  `attempted / correct / skipped / overtime` 只按首次新题算（`summary["counted_new"]`）；
  整张都是重复题时不新增 practice 行。
- **「时间多」加量**：`/api/print?scope=today&extra=N` 在每日配额之上再加 N 道新题
  （`briefing.day_sheet_new_count`，不受每日分钟预算或周目标已用完的限制）；
  封面任务单注明「加量 N 题（今天时间多）」；总题数仍受 TODAY_MAX_QUESTIONS=40 约束。
- **UI**：首页今日卡新增「今天时间多，想多做些：多打 5 / 10 / 20 题」三个按钮；
  打印面板「今日卷加量」下拉（今日全套 scope 生效）；核对归档 toast 显示
  「重复 N 题不重复计」（用 `summary.counted_new`）。
- **数据修复（真实库）**：先快照 `data/backups/wrongbook-20261225-before-schema15.db`，
  迁移到 schema 15，再删掉 12-25 两张重复卷多记的 practice_sessions 行
  （id 16: attempted 5、id 17: attempted 3）→ 周已做 15 → 7，今日新题配额 2 → 5。

## 验证

- pytest 454 全绿（+7）：done 记忆、重复不计（含全重复不加台账）、迁移回填
  （superseded 不算）、week_drill 跳过 done / active 兜底、`day_sheet_new_count`。
- 真实库：schema_version 15；`/api/home` 今日新题配额 5、周 7/20；
  week_drill 新题 = C3-23, C3-24, C3-26, C3-27, C3-28, C3-46 …（无 C3-12）。
- 隔离副本（`YANTU_DATA` 临时目录 + 端口 8011）实打 `scope=today&extra=5`：
  10 道新题（C3-23…C3-28 + C3-46…C3-50）、0 重复、14 页、`X-Print-Stats.extra=5`；
  提交归档 → `counted_new=10`、周 17/20、次日配额 1。
- CDP 无头 Edge 390×844：0 JS 异常；todayMore 5/10/20 按钮与 printExtra 下拉存在，
  `printSheetQuery("today")` 带上 `extra=10`。

## 限制 / 下一步

- 12-25 19:50 那张 2 题 open pack（C3-12、C3-18）两题都已是 done：核对时
  `counted_new=0`、toast 显示「重复 2 题不重复计」，不会再计练习量。
- 加量是把用户显式选择的量加在配额上，不改变周目标；超额后计划页会显示 ahead。
- 原型卡完成仍靠用户手勾；week_drill 按 `plan_progress` 跳过已完成原型。
