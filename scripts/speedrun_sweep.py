#!/usr/bin/env python3
"""Incremental sweep of a16z Speedrun cohorts for Canadian-connected founders.

speedrun.a16z.com is a Next.js site; each page carries its data in __NEXT_DATA__:
  /companies?cohort=SR007   every company in the cohort (slug, name, location, founder names)
  /companies/<slug>         website, founding year, description, and each founder's
                            title, LinkedIn and one-line introduction
The cohort list (SR001, SR002, ...) comes from the companies page's own filter, so
a new cohort is picked up without editing this script. Speedrun publishes no
schools, so, as for SPC:
  1. founders whose company is also a YC company get their schools from YC;
  2. the rest are queued for a LinkedIn education check (--queue), done in a
     browser on /in/<slug>/details/education/, and imported back with --edu.
The log is research/speedrun.json, keyed by Speedrun slug. A re-run reads only
companies it has not seen, plus logged companies whose founder list changed.

    python3 scripts/speedrun_sweep.py                  # every cohort: new companies and founders only
    python3 scripts/speedrun_sweep.py --cohort SR008   # one cohort (also filters --queue)
    python3 scripts/speedrun_sweep.py --dry-run        # report only
    python3 scripts/speedrun_sweep.py --queue 20       # next 20 founders needing a LinkedIn check
    python3 scripts/speedrun_sweep.py --edu results.json   # import {"<linkedin url>": ["School", ...]}
    python3 scripts/speedrun_sweep.py --set <slug> <outcome> "note"

Company outcomes: in-db, pending (a Canadian signal to verify), no-founders
(Speedrun names none), unchecked (some founders' education not yet known),
no-canadian-link, out-of-scope (headquartered outside the US and Canada), plus
the manual added/held/excluded.
"""
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from sweeplib import (ROOT, add_yc_schools, bio_flags, domain, get,  # noqa: E402
                      load_db, load_log, log_path, outcome_counts, save,
                      school_flags, today, yc_index)

SR = "https://speedrun.a16z.com"
LOG = log_path("speedrun")
MANUAL = {"added", "held", "excluded"}
# Speedrun writes US locations as "City, State" and the rest as "City, Country".
US = {s.lower() for s in (
    "Alabama Alaska Arizona Arkansas California Colorado Connecticut Delaware Florida Georgia "
    "Hawaii Idaho Illinois Indiana Iowa Kansas Kentucky Louisiana Maine Maryland Massachusetts "
    "Michigan Minnesota Mississippi Missouri Montana Nebraska Nevada Ohio Oklahoma Oregon "
    "Pennsylvania Tennessee Texas Utah Vermont Virginia Washington Wisconsin Wyoming").split()} | {
    "new hampshire", "new jersey", "new mexico", "new york", "north carolina", "north dakota",
    "rhode island", "south carolina", "south dakota", "west virginia", "district of columbia",
    "dc", "washington dc", "washington, dc", "united states", "usa", "us"}
# Website fields that are not the company's own domain.
NOT_A_SITE = {"linkedin.com", "x.com", "twitter.com", "docs.google.com", "notion.so", "speedrun.a16z.com", ""}


def page_props(path):
    t = get(SR + path)
    m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', t, re.S)
    return json.loads(m.group(1)).get("props", {}).get("pageProps", {}) if m else {}


def in_us(location):
    return not location or location.rsplit(",", 1)[-1].strip().lower() in US


def linkedin_url(u):
    m = re.search(r"linkedin\.com/in/([^/?#\s]+)", u or "", re.I)
    return f"https://www.linkedin.com/in/{m.group(1)}" if m else (u or "").strip()


def li_key(u):
    return linkedin_url(u).rstrip("/").lower()


def name_key(name):
    """'Moescape AI', 'moescape.ai' and 'Moescape' all give 'moescape'."""
    n = re.sub(r"(\.ai|\.com|,? inc\.?|\s+(ai|labs|hq|app|games|technologies))+$", "", name.lower().strip())
    return re.sub(r"[^a-z0-9]", "", n)


