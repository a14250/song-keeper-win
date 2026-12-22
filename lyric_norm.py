# -*- coding: utf-8 -*-
"""歌词规范化与问题检测。

负责把内嵌标签里常见的错误歌词还原成可用文本：
- 剥除被序列化成 Python list / tuple repr 的外层包裹（``['...']``）；
- 字面转义的 ``\\r\\n / \\n / \\r / \\t`` 还原为真实换行 / 空格；
- 清理 NULL / None / 暂无歌词 等占位；
- 折叠连续空行；
- 识别「纯音乐 / 器乐曲目」占位（无人声歌词，属正常）；
- 判定歌词格式：空 / 纯音乐 / LRC 时间轴 / 纯文本，并统计时间轴行数。
"""

import ast
import re

# 归一化后命中即视为空占位（不区分大小写）
EMPTY_TOKENS = {'', 'NULL', 'NONE', 'NAN', '暂无歌词', '暂无歌词。', '无歌词', '暂无'}
# 纯音乐 / 器乐占位：保留，但单独标记，避免误判为损坏
INSTRUMENTAL_PATTERNS = (
    re.compile(r'纯音乐[，,]?请欣赏'),
    re.compile(r'^纯音乐$'),
)

# LRC 时间轴行：[mm:ss.xx] / [mm:ss:xx]，毫秒 1~3 位，兼容尾部偏移 [mm:ss.xx-1]
_TIME_LINE = re.compile(
    r'^\s*\[\s*\d{1,2}:\d{1,2}(?:[.:]\d{1,3}(?:-\d+)?)?\]'
)
# 元信息头行：[ti:][ar:][al:][by:][offset:] 等，不计入正文
_META_LINE = re.compile(
    r'^\s*\[(?:ti|ar|al|by|offset|re|ve|length|offset|tool|version)\s*:'
)


def _unwrap_list_repr(text: str) -> str:
    """剥除被序列化成 Python list / tuple repr 的外层包裹。

    典型形态：``['[00:00.00] 作词 : 无\\n[00:00.00] ...']``。
    先尝试 ``ast.literal_eval`` 解析；失败再用正则去掉首尾括号与引号。
    解析出多个元素时按换行拼接。
    """
    if text is None:
        return ''
    s = str(text).strip()
    if not s:
        return ''
    # 仅在形态像 list/tuple repr 时尝试解析，避免误伤普通文本
    if s[:1] in '([{' and s[-1:] in ')]}':
        try:
            val = ast.literal_eval(s)
            if isinstance(val, (list, tuple)):
                parts = [str(x) for x in val if str(x).strip()]
                return '\n'.join(parts)
            if isinstance(val, str):
                return val
        except (ValueError, SyntaxError, TypeError):
            pass
        # 兜底：去掉首尾括号，再去掉首尾成对引号
        s = s[1:-1].strip()
        if len(s) >= 2 and s[0] in "'\"" and s[-1] == s[0]:
            s = s[1:-1]
    return s


def _strip_literal_escapes(text: str) -> str:
    """把字面两字符转义还原为真实字符，不影响 LRC 时间戳。"""
    if text is None:
        return ''
    s = str(text)
    # 顺序很重要：先处理组合 \r\n，再单独的 \r / \n / \t
    s = s.replace('\\r\\n', '\n').replace('\\r', '\r').replace('\\n', '\n').replace('\\t', ' ')
    return s


def normalize_lyric(text) -> str:
    """返回清洗后的歌词文本；无法识别的占位返回 ''。"""
    if text is None:
        return ''
    s = _unwrap_list_repr(text)
    s = _strip_literal_escapes(s)
    # 折叠 2 个及以上连续换行为 1 个
    s = re.sub(r'\n{2,}', '\n', s)
    s = '\n'.join(line.strip() for line in s.split('\n'))
    s = s.strip()
    if s.upper() in EMPTY_TOKENS:
        return ''
    return s


def is_instrumental(lyric: str) -> bool:
    """判断清洗后的歌词是否为纯音乐 / 器乐占位。"""
    if not lyric:
        return False
    return any(p.search(lyric) for p in INSTRUMENTAL_PATTERNS)


def _lines(lyric: str) -> list:
    return [ln for ln in (lyric or '').split('\n') if ln.strip()]


def has_timestamp(lyric: str) -> bool:
    """是否含 LRC 时间戳行。"""
    if not lyric:
        return False
    return any(_TIME_LINE.match(ln) for ln in _lines(lyric))


def count_timestamp_lines(lyric: str) -> int:
    """统计 LRC 时间轴行数（不含元信息头）。"""
    if not lyric:
        return 0
    n = 0
    for ln in _lines(lyric):
        if _META_LINE.match(ln):
            continue
        if _TIME_LINE.match(ln):
            n += 1
    return n


def lyric_format(lyric: str) -> str:
    """歌词格式分类：empty / instrumental / lrc / plain。"""
    if not lyric or not lyric.strip():
        return 'empty'
    if is_instrumental(lyric):
        return 'instrumental'
    return 'lrc' if has_timestamp(lyric) else 'plain'


def detect_issues(raw, normalized: str) -> list:
    """根据原始内嵌歌词与清洗结果，返回问题标签列表。

    标签：
    - wrapped_list    被 list/tuple repr 包裹（``['...']``）
    - literal_escape  仍含字面转义 \\n 等（清洗前）
    - placeholder     归一化后为空占位
    - no_lyric        无歌词字段 / 空
    - instrumental     纯音乐占位（提示，非损坏）
    - plain_text      有词但无时间戳
    - blank_heavy     连续空行过多
    """
    issues = []
    raw_s = '' if raw is None else str(raw)

    if not raw_s.strip():
        issues.append('no_lyric')
        return issues

    # 是否为 list/tuple repr 包裹
    stripped = raw_s.strip()
    looks_wrapped = (len(stripped) >= 2 and stripped[:1] in '([{'
                     and stripped[-1:] in ')]}'
                     and ("'" in stripped or '"' in stripped))
    if looks_wrapped:
        issues.append('wrapped_list')

    if ('\\n' in raw_s) or ('\\r' in raw_s) or ('\\t' in raw_s):
        issues.append('literal_escape')

    if not normalized:
        issues.append('placeholder')
        return issues

    if is_instrumental(normalized):
        issues.append('instrumental')
        return issues

    if not has_timestamp(normalized):
        issues.append('plain_text')

    if re.search(r'\n{2,}', raw_s):
        issues.append('blank_heavy')

    return issues


# 视为「需要修复」的问题标签（不含仅提示类的 instrumental）
FIXABLE_ISSUES = {
    'wrapped_list', 'literal_escape', 'placeholder',
    'no_lyric', 'plain_text', 'blank_heavy',
}


def describe_issue(issue: str) -> str:
    return {
        'wrapped_list': '被列表包裹需拆解',
        'literal_escape': '换行写成字面 \\n',
        'placeholder': '歌词为占位空词',
        'no_lyric': '未内嵌歌词',
        'instrumental': '纯音乐 / 器乐曲目',
        'plain_text': '纯文本歌词（无时间轴）',
        'blank_heavy': '空行重复过多',
        'read_error': '读取失败',
    }.get(issue, issue)
