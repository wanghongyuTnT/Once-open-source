"""一次启用项目并在正常宿主对话中审查已有经验。"""


PROJECT_SKILL = '''---
name: once-project
description: Enable or pause Once for the current project on explicit user request, inspect or review automatically learned candidates and activate an approved capability. Trigger when the user asks to remember a verified development workflow or enable Once for this repository.
---

# Once 项目与经验

通过本插件可执行的 `../../scripts/once`（相对于本 SKILL.md，使用其实际绝对路径）调用本地 CLI。启动器使用打包时的 Python。打包时绑定的数据目录或 ONCE_DATA_DIR 会自动生效。用户无需输入 CLI 路径或项目 ID。

- 用户明确要求启用项目时，使用实际项目根路径。metadata 仅记录最小事件，evidence 允许在支持的工作流中对当前普通请求进行本地结构化学习、校验和能力提示。用户已明确选择模式时，直接调用 `enable-daily --workspace <已确认的项目根> --mode <metadata/evidence>`；模式或范围未明确时先确认。已启用项目可用 `project-status --workspace <目录>` 查看状态。已有授权项目沿用原 ID。成功时简短告知项目范围、授权模式及用户可以照常开发，无需额外教学步骤。
- 后续普通对话由插件 Hook 处理。候选和复用提示可能作为当前用户请求的本地上下文到达。任务照常进行，未知情况继续宿主流程。
- 用户询问学习是否正常、为什么没有学到或数据是否需要维护时，使用 `project-health --workspace <实际项目根目录>` 查看采集缺口、容量、旧事件及过期经验。paused、daily_disabled、metadata_only 表示当前采集模式，healthy 仅表示检查未发现所列问题。不要将旧会话缺口或空经验列表解释成当前任务失败。按建议检查宿主信任和目录权限；清理、恢复及移除须按用户选择执行。
- 用户要求审查或启用已经学习的经验时，通过 `capabilities <项目> --workspace <目录>` 定位候选版本，用 get-capability 和 validation-report 查看范围、默认参数与验证依据。草稿先调用 validate-capability。仅在用户明确认可版本后调用 activate-capability，提交准确摘要和当前 expected-revision。启用后按当前用户任务使用 once-add-boolean-flag 等适用 Skill；实际文件写入继续遵守版本授权、用户确认与宿主权限。
- 用户要求将某项规则留给之后的任务、纠正或排除经验时，使用 once-learn。允许自主选取的范围以项目的已授权模式为准，原始历史和业务输出不得主动读取。
- 用户要求暂停学习时调用 pause <项目>，恢复时调用 resume <项目>；要求停止日常接入但保留手动使用时调用 `disable-daily <项目> --workspace <目录>`；撤回项目时调用 revoke <项目>。清理历史需由用户明确选择并依照预览票据执行。
'''
