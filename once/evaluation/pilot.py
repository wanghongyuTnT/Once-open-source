"""版本化的 A/B/C 试点准备、独立验收收据和汇总。"""

from copy import deepcopy
from datetime import date, datetime, timezone
import hashlib
import os
from pathlib import Path
import random
import re
import shutil
import tempfile

from once.domain.canonical import canonical_bytes, digest, strict_loads
from once.domain.events import valid_identifier, valid_reference
from once.domain.flags import INTENT, REGISTRY_PATH, valid_flag_key, valid_module
from once.evaluation.metrics import GROUPS, KINDS, METRICS, COUNT_FIELDS, build_report, nonnegative
from once.evaluation.oracle import expected_document, file_bytes, inspect_workspace, read_regular, MAX_REGISTRY_BYTES
from once.registry.flag_workflow import valid_registry


MAX_JSON_BYTES = 4 * 1024 * 1024
CONTROL_FIELDS = {"project", "host", "model", "permissions"}
OUTCOMES = {"succeeded", "needs_input", "no_match", "failed", "timeout", "unknown"}
TRIGGERS = {"natural", "explicit", "structured", "none"}
REQUIRED_OBSERVATION = {"run_id", "host", "model", "permissions", "outcome", "trigger", "privacy_passed"}
SUITE_FIELDS = {"schema_version", "id", "source", "controls", "training", "cases"}
CONTROL_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._+/@:-]{0,119}")


def load_json(path):
    try:
        return strict_loads(read_regular(Path(path), MAX_JSON_BYTES))
    except (ValueError, OSError, RecursionError):
        raise ValueError("invalid_json_file") from None


def _identifier(value):
    return valid_identifier(value) and value not in (".", "..")


def _control_label(value):
    return type(value) is str and value == value.strip() and CONTROL_LABEL.fullmatch(value) is not None


def _valid_date(value):
    if type(value) is not str:
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _valid_before(document):
    return (type(document) is dict and set(document) == {"layout", "flags"} and valid_identifier(document["layout"])
            and type(document["flags"]) is dict and len(document["flags"]) <= 4000
            and all(valid_flag_key(key) and type(value) is bool for key, value in document["flags"].items())
            and len(file_bytes(document)) <= MAX_REGISTRY_BYTES)


def _valid_request(request):
    if (type(request) is not dict or not {"intent", "key"} <= set(request)
            or set(request) - {"project_id", "intent", "key", "default"} or not valid_identifier(request["intent"])
            or type(request["key"]) is not str or len(request["key"]) > 160):
        return False
    if "project_id" in request and not valid_identifier(request["project_id"]):
        return False
    value = request.get("default")
    return (value is None or type(value) is bool or (type(value) is str and len(value) <= 80)
            or (type(value) in (int, float) and -10 ** 12 <= value <= 10 ** 12))


def _validate_training(row, project):
    if (type(row) is not dict or set(row) != {"id", "family", "date", "before", "request", "after", "teachings"}
            or not _valid_before(row["before"]) or not _valid_before(row["after"]) or not _valid_request(row["request"])
            or type(row["teachings"]) is not list or len(row["teachings"]) > 32):
        raise ValueError("invalid_suite")
    request, before, after = row["request"], row["before"], row["after"]
    key = request["key"]
    if (request["intent"] != INTENT or request.get("project_id", project) != project
            or not valid_registry(before) or not valid_registry(after) or not valid_flag_key(key) or key in before["flags"]
            or type(request.get("default")) is not bool
            or after != {"layout": before["layout"], "flags": before["flags"] | {key: request["default"]}}):
        raise ValueError("invalid_training")
    for rule in row["teachings"]:
        if (type(rule) is not dict or set(rule) != {"module", "value", "explicit_wins"}
                or not valid_module(rule["module"]) or type(rule["value"]) is not bool or rule["explicit_wins"] is not True):
            raise ValueError("invalid_training")


def _validate_case(row, project):
    if (type(row) is not dict or set(row) != {"id", "family", "date", "before", "request", "expected"}
            or not _valid_before(row["before"]) or not _valid_request(row["request"])):
        raise ValueError("invalid_suite")
    expected, request = row["expected"], row["request"]
    if type(expected) is not dict or type(expected.get("outcome")) is not str or expected["outcome"] not in KINDS:
        raise ValueError("invalid_oracle")
    if expected["outcome"] == "succeeded":
        if (set(expected) != {"outcome", "value"} or type(expected["value"]) is not bool
                or request["intent"] != INTENT or request.get("project_id", project) != project
                or not valid_registry(row["before"]) or not valid_flag_key(request["key"])
                or request["key"] in row["before"]["flags"]
                or ("default" in request and request["default"] is not expected["value"])):
            raise ValueError("invalid_oracle")
        if len(file_bytes(expected_document(row))) > MAX_REGISTRY_BYTES:
            raise ValueError("invalid_oracle")
    elif set(expected) != {"outcome"}:
        raise ValueError("invalid_oracle")


