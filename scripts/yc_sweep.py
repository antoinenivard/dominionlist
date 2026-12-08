#!/usr/bin/env python3
"""Incremental sweep of one YC batch for Canadian-connected founders.

Keeps a log (research/yc-<batch>.json) of every company and founder already
screened, so a re-run only reads founder profiles it has never seen.

    python3 scripts/yc_sweep.py "Winter 2027"            # sweep, update the log
    python3 scripts/yc_sweep.py "Winter 2027" --dry-run  # report only
    python3 scripts/yc_sweep.py "Winter 2027" --set colony held "No US entity"

How the batch list is built (no browser needed):
  1. yc-oss.github.io/api/batches/<batch>.json, a daily mirror of YC's directory;
  2. plus any slug in ycombinator.com/companies/sitemap.xml that the mirror
     does not know yet (launched since its last refresh), kept if its page
     says it is in the batch.
Every company page in the batch is re-read on each run (cheap) to catch new
founders or batch moves; founder pages are read only for unseen founders.

Outcomes in the log: added, in-db, held, excluded, no-canadian-link,
pending (flagged by the school/bio scan, waiting for a manual check),
left-batch (YC no longer lists it in this batch). Held companies are searched
on EDGAR for a new Form D each run, under `form_d_query` if the log gives one.
"""
import datetime
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UA = {"User-Agent": "Mozilla/5.0 (DominionList research)"}
YC = "https://www.ycombinator.com"

CA_SCHOOL = re.compile(
    r"toronto|waterloo|mcgill|british columbia|\bubc\b|queen'?s university|"
    r"western university|western ontario|mcmaster|alberta|calgary|ottawa|"
    r"carleton|concordia university(?!,? ?(irvine|chicago|wisconsin|texas|portland|st|ann arbor|nebraska))|"
    r"montr[eé]al|laval|sherbrooke|dalhousie|manitoba|saskatchewan|regina|"
    r"university of victoria|simon fraser|york university|ryerson|"
    r"toronto metropolitan|guelph|university of windsor|lakehead|laurier|"
    r"brock university|memorial university|new brunswick|acadia|"
    r"st\.? francis xavier|mount allison|trent university|bishop'?s university|"
    r"thompson rivers|ontario|qu[eé]bec|uqam|polytechnique montr|"
    r"[eé]cole de technologie sup|c[eé]gep|coll[eè]ge (jean|de |brébeuf|notre)|"
    r"vancouver|nova scotia|canada|canadian|ivey|rotman|schulich|desautels|"
    r"sauder|smith school|haskayne|telfer|uvic|\bsfu\b|sheridan|seneca|humber|"
    r"\bbcit\b|upper canada college|brebeuf|collegiate|(?<!senior )secondary school|"
    r"vector institute|\bmila\b", re.I)
CA_BIO = re.compile(
    r"canad|toronto|waterloo|vancouver|montr[eé]al|ottawa|calgary|edmonton|"
    r"winnipeg|halifax|ontario|qu[eé]bec|british columbia|alberta|mcgill|"
    r"\bubc\b|uoft|u of t|mcmaster|queen'?s", re.I)


def get(url, tries=3):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read().decode("utf-8", "ignore")
        except Exception as e:  # noqa: BLE001 - retry any network error
            if i == tries - 1:
                print(f"  ! {url}: {e}", file=sys.stderr)
                return ""
            time.sleep(2 * (i + 1))


def page_props(text):
    m = re.search(r'data-page="([^"]+)"', text)
    return json.loads(html.unescape(m.group(1)))["props"] if m else {}


def domain(u):
    u = (u or "").lower().split("//")[-1].split("/")[0]
    return u[4:] if u.startswith("www.") else u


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


def load_db():
    cos = json.load(open(os.path.join(ROOT, "data", "companies.json")))
    by_dom = {domain(c.get("website")): c["id"] for c in cos if c.get("website")}
    by_name = {c["name"].lower(): c["id"] for c in cos}
    people = {}
    for c in cos:
        for f in c["founders"]:
            people.setdefault(f["name"].lower(), []).append(c["id"])
    return {c["id"] for c in cos}, by_dom, by_name, people


def screen_founder(f):
    prof = page_props(get(f"{YC}/founders/{f['user_id']}")).get("founder") or {}
    schools = [s.get("name") for s in (prof.get("schools") or []) if s.get("name")]
    flags = [s for s in schools if CA_SCHOOL.search(s)]
    flags += [f"bio: {m}" for m in sorted(set(CA_BIO.findall(f.get("founder_bio") or "")))]
    time.sleep(0.3)
    return {"name": f["full_name"], "title": f.get("title") or "", "schools": schools,
            "flags": flags, "linkedin": f.get("linkedin_url") or ""}


def edgar_form_d(name, since):
    """Form D filings naming `name`, filed on or after `since` (YYYY-MM-DD)."""
    q = urllib.parse.quote(f'"{name}"')
    d = json.loads(get(f"https://efts.sec.gov/LATEST/search-index?q={q}&forms=D") or "{}")
    hits = [(h["_source"].get("display_names"), h["_source"].get("file_date"))
            for h in d.get("hits", {}).get("hits", [])]
    return [h for h in hits if (h[1] or "") >= since][:3]


def save(log, path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write(json.dumps(log, indent=1, ensure_ascii=False) + "\n")


def main(argv):
    if not argv or argv[0].startswith("-"):
        sys.exit(__doc__)
    batch = argv[0]
    season, year = batch.split()
    log_path = os.path.join(ROOT, "research", f"yc-{season[0].lower()}{year[-2:]}.json")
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
    ids, by_dom, by_name, people = load_db()
    slugs, n_mirror, n_fresh = batch_slugs(batch)
    print(f"{batch}: {len(slugs)} companies (mirror {n_mirror}, {n_fresh} sitemap slugs newer than the mirror)")

    report = {"new": [], "new_founders": [], "flagged": [], "no_school_data": [], "moved": [], "recheck": []}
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
        db_id = (slug if slug in ids else None) or by_dom.get(domain(c.get("website"))) or by_name.get((c.get("name") or "").lower())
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
            entry["outcome"] = ("in-db" if entry["db_id"] else "pending") if flagged else "no-canadian-link"
        if unseen and flagged:
            for r in flagged:
                in_db = people.get(r["name"].lower())
                report["flagged"].append(f"{slug} | {r['name']} | {r['flags']} | in DB: {in_db} | {r['linkedin']}")
        if entry["outcome"] == "held":  # form_d_query: entity name to search, if known
            q = entry.get("form_d_query") or entry.get("name")
            report["recheck"].append((f"{slug} ({q})", edgar_form_d(q, entry["first_seen"][:4] + "-01-01")))

    log["sweeps"].append({"date": today, "companies": len(slugs), "new": len(report["new"])})
    counts = {}
    for e in log["companies"].values():
        counts[e["outcome"]] = counts.get(e["outcome"], 0) + 1
    print(f"new companies: {len(report['new'])}  outcomes: {counts}")
    for k in ("new_founders", "moved", "flagged", "no_school_data"):
        if report[k]:
            print(f"\n{k.replace('_', ' ')}:")
            print("\n".join("  " + x for x in report[k]))
    for slug, hits in report["recheck"]:
        print(f"\nheld {slug}: Form D filings since first seen: {hits or 'none'}")
    pend = [s for s, e in log["companies"].items() if e["outcome"] == "pending"]
    if pend:
        print("\npending manual check:", ", ".join(pend))
    if not dry:
        save(log, log_path)
        print(f"\nlog: {os.path.relpath(log_path, ROOT)}")


if __name__ == "__main__":
    main(sys.argv[1:])
