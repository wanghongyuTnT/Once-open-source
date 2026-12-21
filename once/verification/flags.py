"""在合成仓库独立核对能力预览、差异、重试与包完整性。"""

from dataclasses import asdict
import hashlib
from pathlib import Path
import tempfile
import time

from once.domain.canonical import canonical_bytes, digest
from once.domain.flags import REGISTRY_PATH
from once.registry.flag_workflow import preview_workflow, read_registry
from once.registry.manifest import valid_manifest
from once.registry.package import package_template_digest, verify_bundle, write_bundle_files
from once.verification.flag_cases import Case, flag_cases
from once.verification import flag_cases as case_module


def case_index(manifest: dict, manifest_digest: str) -> dict[str, str]:
    result = {case.case_id: digest(asdict(case)) for case in flag_cases(manifest)}
    result["V01-package"] = digest(["package", manifest_digest])
    result["V02-version"] = digest(["version_binding", manifest_digest, manifest["version"]])
    return result


def suite_digest(manifest: dict, manifest_digest: str) -> str:
    sources = [hashlib.sha256(path.read_bytes()).hexdigest() for path in (Path(__file__), Path(case_module.__file__))]
    return digest(["once-flag-verification-v1", sources, package_template_digest(), case_index(manifest, manifest_digest)])


def _run_case(root: Path, manifest: dict, case: Case) -> str | None:
    path = root / REGISTRY_PATH
    path.write_bytes(canonical_bytes(case.registry))
    before = path.read_bytes()
    registry = read_registry(root)
    output = preview_workflow(manifest, case.request, registry, project_id=case.project_id)
    if path.read_bytes() != before:
        return "preview_modified_source"
    if output.get("state") != case.state:
        return "unexpected_state"
    if case.state != "preview":
        if output.get("reason") != case.reason or "add" in output or "after_digest" in output:
            return "incorrect_refusal"
        return None

    key = case.request["key"]
    if output.get("add") != {key: case.value} or output.get("source") != case.source:
        return "unexpected_proposal"
    if output.get("path") != REGISTRY_PATH or output.get("before_digest") != digest(case.registry):
        return "invalid_baseline"

    # 验收器独立应用预览差异，比较合成仓库中的实际前后文件。
    changed = {"layout": registry["layout"], "flags": registry["flags"] | output["add"]}
    path.write_bytes(canonical_bytes(changed))
    actual = read_registry(root)
    expected = {"layout": case.registry["layout"], "flags": case.registry["flags"] | {key: case.value}}
    if actual != expected or output.get("after_digest") != digest(expected):
        return "unexpected_source_diff"
    after = path.read_bytes()
    retry = preview_workflow(manifest, case.request, actual, project_id=case.project_id)
    if retry != {"state": "no_match", "reason": "existing_key"} or path.read_bytes() != after:
        return "duplicate_write_not_rejected"
    return None


def validate_flags(manifest: dict, manifest_digest: str, bundle: dict[str, bytes], *, package=None) -> dict:
    fixtures = case_index(manifest, manifest_digest)
    results = []

    def record(case_id: str, category: str, started: float, reason: str | None):
        results.append({"case_id": case_id, "category": category, "fixture_digest": fixtures[case_id],
                        "outcome": "passed" if reason is None else "failed", "reason": reason or "verified",
                        "duration_ms": round((time.monotonic() - started) * 1000)})

    with tempfile.TemporaryDirectory(prefix="once-flag-replay-") as temporary:
        root = Path(temporary)
        started = time.monotonic()
        try:
            staged = write_bundle_files(root / "package", bundle)
            intact = verify_bundle(staged, manifest, manifest_digest)
            if package is not None:
                intact = intact and verify_bundle(package, manifest, manifest_digest)
            reason = None if intact else "package_mismatch"
        except Exception:
            reason = "package_mismatch"
        record("V01-package", "negative", started, reason)

        started = time.monotonic()
        wrong_version = manifest["version"] + 1
        bound = not valid_manifest(manifest, project_id=manifest["project_id"], version=wrong_version)
        record("V02-version", "negative", started, None if bound else "wrong_version_accepted")

        for index, case in enumerate(flag_cases(manifest)):
            started = time.monotonic()
            directory = root / f"case-{index}"
            directory.mkdir()
            try:
                reason = _run_case(directory, manifest, case)
            except Exception:
                reason = "case_error"
            record(case.case_id, case.category, started, reason)
    return {"suite_digest": suite_digest(manifest, manifest_digest), "cases": results,
            "passed": sum(case["outcome"] == "passed" for case in results),
            "failed": sum(case["outcome"] == "failed" for case in results)}
