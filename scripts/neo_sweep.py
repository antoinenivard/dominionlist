#!/usr/bin/env python3
"""Incremental sweep of the Neo portfolio for Canadian-connected founders.

Neo's portfolio page (neo.com/portfolio) is a Bubble shell around an iframe,
portal.neo.com/embed/portfolio, a server-rendered Next.js page whose payload
carries every company (stable id, name, website, HQ, stage, description). It
does NOT name founders: the "Neo-connected folks" it lists are community
members who work there. So:
  1. a company whose website is in the database is in-db;
  2. a company whose website is a YC company gets its founders and schools from YC;
  3. the rest need their founders found by hand (LinkedIn company "People" page,
     filtered on "founder"), imported with --founders, then checked on LinkedIn
     like SPC (--queue, then --edu).
The log is research/neo.json; a re-run only reads companies it has not seen.

    python3 scripts/neo_sweep.py                  # read new companies, update the log
    python3 scripts/neo_sweep.py --dry-run        # report only
    python3 scripts/neo_sweep.py --need-founders  # companies whose founders are not yet known
    python3 scripts/neo_sweep.py --founders f.json    # import {"<slug>": [{"name", "linkedin", "title"}]}
    python3 scripts/neo_sweep.py --queue 20       # next 20 founders needing a LinkedIn check
    python3 scripts/neo_sweep.py --edu results.json   # import {"<linkedin url>": ["School", ...]}
    python3 scripts/neo_sweep.py --set <slug> <outcome> "note"

Company outcomes: in-db, pending (a Canadian signal to verify), no-founders
(founders not yet identified), unchecked (some founders' education not yet
known), no-canadian-link, out-of-scope (headquartered outside the US and
Canada), plus the manual added/held/excluded.
"""
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from sweeplib import (CA_BIO, YC, bio_flags, domain, get, load_db,  # noqa: E402
                      load_log, log_path, outcome_counts, save, school_flags,
                      today, yc_founder_schools, yc_props)

EMBED = "https://portal.neo.com/embed/portfolio"
LOG = log_path("neo")
NON_US = re.compile(r"munich|berlin|london|paris|bengaluru|bangalore|india|singapore", re.I)
MANUAL = {"added", "held", "excluded", "out-of-scope"}
# Website fields that are not the company's own domain.
NOT_A_SITE = {"linkedin.com", "docs.google.com", "notion.so", "x.com", "twitter.com", ""}


def company_list():
    """The companies array from the embed's React Server Components payload."""
    t = get(EMBED)
    s = ""
    for chunk in re.findall(r"self\.__next_f\.push\((\[.*?\])\)</script>", t, re.S):
        part = json.loads(chunk)
        if len(part) > 1 and isinstance(part[1], str):
            s += part[1]
    i = s.find('{"companies":')
    return json.JSONDecoder().raw_decode(s[i:])[0]["companies"] if i >= 0 else []


def yc_index():
    """website domain -> YC slug, from the yc-oss mirror of YC's directory."""
    allc = json.loads(get("https://yc-oss.github.io/api/companies/all.json") or "[]")
    return {domain(c.get("website")): c["slug"] for c in allc if c.get("website")}


def add_yc_founders(entry, yc_slug):
    c = yc_props(get(f"{YC}/companies/{yc_slug}")).get("company") or {}
    entry["yc_slug"] = yc_slug
    entry["founders"] = []
    for f in c.get("founders", []):
        schools = yc_founder_schools(f["user_id"])
        entry["founders"].append({  # no YC school data -> still needs a LinkedIn check
            "name": f["full_name"], "title": f.get("title") or "", "linkedin": f.get("linkedin_url") or "",
            "schools": schools, "edu": "yc" if schools else "unchecked",
            "bio_flags": [f"bio: {m}" for m in sorted({m.lower() for m in CA_BIO.findall(f.get("founder_bio") or "")})],
            "flags": []})
        time.sleep(0.3)


def rescore(entry, people):
    for f in entry["founders"]:
        f["flags"] = (school_flags(f["schools"]) + f.get("bio_flags", [])
                      + (["in DB as " + ", ".join(people[f["name"].lower()])] if f["name"].lower() in people else []))
    if entry.get("outcome") in MANUAL or entry.get("decided"):  # a decision made with --set stands
        return
    if entry.get("db_id"):
        entry["outcome"] = "in-db"
    elif NON_US.search(entry.get("location") or "") and not entry["page_flags"]:
        entry["outcome"] = "out-of-scope"
    elif entry["page_flags"] or any(f["flags"] for f in entry["founders"]):
        entry["outcome"] = "pending"
    elif not entry["founders"]:
        entry["outcome"] = "no-founders"
    elif any(f["edu"] == "unchecked" for f in entry["founders"]):
        entry["outcome"] = "unchecked"
    else:
        entry["outcome"] = "no-canadian-link"


