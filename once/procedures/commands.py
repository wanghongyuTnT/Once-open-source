"""Recognize bounded check commands and host-reported outcomes."""

import re
import shlex
import unicodedata


def _catalog():
    entries = {}

    def add(kind, source, *argv):
        code = "-".join(argv).replace(".", "dot")
        entries[tuple(argv)] = (code, kind, source)

    for python in ("python3", "python"):
        for directory in ((), ("-s", "tests")):
            for verbosity in ((), ("-q",), ("-v",)):
                add("test", "unittest", python, "-m", "unittest", "discover", *directory, *verbosity)
        for verbosity in ((), ("-q",), ("-v",)):
            add("test", "pytest", python, "-m", "pytest", *verbosity)
    for verbosity in ((), ("-q",), ("-v",)):
        add("test", "pytest", "pytest", *verbosity)
    for manager in ("npm", "pnpm", "yarn"):
        add("test", "generic", manager, "test")
        for kind in ("test", "lint", "typecheck", "build"):
            add(kind, "generic", manager, "run", kind)
    for kind, argv in (
        ("test", ("go", "test", "./...")), ("test", ("cargo", "test")),
        ("build", ("cargo", "build")), ("typecheck", ("cargo", "check")),
        ("lint", ("cargo", "clippy")), ("test", ("./gradlew", "test")),
        ("build", ("./gradlew", "assemble")), ("lint", ("ruff", "check", ".")),
        ("lint", ("python3", "-m", "ruff", "check", ".")), ("typecheck", ("mypy", ".")),
        ("typecheck", ("tsc", "--noEmit")),
    ):
        add(kind, "generic", *argv)
    return entries


COMMANDS = _catalog()
BY_CODE = {code: (argv, kind, source) for argv, (code, kind, source) in COMMANDS.items()}
KINDS = ("test", "lint", "typecheck", "build")
_PYTHON_CHECK = re.compile(
    r"(?:PYTHONDONTWRITEBYTECODE=1[ \t]+)?(python3?)[ \t]+(?:-B[ \t]+)?(-m[ \t]+.*)"
)


def recognize(command):
    if type(command) is not str or not 0 < len(command) <= 256 or "\n" in command or "\r" in command:
        return None
    try:
        argv = tuple(shlex.split(command))
    except ValueError:
        return None
    direct = COMMANDS.get(argv)
    if direct is not None:
        return direct
    # Bytecode suppression changes cache writes without changing the check.
    # Match the literal shell prefix before parsing the remaining arguments.
    wrapped = _PYTHON_CHECK.fullmatch(command.strip())
    if wrapped is None:
        return None
    return COMMANDS.get((wrapped[1], *shlex.split(wrapped[2])))


def recognize_scoped(command):
    """Recognize one catalog check, optionally preceded by a literal cd and &&."""
    if type(command) is not str or not 0 < len(command) <= 256 or "\n" in command or "\r" in command:
        return None, None
    direct = recognize(command)
    if direct is not None:
        return direct, None
    match = re.fullmatch(r"cd[ \t]+(.+?)[ \t]*&&[ \t]*(.+)", command)
    if match is None:
        return None, None
    try:
        directory = shlex.split(match.group(1))
    except ValueError:
        return None, None
    spec = recognize(match.group(2))
    if len(directory) == 1 and spec is not None:
        return spec, directory[0]
    return None, None


_UNITTEST_OK = re.compile(r"(?:^|\n)Ran [1-9]\d* tests? in [\d.]+s\s+OK\s*\Z")
_PYTEST_OK = re.compile(r"(?:^|\n)=*\s*[1-9]\d* passed(?:, \d+ (?:warnings?|skipped|deselected))* in [\d.]+s\s*=*\s*\Z")


def outcome(host, event_name, response, report_kind):
    if event_name == "PostToolUseFailure":
        return "failed"
    if event_name != "PostToolUse":
        return "unknown"
    if type(response) is dict:
        if any(response.get(name) for name in ("interrupted", "timed_out", "timedOut", "backgroundTaskId",
                                                "background_task_id", "running", "isImage", "killed")):
            return "unknown"
        code = response.get("exit_code", response.get("exitCode"))
        if type(code) is int:
            return "host_success" if code == 0 else "failed"
        if (host == "claude-code" and response.get("interrupted") is False and response.get("isImage") is False
                and type(response.get("stdout")) is str and type(response.get("stderr")) is str):
            return "host_success"
        return "unknown"
    if host != "codex" or type(response) is not str or len(response) > 256_000:
        return "unknown"
    recognizer = {"unittest": _UNITTEST_OK, "pytest": _PYTEST_OK}.get(report_kind)
    if recognizer and recognizer.search(response):
        return "reported_success"
    if recognizer and re.search(r"(?:^|\n)(?:FAILED \(|=+\s*\d+ failed|\d+ failed\b)", response):
        return "failed"
    return "unknown"


_WORDS = {
    "test": (r"\b(?:tests?|unittest|pytest|regression(?: tests?)?)\b", ("测试", "单测", "回归用例", "回归测试")),
    "lint": (r"\b(?:lint(?:ing)?|ruff|clippy|eslint)\b", ("静态检查", "代码规范", "代码检查", "lint")),
    "typecheck": (r"\b(?:type[- ]?check(?:ing)?|mypy|tsc)\b", ("类型检查", "类型校验")),
    "build": (r"\b(?:build|compile|compilation|assemble)\b", ("构建", "编译", "打包")),
}
_NEGATIVE = re.compile(r"\b(?:do not|don't|don’t|dont|never|skip|without)\b|不要|别跑|别执行|跳过|无需|禁止|不用|不必")
_ALL = re.compile(r"\b(?:all checks|project checks|validation checks|verify the project)\b|全部检查|所有检查|完整校验")


def recall_kinds(query):
    if type(query) is not str or not 0 < len(query) <= 512:
        return (), None
    normalized = unicodedata.normalize("NFKC", query).casefold().strip()
    if _NEGATIVE.search(normalized):
        return (), None
    if normalized in KINDS:
        return (normalized,), "exact"
    if _ALL.search(normalized):
        return KINDS, "lexical"
    matches = tuple(kind for kind, (pattern, phrases) in _WORDS.items()
                    if re.search(pattern, normalized) or any(phrase in normalized for phrase in phrases))
    return matches, "lexical" if matches else None
