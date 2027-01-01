"""
Aamir's job hunt agent.

Every run it:
  1. Checks the job boards (Greenhouse, Lever, Ashby, SmartRecruiters) of every
     company in companies.csv for new product / UX designer roles.
  2. Optionally searches Google Jobs (needs a free SerpApi key) for roles at
     companies that are not on the list.
  3. Reads the LinkedIn and Naukri job-alert emails in your Gmail from the same period.
  4. Sends one digest email, grouped by location and tier.

Settings come from environment variables (GitHub secrets):
  GMAIL_ADDRESS        your Gmail address (sender, and where alerts are read from)
  GMAIL_APP_PASSWORD   the 16-letter Gmail app password
  TO_EMAIL             optional, where to send the digest (defaults to GMAIL_ADDRESS)
  SERPAPI_KEY          optional, turns on the Google Jobs search
  LOOKBACK_DAYS        optional, how many days back to look (default: about 1 day)
  DRY_RUN              optional, "1" = print the digest instead of emailing it
"""

import csv
import email
import email.utils
import json
import html
import imaplib
import os
import re
import smtplib
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.header import decode_header, make_header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html.parser import HTMLParser

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
UA = {"User-Agent": "Mozilla/5.0 (job-hunt-agent; personal use)"}
TIMEOUT = 15

# ---------------------------------------------------------------- screening rules

TITLE_INCLUDE = re.compile(
    r"(product|ux|ui\s*/\s*ux|ui\s*&\s*ux|ux\s*/\s*ui|ui|user experience|interaction|experience|ai)"
    r"[\s\-/&]*design(er)?\b",
    re.I,
)
FIT_WORDS = re.compile(
    r"\b(b2b|saas|enterprise|ai|agent|agents|agentic|llm|genai|fintech|platform|workflow|"
    r"workflows|developer|devtools|automation|dashboard)\b", re.I)

TITLE_EXCLUDE = re.compile(
    r"\b(lead|principal|staff|director|head|manager|vp|vice president|chief|intern|internship|"
    r"graphic|motion|industrial|interior|fashion|hardware|mechanical|instructional|"
    r"brand|marketing|content|communication|game|level|sound|textile|packaging|"
    r"engineer|developer|researcher|research)\b",
    re.I,
)
YRS_NEAR = re.compile(r"\d{1,2}\s*(?:-|–|to)\s*\d{1,2}\s*(?:yrs|years)", re.I)
MAX_MIN_YEARS = 4

YEARS = re.compile(
    r"(\d{1,2})\s*(?:\+|plus)?\s*(?:-|–|to)?\s*(\d{1,2})?\s*\+?\s*(?:years|yrs)", re.I
)

REGION_ORDER = ["Bengaluru", "Rest of India", "Dubai & Gulf", "Rest of the world"]
TIER_ORDER = ["Dream", "Strong fit", "Good fit", "Service & consulting", "Not on your list"]

BLR = re.compile(r"bengaluru|bangalore", re.I)
INDIA = re.compile(
    r"india|hyderabad|pune|chennai|mumbai|gurugram|gurgaon|noida|delhi|kolkata|ahmedabad|"
    r"jaipur|kochi|coimbatore|thane|navi mumbai|trivandrum|thiruvananthapuram",
    re.I,
)
GULF = re.compile(
    r"dubai|abu dhabi|sharjah|uae|united arab emirates|riyadh|jeddah|saudi|ksa|dammam|"
    r"doha|qatar|bahrain|manama|kuwait|oman|muscat",
    re.I,
)


def region_of(location):
    loc = location or ""
    if BLR.search(loc):
        return "Bengaluru"
    if INDIA.search(loc):
        return "Rest of India"
    if GULF.search(loc):
        return "Dubai & Gulf"
    return "Rest of the world"


def title_ok(title):
    return bool(TITLE_INCLUDE.search(title or "")) and not TITLE_EXCLUDE.search(title or "")


def min_years(text):
    """Smallest 'N years' requirement mentioned in the text, or None."""
    if not text:
        return None
    found = []
    for m in YEARS.finditer(text):
        n = int(m.group(1))
        if 0 < n <= 20:
            found.append(n)
    return min(found) if found else None


def year_range(text):
    """(min, max) of the lowest experience range mentioned, e.g. '4-6 years' -> (4, 6)."""
    best = None
    for m in YEARS.finditer(text or ""):
        lo = int(m.group(1))
        hi = int(m.group(2)) if m.group(2) else None
        if 0 < lo <= 20 and (best is None or lo < best[0]):
            best = (lo, hi)
    return best


def experience_ok(text):
    """Keep roles that fit 1 to 4 years: '2-4', '3-5', '4+' pass; '4-6', '5+', '8+' are dropped."""
    r = year_range(text)
    if r is None:
        return True
    lo, hi = r
    if lo > 4:
        return False
    if lo == 4 and hi is not None and hi > 5:
        return False
    return True


def strip_html(s):
    s = html.unescape(s or "")
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", s).strip()


# ---------------------------------------------------------------- company list


