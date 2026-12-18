import json, re, urllib.request


def ver_key(v):
    return [
        int(x) if x.isdigit() else 0
        for x in re.split(r"[.]", re.sub(r"[^0-9.].*$", "", v))
    ]


def fetch(pkg):
    return json.load(
        urllib.request.urlopen(
            urllib.request.Request(
                f"https://pypi.org/pypi/{pkg}/json",
                headers={"User-Agent": "hub-spike/0.1"},
            ),
            timeout=60,
        )
    )


def admits37(rp):
    if not rp:
        return True
    # evaluate the common forms: ">=3.x", ">=3.x,<4", ">=3.7"
    ok = True
    for part in [p.strip() for p in rp.split(",")]:
        m = re.match(r"(>=|>|<=|<|!=|==)\s*([0-9.]+)(\.\*)?", part)
        if not m:
            continue
        op, v = m.group(1), [int(x) for x in m.group(2).split(".") if x]
        t = [3, 7]
        vv = v + [0] * (2 - len(v)) if len(v) < 2 else v
        c = (t > vv[:2]) - (t < vv[:2])
        if op == ">=" and c < 0:
            ok = False
        if op == ">" and c <= 0:
            ok = False
        if op == "<" and c >= 0:
            ok = False
        if op == "<=" and c > 0:
            ok = False
        if op == "==" and (c != 0) and not m.group(3):
            ok = False
    return ok


for pkg in [
    "huggingface_hub",
    "datasets",
    "pyarrow",
    "fsspec",
    "requests",
    "celery",
    "pandas",
    "numpy",
    "aiohttp",
    "hf-xet",
    "tqdm",
    "filelock",
    "pyyaml",
    "packaging",
    "typing_extensions",
]:
    d = fetch(pkg)
    best = None
    for v, files in d["releases"].items():
        if not files or all(f.get("yanked") for f in files):
            continue
        if re.search(r"(a|b|rc|dev)\d*$", v):
            continue
        usable = [
            f
            for f in files
            if not f.get("yanked") and admits37(f.get("requires_python"))
        ]
        if pkg == "pyarrow":
            usable = [
                f
                for f in usable
                if "cp37" in (f.get("python_version") or "")
                or "py3" in (f.get("python_version") or "")
                and f["filename"].endswith(".tar.gz") is False
                and "cp37" in f["filename"]
            ]
        if pkg == "numpy":
            usable = [f for f in usable if "cp37" in f["filename"]]
        if usable and (best is None or ver_key(v) > ver_key(best[0])):
            best = (v, usable[0].get("requires_python"), usable[0]["filename"])
    print(
        f"{pkg:18} latest {d['info']['version']:10} requires_python {d['info'].get('requires_python')!s:14} | last usable on 3.7: {best[0] if best else None} ({best[1] if best else ''}) {best[2] if best else ''}"
    )
