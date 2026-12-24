#!/usr/bin/env python3
"""Roster sweep for founder programs that do not need a dedicated script.

Most founder programs (residencies, fellowships, hacker houses) publish a short
list of companies, or only announce cohorts in posts. One script covers them
all: each program's roster is a list of companies, either fetched by a small
fetcher registered in FETCHERS (for programs whose site carries the list in its
HTML) or hand-built into a roster file from the program's announcements.

Screening is the same as for Speedrun:
  1. a company already in the database (by website, or by name when a founder
     matches too) is in-db;
  2. a Canadian signal in the location, one-liner, a founder's bio or schools
     makes it pending, for a manual check;
  3. founders whose company is also a YC company get their schools from YC;
  4. the remaining founders are queued for a LinkedIn education check (--queue),
     done in a browser on /in/<slug>/details/education/, imported with --edu.
     LinkedIn checks follow the account-safety limits; queue, don't binge.

    python3 scripts/roster_sweep.py --programs                 # known programs and log counts
    python3 scripts/roster_sweep.py <program>                  # run its fetcher, screen new companies
    python3 scripts/roster_sweep.py <program> --import r.json  # screen a hand-built roster
    python3 scripts/roster_sweep.py <program> --dry-run        # report only
    python3 scripts/roster_sweep.py <program> --queue 20       # founders needing a LinkedIn check
    python3 scripts/roster_sweep.py <program> --edu results.json   # {"<linkedin url>": ["School", ...]}
    python3 scripts/roster_sweep.py <program> --set <key> <outcome> "note"
    python3 scripts/roster_sweep.py <program> --todo /tmp/grp [--groups 3] [--since YYYY-MM-DD] [--outcomes unchecked]
        # write the companies still to screen into agent batch files grp1.json, grp2.json...
    python3 scripts/roster_sweep.py <program> --results res1.json res2.json
        # merge research-agent output (local/sweep-brief.md, "Roster screening"):
        # qualifies/unclear -> pending, not-found -> no-founders, not-us -> out-of-scope,
        # no-canadian-link -> unchecked while any founder's schooling is unknown,
        # not-reached -> unchanged. --todo and --results also work on any research/<log>.json
        # (speedrun, yc-w26...), for rechecks.

A program without a fetcher prints where its roster comes from ("refresh" in
PROGRAMS) when run without --import.

A roster file is a JSON list of companies:
  {"name", "website", "cohort", "location", "one_liner", "source_url",
   "founders": [{"name", "title", "linkedin", "bio", "schools": [...]}]}
Only "name" is required. Re-importing merges: new companies are screened,
known ones gain founders they did not list before. The log is
research/<program>.json, keyed by website domain (or by name when there is no
website). Outcomes: in-db, pending, no-founders, unchecked, no-canadian-link,
out-of-scope (headquartered outside the US and Canada), plus the manual
added/held/excluded.
"""
import html
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from sweeplib import (add_yc_schools, bio_flags, domain, get, in_us,  # noqa: E402
                      li_key, linkedin_url, load_db, load_log, log_path,
                      name_key, outcome_counts, save, school_flags, today,
                      yc_index)

MANUAL = {"added", "held", "excluded"}
NOT_A_SITE = {"linkedin.com", "x.com", "twitter.com", "docs.google.com", "notion.so", ""}

