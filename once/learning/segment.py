"""将同一会话的观察与授权证据整理成可复核任务。"""

from dataclasses import dataclass, field


def _excluded(evidence: list[dict]) -> bool:
    return any(row["type"] == "exclusion" and row["sanitized_value"]["reason"] != "task_rejected"
               for row in evidence)


def _goals(evidence: list[dict]) -> set[tuple[str, str]]:
    if _excluded(evidence):
        return set()
    return {(row["sanitized_value"]["task_ref"], row["sanitized_value"]["intent"])
            for row in evidence if row["type"] == "goal_summary"}


def _teaching_refs(evidence: list[dict]) -> set[str]:
    if _excluded(evidence):
        return set()
    return {row["sanitized_value"]["task_ref"] for row in evidence if row["type"] == "user_teaching"}


@dataclass
class _Segment:
    task_id: str
    session_ref: str
    task_ref: str | None = None
    intent: str | None = None
    first_sequence: int = 0
    received_at: str | None = None
    event_ids: list[str] = field(default_factory=list)
    evidence_ids: list[str] = field(default_factory=list)
    issues: set[str] = field(default_factory=set)
    sources: set[str] = field(default_factory=set)
    last_kind: str | None = None
    verified: bool = False
    verified_checkpoint: bool = False
    rejected: bool = False

    def add(self, event: dict, evidence: list[dict]) -> None:
        kind = event["kind"]
        if not self.event_ids and kind != "request":
            self.issues.add("missing_request")
        if kind == "request":
            goals = _goals(evidence)
            teachings = _teaching_refs(evidence)
            if len(goals) == 1:
                task_ref, intent = next(iter(goals))
                if self.intent is not None and self.intent != intent:
                    self.issues.add("conflicting_goal")
                self.task_ref, self.intent = task_ref, intent
            elif len(goals) > 1:
                self.issues.add("conflicting_goal")
            elif self.event_ids and not teachings and not _excluded(evidence):
                self.issues.add("ambiguous_request")
            if teachings and teachings != {self.task_ref}:
                self.issues.add("conflicting_teaching")
            self.verified = False
            self.verified_checkpoint = False

        exclusions = [row for row in evidence if row["type"] == "exclusion"]
        if any(row["provenance"] == "user" and row["sanitized_value"]["reason"] == "task_rejected"
               for row in exclusions):
            self.rejected = True
        checks = [row for row in evidence if row["type"] == "check_result"]
        if kind == "tool_finished" or (kind == "checkpoint" and checks):
            passed = any(row["provenance"] == "project_check" and row["sanitized_value"]["independent"]
                         and row["sanitized_value"]["outcome"] == "passed" for row in checks)
            failed = any(row["sanitized_value"]["outcome"] != "passed" for row in checks)
            failed_exit = any(row["type"] == "tool_exit" and row["sanitized_value"]["exit_code"] != 0
                              for row in evidence)
            self.verified = passed and not failed and not failed_exit and not exclusions
            self.verified_checkpoint = kind == "checkpoint" and self.verified
        elif kind == "checkpoint" and exclusions:
            self.verified = False
            self.verified_checkpoint = False

        self.sources.add(event["source"])
        self.event_ids.append(event["event_id"])
        self.evidence_ids.extend(row["evidence_id"] for row in evidence)
        self.last_kind = kind

    def finish(self, *, session_gaps: set[str], incomplete_history: bool) -> dict:
        issues = self.issues | session_gaps
        if self.intent is None or self.intent == "other":
            issues.add("missing_goal")
        if len(self.sources) > 1:
            issues.add("mixed_sources")
        if incomplete_history and "history" in self.sources:
            issues.add("incomplete_history")
        if self.last_kind == "checkpoint" and not self.verified:
            issues.add("missing_verification")

        if self.rejected:
            state = "rejected"
        elif issues:
            state = "incomplete"
        elif self.last_kind == "checkpoint":
            state = "ready_for_review"
        else:
            state = "collecting"
        return {"task_id": self.task_id, "session_ref": self.session_ref, "intent": self.intent,
                "state": state, "gaps": sorted(issues), "event_ids": self.event_ids,
                "evidence_ids": sorted(set(self.evidence_ids))}


def segment_tasks(events: list[dict], evidence: list[dict], *, gaps: dict[str, set[str]],
                  incomplete_history: bool = False, capture_loss=None) -> list[dict]:
    by_event = {}
    for record in evidence:
        by_event.setdefault(record["event_id"], []).append(record)
    active = {}
    by_ref = {}
    segments = []
    for event in events:
        if event["source"] == "replay":
            continue
        session = event["session_ref"]
        records = by_event.get(event["event_id"], [])
        current = active.get(session)
        goals = _goals(records)
        teachings = _teaching_refs(records)
        requested_ref = None
        if event["kind"] == "request":
            standalone = any(row["type"] == "project_teaching" for row in records)
            if standalone and not goals and not teachings and not _excluded(records):
                if current is not None and current.last_kind != "checkpoint":
                    current.issues.add("missing_checkpoint")
                current = None
            if len(goals) == 1:
                requested_ref = next(iter(goals))[0]
            elif not goals and len(teachings) == 1:
                requested_ref = next(iter(teachings))
            if (requested_ref is None and current is not None and current.last_kind == "checkpoint"
                    and current.verified_checkpoint and not any(row["type"] == "exclusion" for row in records)):
                current = None
        if requested_ref is not None and (current is None or current.task_ref != requested_ref):
            if current is not None and current.last_kind != "checkpoint":
                current.issues.add("missing_checkpoint")
            current = by_ref.get((session, requested_ref))
        if current is None:
            current = _Segment(event["event_id"], session, first_sequence=event["sequence"],
                               received_at=event.get("received_at"))
            segments.append(current)
        current.add(event, records)
        active[session] = current
        if current.task_ref is not None:
            by_ref[(session, current.task_ref)] = current

    result = []
    for segment in sorted(segments, key=lambda item: item.first_sequence):
        issues = set(gaps.get(segment.session_ref, ()))
        if capture_loss is not None and capture_loss.blocks(segment.received_at):
            issues.add("unattributed_gap")
        result.append(segment.finish(session_gaps=issues, incomplete_history=incomplete_history))
    return result