def main(argv):
    log = load_log(LOG, {"program": "Neo", "source": EMBED, "sweeps": [], "companies": {}})
    ids, by_dom, by_name, people = load_db()
    by_slug = {e["slug"]: e for e in log["companies"].values()}

    if "--set" in argv:
        i = argv.index("--set")
        e = by_slug[argv[i + 1]]
        e.update(outcome=argv[i + 2], decided=today())
        if len(argv) > i + 3:
            e["note"] = argv[i + 3]
        save(log, LOG)
        return print(f"{argv[i + 1]}: {argv[i + 2]}")

    if "--need-founders" in argv:
        rows = [e for e in log["companies"].values() if e["outcome"] == "no-founders"]
        for e in rows:
            print(f"{e['slug']}\t{e['name']}\t{e['website']}\t{e['location']}")
        return print(f"{len(rows)} companies without founders", file=sys.stderr)

    if "--founders" in argv:
        res = json.load(open(argv[argv.index("--founders") + 1]))
        n = 0
        for slug, fs in res.items():
            e = by_slug[slug]
            known = {f["name"].lower() for f in e["founders"]}
            for f in fs:
                if f["name"].lower() not in known:
                    e["founders"].append({"name": f["name"], "title": f.get("title", ""),
                                          "linkedin": f.get("linkedin", ""), "schools": [],
                                          "edu": "unchecked", "flags": []})
                    n += 1
            rescore(e, people)
        save(log, LOG)
        return print(f"imported {n} founders; outcomes: {outcome_counts(log['companies'].values())}")

    if "--queue" in argv:
        i = argv.index("--queue")
        n = int(argv[i + 1]) if len(argv) > i + 1 else 20
        q = [f for e in log["companies"].values() if e["outcome"] == "unchecked"
             for f in e["founders"] if f["edu"] == "unchecked" and f["linkedin"]]
        nolink = sum(1 for e in log["companies"].values() if e["outcome"] == "unchecked"
                     for f in e["founders"] if f["edu"] == "unchecked" and not f["linkedin"])
        print(json.dumps([f["linkedin"] for f in q[:n]]))
        return print(f"{len(q)} founders queued for LinkedIn; {nolink} unchecked with no LinkedIn link",
                     file=sys.stderr)

    if "--edu" in argv:
        res = json.load(open(argv[argv.index("--edu") + 1]))
        norm = {u.rstrip("/").lower(): v for u, v in res.items()}
        n = 0
        for e in log["companies"].values():
            for f in e["founders"]:
                v = norm.get(f["linkedin"].rstrip("/").lower())
                if v is not None and f["edu"] == "unchecked":
                    f["schools"], f["edu"] = v, "linkedin"
                    n += 1
            rescore(e, people)
        save(log, LOG)
        return print(f"imported education for {n} founders; outcomes: {outcome_counts(log['companies'].values())}")

    dry = "--dry-run" in argv
    listing = company_list()
    if not listing:
        return print("could not read the Neo portfolio payload; the embed page may have changed", file=sys.stderr)
    print(f"Neo portfolio: {len(listing)} companies; {len(log['companies'])} already in the log")
    yc = None
    new, gone = [], set(log["companies"]) - {c["id"] for c in listing}
    for c in listing:
        if c["id"] in log["companies"]:
            continue
        site = c.get("websiteUrl") or ""
        dom = domain(site)
        if dom in NOT_A_SITE:
            dom = ""
        named = by_name.get(c["name"].lower())
        e = {"slug": c["slug"], "name": c["name"], "website": site, "location": c.get("headquartersLocation"),
             "stage": c.get("fundingStage"), "industries": c.get("industries") or [],
             "one_liner": c.get("oneLiner") or "", "first_seen": today(), "founders": [], "outcome": None,
             "db_id": by_dom.get(dom) if dom else None,
             "page_flags": bio_flags(c.get("headquartersLocation") or "") + bio_flags(c.get("description") or "")}
        # Same name with a different website is a different company (two "Gather"s); record it, don't match it.
        if named and named != e["db_id"]:
            e["name_collision"] = named
        if dom and not e["db_id"]:
            if yc is None:
                yc = yc_index()
            if dom in yc:
                add_yc_founders(e, yc[dom])
        rescore(e, people)
        log["companies"][c["id"]] = e
        new.append(e)
    for cid in gone:
        log["companies"][cid]["note"] = (log["companies"][cid].get("note", "") + " Gone from Neo's list.").strip()

    log["sweeps"].append({"date": today(), "companies": len(listing), "new": len(new)})
    print(f"new companies: {len(new)}  outcomes: {outcome_counts(log['companies'].values())}")
    for e in new:
        if e["outcome"] == "pending":
            print(f"  PENDING {e['slug']} ({e['location']}) page: {e['page_flags']} "
                  f"founders: {[(f['name'], f['flags']) for f in e['founders'] if f['flags']]}")
    if gone:
        print("no longer on Neo's list:", ", ".join(log["companies"][g]["slug"] for g in gone))
    if not dry:
        save(log, LOG)
        print("log: research/neo.json  (next: --need-founders, then --founders, --queue, --edu)")


if __name__ == "__main__":
    main(sys.argv[1:])
