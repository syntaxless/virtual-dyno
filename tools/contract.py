"""Checks the dyno's garage fields against Dragon Drive's ecosystem contract (syntaxless/dragon-drive, contract/).

    python tools/contract.py ../dragon-drive

Fails when CARMAP in index.html (dyno field id, Dragon Drive key, unit factor) or CARRANGE (the stored range) differ
from contract/fields.json. Nothing is loaded in a browser; it reads index.html as text.
"""
import json
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
LB = {"lb": "1/LBKG", "gal": "1/LGAL", "": "1", "m2": "1", "%": "1", "mm": "1", "in": "1", "lb per US gal": "1", "RPM per MPH": "1"}


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    fields = json.loads((pathlib.Path(sys.argv[1]) / "contract/fields.json").read_text())["fields"]
    page = (ROOT / "index.html").read_text(encoding="utf-8")
    errors = []
    carmap = {k: (i, f) for i, k, f in re.findall(r"\['(\w+)','(\w+)',([^,\]]+)", re.search(r"const CARMAP=(\[.*?\]\]);", page).group(1))}
    rng = {k: (float(a), float(b)) for k, a, b in re.findall(r"(\w+):\[([\d.]+),([\d.]+)\]", re.search(r"const CARRANGE=\{(.*?)\};", page).group(1))}
    for f in fields:
        if f["dyno"] is None:
            if f["key"] in carmap:
                errors.append(f"CARMAP maps {f['key']}, which the contract says the dyno does not use")
            continue
        if f["key"] not in carmap:
            errors.append(f"CARMAP has no {f['key']} (the dyno's #{f['dyno']})")
            continue
        fid, factor = carmap[f["key"]]
        if fid != f["dyno"]:
            errors.append(f"CARMAP maps {f['key']} to #{fid}, the contract says #{f['dyno']}")
        if factor != LB[f["dynoUnit"]]:
            errors.append(f"CARMAP converts {f['key']} with {factor}, expected {LB[f['dynoUnit']]} for {f['dynoUnit'] or 'no unit'}")
        if rng.get(f["key"]) != (float(f["min"]), float(f["max"])):
            errors.append(f"CARRANGE {f['key']} is {rng.get(f['key'])}, the contract says {f['min']}..{f['max']}")
        if not re.search(rf"\['{f['dyno']}',", page):
            errors.append(f"FIELDS has no #{f['dyno']}")
    for e in errors:
        print("FAIL", e)
    if not errors:
        print(f"Garage fields match the contract ({sum(1 for f in fields if f['dyno'])} used by the dyno).")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
