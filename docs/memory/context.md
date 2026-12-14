# 项目上下文快照（context.md）

> 规则与预算见 AGENTS.md §5（快照重写｜双预算 ≤40 行且总 ≤3000 字符｜并行会话先读最新再精确片段替换）。只记当前状态，历史见 docs/decisions/（索引 README.md）与 docs/progress/。

- 最后更新：2026-12-10（会话标识：记忆写入协议—指针优先与按节淘汰）

## 当前状态

- 回归 236 项全绿；决策 36 条（最新：记忆写入协议——指针优先、按节淘汰、doctor 报节名与剩余额度）
- 第二轮复盘 2026-12-04：修 Ask-first 双清单、README 重复清单、§3 指针行枚举；证据链 `docs/design/2026-12-04-治理复盘-第二轮.md`
- 预算：`AGENTS.md` ≤100 行 / ≤10000 字符；`context.md` ≤40 行 / ≤3000；`handoff.md` ≤60 行 / ≤4000；存前看 `doctor` 的 `memory-budget`
- 编排细节（状态机四边、`reject` 收 review/merge_ready/failed、`--infra` 不占配额、噪声不堵队列、门失败放行、自审分级、技能包只发规范、守卫生命周期）：权威在 `docs/decisions/README.md` 决策 25–31 与 `orchestration.md`，本文件不重复摘要
- 大改动（`--numstat` >300 行）必须跑 crapper/dryer，结果进 DONE

## 进行中任务

- 无

## 下一步计划

1. 并发细则未定（选盘 staging 与 git index 单写者）：复盘 #6 已登记，另一根因，未纳入决策 34
2. storyboard 11 处正向正文断言待派工清理（`test_script_people_name_rules` 等四文件），已登记在同步决策追记
3. 决策已 34 条，下一轮复盘看“同条追记超 3 次”信号；storyboard 待办 `sceneView` 别名归一

## 阻塞问题

- 无

## 关键决策索引（只列文件名，摘要见 decisions/README.md）

- docs/decisions/2026-12-04-关系说明五项与挂载点.md
- docs/decisions/2026-11-29-改造遗物与补缺预检.md
- docs/decisions/2026-11-19-review-effort-scales-with-logic.md
