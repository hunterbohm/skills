#!/usr/bin/env python3
"""Advisory ledger for the ask-hormozi skill — durable state across sessions.

One ledger per business at <root>/<business-slug>/advisory.json.

The root is resolved in this order, so it survives sessions and does not
depend on any single agent runtime's memory:

  1. $ASK_HORMOZI_ADVISORY_ROOT
  2. the root recorded in $XDG_CONFIG_HOME/ask-hormozi/config.json
     (default: ~/.config/ask-hormozi/config.json)

Exit codes: 0 ok · 2 usage or validation error · 3 no root recorded
            · 4 no ledger for that business

Stdlib only. Writes are atomic (temp file + rename).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import re
import shutil
import sys

SLUG_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
BRANCHES = ("advise", "audit")
CONSTRAINTS = ("leads", "sales", "delivery", "profit", "offer", "focus")
STATUSES = ("open", "tried", "done", "dropped")
FIT = ("direct", "translate", "override")

# What a shell leaves of "$4,500/month", "$2.5k" or "$100/mo" in double quotes: ",500/month", ".5k", "00/mo".
SHELL_ATE_PRICE = re.compile(r"(?:^|(?<!\d)[\s(\[=~])(?:,\d{3}(?!\d)|\.\d+[kKmM]\b|0{1,3}/)")
FIELDS = {"branch", "summary", "constraint", "evidence", "action", "framework", "fit", "model", "correction", "index", "status", "result"}
HISTORY = ("constraint_history", "prescriptions", "runs")
RECENT = 3

SCHEMA_KEYS = {
    "business", "fit", "model", "constraint_history",
    "prescriptions", "corrections", "runs",
}


def external_state_path(path: pathlib.Path) -> pathlib.Path:
    """Keep mutable state outside replaceable skill packages, including symlinks."""
    lexical = path.expanduser().absolute()
    resolved = lexical.resolve()
    script = pathlib.Path(__file__).absolute()
    protected = {script.parent.parent, script.resolve().parent.parent}
    # Installers may replace the entire skills collection, not just this package.
    for package in tuple(protected):
        protected.update(parent for parent in package.parents if parent.name == "skills")
    for candidate in (lexical, resolved):
        if any(candidate == root or root in candidate.parents for root in protected):
            die("business memory and its config must live outside the skill installation. "
                "Copy any existing history to a separate data folder before updating; "
                "then record that folder with root --set. Nothing was moved or deleted.")
        if any((parent / "SKILL.md").is_file() for parent in (candidate, *candidate.parents)):
            die("business memory and its config cannot live inside a skill package. "
                "Copy existing history to a separate data folder before updating; "
                "then record that folder with root --set. Nothing was moved or deleted.")
    return resolved


def config_path() -> pathlib.Path:
    base = os.environ.get("XDG_CONFIG_HOME") or pathlib.Path.home() / ".config"
    return external_state_path(pathlib.Path(base) / "ask-hormozi" / "config.json")


def read_config() -> dict:
    p = config_path()
    if not p.is_file():
        return {}
    try:
        config = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        die(f"config at {p} is not valid JSON: {exc}")
    if not isinstance(config, dict):
        die(f"config at {p} must be a JSON object")
    return config


def write_json(path: pathlib.Path, payload: dict) -> None:
    path = external_state_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = external_state_path(path.with_suffix(path.suffix + ".tmp"))
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if path.exists():
        shutil.copymode(path, tmp)  # a ledger the owner made private stays private
    tmp.replace(path)


def save(slug: str, data: dict) -> pathlib.Path:
    """Write the ledger, then read the file back, so "saved" in the output is a fact and needs no second call."""
    path = ledger_path(slug)
    write_json(path, data)
    if load(slug) != data:
        die(f"{path} does not hold what was just written. Open it and check before you say anything was saved.")
    return path


def die(msg: str, code: int = 2):
    print(f"ledger: {msg}", file=sys.stderr)
    raise SystemExit(code)


def today() -> str:
    return dt.date.today().isoformat()


def resolve_root(require_exists: bool = True) -> pathlib.Path:
    raw = os.environ.get("ASK_HORMOZI_ADVISORY_ROOT") or read_config().get("advisory_root")
    if not raw:
        die("no advisory root recorded. Ask the owner where ledgers should live, "
            "then run: ledger.py root --set <path>", 3)
    root = external_state_path(pathlib.Path(raw))
    if require_exists and not root.is_dir() and os.environ.get("ASK_HORMOZI_ADVISORY_ROOT"):
        die(f"the folder in $ASK_HORMOZI_ADVISORY_ROOT does not exist: {root}\n"
            "        If it is new, create it and run this again. If it should already hold history, "
            "it moved or its drive is not mounted: ask the owner, never start an empty one.", 3)
    if require_exists and not root.is_dir():
        die(f"recorded advisory root does not exist: {root}\n"
            "        Ask the owner again, then re-record it with root --set "
            "(do not silently start a fresh ledger elsewhere).", 3)
    return root


def fields_from_stdin(argv: list[str]) -> list[str]:
    """Replace --stdin with one option per "name: value" line, so no shell ever reads the text.

    A line that starts with no field name continues the line above it. Only `model` may come twice: the parser would keep the last of two.
    """
    if "--stdin" not in argv:
        return argv
    options: list[str] = []
    sys.stdin.reconfigure(encoding="utf-8")  # on Windows a pipe is read in the system's code page: "€" is saved as "â‚¬" and "”" stops the save
    for line in sys.stdin.read().splitlines():
        field = re.match(r"([A-Za-z]+): *(.*)", line)
        name = field and field[1].lower()
        if name in FIELDS:
            if name != "model" and any(option.startswith(f"--{name}=") for option in options):
                die(f"two '{name}:' lines, nothing was saved. Put both in one line")
            options.append(f"--{name}={field[2]}")
        elif line.strip():
            if not options:
                die('--stdin expects "name: value" lines, such as "summary: one line"')
            options[-1] += " " + line.strip()
    return [arg for arg in argv if arg != "--stdin"] + options


def check_prices(args) -> None:
    texts = [args.summary, args.evidence, args.action, args.framework, args.correction, *(args.model or [])] if args.cmd == "append" else [args.result]
    damaged = [text for text in texts if text and SHELL_ATE_PRICE.search(text)]
    if damaged and not args.as_written:
        die("a price looks cut off by the shell, nothing was saved:\n          " + "\n          ".join(damaged) +
            "\n        Send the text with --stdin and a quoted heredoc (<<'EOF'), or pass --as-written if it is right.")


def ledger_path(slug: str) -> pathlib.Path:
    if not SLUG_RE.fullmatch(slug):
        die(f"'{slug}' is not a kebab-case business slug")
    return external_state_path(resolve_root() / slug / "advisory.json")


def load(slug: str) -> dict:
    p = ledger_path(slug)
    if not p.is_file():
        die(f"no ledger for '{slug}' at {p}. Offer to start one: ledger.py init {slug}", 4)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        die(f"{p} is not valid JSON: {exc}")
    validate(data, p)
    return data


def validate(data: dict, where: pathlib.Path) -> None:
    if not isinstance(data, dict):
        die(f"{where}: expected a JSON object")
    missing = SCHEMA_KEYS - set(data)
    if missing:
        die(f"{where}: missing key(s): {', '.join(sorted(missing))}")
    for key in ("constraint_history", "prescriptions", "corrections", "runs"):
        if not isinstance(data[key], list):
            die(f"{where}: '{key}' must be a list")
    if not isinstance(data["model"], dict):
        die(f"{where}: 'model' must be an object")
    for i, presc in enumerate(data["prescriptions"]):
        if not isinstance(presc, dict) or presc.get("status") not in STATUSES:
            die(f"{where}: prescriptions[{i}].status must be one of {'|'.join(STATUSES)}")


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------
def cmd_root(args) -> None:
    if args.set:
        new = external_state_path(pathlib.Path(args.set))
        cfg = read_config()
        old = cfg.get("advisory_root")
        if old and str(new) != old and not args.force:
            die(f"a different advisory root is already recorded:\n"
                f"          {old}\n"
                "        Moving it orphans existing ledgers. Confirm with the owner "
                "that the old history is moved or intentionally abandoned, then "
                "re-run with --force.")
        new.mkdir(parents=True, exist_ok=True)
        cfg["advisory_root"] = str(new)
        write_json(config_path(), cfg)
        print(f"advisory root recorded: {new}")
        return
    print(resolve_root())


def cmd_list(args) -> None:
    root = resolve_root()
    found = sorted(p.parent.name for p in root.glob("*/advisory.json"))
    print("\n".join(found) if found else "(no ledgers yet)")


def cmd_init(args) -> None:
    p = ledger_path(args.slug)
    if p.exists():
        die(f"a ledger already exists at {p} — open it instead of starting a new one")
    ledger = {
        "business": args.business or args.slug,
        "fit": args.fit or "",
        "model": {"offer": "", "price": None, "customers_per_month": None,
                  "cac": None, "gp_first_30d": None, "churn": "", "as_of": ""},
        "constraint_history": [],
        "prescriptions": [],
        "corrections": [],
        "runs": [],
    }
    write_json(p, ledger)
    print(f"created {p}")


def print_brief(slug, data) -> None:
    # What must shape the answer comes first, one record per line: a reader that stops early still sees the corrections.
    view = {key: data[key] for key in ("business", "fit", "corrections", "model", "_open_prescriptions")}
    constraints = [c["constraint"] for c in data["constraint_history"] if isinstance(c, dict) and isinstance(c.get("constraint"), str)]
    view["_constraint_counts"] = {c: constraints.count(c) for c in dict.fromkeys(constraints)}
    older = {key: len(data[key]) - RECENT for key in HISTORY if len(data[key]) > RECENT}
    if older:
        view["_older"] = ", ".join(f"{n} {key}" for key, n in older.items()) + f" not shown; open {slug} --all prints everything"
    view.update({key: data[key][-RECENT:] for key in HISTORY})
    view.update({key: value for key, value in data.items() if key not in view})

    def lines(value) -> str:
        one = lambda v: json.dumps(v, ensure_ascii=False)
        if isinstance(value, list) and value:
            return "[\n" + ",\n".join("    " + one(v) for v in value) + "\n  ]"
        if isinstance(value, dict) and value:
            return "{\n" + ",\n".join(f"    {one(k)}: {one(v)}" for k, v in value.items()) + "\n  }"
        return one(value)
    print("{\n" + ",\n".join(f"  {json.dumps(key)}: {lines(value)}" for key, value in view.items()) + "\n}")


def cmd_open(args) -> None:
    data = load(args.slug)
    data["_open_prescriptions"] = [
        dict(p, index=i) for i, p in enumerate(data["prescriptions"])
        if p.get("status") in ("open", "tried")
    ]
    if not args.all:
        return print_brief(args.slug, data)
    print(json.dumps(data, indent=2, ensure_ascii=False))


def cmd_append(args) -> None:
    if args.evidence and not args.constraint:
        die("--evidence is saved with a constraint; add --constraint")
    if args.framework and not args.action:
        die("--framework is saved with an action; add --action")
    check_prices(args)
    data = load(args.slug)
    unresolved = [i for i, p in enumerate(data["prescriptions"])
                  if p.get("status") == "open"]
    if unresolved and not args.allow_unresolved:
        die("open prescription(s) at index "
            f"{', '.join(map(str, unresolved))} have no recorded result. "
            "Resolve only when the owner supplies an outcome, or pass --allow-unresolved "
            "when prior advice is unrelated or its result is unavailable.")
    named = set()
    for pair in args.model or []:
        key, _, value = (part.strip() for part in pair.partition("="))
        if not _:
            die(f"--model expects key=value, got '{pair}'")
        if key in named:
            die(f"two values for '{key}', nothing was saved. Send one")
        named.add(key)
        data["model"][key] = value
        data["model"]["as_of"] = today()
    if args.fit:
        data["fit"] = args.fit
    if args.constraint:
        data["constraint_history"].append(
            {"date": today(), "constraint": args.constraint, "evidence": args.evidence or ""})
    if args.action:
        data["prescriptions"].append(
            {"date": today(), "constraint": args.constraint or "", "action": args.action,
             "framework": args.framework or "", "status": "open", "result": ""})
    if args.correction:
        data["corrections"].append({"date": today(), "rule": args.correction})
    data["runs"].append({"date": today(), "branch": args.branch, "summary": args.summary})
    path = save(args.slug, data)
    print(f"appended run {len(data['runs'])} to {path}\nsaved, read back and valid. Compare every price with what you meant:")
    for name in ("summary", "constraint", "evidence", "action", "framework", "correction", "fit"):
        if getattr(args, name):
            print(f"  {name}: {getattr(args, name)}")
    for pair in args.model or []:
        print(f"  model: {pair}")


def cmd_resolve(args) -> None:
    check_prices(args)
    data = load(args.slug)
    if not 0 <= args.index < len(data["prescriptions"]):
        die(f"no prescription at index {args.index} "
            f"(ledger has {len(data['prescriptions'])})")
    presc = data["prescriptions"][args.index]
    presc["status"] = args.status
    presc["result"] = args.result
    save(args.slug, data)
    print(f"prescription {args.index} -> {args.status}\nsaved, read back and valid. Compare every price with what you meant:\n  result: {args.result}")


def cmd_validate(args) -> None:
    p = ledger_path(args.slug)
    load(args.slug)
    print(f"{p}: valid")


def text_options(p) -> None:
    p.add_argument("--stdin", action="store_true", help='read the text as "name: value" lines, one option per line')
    p.add_argument("--as-written", action="store_true", help="save text that looks like a price the shell cut off")


def main() -> None:
    ap = argparse.ArgumentParser(prog="ledger.py", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("root", help="show or record where ledgers live")
    p.add_argument("--set", metavar="PATH")
    p.add_argument("--force", action="store_true", help="allow moving an existing root")
    p.set_defaults(func=cmd_root)

    p = sub.add_parser("list", help="list businesses with a ledger")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("init", help="start a ledger for a business")
    p.add_argument("slug")
    p.add_argument("--business", help="display name")
    p.add_argument("--fit", choices=FIT)
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("open", help="read a ledger: corrections, facts and open advice first, then recent history")
    p.add_argument("slug")
    p.add_argument("--all", action="store_true", help="print the whole history")
    p.set_defaults(func=cmd_open)

    p = sub.add_parser("append", help="record this run (the write rule)")
    p.add_argument("slug")
    p.add_argument("--branch", choices=BRANCHES, required=True)
    p.add_argument("--summary", required=True)
    p.add_argument("--constraint", choices=CONSTRAINTS)
    p.add_argument("--evidence")
    p.add_argument("--action", help="the one highest-leverage action given")
    p.add_argument("--framework")
    p.add_argument("--fit", choices=FIT)
    p.add_argument("--model", action="append", metavar="KEY=VALUE")
    p.add_argument("--correction")
    p.add_argument("--allow-unresolved", action="store_true",
                   help="preserve open advice when unrelated or its outcome is unavailable")
    text_options(p)
    p.set_defaults(func=cmd_append)

    p = sub.add_parser("resolve", help="record what happened to a prescription")
    p.add_argument("slug")
    p.add_argument("--index", type=int, required=True)
    p.add_argument("--status", choices=STATUSES, required=True)
    p.add_argument("--result", required=True)
    text_options(p)
    p.set_defaults(func=cmd_resolve)

    p = sub.add_parser("validate", help="check a ledger against the schema")
    p.add_argument("slug")
    p.set_defaults(func=cmd_validate)

    sys.stdout.reconfigure(encoding="utf-8")
    args = ap.parse_args(fields_from_stdin(sys.argv[1:]))
    args.func(args)


if __name__ == "__main__":
    main()
