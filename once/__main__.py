"""原 Agent 可通过命令行使用的本地 Once 入口。"""

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import subprocess
import sys
import time

from once.adapters.history import import_history
from once.adapters.codex.plugin import build_marketplace, build_plugin
from once.adapters.claude.plugin import build_plugin as build_claude_plugin
from once.adapters.claude.plugin import build_marketplace as build_claude_marketplace
from once.adapters.installation import build_daily_bundle
from once.adapters.packaging import PLUGIN_VERSION
from once.adapters.lifecycle import NativePlugin, default_data_directory, lifecycle_guidance, prepared_bundle, select_host
from once.adapters.runtime import data_directory
from once.assistance.service import AssistanceService
from once.console.server import serve_console
from once.console.service import ConsoleService
from once.learning.tasks import TaskRepository
from once.learning.extract import LearningService
from once.learning.teaching import TeachingService
from once.registry.capabilities import CapabilityRegistry, bound_policy
from once.registry.corrections import CorrectionService
from once.registry.publication import PublicationService
from once.domain.canonical import strict_loads
from once.domain.events import HOSTS
from once.bridge.execution import ExecutionService
from once.bridge.reuse import ReuseService
from once.evaluation.pilot import PilotExperiment, load_json
from once.evaluation.personal_pilot import summarize as summarize_personal_pilot
from once.evaluation.workflow_pilot import report as workflow_pilot_report
from once.evaluation.workflow_pilot import prepare as prepare_workflow_pilot
from once.evaluation.workflow_receipts import WorkflowReceipts
from once.scheduler.service import SchedulerService
from once.procedures.service import ProcedureService
from once.procedures.workflows import WorkflowService
from once.procedures.commands import KINDS
from once.store import EventStore, StoreUnavailable
from once.store.health import project_health
from once.store.backup import backup_data, restore_data
from once.store.evidence import EvidenceStore
from once.store.maintenance import MaintenanceService
from once.store.queue import EventQueue


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="once")
    parser.add_argument("--version", action="version", version=f"%(prog)s {PLUGIN_VERSION}")
    parser.add_argument("--data-dir", help="Once 本地数据目录，缺省使用插件配置或环境变量")
    commands = parser.add_subparsers(dest="command", required=True)
    authorize = commands.add_parser("authorize")
    authorize.add_argument("project")
    authorize.add_argument("--scope", required=True)
    authorize.add_argument("--mode", choices=("metadata", "evidence"), default="metadata")
    authorize.add_argument("--daily", action="store_true", help="明确开启此项目的日常宿主接入")
    current = commands.add_parser("project-status")
    current.add_argument("--workspace", default=".")
    commands.add_parser("project-health").add_argument("--workspace", default=".")
    enable_daily = commands.add_parser("enable-daily")
    enable_daily.add_argument("--workspace", required=True)
    enable_daily.add_argument("--mode", choices=("metadata", "evidence"), required=True)
    disable_daily = commands.add_parser("disable-daily")
    disable_daily.add_argument("project")
    disable_daily.add_argument("--workspace", required=True)
    for name in ("workflow-evidence", "workflow-submit", "workflow-recall", "workflows", "workflow-pause", "workflow-resume", "workflow-remove", "workflow-inspect"):
        workflow = commands.add_parser(name)
        workflow.add_argument("--workspace", default=".")
        if name in ("workflow-evidence", "workflow-submit"):
            workflow.add_argument("--request-id", required=True)
        elif name == "workflow-recall":
            workflow.add_argument("query")
            workflow.add_argument("--semantic", action="store_true", help="启用内置中英文概念词表")
        elif name in ("workflow-pause", "workflow-resume", "workflow-remove"):
            workflow.add_argument("workflow_id")
            workflow.add_argument("--expected-revision", required=True, type=int)
        elif name == "workflow-inspect":
            workflow.add_argument("workflow_id")
    guarded = commands.add_parser("workflow-reuse")
    guarded.add_argument("action", choices=("plan", "confirm", "verify", "cancel", "status"))
    guarded.add_argument("--workspace", default=".")
    guarded.add_argument("--request-id", required=True)
    for name in ("workflow-feedback", "workflow-export", "workflow-import", "workflow-drafts"):
        commands.add_parser(name).add_argument("--workspace", default=".")
    recall = commands.add_parser("recall")
    recall.add_argument("query")
    recall.add_argument("--workspace", default=".")
    procedures = commands.add_parser("procedures")
    procedures.add_argument("--workspace", default=".")
    for name in ("procedure-pause", "procedure-resume"):
        procedure = commands.add_parser(name)
        procedure.add_argument("kind", choices=KINDS)
        procedure.add_argument("--workspace", default=".")
        procedure.add_argument("--expected-revision", required=True, type=int)
    for name in ("pause", "resume", "revoke", "events", "gaps", "tasks", "evidence-list", "prune-evidence"):
        commands.add_parser(name).add_argument("project")
    drain = commands.add_parser("drain")
    drain.add_argument("--limit", type=int, default=100)
    worker = commands.add_parser("worker")
    worker.add_argument("--interval", type=float, default=0.25)
    commands.add_parser("schedule-tick")
    scheduler = commands.add_parser("schedule-worker")
    scheduler.add_argument("--interval", type=float, default=1)
    for name in ("schedule-create", "schedule-trigger", "schedule-pause", "schedule-resume", "schedules",
                 "schedule-inbox", "schedule-claim", "schedule-complete", "schedule-cancel"):
        schedule = commands.add_parser(name)
        schedule.add_argument("project")
        schedule.add_argument("--workspace", required=True)
        if name in ("schedule-create", "schedule-trigger", "schedule-pause", "schedule-resume"):
            schedule.add_argument("schedule")
        if name in ("schedule-pause", "schedule-resume"):
            schedule.add_argument("--expected-revision", type=int, required=True)
        if name == "schedule-trigger":
            schedule.add_argument("--event-id", required=True)
        if name in ("schedule-claim", "schedule-complete", "schedule-cancel"):
            schedule.add_argument("scheduled_task")
        if name in ("schedule-claim", "schedule-inbox"):
            schedule.add_argument("--host", choices=HOSTS, required=True)
        if name == "schedule-claim":
            schedule.add_argument("--consumer-id", required=True)
            schedule.add_argument("--lease-seconds", type=int, default=300)
    for name in ("retention-prune", "cleanup-project", "forget-preview", "forget-project"):
        maintenance = commands.add_parser(name)
        maintenance.add_argument("project")
        maintenance.add_argument("--workspace", required=True)
        if name == "retention-prune":
            maintenance.add_argument("--days", type=int, default=30)
        if name == "forget-project":
            maintenance.add_argument("--ticket", required=True)
    history = commands.add_parser("import-history")
    history.add_argument("project")
    history.add_argument("file")
    history.add_argument("--workspace", required=True)
    evidence = commands.add_parser("evidence-add")
    evidence.add_argument("project")
    evidence.add_argument("event")
    evidence.add_argument("kind")
    evidence.add_argument("--workspace", required=True)
    evidence.add_argument("--provenance", choices=("user", "selected_export"), default="user")
    for name in ("learn-prepare", "learn-propose", "learn-submit"):
        learning = commands.add_parser(name)
        learning.add_argument("project")
        learning.add_argument("task")
        learning.add_argument("--workspace", required=True)
    for name in ("teach-prepare", "teach-submit"):
        teaching = commands.add_parser(name)
        teaching.add_argument("project")
        teaching.add_argument("event")
        teaching.add_argument("--workspace", required=True)
    for name in ("diagnose-build", "bug-triage", "bug-prepare", "bug-review"):
        assistance = commands.add_parser(name)
        assistance.add_argument("project")
        assistance.add_argument("--workspace", required=True)
    capabilities = commands.add_parser("capabilities")
    capabilities.add_argument("project")
    capabilities.add_argument("--workspace", required=True)
    discover = commands.add_parser("discover")
    discover.add_argument("project")
    discover.add_argument("--workspace", required=True)
    corrections = commands.add_parser("corrections")
    corrections.add_argument("project")
    corrections.add_argument("--workspace", required=True)
    for name in ("get-capability", "export-capability", "validate-capability", "validation-report", "activate-capability",
                 "capability-preview", "rollback-capability", "pause-capability", "authorize-write", "revoke-write",
                 "correction-prepare", "correction-submit"):
        capability = commands.add_parser(name)
        capability.add_argument("project")
        capability.add_argument("capability")
        capability.add_argument("version", type=int)
        capability.add_argument("--workspace", required=True)
        if name == "export-capability":
            capability.add_argument("output")
        if name == "validate-capability":
            capability.add_argument("--package")
        if name in ("activate-capability", "capability-preview", "rollback-capability", "authorize-write"):
            capability.add_argument("--digest", required=True)
        if name in ("activate-capability", "rollback-capability", "pause-capability"):
            capability.add_argument("--expected-revision", type=int, required=True)
        if name in ("correction-prepare", "correction-submit"):
            capability.add_argument("event")
    plan = commands.add_parser("plan-run")
    plan.add_argument("project")
    plan.add_argument("--workspace", required=True)
    plan.add_argument("--request-id", required=True)
    plan.add_argument("--version", type=int)
    plan.add_argument("--digest")
    for name in ("confirm-run", "apply-run", "reconcile-run", "run-status"):
        run = commands.add_parser(name)
        run.add_argument("project")
        run.add_argument("run")
        run.add_argument("--workspace", required=True)
        if name == "confirm-run":
            run.add_argument("--digest", required=True)
    commands.add_parser("migrate")
    backup = commands.add_parser("backup-data", help="Create a private snapshot in a new directory")
    backup.add_argument("output")
    restore = commands.add_parser("restore-data", help="Restore into a new paused data directory")
    restore.add_argument("snapshot")
    restore.add_argument("output")
    for name in ("install", "update", "doctor", "uninstall"):
        lifecycle = commands.add_parser(name)
        lifecycle.add_argument("--host", choices=HOSTS, help="Auto-detect when exactly one supported host is on PATH")
        lifecycle.add_argument("--name", default="once-local")
        if name == "doctor":
            lifecycle.add_argument("--workspace", default=".")
        if name == "update":
            lifecycle.add_argument("--migration-backup", help="Back up an older data schema to a new private directory and migrate after the native update succeeds")
    for name in ("build-codex-plugin", "build-claude-plugin", "build-codex-marketplace",
                 "build-claude-marketplace", "build-daily-bundle"):
        package = commands.add_parser(name)
        package.add_argument("output")
        package.add_argument("--shared-data-dir", required=name == "build-daily-bundle")
        if name.endswith("marketplace") or name == "build-daily-bundle":
            package.add_argument("--name", default="once-local")
    workflow_pilot = commands.add_parser("workflow-pilot-report")
    workflow_pilot.add_argument("--suite")
    receipt_source = workflow_pilot.add_mutually_exclusive_group(required=True)
    receipt_source.add_argument("--receipts")
    receipt_source.add_argument("--receipt-dir")
    workflow_pilot.add_argument("--plan")
    workflow_pilot.add_argument("--samples")
    workflow_pilot.add_argument("--costs", help="JSON file with per-host A/B/C overhead minutes")
    pilot_plan = commands.add_parser("workflow-pilot-prepare")
    pilot_plan.add_argument("--samples", required=True)
    pilot_plan.add_argument("--repetitions", type=int, default=1)
    workflow_record = commands.add_parser("workflow-pilot-record")
    workflow_record.add_argument("--plan", required=True)
    workflow_record.add_argument("--samples", required=True)
    workflow_record.add_argument("--receipt-dir", required=True)
    workflow_record.add_argument("--run-id", required=True)
    personal_report = commands.add_parser("personal-pilot-report", help="Summarize local installation and adoption observations")
    personal_report.add_argument("--observations", required=True)
    personal_report.add_argument("--workflow-report", help="A version-bound A/B/C workflow report for the same pilot")
    personal_report.add_argument("--release-evidence", help="Version-bound privacy and native host validation observations")
    for name in ("pilot-prepare", "pilot-record", "pilot-report"):
        pilot = commands.add_parser(name)
        pilot.add_argument("--suite", required=True)
        if name == "pilot-prepare":
            pilot.add_argument("--output", required=True)
            pilot.add_argument("--seed", type=int, default=0)
        else:
            pilot.add_argument("--pilot", required=True)
        if name == "pilot-record":
            pilot.add_argument("case")
            pilot.add_argument("group", choices=("A", "B", "C"))
        if name == "pilot-report":
            pilot.add_argument("--costs")
    console = commands.add_parser("console")
    console.add_argument("project")
    console.add_argument("--workspace", required=True)
    console.add_argument("--port", type=int, default=0)
    console.add_argument("--pilot-report")
    return parser


