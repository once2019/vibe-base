# 项目上下文快照（context.md）

> 规则与预算见 AGENTS.md §5（快照重写｜双预算 ≤40 行且总 ≤3000 字符｜并行会话先读最新再精确片段替换）。只记当前状态，历史见 docs/decisions/（索引 README.md）与 docs/progress/。

- 最后更新：2026-12-04（会话标识：关系说明五项与挂载点）

## 当前状态

- 回归 234 项全绿；决策 34 条（最新：跨边界改动写关系说明五项，挂设计文档与派工单 `--relations`）
- 第二轮复盘 2026-12-04：修 Ask-first 双清单、README 重复清单、§3 指针行枚举；证据链 `docs/design/2026-12-04-治理复盘-第二轮.md`
- 预算：`AGENTS.md` ≤100 行 / ≤10000 字符；`context.md` ≤40 行 / ≤3000；`handoff.md` ≤60 行 / ≤4000
- 状态机四条边都有入口；DONE/ASK 证据先落盘再迁状态，被拒收不丢原文
- `reject` 收 review/merge_ready/failed，`--body` 作别名；换树重派点名旧分支
- 大改动（`--numstat` 合计 >300 行）必须跑 crapper/dryer，结果进 DONE
- `dispatch --infra` 不占尝试配额（决策 26）；§3「不推断未登记的集合」区分契约登记与流程登记（决策 25）
- 门失败≠任务失败（决策 30）：影响面三问全否记偏差继续，举证改「记录后继续」，准入第四问问泛用性；自审分级 + 完成=目标达成+偏差留痕（决策 31）
- 噪声不堵队列（决策 29）：已收口/未知任务上的 DONE/ASK/ESCALATE 与交付后的 ASK 只记一行 + 落正文，不 fail
- 技能包只发规范（决策 28）：规范文档只写做法与判据，论据/推导/历史过程归 decisions；tests/test_skill_docs.py 机械守卫
- 守卫生命周期（决策 27，合并归一边界与降级阶梯）：准入三问 → 分档声明（归一/回喂/阻断）→ 举证义务 → 退出靠对照实验「关掉它谁会发现」
- 自审细节只归派工单一处；严重度两档。本会话细节见 `docs/progress/2026-11-19-会话收口-worker挂起与规则减法.md`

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
