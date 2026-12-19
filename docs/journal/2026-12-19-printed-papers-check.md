# 已打印的卷子选着录入结果（2026-12-19）

## 问题

12-13 用打印中心的「本周任务卷」打印了 `岩土-第 5 周任务卷-20261213-130954.pdf`，
12-19 做完后没有录入入口：只有 `scope=today` 的「今日卷」会写 `day_packs`，
`scope=plan` 的周任务卷只生成 PDF、不登记；首页「今天的卷」也只认今日卷。
跨天补核对（11-20）只解决了「今日卷隔天还能核对」，没覆盖其他打印入口。

## 改了什么

- **打印即登记**：`/api/print` 对 today / plan / review / qids / filter / recent
  六种 scope 都写一条 `day_packs`（`scope`、`title`、导出文件名 `filename`、题号清单）。
  出差周包 `week` 不登记（多天分节，按天核对不适用）。
  - `plan`：全部题目 `role=new`；`today` 保持原 review/new 与冻结会话；
    `review` 与 `qids` / `filter` / `recent`：在当前开放的复习会话队列里的题标
    `review`（并挂 session_id），其余标 `new`；抓图失败的题不进清单。
  - 一天里打周任务卷不再顶掉今日卷：supersede 限定在同 `day + scope + title`。
- **旧卷自动找回**（`daypack.recover_printed`）：扫 `data/exports/岩土-*.pdf`。
  旧的今日卷按「卷名 + 文件名时间戳（±10 分钟）」认领并补写 `filename`；
  没登记的文件从 PDF 读题号——封面「结果回填」表 `qid 对□…` 或题面页眉
  `qid ∙ 来源：…`，答案页（`qid 答案 ∙`）跳过——补成未核对（open）的记录。
  进程内按（导出目录文件 stat + `day_packs` 计数/max id）记签名，`/api/home` 与
  `/api/day-packs` 调用时只在有变化才真正扫描。12-13 的周任务卷（30 题）
  在真实库上自动恢复为 open 的 plan pack（id 12）；9/10/11 号今日卷认领了文件名。
- **选卷录入**：新接口 `GET /api/day-packs`；首页「今天的卷」卡片查
  `scope IN ('today','plan')` 的最近一张 open pack，显示卷名
  （如「核对 第 5 周任务卷（30 题）」）；首页和打印面板新增「已打印的卷子」列表：
  待核对行 →「录入结果」打开原来的核对表，已归档只读；核对表对非今日卷显示
  「新题 N」而不是「今日新题」。
- **练习记在录入当天**：`apply_results` 的 `practice_sessions.day` 改为核对日期
  （`now`），不再用打印日；周任务卷 12-13 打、12-19 做完，本周计划立即计入。
  note 写 `第 5 周任务卷自动归档`。
- schema 14：`day_packs.scope`（默认 `today`）、`day_packs.filename`（默认空），幂等迁移。

## 验证

- pytest 447 条全绿（新增 8 条：scope/filename、非互踢、列表过滤、PDF 行解析、
  恢复/认领/幂等、录入日落账、sheet_items 分类）；schema_version 断言更新为 14。
- 真实库副本：恢复只新增 1 个 plan pack（30 题），旧 3 张今日卷 PDF 认领到 9/10/11；
  提交核对 `C3-12=错(calc)`、`C3-18=没做` → 29 作/28 对/1 弃/1 超时，错题入本
  source=paper，week attempted 0 → 29；`/api/print?scope=qids...` 也记录新 pack。
- 真实服务已重启并迁移（备份 `data/backups/wrongbook-20261219-200731.zip`）；
  `/api/home` open = 第 5 周任务卷（30 题）；CDP 无头 Edge 390×844 15 项 PASS：
  首页卡片 → 已打印的卷子列表（待核对 1 / 共 11）→ 核对表 30 行/错因 chips →
  打印面板入口；0 JS 异常、无横向溢出。未在真实库提交核对（等用户自己录）。

## 限制 / 下一步

- 恢复的旧卷只能把题标成 `new`（PDF 里看不出哪些是复习题）；若找回的是「复习卷」
  则做错会按新错题入本/练习计数，做对不会改复习排期。
- `filter` / `recent` 错题卷里不在今天开放复习队列的题记 `new`：标错会更新错题本，
  标对不进排期（与周任务卷既有的 new 语义一致）。
- 出差周包（`week`）不登记、不可选卷录入。
