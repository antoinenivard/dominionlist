#!/usr/bin/env python3
"""Incremental sweep of one YC batch for Canadian-connected founders.

Keeps a log (research/yc-<batch>.json) of every company and founder already
screened, so a re-run only reads founder profiles it has never seen.

    python3 scripts/yc_sweep.py "Winter 2027"            # sweep, update the log
    python3 scripts/yc_sweep.py "Winter 2027" --dry-run  # report only
    python3 scripts/yc_sweep.py "Winter 2027" --set colony held "No US entity"
    python3 scripts/yc_sweep.py "Winter 2027" --form-d   # also query EDGAR (opt-in)

How the batch list is built (no browser needed):
  1. yc-oss.github.io/api/batches/<batch>.json, a daily mirror of YC's directory;
  2. plus any slug in ycombinator.com/companies/sitemap.xml that the mirror
     does not know yet (launched since its last refresh), kept if its page
     says it is in the batch.
Every company page in the batch is re-read on each run (cheap) to catch new
founders or batch moves; founder pages are read only for unseen founders.

Outcomes in the log: added, in-db, held, excluded, no-canadian-link,
pending (flagged by the school/bio scan, waiting for a manual check),
left-batch (YC no longer lists it in this batch). Held companies are listed
at the end of each run for a manual recheck. Only with --form-d are they also
searched on EDGAR (efts.sec.gov) for a new Form D, under `form_d_query` if the
log gives one; that lookup is off by default.
"""
import datetime
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from sweeplib import (CA_BIO, CA_SCHOOL, ROOT, YC, domain, edgar_form_d, get,  # noqa: E402
                      load_db, save)
from sweeplib import yc_props as page_props  # noqa: E402


def batch_slugs(batch):
    key = batch.lower().replace(" ", "-")
    mirror = json.loads(get(f"https://yc-oss.github.io/api/batches/{key}.json") or "[]")
    slugs = {c["slug"] for c in mirror}
    known = {c["slug"] for c in json.loads(get("https://yc-oss.github.io/api/companies/all.json") or "[]")}
    sm = get(f"{YC}/companies/sitemap.xml")
    fresh = {s for s in re.findall(r"<loc>https://www\.ycombinator\.com/companies/([^<]+)</loc>", sm)
             if "/" not in s} - known
    for s in sorted(fresh):  # launched after the mirror's last refresh
        c = page_props(get(f"{YC}/companies/{s}")).get("company") or {}
        if c.get("batch_name") == batch:
            slugs.add(s)
        time.sleep(0.3)
    return slugs, len(mirror), len(fresh)



def screen_founder(f):
    prof = page_props(get(f"{YC}/founders/{f['user_id']}")).get("founder") or {}
    schools = [s.get("name") for s in (prof.get("schools") or []) if s.get("name")]
    flags = [s for s in schools if CA_SCHOOL.search(s)]
    flags += [f"bio: {m}" for m in sorted(set(CA_BIO.findall(f.get("founder_bio") or "")))]
    time.sleep(0.3)
    return {"name": f["full_name"], "title": f.get("title") or "", "schools": schools,
            "flags": flags, "linkedin": f.get("linkedin_url") or ""}



