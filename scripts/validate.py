#!/usr/bin/env python3
"""Validate data/companies.json and data/metadata.json.

Run locally with:  python3 scripts/validate.py
CI runs this on every push; a non-zero exit fails the build.
"""
import json
import re
import sys
from collections import Counter

ROOT = "data/"
SECTORS = {"AI", "Enterprise", "Health", "Consumer", "Fintech", "Industrial", "Crypto"}
CONNECTIONS = {
    "education", "birthplace", "citizenship",
    "education_citizenship", "birthplace_education",
}
COMPANY_REQUIRED = [
    "id", "name", "website", "description", "hq_city", "hq_region", "hq_country",
    "industry", "stage", "status", "founding_year", "yc_batch", "icon_url",
    "founders", "funding_rounds", "capital_raised_usd", "capital_raised_display",
    "metadata",
]
FOUNDER_REQUIRED = [
    "name", "role", "linkedin", "x_url", "bio", "wikipedia_url",
    "canadian_connection_type", "canadian_institution", "canadian_institutions",
]
ROUND_REQUIRED = [
    "date", "round", "kind", "amount_usd", "amount_display", "valuation_usd",
    "valuation_display", "lead_investors", "other_investors", "source_urls", "notes",
]
ROUND_ARRAYS = ["lead_investors", "other_investors", "source_urls"]

# funding_rounds is really a financial-history timeline: it holds priced rounds
# alongside acquisitions, listings, wind-downs and market-cap marks, because the
# valuation logic on the site derives a company's current mark from the latest
# entry by date and needs the exits in the same sequence. That is deliberate.
# What is not acceptable is leaving consumers to guess which is which — the
# analytics page used to infer it from a label list plus a regex over the notes,
# and got it wrong in both directions. So every round carries an explicit kind,
# and a label may only ever mean one of the two.
#   funding — primary capital raised by the company from investors
#   event   — anything else: ownership changes, listings, liquidity for existing
#             holders, post-listing instruments, and pure valuation marks
EVENT_ROUNDS = {
    "Acquired", "IPO", "SPAC", "Direct Listing", "Reverse Merger",
    "Spin-Off", "Wind Down", "Bankruptcy", "Restructuring", "Recapitalization",
    "Secondary", "Secondary Public Offering", "Tender Offer",
    "Post-IPO ATM", "Post-IPO Equity", "Market Cap",
}

# Debt is not tracked. Borrowing is not capital raised against the company's
# equity, the amounts are usually facility ceilings rather than money in the
# bank, and mixing the two inflates the Raised column and the totals on the
# front page — General Compute's $400M Upper90 facility against a $15M seed is
# the case that forced the rule. Seven rows were removed in October 2026
# (AppDirect x2, Highbeam, Solcoa, SingleStore, SoundHound's post-IPO debt and
# General Compute), each recorded in the entry's notes so the fact survives
# without being counted. Convertible notes are NOT debt for this purpose: they
# convert to equity and sit on the equity track, so they stay.
DEBT_ROUNDS = {
    "Debt Financing", "Venture Debt", "Debt - General", "Debt",
    "Post-IPO Debt", "Term Loan", "Credit Facility", "Revolver",
}
ROUND_KINDS = {"funding", "event"}

# Raised counts every dollar paid to the company for new shares, before and
# after it lists (methodology v1.5.0, December 2026). A valuation is post-money
# and a market cap includes the cash a listing put in the bank, so leaving the
# IPO out of Raised counted that cash as value the company had created:
# Anthropic read 12.1x its capital at the IPO price instead of 6.2x.
#
# Listings and post-listing share sales stay events, so "funding" still means
# the private-market rounds (raised while private, and what the analytics
# page compares with Canadian venture data). The money a listing or a later
# share sale paid to the company sits on the event row as to_company_usd:
# the company's own shares only, gross of fees, greenshoe included when it
# was exercised. amount_usd stays the headline deal size, which for an IPO
# also includes shares sold by existing holders. Those sellers' money, debt
# and convertibles, warrant and option exercises, and shares issued to buy
# other companies are not counted.
TO_COMPANY_ROUNDS = {"IPO", "SPAC", "Reverse Merger", "Post-IPO Equity", "Post-IPO ATM"}

