#!/usr/bin/env python3
"""Thiel Fellowship roster log, screened for Canadian-connected fellows.

The Thiel Fellowship has no fellows directory: each class (about 20 a year,
usually announced in spring) is published once, in a press release and on
social media. So this script does not scrape; it ingests a roster file and
keeps research/thiel.json, so a new class only adds the people never seen.

    python3 scripts/thiel_sweep.py --import roster.json   # add new fellows, flag, cross-check the DB
    python3 scripts/thiel_sweep.py                        # report pending fellows
    python3 scripts/thiel_sweep.py --set 2016 "Jane Doe" <outcome> "note"

roster.json is a list of {"name", "class_year", "project", "project_url",
"hometown", "bio", "schools": [...], "source_url", "other_sources": [...],
"aka": [...]}. For a new class, build it from the announcement (name,
hometown, project; bios from the fellows' own pages where given).

Each fellow is flagged on hometown, bio and schools, and matched against the
database by name (and aka) and by project name or website. Outcomes: in-db,
pending (a Canadian signal, or a project that matches a DB entry
that does not list the fellow), no-canadian-link, plus the manual
added/held/excluded/out-of-scope. Bios are not stored, only the matched words
with a few words of context.
"""
import os
import re
import sys
import unicodedata

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from sweeplib import (CA_BIO, domain, load_db, load_log, log_path,  # noqa: E402
                      outcome_counts, save, school_flags, today)

LOG = log_path("thiel")
MANUAL = {"added", "held", "excluded", "out-of-scope"}


def key(year, name):
    n = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    return f"{year}:{re.sub(r'[^a-z0-9]+', '-', n).strip('-')}"


def context_flags(label, text):
    """One flag per field: the matched words plus a few words of context."""
    ms = list(CA_BIO.finditer(text or ""))
    if not ms:
        return []
    a, b = max(0, ms[0].start() - 40), min(len(text), ms[0].end() + 40)
    words = ", ".join(sorted({m.group(0) for m in ms}, key=str.lower))
    return [f"{label} [{words}]: …{text[a:b].strip()}…"]


def db_matches(f, by_dom, by_name, people):
    """(ids where this fellow is a listed founder, ids matching only the project name or site)."""
    founder = set()
    for n in [f["name"]] + [a.split(" (")[0] for a in f.get("aka", [])]:
        founder.update(people.get(n.lower(), []))
    project = set()
    proj = (f.get("project") or "").split(" (")[0].split(";")[0].strip().lower()
    if proj in by_name:
        project.add(by_name[proj])
    d = domain(f.get("project_url"))
    if d and d in by_dom:
        project.add(by_dom[d])
    return sorted(founder), sorted(project - founder)


def screen(f, entry, dbx):
    entry["flags"] = (context_flags("hometown", f.get("hometown")) + context_flags("bio", f.get("bio"))
                      + [f"school: {s}" for s in school_flags(f.get("schools") or [])])
    entry["db_ids"], entry["project_in_db"] = db_matches(f, *dbx)
    if entry.get("outcome") in MANUAL or entry.get("decided"):  # a decision made with --set stands
        return
    # A project-name match alone is a lead, not proof: names like Helios or Marble collide.
    entry["outcome"] = ("in-db" if entry["db_ids"] else
                        "pending" if entry["flags"] or entry["project_in_db"] else "no-canadian-link")


def main(argv):
    import json
    log = load_log(LOG, {"program": "Thiel Fellowship", "imports": [], "fellows": {}})
    _, by_dom, by_name, people = load_db()

    if "--set" in argv:
        i = argv.index("--set")
        k = key(argv[i + 1], argv[i + 2])
        log["fellows"][k].update(outcome=argv[i + 3], decided=today())
        if len(argv) > i + 4:
            log["fellows"][k]["note"] = argv[i + 4]
        save(log, LOG)
        return print(f"{k}: {argv[i + 3]}")

    if "--import" in argv:
        roster = json.load(open(argv[argv.index("--import") + 1]))
        new = []
        for f in roster:
            k = key(f["class_year"], f["name"])
            e = log["fellows"].get(k)
            if e is None:
                e = log["fellows"][k] = {
                    "name": f["name"], "class_year": f["class_year"], "aka": f.get("aka", []),
                    "project": f.get("project", ""), "project_url": f.get("project_url", ""),
                    "hometown": f.get("hometown", ""), "schools": f.get("schools", []),
                    "sources": [f["source_url"]] + f.get("other_sources", []) if f.get("source_url") else [],
                    "first_seen": today(), "outcome": None}
                new.append(k)
            screen(f, e, (by_dom, by_name, people))
        log["imports"].append({"date": today(), "fellows": len(roster), "new": len(new)})
        save(log, LOG)
        print(f"imported {len(roster)} fellows, {len(new)} new; outcomes: {outcome_counts(log['fellows'].values())}")

    pend = sorted((e for e in log["fellows"].values() if e["outcome"] == "pending"),
                  key=lambda e: (e["class_year"], e["name"]))
    print(f"\npending ({len(pend)}):")
    for e in pend:
        extra = f" | project matches DB entry {e['project_in_db']}, fellow not listed" if e["project_in_db"] else ""
        print(f"  {e['class_year']} {e['name']} | {e['project']}{extra}")
        for fl in e["flags"]:
            print(f"      {fl}")


if __name__ == "__main__":
    main(sys.argv[1:])