# Program key -> display name and where its roster lives. "fetcher" names a
# function in FETCHERS; programs without one are imported from roster files.
# Triaged in December 2026 from a list of founder programs VCs were discussing
# (YC, Thiel, Speedrun, Neo and SPC have their own scripts). Not listed, with
# the reason: Z Fellows (first names only), Null Fellows and FR8 (European
# individuals, no roster), The Residency, Pareto and Accelr8 (no roster) and EWOR
# (European fellowship, few US companies). AGI House was skipped at first (its
# community needs a login) and added in December 2026 for its public portfolio.
PROGRAMS = {
    "discipulus": {"name": "Discipulus Ventures", "source": "https://www.discipulusventures.com/cohort",
                   "fetcher": "discipulus"},
    "founders-inc": {"name": "Founders, Inc.", "source": "https://f.inc/llms-full.txt", "fetcher": "founders_inc"},
    "ef": {"name": "Entrepreneurs First", "source": "https://www.joinef.com/portfolio/", "fetcher": "ef"},
    "afore": {"name": "Afore Capital", "source": "https://www.afore.vc/portfolio", "fetcher": "afore"},
    "founders-embassy": {"name": "Founders Embassy", "source": "https://www.foundersembassy.com/alumni",
                         "fetcher": "founders_embassy"},
    "conviction-embed": {"name": "Conviction Embed", "source": "https://embed.conviction.com", "refresh": [
        "embed.conviction.com names no cohorts. Each batch is announced in a demo-day thread on X, read in "
        "Chrome: Bella Garcia-Camargo @igarciacamargo (batch 7, x.com/igarciacamargo/status/"
        "2121321630605701455), Pranav Reddy @pranavreddy (batches 2-6), Sarah Guo @saranormous (batch 1).",
        "Each post gives the company, a one-liner and the founders' X handles; the handles identify "
        "the founders.",
    ]},
    "agi-house": {"name": "AGI House", "source": "https://www.agihouse.org", "fetcher": "agi_house"},
    # Canadian seed fund (added Dec 22 2026): founders are mostly Canadian, so the
    # cap table is the main filter; Tailscale, for one, is a Canadian corporation.
    "panache": {"name": "Panache Ventures", "source": "https://www.panache.vc/portfolio", "fetcher": "panache"},
    "n49p": {"name": "N49P", "source": "https://n49p.com/portfolio", "fetcher": "n49p"},
    # San Francisco seed fund for Canadian founders (added Dec 22 2026): each card names
    # one founder with a "From <school or place>" line and the company's HQ city.
    "maple": {"name": "Maple VC", "source": "https://maplevc.com/portfolio", "fetcher": "maple"},
    # University of Waterloo incubator (added Dec 22 2026): ~650 company pages, each with
    # founders and a "Location: City, ST" line; only US-located companies need screening.
    # Toronto pre-seed fund (added Dec 22 2026): a plain list of name, site, one-liner,
    # fund and year; no founders or locations, so the entity scan does the first cut.
    "ripple": {"name": "Ripple Ventures", "source": "https://www.rippleventures.com/portfolio", "fetcher": "ripple"},
    # Toronto AI fund (added Dec 22 2026): WordPress "company" posts list ~60 companies; each
    # page gives the site, investment year, founder names and a paragraph that often says
    # where the company was founded or is based. No locations, so triage reads the paragraph.
    # Toronto seed fund (added Dec 22 2026): Webflow CMS, two list pages (?ab2cb7d2_page=N)
    # of /portfolio/<slug> links; each company page gives Leaders, Year Invested, Category,
    # Location (a city, e.g. "San Francisco") and the site behind "Visit Site".
    "golden": {"name": "Golden Ventures", "source": "https://golden.ventures/portfolio", "fetcher": "golden"},
    "radical": {"name": "Radical Ventures", "source": "https://radical.vc/portfolio/", "fetcher": "radical"},
    # Northside Ventures (Toronto pre-seed fund for Canadian founders): one Webflow page of cards
    # with the company site, sector tags, name and one-liner. No founders or HQ; two "Stealth Company" cards.
    "northside": {"name": "Northside Ventures", "source": "https://www.northside.ventures/portfolio", "fetcher": "northside"},
    # Front Row backs Canadian student founders; its Astro page puts province, schools, founders and site
    # in data- attributes on each tile. Geography is always a Canadian province, so the HQ needs checking.
    "frontrow": {"name": "Front Row Ventures", "source": "https://frontrow.ventures/en/portfolio/", "fetcher": "frontrow"},
    # Garage Capital ("best-in-class Canadian and YC startups"): /portfolio 404s but the Webflow homepage
    # lists every company under Moonshots, Enterprise and Exits headings.
    "garage": {"name": "Garage Capital", "source": "https://garage.vc/", "fetcher": "garage"},
    # StandUp Ventures (Toronto; backs women-led startups): Webflow list of /portfolio/<slug> tiles, and
    # each company page names founders, sector, location ("Kitchener, ON") and status.
    "standup": {"name": "StandUp Ventures", "source": "https://www.standupvc.com/portfolio", "fetcher": "standup"},
    "nextcanada": {"name": "NEXT Canada (Next 36, Next AI, Next Founders)",
                   "source": "https://www.nextcanada.com/directory/ventures/", "fetcher": "nextcanada"},
    "neo-aviato": {"name": "Neo (investments missing from the portfolio page)", "source": "https://neo.com", "refresh": [
        "neo_sweep.py covers portal.neo.com/embed/portfolio (112 companies on 23 Dec 2026); Aviato records "
        "227 Neo investments (215 companies), so the rest (accelerator, Scholars and older deals) live here.",
        "Aviato via Firecrawl's Alexandria: aviato companies/investments-outbound {website: neo.com, perPage: 25}, "
        "pages 0-10 (page 1 repeats page 0). Run them as one firecrawl_job_create (async) and export as json "
        "with inline false, then curl the downloadUrl: rows stay out of the chat. Free credits on 23 Dec 2026.",
        "Drop companies already in research/neo.json (by domain or name), then --import the rest; "
        "Aviato gives no founders, so agents identify them (--todo/--results).",
    ]},
    "zfellows": {"name": "Z Fellows", "source": "https://www.zfellows.com", "refresh": [
        "zfellows.com has no fellow or portfolio list; the homepage 'Alumni' strip names about 20 alumni "
        "and companies (Cursor, Cognition, Etched, Whop, Micro1, Mach, Aaru, Avoca, Mintlify, Greptile...).",
        "Aviato via Alexandria: companies/investments-outbound {website: zfellows.com, perPage: 25}; "
        "23 rows on 23 Dec 2026 (free credits).",
        "Best screen (24 Dec 2026): fellows who list Z Fellows on LinkedIn, crossed with Canadian schools. "
        "Never open linkedin.com; use Alexandria's harvestapi linkedin/search-profiles (about 2 credits a page): "
        "{search: 'Z Fellows', location: 'Canada'} (pages 1-3 hold the real fellows), {search: 'Z Fellows' "
        "or 'Z Fellow', keywordsSchool: <Waterloo, Toronto, British Columbia, McGill, Queen's, McMaster...>}, "
        "and the Z Fellows company page (LinkedIn company id 80045987) as pastCompany/currentCompany, alone "
        "(about 67 past, 25 current) or with keywordsSchool. 'search' matches loosely, so keep only rows that "
        "mention Z Fellows or a company.",
        "Then Firecrawl search (lane instant, about 2 credits) for snippets: 'site:linkedin.com/in \"Z Fellows\" "
        "<school>' per Canadian school, 'site:ca.linkedin.com/in \"Z Fellows\"', and '\"<name>\" Z Fellows' "
        "for each lead; snippets show Education lines (high schools too).",
        "Compare leads with data/companies.json first: on 24 Dec 2026 Trident, Matrix, Sentradel, Mecka, Shor, "
        "TISC, Dippy, Codag and Hilt were already in. Rows 'Student at Z Fellows' with no company are noise.",
        "X, read in Chrome: x.com/zfellows and Cory Levy's posts announce each cohort.",
    ]},
    "velocity": {"name": "Velocity (University of Waterloo)", "source": "https://www.velocityincubator.com/companies",
                 "fetcher": "velocity"},
    "hf0": {"name": "HF0", "source": "https://www.hf0.com", "refresh": [
        "hf0.com has no portfolio page (only /, /thesis, /team). Demo days fall around March, June and "
        "early December (W/S/F batches of 10-16 teams); sweep after each one.",
        "Aviato via Firecrawl's Alexandria: aviato companies/investments-outbound {website: hf0.com, "
        "perPage: 25}; page 0 then page 2 (page 1 repeats page 0). Free credits; 41 rows on 21 Dec 2026.",
        "X, read in Chrome: x.com/hf0 posts name companies as 'Name (S24)'; search "
        "'hf0 demo day since:<date> until:<date>' for recaps (Dave Fontenot @davefontenot, "
        "Evan Stites-Clayton @stitesclay, Robert Scoble, Alex Salnikov @insider0x); demo-day banner "
        "photos list every team (F25: Michael Guan @dralaska_).",
        "YouTube @hf0667 (April 2022 demo day; descriptions give each site) and AI Engineer's "
        "'Next Unicorns: 7 Top AI startups from the HF0 Residency' (L8-5ezsoI5A).",
        "Most teams stay in stealth until demo day: re-import a batch once the teams launch; known "
        "companies are matched by website or name, so only new rows are screened.",
    ]},
}


# ── fetchers: each returns a roster list, or [] when the page could not be read ──

def text_of(fragment):
    t = re.sub(r"(?s)<(script|style)\b.*?</\1>", " ", fragment)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", t))).strip()


def fetch_discipulus():
    """discipulusventures.com/cohort is server-rendered: one carousel card per
    company, whose first image is the founder (alt = name), second the company
    logo (alt = "<Company> logo"), with a blurb or quote and a "Visit" link to
    the company's site. One founder per card; no cohort split is published."""
    src = PROGRAMS["discipulus"]["source"]
    page = get(src)
    roster = []
    for card in page.split('aria-roledescription="slide"')[1:]:
        alts = re.findall(r'<img alt="([^"]*)"', card)
        site = re.search(r'<a href="([^"]+)"[^>]*>Visit', card)
        if len(alts) < 2 or not alts[1].endswith(" logo") or not site:
            continue
        person, company = html.unescape(alts[0]), html.unescape(alts[1][:-5])
        body = text_of(card[:card.find(">Visit")])
        body = body.split(person, 1)[-1].rsplit(f"{person} \u00b7 {company}", 1)[0]
        roster.append({"name": company, "website": site.group(1), "one_liner": body.strip(" \u201c\u201d\"")[:300],
                       "source_url": src, "founders": [{"name": person}],
                       "status": "Acquired" if re.search(r">\s*Acquired\s*<", card) else ""})
    return roster


def fetch_founders_inc():
    """f.inc publishes its whole portfolio as a plain-text export for LLMs:
    "- **Name** (portfolio url)" then "Description:", "Founders: A (url), B (url)"
    and "Website:" lines. The /portfolio page itself embeds only 20 companies.
    No locations, schools or LinkedIn links; the companies are SF-based."""
    src = PROGRAMS["founders-inc"]["source"]
    roster, cur = [], None
    for line in get(src).splitlines():
        m = re.match(r"- \*\*(.+?)\*\* \((https://f\.inc/portfolio/[^)]+)\)", line)
        if m:
            cur = {"name": m.group(1).strip(), "source_url": m.group(2), "founders": []}
            roster.append(cur)
            continue
        m = re.match(r"\s+- (Description|Founders|Website): (.*)", line)
        if cur and m:
            k, v = m.groups()
            if k == "Description":
                cur["one_liner"] = v.strip()
            elif k == "Website":
                cur["website"] = v.strip()
            else:
                cur["founders"] = [{"name": n.strip()} for n in re.findall(r"([^,(]+?) \(https://f\.inc/founders/", v)]
    return roster


EF_CITY = {"San Francisco": "San Francisco, California", "New York": "New York, New York",
           "Toronto": "Toronto, Ontario"}


