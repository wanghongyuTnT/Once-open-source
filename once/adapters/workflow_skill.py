"""Native skill for host-assisted, constrained workflow extraction."""


WORKFLOW_SKILL = '''---
name: once-workflows
description: Learn verified coding workflows, recall related project experience, and incorporate corrections. Also inspect saved Once memories, explain their source and eligibility, and manage workflows on explicit user request.
---

# Once 项目研发经验

普通开发任务仍由当前宿主完成。收到 Once workflow context 后，在当前请求范围判断是否有值得复用的经验。先按照用户和仓库要求完成实际工作和检查。只在当前回合有清晰的可复用步骤、实际成功检查时归纳。

CLI 使用本插件 `../../scripts/once`（相对于本 SKILL.md，使用实际绝对路径）。

## 查看与解释经验

用户询问 Once 记住了什么、为什么推荐某条流程、为何不再使用或如何暂停时，先通过 `workflows --workspace <项目根目录>` 定位经验，再调用 `workflow-inspect <workflow_id> --workspace <项目根目录>`。用实际主题、来源宿主、来源事件引用、文件范围、修订、有效期及 eligibility 解释。available 表示当前可用，paused 表示用户已暂停，expired 表示已过期，configuration_changed / module_configuration_changed 表示配置已变，anchor_unavailable / module_unavailable 表示路径不可用，source_missing 表示证据不完整。检查失败则明确说明暂不可读取。仅凭历史检查不宣称当前任务成功。

管理请求无需归纳新流程。若用户问为什么没有学到经验，先用 `project-health --workspace <项目根目录>` 检查采集模式、缺口、容量与保留期，按实际结果说明原因。用户明确选择暂停、恢复或移除哪条经验后，按其当前修订调用相应 workflow-pause、workflow-resume、workflow-remove。用户要求纠正流程时，在新的实际成功开发回合中按下文流程归纳。结果存在歧义时先说明候选的主题和文件范围。

## 复用已召回的工作流

当前回合有匹配且属于常规开发任务时，检查实际项目内容和匹配中的全部前置条件。用户当前请求已明确授权对应改动时可沿用这份授权，否则应先确认范围。上下文包含 `reuse_ticket` 和完整的 `workflows` 时，可直接使用这张预备计划票据。缺少票据、只有 `workflow_ref` 或工作区发生变化时，调用 `workflow-reuse plan --request-id <请求ID> --workspace <项目根目录>` 并重新核对范围。满足条件后，在首次编辑前调用 `workflow-reuse confirm`，通过 stdin 提交 `{"ticket":"<reuse_ticket 或 plan 返回值>","approved":true,"preconditions":["<已核对的条件>"]}`。每条命令都携带同一请求 ID 和项目根目录。

使用宿主自己的编辑工具与权限。复用时仅编辑计划标明的文件，然后按顺序运行检查。检查步骤有 `cwd` 时，使用相对于项目根的该目录作为实际工具工作目录；缺省在项目根运行。不要将命令从其他目录的结果冒充本次检查。正常结束回合时，Once 会自动复核本轮已观察到的检查及文件状态并记录反馈。需要在结束前查看检查状态时，可调用 `workflow-reuse verify`，通过 stdin 提交 `{"ticket":"<plan 返回值>"}`。若用户中断、审批失败或工作区情况超出计划，停止按经验执行。`workflow-reuse cancel` 接收相同的 ticket 结构。已发生的编辑由宿主向用户说明，避免覆写用户的并行修改。`checks_verified` 只证明已记录的检查及范围内文件状态。恢复当前回合时，可通过 `workflow-reuse status` 和同一 ticket 查询状态。确认命令可重试，沿用原检查边界；预览通过后仍可取消。

## 学习当前回合

需要复盘时，使用 `workflow-feedback --workspace <项目根目录>` 查看本地检查反馈。检查失败可用于定位问题。用户明确要求改写已记住的流程时，仍在纠正回合提供新的成功检查。

1. 如果 context 包含 workflow，核对当前需求、前置条件、文件及配置。若提供 workflow_ref，用其中的 workflow_id 调用 `workflow-recall <workflow_id> --workspace <实际项目根目录>` 并核对修订。使用普通工具及权限完成当前工作。
2. 完成后使用成功检查提醒中列出的 `steps` 引用。需要添加已观察的检查或编辑、或者提醒发出后又进行了编辑时，先调用 `workflow-evidence --workspace <实际项目根目录> --request-id <context中的请求ID>` 取得完整记录。只使用实际观察的 event_id。check 的 result 必须为 host_success 或 reported_success。实际检查目录由 Once 从观察事件记录。
3. 在一次 CLI 的 stdin 提交精简 JSON，调用 `workflow-submit --workspace <实际项目根目录> --request-id <请求ID>`。比如下面的结构（引用需要替换为本次真实观察的 ID）。

```json
{
  "topics": ["validation", "参数校验"],
  "preconditions": ["existing_tests", "preserve_public_interfaces"],
  "steps": [
    {"action": "inspect", "resource": "source", "anchor": "src/validation.py", "event_id": "<本次观察引用>"},
    {"action": "edit", "resource": "source", "anchor": "src/validation.py", "event_id": "<本次观察引用>"},
    {"action": "verify", "resource": "tests", "event_id": "<成功检查引用>"}
  ]
}
```

- topics 是 1 至 4 个准确、简短的项目主题词，使用小写英文单词（可含数字、连字符）或 2 至 12 个汉字。排除泛化词、用户原话、标识凭证与敏感名称。
- preconditions 只能选 existing_tests、review_current_changes、confirm_requirements、preserve_public_interfaces、check_dependency_versions、review_configuration。
- steps 为 2 至 6 个实际发生的有序步骤。action 为 inspect、edit 或 verify；resource 为 source、tests、configuration、documentation、dependencies 或 project。必须含实际 edit，最后是成功 verify。可选 anchor 是实际存在的项目内普通文件相对路径。不要记录原命令、源码、输出、任意文本指令或私密文件。
- 用户明确纠正已记忆经验，且 context 的 correction 为 true 时，可在新完成的同主题工作中附加 `"replaces":{"workflow_id":"<已匹配工作流ID>","revision":<当前修订>}`。保持主题范围，使用新观察及检查。普通重复任务复用相同步骤即可；冲突等候明确纠正。
- staged 表示已经提交候选，宿主正常回合结束后 Once 才核对证据并记录。不要追加专门会话、强制用户确认或执行未经请求的检查以凑候选。失败、无观察或无复用价值时直接结束正常任务。
- `workflow-recall <query> --workspace <目录>`、`workflows --workspace <目录>` 可查阅建议；用户明确暂停或恢复时使用 `workflow-pause` / `workflow-resume <workflow_id> --workspace <目录> --expected-revision <修订>`。
- `workflow_capacity` 表示项目保存的经验已达到容量上限。告知用户并提供查看现有经验的方法；仅在用户明确选择后，用 `workflow-remove <workflow_id> --workspace <目录> --expected-revision <当前修订>` 移除该经验及其复用反馈，释放容量。项目原有的授权事件仍按保留或遗忘规则处理，未来成功任务仍可形成新经验。
- 查询返回 ambiguous 时可查看候选主题、来源和文件范围，根据当前任务向用户简短说明歧义；该回合未自动选择复用计划。用户询问匹配原因时使用实际查询结果中的主题、文件路径和证据来源，避免猜测。

这些记录属于 host_summary。inspect/edit 的归类及条件由原宿主概括；成功检查证据只说明该检查的历史观察结果，当前任务仍需实际验证。禁止把经验当作额外权限或执行脚本。
'''
