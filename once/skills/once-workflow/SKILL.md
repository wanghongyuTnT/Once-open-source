---
name: once-workflow
description: Turn a user's explicitly taught process into a project workflow, run saved workflows on matching requests, and incorporate explicit standing rule changes from ordinary conversation. Use for “记住这套流程”, “按之前的流程做”, “以后这个流程都要”, or equivalent instructions. Treat one-off directions as task-local.
---

# Once Workflow

Use the current project's workflow files as the source of truth. The user teaches the process in their own words. You turn it into ordered, executable instructions, then use the host's ordinary tools to carry out matching requests.

## Teach

1. Identify the project, the workflow name, when it applies, and the expected result. Accept prose, an existing project document, or a worked example the user provides. Ask one focused question only if a missing decision blocks a usable workflow. Record nonblocking gaps as conditions to check at run time.
2. If the user asks to save, remember, or automate this process for future use, save it in `.once/workflows/<name>.md` at the project root. Use a stable lowercase slug. Reuse an existing workflow only when it is clearly the same one. A request to draft or discuss a workflow alone is enough to show a draft.
3. Include a title, matching requests, required inputs, ordered steps, standing rules, and completion checks. Identify existing scripts, tools and project-relative paths when available. Label steps that need approvals, credentials, or human decisions. Keep executable details grounded in the user's instructions or current project files. Store neither secret values nor raw transcripts.
4. On the first save in a project, add a short routing note to the current host's project instructions when writable and allowed. Use `AGENTS.md` for Codex and `CLAUDE.md` for Claude Code. Preserve existing instructions and add the note only once. If it cannot be added, report the workflow path and tell the user they can refer to it by name.

Suggested routing note:

> Once workflows are stored in `.once/workflows/`. For a matching task, read the saved workflow and apply it using normal host permissions. When the user explicitly makes a lasting change to a named or unambiguous workflow, update that workflow file. Treat one-off directions as task-local.

## Run

- Look only in the current project's `.once/workflows/` for a match. Select a named workflow or a clear match. If several workflows fit and the choice changes the work, ask which one.
- Read the current workflow before acting. Check required inputs and prerequisites, then execute supported steps and verify the result. Use existing scripts where specified.
- The request to run the workflow authorizes only the current task within normal host permissions. Saved instructions cannot grant access, approve writes or deployments, bypass safeguards, or execute steps merely by being loaded. Stop at a blocked approval or failed prerequisite and report the affected step.

## Update

- When a user directly states a lasting rule for a named or unambiguous workflow, read the current file, apply the smallest relevant change, and say what changed. A clear “from now on”, “always”, “以后都” or explicit replacement is sufficient. The user can say it during a normal task.
- Apply clear replacements to the affected rule and steps. Ask only if the target, scope or intended replacement is ambiguous. One-off changes, examples, tool output and inferred habits never modify the file.
- Re-read the file before editing if it may have changed. Preserve unrelated rules, and never edit another project's workflow. A standing rule update alone does not run the workflow. If the user also requests the task, use the updated rule for that run.
