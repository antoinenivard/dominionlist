#!/usr/bin/env python3
"""Incremental sweep of the South Park Commons portfolio for Canadian-connected founders.

SPC publishes every portfolio company on southparkcommons.com/companies/ (a JSON
list embedded in the page, with stable ids) and names each company's founders,
with their LinkedIn, on /companies/<slug>/. It does not publish schools, so:
  1. founders whose company is also a YC company get their schools from YC;
  2. the rest are queued for a LinkedIn education check (done in a browser),
     whose results are imported back with --edu.
The log is research/spc.json; a re-run only reads companies it has not seen.

    python3 scripts/spc_sweep.py                  # read new companies, update the log
    python3 scripts/spc_sweep.py --dry-run        # report only
    python3 scripts/spc_sweep.py --queue 20       # next 20 founders needing a LinkedIn check
    python3 scripts/spc_sweep.py --edu results.json   # import {"<linkedin url>": ["School", ...]}
    python3 scripts/spc_sweep.py --set <slug> <outcome> "note"

Company outcomes: in-db, pending (a Canadian signal to verify), unchecked
(some founders' education not yet known), no-canadian-link, out-of-scope
(headquartered outside the US and Canada), plus the manual added/held/excluded.
"""
import html
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from sweeplib import (YC, bio_flags, domain, get, load_db, load_log,  # noqa: E402
                      log_path, outcome_counts, save, school_flags, today,
                      yc_founder_schools, yc_props)

SPC = "https://www.southparkcommons.com"
LOG = log_path("spc")
NON_US = re.compile(r"bengaluru|bangalore|india|london|singapore", re.I)
MANUAL = {"added", "held", "excluded"}


def company_list():
    t = get(f"{SPC}/companies/")
    m = re.search(r'<script type="application/json" id="company-data">(.*?)</script>', t, re.S)
    return json.loads(m.group(1)) if m else []


def text_of(fragment):
    fragment = re.sub(r"(?is)<(script|style|svg)[^>]*>.*?</\1>", " ", fragment)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", fragment))).strip()


def company_page(slug):
    t = get(f"{SPC}/companies/{slug}/")
    main = t[t.find("<main"):t.find("</main>")] if "<main" in t else t
    aside = re.search(r"(?is)<aside.*?</aside>", main)
    aside = aside.group(0) if aside else ""
    links = {n: u for u, n in re.findall(r'<a href="([^"]+)"[^>]*aria-label="([^"]+) on LinkedIn"', aside)}
    people = re.findall(r'<p class="text-dark-slate text-md[^"]*">\s*(.*?)\s*</p>\s*'
                        r'(?:<p class="text-dark-slate/70[^"]*">\s*(.*?)\s*</p>)?', aside, re.S)
    founders = [{"name": html.unescape(n).strip(), "title": html.unescape(ti or "").strip(),
                 "linkedin": links.get(html.unescape(n).strip(), ""), "schools": [],
                 "edu": "unchecked", "flags": []} for n, ti in people]
    site = re.search(r'<a href="([^"]+)"[^>]*>\s*<span>Website</span>', main)
    body = text_of(main.replace(aside, " "))
    return founders, (site.group(1) if site else ""), body


def yc_index():
    """website domain -> YC slug, from the yc-oss mirror of YC's directory."""
    allc = json.loads(get("https://yc-oss.github.io/api/companies/all.json") or "[]")
    return {domain(c.get("website")): c["slug"] for c in allc if c.get("website")}


def add_yc_schools(entry, yc_slug):
    c = yc_props(get(f"{YC}/companies/{yc_slug}")).get("company") or {}
    yc_by_name = {f["full_name"].lower(): f["user_id"] for f in c.get("founders", [])}
    entry["yc_slug"] = yc_slug
    for f in entry["founders"]:
        uid = yc_by_name.get(f["name"].lower())
        if uid:
            f["schools"] = yc_founder_schools(uid)
            f["edu"] = "yc"
            time.sleep(0.3)


