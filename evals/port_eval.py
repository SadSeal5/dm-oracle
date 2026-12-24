"""Score ``port`` on a labelled porting set (see ``make_port_eval.py``).

    git worktree add /tmp/port-source e6ee16ce9c    # in PsychonautStationMy
    git worktree add /tmp/port-target 934f599f2c
    oracle -r /tmp/port-source index && oracle -r /tmp/port-target index
    python evals/port_eval.py --source /tmp/port-source --target /tmp/port-target

Two numbers per set:

* **recall**: of the names that are certainly missing in the target, how many
  the report names. Split into procs, defines, types and vars.
* **false alarms**: control procs, identical in both trees, for which the report
  still claims something is missing.

Work on ``port_dev``. ``port_test`` is the control set: run it before a PR with
``--set port_test``, and do not read its misses.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from oracle import port_deps, store  # noqa: E402
from oracle.config import RepoPaths  # noqa: E402

KINDS = ("procs", "defines", "types", "vars")


def reported_names(needs: port_deps.Dependencies) -> set[str]:
    """Everything a port report says the target lacks, as bare names and type paths."""
    return {
        *(path.rsplit("/", 1)[-1] for path in needs.callees),
        *(signal.define for signal in needs.signals if not signal.defined),
        *(define.name for define in needs.defines),
        *needs.types,
        *(re.split(r"[/.]", name)[-1] for name in needs.vars),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--source", type=Path, required=True, help="Indexed newer tree.")
    parser.add_argument("--target", type=Path, required=True, help="Indexed older tree.")
    parser.add_argument("--set", dest="name", default="port_dev", help="Set name in evals/.")
    parser.add_argument("--misses", action="store_true", help="List what was missed (port_dev only).")
    args = parser.parse_args()
    if args.misses and args.name != "port_dev":
        parser.error("only the misses of port_dev may be read")

    data = json.loads((ROOT / "evals" / f"{args.name}.json").read_text(encoding="utf-8"))
    conns = [store.connect_readonly(RepoPaths.discover(root).db_path) for root in (args.source, args.target)]

    def report(symbol: str) -> set[str]:
        return reported_names(port_deps.dependencies(conns[1], args.target, conns[0], args.source, symbol, "proc"))

    hits = dict.fromkeys(KINDS, 0)
    totals = dict.fromkeys(KINDS, 0)
    complete = 0
    for case in data["cases"]:
        names = report(case["symbol"])
        missed = []
        for kind in KINDS:
            wanted = case["needs"][kind]
            totals[kind] += len(wanted)
            found = [name for name in wanted if name in names]
            hits[kind] += len(found)
            missed += [f"{kind[:-1]} {name}" for name in wanted if name not in names]
        complete += not missed
        if missed and args.misses:
            print(f"  {case['symbol']}: {', '.join(missed)}")
    alarms = [symbol for symbol in data["controls"] if report(symbol)]
    if args.misses:
        for symbol in alarms:
            print(f"  false alarm: {symbol}")

    print(f"{args.name}: {len(data['cases'])} cases, {len(data['controls'])} controls")
    for kind in KINDS:
        share = hits[kind] / totals[kind] if totals[kind] else 1.0
        print(f"  recall {kind:<8} {hits[kind]:>4} / {totals[kind]:<4} {share:.1%}")
    everything, wanted_all = sum(hits.values()), sum(totals.values())
    print(f"  recall {'all':<8} {everything:>4} / {wanted_all:<4} {everything / wanted_all:.1%}")
    print(f"  complete reports {complete} / {len(data['cases'])}")
    print(f"  false alarms {len(alarms)} / {len(data['controls'])}")


if __name__ == "__main__":
    main()
