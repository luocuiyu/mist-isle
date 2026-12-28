"""Bounded, stable snapshots of the virtualized message list."""
import re

CLOCK = re.compile(r"(?:[01]?\d|2[0-3]):[0-5]\d")


def tail(view):
    view.clear_cache()
    count = view.get_child_count()
    rows = []
    for i in range(max(0,count-4),count):
        child = view.get_child_at_index(i)
        child.clear_cache()
        rows.append(child.get_name())
    view.clear_cache()
    if view.get_child_count() == count:
        return count, rows


def advanced(before, after):
    """Require the old tail immediately before one new bubble, optionally after a clock."""
    if not before or not after:
        return False
    count, old = before
    size, rows = after
    if (not rows or len(rows)>size or len(old)>count or len(rows)<min(3,size)
            or len(old)<min(3,count) or not old or not all(isinstance(x,str) for x in old+rows)):
        return False
    # A tall attachment can evict multiple visible rows (e.g. 9 -> 8).
    # A clock may itself be the last retained row; try literal overlap first.
    for gap in (1,2):
        if gap==2 and (len(rows)<3 or not CLOCK.fullmatch(rows[-2])):
            continue
        overlap = rows[:-gap]
        if size>count+gap or not any(overlap) or old[-len(overlap):]!=overlap:
            continue
        if size<=count or gap==2:
            if len(overlap)<min(2,count) or old==rows or old[:-1]==rows[:-1]:
                continue
            if size<count and (len(overlap)<2 or rows[-1]==old[-1]):
                continue
        return True
    return False