def _public_policy(policy) -> dict:
    result = asdict(policy)
    result.pop("key_ref")
    return result


def _read_json(error: str):
    raw = sys.stdin.buffer.read(65537)
    if len(raw) > 65536:
        raise ValueError(error)
    try:
        return strict_loads(raw)
    except (ValueError, RecursionError):
        raise ValueError(error) from None


def _run_schedule(store, args):
    service = SchedulerService(store)
    if args.command == "schedule-tick":
        return service.tick()
    if args.command == "schedule-worker":
        if not 0.05 <= args.interval <= 60:
            return {"error": "invalid_context"}
        try:
            while True:
                service.tick()
                time.sleep(args.interval)
        except KeyboardInterrupt:
            return {"state": "stopped"}
    scope = {"project_id": args.project, "workspace": args.workspace}
    if args.command in ("schedule-create", "schedule-complete"):
        with store.database.transaction() as connection:
            if bound_policy(connection, **scope) is None:
                return {"error": "not_authorized"}
        body = _read_json("invalid_input")
        if args.command == "schedule-create":
            return service.create(**scope, schedule_id=args.schedule, request=body)
        if type(body) is not dict or not {"ticket", "outcome"} <= set(body) or set(body) - {"ticket", "outcome", "run_id"}:
            return {"error": "invalid_input"}
        return service.complete(**scope, task_id=args.scheduled_task, **body)
    if args.command == "schedules":
        return service.list(**scope)
    if args.command == "schedule-trigger":
        return service.trigger_event(**scope, schedule_id=args.schedule, event_id=args.event_id)
    if args.command in ("schedule-pause", "schedule-resume"):
        return service.set_enabled(**scope, schedule_id=args.schedule, enabled=args.command == "schedule-resume",
                                   expected_revision=args.expected_revision)
    if args.command == "schedule-inbox":
        return service.inbox(**scope, host=args.host)
    if args.command == "schedule-claim":
        return service.claim(**scope, task_id=args.scheduled_task, host=args.host, consumer_id=args.consumer_id,
                             lease_seconds=args.lease_seconds)
    return service.cancel_task(**scope, task_id=args.scheduled_task)