def load_companies():
    with open(os.path.join(HERE, "companies.csv"), newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


SUFFIXES = re.compile(
    r"\b(inc|ltd|limited|technologies|technology|labs|group|systems|software|global|"
    r"india|corp|corporation|co|company|hq|app|io|ai)\b",
    re.I,
)


def slug_candidates(name):
    base = re.sub(r"\(.*?\)", "", name)  # drop "(VMware)" etc.
    base = base.replace("&", "and").strip()
    words = re.findall(r"[a-z0-9]+", base.lower())
    if not words:
        return []
    cands = ["".join(words), "-".join(words)]
    trimmed = [w for w in words if not SUFFIXES.fullmatch(w)]
    if trimmed and trimmed != words:
        cands += ["".join(trimmed), "-".join(trimmed)]
    # a bracketed short name, e.g. "Fynd (Jio)" -> "fynd"; "(AWS)" is skipped as too generic
    out = []
    for c in cands:
        if len(c) >= 3 and c not in out:
            out.append(c)
    return out


# ---------------------------------------------------------------- job boards


def get_json(url):
    try:
        r = requests.get(url, headers=UA, timeout=TIMEOUT)
        if r.status_code == 200:
            return r.json()
    except Exception:
        pass
    return None


def parse_time(value):
    if value is None:
        return None
    try:
        if isinstance(value, (int, float)):  # Lever uses milliseconds
            return datetime.fromtimestamp(value / 1000, tz=timezone.utc)
        v = str(value).replace("Z", "+00:00")
        dt = datetime.fromisoformat(v)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def from_greenhouse(slug):
    data = get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true")
    if not data or "jobs" not in data:
        return None
    jobs = []
    for j in data["jobs"]:
        jobs.append({
            "title": j.get("title", ""),
            "location": (j.get("location") or {}).get("name", ""),
            "url": j.get("absolute_url", ""),
            "posted": parse_time(j.get("first_published") or j.get("updated_at")),
            "text": strip_html(j.get("content", "")),
        })
    return jobs


def from_lever(slug):
    data = get_json(f"https://api.lever.co/v0/postings/{slug}?mode=json")
    if not isinstance(data, list):
        return None
    jobs = []
    for j in data:
        cats = j.get("categories") or {}
        jobs.append({
            "title": j.get("text", ""),
            "location": cats.get("location") or ", ".join(cats.get("allLocations") or []),
            "url": j.get("hostedUrl", ""),
            "posted": parse_time(j.get("createdAt")),
            "text": j.get("descriptionPlain", "") + " " + " ".join(
                strip_html(x.get("content", "")) for x in (j.get("lists") or [])),
        })
    return jobs


def from_ashby(slug):
    data = get_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
    if not data or "jobs" not in data:
        return None
    jobs = []
    for j in data["jobs"]:
        loc = j.get("location", "")
        extra = [a.get("location", "") for a in (j.get("secondaryLocations") or []) if isinstance(a, dict)]
        jobs.append({
            "title": j.get("title", ""),
            "location": ", ".join([loc] + extra) if extra else loc,
            "url": j.get("jobUrl", ""),
            "posted": parse_time(j.get("publishedAt")),
            "text": j.get("descriptionPlain", ""),
        })
    return jobs


def from_smartrecruiters(slug, name=""):
    data = get_json(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=100")
    if not data or not data.get("content"):
        return None
    first = (re.findall(r"[a-z0-9]+", name.lower()) or [""])[0]
    owners = {((j.get("company") or {}).get("name") or "").lower() for j in data["content"]}
    if first and not any(first in o for o in owners):
        return None  # board belongs to some other company
    jobs = []
    for j in data["content"]:
        loc = j.get("location") or {}
        jobs.append({
            "title": j.get("name", ""),
            "location": ", ".join(x for x in [loc.get("city"), loc.get("country")] if x),
            "url": f"https://jobs.smartrecruiters.com/{slug}/{j.get('id')}",
            "posted": parse_time(j.get("releasedDate")),
            "text": "",  # the list call has no description
        })
    return jobs


BOARDS = [("Greenhouse", from_greenhouse), ("Lever", from_lever),
          ("Ashby", from_ashby), ("SmartRecruiters", from_smartrecruiters)]


def jobs_for_company(company):
    """Try each board and slug; return (board, slug, jobs) for the first that answers."""
    for slug in slug_candidates(company["company"]):
        for board, fn in BOARDS:
            jobs = fn(slug, company["company"]) if fn is from_smartrecruiters else fn(slug)
            if jobs:  # a board that answers with at least one job
                return board, slug, jobs
    return None, None, []


STATS = {"title match": 0, "too old": 0, "asks 5+ years": 0, "outside your locations": 0}


def search_company_boards(companies, since):
    found, coverage, seen_urls = [], [], set()
    with ThreadPoolExecutor(max_workers=24) as pool:
        results = list(pool.map(jobs_for_company, companies))
    done = set()
    for company, (board, slug, jobs) in zip(companies, results):
        if board and (board, slug) in done:
            continue
        if board:
            done.add((board, slug))
            coverage.append(f"{company['company']} -> {board}/{slug} ({len(jobs)} open roles)")
        for j in jobs:
            if not title_ok(j["title"]) or j["url"] in seen_urls:
                continue
            seen_urls.add(j["url"])
            STATS["title match"] += 1
            if not j["posted"] or j["posted"] < since:
                STATS["too old"] += 1
                continue
            if not experience_ok(j["text"]):
                STATS["asks 5+ years"] += 1
                continue
            region = region_of(j["location"])
            allowed = {"Bengaluru", "Rest of India", "Dubai & Gulf"}
            if company["region"] == "Rest of the world":
                allowed.add("Rest of the world")
            if region not in allowed:
                STATS["outside your locations"] += 1
                continue
            found.append({
                "company": company["company"], "tier": company["tier"],
                "region": region, "title": j["title"], "location": j["location"],
                "url": j["url"], "source": board, "posted": j["posted"],
                "fit": bool(FIT_WORDS.search(j["title"] + " " + j["text"])),
                "years": min_years(j["text"]),
            })
    return found, coverage


# ---------------------------------------------------------------- Google Jobs (optional)

GOOGLE_QUERIES = [
    ("product designer OR ux designer", "Bengaluru, Karnataka, India"),
    ("product designer OR ux designer", "India"),
]


def posted_ago(text):
    """'5 hours ago' / '2 days ago' / '30+ days ago' -> a date."""
    m = re.search(r"(\d+)\+?\s*(minute|hour|day|week|month)", text or "", re.I)
    if not m:
        return None
    n, unit = int(m.group(1)), m.group(2).lower()
    hours = {"minute": n / 60, "hour": n, "day": n * 24, "week": n * 168, "month": n * 720}[unit]
    return datetime.now(timezone.utc) - timedelta(hours=hours)


def search_google_jobs(companies, key):
    if not key:
        return [], "Google Jobs search is off (no SERPAPI_KEY)."
    names = {c["company"].lower(): c for c in companies}
    found = []
    for q, where in GOOGLE_QUERIES:
        try:
            r = requests.get("https://serpapi.com/search.json", params={
                "engine": "google_jobs", "q": q, "location": where,
                "hl": "en", "api_key": key,
            }, timeout=30)
            data = r.json()
            if data.get("error"):
                print(f"Google Jobs ({where}): {data['error']}")
            else:
                print(f"Google Jobs ({where}): {len(data.get('jobs_results', []))} results")
        except Exception as e:
            print("Google Jobs search failed:", e)
            continue
        for j in data.get("jobs_results", []):
            title, comp = j.get("title", ""), j.get("company_name", "")
            if not title_ok(title) or not experience_ok(j.get("description", "")):
                continue
            posted = posted_ago(((j.get("detected_extensions") or {}).get("posted_at")) or "")
            if posted is None or posted < datetime.now(timezone.utc) - timedelta(days=7):
                continue
            match = names.get(comp.lower())
            link = ""
            for opt in j.get("apply_options") or []:
                link = opt.get("link", "")
                if link:
                    break
            found.append({
                "company": comp, "tier": match["tier"] if match else "Not on your list",
                "region": region_of(j.get("location", "")), "title": title,
                "location": j.get("location", ""), "url": link or j.get("share_link", ""),
                "source": "Google Jobs", "posted": posted,
            })
    return found, f"Google Jobs search ran {len(GOOGLE_QUERIES)} searches."


# ---------------------------------------------------------------- LinkedIn / Naukri alert emails


class LinkGrabber(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links, self._href, self._text = [], None, []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._href = dict(attrs).get("href")
            self._text = []

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._href:
            text = re.sub(r"\s+", " ", " ".join(self._text)).strip()
            self.links.append((self._href, text))
            self._href = None


ALERT_SOURCES = [
    ("LinkedIn", "linkedin.com", re.compile(r"linkedin\.com/(?:comm/)?jobs/view/(\d+)")),
    ("Naukri", "naukri.com", re.compile(r"naukri\.com/job-listings-[^\s\"'?]+")),
]


def read_alert_emails(address, password, since):
    if not (address and password):
        return [], "Alert emails were not read (no Gmail login)."
    found, seen = [], set()
    try:
        box = imaplib.IMAP4_SSL("imap.gmail.com")
        box.login(address, password)
        box.select('"[Gmail]/All Mail"', readonly=True)
        day = since.strftime("%d-%b-%Y")
        for source, sender, pattern in ALERT_SOURCES:
            status, ids = box.search(None, f'(SINCE {day} FROM "{sender}")')
            for num in (ids[0].split() if status == "OK" else [])[-60:]:
                _, msg_data = box.fetch(num, "(RFC822)")
                msg = email.message_from_bytes(msg_data[0][1])
                try:
                    sent = email.utils.parsedate_to_datetime(msg.get("Date")).astimezone(timezone.utc)
                except Exception:
                    sent = datetime.now(timezone.utc)
                if sent < since:
                    continue
                body = ""
                for part in msg.walk():
                    if part.get_content_type() == "text/html":
                        body = part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", "ignore")
                        break
                grab = LinkGrabber()
                grab.feed(body)
                for href, text in grab.links:
                    m = pattern.search(href or "")
                    if not m or not title_ok(text):
                        continue
                    # Naukri alerts print experience (e.g. "4-6 Yrs") next to each job
                    pos = body.find(href)
                    nearby = strip_html(body[pos:pos + 1500]) if pos >= 0 else ""
                    if not experience_ok(" ".join(YRS_NEAR.findall(nearby)[:1])):
                        continue
                    if source == "LinkedIn":
                        url = f"https://www.linkedin.com/jobs/view/{m.group(1)}"
                    else:
                        url = "https://www." + m.group(0)
                    if url in seen:
                        continue
                    seen.add(url)
                    found.append({"company": "", "tier": "Not on your list", "region": "",
                                  "title": text, "location": "", "url": url, "source": source,
                                  "posted": sent})
        box.logout()
    except Exception as e:
        return found, f"Could not read alert emails: {e}"
    return found, f"Read LinkedIn and Naukri alert emails since {since:%d %b}."


# ---------------------------------------------------------------- ranking

TIER_POINTS = {"Dream": 25, "Strong fit": 20, "Good fit": 15, "Service & consulting": 10}
REGION_POINTS = {"Bengaluru": 15, "Rest of India": 8, "Dubai & Gulf": 6, "Rest of the world": 3}


def score(j, now):
    """Freshness first, then company tier, location and fit to Aamir's profile."""
    pts = 0
    if j.get("posted"):
        h = (now - j["posted"]).total_seconds() / 3600
        pts += 40 if h < 24 else 30 if h < 48 else 20 if h < 96 else 10
    pts += TIER_POINTS.get(j["tier"], 5)
    pts += REGION_POINTS.get(j["region"], 6)  # alerts have no location: middle score
    if j.get("fit") or FIT_WORDS.search(j["title"]):
        pts += 10
    if j.get("years") is not None and 1 <= j["years"] <= 4:
        pts += 5
    if j["source"] == "LinkedIn":
        pts -= 15  # experience can't be checked from the alert email, so rank these lower
    return pts


def top_picks(jobs, now, n=10):
    return sorted(jobs, key=lambda j: score(j, now), reverse=True)[:n]


def match_alert_companies(alerts, companies):
    """LinkedIn titles often read 'Product Designer II, Razorpay': pull out the company."""
    by_name = {c["company"].lower(): c for c in companies}
    for j in alerts:
        if ", " not in j["title"]:
            continue
        title, comp = j["title"].rsplit(", ", 1)
        if not comp or len(comp) > 60:
            continue
        j["title"], j["company"] = title, comp
        hit = by_name.get(comp.lower()) or next(
            (c for k, c in by_name.items() if comp.lower().startswith(k + " ")), None)
        if hit:
            j["tier"], j["company"] = hit["tier"], hit["company"]
    return alerts


# ---------------------------------------------------------------- repeats and the seen memory

PAGE_URL = "https://imdaamir.github.io/job-hunt-agent/"
SOURCE_RANK = {"Job board": 0, "Google Jobs": 1, "Naukri": 2, "LinkedIn": 3}


def job_key(j):
    """Same company + same title = same job, whichever site it came from."""
    norm = lambda t: re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()
    title = re.sub(r"\s*\(.*?\)|\s+-\s+.*$", "", j["title"])  # drop '(Remote)', '- Bengaluru' etc.
    if j.get("company"):
        return norm(j["company"]) + "|" + norm(title)
    return "url|" + (j.get("url") or norm(title))


def merge_repeats(jobs):
    """Keep one card per job. Prefer the company's own board, then Google, then the alerts."""
    best = {}
    for j in jobs:
        k = j["key"] = job_key(j)
        rank = SOURCE_RANK.get(j["source"], 0 if j["source"] not in SOURCE_RANK else 9)
        old = best.get(k)
        if old is None:
            j["also"] = []
            best[k] = j
        else:
            if rank < SOURCE_RANK.get(old["source"], 0):
                j["also"] = old["also"] + [old["source"]]
                best[k] = j
            elif j["source"] != old["source"] and j["source"] not in old["also"]:
                old["also"].append(j["source"])
            if j.get("posted") and (not best[k].get("posted") or j["posted"] < best[k]["posted"]):
                best[k]["posted"] = j["posted"]  # keep the earliest posting date
    return list(best.values())


def load_seen():
    """Jobs already shown on earlier days, read back from the live page."""
    try:
        r = requests.get(PAGE_URL + "seen.json", timeout=20)
        if r.ok:
            return {k: parse_time(v) for k, v in r.json().items() if parse_time(v)}
    except Exception as e:
        print("Could not read the seen list:", e)
    return {}


def save_seen(seen, jobs, now):
    out = dict(seen)
    for j in jobs:
        out.setdefault(j["key"], now)
    cutoff = now - timedelta(days=45)
    out = {k: v for k, v in out.items() if v >= cutoff}
    os.makedirs(os.path.join(HERE, "site"), exist_ok=True)
    with open(os.path.join(HERE, "site", "seen.json"), "w", encoding="utf-8") as f:
        json.dump({k: v.isoformat() for k, v in out.items()}, f)
    return out


# ---------------------------------------------------------------- digest email


def render(board_jobs, google_jobs, alert_jobs, notes, since, now=None):
    def row(j, show_company=True):
        comp = f"<b>{html.escape(j['company'])}</b> · " if show_company and j["company"] else ""
        loc = f" <span style='color:#6b7280'>· {html.escape(j['location'])}</span>" if j["location"] else ""
        return (f"<li style='margin:6px 0'>{comp}<a href='{html.escape(j['url'])}' "
                f"style='color:#1d4ed8;text-decoration:none'>{html.escape(j['title'])}</a>{loc}</li>")

    total = len(board_jobs) + len(google_jobs) + len(alert_jobs)
    out = ["<div style='font-family:Inter,Arial,sans-serif;color:#111827;max-width:680px'>",
           f"<h2 style='margin:0 0 4px'>Your job digest · {datetime.now(timezone.utc) + timedelta(hours=5, minutes=30):%a %d %b}</h2>",
           f"<p style='color:#6b7280;margin:0 0 16px'>{total} new roles posted since {since + timedelta(hours=5, minutes=30):%d %b, %H:%M} IST</p>"]

    now = now or datetime.now(timezone.utc)
    picks = top_picks(board_jobs + google_jobs + alert_jobs, now)
    if picks:
        out.append("<h3 style='border-bottom:2px solid #111827;padding-bottom:4px'>Top 10 for you</h3><ol style='padding-left:20px'>")
        for j in picks:
            tag = f" <span style='color:#6b7280;font-size:12px'>({j['tier']})</span>" if j["tier"] != "Not on your list" else ""
            out.append(row(j).replace("<li style='margin:6px 0'>", "<li style='margin:6px 0'>", 1).replace("</li>", tag + "</li>"))
        out.append("</ol>")
    shown = {j["url"] for j in picks}
    board_jobs = [j for j in board_jobs if j["url"] not in shown]
    google_jobs = [j for j in google_jobs if j["url"] not in shown]
    alert_jobs = [j for j in alert_jobs if j["url"] not in shown]

    target = board_jobs + [j for j in google_jobs if j["tier"] != "Not on your list"]
    out.append("<h3 style='border-bottom:2px solid #6d28d9;padding-bottom:4px'>More at companies on your list</h3>")
    if not target:
        out.append("<p style='color:#6b7280'>No new matching roles today.</p>")
    for region in REGION_ORDER:
        in_region = [j for j in target if j["region"] == region]
        if not in_region:
            continue
        out.append(f"<h4 style='margin:14px 0 4px'>{region}</h4>")
        for tier in TIER_ORDER:
            items = sorted((j for j in in_region if j["tier"] == tier), key=lambda j: j["company"])
            if items:
                out.append(f"<div style='color:#6b7280;font-size:12px;margin-top:8px'>{tier.upper()}</div><ul style='margin:4px 0;padding-left:18px'>")
                out += [row(j) for j in items]
                out.append("</ul>")

    others = [j for j in google_jobs if j["tier"] == "Not on your list"]
    if others:
        out.append("<h3 style='border-bottom:2px solid #2563eb;padding-bottom:4px'>Other companies (Google Jobs)</h3><ul style='padding-left:18px'>")
        out += [row(j) for j in others]
        out.append("</ul>")

    if alert_jobs:
        out.append("<h3 style='border-bottom:2px solid #0d9488;padding-bottom:4px'>More from your LinkedIn & Naukri alerts</h3>")
        for source in ("LinkedIn", "Naukri"):
            items = [j for j in alert_jobs if j["source"] == source]
            if items:
                out.append(f"<div style='color:#6b7280;font-size:12px;margin-top:8px'>{source.upper()}</div><ul style='margin:4px 0;padding-left:18px'>")
                out += [row(j, show_company=False) for j in items]
                out.append("</ul>")

    out.append("<p style='color:#9ca3af;font-size:12px;margin-top:24px'>" + "<br>".join(html.escape(n) for n in notes) + "</p></div>")
    return total, "\n".join(out)


def send(address, password, to, subject, body_html):
    msg = MIMEMultipart("alternative")
    msg["Subject"], msg["From"], msg["To"] = subject, address, to
    msg.attach(MIMEText(body_html, "html", "utf-8"))
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(address, password)
        s.sendmail(address, [to], msg.as_string())


# ---------------------------------------------------------------- web page


def write_page(jobs, now):
    """Write site/index.html: the past week of roles, newest first, with filters."""
    os.makedirs(os.path.join(HERE, "site"), exist_ok=True)
    ist = now + timedelta(hours=5, minutes=30)

    def ago(dt):
        if not dt:
            return ""
        h = (now - dt).total_seconds() / 3600
        return "today" if h < 24 else ("yesterday" if h < 48 else f"{int(h // 24)} days ago")

    def card(j):
        new = (now - j["first_seen"]).total_seconds() < 20 * 3600
        region = j["region"] or "Alerts"
        comp = f"<span class='co'>{html.escape(j['company'])}</span>" if j["company"] else ""
        unchecked = "years not checked" if j["source"] == "LinkedIn" else ""
        src = j["source"] + (" (also on " + ", ".join(j["also"]) + ")" if j.get("also") else "")
        meta = " · ".join(x for x in [html.escape(j["location"]), ago(j.get("posted")), html.escape(src), unchecked] if x)
        return (f"<a class='job' data-key='{html.escape(j['key'], quote=True)}' data-region='{html.escape(region)}' href='{html.escape(j['url'])}' target='_blank' rel='noopener'>"
                f"<div class='top'>{comp}{'<span class=new>New</span>' if new else ''}</div>"
                f"<div class='title'>{html.escape(j['title'])}</div><div class='meta'>{meta}</div>"
                f"<div class='acts'><button class='act' type='button' data-s='applied'>Applied</button>"
                f"<button class='act' type='button' data-s='skipped'>Skip</button></div></a>")

    key = lambda j: j.get("posted") or datetime(1970, 1, 1, tzinfo=timezone.utc)

    picks = top_picks(jobs, now, n=20)  # extra picks stand in for ones you've applied to
    shown = {j["key"] for j in picks}
    sections = []
    if picks:
        ranked = "".join(card(j).replace("<div class='top'>", f"<div class='top'><span class='rank'>{i}</span>", 1)
                         for i, j in enumerate(picks, 1))
        sections.append(f"<section class='picks'><h2>Top 10 for you</h2><p class='why'>Ranked by how fresh the post is, then dream companies, Bengaluru, and B2B or AI work that fits your experience.</p><div class='grid'>{ranked}</div></section>")
    jobs = [j for j in jobs if j["key"] not in shown]
    target = [j for j in jobs if j["tier"] != "Not on your list"]
    others = [j for j in jobs if j["tier"] == "Not on your list" and j["source"] == "Google Jobs"]
    alerts = [j for j in jobs if j["source"] in ("LinkedIn", "Naukri") and j["tier"] == "Not on your list"]
    for tier in TIER_ORDER[:-1]:
        items = sorted((j for j in target if j["tier"] == tier), key=key, reverse=True)
        if items:
            sections.append(f"<section><h2>{tier}<span class='count'>{len(items)}</span></h2>"
                            f"<div class='grid'>{''.join(card(j) for j in items)}</div></section>")
    if not target:
        sections.append("<section><h2>More at companies on your list</h2><p class='empty'>No other roles at your target companies this week.</p></section>")
    if others:
        sections.append(f"<section><h2>Other companies<span class='count'>{len(others)}</span></h2>"
                        f"<div class='grid'>{''.join(card(j) for j in sorted(others, key=key, reverse=True))}</div></section>")
    if alerts:
        sections.append(f"<section data-alerts><h2>More from LinkedIn &amp; Naukri<span class='count'>{len(alerts)}</span></h2>"
                        f"<div class='grid'>{''.join(card(j) for j in sorted(alerts, key=key, reverse=True))}</div></section>")

    filters = ["All"] + REGION_ORDER + ["Alerts"]
    chips = "".join(f"<button data-f='{f}'{' class=on' if f == 'All' else ''}>{'LinkedIn & Naukri' if f == 'Alerts' else f}</button>" for f in filters)

    page = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<title>Aamir's job board</title>
<link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>
:root{{--ink:#111827;--muted:#6b7280;--line:#e5e7eb;--bg:#fafafa;--accent:#6d28d9}}
*{{box-sizing:border-box}}body{{margin:0;font-family:Inter,system-ui,sans-serif;color:var(--ink);background:var(--bg)}}
main{{max-width:1040px;margin:0 auto;padding:48px 24px 80px}}
h1{{font-size:32px;font-weight:700;letter-spacing:-.02em;margin:0}}
.sub{{color:var(--muted);margin:8px 0 28px}}
.chips{{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:32px}}
.chips button{{font:500 13px Inter,sans-serif;border:1px solid var(--line);background:#fff;color:var(--ink);padding:8px 14px;border-radius:999px;cursor:pointer}}
.chips button.on{{background:var(--ink);color:#fff;border-color:var(--ink)}}
section{{margin-bottom:40px}}
h2{{font-size:13px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);font-weight:600;margin:0 0 12px;display:flex;gap:8px;align-items:center}}
.count{{background:#f3f4f6;color:var(--ink);border-radius:999px;padding:2px 8px;font-size:12px;letter-spacing:0}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:12px}}
.job{{display:block;background:#fff;border:1px solid var(--line);border-radius:12px;padding:16px;text-decoration:none;color:inherit;transition:border-color .15s,box-shadow .15s}}
.job:hover{{border-color:#c4b5fd;box-shadow:0 4px 16px rgba(17,24,39,.06)}}
.top{{display:flex;justify-content:space-between;align-items:center;min-height:20px}}
.co{{font-weight:600;font-size:14px}}.new{{font-size:11px;font-weight:600;color:#166534;background:#dcfce7;padding:2px 8px;border-radius:999px}}
.title{{font-size:15px;font-weight:500;margin:6px 0;color:#1d4ed8}}.meta{{font-size:12px;color:var(--muted)}}
.empty{{color:var(--muted)}}
.picks .job{{border-color:#ddd6fe}}.rank{{font:600 12px Inter,sans-serif;color:#fff;background:var(--accent);border-radius:999px;min-width:22px;height:22px;display:inline-flex;align-items:center;justify-content:center;margin-right:8px}}
.top{{justify-content:flex-start!important;gap:8px}}.top .new{{margin-left:auto}}
.acts{{display:flex;gap:6px;margin-top:12px}}
.act{{font:500 12px Inter,sans-serif;border:1px solid var(--line);background:#fff;color:var(--muted);padding:4px 10px;border-radius:999px;cursor:pointer}}
.act:hover{{border-color:var(--ink);color:var(--ink)}}
.job.applied,.job.skipped{{opacity:.6}}.job.applied .title,.job.skipped .title{{text-decoration:line-through}}.job.applied .rank,.job.skipped .rank{{display:none}}
.job.applied .act[data-s=applied]{{background:#dcfce7;border-color:#86efac;color:#166534}}.job.skipped .act[data-s=skipped]{{background:#f3f4f6;border-color:#d1d5db;color:var(--ink)}}
.head{{display:flex;justify-content:space-between;align-items:center;gap:16px}}.fwrap{{position:relative}}
#fbtn{{display:flex;align-items:center;gap:6px;font:500 13px Inter,sans-serif;border:1px solid var(--line);background:#fff;color:var(--ink);padding:8px 12px;border-radius:10px;cursor:pointer}}
#fmenu{{position:absolute;right:0;top:calc(100% + 6px);background:#fff;border:1px solid var(--line);border-radius:10px;box-shadow:0 8px 24px rgba(17,24,39,.08);padding:4px;min-width:160px;z-index:5}}
#fmenu button{{display:block;width:100%;text-align:left;font:500 13px Inter,sans-serif;border:0;background:none;padding:8px 10px;border-radius:6px;cursor:pointer;color:var(--ink)}}
#fmenu button:hover{{background:#f3f4f6}}#fmenu button.on{{background:#f3f4f6;font-weight:600}}.why{{color:var(--muted);font-size:13px;margin:-4px 0 14px}}footer{{color:#9ca3af;font-size:12px;margin-top:48px}}
</style></head><body><main>
<header class="head"><h1>Aamir's job board</h1>
<div class="fwrap"><button id="fbtn" type="button" aria-label="Filter by status" title="Filter by status"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 5h18l-7 8v6l-4 2v-8z"/></svg><span id="flabel">All</span></button>
<div id="fmenu" hidden><button data-v="all" class="on">All</button><button data-v="open">Not applied</button><button data-v="applied">Applied</button><button data-v="skipped">Skipped</button></div></div></header>
<p class="sub">Product and UX designer roles from the past week · updated {ist:%a %d %b, %H:%M} IST</p>
<div class="chips">{chips}</div>
{''.join(sections)}
<section id="applied" class="bin" hidden><h2>Applied<span class='count'>0</span></h2><div class='grid'></div></section>
<section id="skipped" class="bin" hidden><h2>Skipped<span class='count'>0</span></h2><div class='grid'></div></section>
<footer>Applied and Skipped are saved in this browser only. Updated every morning at 9 AM India time.</footer>
</main><script>
let st={{}};try{{st=JSON.parse(localStorage.getItem('status')||'{{}}');const old=JSON.parse(localStorage.getItem('applied')||'{{}}');for(const k in old)if(!st[k])st[k]='applied'}}catch(e){{}}
const save=()=>{{try{{localStorage.setItem('status',JSON.stringify(st))}}catch(e){{}}}};
const homes=new Map();document.querySelectorAll('.job').forEach(j=>homes.set(j,j.parentNode));
let view='all';
function layout(){{
  document.querySelectorAll('.job').forEach(j=>{{
    const s=st[j.dataset.key]||'';j.classList.toggle('applied',s==='applied');j.classList.toggle('skipped',s==='skipped');
    j.querySelector('[data-s=applied]').textContent=s==='applied'?'\u2713 Applied':'Applied';
    j.querySelector('[data-s=skipped]').textContent=s==='skipped'?'Skipped':'Skip';
    const box=s?document.querySelector('#'+s+' .grid'):homes.get(j);if(j.parentNode!==box)box.appendChild(j);
  }});
  const picks=document.querySelector('.picks .grid');
  if(picks){{[...picks.children].sort((a,b)=>+a.dataset.r-+b.dataset.r).forEach((j,i)=>{{picks.appendChild(j);j.style.display=i<10?'':'none';const r=j.querySelector('.rank');if(r)r.textContent=i+1}})}}
  document.querySelectorAll('section').forEach(sec=>{{const c=sec.querySelector('h2 .count');if(c)c.textContent=sec.querySelectorAll('.job').length;
    const n=sec.querySelectorAll('.job').length,bin=sec.classList.contains('bin');
    sec.hidden=view==='all'?(bin&&!n):view==='open'?bin:(sec.id!==view||!n);
  }});
}}
document.querySelectorAll('.picks .job').forEach((j,i)=>j.dataset.r=i);
document.querySelectorAll('.act').forEach(b=>b.onclick=e=>{{e.preventDefault();e.stopPropagation();
  const k=b.closest('.job').dataset.key,v=b.dataset.s;if(st[k]===v)delete st[k];else st[k]=v;save();layout()}});
const fm=document.getElementById('fmenu');
document.getElementById('fbtn').onclick=e=>{{e.stopPropagation();fm.hidden=!fm.hidden}};
document.addEventListener('click',()=>fm.hidden=true);
fm.querySelectorAll('button').forEach(b=>b.onclick=()=>{{view=b.dataset.v;fm.querySelectorAll('button').forEach(x=>x.classList.toggle('on',x===b));
  document.getElementById('flabel').textContent=b.textContent;fm.hidden=true;layout()}});
layout();
document.querySelectorAll('.chips button').forEach(b=>b.onclick=()=>{{
  document.querySelectorAll('.chips button').forEach(x=>x.classList.toggle('on',x===b));
  const f=b.dataset.f;
  document.querySelectorAll('.job').forEach(j=>j.style.display=(f==='All'||j.dataset.region===f)?'':'none');
  document.querySelectorAll('section').forEach(s=>{{const any=[...s.querySelectorAll('.job')].some(j=>j.style.display!=='none');s.style.display=(any||!s.querySelector('.job'))&&(f==='All'||any)?'':'none'}});
}});
</script></body></html>"""
    with open(os.path.join(HERE, "site", "index.html"), "w", encoding="utf-8") as f:
        f.write(page)


# ---------------------------------------------------------------- main


def main():
    address = os.environ.get("GMAIL_ADDRESS", "").strip()
    password = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
    to = os.environ.get("TO_EMAIL", "").strip() or address
    dry = os.environ.get("DRY_RUN", "") == "1"
    days = os.environ.get("LOOKBACK_DAYS", "").strip()
    hours = float(days) * 24 if days else float(os.environ.get("LOOKBACK_HOURS") or 26)
    now = datetime.now(timezone.utc)
    since = now - timedelta(hours=hours)          # window for the email
    page_since = min(since, now - timedelta(days=7))  # the web page shows the past week

    companies = load_companies()
    t0 = time.time()
    board_all, coverage = search_company_boards(companies, page_since)
    google_jobs, gnote = search_google_jobs(companies, os.environ.get("SERPAPI_KEY", "").strip())
    alert_all, anote = read_alert_emails(address, password, page_since)
    match_alert_companies(alert_all, companies)
    for j in board_all:
        j.setdefault("source", "Job board")

    everything = merge_repeats(board_all + google_jobs + alert_all)
    seen_before = load_seen()
    first_seen = save_seen(seen_before, everything, now)
    for j in everything:
        j["first_seen"] = first_seen[j["key"]]
    print(f"{len(everything)} roles after merging repeats; {sum(j['key'] in seen_before for j in everything)} were seen on earlier days.")
    write_page(everything, now)

    # the email only carries roles it hasn't shown before
    fresh = [j for j in everything if j["key"] not in seen_before and j.get("posted") and j["posted"] >= since]
    board_jobs = [j for j in fresh if j["source"] not in ("Google Jobs", "LinkedIn", "Naukri")]
    google_jobs = [j for j in fresh if j["source"] == "Google Jobs"]
    alert_jobs = [j for j in fresh if j["source"] in ("LinkedIn", "Naukri")]

    notes = [f"Checked the job boards of {len(coverage)} of {len(companies)} companies on your list "
             f"(the rest use their own career sites).", gnote, anote]
    total, body = render(board_jobs, google_jobs, alert_jobs, notes, since, now)

    print(f"Finished in {time.time() - t0:.0f}s. {total} roles found.")
    print("Designer roles seen on job boards:", STATS)
    print("Companies found on job boards:")
    print("\n".join("  " + c for c in sorted(coverage)))

    with open(os.path.join(HERE, "digest.html"), "w", encoding="utf-8") as f:
        f.write(body)

    if dry:
        print("DRY_RUN is on, so no email was sent.")
        return
    if not (address and password):
        sys.exit("GMAIL_ADDRESS and GMAIL_APP_PASSWORD secrets are missing.")
    ist = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
    send(address, password, to, f"Job digest · {total} new roles · {ist:%d %b}", body)
    print(f"Digest emailed to {to}.")


if __name__ == "__main__":
    main()