def post(url, data):
    import urllib.parse
    import urllib.request
    from sweeplib import UA
    req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode(), headers=UA)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read().decode("utf-8", "ignore")
    except Exception as e:  # noqa: BLE001
        print(f"  ! {url}: {e}", file=sys.stderr)
        return ""


def fetch_ef():
    """joinef.com/portfolio is WordPress: the page renders the first tiles and its
    own "Load more" button posts action=loadmore to admin-ajax.php for the rest,
    24 at a time. Each tile has a location tag (a city, not where the company is
    incorporated), founders with roles and LinkedIn links, and the founding year;
    no website. About 90% are outside North America and come out as out-of-scope."""
    src = PROGRAMS["ef"]["source"]
    page = get(src)
    m = re.search(r"var php_variables = (\{.*?\});", page)
    if not m:
        return []
    pv = json.loads(m.group(1))
    chunks, n = [page], 1
    while n < 60:
        more = post(pv["ajax_url"], {"action": "loadmore", "query": pv["posts"], "page": n, "format": "row"})
        if "tile--company" not in more:
            break
        chunks.append(more)
        n += 1
        time.sleep(0.5)
    roster, seen = [], set()
    for tile in "".join(chunks).split("tile--company")[1:]:
        name = re.search(r'data-companyname="([^"]+)"', tile)
        slug = re.search(r'data-companyslug="([^"]+)"', tile)
        if not name or not slug or slug.group(1) in seen:
            continue
        seen.add(slug.group(1))
        city = re.search(r"class='locationtag'[^>]*>([^<]+)<", tile)
        city = html.unescape(city.group(1).strip()) if city else ""
        desc = re.search(r'tile__description[^>]*>(.*?)</div>', tile, re.S)
        founded = re.search(r"Founded\s*</div>.*?(\d{4})", tile, re.S)
        founders = [{"name": html.unescape(nm.strip()), "linkedin": href.strip(), "title": role.strip()}
                    for role, href, nm in re.findall(
                        r'meta__row__role[^>]*>([^<]*)<.*?<a class="text-link" href="([^"]+)"[^>]*>([^<]+)</a>',
                        tile, re.S)]
        roster.append({"name": html.unescape(name.group(1)), "location": EF_CITY.get(city, city),
                       "one_liner": text_of(desc.group(1)) if desc else "",
                       "cohort": f"founded {founded.group(1)}" if founded else "",
                       "source_url": f"https://www.joinef.com/companies/{slug.group(1)}/", "founders": founders})
    return roster


AFORE_REGIONS = {"Bay Area": "San Francisco, California", "NYC": "New York, New York",
                 "LA": "Los Angeles, California", "Boston": "Boston, Massachusetts",
                 "Seattle": "Seattle, Washington", "Denver": "Denver, Colorado",
                 "Portland": "Portland, Oregon", "Remote": ""}


def fetch_afore():
    """afore.vc/portfolio is server-rendered Webflow: website link, name, one-liner
    and an HQ region ("Bay Area", "NYC", "Canada"...). No founders. It holds two
    lists of the same portfolio: a plain list capped at 100 items, and a featured
    list paged 25 at a time through ?6e013cc4_page=N (its "Load More" button).
    Neither is complete on its own, so both are read and merged by name."""
    src = PROGRAMS["afore"]["source"]
    roster, seen = [], set()

    def add(name, site, region, blurb):
        name = html.unescape(name.strip())
        if not site or not name or name in seen:
            return
        seen.add(name)
        region = html.unescape(region.strip())
        roster.append({"name": name, "website": site, "location": AFORE_REGIONS.get(region, region),
                       "one_liner": text_of(blurb) if blurb else "", "source_url": src, "founders": []})

    page = get(src)
    for item in page.split('role="listitem" class="w-dyn-item"')[1:]:
        site = re.search(r'<a href="(https?://[^"]+)"', item)
        name = re.search(r'<h3 class="t-48">([^<]+)</h3>', item)
        blurb = re.search(r'<p class="t-16">(.*?)</p>', item, re.S)
        region = re.search(r'text-all-caps">([^<]+)<', item)
        if site and name:
            add(name.group(1), site.group(1), region.group(1) if region else "", blurb.group(1) if blurb else "")
    n = 1
    while True:
        for item in page.split("portfolio__featured-list-item_reg w-dyn-item")[1:]:
            site = re.search(r'<a href="(https?://[^"]+)" class="portfolio-link', item)
            name = re.search(r'<h3 class="t-48 is-portfolio">([^<]+)</h3>', item)
            blurb = re.search(r'<p class="t-16 is-portfolio-2">(.*?)</p>', item, re.S)
            region = re.search(r'<div class="tag-item">([^<]+)</div>', item)
            if site and name:
                add(name.group(1), site.group(1), region.group(1) if region else "", blurb.group(1) if blurb else "")
        n += 1
        if f"?6e013cc4_page={n}" not in page or n > 20:
            break
        page = get(f"{src}?6e013cc4_page={n}")
    return roster


def fetch_founders_embassy():
    """foundersembassy.com (Squarespace) lists alumni as text blocks: a linked
    name, a one-liner and "<Country> | <Cohort> Class". It brings international
    startups to Silicon Valley, so only the Canadian and US rows are kept."""
    roster, seen = [], set()
    # The 2020 Borderless class is one paragraph per company instead:
    # <a>Name</a> (Country) <strong>one-liner</strong>
    src20 = "https://www.foundersembassy.com/borderless-series-summer-2020-class"
    for para in re.findall(r"<p[^>]*>(.*?)</p>", get(src20), re.S):
        link = re.search(r'<a href="([^"]+)"[^>]*>(.*?)</a>(.*)', para, re.S)
        if not link:
            continue
        rest = text_of(link.group(3))
        tag = re.match(r"\(?\s*\(?([^)]+)\)\s*(.*)", rest)
        name = text_of(link.group(2))
        if not tag or not re.search(r"canada|\bus\b|usa|united states", tag.group(1), re.I) or name.lower() in seen:
            continue
        seen.add(name.lower())
        country = tag.group(1).strip()
        roster.append({"name": name, "website": link.group(1),
                       "location": "United States" if re.search(r"\bUS\b", country) else country,
                       "cohort": "Borderless Summer 2020", "one_liner": tag.group(2).strip(),
                       "source_url": src20, "founders": []})
    for src in [PROGRAMS["founders-embassy"]["source"]]:
        for block in get(src).split("sqs-html-content")[1:]:
            link = re.search(r'<a href="([^"]+)"[^>]*>(.*?)</a>', block, re.S)
            tag = re.search(r"<em>([^<|]+)\|([^<]+)</em>", block)
            if not link or not tag:
                continue
            country, cohort = tag.group(1).strip(), tag.group(2).strip()
            name = text_of(link.group(2))
            if not re.search(r"canada|\bus\b|usa|united states", country, re.I) or name.lower() in seen:
                continue
            seen.add(name.lower())
            paras = [text_of(x) for x in re.findall(r"<p[^>]*>(.*?)</p>", block, re.S)]
            blurb = next((x for x in paras[1:] if x and "|" not in x), "")
            roster.append({"name": name, "website": link.group(1), "location": country, "cohort": cohort,
                           "one_liner": blurb, "source_url": src, "founders": []})
    return roster


