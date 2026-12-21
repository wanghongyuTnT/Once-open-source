"""两项首批研发辅助 Skill。"""


BUILD_SKILL = '''---
name: once-diagnose-build
description: Find the earliest verifiable failure in a user-selected build log and distinguish it from skipped or downstream stages. Use for build failure diagnosis.
---

# Once 构建诊断

只分析用户在已授权项目中选定的日志片段。将实际可观察的阶段按日志顺序整理为 events，每项包含 id、stage、result，可选 message（本次所选的脱敏单条消息）和 skipped 阶段明确的 blocked_by。

stage 取 prepare、generate、compile、link、test、package 或 other。result 取 ok、failed、skipped、running。只有日志确实从任务开始且无缺口时，将 prefix_complete 设为 true。

将 events 和 prefix_complete 作为 JSON 标准输入，使用本插件的 `../../scripts/once_cli.py` 或 Once CLI 调用 `--data-dir <已配置目录> diagnose-build <项目> --workspace <实际目录>`。

返回 identified 或 observed 时，向用户说明失败事件、阶段及尚未知的原因。observed 表示较早阶段仍可能缺失。needs_evidence 时请求缺失日志。后置 skipped、历史脚本和猜测不能作为已验证的根因，也不据此直接生成或执行修复命令。
'''


BUG_SKILL = '''---
name: once-bug-review
description: Triage a selected bug report, record a reproducible failure, and review unchanged tests and the source diff after a fix. Use for insufficient bug reports and reproducible local fixes.
---

# Once Bug 复现与验收

使用已授权项目 ID、实际工作目录及现有 Once 数据目录。仅处理用户选定的问题单。所有命令调用本插件的 `../../scripts/once_cli.py` 或已配置的 Once CLI。

1. 将 title、expected、actual、steps、revision、observed_group 放入 report，以 JSON 标准输入调用 `--data-dir <目录> bug-triage <项目> --workspace <工作区>`。对于 needs_input，只补问返回的字段。
2. ready_to_reproduce 后，使用用户授权的隔离工作区和已确认的项目测试入口，先运行复现用例及相关回归。保存实际测试集摘要、代码摘要和结构化结果。测试结果的来源应为项目检查，不能从模型回答补全。
3. 修改前调用 `bug-prepare <项目> --workspace <工作区>`，标准输入提供 report、reproduction_id、regression_ids、before。before 包含 source=project_check、suite_digest、source_digest、results，每条测试结果包含 id、outcome（passed、failed、error、skipped）和 failure（assertion_mismatch、execution_error、test_failure 或 null）。返回 reproduced 后保留 plan 与 ticket。
4. 执行经授权的修复后，用同一测试集再次运行，并审查源文件差异。调用 `bug-review <项目> --workspace <工作区>`，输入 plan、ticket、after（与 before 相同结构）及 diff（before_digest、after_digest、changed_count、reviewed）。测试未通过、测试集变化或差异未经审查均需补证据。
5. review_ready 表示本次结构化证据满足审核条件。向用户说明具体测试和修复结果，由宿主处理后续业务流程。问题单远端评论、关闭和提交使用各自已授权的操作入口。
'''
