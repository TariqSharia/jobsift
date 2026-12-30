import pytest
import requests

import sources
from notifier import format_job, format_summary, post_message, send_jobs


def test_get_path():
    assert sources.get_path({"a": {"b": [1, 2]}}, "a.b.1") == 2
    assert sources.get_path({"a": 1}, "x.y") is None


def test_expand_env(monkeypatch):
    monkeypatch.setenv("KEY", "s3")
    assert sources.expand_env({"k": "Bearer ${KEY}"}) == {"k": "Bearer s3"}
    with pytest.raises(ValueError):
        sources.expand_env("${NOPE_NOT_SET}")


def test_parse_json_items_dotted_and_skip():
    src = {"name": "My API", "items_path": "data.jobs", "id": "id", "title": "t",
           "company": "co.name", "link": "u", "text": ["t", "tags"], "require_field": "id"}
    data = {"data": {"jobs": [
        {"id": 1, "t": "Dev", "co": {"name": "Acme"}, "u": "http://x", "tags": ["go", "rust"]},
        {"meta": True},
    ]}}
    jobs = sources.parse_json_items(data, src)
    assert len(jobs) == 1
    assert jobs[0]["id"] == "myapi-1" and jobs[0]["company"] == "Acme"
    assert "rust" in jobs[0]["text"]


def test_parse_rss():
    entry = {"title": "A &amp; B", "link": "http://l", "summary": "<p>hi</p>"}
    jobs = sources.parse_rss_entries([entry], {"name": "Feed"})
    assert jobs[0]["title"] == "A & B" and jobs[0]["text"].endswith("hi")


def test_fetch_all_never_raises():
    jobs, stats = sources.fetch_all([{"name": "bad", "type": "nope"}, {"name": "x"}])
    assert jobs == [] and all(s["error"] for s in stats)


def test_format_job_escapes_html():
    out = format_job({"title": "R&D <Lead>", "source": "S", "url": "http://u?a=1&b=2"})
    assert "R&amp;D &lt;Lead&gt;" in out


class FakeResp:
    def __init__(self, status, body=None):
        self.status_code, self._b, self.ok, self.text = status, body or {}, status < 400, ""

    def json(self):
        return self._b


class FakeSession:
    def __init__(self, statuses):
        self.statuses, self.calls = list(statuses), 0

    def post(self, *a, **k):
        self.calls += 1
        return FakeResp(self.statuses.pop(0))


def test_send_jobs_only_reports_delivered():
    s = FakeSession([200, 400])
    jobs = [{"id": "a", "title": "t", "source": "s", "url": "u"},
            {"id": "b", "title": "t", "source": "s", "url": "u"}]
    assert send_jobs(jobs, "t", "c", s) == ["a"]


def test_post_message_retries_429(monkeypatch):
    monkeypatch.setattr("notifier.time.sleep", lambda *_: None)
    s = FakeSession([429, 200])
    assert post_message("t", "c", "hi", s) is True and s.calls == 2


def test_summary_lists_errors():
    out = format_summary(10, 3, 1, [{"name": "X", "count": 0, "error": "HTTP 403"}])
    assert "Fetched 10, kept 3, new 1" in out and "X: HTTP 403" in out


def test_hn_uses_official_account(monkeypatch):
    seen = {}

    class R:
        def __init__(self, data):
            self.data = data

        def raise_for_status(self):
            pass

        def json(self):
            return self.data

    def fake_get(url, params=None, timeout=None):
        if "algolia" in url:
            seen["tags"] = params["tags"]
            return R({"hits": [
                {"title": "Ask HN: Who wants to be hired? (October 2026)", "objectID": "1"},
                {"title": "Ask HN: Who is hiring? (October 2026)", "objectID": "2"}]})
        if url.endswith("/item/2.json"):
            return R({"kids": [10]})
        return R({"text": "ACME <p>hiring Python remote", "id": 10})

    monkeypatch.setattr(sources.requests, "get", fake_get)
    monkeypatch.setattr(sources.time, "sleep", lambda *_: None)
    jobs = sources.fetch_hn_hiring({"name": "HN", "max_comments": 5})
    assert "author_whoishiring" in seen["tags"]
    assert [j["id"] for j in jobs] == ["hn-10"]