def fetch_agi_house():
    """agihouse.org is a single-page app: its portfolio (name, tag, link, logo) is
    hard-coded in the main JS bundle, /assets/index-<hash>.js, whose name changes
    with each deploy, so the bundle is found from the home page first. No founders
    or locations. The bundle's own AGI House Labs entry is skipped."""
    home = get(PROGRAMS["agi-house"]["source"])
    js = re.search(r'src="(/assets/index-[^"]+\.js)"', home)
    if not js:
        return []
    bundle = get("https://www.agihouse.org" + js.group(1))
    roster = []
    for m in re.finditer(r'\{name:"([^"]+)",tag:"([^"]*)",href:"(https?://[^"]+)",logo:', bundle):
        name, tag, site = m.groups()
        if domain(site) == "agihouse.org":
            continue
        roster.append({"name": name, "website": site, "one_liner": tag, "cohort": "portfolio",
                       "source_url": "https://www.agihouse.org/", "founders": []})
    return roster


def fetch_panache():
    """panache.vc/portfolio is a server-rendered Wix repeater: each list item has the
    company's link, its name and a 'City, Province, Country' line (and 'ACQUIRED' for
    exits). No founders. Most companies are Canadian-headquartered, so the legal
    entity (terms/privacy pages) decides scope before any founder research."""
    page = get(PROGRAMS["panache"]["source"])
    roster, seen = [], set()
    for item in page.split('role="listitem"')[1:]:
        links = [u for u in re.findall(r'href="(https?://[^"]+)"', item)
                 if not re.search(r"panache\.vc|linkedin\.com", u)]
        texts = [html.unescape(re.sub(r"<[^>]+>", "", t)).replace("\u200b", "").strip()
                 for t in re.findall(r"<h\d[^>]*>(.*?)</h\d>", item, re.S)]
        texts = [t for t in texts if t]
        if not links or not texts or domain(links[0]) in seen:
            continue
        seen.add(domain(links[0]))
        loc = next((t for t in texts[1:] if "," in t), "")
        roster.append({"name": texts[0], "website": links[0], "location": loc,
                       "cohort": "acquired" if "ACQUIRED" in texts else "portfolio",
                       "source_url": PROGRAMS["panache"]["source"], "founders": []})
    return roster


def fetch_n49p():
    """n49p.com/portfolio is a Webflow list paged with ?f9f32908_page=N (about 20 a
    page). Each card has the name, a one-liner, an Active/Exited tag (with the buyer
    when known) and the company link; no founders or locations. N49P backs
    Canadian founders, so as with Panache the entity decides scope first."""
    roster, seen = [], set()
    for page in range(1, 20):
        t = get(f"{PROGRAMS['n49p']['source']}?f9f32908_page={page}")
        new = 0
        for card in t.split('role="listitem"')[1:]:
            name = re.search(r'class="[^"]*(?:heading|portfolio)[^"]*"[^>]*>([^<]{2,60})<', card)
            if not name or name.group(1) in seen:
                continue
            seen.add(name.group(1))
            new += 1
            links = [u for u in re.findall(r'href="(https?://[^"]+)"', card)
                     if not re.search(r"n49p\.com|linkedin\.com", u)]
            text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", card))).strip()
            blurb = text.split(name.group(1), 1)[-1].split("●")[0].strip().lstrip('"> ').strip()
            roster.append({"name": html.unescape(name.group(1)).strip(), "website": links[0].split("#")[0] if links else "",
                           "cohort": "exited" if "Exited" in text else "portfolio", "one_liner": blurb[:200],
                           "source_url": PROGRAMS["n49p"]["source"], "founders": []})
        if not new or f"f9f32908_page={page + 1}" not in t:
            break
        time.sleep(0.5)
    return roster


MAPLE_HQ = {"San Francisco": "San Francisco, California", "Santa Cruz": "Santa Cruz, California", "Brooklyn": "Brooklyn, New York",
            "New York": "New York, New York", "Boston": "Boston, Massachusetts", "Austin": "Austin, Texas", "Miami": "Miami, Florida",
            "Toronto": "Toronto, ON, Canada", "Vancouver": "Vancouver, BC, Canada", "Calgary": "Calgary, AB, Canada",
            "Montreal": "Montreal, QC, Canada", "Saskatchewan": "Saskatchewan, Canada",
            "Singapore": "Singapore, Singapore", "Korea": "Seoul, South Korea"}


def fetch_maple():
    """maplevc.com/portfolio is static HTML: one <a class="port-card"> per company with
    the site link (sometimes "#"), the logo's alt text as the name, one founder, a
    tagline, "From <X>" / "HQ <City>" meta items and a data-stage (seed ... acquired).
    "From <X>" is usually a school (McGill, Waterloo) but can be a place (Toronto,
    Saskatchewan) or "Dropped Out", so it goes in the founder's bio, not schools."""
    page = get(PROGRAMS["maple"]["source"])
    roster = []
    for card in re.findall(r'<a class="port-card[^"]*"(.*?)</a>', page, re.S):
        clean = lambda x: html.unescape(re.sub(r"<[^>]+>", "", x)).strip()
        href = re.search(r'href="([^"]*)"', card)
        name = re.search(r'port-card-logo"><img[^>]*alt="([^"]*)"', card)
        founder = re.search(r'port-card-founder">(.*?)</div>', card, re.S)
        tag = re.search(r'port-card-tag">(.*?)</div>', card, re.S)
        meta = [clean(m) for m in re.findall(r'port-card-meta-item">(.*?)</span>', card, re.S)]
        stage = re.search(r'data-stage="([^"]+)"', card)  # "acquired" for exits (the badge is inside the card)
        if not name:
            continue
        origin = next((m for m in meta if m.startswith("From ") or m == "Dropped Out"), "")
        hq = next((m[3:] for m in meta if m.startswith("HQ ")), "")
        # Cards give a bare city; add the state or country so in_us() can tell.
        hq = MAPLE_HQ.get(hq, hq)
        site = href.group(1) if href and href.group(1).startswith("http") else ""
        roster.append({"name": html.unescape(name.group(1)).strip(), "website": site, "location": hq,
                       "cohort": stage.group(1) if stage else "portfolio",
                       "one_liner": clean(tag.group(1)) if tag else "",
                       "source_url": PROGRAMS["maple"]["source"],
                       "founders": [{"name": clean(founder.group(1)), "title": "Founder",
                                     "bio": f"Maple VC portfolio card: {origin}" if origin else ""}] if founder else []})
    return roster


def fetch_radical():
    """radical.vc is WordPress: /wp-json/wp/v2/company lists the portfolio posts (title,
    link) with empty content, so each /portfolio/<slug>/ page is read. Pages give the
    site (co-meta-item-web), Investment Year, a co-desc paragraph that often says where
    the company was founded or is based, status tags (Acquired, IPO) and the founders,
    either as co-founder-name/co-founder-role cards or as a comma list in a "Founders"
    meta item on newer pages."""
    api = json.loads(get("https://radical.vc/wp-json/wp/v2/company?per_page=100"))
    clean = lambda x: re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", x))).strip()
    roster = []
    for post in api:
        url = post["link"]
        try: t = get(url)
        except Exception: continue
        name = html.unescape(post["title"]["rendered"]).strip()
        site = re.search(r'co-meta-item-web">.*?<a href="(https?://[^"]+)"', t, re.S)
        meta = dict((clean(k), clean(v)) for k, v in re.findall(
            r'<div class="co-meta-item[^"]*">\s*<label>(.*?)</label>\s*<span>(.*?)</span>', t, re.S))
        desc = " ".join(clean(d) for d in re.findall(r'<div class="co-desc">(.*?)</div>', t, re.S))
        tags = [clean(x) for x in re.findall(r'<span class="co-tag[^"]*">(.*?)</span>', t, re.S)]
        cards = re.findall(r'co-founder-name">(.*?)</div>\s*<div class="co-founder-role">(.*?)</div>', t, re.S)
        people = [(clean(n), clean(r)) for n, r in cards] or \
                 [(n.strip(), "Founder") for n in re.split(r",| & ", meta.get("Founders", "")) if n.strip()]
        status = [x for x in tags if x.lower() in ("acquired", "ipo", "public")]
        roster.append({"name": name, "website": site.group(1) if site else "", "location": "",
                       "cohort": " ".join([meta.get("Investment Year", "")] + status).strip(),
                       "one_liner": desc[:900], "source_url": url,
                       "founders": [{"name": n, "title": r, "bio": "Radical Ventures portfolio founder"} for n, r in people]})
        time.sleep(0.4)
    return roster

