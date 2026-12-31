# 知识卷：K 答案键 + 客观判分 + 知识卷诊断（2026-12-31）

## 背景

2026 实考：知识 98/200（差 22，≈11 道多选）、案例 48/100（差 12 = 6 道题）；
两科同一年度都要过（非滚动管理），2027 两科重来。讨论里定的顺序：
**第一件 K 答案键 + 客观判分（把诊断做出来），第二件才是「知识真题 → 条文」足迹。**
数据条件：知识真题册答案页是 `1.【答案】D` / `41.【答案】AD`；知识习题 Z 同页有答案。

## 改了什么

- **`tools/extract_k_answers.py`**：OCR 231 张答案页（120 dpi，整行识别，
  缓存 `.cache/k_answers/page_*.json`，重跑 2 s）→ 解析 `n.【答案】字母` →
  `index/k_answer_keys.json`（26 张卷：2013–2025 × 2 半 + 2022 补考 2 半；
  70 题：1–40 单选 1 分、41–70 多选 2 分；每半 100 分）。
  - 缺年页按上一页前向填充；`ANS_RE` 放宽（OCR 常把 `64.【答案】` 读成
    `64.66【答案】` / `6886【答案】`）。
  - **手读修正 5 处**（对照渲染原页）：`2018-A-67=ABC`、`2019-A-34=B`（OCR 漏行）、
    `2024-P-2=D`（原书漏印答案字母，解析算得 b≥48m → (D) 48m）。
  - **4 题 exempt（不计分）**：2014-P 33/38（原书「过时不做」）、
    2018-A 31（单选印刷答案为 AB，解析自述旧规范题）、2021-P 23（原书「无选项」）。
    这两半 max_score 相应变 98/99。
  - `--report` 打印每卷 missing / 单选≠1 / 多选<2 / exempt；最终 26 卷 missing=0。
- **`app/knowledge.py`**：读答案键；`papers()`（26 卷，按年倒序、补考跟在同年后）、
  `quiz_paper(key)`（题号/题型/选项字母，**不含答案**，exempt 标记）、
  `score_paper(key, answers)` → `objective.score_objective`（单选 1 字母、多选精确集合；
  少选/多选/错选 0）→ 总分 / 单选 / 多选 / 错题列表；exempt 不进 key（不计分、不算错）；
  `PASS_PER_HALF = 60`（两半 200 分 120 过线的等值线）。
- **schema 16 `knowledge_runs`**：每次交卷一行（paper/day/score/单选/多选/answers JSON）；
  `add/list/delete_knowledge_run`；`SOURCES` 加 `quiz`。
- **API**：`GET /api/knowledge`（卷列表 + 历史）、`GET /api/knowledge/{paper}`、
  `POST /api/knowledge/score`（判分 + 落库）、`DELETE /api/knowledge/runs/{id}`、
  `POST /api/knowledge/wrongs`（错题入错题本，source=quiz，note=知识卷错题）。
- **前端（计划页「知识卷 · 第一天（专业知识）」面板）**：
  - 选卷（26 张卷下拉，默认 2025 上午卷）→ 开始 → 答题 sheet：
    题目裁图 `/api/crop?qid=K...`；A–D 选项（单选点了自动进下一题；多选可多选、选全才得分）；
    70 格进度；上一题/下一题；收起（保留作答）；交卷（未答完会确认）；
    exempt 题显示「本题不计分（原书标注过时/无选项）」。
  - 结果 sheet：总分/100、单选 x/40（分）、多选 y/60（分）、做对题数；
    「离每半 60 的等值线还差 N 分」；错题清单「你的 X · 答案 Y」；「错题入本（N 题）」。
  - 历史记录（日期 · 卷名 · 分数 · 单选/多选）可删。
  - 面板写明：多选每题 2 分、错选/少选/多选都 0 分——最大出血点。

## 验证

- pytest **479 全绿**（+9：`tests/test_knowledge.py` 9 条）——答案键读取/排序/补考题号、
  quiz 不出答案、单选/多选精确判分（部分选 0 分）、空卷 0 分、不完整键拒绝判分、
  exempt 不计分且 complete、knowledge_runs 存取删。
- OCR：231 页 ≈ 1650 s（8 s/页）；26 卷 missing 0；exempt 4。
- CDP 无头 Edge 390×844（隔离副本 8011）**25 项 PASS**：26 卷列表、开卷、
  裁图 URL、单选自动跳题、多选 AB 拼接、交卷 → 结果（8/100 属实验输入）、
  错题 62 行、错题入本 source=quiz、面板记录、exempt 提示（2014-P 第 33 题）、
  0 JS 异常、无横向溢出；截图 `k_quiz_390.png` / `k_result_390.png`。
- 真实库已迁 schema 16（`knowledge_runs` 表在）；8000 服务已重启，
  `/api/knowledge` 26 卷 complete、runs 0。

## 限制 / 下一步

- 没有 2026 知识真题卷（题库只到 2025）。
- K 题没有逐题「大类」标签 → 诊断目前只有单选/多选，没有九大类分项。
- 2022R 知识题号 `K2022R-A-1` 在 `catalog.describe` 的 `EXAM_RE` 里不匹配（老限制，
  A2022R 同样）→ 错题本里章节显示为空；不影响答题/判分。
- **下一步（第二件）**：知识真题 → 规范条文足迹（同案例 `exam_refs`），
  OCR 行文本已在 `.cache/k_answers/` 里，可直接 `answer_ocr.extract_citations`。
- 知识错题进错题本后走原有复习排期（K 族无答案遮罩需求——答案在书后单独页）。