# What kind of number metadata.valuation_usd is. Anything outside this set has
# no label in index.html and renders as a raw enum in the tooltip.
#
# pre_money is deliberately absent. Valuations here are post-money throughout,
# so the two are never mixed in a sort or a total. Where a source gives only a
# pre-money, add the round amount and record the post-money, saying in the
# notes that it is derived: Extropic's $36M pre plus its $14.1M seed is $50.1M.
VALUATION_TYPES = {
    "post_money", "market_cap", "acquisition",
    "secondary", "ipo", "post_bankruptcy",
}

# status and stage are two independent axes and must stay that way. status is
# the outcome; stage is the financing stage reached, which stays true after an
# exit — Slack is Acquired and Series H. When they shared one vocabulary an exit
# overwrote the financing history, and 14 entries ended up asserting both at
# once (status Inactive with stage Seed, status Private with stage Acquired).
import re as _re

STATUSES = {"Private", "Public", "Acquired", "Inactive"}

SLUG_RE = _re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


def slugify(name):
    """Mirror of slugify() in index.html — the site derives URLs with it."""
    return _re.sub(r"(^-|-$)", "", _re.sub(r"[^a-z0-9]+", "-", (name or "").lower()))

# canadian_city is the founder's Canadian home town, not their university's
# city — 29 records prove the two come apart (Brockville, Markham, Sault Ste.
# Marie). Values were drifting to bare 'Toronto', to provinces, and once to
# 'Canada', so the shape is pinned here.
# The Raised column is a money column. capital_raised_display holds a dollar
# figure or nothing at all — never prose. "Undisclosed", "N/A" and "Bootstrapped"
# had all appeared in it, which reads as a broken cell next to $3.6M. And the
# display has to agree with the number: null means unknown and renders as an
# em dash, 0 means the company genuinely raised nothing and renders as $0.
MONEY_RE = _re.compile(r"[~<>]?\$[\d.,]+[KMBT]?\+?")

DATE_RE = _re.compile(r"\d{4}(?:-\d{2}(?:-\d{2})?)?")
# The YC standard deal is $500K, historically $125K. Those cheques are counted in
# capital_raised_usd but were never itemised as rounds, which is why 46 companies
# come up short by exactly one of those amounts. Consistent, so not flagged.
YC_CHEQUES = {500_000, 125_000, 625_000}

CITY_RE = _re.compile(
    r"[^,]+, (AB|BC|MB|NB|NL|NS|NT|NU|ON|PE|QC|SK|YT)")
STAGES = {
    "Pre-Seed", "Seed", "Series A", "Series B", "Series C", "Series D",
    "Series E", "Series F", "Series G", "Series H", "Series I", "Series J",
    "Series K", "Series L", "Growth", "Bootstrapped", "Private (PE)",
    "Early Stage",
}

# hq_region is the sidebar's HQ filter key, so it is grouped by exact string.
# Writing "California" where every other entry says "CA" therefore splits one
# state into two filter rows that each count a fraction of the companies —
# which is exactly what happened to California, New York and Pennsylvania.
# Codes only, and only real ones.
US_STATES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL", "GA", "HI",
    "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN",
    "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH",
    "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA",
    "WV", "WI", "WY", "PR",
}

errors, warnings = [], []


def err(msg):
    errors.append(msg)


def warn(msg):
    warnings.append(msg)


def at_commit(ref):
    """(metadata, company count) at a git ref, or None if unavailable."""
    import subprocess
    try:
        m = subprocess.run(["git", "show", f"{ref}:data/metadata.json"],
                           capture_output=True, text=True, check=True).stdout
        c = subprocess.run(["git", "show", f"{ref}:data/companies.json"],
                           capture_output=True, text=True, check=True).stdout
        return json.loads(m), len(json.loads(c))
    except Exception:
        return None