GOLDEN_PLACE = {"san francisco": "San Francisco, California", "new york": "New York, New York", "nyc": "New York, New York",
                "boston": "Boston, Massachusetts", "los angeles": "Los Angeles, California", "toronto": "Toronto, ON, Canada",
                "waterloo": "Waterloo, ON, Canada", "kitchener": "Kitchener, ON, Canada", "vancouver": "Vancouver, BC, Canada",
                "montreal": "Montreal, QC, Canada", "calgary": "Calgary, AB, Canada", "ottawa": "Ottawa, ON, Canada",
                "edmonton": "Edmonton, AB, Canada", "winnipeg": "Winnipeg, MB, Canada", "victoria": "Victoria, BC, Canada",
                "kitchener/waterloo": "Kitchener-Waterloo, ON, Canada", "toronto & waterloo": "Toronto, ON, Canada",
                "canada west": "Vancouver, BC, Canada", "new york city": "New York, New York",
                "bay area": "San Francisco Bay Area, California", "rochester": "Rochester, New York",
                "austin": "Austin, Texas", "miami": "Miami, Florida", "seattle": "Seattle, Washington",
                "new york city, boston": "New York, New York", "halifax": "Halifax, NS, Canada",
                "saskatoon": "Saskatoon, SK, Canada", "quebec city": "Quebec City, QC, Canada"}
# Golden's Location is sometimes a company's Canadian office (Faire shows Kitchener/Waterloo),
# so Canadian-located rows get a legal-page scan for US entity text before they are set aside.


def fetch_golden():
    """golden.ventures/portfolio (Webflow): /portfolio/<slug> links across ?ab2cb7d2_page=1,2...
    Each company page has the name in h4.modal__title, a modal__description, a LEADERS
    line, Year Invested, Category, Location and a "Visit Site" link. Both the "acquired"
    and "IPO" badges are in every page; the one that applies lacks w-condition-invisible."""
    slugs = []
    for n in range(1, 8):
        page = get(f"{PROGRAMS['golden']['source']}?ab2cb7d2_page={n}")
        new = [x for x in dict.fromkeys(re.findall(r'href="/portfolio/([a-z0-9-]+)"', page)) if x not in slugs]
        if not new:
            break
        slugs += new
    clean = lambda x: re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " | ", x))).strip()
    roster = []
    for slug in slugs:
        url = f"https://golden.ventures/portfolio/{slug}"
        try: t = get(url)
        except Exception: continue
        t = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", t)
        text = re.sub(r"(\s*\|\s*)+", " | ", clean(t))
        name = re.search(r'<h4 class="modal__title">(.*?)</h4>', t, re.S)
        name = html.unescape(re.sub(r"<[^>]+>", "", name.group(1))).strip() if name else slug
        status = [b for b, cls in (("acquired", "acquired-badge2"), ("IPO", "ipo_badge"))
                  if re.search(r'class="' + cls + r'"', t)]
        desc = re.search(r'<div class="modal__description">(.*?)</div>', t, re.S)
        field = lambda label: (re.search(re.escape(label) + r" \| (.*?) \|", text) or [None, ""])[1]
        leaders = [x.strip() for x in re.split(r",| & ", field("LEADERS")) if x.strip()]
        loc = field("Location")
        loc = GOLDEN_PLACE.get(loc.lower(), loc)
        site = re.search(r'href="(https?://[^"]+)"[^>]*>\s*(?:<[^>]+>\s*)*Visit Site', t)
        roster.append({"name": name, "website": site.group(1) if site else "", "location": loc,
                       "cohort": " ".join(x for x in (field("Year Invested"), field("Category"), *status) if x),
                       "one_liner": clean(desc.group(1)).strip(" |") if desc else "", "source_url": url,
                       "founders": [{"name": n, "title": "Leader", "bio": "Golden Ventures portfolio leader"} for n in leaders]})
        time.sleep(0.4)
    return roster


US_STATE = {"AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California", "CO": "Colorado",
            "CT": "Connecticut", "DE": "Delaware", "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho",
            "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
            "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
            "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
            "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York", "NC": "North Carolina",
            "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania",
            "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas",
            "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington", "WV": "West Virginia",
            "WI": "Wisconsin", "WY": "Wyoming", "DC": "District of Columbia"}
CA_PROV = {"ON", "QC", "BC", "AB", "SK", "MB", "NS", "NB", "NL", "PE", "YT", "NT", "NU"}


def fetch_velocity():
    """Velocity lists ~650 companies; the /companies grid has no locations, so read each
    /company/<slug> page from the sitemap (0.4 s apart). A page gives the name, the
    site link, 'Founders <names>', 'Location: City, ST', 'Status:' and 'Year joined:'.
    US state codes become full names (so in_us() works) and provinces get ', Canada'.
    Velocity backs Waterloo students, alumni and some outside founders, so the bio
    marks the lead but schooling still needs confirming."""
    sm = get("https://www.velocityincubator.com/sitemap.xml")
    slugs = sorted(set(re.findall(r"velocityincubator\.com/company/([a-z0-9-]+)", sm)) - {"uwvelocity"})
    roster = []
    for slug in slugs:
        url = f"https://www.velocityincubator.com/company/{slug}"
        try:
            t = get(url)
        except Exception:
            continue
        clean = lambda x: re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", x))).strip()
        name = re.search(r'<h1 class="company_heading[^"]*">(.*?)</h1>', t, re.S)
        name = clean(name.group(1)) if name else slug
        # The "Visit company" button carries the site; other links (LinkedIn, Threads) are socials.
        site = re.search(r'<a href="(https?://[^"]+)"[^>]*class="ext_button_url[^"]*"[^>]*><div class="linkedin-text">Visit company', t)
        site = site.group(1) if site else ""
        names = [clean(n) for n in re.findall(r'class="text-block-9-copy founder">(.*?)</div>', t, re.S)]
        names = list(dict.fromkeys(n for n in names if n))
        det = dict((clean(k).rstrip(":"), clean(v)) for k, v in re.findall(
            r'<div class="detail_item"><div[^>]*class="text-block-9">(.*?)</div><div class="text-block-9-copy">(.*?)</div>', t, re.S))
        loc, status, year = det.get("Location", ""), det.get("Status", ""), det.get("Year joined", "")
        parts = [p.strip() for p in loc.split(",")]
        if len(parts) >= 2 and parts[-1].upper() in US_STATE:
            loc = ", ".join(parts[:-1] + [US_STATE[parts[-1].upper()]])
        elif len(parts) >= 2 and parts[-1].upper() in CA_PROV:
            loc = loc + ", Canada"
        roster.append({"name": name, "website": site, "location": loc,
                       "cohort": f"{status.lower() or 'unknown'} {year}".strip(), "source_url": url,
                       "founders": [{"name": n, "title": "Founder", "bio": "Velocity (University of Waterloo) founder"} for n in names]})
        time.sleep(0.4)
    return roster


