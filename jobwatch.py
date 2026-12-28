#!/usr/bin/env python3
"""jobwatch runtime (slim).

Usage:
    python jobwatch.py run [--config config.yaml] [--out out]
    python jobwatch.py discover https://firm.com/careers [...]
"""
import argparse
import hashlib
import html
import json
import re
import sqlite3
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
import yaml

UA = "jobwatch/1.0 (personal job search; polite, low volume)"
TIMEOUT = 20
PAUSE = 0.7  # seconds between requests to the same run, keeps traffic human-sized


def strip_html(s):
    s = html.unescape(s or "")
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def make_job(source, firm, jid, title, location, url, posted="", desc=""):
    return {
        "id": hashlib.sha1(f"{source}|{firm}|{jid}".encode()).hexdigest()[:16],
        "source": source,
        "firm": firm,
        "title": (title or "").strip(),
        "location": (location or "").strip(),
        "url": url or "",
        "posted": posted or "",
        "desc": strip_html(desc)[:6000],
    }


def get(session, url, **kw):
    time.sleep(PAUSE)
    r = session.get(url, timeout=TIMEOUT, **kw)
    r.raise_for_status()
    return r


# Each fetcher takes (session, entry) and returns a list of normalized jobs.
def fetch_greenhouse(s, e):
    d = get(s, f"https://boards-api.greenhouse.io/v1/boards/{e['slug']}/jobs",
            params={"content": "true"}).json()
    return [make_job("greenhouse", e["firm"], j["id"], j["title"],
                     (j.get("location") or {}).get("name"), j["absolute_url"],
                     j.get("updated_at"), j.get("content"))
            for j in d.get("jobs", [])]


def fetch_lever(s, e):
    d = get(s, f"https://api.lever.co/v0/postings/{e['slug']}", params={"mode": "json"}).json()
    out = []
    for j in d:
        ts = j.get("createdAt")
        posted = datetime.fromtimestamp(ts / 1000, timezone.utc).date().isoformat() if ts else ""
        out.append(make_job("lever", e["firm"], j["id"], j["text"],
                            (j.get("categories") or {}).get("location"), j["hostedUrl"],
                            posted, j.get("descriptionPlain")))
    return out


def fetch_ashby(s, e):
    d = get(s, f"https://api.ashbyhq.com/posting-api/job-board/{e['slug']}").json()
    return [make_job("ashby", e["firm"], j["id"], j["title"], j.get("location"),
                     j.get("jobUrl"), (j.get("publishedAt") or "")[:10],
                     j.get("descriptionPlain"))
            for j in d.get("jobs", [])]


def fetch_smartrecruiters(s, e):
    d = get(s, f"https://api.smartrecruiters.com/v1/companies/{e['slug']}/postings",
            params={"limit": 100}).json()
    out = []
    for j in d.get("content", []):
        loc = j.get("location") or {}
        where = ", ".join(x for x in (loc.get("city"), loc.get("region")) if x)
        out.append(make_job("smartrecruiters", e["firm"], j["id"], j["name"], where,
                            f"https://jobs.smartrecruiters.com/{e['slug']}/{j['id']}",
                            (j.get("releasedDate") or "")[:10]))
    return out


def _icims_location(loc):
    """US-IL-Chicago | US-NY-New York -> Chicago, IL | New York, NY (so location matching works)."""
    parts = []
    for seg in re.split(r"\s*\|\s*", (loc or "").strip()):
        m = re.match(r"^US-([A-Z]{2})-(.+)$", seg)
        parts.append(f"{m.group(2).strip()}, {m.group(1)}" if m else seg)
    return " | ".join(p for p in parts if p)


