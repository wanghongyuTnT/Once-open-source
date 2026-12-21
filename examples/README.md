# Synthetic examples

All fixtures in this directory are synthetic. They contain illustrative projects and inputs for the public runtime and tests.

- [Codex history export](history-v1.jsonl) and [Claude Code history export](claude-history-v1.jsonl) — explicit JSONL import examples.
- [Hook inputs](hook-cases.json) — event normalization and negative cases.
- [Flag lesson](flag/lesson.json) — a minimal independent example of a Boolean configuration workflow.
- [Capability example](capability.json) — an illustrative draft capability.
- [Build log](cases/build.json) and [Bug report](cases/bug.json) — structured examples for the assistance Skills.
- [Schedule input](m5-schedule.json) — a synthetic event-triggered host task.
- [Evaluation suite](pilot/flags-suite.json) — synthetic training and holdout tasks.

From the repository root:

```bash
python3 -m experiments.flag_demo
python3 -B tools/demo_m2.py
python3 -B tools/demo_m3.py
python3 -B tools/demo_m5.py
python3 -B tools/demo_assistance.py
```

When the requisite local CLIs are installed, `python3 -B tools/probe_daily.py` runs a disposable two-host integration probe on macOS with loopback model fixtures. Native host installation and actual request routing are exercised, while the model replies are predetermined.

Run `python3 -B tools/probe_procedures.py` for an isolated native integration probe of cross-host procedure learning and automatic recall. It executes synthetic project checks with fixture model replies.

Run `python3 -B tools/probe_workflows.py` for the multi-step workflow probe. Three distinct synthetic development tasks demonstrate native-host candidate submission, recall, and correction with actual project file changes and tests.