def speedrun_refs():
    """Speedrun slug -> database id, for entries that cite their speedrun.a16z.com page."""
    refs = {}
    for c in json.load(open(os.path.join(ROOT, "data", "companies.json"))):
        for s in set(re.findall(r"speedrun\.a16z\.com/companies/([a-z0-9-]+)", json.dumps(c))):
            refs.setdefault(s, c["id"])
    return refs


def founder(f):
    return {"name": f["name"].strip(), "title": (f.get("title") or "").strip(),
            "linkedin": linkedin_url(f.get("linkedinUrl")), "schools": [], "edu": "unchecked",
            "bio_flags": bio_flags(f.get("introduction") or ""), "flags": []}


def rescore(entry, people):
    for f in entry["founders"]:
        f["flags"] = (school_flags(f["schools"]) + f.get("bio_flags", [])
                      + (["in DB as " + ", ".join(people[f["name"].lower()])] if f["name"].lower() in people else []))
    if entry.get("outcome") in MANUAL or entry.get("decided"):  # a decision made with --set stands
        return
    if entry.get("db_id"):
        entry["outcome"] = "in-db"
    elif not in_us(entry.get("location")) and not entry["page_flags"]:
        entry["outcome"] = "out-of-scope"
    elif entry["page_flags"] or any(f["flags"] for f in entry["founders"]):
        entry["outcome"] = "pending"
    elif not entry["founders"]:
        entry["outcome"] = "no-founders"
    elif any(f["edu"] == "unchecked" for f in entry["founders"]):
        entry["outcome"] = "unchecked"
    else:
        entry["outcome"] = "no-canadian-link"


def pending_line(e):
    return (f"  PENDING {e['slug']} [{e['cohort']}] ({e['location']}) page: {e['page_flags']} "
            f"founders: {[(f['name'], f['flags']) for f in e['founders'] if f['flags']]}")


