"""
sources.py — config-driven job fetchers.

Sources are declared in sources.yaml. Every adapter returns jobs shaped:
    {"id", "title", "company", "url", "text", "source"}

A failing source never crashes the run; fetch_all() returns
(jobs, stats) where stats is one {"name", "count", "error"} per source.
"""

import html
import os
import re
import time
from datetime import datetime, timezone

import feedparser
import requests

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "application/json",
}
TIMEOUT = 20


def clean_html(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def get_path(obj, path):
    """Dotted-path lookup: get_path(item, 'company.name'). Missing -> None."""
    for part in str(path).split("."):
        if isinstance(obj, dict):
            obj = obj.get(part)
        elif isinstance(obj, list) and part.isdigit() and int(part) < len(obj):
            obj = obj[int(part)]
        else:
            return None
    return obj


def to_text(value):
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return " ".join(to_text(v) for v in value)
    return str(value)


def expand_env(value):
    """Replace ${NAME} with the environment variable; error if it is unset."""
    if isinstance(value, dict):
        return {k: expand_env(v) for k, v in value.items()}
    if isinstance(value, str):
        def sub(m):
            name = m.group(1)
            if name not in os.environ:
                raise ValueError(f"environment variable {name} is not set")
            return os.environ[name]
        return re.sub(r"\$\{(\w+)\}", sub, value)
    return value


def id_prefix(name):
    return re.sub(r"[^a-z0-9]+", "", name.lower()) or "src"


def describe_error(e):
    """Short error label that never includes URLs (they may hold API keys)."""
    if isinstance(e, requests.HTTPError) and e.response is not None:
        return f"HTTP {e.response.status_code}"
    if isinstance(e, requests.Timeout):
        return "timeout"
    if isinstance(e, requests.ConnectionError):
        return "connection failed"
    if isinstance(e, ValueError):
        return str(e)[:80]
    return type(e).__name__


# Location words that mean "open to candidates anywhere". Regions like "Europe", "US" or "LATAM"
# are not in this list: they usually mean candidates must live there. Add your own country or
# region with `home_region_terms` in config.yaml (see configure() below).
GEO_ALLOW = ["anywhere", "worldwide", "global", "emea", "middle east", "mena", "asia",
             "any location", "remote"]

# Set from config.yaml by configure(): extra allowed location words and your UTC offsets.
_HOME = {"terms": [], "hours": ()}


def configure(config):
    """Read `home_region_terms` and `home_utc_offsets` from the config (both optional)."""
    terms = config.get("home_region_terms") or []
    _HOME["terms"] = [str(t).lower() for t in terms if str(t).strip()]
    _HOME["hours"] = tuple(h for h in (config.get("home_utc_offsets") or [])
                           if isinstance(h, (int, float)) and not isinstance(h, bool))


def geo_ok(value, allow=None):
    """True if a location value is empty (no restriction) or names an allowed region."""
    text = to_text(value).strip().lower()
    if not text:
        return True
    return any(w in text for w in list(allow or GEO_ALLOW) + _HOME["terms"])


def tz_ok(value, hours=None):
    """True if a list of allowed UTC offsets is empty or contains one of your offsets.

    Without `home_utc_offsets` in the config (and no `hours` argument) the check is off.
    """
    hours = tuple(hours) if hours is not None else _HOME["hours"]
    if not hours or not isinstance(value, list) or not value:
        return True
    return any(h in value for h in hours)


def to_timestamp(value):
    """Unix seconds from a number (seconds or milliseconds) or an ISO date; None if unreadable."""
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        n = float(value)
        return n / 1000 if n > 1e11 else n
    except (TypeError, ValueError):
        pass
    try:
        d = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()


def is_stale(item, src, now=None):
    """True if the posting has expired (`expires_field`) or is older than `max_age_days`.

    A missing or unreadable date never drops a job.
    """
    now = time.time() if now is None else now
    if src.get("expires_field"):
        end = to_timestamp(get_path(item, src["expires_field"]))
        if end is not None and end < now:
            return True
    if src.get("posted_field") and src.get("max_age_days"):
        posted = to_timestamp(get_path(item, src["posted_field"]))
        if posted is not None and now - posted > float(src["max_age_days"]) * 86400:
            return True
    return False


def where_label(value):
    """Location text for the alert. A long country list becomes 'Palestine + 148 more'."""
    if isinstance(value, list):
        names = [to_text(v.get("name") if isinstance(v, dict) else v) for v in value]
        names = [n for n in names if n]
        home = [n for n in names if any(t in n.lower() for t in _HOME["terms"])]
        if home and len(names) > 3:
            return clean_html(f"{home[0]} + {len(names) - 1} more countries")
        return clean_html(", ".join(names))[:120]
    return clean_html(to_text(value))[:120]


def parse_json_items(data, src):
    name = src["name"]
    items = get_path(data, src["items_path"]) if src.get("items_path") else data
    if not isinstance(items, list):
        raise ValueError("items_path did not point to a list")
    prefix = id_prefix(name)
    jobs = []
    for item in items:
        if not isinstance(item, dict):
            continue
        req = src.get("require_field")
        if req and get_path(item, req) is None:
            continue
        geo = src.get("geo_field")
        if geo and not geo_ok(get_path(item, geo), src.get("geo_allow")):
            continue
        if src.get("tz_field") and not tz_ok(get_path(item, src["tz_field"])):
            continue
        if is_stale(item, src):
            continue
        raw_id = get_path(item, src.get("id", "id"))
        link = to_text(get_path(item, src.get("link", "url")))
        job_id = raw_id if raw_id is not None else link
        if job_id in (None, ""):
            continue
        title = clean_html(to_text(get_path(item, src.get("title", "title"))))
        company = clean_html(to_text(get_path(item, src.get("company", "company"))))
        fields = src.get("text") or [src.get("title", "title"), src.get("company", "company")]
        text = clean_html(" ".join(to_text(get_path(item, f)) for f in fields))
        jobs.append({
            "id": f"{prefix}-{job_id}",
            "title": title,
            "company": company,
            "url": link,
            "text": text or title,
            "source": name,
            # Shown in the alert only (never used to filter): the source's own location field.
            "where": (where_label(get_path(item, geo)) or src.get("geo_empty_label", ""))
            if geo else "",
        })
    return jobs


def parse_rss_entries(entries, src):
    prefix = id_prefix(src["name"])
    jobs = []
    for e in entries:
        title = clean_html(e.get("title", ""))
        region = clean_html(e.get("region", ""))
        if src.get("geo_from_region") and not geo_ok(region, src.get("geo_allow")):
            continue
        link = e.get("link", "")
        job_id = e.get("id") or link
        if not job_id:
            continue
        jobs.append({
            "id": f"{prefix}-{job_id}",
            "title": title,
            "company": "",
            "url": link,
            "text": clean_html(f"{title} {region} {e.get('summary', '')}"),
            "source": src["name"],
            "where": region[:120],
        })
    return jobs


def _fetch_json_pages(src, headers, extra=None):
    """All pages of one request. Paging is by offset, or by page number with `page_start`."""
    pages = max(1, int(src.get("pages") or 1))
    size = int(src.get("page_size") or 0)
    start = src.get("page_start")
    jobs = []
    for page in range(pages):
        params = dict(expand_env(src.get("params") or {}))
        params.update(extra or {})
        if pages > 1 and src.get("page_param"):
            params[src["page_param"]] = page * size if start is None else int(start) + page
        r = requests.get(expand_env(src["url"]), params=params, headers=headers, timeout=TIMEOUT)
        r.raise_for_status()
        data = r.json()
        jobs += parse_json_items(data, src)
        # Stop on an empty page, not on an empty *filtered* page: the next one may still match.
        raw = get_path(data, src["items_path"]) if src.get("items_path") else data
        if not raw:
            break
    return jobs


def fetch_json(src):
    """One JSON feed or, with `queries`, one search per phrase on the same API.

    Search results overlap, so jobs are de-duplicated by id. A failed search is reported as a
    warning and does not hide the others; the source fails only if every search failed.
    """
    headers = dict(HEADERS)
    headers.update(expand_env(src.get("headers") or {}))
    queries = [str(q) for q in (src.get("queries") or []) if str(q).strip()]
    if not queries:
        return _fetch_json_pages(src, headers)
    found, bad = {}, []
    for i, q in enumerate(queries):
        if i:
            time.sleep(float(src.get("query_delay", 1)))
        try:
            for job in _fetch_json_pages(src, headers, {src.get("query_param", "q"): q}):
                found.setdefault(job["id"], job)
        except Exception as e:  # noqa: BLE001 - one failed search must not hide the others
            bad.append(f"{q}: {describe_error(e)}")
    if len(bad) == len(queries):
        raise ValueError("all searches failed: " + "; ".join(bad[:2]))
    src.setdefault("_warnings", []).extend(bad)
    return list(found.values())


def fetch_rss(src):
    r = requests.get(expand_env(src["url"]), headers=HEADERS, timeout=TIMEOUT)
    r.raise_for_status()
    return parse_rss_entries(feedparser.parse(r.content).entries, src)


def fetch_hn_hiring(src):
    """Latest monthly 'Who is Hiring' thread; each top-level comment is a job."""
    cap = int(src.get("max_comments", 300))
    # The official monthly threads are posted by the "whoishiring" account.
    # Searching by title alone can match random user posts with a few comments.
    search = requests.get(
        "https://hn.algolia.com/api/v1/search_by_date",
        params={"tags": "story,author_whoishiring", "hitsPerPage": 10},
        timeout=TIMEOUT,
    )
    search.raise_for_status()
    story = next(
        (h for h in search.json().get("hits", [])
         if "who is hiring" in h.get("title", "").lower()),
        None,
    )
    if not story:
        return []
    item = requests.get(
        f"https://hacker-news.firebaseio.com/v0/item/{story['objectID']}.json",
        timeout=TIMEOUT,
    ).json()
    jobs = []
    for kid in ((item or {}).get("kids") or [])[:cap]:
        try:
            c = requests.get(
                f"https://hacker-news.firebaseio.com/v0/item/{kid}.json", timeout=10
            ).json()
        except Exception:
            continue
        if not c or c.get("dead") or c.get("deleted"):
            continue
        text = clean_html(c.get("text"))
        if not text:
            continue
        jobs.append({
            "id": f"hn-{kid}",
            "title": text[:80] + "...",
            "company": "",
            "url": f"https://news.ycombinator.com/item?id={kid}",
            "text": text,
            "source": src["name"],
            "author": c.get("by", ""),  # HN username, checked later by annotate_hn_authors()
            "loose_title": True,  # the "title" is just the first words of a free-text comment
        })
        time.sleep(0.05)
    return jobs


# ---------- Hacker News poster check ----------
# Anyone can post in the monthly thread, including brand-new accounts with no company behind
# them. A very new or empty account is labelled and ranked lower (never blocked).
NEW_ACCOUNT_DAYS = 30
LOW_KARMA = 5
YOUNG_ACCOUNT_DAYS = 180
HN_AUTHOR_CHECK_CAP = 40  # at most this many distinct accounts looked up per run


def hn_user(author, get=requests.get):
    """Public profile of a Hacker News account: {'created': unix time, 'karma': n, ...}."""
    r = get(f"https://hacker-news.firebaseio.com/v0/user/{author}.json", timeout=10)
    r.raise_for_status()
    return r.json() or {}


def hn_author_flag(user, now=None):
    """Short label when the account is brand new, or young with almost no karma; else ''."""
    if not user or "created" not in user:
        return ""
    now = time.time() if now is None else now
    age_days = max(0, (now - user["created"]) / 86400)
    karma = user.get("karma") or 0
    if age_days < NEW_ACCOUNT_DAYS or (karma < LOW_KARMA and age_days < YOUNG_ACCOUNT_DAYS):
        return f"HN poster account {int(age_days)} days old, karma {karma}"
    return ""


def annotate_hn_authors(jobs, fetch=hn_user, cap=HN_AUTHOR_CHECK_CAP, now=None):
    """Label jobs whose Hacker News poster account looks new or empty, and rank them lower.

    Only jobs that carry an `author` are checked, and a failed lookup never changes a job.
    """
    seen, lookups = {}, 0
    for j in jobs:
        author = j.get("author")
        if not author:
            continue
        if author not in seen:
            if lookups >= cap:
                continue
            lookups += 1
            try:
                seen[author] = hn_author_flag(fetch(author), now)
            except Exception:  # noqa: BLE001 - a failed lookup must not stop the run
                seen[author] = ""
        if seen[author]:
            j["flags"] = list(j.get("flags") or []) + [seen[author]]
            j["score"] = max(0, j.get("score", 0) - 4)
            j["suspect"] = True
    return jobs


# ---------- company job boards (Greenhouse / Ashby / Lever) ----------
REMOTE_WORDS = [
    "remote", "anywhere", "worldwide", "global", "emea", "europe",
    "home based", "distributed", "international",
]
SAFE_TOKEN = re.compile(r"[A-Za-z0-9_.-]+")


def _company_job(ats, token, job_id, title, company, url, text, location=""):
    loc = clean_html(location)
    return {
        "board": True,
        "location": loc,
        "where": loc[:120],
        "id": f"{ats}-{token}-{job_id}",
        "title": clean_html(title),
        "company": company or token,
        "url": url or "",
        "text": clean_html(text) or clean_html(title),
        "source": f"{company or token} ({ats})",
    }


def parse_greenhouse(data, token):
    jobs = []
    for j in (data or {}).get("jobs", []):
        loc = to_text(get_path(j, "location.name"))
        body = html.unescape(j.get("content") or "")  # Greenhouse HTML-escapes content
        jobs.append(_company_job(
            "greenhouse", token, j.get("id"), j.get("title", ""), j.get("company_name"),
            j.get("absolute_url"), f"{j.get('title', '')} {loc} {body}", loc,
        ))
    return jobs


def parse_ashby(data, token):
    jobs = []
    for j in (data or {}).get("jobs", []):
        if j.get("isListed") is False:
            continue
        remote = "remote" if j.get("isRemote") or \
            str(j.get("workplaceType", "")).lower() == "remote" else ""
        locs = " ".join([to_text(j.get("location")), to_text(j.get("secondaryLocations"))])
        text = f"{j.get('title', '')} {remote} {locs} {j.get('descriptionPlain', '')}"
        job = _company_job(
            "ashby", token, j.get("id"), j.get("title", ""), None,
            j.get("jobUrl") or j.get("applyUrl"), text, f"{remote} {locs}",
        )
        job["where"] = clean_html(locs)[:120] or remote  # "Remote, EMEA", not "remote Remote, EMEA"
        jobs.append(job)
    return jobs


def parse_lever(data, token):
    jobs = []
    for j in data if isinstance(data, list) else []:
        cat = j.get("categories") or {}
        remote = "remote" if str(j.get("workplaceType", "")).lower() == "remote" else ""
        text = " ".join([
            j.get("text", ""), remote, to_text(cat.get("location")),
            to_text(cat.get("allLocations")), j.get("descriptionPlain", ""),
        ])
        jobs.append(_company_job(
            "lever", token, j.get("id"), j.get("text", ""), None, j.get("hostedUrl"), text,
            " ".join([remote, to_text(cat.get("location")), to_text(cat.get("allLocations"))]),
        ))
    return jobs


ATS_FEEDS = {
    "greenhouse": (
        "https://boards-api.greenhouse.io/v1/boards/{t}/jobs?content=true", parse_greenhouse),
    "ashby": ("https://api.ashbyhq.com/posting-api/job-board/{t}", parse_ashby),
    "lever": ("https://api.lever.co/v0/postings/{t}?mode=json", parse_lever),
}


def fetch_company_boards(src):
    """One source = many companies on one ATS. A bad company never hides the others."""
    url_tpl, parser = ATS_FEEDS[src["type"]]
    tokens = [c for c in (src.get("companies") or []) if SAFE_TOKEN.fullmatch(str(c))]
    jobs, bad = [], []
    for token in tokens:
        try:
            r = requests.get(url_tpl.format(t=token), headers=HEADERS, timeout=30)
            r.raise_for_status()
            jobs += parser(r.json(), token)
        except Exception as e:  # noqa: BLE001
            bad.append(f"{token}: {describe_error(e)}")
    if tokens and len(bad) == len(tokens):
        raise ValueError("all companies failed — " + "; ".join(bad[:3]))
    src.setdefault("_warnings", []).extend(bad)
    return jobs


# ---------- Avature career portals (UNOPS and other large employers) ----------
# The job list is a plain web page: title, place and closing date, a few jobs per page. The full
# text is on a second page, opened only for jobs whose place and title fit.
_AV_ITEM = re.compile(r'<article\b[^>]*article--result.*?</article>', re.S)
_AV_LINK = re.compile(r'<a\b[^>]*href="([^"]*/JobDetail/[^"?#]*/(\d+))"[^>]*>(.*?)</a>', re.S)
_AV_SPAN = re.compile(r'<span class="list-item-([^"]+)">(.*?)</span>', re.S)
_BLOCK_END = re.compile(r"</(?:p|li|tr|h[1-6]|table)>|</div>(?=\s*</div>)|<br\s*/?>", re.I)


def page_text(markup):
    """Text of the <main> part of a page, with a full stop after each row, item and paragraph."""
    m = re.search(r"<main\b.*?</main>", markup or "", re.S)
    body = re.sub(r"<(script|style)\b.*?</\1>", " ", m.group(0) if m else markup or "", flags=re.S)
    text = clean_html(_BLOCK_END.sub(". ", body))
    return re.sub(r"\s*\.(?:\s*\.)*(?=\s|$)", ".", text).strip(". ")


def parse_avature_list(markup, src):
    """Jobs on one list page. `closes` is the closing date as the site writes it."""
    prefix, jobs = id_prefix(src["name"]), []
    for block in _AV_ITEM.findall(markup or ""):
        link = _AV_LINK.search(block)
        if not link:
            continue
        spans = {k.strip().lower(): clean_html(v) for k, v in _AV_SPAN.findall(block)}
        place, closes = spans.get("duty station", ""), spans.get("posted", "")
        title = clean_html(link.group(3))
        jobs.append({
            "id": f"{prefix}-{link.group(2)}",
            "title": title,
            "company": src.get("company", ""),
            "url": html.unescape(link.group(1)),
            "text": clean_html(f"{title}. {place}"),
            "source": src["name"],
            "location": place,
            "where": f"{place}, closes {closes}"[:120] if closes else place[:120],
        })
    return jobs


def fetch_avature(src):
    """Search an Avature portal, keep jobs by place and title, then read their full text."""
    headers = {**HEADERS, "Accept": "text/html"}
    delay = float(src.get("delay", 1))
    places = [str(w).lower() for w in src.get("location_any") or []]
    titles = [str(w).lower() for w in src.get("title_any") or []]
    found = {}
    for _ in range(max(1, int(src.get("max_pages") or 10))):
        r = requests.get(expand_env(src["url"]), headers=headers, timeout=TIMEOUT,
                         params={"search": src.get("search", ""), "jobOffset": len(found)})
        r.raise_for_status()
        fresh = [j for j in parse_avature_list(r.text, src) if j["id"] not in found]
        if not fresh:
            break
        found.update((j["id"], j) for j in fresh)
        time.sleep(delay)
    if not found:
        # The portal always has jobs, so an empty list means the page changed or blocked us.
        raise ValueError("no jobs found on the list page")
    jobs, bad = [], []
    for job in found.values():
        if places and not any(w in job["location"].lower() for w in places):
            continue
        if titles and not any(w in job["title"].lower() for w in titles):
            continue
        try:
            r = requests.get(job["url"], headers=headers, timeout=TIMEOUT)
            r.raise_for_status()
            text = page_text(r.text)
            for phrase in src.get("ignore_phrases") or []:
                text = re.sub(re.escape(str(phrase)), " ", text, flags=re.I)
            job["text"] = clean_html(f"{job['title']}. {text}")
        except Exception as e:  # noqa: BLE001 - still worth an alert without its full text
            bad.append(f"{job['title'][:40]}: {describe_error(e)}")
        jobs.append(job)
        time.sleep(delay)
    src.setdefault("_warnings", []).extend(bad)
    print(f"[sources] {src['name']}: {len(found)} listed, {len(jobs)} fit by place and title")
    return jobs


# ---------- Workday career sites (IQVIA and many other large employers) ----------
# The site's own search returns a short list; each fitting job is then opened for its full text.
def workday_api(url):
    """https://acme.wd1.myworkdayjobs.com/Careers -> the address its own search page calls."""
    m = re.match(r"(https://([\w-]+)\.[\w.-]*myworkdayjobs\.com)/(?:[a-z]{2}-[A-Z]{2}/)?([\w-]+)",
                 url)
    if not m:
        raise ValueError("not a Workday career site address")
    return f"{m.group(1)}/wday/cxs/{m.group(2)}/{m.group(3)}"


def fetch_workday(src):
    """Search a Workday site, keep jobs by place and title, then read their full text."""
    api, prefix = workday_api(src["url"]), id_prefix(src["name"])
    delay = float(src.get("delay", 1))
    places = [str(w).lower() for w in src.get("location_any") or []]
    titles = [str(w).lower() for w in src.get("title_any") or []]
    found = {}
    for _ in range(max(1, int(src.get("max_pages") or 5))):
        r = requests.post(f"{api}/jobs", headers=HEADERS, timeout=TIMEOUT, json={
            "appliedFacets": {}, "limit": 20, "offset": len(found),
            "searchText": src.get("search", "")})
        r.raise_for_status()
        page = r.json().get("jobPostings")
        if page is None:
            # No matches is normal here (an empty list); a missing list means the site changed.
            raise ValueError("no job list in the answer")
        fresh = [p for p in page if p.get("externalPath") and p["externalPath"] not in found]
        if not fresh:
            break
        found.update((p["externalPath"], p) for p in fresh)
        time.sleep(delay)
    jobs, bad = [], []
    for path, post in found.items():
        title, place = clean_html(post.get("title")), clean_html(post.get("locationsText"))
        if titles and not any(w in title.lower() for w in titles):
            continue
        several = re.fullmatch(r"\d+ locations", place.lower())  # the names are on the job's page
        if places and not several and not any(w in place.lower() for w in places):
            continue
        text = ""
        try:
            r = requests.get(api + path, headers=HEADERS, timeout=TIMEOUT)
            r.raise_for_status()
            info = r.json().get("jobPostingInfo") or {}
            if several:
                place = ", ".join([to_text(info.get("location")),
                                   *map(to_text, info.get("additionalLocations") or [])])
                if places and not any(w in place.lower() for w in places):
                    continue
            text = clean_html(_BLOCK_END.sub(". ", info.get("jobDescription") or ""))
            for phrase in src.get("ignore_phrases") or []:
                text = re.sub(re.escape(str(phrase)), " ", text, flags=re.I)
        except Exception as e:  # noqa: BLE001 - still worth an alert without its full text
            bad.append(f"{title[:40]}: {describe_error(e)}")
        jobs.append({
            "id": f"{prefix}-{path.rsplit('/', 1)[-1].rsplit('_', 1)[-1]}",
            "title": title,
            "company": src.get("company", ""),
            "url": src["url"].rstrip("/") + path,
            "text": clean_html(f"{title}. {place}. {text}"),
            "source": src["name"],
            "location": place,
            "where": place[:120],
        })
        time.sleep(delay)
    src.setdefault("_warnings", []).extend(bad)
    print(f"[sources] {src['name']}: {len(found)} listed, {len(jobs)} fit by place and title")
    return jobs


def require_any(jobs, words):
    """Optional per-source gate: keep only jobs whose text mentions one of `words`."""
    if not words:
        return jobs
    low = [w.lower() for w in words]

    def haystack(j):
        # Company boards: judge by the location field only. Their descriptions say "remote"
        # for on-site roles too (e.g. "remote-friendly culture"), which let hundreds through.
        return (j["location"] if j.get("board") else j["text"]).lower()

    return [j for j in jobs if any(w in haystack(j) for w in low)]


ADAPTERS = {
    "json": fetch_json,
    "rss": fetch_rss,
    "hn_hiring": fetch_hn_hiring,
    "avature": fetch_avature,
    "workday": fetch_workday,
    "greenhouse": fetch_company_boards,
    "ashby": fetch_company_boards,
    "lever": fetch_company_boards,
}


def fetch_all(sources):
    """Fetch every source. Returns (jobs, stats); never raises."""
    jobs, stats = [], []
    for original in sources:
        src = dict(original)  # adapters may attach _warnings; keep the config untouched
        name = src.get("name", "?")
        try:
            adapter = ADAPTERS.get(src.get("type"))
            if adapter is None:
                raise ValueError(f"unknown type {src.get('type')!r}")
            found = adapter(src)
            gate = src.get("require_any")
            if gate is None and src.get("type") in ATS_FEEDS:
                gate = REMOTE_WORDS  # company boards mix on-site and remote roles
            found = require_any(found, gate)
            jobs += found
            warn = src.get("_warnings") or []
            err = None
            if warn:
                err = "; ".join(warn[:3]) + (f" (+{len(warn) - 3} more)" if len(warn) > 3 else "")
                print(f"[sources] {name}: skipped {'; '.join(warn)}")
            stats.append({"name": name, "count": len(found), "error": err})
        except Exception as e:  # noqa: BLE001 - one bad source must not stop the rest
            err = describe_error(e)
            print(f"[sources] {name} failed: {err}")
            stats.append({"name": name, "count": 0, "error": err})
    print(f"[sources] fetched {len(jobs)} raw postings")
    return jobs, stats