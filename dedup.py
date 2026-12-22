# -*- coding: utf-8 -*-
"""去重分组与优选。

把扫描到的曲目按「归一化标题 + 艺人」聚成重复组，组内按音质打分选出
推荐保留的最佳版本（无损 > 高码率 > 低码率）。
"""

import re
import difflib

import tags

# 括号里的版本/演出标注，归一化时剔除，避免把同一首的 Live / 伴奏 / Remix 判成不同
_BRACKET = re.compile(r'[（(][^（）()]*[）)]')
# 标题尾部残留的版本词（去括号后再清）
_VERSION_WORDS = {
    'live', '伴奏', 'instrumental', 'remix', 'cover', '翻唱', '试听',
    '演唱会', '现场版', '官方版', '录音室版', '原版', '无损', 'flac',
}
_PUNCT = re.compile(r"[\s\-_.,!?'’\"·、，。！？/&:：;；]+")


def norm_text(text: str) -> str:
    """归一化标题 / 艺人：小写、去括号标注、去版本词、去标点空白。"""
    if not text:
        return ''
    s = str(text).lower()
    s = _BRACKET.sub(' ', s)
    s = _PUNCT.sub(' ', s)
    parts = [p for p in s.split() if p and p not in _VERSION_WORDS]
    return ' '.join(parts)


def _title_key(title: str) -> str:
    return norm_text(title)


def _artist_match(a: str, b: str) -> bool:
    na, nb = norm_text(a), norm_text(b)
    if not na or not nb:
        return True  # 艺人缺失时不据此拆散组
    if na == nb:
        return True
    # 一人多团 / 逗号分隔：任一片段重合即视为同艺人
    sa = set(na.split())
    sb = set(nb.split())
    return bool(sa & sb)


def _similar(a: str, b: str, threshold: float = 0.86) -> bool:
    if not a or not b:
        return False
    if a == b:
        return True
    return difflib.SequenceMatcher(None, a, b).ratio() >= threshold


def group_tracks(tracks: list) -> tuple:
    """对 inspect_track 报告列表分组，返回带 group_id / is_best 的成员列表与组摘要。

    每个成员 dict 补充：group_id, is_best, group_size。
    返回 (members, groups)。
    """
    members = list(tracks)
    groups: list[dict] = []
    group_index = {}  # 归一化标题 -> group 索引

    for idx, t in enumerate(members):
        tkey = _title_key(t.get('title', ''))
        matched = None
        if tkey:
            for gi, g in enumerate(groups):
                if _similar(g['title_key'], tkey) and _artist_match(t.get('artist', ''), g['artist']):
                    matched = gi
                    break
        if matched is None:
            gi = len(groups)
            groups.append({
                'group_id': gi,
                'title_key': tkey,
                'artist': t.get('artist', ''),
                'display_title': t.get('title', ''),
                'display_artist': t.get('artist', ''),
                'members': [idx],
            })
        else:
            groups[matched]['members'].append(idx)
            # 保留非空标题/艺人作为展示名
            if not groups[matched]['display_title'] and t.get('title'):
                groups[matched]['display_title'] = t['title']
            if not groups[matched]['display_artist'] and t.get('artist'):
                groups[matched]['display_artist'] = t['artist']

    # 组内优选：音质打分最高者为最佳版本
    summaries = []
    for gi, g in enumerate(groups):
        best_idx = None
        best_score = -1
        for mi in g['members']:
            t = members[mi]
            score = t.get('_quality_score')
            if score is None:
                score = tags.quality_score(*tags._open_audio(t['path']))
                t['_quality_score'] = score
            if score > best_score:
                best_score = score
                best_idx = mi
        for mi in g['members']:
            members[mi]['group_id'] = gi
            members[mi]['is_best'] = (mi == best_idx)
            members[mi]['group_size'] = len(g['members'])
        summaries.append({
            'group_id': gi,
            'title': g['display_title'],
            'artist': g['display_artist'],
            'size': len(g['members']),
            'best_path': members[best_idx]['path'],
            'members': [members[mi]['path'] for mi in g['members']],
        })

    return members, summaries
