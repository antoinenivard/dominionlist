"""Shared helpers for the research sweeps (yc, spc, thiel, neo, speedrun, roster).

Each sweep keeps a log in research/<program>.json so a re-run only looks at
people it has never seen. Outcomes used across logs: added, in-db, held,
excluded, no-canadian-link, pending (flagged, waiting for a manual check),
unchecked (education not yet looked up), left-batch.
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
    r"\bwestern university|western ontario|mcmaster(?!-carr)|alberta|calgary|ottawa|"
    r"carleton university|concordia university(?!,? ?(irvine|chicago|wisconsin|texas|portland|st|ann arbor|nebraska))|"
    r"montr[eé]al|laval|sherbrooke|dalhousie|manitoba|saskatchewan|regina|"
    r"university of victoria|simon fraser|(?<!new )york university|ryerson|"
    r"toronto metropolitan|guelph|university of windsor|lakehead|laurier|"
    r"brock university|memorial university|(?<!rutgers university.)(?<!rutgers.)(?<!new jersey.)new brunswick|acadia|"
    r"st\.? francis xavier|mount allison|trent university|bishop'?s university|"
    r"thompson rivers|ontario(?! christian)|qu[eé]bec|uqam|polytechnique montr|"
    r"[eé]cole de technologie sup|c[eé]gep|coll[eè]ge (jean|de |brébeuf|notre(?![- ]dame de (jamhour|nazareth)))|"
    r"marianopolis|dawson college|vanier college|john abbott|"
    r"vancouver|nova scotia|canada|canadian|ivey|rotman|schulich|desautels|"
    r"sauder|(?<!h\. )smith school|haskayne|telfer|uvic|\bsfu\b|sheridan|seneca|humber|"
    r"\bbcit\b|upper canada college|brebeuf|collegiate(?! school| academy| high school)|"
    r"(?<!senior )(?<!higher )secondary school|st\.? lawrence college|algonquin college|"
    r"conestoga|fanshawe|george brown|mohawk college|niagara college|"
    r"vector institute|\bmila\b", re.I)
CA_BIO = re.compile(
    r"canad|toronto|waterloo|vancouver|montr[eé]al|ottawa|calgary|edmonton|"
    r"winnipeg|halifax|ontario|qu[eé]bec|british columbia|alberta|mcgill|"
    r"\bubc\b|uoft|u of t|(?<!h\.r\. )mcmaster(?!-carr)|queen['’]s|saskatoon|regina|victoria, bc|"
    r"kitchener|mississauga|brampton|markham|hamilton, on|london, on", re.I)


# Rosters write US locations as "City, State" and the rest as "City, Country".
US = {s.lower() for s in (
    "Alabama Alaska Arizona Arkansas California Colorado Connecticut Delaware Florida Georgia "
    "Hawaii Idaho Illinois Indiana Iowa Kansas Kentucky Louisiana Maine Maryland Massachusetts "
    "Michigan Minnesota Mississippi Missouri Montana Nebraska Nevada Ohio Oklahoma Oregon "
    "Pennsylvania Tennessee Texas Utah Vermont Virginia Washington Wisconsin Wyoming").split()} | {
    "new hampshire", "new jersey", "new mexico", "new york", "north carolina", "north dakota",
    "rhode island", "south carolina", "south dakota", "west virginia", "district of columbia",
    "dc", "washington dc", "washington, dc", "united states", "usa", "us"}


def today():
    return datetime.date.today().isoformat()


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


def domain(u):
    u = (u or "").lower().split("//")[-1].split("/")[0]
    return u[4:] if u.startswith("www.") else u


def bio_flags(text):
    return [f"bio: {m}" for m in sorted({m.lower() for m in CA_BIO.findall(text or "")})]


def school_flags(schools):
    return [s for s in schools if s and CA_SCHOOL.search(s)]


def load_db():
    """Database lookups: ids, website domain -> id, name -> id, founder name -> ids."""
    cos = json.load(open(os.path.join(ROOT, "data", "companies.json")))
    by_dom = {domain(c.get("website")): c["id"] for c in cos if c.get("website")}
    by_name = {c["name"].lower(): c["id"] for c in cos}
    people = {}
    for c in cos:
        for f in c["founders"]:
            people.setdefault(f["name"].lower(), []).append(c["id"])
    return {c["id"] for c in cos}, by_dom, by_name, people


def yc_props(text):
    m = re.search(r'data-page="([^"]+)"', text)
    return json.loads(html.unescape(m.group(1)))["props"] if m else {}


def yc_founder_schools(user_id):
    prof = yc_props(get(f"{YC}/founders/{user_id}")).get("founder") or {}
    return [s.get("name") for s in (prof.get("schools") or []) if s.get("name")]


def yc_index():
    """website domain -> YC slug, from the yc-oss mirror of YC's directory."""
    allc = json.loads(get("https://yc-oss.github.io/api/companies/all.json") or "[]")
    return {domain(c.get("website")): c["slug"] for c in allc if c.get("website")}


def add_yc_schools(entry, yc_slug):
    """Give the entry's founders who are also founders of this YC company their YC schools."""
    c = yc_props(get(f"{YC}/companies/{yc_slug}")).get("company") or {}
    yc_by_name = {f["full_name"].lower(): f["user_id"] for f in c.get("founders", [])}
    entry["yc_slug"] = yc_slug
    for f in entry["founders"]:
        uid = yc_by_name.get(f["name"].lower())
        if uid:
            f["schools"] = yc_founder_schools(uid)
            f["edu"] = "yc"
            time.sleep(0.3)


def edgar_form_d(name, since):
    """Form D filings naming `name`, filed on or after `since` (YYYY-MM-DD)."""
    q = urllib.parse.quote(f'"{name}"')
    d = json.loads(get(f"https://efts.sec.gov/LATEST/search-index?q={q}&forms=D") or "{}")
    hits = [(h["_source"].get("display_names"), h["_source"].get("file_date"))
            for h in d.get("hits", {}).get("hits", [])]
    return [h for h in hits if (h[1] or "") >= since][:3]


def log_path(name):
    return os.path.join(ROOT, "research", f"{name}.json")


def load_log(path, default):
    return json.load(open(path)) if os.path.exists(path) else default


def save(log, path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write(json.dumps(log, indent=1, ensure_ascii=False) + "\n")


def outcome_counts(entries):
    counts = {}
    for e in entries:
        counts[e.get("outcome")] = counts.get(e.get("outcome"), 0) + 1
    return counts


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
