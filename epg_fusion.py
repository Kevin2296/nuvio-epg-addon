"""Conservative XMLTV source fusion.

Match only stable XMLTV identifiers with compatible names and timeslots.
Never guess between broadcasters based solely on an abbreviated name.
"""
from __future__ import annotations

from heapq import merge
import re
import unicodedata

QUALITY = re.compile(r'\b(?:hd|fhd|uhd|sd|4k|8k|hevc|backup|1080p|720p)\b', re.I)


def normalized(name: str) -> str:
    name = unicodedata.normalize('NFKD', name).casefold()
    name = ''.join(ch for ch in name if not unicodedata.combining(ch))
    # Preserve premium/timeshift markers (e.g. Canal+ and TVP +1).
    name = name.replace('+', ' plus ')
    name = QUALITY.sub(' ', name)
    return ''.join(ch for ch in name if ch.isalnum())


def details_score(item: tuple) -> tuple:
    fields = list(item[3:]) + ['', '', '', '']
    desc, category, subtitle, episode = fields[:4]
    return (bool(desc), len(desc), bool(subtitle), bool(category), bool(episode))


def combine_programmes(primary: list, secondary: list) -> tuple[list, dict]:
    """Append genuinely missing, nonoverlapping broadcasts; enrich same-title duplicates.

    The main feed remains authoritative about programme identity and times.
    A secondary broadcast with the same time but different title never replaces it.
    """
    order = lambda p: p[:2]
    accepted = sorted(primary, key=order)
    additions = []
    first = 0
    enriched = 0
    conflicts = 0
    for candidate in sorted(secondary, key=order):
        start, end, title = candidate[:3]
        while first < len(accepted) and accepted[first][1] <= start:
            first += 1
        clashes = []
        if additions and additions[-1][1] > start:
            clashes.append((additions, len(additions) - 1))
        for index in range(first, len(accepted)):
            existing = accepted[index]
            if existing[0] >= end:
                break
            if existing[1] > start:
                clashes.append((accepted, index))
                if len(clashes) == 2:
                    break
        if clashes:
            if len(clashes) == 1:
                entries, i = clashes[0]
                existing = entries[i]
                if existing[0] == start and existing[1] == end and normalized(existing[2]) == normalized(title):
                    # Enrich individual fields while keeping primary title, time
                    # and already-present values. Never replace a known genre with
                    # a different source's unrelated guess.
                    current = list(existing) + [''] * max(0, 7 - len(existing))
                    incoming = list(candidate) + [''] * max(0, 7 - len(candidate))
                    changed = False
                    for index in range(3, 7):
                        if incoming[index] and (
                            not current[index] or
                            (index == 3 and len(incoming[index]) > len(current[index]))
                        ):
                            current[index] = incoming[index]
                            changed = True
                    if changed:
                        entries[i] = tuple(current)
                        enriched += 1
                    continue
            conflicts += 1
            continue
        additions.append(candidate)
    return list(merge(accepted, additions, key=order)), {
        'programmes_added': len(additions), 'metadata_enriched': enriched,
        'overlap_conflicts': conflicts
    }


def combine_channels(primary: dict, secondary: dict) -> tuple[dict, dict]:
    """Merge schedules only when channel ID AND normalized display name agree."""
    merged = {cid: {**item, 'programmes': list(item['programmes'])}
              for cid, item in primary.items()}
    report = {'channels_added': 0, 'channels_merged': 0,
              'channels_rejected_name_conflict': 0,
              'programmes_added': 0, 'metadata_enriched': 0, 'overlap_conflicts': 0}
    for cid, item in secondary.items():
        if cid not in merged:
            merged[cid] = {**item, 'programmes': list(item['programmes'])}
            report['channels_added'] += 1
            continue
        if not normalized(item['name']) or normalized(item['name']) != normalized(merged[cid]['name']):
            report['channels_rejected_name_conflict'] += 1
            continue
        shows, stats = combine_programmes(merged[cid]['programmes'], item['programmes'])
        merged[cid]['programmes'] = shows
        report['channels_merged'] += 1
        for key, value in stats.items():
            report[key] += value
    return merged, report



def combine_regional_channels(primary: dict, secondary: dict) -> tuple[dict, dict]:
    """Cross-ID enrichment only with unique names and independent schedule evidence.

    Keep both original IDs for playlist compatibility. Never infer a match from
    an abbreviation or from schedule length. Exact-ID fusion remains unchanged.
    """
    merged, report = combine_channels(primary, secondary)
    report['cross_id_matches'] = 0

    def identity(item):
        # A plus sign distinguishes timeshift and premium channel variants.
        return normalized(item['name'])

    def index(channels):
        result = {}
        for cid, item in channels.items():
            key = identity(item)
            if key:
                result.setdefault(key, []).append(cid)
        return result

    left, right = index(primary), index(secondary)
    for key, ids in left.items():
        others = right.get(key, [])
        if len(ids) != 1 or len(others) != 1:
            continue
        a, b = ids[0], others[0]
        if a == b or a in secondary or b in primary:
            continue
        # Reject explicit non-quality variants even if the display names agree.
        def variant(cid):
            return cid.partition('@')[2].casefold()
        if any(variant(cid) not in ('', 'hd', 'sd', 'fhd', 'uhd', '4k', '8k') for cid in (a, b)):
            continue
        slots = {(p[0], p[1], normalized(p[2])) for p in primary[a]['programmes']}
        evidence = {normalized(p[2]) for p in secondary[b]['programmes']
                    if (p[0], p[1], normalized(p[2])) in slots and normalized(p[2])}
        if len(evidence) < 2:
            continue
        shows, stats = combine_programmes(merged[a]['programmes'], merged[b]['programmes'])
        merged[a]['programmes'] = shows
        # Keep the secondary ID usable, retaining the primary schedule precedence.
        merged[b]['programmes'] = list(shows)
        report['cross_id_matches'] += 1
        for field, value in stats.items():
            report[field] += value
    return merged, report