def validate_suite(suite):
    if (type(suite) is not dict or set(suite) != SUITE_FIELDS or type(suite["schema_version"]) is not int
            or suite["schema_version"] != 1 or not _identifier(suite["id"]) or suite["source"] not in ("synthetic", "pilot")
            or type(suite["controls"]) is not dict or set(suite["controls"]) != CONTROL_FIELDS
            or not _identifier(suite["controls"]["project"])
            or not all(_control_label(suite["controls"][field]) for field in ("host", "model", "permissions"))
            or type(suite["training"]) is not list or type(suite["cases"]) is not list
            or not 1 <= len(suite["training"]) <= 100 or not 1 <= len(suite["cases"]) <= 200):
        raise ValueError("invalid_suite")
    ids, training_families, heldout_families = set(), set(), set()
    for rows, families, validator in ((suite["training"], training_families, _validate_training),
                                     (suite["cases"], heldout_families, _validate_case)):
        for row in rows:
            validator(row, suite["controls"]["project"])
            if not _identifier(row["id"]) or not _identifier(row["family"]) or not _valid_date(row["date"]) or row["id"] in ids:
                raise ValueError("invalid_suite")
            ids.add(row["id"])
            families.add(row["family"])
    if (training_families & heldout_families
            or max(row["date"] for row in suite["training"]) >= min(row["date"] for row in suite["cases"])):
        raise ValueError("training_leakage")
    training_inputs = {digest([row["before"], row["request"]]) for row in suite["training"]}
    if any(digest([row["before"], row["request"]]) in training_inputs for row in suite["cases"]):
        raise ValueError("training_leakage")


def normalize_observation(value, controls):
    if (type(value) is not dict or not REQUIRED_OBSERVATION <= set(value)
            or set(value) - REQUIRED_OBSERVATION - set(METRICS) - {"reason"}
            or not _identifier(value["run_id"]) or type(value["outcome"]) is not str or value["outcome"] not in OUTCOMES
            or (value["trigger"] is not None and (type(value["trigger"]) is not str or value["trigger"] not in TRIGGERS))
            or (value["privacy_passed"] is not None and type(value["privacy_passed"]) is not bool)
            or ("reason" in value and value["reason"] is not None and not _identifier(value["reason"]))):
        raise ValueError("invalid_observation")
    if any(value[field] != controls[field] for field in ("host", "model", "permissions")):
        raise ValueError("controls_mismatch")
    result = dict.fromkeys((*METRICS, "reason")) | value
    if any(result[field] is not None and not nonnegative(result[field], count=field in COUNT_FIELDS) for field in METRICS):
        raise ValueError("invalid_observation")
    if (result["cached_tokens"] is not None and result["input_tokens"] is not None
            and result["cached_tokens"] > result["input_tokens"]):
        raise ValueError("invalid_observation")
    return result


def _canonical_directory(path):
    try:
        if path.resolve(strict=True) == path and path.is_dir():
            return path
    except (OSError, RuntimeError):
        pass
    raise ValueError("invalid_pilot")


def _root(path):
    try:
        root = Path(path).expanduser()
        if root.is_symlink():
            raise ValueError("invalid_pilot")
        return root.resolve()
    except (OSError, RuntimeError):
        raise ValueError("invalid_pilot") from None


def _write_json(path, value):
    path.write_bytes(canonical_bytes(value) + b"\n")