def test_require_any_gate():
    jobs = [{"text": "ONSITE NYC"}, {"text": "We are REMOTE-first"}]
    assert sources.require_any(jobs, ["remote"]) == [jobs[1]]
    assert sources.require_any(jobs, None) == jobs


def test_parse_greenhouse_unescapes_content():
    data = {"jobs": [{"id": 7, "title": "Backend Engineer", "company_name": "GitLab",
                      "absolute_url": "https://x/7", "location": {"name": "Remote, EMEA"},
                      "content": "&lt;p&gt;Node.js &amp;amp; Postgres&lt;/p&gt;"}]}
    job = sources.parse_greenhouse(data, "gitlab")[0]
    assert job["id"] == "greenhouse-gitlab-7" and job["company"] == "GitLab"
    assert "Remote, EMEA" in job["text"] and "<p>" not in job["text"]


def test_parse_ashby_marks_remote_and_skips_unlisted():
    data = {"jobs": [
        {"id": "a", "title": "PM", "location": "Berlin", "isRemote": True, "isListed": True,
         "jobUrl": "https://j/a", "descriptionPlain": "x"},
        {"id": "b", "title": "Hidden", "isListed": False},
    ]}
    jobs = sources.parse_ashby(data, "checkly")
    assert len(jobs) == 1 and "remote" in jobs[0]["text"].lower()
    assert jobs[0]["url"] == "https://j/a"


def test_parse_lever():
    data = [{"id": "z", "text": "Support Engineer", "hostedUrl": "https://l/z",
             "workplaceType": "remote", "categories": {"location": "Anywhere"},
             "descriptionPlain": "help devs"}]
    job = sources.parse_lever(data, "acme")[0]
    assert job["id"] == "lever-acme-z" and "remote" in job["text"]


def test_company_boards_partial_failure_is_reported(monkeypatch):
    class R:
        def __init__(self, ok):
            self.ok = ok

        def raise_for_status(self):
            if not self.ok:
                raise sources.requests.HTTPError(response=type("X", (), {"status_code": 404})())

        def json(self):
            return {"jobs": [{"id": 1, "title": "Dev", "isRemote": True, "isListed": True}]}

    monkeypatch.setattr(sources.requests, "get",
                        lambda url, **k: R("good" in url))
    jobs, stats = sources.fetch_all([{"name": "A", "type": "ashby",
                                      "companies": ["good", "bad", "bad$$"]}])
    assert len(jobs) == 1
    assert stats[0]["count"] == 1 and "bad: HTTP 404" in stats[0]["error"]
    assert "bad$$" not in stats[0]["error"]  # unsafe names are ignored silently


def test_company_boards_default_remote_gate(monkeypatch):
    class R:
        def raise_for_status(self):
            pass

        def json(self):
            return {"jobs": [
                {"id": 1, "title": "Dev", "isListed": True, "location": "Berlin Office"},
                {"id": 2, "title": "Dev", "isListed": True, "location": "Remote - EMEA"},
            ]}

    monkeypatch.setattr(sources.requests, "get", lambda url, **k: R())
    jobs, _ = sources.fetch_all([{"name": "A", "type": "ashby", "companies": ["x"]}])
    assert [j["id"] for j in jobs] == ["ashby-x-2"]


def test_format_job_shows_ref():
    out = format_job({"title": "t", "source": "s", "url": "u", "ref": "ab12cd"})
    assert "<code>ab12cd</code>" in out


def test_board_jobs_gated_by_location_not_description():
    from sources import REMOTE_WORDS, parse_greenhouse, require_any
    data = {"jobs": [
        {"id": 1, "title": "Backend Engineer", "content": "x",
         "location": {"name": "Remote - EMEA"}},
        {"id": 2, "title": "Backend Engineer", "location": {"name": "Berlin"},
         "content": "we love remote-friendly culture"},
    ]}
    kept = require_any(parse_greenhouse(data, "acme"), REMOTE_WORDS)
    assert [j["id"] for j in kept] == ["greenhouse-acme-1"]


