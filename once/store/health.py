"""Read-only, project-scoped diagnostics for silent learning failures."""

from datetime import timedelta

from once.procedures.workflows import MAX_WORKFLOWS, MEMORY_TTL
from once.store.database import StoreUnavailable
from once.store.events import workspace_policy
from once.store.evidence import timestamp, utc_time
from once.store.queue import EventQueue


def project_health(store, workspace, *, now=None):
    try:
        current = utc_time(now)
        cutoff = timestamp(current - timedelta(days=30))
        with store.database.transaction() as connection:
            policy = workspace_policy(connection, workspace)
            if policy is None or policy.mode == "off":
                return {"error": "not_authorized"}
            store.keys.read(policy.key_ref)
            project = policy.project_id
            counts = {table: connection.execute(f"SELECT count(*) FROM {table} WHERE project_id = ?",
                                                (project,)).fetchone()[0]
                      for table in ("events", "pending_events", "workflows", "procedures")}
            gaps = connection.execute("SELECT coalesce(sum(count),0) FROM capture_gaps WHERE project_id = ?",
                                      (project,)).fetchone()[0]
            loss = EventQueue(store).capture_loss(project, key_ref=policy.key_ref)
            retention = connection.execute("SELECT count(*) FROM events WHERE project_id = ? AND received_at < ?",
                                           (project, cutoff)).fetchone()[0]
            expired = connection.execute("SELECT count(*) FROM workflows WHERE project_id = ? AND last_seen < ?",
                                         (project, timestamp(current - MEMORY_TTL))).fetchone()[0]
            daily = connection.execute("SELECT 1 FROM daily_projects WHERE project_id = ?", (project,)).fetchone()
            issues, actions = [], []
            if loss.count or gaps:
                issues.append("capture_incomplete")
                actions.append("Check Hook trust, data-directory access and failed tool deliveries; incomplete sessions cannot establish new evidence.")
            if loss.count and loss.latest_ns is None:
                actions.append("A legacy loss marker has no reliable time boundary. Preserve the store and use a new data directory for fresh learning if needed.")
            elif loss.count:
                actions.append("After fixing capture, start a fresh request to collect complete evidence.")
            if counts["workflows"] >= MAX_WORKFLOWS:
                issues.append("workflow_capacity")
                actions.append("Review saved workflows and explicitly remove an unused workflow to free a slot.")
            if retention or expired:
                issues.append("retention_due")
                actions.append("Review the 30-day retention policy and explicitly run retention-prune for this project.")
            collection = "active"
            if policy.paused:
                collection = "paused"
            elif not daily:
                collection = "daily_disabled"
            elif policy.mode != "evidence":
                collection = "metadata_only"
            return {"state": "attention_required" if issues else "healthy", "collection": collection,
                    "counts": counts, "capture_gaps": gaps, "unattributed_losses": loss.count,
                    "retention": {"days": 30, "old_events": retention, "expired_workflows": expired},
                    "workflow_limit": MAX_WORKFLOWS, "issues": issues, "suggested_actions": actions}
    except (StoreUnavailable, OSError, ValueError, RuntimeError):
        return {"error": "unavailable"}