def main(argv):
    if not argv or argv[0].startswith("-"):
        sys.exit(__doc__)
    batch = argv[0]
    season, year = batch.split()
    # Spring is P, as in the database's yc_batch ("P'26"), so it does not share a log with Summer.
    code = {"winter": "w", "spring": "p", "summer": "s", "fall": "f"}[season.lower()]
    log_path = os.path.join(ROOT, "research", f"yc-{code}{year[-2:]}.json")
    log = json.load(open(log_path)) if os.path.exists(log_path) else {"batch": batch, "sweeps": [], "companies": {}}
    today = datetime.date.today().isoformat()

    if "--set" in argv:  # record a manual decision
        i = argv.index("--set")
        slug, outcome = argv[i + 1], argv[i + 2]
        note = argv[i + 3] if len(argv) > i + 3 else ""
        c = log["companies"][slug]
        c.update(outcome=outcome, decided=today)
        if note:
            c["note"] = note
        save(log, log_path)
        print(f"{slug}: {outcome}")
        return

    dry = "--dry-run" in argv
    form_d = "--form-d" in argv  # opt-in: queries efts.sec.gov
    ids, by_dom, by_name, people = load_db()
    dom_of = {i: d for d, i in by_dom.items()}  # DB id -> website domain
    slugs, n_mirror, n_fresh = batch_slugs(batch)
    print(f"{batch}: {len(slugs)} companies (mirror {n_mirror}, {n_fresh} sitemap slugs newer than the mirror)")

    report = {"new": [], "new_founders": [], "flagged": [], "no_school_data": [], "moved": [], "recheck": [], "name_only": []}
    for slug in sorted(set(slugs) | set(log["companies"])):
        c = page_props(get(f"{YC}/companies/{slug}")).get("company") or {}
        time.sleep(0.3)
        entry = log["companies"].get(slug)
        if not c:
            continue
        if c.get("batch_name") != batch:
            if entry and entry.get("outcome") != "left-batch":
                entry.update(outcome="left-batch", note=f"YC now lists {c.get('batch_name')}")
                report["moved"].append(f"{slug} -> {c.get('batch_name')}")
            continue
        # A YC slug equal to a DB id is a match only if the websites agree (or one is missing):
        # YC's kite (kite.video), fern (buildwithfern.com) and reflex (reflex.dev) are not our
        # Kite (gokite.ai), Fern (fern.bot) or Reflex/Abstract (abstract.inc).
        slug_hit = slug if slug in ids else None
        yc_dom = domain(c.get("website"))
        if slug_hit and yc_dom and dom_of.get(slug_hit) and dom_of[slug_hit] != yc_dom:
            if entry is None or not entry.get("db_id"):
                report["name_only"].append(f"{slug} ({c.get('website')}) shares its slug with DB entry {slug_hit} "
                                           f"({dom_of[slug_hit]}) but not its website; check by hand")
            slug_hit = None
        db_id = slug_hit or by_dom.get(yc_dom)
        # A shared name alone is not a match (YC S26's Mosaic, mosaic.inc, is not our Mosaic, mosaic.pe):
        # report it for a manual check instead of logging the company as already in the DB.
        name_match = None if db_id else by_name.get((c.get("name") or "").lower())
        if name_match and (entry is None or not entry.get("db_id")):
            report["name_only"].append(f"{slug} ({c.get('website')}) shares a name with DB entry {name_match}")
        if entry is None:
            entry = log["companies"][slug] = {"name": c.get("name"), "website": c.get("website"),
                                              "location": c.get("location"), "first_seen": today,
                                              "founders": {}, "outcome": None, "db_id": db_id}
            report["new"].append(slug)
        entry["db_id"] = entry.get("db_id") or db_id
        unseen = [f for f in c.get("founders", []) if str(f["user_id"]) not in entry["founders"]]
        for f in unseen:
            r = entry["founders"][str(f["user_id"])] = screen_founder(f)
            if not r["schools"] and not r["flags"]:
                report["no_school_data"].append(f"{slug} | {r['name']} | {r['linkedin']}")
            if entry["first_seen"] != today:
                report["new_founders"].append(f"{slug}: {f['full_name']}")
        flagged = [r for r in entry["founders"].values() if r["flags"]]
        if entry["outcome"] is None or (unseen and flagged and entry["outcome"] == "no-canadian-link"):
            # A DB match is in-db even when YC shows no Canadian school (e.g. Nox Metals: Windsor-raised, Michigan grad).
            entry["outcome"] = "in-db" if entry["db_id"] else ("pending" if flagged else "no-canadian-link")
        if unseen and flagged:
            for r in flagged:
                in_db = people.get(r["name"].lower())
                report["flagged"].append(f"{slug} | {r['name']} | {r['flags']} | in DB: {in_db} | {r['linkedin']}")
        if entry["outcome"] == "held":  # form_d_query: entity name to search, if known
            q = entry.get("form_d_query") or entry.get("name")
            hits = edgar_form_d(q, entry["first_seen"][:4] + "-01-01") if form_d else None
            report["recheck"].append((f"{slug} ({q})", hits))

    log["sweeps"].append({"date": today, "companies": len(slugs), "new": len(report["new"])})
    counts = {}
    for e in log["companies"].values():
        counts[e["outcome"]] = counts.get(e["outcome"], 0) + 1
    print(f"new companies: {len(report['new'])}  outcomes: {counts}")
    for k in ("new_founders", "moved", "flagged", "no_school_data", "name_only"):
        if report[k]:
            print(f"\n{k.replace('_', ' ')}:")
            print("\n".join("  " + x for x in report[k]))
    for slug, hits in report["recheck"]:
        if form_d:
            print(f"\nheld {slug}: Form D filings since first seen: {hits or 'none'}")
        else:
            print(f"\nheld {slug}: recheck by hand (EDGAR not queried; --form-d to opt in)")
    pend = [s for s, e in log["companies"].items() if e["outcome"] == "pending"]
    if pend:
        print("\npending manual check:", ", ".join(pend))
    if not dry:
        save(log, log_path)
        print(f"\nlog: {os.path.relpath(log_path, ROOT)}")


if __name__ == "__main__":
    main(sys.argv[1:])