def test_geo_and_timezone_gates():
    from sources import geo_ok, parse_json_items, tz_ok
    assert geo_ok("") and geo_ok("Anywhere in the World") and geo_ok(["EMEA"])
    assert not geo_ok("USA Only") and not geo_ok(["Europe"]) and not geo_ok(["United States"])
    assert tz_ok([]) and tz_ok([-1, 0, 2, 3], hours=(2, 3))
    assert not tz_ok([-10, -9, -8, -7, -6, -5, 14], hours=(2, 3))
    assert tz_ok([-10, -9, -8])  # no home offsets configured: the check is off
    src = {"name": "H", "id": "id", "title": "t", "link": "u", "text": ["t"],
           "geo_field": "geo", "tz_field": "tz"}
    data = [
        {"id": 1, "t": "ok", "u": "https://a", "geo": ["Worldwide"], "tz": []},
        {"id": 2, "t": "us", "u": "https://b", "geo": ["United States"], "tz": []},
        {"id": 3, "t": "tz", "u": "https://c", "geo": [], "tz": [-8, -7]},
    ]
    import sources
    sources.configure({"home_utc_offsets": [2, 3]})
    try:
        assert [j["title"] for j in parse_json_items(data, {**src, "title": "t"})] == ["ok"]
    finally:
        sources.configure({})


def test_json_paging_uses_offset(monkeypatch):
    import sources

    seen = []

    class R:
        def __init__(self, offset):
            self.offset = offset

        def raise_for_status(self):
            pass

        def json(self):
            return {"jobs": [{"id": self.offset + i, "title": "t", "url": "u"} for i in range(2)]}

    def fake_get(url, params=None, **kw):
        seen.append(params["offset"])
        return R(params["offset"])

    monkeypatch.setattr(sources.requests, "get", fake_get)
    src = {"name": "P", "url": "https://x", "items_path": "jobs", "pages": 3,
           "page_param": "offset", "page_size": 20}
    assert len(sources.fetch_json(src)) == 6
    assert seen == [0, 20, 40]

def test_home_region_and_offsets_come_from_config():
    import sources
    try:
        sources.configure({"home_region_terms": ["Atlantis"], "home_utc_offsets": [1, 2]})
        assert sources.geo_ok("Atlantis only")
        assert not sources.geo_ok("Europe")
        assert sources.tz_ok([0, 1]) and not sources.tz_ok([-8, -7])
    finally:
        sources.configure({})
    assert not sources.geo_ok("Atlantis only")


def test_hn_author_flag_labels_new_and_empty_accounts():
    now = 1_800_000_000
    day = 86400
    assert "0 days old, karma 1" in sources.hn_author_flag({"created": now, "karma": 1}, now)
    assert sources.hn_author_flag({"created": now - 20 * day, "karma": 500}, now)  # too new
    assert sources.hn_author_flag({"created": now - 60 * day, "karma": 2}, now)    # young, empty
    assert sources.hn_author_flag({"created": now - 900 * day, "karma": 2}, now) == ""
    assert sources.hn_author_flag({"created": now - 90 * day, "karma": 300}, now) == ""
    assert sources.hn_author_flag({}, now) == ""


def test_annotate_hn_authors_flags_ranks_down_and_survives_errors():
    now = 1_800_000_000
    users = {"newbie": {"created": now - 3600, "karma": 1},
             "veteran": {"created": now - 2000 * 86400, "karma": 4000}}

    def fetch(name):
        if name == "broken":
            raise RuntimeError("HN down")
        return users[name]

    jobs = [{"author": "newbie", "score": 7}, {"author": "veteran", "score": 7},
            {"author": "broken", "score": 7}, {"score": 7}]
    sources.annotate_hn_authors(jobs, fetch=fetch, now=now)
    assert jobs[0]["score"] == 3 and jobs[0]["suspect"] and "karma 1" in jobs[0]["flags"][0]
    assert jobs[1]["score"] == 7 and "flags" not in jobs[1]
    assert jobs[2]["score"] == 7 and jobs[3]["score"] == 7


def test_annotate_hn_authors_respects_the_lookup_cap():
    calls = []

    def fetch(name):
        calls.append(name)
        return {}

    jobs = [{"author": f"u{i}", "score": 5} for i in range(10)]
    sources.annotate_hn_authors(jobs, fetch=fetch, cap=3)
    assert len(calls) == 3


