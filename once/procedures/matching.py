"""Deterministic local matching for short, user-facing workflow topics."""

import re
import unicodedata
from pathlib import PurePosixPath


_SEPARATORS = re.compile(r"[-_\s]+")
_TOPIC_ALIASES = (
    ("validation", "input validation", "input checking", "input checks", "参数校验", "输入验证", "输入校验"),
    ("pagination", "page navigation", "page controls", "分页", "翻页"),
    ("serialization", "serialisation", "data encoding", "序列化", "数据编码"),
    ("caching", "cache", "memoization", "缓存", "记忆化"),
    ("localization", "localisation", "translation strings", "国际化", "本地化"),
    ("accessibility", "screen reader", "无障碍", "屏幕阅读器"),
)
_CONCEPTS = {alias: group for group in _TOPIC_ALIASES for alias in group}
_PATH = re.compile(r"(?<![A-Za-z0-9_./-])(?:/|(?:\.\.?/)+)?(?:[A-Za-z0-9_][A-Za-z0-9_.-]*/)*"
                   r"[A-Za-z_][A-Za-z0-9_-]*\.[A-Za-z][A-Za-z0-9]{0,9}(?![A-Za-z0-9_./-])"
                   r"|(?<![A-Za-z0-9_./-])(?:/|(?:\.\.?/)+)?(?:[A-Za-z0-9_][A-Za-z0-9_.-]*/)+[A-Za-z0-9_][A-Za-z0-9_.-]*")


def normalize(text):
    return _SEPARATORS.sub(" ", unicodedata.normalize("NFKC", text).casefold()).strip()


def _contains(topic, query):
    if topic.isascii():
        return re.search(r"(?<![a-z0-9])" + re.escape(topic) + r"(?![a-z0-9])", query) is not None
    return topic in query


def topic_rank(topics, query, *, semantic):
    """Rank phrase coverage ahead of alias-only coverage; count each concept once."""
    literal = set()
    aliases = set()
    specificity = 0
    for topic in topics:
        phrase = normalize(topic)
        if not phrase:
            continue
        group = _CONCEPTS.get(phrase, (phrase,)) if semantic else (phrase,)
        if _contains(phrase, query):
            literal.add(group[0])
            specificity = max(specificity, len(phrase))
        elif semantic and any(_contains(alias, query) for alias in group if alias != phrase):
            aliases.add(group[0])
    return len(literal), specificity, len(aliases - literal)


def path_rank(steps, query, scope):
    """Prefer explicit project-relative paths and reject conflicting file targets."""
    mentioned = set()
    for value in _PATH.findall(query):
        target = PurePosixPath(value)
        if ".." in target.parts:
            return -1
        if target.is_absolute():
            try:
                target = target.relative_to(scope)
            except ValueError:
                return -1
        mentioned.add(target.as_posix())
    if not mentioned:
        return 0
    paths = {step[field] for step in steps for field in ("anchor", "cwd") if field in step}
    matches = sum(any(path == target or path.startswith(target + "/") for path in paths) for target in mentioned)
    return matches if matches == len(mentioned) else -1