def fetch_ripple():
    """rippleventures.com/portfolio renders <li><a href=SITE class="inline-link">Name</a> — one-liner.
    [Fund N] (YEAR)</li>. No founders or HQ are given."""
    page = get(PROGRAMS["ripple"]["source"])
    page = page.replace("<!-- -->", "")
    roster = []
    for site, name, rest in re.findall(r'<li><a href="(https?://[^"]+)"[^>]*class="inline-link">(.*?)</a>(.*?)</li>', page, re.S):
        rest = html.unescape(re.sub(r"<[^>]+>", "", rest)).strip(" —-")
        m = re.match(r"(.*?)\s*\[(.*?)\]\s*\((\d{4})\)", rest)
        roster.append({"name": html.unescape(name).strip(), "website": site,
                       "cohort": f"{m.group(2)} {m.group(3)}" if m else "", "one_liner": m.group(1).strip() if m else rest,
                       "source_url": PROGRAMS["ripple"]["source"], "founders": []})
    return roster


def fetch_northside():
    """northside.ventures/portfolio: <a href=SITE class="portfolio_card"> with a tagline (sectors),
    an h3 name and a one-liner. Stealth cards link to "#", so their names get the sector added."""
    page = get(PROGRAMS["northside"]["source"])
    unesc = lambda x: html.unescape(re.sub(r"<[^>]+>", "", x)).strip()
    roster = []
    for site, body in re.findall(r'<a [^>]*href="([^"]*)"[^>]*class="portfolio_card[^"]*"(.*?)</a>', page, re.S):
        tag = re.search(r'text-style-tagline">(.*?)</div>', body)
        name = re.search(r"<h3[^>]*>(.*?)</h3>", body)
        one = re.search(r"<p[^>]*>(.*?)</p>", body)
        tag, name = unesc(tag.group(1)) if tag else "", unesc(name.group(1)) if name else ""
        if not site.startswith("http"):
            site, name = "", f"{name} ({tag})"
        roster.append({"name": name, "website": site, "location": "", "cohort": tag,
                       "one_liner": unesc(one.group(1)) if one else "",
                       "source_url": PROGRAMS["northside"]["source"], "founders": []})
    return roster


def fetch_frontrow():
    """frontrow.ventures is Astro: every company is a <button class="company-tile"> whose data-
    attributes hold the name, province (data-geography), schools of the team as a comma list
    (data-school, not per founder), stage label, founders as a comma list, website and description."""
    page = get(PROGRAMS["frontrow"]["source"])
    roster = []
    for tag in re.findall(r'<button type="button" class="company-tile"(.*?)>', page, re.S):
        a = {k: html.unescape(v).strip() for k, v in re.findall(r'data-([a-z-]+)="([^"]*)"', tag)}
        if not a.get("company-name"): continue
        schools = [x.strip() for x in a.get("school", "").split(",") if x.strip() and x.strip() != "Other"]
        roster.append({"name": a["company-name"], "website": a.get("website", ""),
                       "location": f"{a['geography']}, Canada" if a.get("geography") else "",
                       "cohort": a.get("stage-label", ""), "one_liner": a.get("description", ""),
                       "source_url": PROGRAMS["frontrow"]["source"],
                       "founders": [{"name": n.strip(), "title": "Founder",
                                     "bio": "Front Row Ventures portfolio founder; team schools: " + ", ".join(schools)}
                                    for n in a.get("founders", "").split(",") if n.strip()]})
    return roster

def fetch_garage():
    """garage.vc homepage: <h1 class="heading-5"> section titles (Moonshots, Enterprise, Exits) each followed
    by Webflow list items holding text-block-8 (name), text-block-10 (one-liner) and a link. Exit links often
    point to an acquisition press release, so a link with a path is kept as the source, not the website."""
    page = get(PROGRAMS["garage"]["source"])
    unesc = lambda x: html.unescape(re.sub(r"<[^>]+>", "", x)).strip()
    heads = [(m.start(), unesc(m.group(1))) for m in re.finditer(r'<h1 class="heading-5">(.*?)</h1>', page, re.S)]
    roster, seen = [], set()
    for n, (start, sect) in enumerate(heads):
        end = heads[n + 1][0] if n + 1 < len(heads) else len(page)
        for name, one, link in re.findall(r'class="text-block-8">(.*?)</div><div class="text-block-10">(.*?)</div>'
                                          r'<a href="([^"]*)"', page[start:end], re.S):
            name = unesc(name)
            if name.lower() in seen: continue
            seen.add(name.lower())
            press = sect == "Exits" and re.sub(r"^https?://[^/]+", "", link).strip("/") != ""
            roster.append({"name": name, "website": "" if press else link, "location": "", "cohort": sect,
                           "one_liner": unesc(one), "source_url": link if press else PROGRAMS["garage"]["source"],
                           "founders": []})
    return roster

def fetch_standup():
    """standupvc.com: the list page links /portfolio/<slug>; each company page has h1.port_company-name, a
    "Company Website" port_link, founders as <br>-separated lines in .portfolio-founders, and h6 values after
    the Sector/Location/Status subheads (the live status lacks w-condition-invisible). US state codes are
    expanded so in_us() can read them; Canadian provinces stay as they are and fail in_us()."""
    base = "https://www.standupvc.com"
    slugs = sorted(set(re.findall(r'href="/portfolio/([^"/#?]+)"', get(PROGRAMS["standup"]["source"]))))
    unesc = lambda x: html.unescape(re.sub(r"<[^>]+>", "", x)).strip()
    roster = []
    for slug in slugs:
        page = get(f"{base}/portfolio/{slug}")
        time.sleep(0.4)
        name = re.search(r'<h1 class="port_company-name">(.*?)</h1>', page, re.S)
        if not name: continue
        site = re.search(r'<a href="([^"]+)" class="port_link">Company Website</a>', page)
        fblock = re.search(r'class="portfolio-founders w-richtext">(.*?)</div>', page, re.S)
        founders = [unesc(x) for x in re.split(r"<br\s*/?>|</p>\s*<p>", fblock.group(1))] if fblock else []
        field = lambda label: (re.search(rf'is-portfolio">{label}</div>\s*<h6[^>]*>(.*?)</h6>', page, re.S) or [None, ""])[1]
        loc = unesc(field("Location"))
        parts = [x.strip() for x in loc.split(",")]
        if len(parts) >= 2 and parts[-1].upper() in US_STATE:
            loc = ", ".join(parts[:-1] + [US_STATE[parts[-1].upper()]])
        exited = 'class="status-exited"' in page
        overview = re.search(r'<div class="port_overview">(.*?)</div>', page, re.S)
        roster.append({"name": unesc(name.group(1)), "website": site.group(1) if site else "", "location": loc,
                       "cohort": ("Exited" if exited else "Active") + (" / " + unesc(field("Sector")) if field("Sector") else ""),
                       "one_liner": unesc(overview.group(1))[:300] if overview else "",
                       "source_url": f"{base}/portfolio/{slug}",
                       "founders": [{"name": n, "title": "Founder", "bio": ""} for n in founders if n]})
    return roster