def test_format_job_shows_hires_abroad_label():
    out = format_job({"title": "T", "source": "S", "url": "u", "abroad": True})
    assert "hires abroad" in out


# ---------- one search per phrase (Himalayas search) ----------
class _Page:
    def __init__(self, jobs, status=200):
        self.jobs, self.status = jobs, status

    def raise_for_status(self):
        if self.status >= 400:
            raise requests.HTTPError(response=type("R", (), {"status_code": self.status})())

    def json(self):
        return {"jobs": self.jobs}


SEARCH = {"name": "Himalayas", "type": "json", "url": "https://x.test/search",
          "params": {"country": "PS"}, "queries": ["solutions engineer", "backend"],
          "query_delay": 0, "pages": 3, "page_param": "page", "page_start": 1,
          "items_path": "jobs", "id": "guid", "link": "url"}


def test_queries_page_from_one_and_dedupe(monkeypatch):
    calls = []

    def fake_get(url, params=None, **kw):
        calls.append((params["q"], params["page"], params["country"]))
        jobs = [{"guid": "same", "title": "A"}, {"guid": params["q"], "title": "B"}]
        return _Page(jobs if params["page"] == 1 else [])

    monkeypatch.setattr(sources.requests, "get", fake_get)
    jobs = sources.fetch_json(dict(SEARCH))
    assert calls == [("solutions engineer", 1, "PS"), ("solutions engineer", 2, "PS"),
                     ("backend", 1, "PS"), ("backend", 2, "PS")]
    assert [j["id"] for j in jobs] == [
        "himalayas-same", "himalayas-solutions engineer", "himalayas-backend"]


def test_one_failed_query_is_a_warning_all_failed_is_an_error(monkeypatch):
    monkeypatch.setattr(sources.requests, "get", lambda url, params=None, **kw: _Page(
        [{"guid": "1", "title": "A"}], 429 if params["q"] == "backend" else 200))
    jobs, stats = sources.fetch_all([dict(SEARCH, pages=1)])
    assert len(jobs) == 1 and stats[0]["error"] == "backend: HTTP 429"
    monkeypatch.setattr(sources.requests, "get", lambda *a, **kw: _Page([], 429))
    jobs, stats = sources.fetch_all([dict(SEARCH)])
    assert jobs == [] and "all searches failed" in stats[0]["error"]


def test_paging_continues_when_a_page_has_only_filtered_jobs(monkeypatch):
    pages = {1: [{"guid": "1", "title": "A", "geo": ["Japan"]}],
             2: [{"guid": "2", "title": "B", "geo": []}], 3: []}
    monkeypatch.setattr(sources.requests, "get",
                        lambda url, params=None, **kw: _Page(pages[params["page"]]))
    jobs = sources.fetch_json(dict(SEARCH, queries=["x"], geo_field="geo"))
    assert [j["id"] for j in jobs] == ["himalayas-2"]


def test_expired_and_old_postings_are_dropped():
    src = {"expires_field": "end", "posted_field": "start", "max_age_days": 30}
    now, day = 1_800_000_000, 86400
    assert sources.is_stale({"end": now - day}, src, now)
    assert sources.is_stale({"end": now + day, "start": (now - 31 * day) * 1000}, src, now)
    assert not sources.is_stale({"end": now + day, "start": now - 5 * day}, src, now)
    assert not sources.is_stale({"end": "soon", "start": None}, src, now)
    assert sources.is_stale({"end": "2020-01-01T00:00:00Z"}, src, now)


def test_where_label_shortens_long_country_lists():
    sources.configure({"home_region_terms": ["palestine"]})
    try:
        many = [{"name": n} for n in ("Albania", "Egypt", "Palestine, State of", "Spain")]
        assert sources.where_label(many) == "Palestine, State of + 3 more countries"
        assert sources.where_label(["Egypt", "Jordan"]) == "Egypt, Jordan"
        assert sources.where_label("Anywhere") == "Anywhere"
    finally:
        sources.configure({})


def test_empty_location_gets_the_configured_label():
    src = {"name": "X", "geo_field": "geo", "geo_empty_label": "no country limit listed"}
    jobs = sources.parse_json_items([{"id": 1, "title": "A", "geo": []}], src)
    assert jobs[0]["where"] == "no country limit listed"