def main(argv):
    log = load_log(LOG, {"program": "a16z speedrun", "source": f"{SR}/companies", "sweeps": [], "companies": {}})
    ids, by_dom, by_name, people = load_db()
    by_key = {name_key(n): i for n, i in by_name.items()}
    only = argv[argv.index("--cohort") + 1].upper() if "--cohort" in argv else None

    if "--set" in argv:
        i = argv.index("--set")
        e = log["companies"][argv[i + 1]]
        e.update(outcome=argv[i + 2], decided=today())
        if len(argv) > i + 3:
            e["note"] = argv[i + 3]
        save(log, LOG)
        return print(f"{argv[i + 1]}: {argv[i + 2]}")

    if "--queue" in argv:
        i = argv.index("--queue")
        n = int(argv[i + 1]) if len(argv) > i + 1 and argv[i + 1].isdigit() else 20
        todo = [e for e in log["companies"].values()
                if e["outcome"] == "unchecked" and (not only or e["cohort"] == only)]
        q = [f["linkedin"] for e in todo for f in e["founders"] if f["edu"] == "unchecked" and f["linkedin"]]
        nolink = [f"{e['slug']}: {f['name']}" for e in todo for f in e["founders"]
                  if f["edu"] == "unchecked" and not f["linkedin"]]
        print(json.dumps(q[:n]))
        print(f"{len(q)} founders queued for LinkedIn; {len(nolink)} unchecked with no LinkedIn link"
              + (f": {', '.join(nolink[:10])}" if nolink else ""), file=sys.stderr)
        return

    if "--edu" in argv:
        res = {li_key(u): v for u, v in json.load(open(argv[argv.index("--edu") + 1])).items()}
        n = 0
        for e in log["companies"].values():
            for f in e["founders"]:
                v = res.get(li_key(f["linkedin"])) if f["linkedin"] else None
                if v is not None and f["edu"] == "unchecked":
                    f["schools"], f["edu"] = v, "linkedin"
                    n += 1
            rescore(e, people)
        save(log, LOG)
        return print(f"imported education for {n} founders; outcomes: {outcome_counts(log['companies'].values())}")

    dry = "--dry-run" in argv
    cohorts = page_props("/companies").get("options", {}).get("cohorts", [])
    if not cohorts:
        return print("could not read Speedrun's cohort list; the companies page may have changed", file=sys.stderr)
    if only:
        if only not in cohorts:
            return print(f"{only} is not a Speedrun cohort yet; cohorts: {', '.join(cohorts)}", file=sys.stderr)
        cohorts = [only]
    refs, yc = speedrun_refs(), None
    sizes, new, grown, gone, failed = {}, [], [], [], []
    for cohort in cohorts:
        pp = page_props(f"/companies?cohort={cohort}")
        listing = pp.get("list", {}).get("companies", [])
        if not listing or (pp.get("filters", {}).get("cohorts") or [None])[0] != cohort:
            print(f"  ! could not read {cohort}; skipped", file=sys.stderr)
            continue
        if pp["list"].get("total", len(listing)) > len(listing):
            print(f"  ! {cohort}: {pp['list']['total']} companies but {len(listing)} listed; "
                  "Speedrun has started paginating, so this script needs updating", file=sys.stderr)
        sizes[cohort] = len(listing)
        print(f"{cohort}: {len(listing)} companies")
        seen = set()
        for c in listing:
            slug, faces = c["slug"], sorted(x["name"].strip() for x in c.get("faces") or [])
            seen.add(slug)
            e = log["companies"].get(slug)
            if e and e.get("faces") == faces:
                continue
            co = page_props(f"/companies/{slug}").get("company") or {}
            time.sleep(0.3)
            if not co:
                failed.append(slug)  # not logged, so the next run tries again
                continue
            if e:  # founder list changed on Speedrun: add only the people not yet logged
                known = {f["name"].lower() for f in e["founders"]}
                added = [founder(f) for f in co.get("founders", []) if f["name"].strip().lower() not in known]
                e["founders"] += added
                e["faces"] = faces
                if added:
                    rescore(e, people)
                    grown.append((e, added))
                continue
            site = co.get("websiteUrl") or ""
            dom = domain(site) if domain(site) not in NOT_A_SITE else ""
            founders = [founder(f) for f in co.get("founders", [])]
            # Same name is not enough (two different "Weave"s): match on a cited Speedrun
            # page, on website, or on name (give or take "AI", ".ai", "Labs") only when
            # a founder is also in that entry.
            named = by_name.get(c["name"].lower()) or by_key.get(name_key(c["name"]))
            if named and not any(named in people.get(f["name"].lower(), []) for f in founders):
                named = None
            e = {"slug": slug, "name": c["name"], "cohort": cohort, "website": site,
                 "location": c.get("location") or "", "founded": co.get("foundedYear"),
                 "industries": c.get("industries") or [], "one_liner": c.get("oneLiner") or "",
                 "first_seen": today(), "faces": faces, "founders": founders, "outcome": None,
                 "db_id": refs.get(slug) or (by_dom.get(dom) if dom else None) or named,
                 "page_flags": bio_flags(c.get("location") or "") + bio_flags(
                     " ".join([c.get("oneLiner") or ""] + (co.get("description") or [])))}
            if dom and not e["db_id"]:
                if yc is None:
                    yc = yc_index()
                if dom in yc:
                    add_yc_schools(e, yc[dom])
            rescore(e, people)
            log["companies"][slug] = e
            new.append(e)
        for slug, e in log["companies"].items():
            if e["cohort"] == cohort and slug not in seen and "Gone from Speedrun" not in e.get("note", ""):
                e["note"] = (e.get("note", "") + f" Gone from Speedrun's {cohort} list ({today()}).").strip()
                gone.append(slug)

    log["sweeps"].append({"date": today(), "cohorts": sizes, "new": len(new),
                          "new_founders": sum(len(a) for _, a in grown)})
    print(f"new companies: {len(new)}  companies with new founders: {len(grown)}  "
          f"outcomes: {outcome_counts(log['companies'].values())}")
    for e in new:
        if e["outcome"] == "pending":
            print(pending_line(e))
    for e, added in grown:
        print(f"  NEW FOUNDERS {e['slug']} [{e['cohort']}]: {[f['name'] for f in added]} -> {e['outcome']}")
    if gone:
        print("no longer listed:", ", ".join(gone))
    if failed:
        print(f"could not read {len(failed)} company pages (retried next run):", ", ".join(failed), file=sys.stderr)
    if not dry:
        save(log, LOG)
        print("log: research/speedrun.json  (next: check PENDING, then --queue for LinkedIn checks)")


if __name__ == "__main__":
    main(sys.argv[1:])