def _run(args) -> dict | list:
    if args.command == "personal-pilot-report":
        observations = load_json(args.observations)
        workflow = load_json(args.workflow_report) if args.workflow_report else None
        evidence = load_json(args.release_evidence) if args.release_evidence else None
        if args.workflow_report and type(workflow) is not dict:
            raise ValueError("invalid_workflow_report")
        if args.release_evidence and type(evidence) is not dict:
            raise ValueError("invalid_release_evidence")
        return summarize_personal_pilot(observations, workflow=workflow, release_evidence=evidence)
    if args.command == "workflow-pilot-record":
        ledger = WorkflowReceipts(load_json(args.plan), load_json(args.samples), args.receipt_dir)
        return ledger.record(args.run_id, _read_json("invalid_observation"))
    if args.command == "workflow-pilot-prepare":
        return prepare_workflow_pilot(load_json(args.samples), repetitions=args.repetitions)
    if args.command == "workflow-pilot-report":
        if bool(args.plan) != bool(args.samples) or bool(args.plan) == bool(args.suite):
            raise ValueError("provide_suite_or_plan_and_samples")
        costs = load_json(args.costs) if args.costs else None
        if args.suite:
            if args.receipt_dir:
                raise ValueError("plan_required")
            return workflow_pilot_report(load_json(args.suite), load_json(args.receipts), costs=costs)
        plan = load_json(args.plan)
        samples = load_json(args.samples)
        if args.receipt_dir:
            return WorkflowReceipts(plan, samples, args.receipt_dir).report(costs=costs)
        if type(plan) is not dict or "suite" not in plan:
            raise ValueError("plan_mismatch")
        return workflow_pilot_report(plan["suite"], load_json(args.receipts),
                                     plan=plan, samples=samples, costs=costs)
    if args.command in ("install", "update", "doctor", "uninstall"):
        try:
            host = NativePlugin(select_host(args.host), args.name)
            if args.command == "uninstall":
                return lifecycle_guidance(host.uninstall())
            if args.command == "doctor":
                return host.doctor(args.data_dir, args.workspace)
            version = host.run("--version").strip()
            if not version:
                return lifecycle_guidance({"error": "invalid_host_inventory"})
            directory = args.data_dir or data_directory() or host.installed_data_directory() or default_data_directory()
            bundle = prepared_bundle(directory, args.name)
            return lifecycle_guidance(host.install(bundle, update=args.command == "update", migration_backup=getattr(args, "migration_backup", None)) |
                                      {"bundle": str(bundle), "host_version": version})
        except ValueError as error:
            return lifecycle_guidance({"error": str(error)})
        except (OSError, subprocess.TimeoutExpired):
            return lifecycle_guidance({"error": "lifecycle_unavailable"})
    if args.command == "build-codex-plugin":
        return {"state": "built", "path": str(build_plugin(args.output, data_directory=args.shared_data_dir))}
    if args.command == "build-claude-plugin":
        return {"state": "built", "path": str(build_claude_plugin(args.output, data_directory=args.shared_data_dir))}
    if args.command == "build-codex-marketplace":
        return {"state": "built", "path": str(build_marketplace(args.output, name=args.name, data_directory=args.shared_data_dir))}
    if args.command == "build-claude-marketplace":
        return {"state": "built", "path": str(build_claude_marketplace(args.output, name=args.name, data_directory=args.shared_data_dir))}
    if args.command == "build-daily-bundle":
        root = build_daily_bundle(args.output, args.shared_data_dir, name=args.name)
        return {"state": "built", "path": str(root), "instructions": str(root / "INSTALL.md")}
    if args.command == "backup-data":
        directory = args.data_dir or data_directory() or default_data_directory()
        return backup_data(directory, args.output)
    if args.command == "restore-data":
        return restore_data(args.snapshot, args.output)
    if args.command in ("pilot-prepare", "pilot-record", "pilot-report"):
        experiment = PilotExperiment(load_json(args.suite))
        if args.command == "pilot-prepare":
            return {"state": "prepared", "plan": experiment.prepare(args.output, seed=args.seed)}
        if args.command == "pilot-record":
            return experiment.record(args.pilot, args.case, args.group, _read_json("invalid_observation"))
        return experiment.report(args.pilot, costs=load_json(args.costs) if args.costs else None)
    args.data_dir = args.data_dir or data_directory()
    if not args.data_dir:
        return {"error": "invalid_context"}
    if args.command == "console":
        service = ConsoleService(args.data_dir, args.project, args.workspace, pilot_report=args.pilot_report)
        return serve_console(service, args.port)

    if args.command == "migrate" and not (Path(args.data_dir).expanduser() / "once.sqlite3").is_file():
        return {"error": "unavailable"}
    if args.command == "project-status" and not (Path(args.data_dir).expanduser() / "once.sqlite3").is_file():
        return {"state": "unregistered"}
    store = EventStore(args.data_dir, create=args.command in ("authorize", "enable-daily", "migrate"))
    if args.command == "migrate":
        with store.database.transaction() as connection:
            return {"state": "migrated", "schema_version": connection.execute("PRAGMA user_version").fetchone()[0]}
    if args.command == "authorize":
        return _public_policy(store.authorize_project(args.project, args.scope, mode=args.mode, daily=args.daily))
    if args.command == "project-status":
        return store.project_status(args.workspace)
    if args.command == "project-health":
        return project_health(store, args.workspace)
    if args.command == "enable-daily":
        policy = store.authorize_daily(args.workspace, mode=args.mode)
        return _public_policy(policy) | {"daily": True}
    if args.command == "disable-daily":
        return store.disable_daily(args.project, args.workspace)
    if args.command.startswith("workflow-") or args.command == "workflows":
        service = WorkflowService(store)
        if args.command == "workflow-recall":
            return service.recall(workspace=args.workspace, query=args.query, semantic=args.semantic)
        if args.command == "workflows":
            return service.list(workspace=args.workspace)
        if args.command == "workflow-inspect":
            return service.inspect(workspace=args.workspace, workflow_id=args.workflow_id)
        if args.command == "workflow-evidence":
            return service.evidence(workspace=args.workspace, request_id=args.request_id)
        if args.command == "workflow-submit":
            return service.submit(workspace=args.workspace, request_id=args.request_id, proposal=_read_json("invalid_proposal"))
        if args.command == "workflow-reuse":
            body = None if args.action == "plan" else _read_json("invalid_reuse_request")
            return service.reuse(workspace=args.workspace, request_id=args.request_id, action=args.action, body=body)
        if args.command == "workflow-feedback":
            return service.feedback(workspace=args.workspace)
        if args.command == "workflow-export":
            return service.export_workflows(workspace=args.workspace)
        if args.command == "workflow-import":
            return service.import_workflows(workspace=args.workspace, bundle=_read_json("invalid_bundle"))
        if args.command == "workflow-drafts":
            return service.imported_workflows(workspace=args.workspace)
        if args.command == "workflow-remove":
            return service.remove(workspace=args.workspace, workflow_id=args.workflow_id, revision=args.expected_revision)
        return service.set_enabled(workspace=args.workspace, workflow_id=args.workflow_id,
                                   enabled=args.command == "workflow-resume", revision=args.expected_revision)
    if args.command in ("recall", "procedures", "procedure-pause", "procedure-resume"):
        service = ProcedureService(store)
        if args.command == "recall":
            return service.recall(workspace=args.workspace, query=args.query)
        if args.command == "procedures":
            return service.list(workspace=args.workspace)
        return service.set_enabled(workspace=args.workspace, kind=args.kind,
                                   enabled=args.command == "procedure-resume", expected_revision=args.expected_revision)
    if args.command.startswith("schedule-") or args.command == "schedules":
        return _run_schedule(store, args)
    if args.command in ("retention-prune", "cleanup-project", "forget-preview", "forget-project"):
        maintenance = MaintenanceService(store)
        scope = {"project_id": args.project, "workspace": args.workspace}
        if args.command == "retention-prune":
            return maintenance.prune(**scope, days=args.days)
        if args.command == "cleanup-project":
            return maintenance.cleanup(**scope)
        if args.command == "forget-preview":
            return maintenance.preview_forget(**scope)
        return maintenance.forget(**scope, ticket=args.ticket)
    if args.command in ("diagnose-build", "bug-triage", "bug-prepare", "bug-review"):
        with store.database.transaction() as connection:
            if bound_policy(connection, args.project, args.workspace, learn=True) is None:
                return {"error": "not_authorized"}
        service = AssistanceService(store)
        actions = {"diagnose-build": service.diagnose_build, "bug-triage": service.triage_bug,
                   "bug-prepare": service.prepare_bug, "bug-review": service.review_bug}
        return actions[args.command](project_id=args.project, workspace=args.workspace, request=_read_json("invalid_input"))
    policy_commands = {"pause": store.pause_project, "resume": store.resume_project,
                       "revoke": store.revoke_project}
    if args.command in policy_commands:
        return _public_policy(policy_commands[args.command](args.project))
    if args.command == "events":
        return store.list_events(args.project)
    if args.command == "import-history":
        return import_history(store, args.file, project_id=args.project, workspace=args.workspace)
    if args.command == "tasks":
        return TaskRepository(store).rebuild(args.project)
    if args.command == "evidence-list":
        return EvidenceStore(store).list_for_learning(args.project)
    if args.command == "prune-evidence":
        return {"removed": EvidenceStore(store).prune_expired(args.project)}
    if args.command == "evidence-add":
        context = store.capture_context(args.project, args.workspace)
        if context is None or not context.policy.can_learn:
            return {"error": "not_authorized"}
        value = _read_json("invalid_evidence")
        return EvidenceStore(store).record(project_id=args.project, consent_version=context.policy.consent_version,
                                           event_id=args.event, kind=args.kind, value=value, provenance=args.provenance)
    if args.command in ("learn-prepare", "learn-propose", "learn-submit", "teach-prepare", "teach-submit"):
        context = store.capture_context(args.project, args.workspace)
        if context is None or not context.policy.can_learn:
            return {"error": "not_authorized"}
        if args.command.startswith("learn-"):
            service = LearningService(store)
            arguments = {"project_id": args.project, "task_id": args.task, "workspace": args.workspace}
            if args.command == "learn-prepare":
                return service.prepare(**arguments)
            response = _read_json("invalid_candidate")
            if args.command == "learn-submit":
                return CapabilityRegistry(store).submit(**arguments, response=response)
            return service.propose(**arguments, response=response)
        service = TeachingService(store)
        arguments = {"project_id": args.project, "event_id": args.event, "workspace": args.workspace}
        if args.command == "teach-prepare":
            return service.prepare(**arguments)
        return service.submit(**arguments, response=_read_json("invalid_teaching"))
    if args.command in ("capabilities", "get-capability", "export-capability"):
        registry = CapabilityRegistry(store)
        if args.command == "capabilities":
            return registry.list_capabilities(project_id=args.project, workspace=args.workspace)
        arguments = {"project_id": args.project, "capability_id": args.capability, "version": args.version,
                     "workspace": args.workspace}
        if args.command == "export-capability":
            return registry.export(**arguments, output=args.output)
        return registry.get_version(**arguments)
    if args.command == "discover":
        with store.database.transaction() as connection:
            if bound_policy(connection, args.project, args.workspace) is None:
                return {"error": "not_authorized"}
        return ReuseService(store).discover(project_id=args.project, workspace=args.workspace, request=_read_json("invalid_input"))
    if args.command in ("validate-capability", "validation-report", "activate-capability", "capability-preview",
                        "rollback-capability", "pause-capability"):
        service = PublicationService(store)
        arguments = {"project_id": args.project, "capability_id": args.capability, "version": args.version,
                     "workspace": args.workspace}
        if args.command == "validate-capability":
            return service.validate(**arguments, package=args.package)
        if args.command == "validation-report":
            return service.report(**arguments)
        if args.command == "activate-capability":
            return service.activate(**arguments, manifest_digest=args.digest, expected_revision=args.expected_revision)
        if args.command == "rollback-capability":
            return service.rollback(**arguments, manifest_digest=args.digest, expected_revision=args.expected_revision)
        if args.command == "pause-capability":
            return service.pause(**arguments, expected_revision=args.expected_revision)
        with store.database.transaction() as connection:
            if bound_policy(connection, args.project, args.workspace) is None:
                return {"error": "not_authorized"}
        return service.preview(**arguments, manifest_digest=args.digest, request=_read_json("invalid_input"))
    if args.command in ("correction-prepare", "correction-submit", "corrections"):
        service = CorrectionService(store)
        arguments = {"project_id": args.project, "workspace": args.workspace}
        if args.command == "corrections":
            return service.list(**arguments)
        arguments.update(capability_id=args.capability, version=args.version, event_id=args.event)
        if args.command == "correction-prepare":
            return service.prepare(**arguments)
        with store.database.transaction() as connection:
            if bound_policy(connection, args.project, args.workspace, learn=True) is None:
                return {"error": "not_authorized"}
        return service.submit(**arguments, response=_read_json("invalid_correction"))
    if args.command in ("authorize-write", "revoke-write", "plan-run", "confirm-run", "apply-run", "reconcile-run", "run-status"):
        service = ExecutionService(store)
        arguments = {"project_id": args.project, "workspace": args.workspace}
        if args.command in ("authorize-write", "revoke-write"):
            arguments.update(capability_id=args.capability, version=args.version)
            if args.command == "authorize-write":
                return service.grant_write(**arguments, manifest_digest=args.digest)
            return service.revoke_write(**arguments)
        if args.command == "plan-run":
            with store.database.transaction() as connection:
                if bound_policy(connection, args.project, args.workspace) is None:
                    return {"error": "not_authorized"}
            return service.plan(**arguments, request_id=args.request_id, version=args.version,
                                manifest_digest=args.digest, request=_read_json("invalid_input"))
        arguments["run_id"] = args.run
        if args.command == "confirm-run":
            return service.confirm(**arguments, manifest_digest=args.digest)
        actions = {"apply-run": service.apply, "reconcile-run": service.reconcile, "run-status": service.status}
        return actions[args.command](**arguments)
    queue = EventQueue(store)
    if args.command == "gaps":
        return {"gaps": queue.list_gaps(args.project), "unattributed_losses": queue.unattributed_losses(args.project)}
    if args.command == "drain":
        return queue.drain(limit=args.limit)
    if args.command == "worker":
        if not 0.05 <= args.interval <= 60:
            return {"error": "invalid_context"}
        try:
            while True:
                queue.drain()
                time.sleep(args.interval)
        except KeyboardInterrupt:
            return {"state": "stopped"}
    return {"error": "invalid_context"}


def main() -> int:
    args = _parser().parse_args()
    try:
        result = _run(args)
    except StoreUnavailable:
        result = {"error": "unavailable"}
    except ValueError as error:
        result = {"error": str(error)}
    except OSError:
        result = {"error": "unavailable"}
    print(json.dumps(result, ensure_ascii=False))
    return int(isinstance(result, dict) and "error" in result)


if __name__ == "__main__":
    raise SystemExit(main())