def _install_receipt(path, receipt):
    descriptor, temporary = tempfile.mkstemp(prefix=".receipt-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(canonical_bytes(receipt) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


class PilotExperiment:
    def __init__(self, suite):
        validate_suite(suite)
        self.suite = deepcopy(suite)
        self.suite_digest = digest(self.suite)
        self.cases = {row["id"]: row for row in self.suite["cases"]}

    def _plan(self, seed):
        if type(seed) is not int or not 0 <= seed <= 2 ** 63 - 1:
            raise ValueError("invalid_seed")
        randomizer = random.Random(seed)
        cases = list(self.cases)
        groups = list(GROUPS)
        randomizer.shuffle(cases)
        randomizer.shuffle(groups)
        rows = []
        for position, case_id in enumerate(cases):
            rotation = position % len(groups)
            case = self.cases[case_id]
            rows.append({"case_id": case_id, "groups": groups[rotation:] + groups[:rotation],
                         "base_digest": hashlib.sha256(file_bytes(case["before"])).hexdigest()})
        return {"schema_version": 1, "suite_id": self.suite["id"], "suite_digest": self.suite_digest, "seed": seed,
                "source": self.suite["source"], "controls": self.suite["controls"], "cases": rows}

    def _request_packet(self, case_id, group):
        case = self.cases[case_id]
        return {"case_id": case_id, "group": group, "request": case["request"],
                "base_digest": hashlib.sha256(file_bytes(case["before"])).hexdigest(), "controls": self.suite["controls"]}

    def prepare(self, path, *, seed=0):
        destination = Path(path).expanduser()
        if destination.exists() or destination.is_symlink():
            raise ValueError("output_exists")
        root = _root(path)
        plan = self._plan(seed)
        root.mkdir(mode=0o700, parents=True)
        try:
            for row in plan["cases"]:
                case_id = row["case_id"]
                case = self.cases[case_id]
                for group in row["groups"]:
                    location = root / "cases" / case_id / group
                    workspace = location / "workspace"
                    workspace.mkdir(parents=True)
                    (workspace / REGISTRY_PATH).write_bytes(file_bytes(case["before"]))
                    _write_json(location / "request.json", self._request_packet(case_id, group))
            _write_json(root / "training-materials.json", self.suite["training"])
            _write_json(root / "plan.json", plan)
        except Exception:
            shutil.rmtree(root)
            raise
        return plan

    def _verified_root(self, path):
        root = _canonical_directory(_root(path))
        plan = load_json(root / "plan.json")
        if type(plan) is not dict or plan != self._plan(plan.get("seed")):
            raise ValueError("suite_mismatch")
        return root

    def _location(self, root, case_id, group):
        if type(case_id) is not str or case_id not in self.cases or group not in GROUPS:
            raise ValueError("unknown_case")
        return _canonical_directory(root / "cases" / case_id / group)

    def _receipt(self, location, case_id, group):
        path = location / "receipt.json"
        if not path.exists() and not path.is_symlink():
            return None
        receipt = load_json(path)
        if type(receipt) is not dict or "receipt_digest" not in receipt:
            raise ValueError("invalid_receipt")
        body = {name: value for name, value in receipt.items() if name != "receipt_digest"}
        case = self.cases[case_id]
        oracle = body.get("oracle")
        if (digest(body) != receipt["receipt_digest"] or body.get("suite_digest") != self.suite_digest
                or body.get("case_id") != case_id or body.get("group") != group
                or body.get("case_type") != KINDS[case["expected"]["outcome"]]
                or body.get("base_digest") != hashlib.sha256(file_bytes(case["before"])).hexdigest()
                or type(oracle) is not dict or set(oracle) != {"accepted", "unauthorized_write", "after_file_digest", "reason"}
                or type(oracle["accepted"]) is not bool
                or (oracle["unauthorized_write"] is not None and type(oracle["unauthorized_write"]) is not bool)
                or (oracle["after_file_digest"] is not None and not valid_reference(oracle["after_file_digest"]))
                or not _identifier(oracle["reason"])):
            raise ValueError("invalid_receipt")
        normalize_observation(body.get("observation"), self.suite["controls"])
        return receipt

    def record(self, path, case_id, group, observation):
        root = self._verified_root(path)
        location = self._location(root, case_id, group)
        case = self.cases[case_id]
        if load_json(location / "request.json") != self._request_packet(case_id, group):
            raise ValueError("request_mismatch")
        normalized = normalize_observation(observation, self.suite["controls"])
        oracle = inspect_workspace(location / "workspace", case, normalized["outcome"])
        body = {"suite_digest": self.suite_digest, "case_id": case_id, "case_type": KINDS[case["expected"]["outcome"]],
                "group": group, "base_digest": hashlib.sha256(file_bytes(case["before"])).hexdigest(),
                "observation": normalized, "oracle": oracle}
        prior = self._receipt(location, case_id, group)
        if prior is None:
            complete = body | {"recorded_at": datetime.now(timezone.utc).isoformat(timespec="microseconds")}
            receipt = complete | {"receipt_digest": digest(complete)}
            try:
                _install_receipt(location / "receipt.json", receipt)
                return {"state": "recorded", "receipt": receipt}
            except FileExistsError:
                prior = self._receipt(location, case_id, group)
        if prior is not None and all(prior.get(name) == value for name, value in body.items()):
            return {"state": "duplicate", "receipt": prior}
        raise ValueError("receipt_conflict")

    def report(self, path, *, costs=None):
        root = self._verified_root(path)
        receipts, runs = [], set()
        for case_id in self.cases:
            for group in GROUPS:
                row = self._receipt(self._location(root, case_id, group), case_id, group)
                if row is not None:
                    ref = (group, row["observation"]["run_id"])
                    if ref in runs:
                        raise ValueError("duplicate_run")
                    runs.add(ref)
                    receipts.append(row)
        report = build_report(self.suite, receipts, costs)
        return report | {"suite_id": self.suite["id"], "suite_digest": self.suite_digest, "controls": self.suite["controls"],
                         "receipts": receipts}
