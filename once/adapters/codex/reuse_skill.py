"""宿主自然复用新增布尔实验的指引。"""


REUSE_SKILL = '''---
name: once-add-boolean-flag
description: Add a new boolean experiment flag in an authorized Once project during normal development (新增布尔实验、添加实验开关). Reuse the verified method and the Once daily match context when provided. Skip changes or deletions of existing flags.
---

# Once 新增布尔实验

先从当前用户需求提取 `intent=add_boolean_flag`、`key` 和用户明确提供的布尔 `default`。使用本插件可执行的 `../../scripts/once`（相对于本 SKILL.md，使用其实际绝对路径）或已配置的 Once CLI。如果收到 Once daily capability context，核对其中已匹配的项目、请求和版本是否仍适用，使用其中 request_id 维持同一请求的幂等。否则调用 `project-status --workspace <实际目录>` 自动识别项目。调用 `discover <项目> --workspace <目录>`，把结构化请求作为 JSON 标准输入。缺省值未指定时省略字段。只有缺少关键参数时才向用户补问，不要求用户手动指定 Skill。

- `matched` 时使用返回的准确能力版本、摘要及预览。`needs_input` 时补问必要参数。`no_match`、未授权或服务不可用时，继续宿主原有工作流程。
- 用户要求执行新增时，调用 `plan-run <项目> --workspace <目录> --request-id <请求ID> --version <版本号> --digest <摘要>`，通过标准输入传入本次结构化需求。每个逻辑请求生成一个稳定 request-id，重试沿用。
- 向用户展示预览与目标文件，遵循宿主权限。如果还缺写入授权，获得用户对该项目和版本的明确许可后调用 `authorize-write <项目> <能力ID> <版本号> --workspace <目录> --digest <摘要>`。
- 获得用户对本次具体变更的确认后，调用 `confirm-run <项目> <运行ID> --workspace <目录> --digest <摘要>`。返回 confirmed 后才调用 `apply-run <项目> <运行ID> --workspace <目录>`。将验证结果回传用户。
- 版本、授权或工作区基线变化时使用新的 request-id 重新规划。遇到未知结果先查询 `run-status` 或 `reconcile-run`，重试原计划沿用原 ID。禁止绕过 Once 的拒绝理由执行旧计划。

CLI 自动使用插件配置的数据目录，可通过已配置的环境变量或显式参数覆盖。用户要求学习或纠正规则时使用 `once-learn` Skill。Once 的执行入口只处理固定注册表中的单键新增，其他业务修改交给正常宿主判断。
'''