# ---------- Avature career portals ----------
def avature_item(num, title, place, closes="10-Jan-2027"):
    return (f'<article class="article article--result {num}" id="article--{num}">'
            f'<h3><a class="link" href="https://x.org/portal/JobDetail/Some-Job/{num}">'
            f' {title} </a></h3><span class="list-item-Duty Station">{place}</span> '
            f'<span class="separator">&nbsp;•&nbsp;</span> '
            f'<span class="list-item-posted">{closes}</span>'
            f'<a href="https://x.org/portal/Login?jobId={num}">Apply</a></article>')


AVATURE_DETAIL = """<nav>Menu</nav><main id="main"><style>.a{color:red}</style>
<div><div class="f"><div>Duty Station(s)</div> <div>Home based</div> </div></div>
<p>Bachelor's degree with 4 years of relevant experience</p>
<table><tr><td>English</td><td>Fluent</td><td>Required</td></tr>
<tr><td>French</td><td>Intermediate</td><td>Desirable</td></tr></table></main><footer>Foot</footer>"""

AVATURE_SRC = {"name": "UNOPS", "type": "avature", "company": "UNOPS", "delay": 0,
               "url": "https://x.org/portal/SearchJobs/", "search": "home based",
               "location_any": ["home based"], "title_any": ["software", "developer"]}


class PageResp:
    def __init__(self, text, status=200):
        self.text, self.status_code = text, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(response=self)


def avature_get(pages, detail_status=200, calls=None):
    def get(url, params=None, **_):
        if calls is not None:
            calls.append((url, params))
        if "/JobDetail/" in url:
            return PageResp(AVATURE_DETAIL, detail_status)
        return PageResp(pages.get(params["jobOffset"], '<article class="article--result">None'
                                                       "</article>"))
    return get


def test_avature_keeps_jobs_by_place_and_title_across_pages(monkeypatch):
    pages = {0: avature_item(1, "Software Developer (R&amp;D)", "Home based, Vienna")
             + avature_item(2, "Driver", "Home based"),
             2: avature_item(3, "Web Developer", "Nairobi")}
    calls = []
    monkeypatch.setattr(sources.requests, "get", avature_get(pages, calls=calls))
    jobs = sources.fetch_avature(dict(AVATURE_SRC))
    assert [j["id"] for j in jobs] == ["unops-1"]
    job = jobs[0]
    assert job["title"] == "Software Developer (R&D)" and job["company"] == "UNOPS"
    assert job["url"] == "https://x.org/portal/JobDetail/Some-Job/1"
    assert job["where"] == "Home based, Vienna, closes 10-Jan-2027"
    # Only the fitting job's page was opened, and only its main part was read.
    assert sum("/JobDetail/" in u for u, _ in calls) == 1
    assert "4 years" in job["text"]
    assert not any(w in job["text"] for w in ("Menu", "Foot", "color"))


def test_page_text_keeps_table_rows_apart():
    # "Fluent Required French" in one sentence would look like a demand for fluent French.
    text = sources.page_text(AVATURE_DETAIL)
    assert "Duty Station(s) Home based." in text
    assert "English Fluent Required. French Intermediate Desirable" in text


def test_avature_ignore_phrases_leaves_the_rest(monkeypatch):
    monkeypatch.setattr(sources.requests, "get", avature_get(
        {0: avature_item(1, "Software Developer", "Home based")}))
    src = {**AVATURE_SRC, "ignore_phrases": ["Relevant Experience"]}
    text = sources.fetch_avature(src)[0]["text"]
    assert "relevant" not in text and "4 years of" in text


def test_avature_job_without_its_page_is_kept_with_a_warning(monkeypatch):
    monkeypatch.setattr(sources.requests, "get", avature_get(
        {0: avature_item(1, "Software Developer", "Home based")}, detail_status=500))
    jobs, stats = sources.fetch_all([AVATURE_SRC])
    assert jobs[0]["text"] == "Software Developer. Home based"
    assert stats[0]["count"] == 1 and "HTTP 500" in stats[0]["error"]


def test_avature_empty_list_is_reported(monkeypatch):
    monkeypatch.setattr(sources.requests, "get", avature_get({}))
    jobs, stats = sources.fetch_all([AVATURE_SRC])
    assert jobs == [] and "no jobs found" in stats[0]["error"]


