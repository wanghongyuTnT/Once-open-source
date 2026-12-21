"""宿主主动领取已到期的 Once 待办。"""


SCHEDULE_SKILL = '''---
name: once-scheduled-tasks
description: Create or review local Once scheduled tasks, claim work for the current authorized host, and report the actual result when it completes.
---

# Once 宿主待办

使用当前实际项目、已配置 Once 数据目录和自身宿主标识（codex 或 claude-code）。所有命令使用本插件的 `../../scripts/once_cli.py` 或已配置 CLI，保留 `--data-dir <目录>` 与 `--workspace <实际目录>`。

- 用户明确要求登记定时或事件任务时，调用 `schedule-create <项目> <计划ID> --workspace <目录>`，标准输入提供 host、trigger、task、ttl_seconds。trigger 为 timer（at 为带时区的时间，可选 interval_seconds）或 event。task 为 review_tasks 或 reuse_flag（后者附已确认的单键新增 request）。事件触发使用 `schedule-trigger <项目> <计划ID> --workspace <目录> --event-id <稳定事件ID>`。
- 用户查看待办时调用 `schedule-inbox <项目> --workspace <目录> --host <宿主>`。显示任务、到期时间和范围。用户选择处理后调用 `schedule-claim <项目> <任务ID> --workspace <目录> --host <宿主> --consumer-id <本次会话稳定ID>`。领取只取得短时有效的待办及回执 ticket。
- review_tasks 由宿主检查已有任务投影与待审核证据。reuse_flag 使用领取返回的实际请求、request_id、准确版本和摘要，遵循对应 Once Skill 的 plan-run、独立写入授权、用户确认及执行验证。领取本身无需也无法获得文件写入许可。
- 完成后调用 `schedule-complete <项目> <任务ID> --workspace <目录>`，JSON 输入 ticket、outcome 及成功执行的 run_id。outcome 可为 reviewed、succeeded、needs_input、no_match、failed。无法确认结果时先查原运行并按需对账，领取过期、取消或版本变化时不启动旧计划。
- `schedules` 查询计划和待办，`schedule-pause`、`schedule-resume` 使用修订号调整后续触发，`schedule-cancel` 取消一项待办。具体参数见 CLI。任何外部系统动作仍由原宿主按相应权限处理。
'''