def fetch_nextcanada():
    """nextcanada.com/directory/ventures/ lists every venture on one page as <section class="venture">
    with h1.name, p.description, a Website link, a Cohort line (program, year) and founders as
    <a class="name" href="linkedin">Name<svg></a>, or <div class="name"> when no link is given.
    Next 36 and Next AI take people studying or living in Canada, so founders are usually
    Canadian-educated (residence alone doesn't count); the screen is mostly about US HQ."""
    page = get(PROGRAMS["nextcanada"]["source"])
    unesc = lambda x: html.unescape(re.sub(r"<[^>]+>", "", x)).strip()
    roster = []
    for block in page.split('<section class="venture">')[1:]:
        block = re.sub(r"<svg.*?</svg>", "", block.split("</section>")[0], flags=re.S)
        name = re.search(r'<h1 class="name">(.*?)</h1>', block, re.S)
        if not name: continue
        desc = re.search(r'<p class="description">(.*?)</p>', block, re.S)
        site = re.search(r'Website:</h2><div class="value"><a href="([^"]*)"', block)
        cohort = re.search(r'Cohort:</h2><div class="value">(.*?)</div></div>', block, re.S)
        cohort = unesc(cohort.group(1)) if cohort else ""
        founders = []
        for tag, attrs, nm in re.findall(r'<(a|div) class="name"([^>]*)>(.*?)</\1>', block, re.S):
            href = re.search(r'href="([^"]*)"', attrs)
            li = href.group(1).strip() if href and "linkedin.com/in/" in href.group(1) else ""
            nm = re.sub(r'<span class="cohort">.*?</span>', "", nm, flags=re.S)  # alumni of an earlier cohort
            founders.append({"name": unesc(nm), "title": "Founder", "linkedin": li,
                             "bio": f"NEXT Canada founder ({cohort})"})
        roster.append({"name": unesc(name.group(1)), "website": site.group(1).strip() if site else "",
                       "location": "", "cohort": cohort, "one_liner": unesc(desc.group(1)) if desc else "",
                       "source_url": PROGRAMS["nextcanada"]["source"], "founders": founders})
    return roster

FETCHERS = {"discipulus": fetch_discipulus, "founders_inc": fetch_founders_inc, "ef": fetch_ef,
            "afore": fetch_afore, "founders_embassy": fetch_founders_embassy, "agi_house": fetch_agi_house,
            "panache": fetch_panache, "n49p": fetch_n49p, "maple": fetch_maple,
            "velocity": fetch_velocity, "ripple": fetch_ripple, "radical": fetch_radical, "golden": fetch_golden,
            "northside": fetch_northside, "frontrow": fetch_frontrow, "garage": fetch_garage, "standup": fetch_standup,
            "nextcanada": fetch_nextcanada}


# ── screening ──

def founder(f, source):
    schools = [s for s in (f.get("schools") or []) if s]
    return {"name": f["name"].strip(), "title": (f.get("title") or "").strip(),
            "linkedin": linkedin_url(f.get("linkedin")) if f.get("linkedin") else "",
            "schools": schools, "edu": source if schools else "unchecked",
            "bio_flags": bio_flags(f.get("bio") or ""), "flags": []}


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


def entry_key(c):
    d = domain(c.get("website"))
    return d if d and d not in NOT_A_SITE else name_key(c["name"])


def find_logged(log, c, k):
    """The logged entry for roster row c, or None.

    Keys are fixed at first sight, so a company first logged by name (no website
    yet) keeps its name key after its website is filled in, and a website fixed
    by hand later no longer matches its key. Match on the key, then on the
    logged website's domain, then on the name when one side has no website or
    both sites agree, so a re-import never logs the same company twice."""
    if k in log["companies"]:
        return log["companies"][k]
    dom = domain(c.get("website"))
    dom = "" if dom in NOT_A_SITE else dom
    nk = name_key(c["name"])
    for e in log["companies"].values():
        edom = domain(e.get("website"))
        edom = "" if edom in NOT_A_SITE else edom
        if dom and edom == dom:
            return e
        if name_key(e["name"]) == nk and (not dom or not edom or dom == edom):
            return e
    return None


def screen_roster(log, roster, db, label):
    _, by_dom, by_name, people = db
    by_key = {name_key(n): i for n, i in by_name.items()}
    yc, new, grown = None, [], []
    for c in roster:
        k = entry_key(c)
        founders = [founder(f, label) for f in c.get("founders") or [] if f.get("name")]
        e = find_logged(log, c, k)
        if e:  # known company: add only founders not logged before, fill gaps
            known = {f["name"].lower() for f in e["founders"]}
            added = [f for f in founders if f["name"].lower() not in known]
            e["founders"] += added
            for fld in ("website", "location", "one_liner", "cohort"):
                if not e.get(fld) and c.get(fld):
                    e[fld] = c[fld]
            if added:
                rescore(e, people)
                grown.append((e, added))
            continue
        dom = domain(c.get("website"))
        dom = "" if dom in NOT_A_SITE else dom
        # Same name is not enough (two different "Weave"s): match a name only
        # when one of its founders is also in that database entry.
        named = by_name.get(c["name"].lower()) or by_key.get(name_key(c["name"]))
        if named and not any(named in people.get(f["name"].lower(), []) for f in founders):
            named = None
        e = {"key": k, "name": c["name"], "website": c.get("website") or "", "cohort": c.get("cohort") or "",
             "location": c.get("location") or "", "one_liner": c.get("one_liner") or "",
             "sources": [u for u in [c.get("source_url")] if u], "first_seen": today(),
             "founders": founders, "outcome": None,
             "db_id": (by_dom.get(dom) if dom else None) or named,
             "page_flags": bio_flags(c.get("location") or "") + bio_flags(c.get("one_liner") or "")}
        if dom and not e["db_id"] and any(f["edu"] == "unchecked" for f in founders):
            if yc is None:
                yc = yc_index()
            if dom in yc:
                add_yc_schools(e, yc[dom])
        rescore(e, people)
        log["companies"][k] = e
        new.append(e)
    return new, grown


TODO_OUTCOMES = ("no-founders", "unchecked", "pending")


def export_todo(log, prefix, groups=3, since=None, outcomes=TODO_OUTCOMES):
    """Split the companies still to screen into agent batch files <prefix>N.json."""
    todo = [e for e in log["companies"].values() if e.get("outcome") in outcomes
            and (not since or e.get("first_seen", "") >= since)]
    keys = {id(e): k for k, e in log["companies"].items()}
    rows = [{"key": keys[id(e)], "name": e["name"], "website": e.get("website") or "", "cohort": e.get("cohort") or "",
             "location": e.get("location") or "", "one_liner": e.get("one_liner") or "",
             "source": (e.get("sources") or [""])[0], "note": e.get("note") or "",
             # founders already screened keep their schools; agents check only "to_check"
             "founders": [{"name": f["name"], "title": f.get("title") or "", "schools": f.get("schools") or [],
                           "linkedin": f.get("linkedin") or ""} for f in e["founders"]],
             "to_check": [f["name"] for f in e["founders"] if f.get("edu") == "unchecked"] or ["(identify the founders)"]}
            for e in todo]
    groups = max(1, min(groups, len(rows) or 1))
    paths = []
    for g in range(groups):
        part = rows[g::groups]
        if part:
            paths.append(f"{prefix}{g + 1}.json")
            with open(paths[-1], "w") as fh:
                json.dump(part, fh, indent=1, ensure_ascii=False)
    return len(rows), paths


# Agent verdict -> log outcome. "qualifies" and "unclear" become pending for a
# manual decision (then --set added/held/excluded); the rest are recorded as
# decided so a later re-import or rescore keeps them.
VERDICTS = {"qualifies": "pending", "unclear": "pending", "not-found": "no-founders",
            "not-us": "out-of-scope", "no-canadian-link": "no-canadian-link", "not-reached": None}