def fetch_icims(s, e):
    """iCIMS careers portals have no JSON feed, so read the public search pages.
    e needs host (careers-firm.icims.com). Pages carry no posted date."""
    out, seen = [], set()
    for page in range(20):
        time.sleep(PAUSE)
        r = s.get(f"https://{e['host']}/jobs/search", params={"ss": 1, "in_iframe": 1, "pr": page},
                  timeout=TIMEOUT)
        r.raise_for_status()
        cards = re.findall(r'<li class="iCIMS_JobCardItem">(.*?)</li>', r.text, re.S)
        if not cards:
            break
        fresh = 0
        for c in cards:
            m = re.search(r'href="(https://[^"]+/jobs/(\d+)/[^"?]*/job)[^"]*"[^>]*title="[^"]*"', c)
            if not m or m.group(2) in seen:
                continue
            seen.add(m.group(2))
            fresh += 1
            title = strip_html((re.search(r"<h3[^>]*>(.*?)</h3>", c, re.S) or [None, ""])[1])
            loc = strip_html((re.search(r'Job Locations</span>\s*<span[^>]*>(.*?)</span>', c, re.S) or [None, ""])[1])
            desc = (re.search(r'class="col-xs-12 description">(.*?)</div>', c, re.S) or [None, ""])[1]
            out.append(make_job("icims", e["firm"], m.group(2), title, _icims_location(loc), m.group(1), "", desc))
        if not fresh:
            break
    return out


def fetch_workable(s, e):
    d = get(s, f"https://apply.workable.com/api/v1/widget/accounts/{e['slug']}",
            params={"details": "true"}).json()
    out = []
    for j in d.get("jobs", []):
        where = ", ".join(x for x in (j.get("city"), j.get("state") or j.get("country")) if x)
        out.append(make_job("workable", e["firm"], j.get("shortcode") or j.get("title"), j.get("title"),
                            where, j.get("url") or j.get("application_url"),
                            (j.get("published_on") or j.get("created_at") or ""), j.get("description")))
    return out


def _workday_posted(txt):
    """'Posted Today' / 'Posted 3 Days Ago' / 'Posted 30+ Days Ago' -> ISO date, or '' if unknown."""
    t = (txt or "").lower()
    today = datetime.now(timezone.utc).date()
    if "today" in t:
        return today.isoformat()
    if "yesterday" in t:
        return (today - timedelta(days=1)).isoformat()
    m = re.search(r"(\d+)\+?\s*days?", t)
    return (today - timedelta(days=int(m.group(1)))).isoformat() if m else ""


def fetch_workday(s, e):
    """e needs host (firm.wdN.myworkdayjobs.com), tenant, site."""
    base = f"https://{e['host']}/wday/cxs/{e['tenant']}/{e['site']}/jobs"
    out, offset = [], 0
    while offset < 300:
        time.sleep(PAUSE)
        r = s.post(base, json={"appliedFacets": {}, "limit": 20, "offset": offset,
                               "searchText": e.get("search", "")}, timeout=TIMEOUT)
        r.raise_for_status()
        posts = r.json().get("jobPostings", [])
        if not posts:
            break
        for j in posts:
            path = j.get("externalPath", "")
            out.append(make_job("workday", e["firm"], path, j.get("title"), j.get("locationsText"),
                                f"https://{e['host']}/{e['site']}{path}", _workday_posted(j.get("postedOn"))))
        offset += 20
    return out


def fetch_jobvite(s, e):
    """Jobvite career pages list every opening in one HTML table. No posted date."""
    html_ = get(s, f"https://jobs.jobvite.com/{e['slug']}/jobs").text
    out = []
    for href, title, loc in re.findall(
            r'<td class="jv-job-list-name">\s*<a href="([^"]+)">(.*?)</a>.*?<td class="jv-job-list-location">(.*?)</td>',
            html_, re.S):
        loc = re.sub(r"\s+", " ", strip_html(loc))
        out.append(make_job("jobvite", e["firm"], href, strip_html(title), loc,
                            "https://jobs.jobvite.com" + href))
    return out


FETCHERS = {
    "greenhouse": fetch_greenhouse, "lever": fetch_lever, "ashby": fetch_ashby,
    "smartrecruiters": fetch_smartrecruiters, "icims": fetch_icims,
    "workable": fetch_workable, "workday": fetch_workday,
    "jobvite": fetch_jobvite,
}


def load_inbox(path):
    """Jobs extracted from alert emails (Indeed, LinkedIn). The scheduled run reads the
    mailbox through the Gmail connector and appends compact records here."""
    p = Path(path)
    if not p.exists():
        return []
    out = []
    for r in json.loads(p.read_text()):
        url = r.get("url") or (f"https://www.indeed.com/viewjob?jk={r['jk']}" if r.get("jk") else "")
        out.append(make_job("email:" + r.get("via", "alert"), r["firm"], r.get("jk") or url or r["title"],
                            r["title"], r.get("location", ""), url, r.get("seen", ""),
                            " ".join(x for x in (r.get("salary", ""), r.get("snippet", ""),
                                                 f"{r['applicants']} applicants" if r.get("applicants") else "",
                                                 "reposted" if r.get("reposted") else "") if x)))
    return out


