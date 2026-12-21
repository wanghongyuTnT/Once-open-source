"""只在授权项目内处理宿主选定的辅助材料。"""

import hashlib
import hmac

from once.assistance import bug, build
from once.domain.canonical import canonical_bytes
from once.domain.events import valid_reference
from once.registry.capabilities import bound_policy
from once.store.database import StoreUnavailable


class AssistanceService:
    def __init__(self, store):
        self.store = store

    def diagnose_build(self, *, project_id, workspace, request):
        try:
            with self.store.database.transaction() as connection:
                if bound_policy(connection, project_id, workspace, learn=True) is None:
                    return {"error": "not_authorized"}
                return build.diagnose(request)
        except StoreUnavailable:
            return {"error": "unavailable"}

    def triage_bug(self, *, project_id, workspace, request):
        try:
            with self.store.database.transaction() as connection:
                if bound_policy(connection, project_id, workspace, learn=True) is None:
                    return {"error": "not_authorized"}
                return bug.triage(request)
        except StoreUnavailable:
            return {"error": "unavailable"}

    def _ticket(self, policy, plan):
        key = self.store.keys.read(policy.key_ref)
        return hmac.new(key, canonical_bytes(["once-bug-plan-v1", plan]), hashlib.sha256).hexdigest()

    def prepare_bug(self, *, project_id, workspace, request):
        try:
            with self.store.database.transaction() as connection:
                policy = bound_policy(connection, project_id, workspace, learn=True)
                if policy is None:
                    return {"error": "not_authorized"}
                result = bug.reproduction(request, policy)
                if result.get("state") == "reproduced":
                    result["ticket"] = self._ticket(policy, result["plan"])
                return result
        except StoreUnavailable:
            return {"error": "unavailable"}

    def review_bug(self, *, project_id, workspace, request):
        try:
            with self.store.database.transaction() as connection:
                policy = bound_policy(connection, project_id, workspace, learn=True)
                if policy is None:
                    return {"error": "not_authorized"}
                if type(request) is not dict or set(request) != {"plan", "ticket", "after", "diff"}:
                    return {"error": "invalid_bug_input"}
                plan, ticket = request["plan"], request["ticket"]
                if (type(plan) is not dict or set(plan) != bug.PLAN_FIELDS or plan["project_id"] != project_id
                        or plan["consent_version"] != policy.consent_version or not valid_reference(ticket)
                        or not hmac.compare_digest(ticket, self._ticket(policy, plan))):
                    return {"error": "stale_plan"}
                return bug.review(plan, request["after"], request["diff"])
        except StoreUnavailable:
            return {"error": "unavailable"}
        except (ValueError, TypeError, RecursionError):
            return {"error": "invalid_bug_input"}
