"""只识别首个固定工作流中的无歧义日常请求。"""

import re
import unicodedata

from once.domain.flags import INTENT, KEY_PATTERN, valid_flag_key


_KEY = r"`?(?P<key>" + KEY_PATTERN + r")`?"
_CN_NOUN = r"(?:布尔实验配置|布尔实验|布尔开关|实验开关|实验配置)"
_CN_START = r"(?:请帮我|请你|帮我|请|麻烦你)?\s*(?:在当前项目中?\s*)?(?:新增|添加|新建)\s*(?:一个|一项|一条)?\s*"
_CN_END = r"\s*(?:[,，]?\s*默认(?:值)?\s*(?:设置为|设为|为|是|=|:|：)?\s*(?P<value>true|false|开启|关闭|开|关))?\s*[。！!.]?"
_EN_START = r"(?:(?:please|help me)\s+)?(?:add|create)\s+(?:a\s+)?(?:new\s+)?"
_EN_END = r"(?:\s*[,;]?\s*(?:with\s+)?default(?:\s+value)?\s*=?\s*(?P<value>true|false))?\s*[.!]?"
_FLAG_REQUESTS = (
    re.compile(_CN_START + _KEY + r"\s*" + _CN_NOUN + _CN_END, re.IGNORECASE),
    re.compile(_CN_START + _CN_NOUN + r"\s*[:：]?\s*" + _KEY + _CN_END, re.IGNORECASE),
    re.compile(_EN_START + r"boolean\s+(?:experiment\s+)?flag\s+" + _KEY + _EN_END, re.IGNORECASE),
)
_TRUE = ("true", "开启", "开")


def flag_request(prompt):
    if type(prompt) is not str or not 0 < len(prompt) <= 512 or "\n" in prompt or "\r" in prompt:
        return None
    for pattern in _FLAG_REQUESTS:
        match = pattern.fullmatch(prompt.strip())
        if match is None or not valid_flag_key(match["key"]):
            continue
        request = {"intent": INTENT, "key": match["key"]}
        if match["value"] is not None:
            request["default"] = match["value"].lower() in _TRUE
        return request
    return None


def explicit_teaching(prompt):
    if type(prompt) is not str or not 0 < len(prompt) <= 512 or "\n" in prompt or "\r" in prompt:
        return False
    # 此判断只路由到原宿主的教学 Skill，实际规则来源及范围仍由用户确认。
    return bool(re.fullmatch(r"(?:以后|今后|从现在起)[^。！？\n]{1,120}(?:模块)[^。！？\n]{0,80}默认[^。！？\n]{1,80}[。！!]?",
                             prompt.strip()))


def flag_related_prompt(prompt):
    """Keep ambiguous requests for the specialized flag workflow on its existing path."""
    if type(prompt) is not str:
        return False
    return bool(re.search(r"布尔实验|实验配置|实验开关|boolean\s+(?:experiment\s+)?flag", prompt, re.I)
                or ("开关" in prompt and re.search(KEY_PATTERN, prompt)))


def memory_question(prompt):
    """Route explicit memory management without collecting a new workflow."""
    if type(prompt) is not str or not 0 < len(prompt) <= 2048:
        return False
    query = unicodedata.normalize("NFKC", prompt).casefold().strip()
    query = re.sub(r"^(?:(?:please|can you|could you)\s+|(?:请帮我|麻烦你|帮我|请)\s*)+", "", query)
    action = (r"(?:show|list|why|what|explain|inspect|pause|resume|forget|remove|status|health)\b"
              r"|查看|列出|为什么|为何|查一下|暂停|恢复|删除|忘记|状态|学习是否正常|有没有学到"
              r"|(?:保存|记住|学到)了(?:什么|哪些)")
    if re.match(r"once\b", query):
        return re.match(action, query[4:].lstrip(" :：,，")) is not None
    subject = (r"\bonce (?:workflows?|memory|memories|learning|status|health)\b"
               r"|\b(?:has|does|did|is) once\b|\b(?:saved|remembered) (?:once )?workflows?\b"
               r"|once\s*(?:的|保存|学到|记住|学习|没有学到)|记住的经验|已保存的流程|已学到的经验")
    return bool(re.match(action, query) and re.search(subject, query))