def apply_results(log, results, people):
    """Merge research-agent output (local/sweep-brief.md, 'Roster screening')."""
    done, missing = 0, []
    for r in results:
        e = log["companies"].get(r.get("key") or "") or find_logged(log, {"name": r.get("name", ""),
                                                                    "website": r.get("website")}, r.get("key", ""))
        if not e:
            missing.append(r.get("key") or r.get("name"))
            continue
        if r.get("website") and not e.get("website"):
            e["website"] = r["website"]
        for row in e["founders"]:  # schools are a list; never a joined string
            if isinstance(row.get("schools"), str):
                row["schools"] = [s.strip() for s in row["schools"].split(";") if s.strip()]
            if not row["schools"]:
                row["edu"] = "unchecked"
        known = {f["name"].lower(): f for f in e["founders"]}
        for f in r.get("founders") or []:
            if not f.get("name"):
                continue
            sch = f.get("schools") or []
            sch = [sch] if isinstance(sch, str) else list(sch)
            sch = [s for s in sch if s and not re.match(r"(?i)\s*(not found|unknown|none)\b", str(s))]
            li = f.get("linkedin") or ""
            li = linkedin_url(li) if "linkedin.com/" in li else ""
            row = known.get(f["name"].lower())
            if row is None:
                row = {"name": f["name"].strip(), "title": f.get("title") or "", "linkedin": li,
                       "schools": [], "edu": "unchecked", "bio_flags": [], "flags": []}
                e["founders"].append(row)
                known[row["name"].lower()] = row
            if sch:
                row["schools"], row["edu"] = sch, "web"
            row["title"] = row.get("title") or f.get("title") or ""
            row["linkedin"] = row.get("linkedin") or li
            if f.get("x"):
                row["x"] = f["x"]
        verdict = r.get("verdict", "")
        if verdict not in VERDICTS:
            missing.append(f"{r.get('key')} (unknown verdict {verdict!r})")
            continue
        out = VERDICTS[verdict]
        if out is None:  # not-reached: founders found so far are kept, the outcome stays
            rescore(e, people)
            continue
        # "not-found" for a company whose founders are known means their schools weren't found.
        if out == "no-founders" and e["founders"]:
            out = "unchecked"
        # No Canadian tie seen, but a founder's schooling is still unknown: not fully
        # screened (the same rule rescore() applies).
        if out == "no-canadian-link" and (not e["founders"] or any(not f["schools"] for f in e["founders"])):
            out = "unchecked"
        # A Canadian school in what the agent reported always gets a manual look.
        if out in ("no-canadian-link", "unchecked") and any(school_flags(f["schools"]) for f in e["founders"]):
            out = "pending"
        if e.get("outcome") not in MANUAL:
            e["outcome"] = out
            if out in ("unchecked", "no-founders"):
                e.pop("decided", None)  # still open: let a later import with new founders rescore it
            else:
                e["decided"] = today()
        if r.get("note"):  # a recheck adds to the earlier note instead of replacing it
            old = e.get("note") or ""
            e["note"] = r["note"] if not old else old if r["note"] in old else f"{old} Recheck {today()}: {r['note']}"
        e["sources"] = list(dict.fromkeys((e.get("sources") or [])
                                          + [u for u in r.get("sources") or [] if "linkedin.com" not in u]))
        rescore(e, people)
        done += 1
    return done, missing


def main(argv):
    if not argv or argv[0] == "--programs":
        for p, cfg in PROGRAMS.items():
            path = log_path(p)
            counts = outcome_counts(load_log(path, {"companies": {}})["companies"].values()) if os.path.exists(path) else "no log yet"
            how = "fetcher" if cfg.get("fetcher") else "roster file"
            print(f"{p:18} {cfg['name']:22} {how:11} {counts}")
        return
    prog, argv = argv[0], argv[1:]
    if prog not in PROGRAMS and os.path.exists(log_path(prog)) and ("--todo" in argv or "--results" in argv):
        # rechecks work on any sweep log (YC, Speedrun, Neo...), not only roster programs
        PROGRAMS[prog] = {"name": prog, "source": ""}
    if prog not in PROGRAMS:
        return print(f"unknown program {prog!r}; add it to PROGRAMS. Known: {', '.join(PROGRAMS)}", file=sys.stderr)
    cfg, path = PROGRAMS[prog], log_path(prog)
    log = load_log(path, {"program": cfg["name"], "source": cfg["source"], "sweeps": [], "companies": {}})
    db = load_db()

    if "--set" in argv:
        i = argv.index("--set")
        e = log["companies"][argv[i + 1]]
        e.update(outcome=argv[i + 2], decided=today())
        if len(argv) > i + 3:  # adds to an earlier note instead of replacing it
            e["note"] = f"{e['note']} {argv[i + 3]}" if e.get("note") else argv[i + 3]
        save(log, path)
        return print(f"{argv[i + 1]}: {argv[i + 2]}")

    if "--queue" in argv:
        i = argv.index("--queue")
        n = int(argv[i + 1]) if len(argv) > i + 1 and argv[i + 1].isdigit() else 20
        todo = [e for e in log["companies"].values() if e["outcome"] == "unchecked"]
        q = [f["linkedin"] for e in todo for f in e["founders"] if f["edu"] == "unchecked" and f["linkedin"]]
        nolink = [f"{e['key']}: {f['name']}" for e in todo for f in e["founders"]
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
            rescore(e, db[3])
        save(log, path)
        return print(f"imported education for {n} founders; outcomes: {outcome_counts(log['companies'].values())}")

    if "--todo" in argv:
        i = argv.index("--todo")
        prefix = argv[i + 1]
        groups = int(argv[argv.index("--groups") + 1]) if "--groups" in argv else 3
        since = argv[argv.index("--since") + 1] if "--since" in argv else None
        outs = tuple(argv[argv.index("--outcomes") + 1].split(",")) if "--outcomes" in argv else TODO_OUTCOMES
        n, paths = export_todo(log, prefix, groups, since, outs)
        return print(f"{n} companies to screen -> {', '.join(paths) or 'nothing to do'} "
                     f"(brief: local/sweep-brief.md, 'Roster screening'; then --results)")

    if "--results" in argv:
        files = [a for a in argv[argv.index("--results") + 1:] if not a.startswith("--")]
        results = [r for f in files for r in json.load(open(f))]
        n, missing = apply_results(log, results, db[3])
        save(log, path)
        print(f"applied {n} results; outcomes: {outcome_counts(log['companies'].values())}")
        if missing:
            print(f"  not applied: {', '.join(map(str, missing))}", file=sys.stderr)
        for k, e in log["companies"].items():
            if e.get("outcome") == "pending":
                print(f"  PENDING {k}: {(e.get('note') or '')[-160:]}")
        return

    if "--import" in argv:
        src = argv[argv.index("--import") + 1]
        roster, how = json.load(open(src)), f"import {os.path.basename(src)}"
    elif cfg.get("fetcher"):
        roster, how = FETCHERS[cfg["fetcher"]](), "fetch"
        if not roster:
            return print(f"could not read {cfg['source']}; the page may have changed", file=sys.stderr)
    else:
        print(f"{prog} has no fetcher; build a roster file and use --import", file=sys.stderr)
        if cfg.get("refresh"):
            print("Where its roster comes from:\n  - " + "\n  - ".join(cfg["refresh"]), file=sys.stderr)
        return

    new, grown = screen_roster(log, roster, db, "roster")
    log["sweeps"].append({"date": today(), "how": how, "listed": len(roster), "new": len(new),
                          "new_founders": sum(len(a) for _, a in grown)})
    print(f"{cfg['name']}: {len(roster)} listed, {len(new)} new, {len(grown)} with new founders; "
          f"outcomes: {outcome_counts(log['companies'].values())}")
    for e in new:
        if e["outcome"] in ("pending", "in-db"):
            print(f"  {e['outcome'].upper()} {e['key']} ({e['location']}) db={e['db_id']} page: {e['page_flags']} "
                  f"founders: {[(f['name'], f['flags']) for f in e['founders'] if f['flags']]}")
    for e, added in grown:
        print(f"  NEW FOUNDERS {e['key']}: {[f['name'] for f in added]} -> {e['outcome']}")
    if "--dry-run" not in argv:
        save(log, path)
        print(f"log: research/{prog}.json  (next: check PENDING, then --queue for LinkedIn checks)")


if __name__ == "__main__":
    main(sys.argv[1:])