def version_introduced_as_patch(ver, date_display, max_look=25):
    """Was `ver` introduced by a patch bump on `date_display`?

    Walks back until db_version differs from `ver`, then checks that the
    transition into `ver` was a patch bump and that the metadata date at that
    point matches today's. This has to scan rather than just look at HEAD~2:
    commits that change no entries (photo fixes, copy edits) sit between the
    patch bump and a later same-day addition, and an earlier version of this
    check wrongly failed those.
    """
    # Seed with HEAD, the newest snapshot carrying `ver`. Without this the
    # walk returns False whenever the bump happened at HEAD~1 — prev was still
    # None on the first iteration, so the one case the same-day exception
    # exists for, a second batch on the day of the bump, always failed.
    prev = at_commit("HEAD")
    prev = prev[0] if prev else None
    for i in range(1, max_look + 1):
        snap = at_commit(f"HEAD~{i}")
        if snap is None:
            # History ran out before a version change appeared. CI checks out
            # shallow (fetch-depth: 2), so this is the normal case there, not
            # evidence of a missing bump. Be lenient: a false build failure is
            # worse than a missed nudge, and the reviewer still sees the note.
            print(
                "note: git history too shallow to confirm the version bump "
                "(increase fetch-depth in the workflow to enforce this properly)"
            )
            return True
        meta_i = snap[0]
        if meta_i.get("db_version") != ver:
            return (
                is_patch_bump(meta_i.get("db_version"), ver)
                and prev is not None
                and prev.get("last_updated_date_display") == date_display
            )
        prev = meta_i
    return False


def parse(v):
    m = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", v or "")
    return tuple(int(x) for x in m.groups()) if m else None


def is_patch_bump(older, newer):
    """True when newer differs from older only by an increased patch digit."""
    a, b = parse(older), parse(newer)
    return bool(a and b and a[0] == b[0] and a[1] == b[1] and b[2] > a[2])


