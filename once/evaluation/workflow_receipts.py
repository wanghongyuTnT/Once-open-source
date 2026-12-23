"""Record one bounded, immutable observation per assigned workflow trial."""

from pathlib import Path

from once.domain.canonical import digest
from once.evaluation.pilot import _canonical_directory, _install_receipt, load_json
from once.evaluation.workflow_pilot import OBSERVATION_FIELDS, OPTIONAL_OBSERVATIONS, _arms, _cases, _receipt, planned_assignments, report


class WorkflowReceipts:
    def __init__(self, plan, samples, directory):
        if type(plan) is not dict or "suite" not in plan:
            raise ValueError("plan_mismatch")
        self.suite = plan["suite"]
        self.cases = _cases(self.suite)
        self.arms = _arms(self.suite)
        self.assignments = planned_assignments(self.suite, plan, samples)
        self.plan = plan
        self.samples = samples
        directory = Path(directory).expanduser()
        if directory.name in ("", ".."):
            raise ValueError("invalid_pilot")
        self.directory = _canonical_directory(directory.parent.resolve()) / directory.name
        self.binding = {"schema_version": 1, "plan_digest": digest(plan)}

    def _bound_directory(self, *, create=False):
        if create:
            self.directory.mkdir(mode=0o700, exist_ok=True)
        if not self.directory.exists() and not self.directory.is_symlink():
            return None
        root = _canonical_directory(self.directory)
        if root.stat().st_mode & 0o077:
            raise ValueError("receipt_directory_permissions")
        metadata = root / "ledger.json"
        if create and not metadata.exists() and not metadata.is_symlink():
            try:
                _install_receipt(metadata, self.binding)
            except FileExistsError:
                pass
        if digest(load_json(metadata)) != digest(self.binding):
            raise ValueError("ledger_plan_mismatch")
        return root

    def record(self, run_id, observation):
        assignment = self.assignments.get(run_id) if type(run_id) is str else None
        if assignment is None:
            raise ValueError("unknown_run")
        if (type(observation) is not dict
                or not OBSERVATION_FIELDS <= set(observation) <= OBSERVATION_FIELDS | OPTIONAL_OBSERVATIONS):
            raise ValueError("invalid_observation")
        _, receipt = _receipt(assignment | observation, self.cases, arms=self.arms)
        path = self._bound_directory(create=True) / f"{run_id}.json"
        try:
            _install_receipt(path, receipt)
        except FileExistsError:
            if digest(load_json(path)) != digest(receipt):
                raise ValueError("receipt_conflict") from None
            return {"state": "duplicate", "run_id": run_id}
        return {"state": "recorded", "run_id": run_id}

    def report(self, *, costs=None):
        root = self._bound_directory()
        receipts = []
        if root is not None:
            for run_id in self.assignments:
                path = root / f"{run_id}.json"
                if path.exists() or path.is_symlink():
                    receipt = load_json(path)
                    if type(receipt) is not dict or receipt.get("run_id") != run_id:
                        raise ValueError("invalid_receipt")
                    receipts.append(receipt)
        return report(self.suite, receipts, plan=self.plan, samples=self.samples, costs=costs)