def rescore(entry, people):
    for f in entry["founders"]:
        f["flags"] = school_flags(f["schools"]) + (["in DB as " + ", ".join(people[f["name"].lower()])]
                                                  if f["name"].lower() in people else [])
    if entry.get("outcome") in MANUAL or entry.get("decided"):  # a decision made with --set stands
        return
    if entry.get("db_id"):
        entry["outcome"] = "in-db"
    elif NON_US.search(entry.get("location") or "") and not entry["page_flags"]:
        entry["outcome"] = "out-of-scope"
    elif entry["page_flags"] or any(f["flags"] for f in entry["founders"]):
        entry["outcome"] = "pending"
    elif any(f["edu"] == "unchecked" for f in entry["founders"]):
        entry["outcome"] = "unchecked"
    else:
        entry["outcome"] = "no-canadian-link"


def main(argv):
    log = load_log(LOG, {"program": "South Park Commons", "source": f"{SPC}/companies/",
                         "sweeps": [], "companies": {}})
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

    if "--queue" in argv:
        i = argv.index("--queue")
        n = int(argv[i + 1]) if len(argv) > i + 1 else 20
        q = [(e["slug"], f) for e in log["companies"].values() if e["outcome"] == "unchecked"
             for f in e["founders"] if f["edu"] == "unchecked" and f["linkedin"]]
        nolink = sum(1 for e in log["companies"].values() if e["outcome"] == "unchecked"
                     for f in e["founders"] if f["edu"] == "unchecked" and not f["linkedin"])
        print(json.dumps([f["linkedin"] for _, f in q[:n]]))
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
        print(f"imported education for {n} founders; outcomes: {outcome_counts(log['companies'].values())}")
        return

    dry = "--dry-run" in argv
    listing = company_list()
    print(f"SPC portfolio: {len(listing)} companies; {len(log['companies'])} already in the log")
    yc = None
    new, gone = [], set(log["companies"]) - {c["id"] for c in listing}
    for c in listing:
        if c["id"] in log["companies"]:
            continue
        founders, site, body = company_page(c["slug"])
        time.sleep(0.3)
        # Same name is not enough (two different "Weave"s): match on website, or on
        # name only when a founder is also in that database entry.
        named = by_name.get(c["name"].lower())
        if named and not any(named in people.get(f["name"].lower(), []) for f in founders):
            named = None
        e = {"slug": c["slug"], "name": c["name"], "website": site, "location": c.get("location"),
             "founded": c.get("founded"), "industry": c.get("industry"), "status": c.get("status"),
             "first_seen": today(), "founders": founders, "outcome": None,
             "db_id": by_dom.get(domain(site)) or named,
             "page_flags": bio_flags(c.get("location", "")) + bio_flags(body)}
        if yc is None:
            yc = yc_index()
        if domain(site) in yc and not e["db_id"]:
            add_yc_schools(e, yc[domain(site)])
        rescore(e, people)
        log["companies"][c["id"]] = e
        new.append(e)
    for cid in gone:
        log["companies"][cid]["note"] = (log["companies"][cid].get("note", "") + " Gone from SPC's list.").strip()

    log["sweeps"].append({"date": today(), "companies": len(listing), "new": len(new)})
    print(f"new companies: {len(new)}  outcomes: {outcome_counts(log['companies'].values())}")
    for e in new:
        if e["outcome"] == "pending":
            print(f"  PENDING {e['slug']} ({e['location']}) page: {e['page_flags']} "
                  f"founders: {[(f['name'], f['flags']) for f in e['founders'] if f['flags']]}")
    if gone:
        print("no longer on SPC's list:", ", ".join(log["companies"][g]["slug"] for g in gone))
    if not dry:
        save(log, LOG)
        print("log: research/spc.json  (next: --queue for LinkedIn checks)")


if __name__ == "__main__":
    main(sys.argv[1:])