def check_photo_urls(companies):
    """Warn on photo_url values that no longer resolve.

    Hotlinked headshots rot: a company redesigns, a CDN path changes, a host
    starts blocking cross-origin requests. Without this the image silently
    falls back to initials and nobody notices. Warning-only and wrapped in a
    bare except — a flaky network must never fail the build. Set
    SKIP_PHOTO_CHECK=1 to skip it entirely.
    """
    import os
    if os.environ.get("SKIP_PHOTO_CHECK"):
        return
    try:
        import urllib.request
        from concurrent.futures import ThreadPoolExecutor
    except Exception:
        return

    urls = {}
    for c in companies:
        for f in c.get("founders", []):
            u = f.get("photo_url")
            if u:
                urls.setdefault(u, []).append(f"{f.get('name')} ({c.get('name')})")
        # Company icons rot the same way headshots do, and more quietly: a dead
        # icon_url just falls back to initials, so nobody notices. Two were
        # found 404ing during the October 2026 audit. logo.dev URLs are checked
        # too — they return 404 when logo.dev has no mark for the domain, which
        # is exactly the case worth knowing about. Note this cannot catch the
        # other failure mode, a logo.dev URL that resolves to a STALE mark from
        # before a rebrand; that needs an eye on the image.
        icon = c.get("icon_url")
        if icon:
            urls.setdefault(icon, []).append(f"icon ({c.get('name')})")

    def probe(u):
        req = urllib.request.Request(
            u,
            method="GET",
            headers={
                # Some hosts 403 an absent or non-browser UA. Referer is set to
                # the live site so hotlink protection is exercised the same way
                # a real page view would exercise it.
                "User-Agent": "Mozilla/5.0 (compatible; dominionlist-linkcheck/1.0)",
                "Referer": "https://dominionlist.com/",
                "Accept": "image/*,*/*",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as r:
                ctype = (r.headers.get("Content-Type") or "").lower()
                if r.status >= 400:
                    return f"HTTP {r.status}"
                if "image" not in ctype:
                    return f"not an image (Content-Type: {ctype or 'none'})"
                return None
        except Exception as e:
            return type(e).__name__ + (f": {e}" if len(str(e)) < 80 else "")

    # A whole-check deadline, not just a per-request timeout. urlopen's timeout
    # covers socket operations but not DNS, and a host that accepts a connection
    # and then never answers can hang a worker indefinitely. Two CI runs were
    # cancelled after 15 minutes because of exactly that, which mails the repo
    # owner a failure notice for what is only a warning-level check. Budget the
    # whole thing and report what did not finish in time.
    import concurrent.futures
    deadline = 180
    results = []
    try:
        with ThreadPoolExecutor(max_workers=12) as ex:
            futures = [ex.submit(probe, u) for u in urls]
            for f in futures:
                try:
                    results.append(f.result(timeout=deadline))
                except concurrent.futures.TimeoutError:
                    results.append("timed out — link check exceeded its budget")
                except Exception as e:
                    results.append(type(e).__name__)
            for f in futures:
                f.cancel()
    except Exception:
        return

    for (u, who), problem in zip(urls.items(), results):
        if problem:
            label = "icon_url" if any(w.startswith("icon (") for w in who) else "photo_url"
            warn(f"{label} unreachable — {problem} — {', '.join(who)} — {u}")


def main():
    with open(ROOT + "companies.json") as f:
        companies = json.load(f)
    with open(ROOT + "metadata.json") as f:
        meta = json.load(f)

    # ── metadata ──
    ver = meta.get("db_version", "")
    if not re.fullmatch(r"v\d+\.\d+\.\d+", ver):
        err(f"db_version {ver!r} is not vMAJOR.MINOR.PATCH")
    if meta.get("total_companies") != len(companies):
        err(
            f"total_companies is {meta.get('total_companies')} but companies.json "
            f"holds {len(companies)}"
        )

    # ── uniqueness ──
    for field in ("id", "name"):
        dupes = [v for v, n in Counter(str(c.get(field)) for c in companies).items() if n > 1]
        if dupes:
            err(f"duplicate {field}: {', '.join(sorted(dupes)[:10])}")

    # id is the ?company= slug, so its shape is a public interface. It used to
    # be integers, slugs and strings of digits all at once, which meant the site
    # derived the slug two different ways and 66 companies were only reachable
    # at an opaque ?company=453.
    for c in companies:
        cid = c.get("id")
        if not isinstance(cid, str) or not SLUG_RE.fullmatch(cid) or cid.isdigit():
            err(f"{c.get('name', '<unnamed>')}: id {cid!r} must be a lowercase "
                f"kebab-case slug, not a number or a string of digits")
    legacy = [str(c["legacy_id"]) for c in companies if c.get("legacy_id")]
    dupes = [v for v, n in Counter(legacy).items() if n > 1]
    if dupes:
        err(f"duplicate legacy_id: {', '.join(sorted(dupes)[:10])}")
    collide = set(legacy) & {c.get("id") for c in companies}
    if collide:
        err(f"legacy_id collides with a live id: {', '.join(sorted(collide))}")

    # ── per company ──
    for c in companies:
        who = c.get("name", "<unnamed>")
        for f in COMPANY_REQUIRED:
            if f not in c:
                err(f"{who}: missing field {f}")

        # this is the check that would have caught the "United States" split
        if c.get("hq_country") != "US":
            err(f"{who}: hq_country is {c.get('hq_country')!r}, expected 'US'")

        if c.get("industry") not in SECTORS:
            err(f"{who}: industry {c.get('industry')!r} is not one of the 7 sectors")

        yr = c.get("founding_year")
        if not isinstance(yr, int) or not (1900 <= yr <= 2100):
            err(f"{who}: founding_year {yr!r} is not a plausible year")

        vtype = c.get("metadata", {}).get("valuation_type") or ""
        if vtype == "pre_money":
            err(f"{who}: valuation_type is pre_money — this database records "
                f"post-money only. Add the round amount to the pre-money and record "
                f"that, noting in the entry that the figure is derived.")
        elif vtype and vtype not in VALUATION_TYPES:
            err(f"{who}: valuation_type {vtype!r} is not one of {sorted(VALUATION_TYPES)} "
                f"— it would render as a raw enum in the tooltip")

        # ── valuation metadata has to agree with itself and with the rounds ──
        # The October 2026 schema audit found three ways these drift apart, all
        # of them silent: a type describing a valuation that is not there, a
        # valuation carrying no type (so the tooltip has nothing to label it),
        # and a round that records a valuation the company-level mark never
        # picked up — which matters because the site sorts on the company-level
        # figure, so the entry sorts as if it had no valuation at all.
        mval = c.get("metadata", {}).get("valuation_usd")
        if vtype and mval is None:
            warn(f"{who}: metadata has valuation_type {vtype!r} but no valuation_usd "
                 f"— a type describing a valuation that is not recorded")
        if mval and not vtype:
            warn(f"{who}: valuation_usd is set but valuation_type is missing "
                 f"— the tooltip has no label for it")
        if mval is None:
            rvals = [r for r in c.get("funding_rounds", []) if r.get("valuation_usd")]
            if rvals:
                last = rvals[-1]
                warn(f"{who}: a {last.get('round')} round records a valuation of "
                     f"{last.get('valuation_display') or last.get('valuation_usd')} but "
                     f"metadata.valuation_usd is null, so the company sorts as unvalued")

        # ── dead fields must not come back ──
        # hq_display duplicated hq_city and index.html never read it (hq_city
        # always won the fallback); company-level source_urls duplicated
        # metadata.sources and was documented only for rounds. Both were
        # stripped in the October 2026 audit.
        for dead in ("hq_display", "source_urls"):
            if dead in c:
                err(f"{who}: {dead!r} is a removed field — use "
                    f"{'hq_city/hq_region' if dead == 'hq_display' else 'metadata.sources'}")

        raised = c.get("capital_raised_display") or ""
        raised_usd = c.get("capital_raised_usd")
        if raised and not MONEY_RE.fullmatch(raised):
            err(f"{who}: capital_raised_display {raised!r} must be a dollar figure "
                f"or empty — the Raised column is money, not prose")
        if (raised_usd is None) != (raised == ""):
            err(f"{who}: capital_raised_usd {raised_usd!r} and "
                f"capital_raised_display {raised!r} disagree — null means unknown "
                f"and must show nothing, a number must show a figure")

        desc = (c.get("description") or "").strip()
        if len(desc) < 40:
            warn(f"{who}: description is {len(desc)} characters — too thin to say "
                 f"what the company does")
        elif not desc.endswith((".", "!", "?")):
            err(f"{who}: description should end in a period")

        status = c.get("status")
        if status not in STATUSES:
            err(f"{who}: status {status!r} is not one of {sorted(STATUSES)}")

        stage = c.get("stage")
        if not stage:
            warn(f"{who}: stage is empty")
        elif stage not in STAGES:
            if stage in STATUSES:
                err(f"{who}: stage {stage!r} is an outcome, not a financing "
                    f"stage — it belongs in status, and stage should carry the "
                    f"round the company had reached")
            else:
                err(f"{who}: stage {stage!r} is not a recognised financing stage")

        # One acquisition per company, an acquirer in the acquirer field, and no
        # January-1st placeholder dates on exits. A 12-row import once wrote the
        # acquirer into lead_investors with a made-up Jan 1 date; five of those
        # rows named the wrong buyer and one invented an acquisition outright.
        acqs = [r for r in c.get("funding_rounds", [])
                if r.get("kind") == "event" and r.get("round") == "Acquired"]
        if len(acqs) > 1:
            err(f"{who}: {len(acqs)} acquisitions on record — a company is bought once")
        for r in acqs:
            if not r.get("acquirer"):
                err(f"{who}: acquisition on {r.get('date')} does not say who bought them")
            if r.get("lead_investors"):
                err(f"{who}: acquisition on {r.get('date')} lists lead_investors "
                    f"{r['lead_investors']} — an acquirer is not an investor, use acquirer")

        # ── the Market Cap series ──
        # Public companies carry one "Market Cap" round per month-end mark, so the
        # rounds are a time series, not a single current figure. Two ways that
        # series gets wrecked, both seen for real:
        #   (1) a refresh updates metadata.valuation_* and forgets the rounds, so
        #       the mark on the profile and the latest point in the series drift
        #       apart — that happened silently between July and October 2026;
        #   (2) a refresh "fixes" the drift by writing the new figure over EVERY
        #       Market Cap round instead of appending one, flattening months of
        #       history into a single repeated value. That was caught with 57
        #       rounds already overwritten and only an uncommitted diff to undo it.
        # The guard below makes both loud. It is deliberately an error, not a
        # warning: this file is the only thing standing between a careless
        # refresh and history that cannot be reconstructed from the live site.
        mcaps = [r for r in c.get("funding_rounds", [])
                 if r.get("round") == "Market Cap"]
        if mcaps:
            dates = [r.get("date") or "" for r in mcaps]
            dupes = {d for d in dates if dates.count(d) > 1}
            if dupes:
                err(f"{who}: {len(dupes)} duplicated Market Cap date(s) "
                    f"{sorted(dupes)} — each month-end mark is one round, so a "
                    f"repeat means a refresh appended twice or rewrote the wrong row")

            vals = [r.get("valuation_usd") for r in mcaps]
            if len(mcaps) >= 3 and len(set(vals)) == 1:
                err(f"{who}: all {len(mcaps)} Market Cap rounds carry the same "
                    f"valuation — a month-end series does not repeat a figure "
                    f"exactly; this is the signature of a refresh that overwrote "
                    f"the series instead of appending to it")

            latest = max(mcaps, key=lambda r: r.get("date") or "")
            mark = c.get("metadata", {}).get("valuation_usd")
            if latest.get("valuation_usd") != mark:
                err(f"{who}: the latest Market Cap round ({latest.get('date')}, "
                    f"{latest.get('valuation_usd')!r}) disagrees with "
                    f"metadata.valuation_usd ({mark!r}) — the profile mark and the "
                    f"newest point in the series must be the same number")

            as_of = c.get("metadata", {}).get("valuation_as_of")
            if as_of and latest.get("date") and not latest["date"].startswith(as_of):
                warn(f"{who}: metadata.valuation_as_of is {as_of!r} but the latest "
                     f"Market Cap round is dated {latest['date']!r}")
        elif c.get("status") == "Public" and c.get("metadata", {}).get("valuation_usd"):
            warn(f"{who}: public with a valuation but no Market Cap round, so the "
                 f"figure has no dated point in the month-end series")

        # capital_raised_usd is the headline figure; the rounds are the receipts.
        # They should reconcile, allowing for an unitemised YC cheque.
        cr = c.get("capital_raised_usd")
        summed = sum(r["amount_usd"] for r in c.get("funding_rounds", [])
                     if r.get("kind") == "funding" and isinstance(r.get("amount_usd"), int))
        summed += sum(r["to_company_usd"] for r in c.get("funding_rounds", [])
                      if isinstance(r.get("to_company_usd"), int))
        if isinstance(cr, int) and summed and cr != summed:
            gap = cr - summed
            if gap not in YC_CHEQUES:
                warn(f"{who}: capital_raised_usd is {cr:,} but the funding rounds "
                     f"and to_company_usd sum to {summed:,} (gap {gap:+,})")

        # The outcome has to agree with the LAST terminal event on record, not
        # merely with the presence of one. Getaround and Sonder both went public
        # by SPAC and then wound down years later; an any-event rule called them
        # Public forever.
        terminal = {
            "Acquired": "Acquired", "Acquisition": "Acquired",
            "IPO": "Public", "SPAC": "Public", "IPO (SPAC)": "Public",
            "Direct Listing": "Public", "Reverse Merger": "Public",
            "Wind Down": "Inactive", "Bankruptcy": "Inactive",
        }
        evs = [r for r in c.get("funding_rounds", [])
               if r.get("kind") == "event" and r.get("round") in terminal]
        if evs:
            evs.sort(key=lambda r: r.get("date") or "")
            last = evs[-1]
            want = terminal[last["round"]]
            if status != want:
                err(f"{who}: last terminal event is {last['round']!r} on "
                    f"{last.get('date')!r}, so status should be {want!r}, not {status!r}")

        icon = c.get("icon_url") or ""
        if "img.logo.dev" in icon and "fallback=404" not in icon:
            # Without this parameter logo.dev answers a miss with its own
            # monogram — a coloured letter tile in a different style from the
            # site's initials chip — so a company with no logo on file renders
            # as a stranger's design rather than falling through to our own
            # fallback. Two entries were doing exactly that when this was added.
            err(f"{who}: logo.dev icon_url must carry &fallback=404")

        region = c.get("hq_region")
        if not region:
            warn(f"{who}: hq_region is empty")
        elif region not in US_STATES:
            err(f"{who}: hq_region {region!r} is not a two-letter US state code")

        for fo in c.get("founders", []):
            fname = fo.get("name", "<unnamed>")
            for f in FOUNDER_REQUIRED:
                if f not in fo:
                    err(f"{who} / {fname}: founder missing field {f}")
            fid = fo.get("id")
            want = slugify(fname)
            if fid != want:
                err(f"{who} / {fname}: founder id {fid!r} should be {want!r} — "
                    f"it is the person key that ties their records together "
                    f"across companies")

            city = fo.get("canadian_city") or ""
            if city and not CITY_RE.fullmatch(city):
                err(f"{who} / {fname}: canadian_city {city!r} should read "
                    f"'City, PR' — it is a home town, not a province or a "
                    f"country, and not the city the university happens to be in")

            ct = fo.get("canadian_connection_type")
            if ct not in CONNECTIONS:
                err(f"{who} / {fname}: canadian_connection_type {ct!r} is not recognised")
            if not isinstance(fo.get("canadian_institutions"), list):
                err(f"{who} / {fname}: canadian_institutions must be an array")

        for r in c.get("funding_rounds", []):
            label = r.get("round", "<no round>")
            for f in ROUND_REQUIRED:
                if f not in r:
                    err(f"{who} / {label}: round missing field {f}")
            for f in ROUND_ARRAYS:
                if f in r and not isinstance(r[f], list):
                    err(f"{who} / {label}: {f} must be an array, got {type(r[f]).__name__}")
            dt = r.get("date") or ""
            if not dt:
                warn(f"{who} / {label}: round has no date")
            elif not DATE_RE.fullmatch(dt):
                err(f"{who} / {label}: date {dt!r} must be YYYY, YYYY-MM or YYYY-MM-DD")
            elif isinstance(c.get("founding_year"), int) and int(dt[:4]) < c["founding_year"]:
                warn(f"{who} / {label}: dated {dt} but the company is recorded as "
                     f"founded in {c['founding_year']}")

            kind = r.get("kind")
            if kind not in ROUND_KINDS:
                err(f"{who} / {label}: kind {kind!r} must be one of {sorted(ROUND_KINDS)}")
            else:
                if r.get("round") in DEBT_ROUNDS:
                    err(f"{who} / {label}: {r.get('round')!r} is a debt financing, and this "
                        f"database does not track debt. Remove the round and record the "
                        f"borrowing in metadata.notes instead; make sure capital_raised "
                        f"excludes it.")

                expected = "event" if r.get("round") in EVENT_ROUNDS else "funding"
                if kind != expected:
                    err(f"{who} / {label}: kind is {kind!r} but the round label "
                        f"{r.get('round')!r} is classified {expected!r}. Either the "
                        f"kind is wrong, or a new label needs adding to EVENT_ROUNDS.")

            if r.get("valuation_usd") == 0:
                err(f"{who} / {label}: valuation_usd is 0 — use null for unknown")

            # to_company_usd: what a listing or post-listing share sale paid
            # to the company. Only those rows may carry it, and it can never
            # exceed the deal it is part of.
            tc = r.get("to_company_usd", None)
            if "to_company_usd" in r:
                if r.get("round") not in TO_COMPANY_ROUNDS or kind != "event":
                    err(f"{who} / {label}: to_company_usd belongs only on "
                        f"{sorted(TO_COMPANY_ROUNDS)} rows; a private round's "
                        f"amount_usd already is the money paid to the company")
                elif not isinstance(tc, int) or isinstance(tc, bool) or tc <= 0:
                    err(f"{who} / {label}: to_company_usd {tc!r} must be a positive "
                        f"integer; leave the field out if nothing was raised or it is unknown")
                elif isinstance(r.get("amount_usd"), int) and tc > r["amount_usd"]:
                    err(f"{who} / {label}: to_company_usd {tc:,} exceeds the deal's "
                        f"amount_usd {r['amount_usd']:,}")
            elif r.get("round") in ("Post-IPO Equity", "Post-IPO ATM"):
                warn(f"{who} / {label}: a share sale with no to_company_usd is not "
                     f"counted in Raised")
            elif r.get("round") in ("IPO", "SPAC", "Reverse Merger") and isinstance(r.get("amount_usd"), int):
                warn(f"{who} / {label}: the listing has an amount but no "
                     f"to_company_usd, so none of it is counted in Raised")

    # ── the same founder should look the same everywhere ──
    # A person appearing at two companies is one person; a photo or profile URL
    # on one record and not the other is a gap, not a difference.
    people = {}
    for c in companies:
        for f in c.get("founders", []):
            people.setdefault(f.get("name"), []).append((c.get("name"), f))
    for name, recs in people.items():
        if len(recs) < 2:
            continue
        # Profile URLs and photos were already checked here. The facts were not,
        # which is how Elon Musk ended up 'education' on three companies and
        # 'education_citizenship' on five, and how Riley Tomasek was 'education'
        # at one and 'birthplace' at the other. Where a person was born and
        # where they studied does not change between their companies.
        FOUNDER_FACTS = {"canadian_connection_type", "canadian_institution",
                         "canadian_city"}
        for field in ("photo_url", "linkedin", "x_url", "wikipedia_url",
                      "canadian_connection_type", "canadian_institution",
                      "canadian_city"):
            vals = {(co, (f.get(field) or "")) for co, f in recs}
            distinct = {v for _, v in vals}
            if len(distinct) < 2:
                continue
            if "" in distinct and len(distinct) == 2:
                missing = [co for co, v in vals if not v]
                warn(f"{name}: {field} missing on {', '.join(sorted(missing))} but set elsewhere")
            elif field in FOUNDER_FACTS:
                # Two different answers to a question with one answer. A URL can
                # lag; a birthplace cannot.
                err(f"{name}: {field} contradicts itself across companies — {sorted(vals)}")
            else:
                warn(f"{name}: {field} differs across companies — {sorted(vals)}")

        lists = {(co, tuple(f.get("canadian_institutions") or [])) for co, f in recs}
        if len({v for _, v in lists}) > 1:
            if () in {v for _, v in lists} and len({v for _, v in lists}) == 2:
                warn(f"{name}: canadian_institutions empty on some entries, set on others — {sorted(lists)}")
            else:
                err(f"{name}: canadian_institutions contradicts itself across companies — {sorted(lists)}")

    check_photo_urls(companies)

    # ── versioning rule ──
    # Adding entries requires a patch bump. The exception is a second batch on
    # the same day: if the previous commit was itself a patch bump carrying that
    # day's date, further additions ride along on it. A minor or major release
    # does NOT absorb the additions that follow it.
    # Baseline: HEAD~1 in CI, where HEAD is the commit being validated; HEAD when
    # run locally with uncommitted changes, where HEAD is still the last good state.
    # Always using HEAD~1 made every local pre-commit run report a phantom addition.
    import subprocess as _sp
    try:
        _dirty = bool(_sp.run(["git", "status", "--porcelain", "data/"],
                              capture_output=True, text=True, check=True).stdout.strip())
    except Exception:
        _dirty = False
    prev = at_commit("HEAD" if _dirty else "HEAD~1")
    if prev:
        p_meta, p_count = prev
        added = len(companies) - p_count
        if added > 0 and p_meta.get("db_version") == ver:
            covered = version_introduced_as_patch(
                ver, meta.get("last_updated_date_display")
            )
            if covered:
                print(f"note: {added} more entries on a day already covered by {ver}")
            else:
                err(
                    f"{added} entries added but db_version is still {ver} — bump the "
                    f"patch (the first addition after any release starts a new patch)"
                )

    # ── report ──
    for w in warnings:
        print(f"warning: {w}")
    for e in errors:
        print(f"ERROR: {e}")
    print(
        f"\n{len(companies)} companies checked · {len(errors)} errors · "
        f"{len(warnings)} warnings · version {ver}"
    )
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