def inbox_add(inbox_path, new_path):
    """Append new records (a JSON list) to the inbox file, skipping ones already there."""
    p = Path(inbox_path)
    cur = json.loads(p.read_text()) if p.exists() else []
    key = lambda r: (r.get("jk") or r.get("url") or r["title"], r["firm"])
    have = {key(r) for r in cur}
    add = [r for r in json.loads(Path(new_path).read_text()) if key(r) not in have]
    p.write_text(json.dumps(cur + add, indent=1))
    print(f"inbox: added {len(add)}, total {len(cur) + len(add)}")


SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY, source TEXT, firm TEXT, title TEXT, location TEXT, url TEXT,
  posted TEXT, desc TEXT, score INTEGER, reasons TEXT,
  first_seen TEXT, last_seen TEXT, closed INTEGER DEFAULT 0, status TEXT DEFAULT 'new');
CREATE INDEX IF NOT EXISTS idx_dedupe ON jobs(firm, title, location);
"""


def open_db(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


def norm_firm(x):
    x = re.sub(r"(?i)^careers at\s+|\s+careers$", "", (x or "").strip())
    x = re.sub(r"(?i)[,.]?\s+(inc|llc|l\.?p|corp|corporation|co|n\.a)\.?$", "", x)
    return re.sub(r"[^a-z0-9]", "", x.lower())


def norm_key(j):
    f = lambda x: re.sub(r"[^a-z0-9]", "", x.lower())
    return norm_firm(j["firm"]), f(j["title"]), f(j["location"].split(",")[0])


def upsert(db, jobs, now):
    """Returns the list of jobs that are genuinely new (not seen from any source).
    The same posting under two firm spellings or two sources counts once."""
    new = []
    for j in jobs:
        row = db.execute("SELECT id, status FROM jobs WHERE id=?", (j["id"],)).fetchone()
        if row:
            if row["status"] == "dup":
                continue  # a duplicate we already folded into its first copy: stay closed
            db.execute("UPDATE jobs SET last_seen=?, closed=0, score=?, reasons=? WHERE id=?",
                       (now, j["score"], j["reasons"], j["id"]))
            continue
        key = norm_key(j)
        twin = None
        twin_closed = False
        for r in db.execute("SELECT id,firm,title,location,closed FROM jobs WHERE status!='dup' AND closed IN (0,1)"):
            if norm_key(dict(r)) == key:
                twin, twin_closed = r["id"], bool(r["closed"])
                break
        if twin:
            if twin_closed and j["source"] in FEED_SOURCES:
                # It closed earlier and is back under a new id: a repost, not a first time posting.
                pen = REPOST_PENALTY
                db.execute("UPDATE jobs SET last_seen=?, closed=0, url=?, posted=?, score=MAX(0,score-?), "
                           "reasons=CASE WHEN reasons LIKE '%reposted%' THEN reasons ELSE reasons||'; reposted' END "
                           "WHERE id=? AND source!='baseline'", (now, j["url"], j["posted"], pen, twin))
            else:
                db.execute("UPDATE jobs SET last_seen=?, closed=0 WHERE id=? AND source!='baseline'", (now, twin))
            continue
        db.execute("INSERT INTO jobs (id,source,firm,title,location,url,posted,desc,score,reasons,"
                   "first_seen,last_seen) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                   (j["id"], j["source"], j["firm"], j["title"], j["location"], j["url"],
                    j["posted"], j["desc"], j["score"], j["reasons"], now, now))
        new.append(j)
    return new


def fold_duplicates(db):
    """Old rows that are the same posting: keep the earliest, close the rest as 'dup'."""
    seen, n = {}, 0
    for r in db.execute("SELECT * FROM jobs WHERE status NOT IN ('dup','baseline') ORDER BY first_seen"):
        r = dict(r)
        if not r["title"]:
            continue
        k = norm_key(r)
        if k in seen:
            db.execute("UPDATE jobs SET closed=1, status='dup' WHERE id=?", (r["id"],))
            n += 1
        else:
            seen[k] = r["id"]
    return n


REPOST_PENALTY = 12
UNDATED = {"icims", "workday", "jobvite"}
DETAIL_PAGES = {"icims", "jobvite"}  # sources whose list pages carry no requirements text
FEED_SOURCES = tuple(FETCHERS)  # only these can prove a posting is gone; email alerts cannot


def mark_closed(db, ok_firms, now):
    """A posting that vanished from a direct feed that fetched fine is probably filled."""
    gone = []
    q = ",".join("?" * len(FEED_SOURCES))
    for firm in ok_firms:
        args = (firm, now, *FEED_SOURCES)
        for r in db.execute(f"SELECT * FROM jobs WHERE firm=? AND closed=0 AND last_seen<? AND source IN ({q})", args):
            gone.append(dict(r))
        db.execute(f"UPDATE jobs SET closed=1 WHERE firm=? AND closed=0 AND last_seen<? AND source IN ({q})", args)
    return gone


def export_state(out_dir):
    """Dump the seen-jobs table to state.json (small, text, easy to store)."""
    db = open_db(Path(out_dir) / "jobs.db")
    rows = [dict(r) for r in db.execute("SELECT * FROM jobs")]
    for r in rows:
        r["desc"] = (r.get("desc") or "")[:300]
    Path(out_dir, "state.json").write_text(json.dumps(rows, separators=(",", ":")))
    print(f"state exported: {len(rows)} jobs")


def import_state(out_dir):
    p = Path(out_dir) / "state.json"
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    db = open_db(Path(out_dir) / "jobs.db")
    n = 0
    if p.exists():
        for r in json.loads(p.read_text()):
            cols = ",".join(r)
            db.execute(f"INSERT OR REPLACE INTO jobs ({cols}) VALUES ({','.join('?' * len(r))})", list(r.values()))
            n += 1
    db.commit()
    print(f"state imported: {n} jobs")


def score_job(j, cfg, firm_weight=0):
    """Transparent rule based score, 0 to 100, plus plain language reasons.
    Returns (score, reasons) or (0, reason) when a hard filter rejects the job."""
    sc = cfg["scoring"]
    title, loc = j["title"].lower(), j["location"].lower()
    text = f"{title} {j['desc'].lower()}"

    # "Associate/Senior Associate" is a range that includes the junior level, so keep it
    check = re.sub(r"/\s*(senior|sr\.?)\s*(analyst|associate)", "", title)
    for bad in sc["reject_title"]:
        if re.search(bad, check):
            return 0, f"rejected: title matches '{bad}'"
    if not any(re.search(p, title) for p in sc["required_title"]):
        return 0, "rejected: not an analyst/associate style title"

    reasons, score = [], 30
    hits = 0
    for pat, pts in sc["title_boost"].items():
        if re.search(pat, title):
            score += pts
            hits += 1
            reasons.append(f"title: {pat}")
    if sc.get("require_title_boost") and not hits:
        return 0, "rejected: title has no real estate investment keyword"
    for pat, pts in sc["text_boost"].items():
        if re.search(pat, text):
            score += pts
            reasons.append(pat)
    for pat, pts in sc["text_penalty"].items():
        if re.search(pat, text):
            score += pts
            reasons.append(f"penalty: {pat}")

    # multi-city postings ("New York | Charlotte"): match any one segment
    segs = [x.strip() for x in re.split(r"[|;/]|\bor\b", loc)]
    if loc and any(re.search(p, seg) for p in sc["locations"] for seg in segs):
        score += sc["location_points"]
        reasons.append("target city")
    elif loc and not (re.search(r"remote|hybrid|multiple|various", loc)
                      or re.fullmatch(r"\s*(the )?(united states( of america)?|usa?|u\.s\.a?\.?)\s*", loc)):
        if sc.get("hard_location"):
            return 0, "rejected: outside target cities"
        score -= sc["off_location_penalty"]
        reasons.append("outside target cities")

    # Years of experience asked for ("3+ years", "2 to 4 years"). Numbers of 10 or more are company
    # boilerplate ("over 30 years of experience"), so ignore them. The lowest figure is the entry bar.
    # years of experience: the stated cap is 3. A range is judged by its upper end
    # ("1-3" ok, "2-5" rejected); a single figure or "N+" is rejected at 3 or more.
    cap = sc.get("reject_years_at_least", 99)
    asks = []
    for m in re.finditer(r"(\d+)\s*\+?\s*(?:(?:-|\u2013|to)\s*(\d+)\s*)?(?:years|yrs)", text):
        lo = int(m.group(1))
        hi = int(m.group(2)) if m.group(2) else None
        if lo < 10:
            asks.append((lo, hi))
    if asks:
        lo, hi = min(asks, key=lambda a: (a[0], a[1] or 0))
        if hi is not None and hi > cap:
            return 0, f"rejected: asks {lo}-{hi} years of experience"
        if hi is None and lo >= cap:
            return 0, f"rejected: asks {lo}+ years of experience"

    # Crowded or recycled postings: lots of applicants, or a repost rather than a first time posting.
    m = re.search(r"([\d,]{3,6})\+?\s+applicants", text)
    if m and int(m.group(1).replace(",", "")) >= sc.get("applicants_penalty_at", 400):
        score -= sc.get("applicants_penalty", 12)
        reasons.append(f"{m.group(1)}+ applicants")
    if re.search(r"\breposted\b", text):
        score -= sc.get("repost_penalty", 12)
        reasons.append("reposted")

    score += firm_weight
    return max(0, min(100, score)), "; ".join(reasons)


def render_digest(new, closed, top_open, stamp, failures):
    def row(j):
        return (f"<tr><td class=s>{j['score']}</td><td><a href='{html.escape(j['url'])}'>"
                f"{html.escape(j['title'])}</a><br><span>{html.escape(j['firm'])} &middot; "
                f"{html.escape(j['location'])} &middot; {html.escape(j['source'])}</span>"
                f"<br><em>{html.escape(j['reasons'])}</em></td></tr>")
    sec = lambda t, rows: (f"<h2>{t} ({len(rows)})</h2><table>{''.join(map(row, rows))}</table>"
                           if rows else f"<h2>{t}</h2><p class=m>None today.</p>")
    warn = (f"<p class=w>Sources that failed: {html.escape(', '.join(failures))}</p>" if failures else "")
    return f"""<!DOCTYPE html><meta charset=utf-8><meta name="viewport" content="width=device-width,initial-scale=1"><title>Job digest</title>