# ---------- Workday career sites ----------
WORKDAY_SRC = {"name": "Acme", "type": "workday", "company": "Acme", "delay": 0,
               "url": "https://acme.wd1.myworkdayjobs.com/Careers", "search": "Ramallah",
               "location_any": ["ramallah"], "title_any": ["software", "developer"]}


def workday_post(num, title, place):
    return {"title": title, "externalPath": f"/job/Some-Place/Some-Job_R{num}",
            "locationsText": place, "postedOn": "Posted Today"}


class JsonResp(PageResp):
    def __init__(self, data, status=200):
        super().__init__("", status)
        self.data = data

    def json(self):
        return self.data


def fake_workday(monkeypatch, posts, info=None, detail_status=200):
    """Serves `posts` as page one and `info` as every job page. Returns the opened addresses."""
    opened = []

    def post(url, json=None, **_):
        assert url == "https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/Careers/jobs"
        assert json["searchText"] == "Ramallah"
        return JsonResp({"total": len(posts), "jobPostings": posts[json["offset"]:]})

    def get(url, **_):
        opened.append(url)
        return JsonResp({"jobPostingInfo": info or {}}, detail_status)

    monkeypatch.setattr(sources.requests, "post", post)
    monkeypatch.setattr(sources.requests, "get", get)
    return opened


def test_workday_keeps_jobs_by_place_and_title(monkeypatch):
    opened = fake_workday(monkeypatch, [
        workday_post(1, "Software Developer", "Ramallah, Palestine"),
        workday_post(2, "Nurse", "Ramallah, Palestine"),
        workday_post(3, "Software Developer", "Cairo, Egypt"),
    ], {"jobDescription": "<p>Hybrid role</p><p>3 years of experience &amp; SQL</p>"})
    jobs = sources.fetch_workday({**WORKDAY_SRC, "ignore_phrases": ["hybrid"]})
    assert [j["id"] for j in jobs] == ["acme-R1"]
    assert jobs[0]["url"] == ("https://acme.wd1.myworkdayjobs.com/Careers"
                              "/job/Some-Place/Some-Job_R1")
    assert jobs[0]["where"] == "Ramallah, Palestine"
    assert "3 years of experience & SQL" in jobs[0]["text"]
    assert "ybrid" not in jobs[0]["text"]
    assert len(opened) == 1  # only the fitting job was opened


def test_workday_reads_the_places_of_a_job_with_several(monkeypatch):
    posts = [workday_post(1, "Software Developer", "2 Locations")]
    fake_workday(monkeypatch, posts, {"location": "Cairo, Egypt",
                                      "additionalLocations": ["Ramallah, Palestine"]})
    assert sources.fetch_workday(dict(WORKDAY_SRC))[0]["location"] == (
        "Cairo, Egypt, Ramallah, Palestine")
    fake_workday(monkeypatch, posts, {"location": "Cairo, Egypt",
                                      "additionalLocations": ["Paris, France"]})
    assert sources.fetch_workday(dict(WORKDAY_SRC)) == []


def test_workday_job_without_its_page_is_kept_with_a_warning(monkeypatch):
    fake_workday(monkeypatch, [workday_post(1, "Software Developer", "Ramallah, Palestine")],
                 detail_status=500)
    jobs, stats = sources.fetch_all([WORKDAY_SRC])
    assert len(jobs) == 1 and "HTTP 500" in stats[0]["error"]


def test_workday_empty_list_is_normal_but_a_missing_one_is_reported(monkeypatch):
    fake_workday(monkeypatch, [])
    assert sources.fetch_all([WORKDAY_SRC])[1][0]["error"] is None
    monkeypatch.setattr(sources.requests, "post", lambda *a, **k: JsonResp({"error": "x"}))
    assert "no job list" in sources.fetch_all([WORKDAY_SRC])[1][0]["error"]


def test_workday_address_must_be_a_workday_site():
    assert sources.workday_api("https://a.wd3.myworkdayjobs.com/en-US/Jobs") == (
        "https://a.wd3.myworkdayjobs.com/wday/cxs/a/Jobs")
    with pytest.raises(ValueError):
        sources.workday_api("https://example.com/jobs")
