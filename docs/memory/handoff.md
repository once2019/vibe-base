# 会话交接文档（handoff.md）

> 会话收尾必写本文件（供新会话快速恢复工作；旧"上下文 70% 触发"条款不可测量，已废）。
> 新会话第一件事=读 `docs/memory/context.md` + 本文件，再查 `docs/decisions/README.md` 索引最近 3 条。
> 规则与预算见 AGENTS.md §5（交接知识/运行态分区｜≤60 行且总 ≤4000 字符｜失效运行态条目更新时清除）。

- 撰写时间：2026-12-10
- 交接原因：记忆写入协议改为指针优先 + 按节淘汰，`doctor` 新增 `memory-budget`（决策 36）

## 运行态（失效即删；每条必须带失效条件）

- 无

## 当前状态（历史见 docs/progress/ 与 docs/decisions/）

- 决策 36（记忆写入协议）已落地：已有权威版本的摘要只留指针，超预算按「已完成 → 已失效 → 摘要改指针 → 迁移 → 才压缩措辞」淘汰，context 仅在机制变化时写；`doctor` 新增 `memory-budget`（预算内报剩余额度，超了点名最大节）。回归 236 绿
- 决策 35（测试期望值不取部署事实）已落地：期望值取登记表读取函数，接线用哨兵值，自查=部署配置换哨兵跑全量仍全绿

- 决策 34（关系说明五项）已落地：跨边界改动写上游/下游/不变量/时序与归属/链路验收，触发条件五条任一命中；挂设计文档与派工单 `task new --relations`，未命中不渲染。已有关系条款改为指向本条；决策 33 数据流条款加追记。回归 234 绿
- storyboard-maker 已推送（`d59d01bf`，远端原为空库，建 `master` 并设 upstream）；决策 34 摘樱桃同步 `c4f8cf79`，新增 `tests/test_foreman_relations_section.py`；magpie 库未同步

- 决策 33（设计依据先观测与提示词行为准入）已落地：现有代码行为纳入最小观测，方案依据附证据，防御性分支须真实路径，提示词按行为验收；派发前读 brief、记忆写后核 diff；回归 233 绿。storyboard/lib 尚未同步，同步时摘樱桃不整覆盖。竣工单 `docs/progress/2026-11-29-设计依据先观测与提示词行为准入.md`
- 技能包 `skills/vibe-base` 1.2.0：骨架 17 文件（AGENTS.md + 15 docs + `scripts/foreman.py`），回归 233 项
- 奥卡姆剃刀与第一性原理均在 §3 一行，判据见 AGENTS.md；决策 21/22，适用边界由决策 33 扩展
- `reject`：review/merge_ready/failed 都能打回，`--note` 必填（`--body` 别名），原文进日志
- 「foreman 正本在上游」经裁决不进技能正本（项目侧 AGENTS.md 不该知道技能的存在）；storyboard 保留自己的那份
- worktree 自举已落地（config `worktree_links`，默认空，不猜）；mutation_check 经复核不做（留证已由 DONE 承担，变异点发现归 mutator）
- 控制面：doctor 18 项（含 `decisions-index`、`orchestration-reconcile`、`resource-leaks`、`quality-tools`）
- 编码纪律细则 `coding-discipline.md`：三段顺序、单会话审查、方案依据、防御性分支、提示词行为验收等，完整清单见 §3 指针行
- `events` 三条输出路径末尾重申 `waiting_human` 与未关 gate，`waiting_answer` 不算
- worker 挂起根因：读裁决后产出无工具调用的消息=回合结束；worker_prompt 已钉死「唯一正确行为是继续实现」
- 换树重派时派工单自动加「上一 attempt 的成果不在你这棵树里」节，点名旧分支与 cherry-pick
- 未完成清单：见 `docs/progress/2026-11-19-会话收口-worker挂起与规则减法.md` 的遗留问题节（doctor 质量工具检查会撒谎、技能仓无 ruff 门禁、两条剃刀减法未动）

## 关键决策引用

- [关系说明五项与挂载点](../decisions/2026-12-04-关系说明五项与挂载点.md)｜跨边界改动、设计文档或派工单模板改动前必读

- [设计依据先观测与提示词行为准入](../decisions/2026-11-29-设计依据先观测与提示词行为准入.md)｜改 §3 第一性原理、提示词或记忆写入前必读
- [吸收 ub-mode 编码纪律](../decisions/2026-11-15-adopt-ub-mode-coding-discipline.md)｜改 §3 或 coding-discipline 前必读
- [单技能融合执行编排](../decisions/2026-11-13-单技能融合执行编排.md)｜改编排块或 AGENTS.md 相关条文前必读
- [派发策略：批次任务 + 三道机械门槛](../decisions/2026-11-13-batch-task-and-dispatch-gates.md)｜改派工/批次逻辑前必读
- [events 不再允许连环开窗口](../decisions/2026-11-13-events-no-polling-guard.md)｜改 `events`/回合粒度前必读
- [权威文档登记表与核实门槛](../decisions/2026-10-24-权威文档登记表与核实门槛.md)｜新建权威文档前必读