<meta name="claude:search" content="A daily ranked list of new real estate analyst and associate job postings in Chicago and New York, with a score and a short reason for each. Also shows best open roles and recently closed postings. Plain list layout, like a job board digest.">
<style>body{{font:15px/1.5 system-ui;max-width:760px;margin:2rem auto;padding:0 1rem;color:#1a1a1a}}
table{{border-collapse:collapse;width:100%}}td{{padding:10px 8px;border-bottom:1px solid #e5e5e5;vertical-align:top}}
td.s{{font-weight:700;font-size:20px;width:48px;color:#0b5}}span{{color:#666;font-size:13px}}em{{color:#888;font-size:12px}}
.m{{color:#888}}.w{{background:#fff4e5;padding:8px 12px;border-radius:6px}}a{{color:#0645ad;text-decoration:none}}</style>
<h1>Job digest</h1><p class=m>{stamp}</p>{warn}
{sec('New matches', new)}{sec('Best open roles still live', top_open)}{sec('Recently closed', closed)}"""


def collect(cfg, session):
    jobs, failures, ok_firms = [], [], set()
    weights = {}
    for e in cfg.get("firms", []):
        kind = e.get("ats")
        weights[e["firm"]] = e.get("weight", 0)
        if not kind or kind not in FETCHERS:
            continue
        try:
            jobs += FETCHERS[kind](session, e)
            ok_firms.add(e["firm"])
        except Exception as ex:
            code = getattr(getattr(ex, "response", None), "status_code", "")
            failures.append(f"{e['firm']} ({kind}): {type(ex).__name__} {code}".strip())
    if cfg.get("inbox_file"):
        try:
            jobs += load_inbox(cfg["inbox_file"])
        except Exception as ex:
            failures.append(f"inbox file: {type(ex).__name__}")
    return jobs, failures, ok_firms, weights


def weight_for(firm, cfg, direct):
    if firm in direct:
        return direct[firm]
    n = re.sub(r"[^a-z0-9]", "", firm.lower())
    for name, w in (cfg.get("weights") or {}).items():
        m = re.sub(r"[^a-z0-9]", "", name.lower())
        if m and (n == m or n.startswith(m)):
            return w
    return 0


def run(cfg, out_dir, session=None):
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    session = session or requests.Session()
    session.headers["User-Agent"] = UA
    now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    jobs, failures, ok_firms, weights = collect(cfg, session)

    max_age = cfg.get("max_age_days")
    if max_age:
        today = datetime.now(timezone.utc).date()
        def fresh(j):
            try:
                return (today - datetime.fromisoformat(j["posted"][:10]).date()).days <= max_age
            except ValueError:
                return True  # posted date unknown: keep
        jobs = [j for j in jobs if fresh(j)]

    kept = []
    for j in jobs:
        w = weight_for(j["firm"], cfg, weights)
        j["score"], j["reasons"] = score_job(j, cfg, w)
        if j["score"] >= cfg["scoring"]["min_score"] and j["source"] in DETAIL_PAGES and len(j["desc"]) < 600:
            # list pages show only a title: read the full posting so the years of experience
            # requirement (and other text signals) count before we alert on it
            try:
                time.sleep(PAUSE)
                r = session.get(j["url"], timeout=TIMEOUT)
                r.raise_for_status()
                body = re.sub(r"(?is)<(script|style|head).*?</\1>", " ", r.text)
                j["desc"] = strip_html(body)[:6000]
                j["score"], j["reasons"] = score_job(j, cfg, w)
            except Exception:
                pass  # keep the title-only score
        if j["score"] >= cfg["scoring"]["min_score"]:
            kept.append(j)

    db = open_db(out / "jobs.db")
    fold_duplicates(db)
    new = upsert(db, kept, now)
    fold_duplicates(db)
    # Sources with no posted date (iCIMS): the first time a firm is read, everything on its
    # board counts as already seen, so only postings that appear afterwards trigger alerts.
    undated = {e["firm"] for e in cfg.get("firms", []) if e.get("ats") in UNDATED}
    based = {r["firm"] for r in db.execute("SELECT firm FROM jobs WHERE source='baseline'")}
    is_base = lambda j: j["firm"] in undated and j["firm"] not in based and not j["posted"]
    upsert_silent = [j for j in new if is_base(j)]
    new = [j for j in new if not is_base(j)]
    for firm in sorted((undated & ok_firms) - based):
        db.execute("INSERT OR IGNORE INTO jobs (id,source,firm,title,location,url,posted,desc,score,reasons,"
                   "first_seen,last_seen,closed,status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1,'baseline')",
                   ("baseline:" + firm, "baseline", firm, "", "", "", "", "", 0, "", now, now))
    for j in upsert_silent:
        db.execute("UPDATE jobs SET status='baseline' WHERE id=?", (j["id"],))
    new = sorted(new, key=lambda j: -j["score"])
    closed = mark_closed(db, ok_firms, now)
    db.execute("UPDATE jobs SET closed=1 WHERE source LIKE 'email:%' AND last_seen<? AND closed=0", (now,))
    cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat(timespec="microseconds")
    top_open = [dict(r) for r in db.execute(
        "SELECT * FROM jobs WHERE closed=0 AND last_seen>? ORDER BY score DESC LIMIT 15", (cutoff,))]
    db.commit()

    (out / "digest.html").write_text(render_digest(new, closed, top_open, now, failures))
    floor = cfg.get("notify_min_score", 60)
    notify = [j for j in new if j["score"] >= floor]
    (out / "latest.json").write_text(json.dumps(
        {"run": now, "fetched": len(jobs), "kept": len(kept), "new": new, "closed": closed,
         "failures": failures, "notify_min_score": floor, "notify": notify,
         "publish_needed": bool(new or closed)}, indent=2))
    print(f"fetched {len(jobs)} | kept {len(kept)} | new {len(new)} | closed {len(closed)} "
          f"| failures {len(failures)} | notify {len(notify)}")
    return new, closed, failures


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--config", default="config.yaml")
    r.add_argument("--out", default="out")
    ia = sub.add_parser("inbox-add")
    ia.add_argument("new_file")
    ia.add_argument("--inbox", default="inbox_jobs.json")
    for name in ("export-state", "import-state"):
        sp = sub.add_parser(name)
        sp.add_argument("--out", default="out")
    a = ap.parse_args()
    if a.cmd == "run":
        run(yaml.safe_load(Path(a.config).read_text()), a.out)
    elif a.cmd == "export-state":
        export_state(a.out)
    elif a.cmd == "import-state":
        import_state(a.out)
    elif a.cmd == "inbox-add":
        inbox_add(a.inbox, a.new_file)



if __name__ == "__main__":
    sys.exit(main())
