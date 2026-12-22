"""What differs between two stored schemas: the change log of a version (design spec B.5, ``changes_json``).

``changes_between(previous, proposed)`` takes two canonical schema dicts (``spec.canonical_dict``) and returns a list
of ``{"kind", "path"}``: which parts were added, removed, changed or reordered. Only names from the validator's
patterns appear in a path, never a text the owner wrote. It does not judge a change; which changes are allowed once
there are annotations is the evolution rules' job (card P1-5).

Pure Python 3.7, no Django.
"""


def _entry(kind, path):
    return {"kind": kind, "path": path}


def _list_changes(previous, proposed, singular, plural):
    old = {item["name"]: item for item in previous}
    new = {item["name"]: item for item in proposed}
    changes = [
        _entry(singular + "_removed", "%s.%s" % (plural, name))
        for name in old
        if name not in new
    ]
    for name, item in new.items():
        if name not in old:
            changes.append(_entry(singular + "_added", "%s.%s" % (plural, name)))
        elif old[name] != item:
            changes.append(_entry(singular + "_changed", "%s.%s" % (plural, name)))
    if [name for name in old if name in new] != [name for name in new if name in old]:
        changes.append(_entry(plural + "_reordered", plural))
    return changes


def changes_between(previous, proposed):
    changes = [
        _entry(key + "_changed", key)
        for key in ("title", "instructions")
        if previous[key] != proposed[key]
    ]
    changes += _list_changes(previous["fields"], proposed["fields"], "field", "fields")
    changes += _list_changes(
        previous["questions"], proposed["questions"], "question", "questions"
    )
    return changes
