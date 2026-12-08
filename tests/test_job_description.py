"""Reading one job posting (4.5): fake sessions only, made-up pages."""

from __future__ import annotations

import json

import pytest
import requests

from compass.connectors.job_description import (
    DescriptionError, fetch_description, public_https, text_of,
)

BODY = "Build data pipelines and dashboards with the analytics team. " * 12  # over 500 characters


class Reply:
    def __init__(self, status=200, body=None, url=None):
        self.status_code = status
        self.url = url
        self.encoding = "utf-8"
        self._raw = (body if isinstance(body, str) else json.dumps(body)).encode()

    def json(self):
        return json.loads(self._raw)

    def iter_content(self, size):
        for i in range(0, len(self._raw), size):
            yield self._raw[i:i + size]


class Session:
    """Replies by a piece of the URL. Unknown URLs are 404."""

    def __init__(self, replies=None):
        self.replies, self.urls = replies or {}, []

    def get(self, url, **kwargs):
        assert kwargs.get("timeout") and "auth" not in kwargs and "cookies" not in kwargs
        self.urls.append(url)
        for part, reply in self.replies.items():
            if part in url:
                reply = reply.pop(0) if isinstance(reply, list) else reply
                if isinstance(reply, Exception):
                    raise reply
                return reply
        return Reply(404, {})


def page(description: str, kind="JobPosting") -> str:
    block = json.dumps({"@context": "https://schema.org", "@type": kind,
                        "description": description})
    return f"<html><script type='application/ld+json'>{block}</script></html>"


def fetch(url, replies, sleeps=None):
    session = Session(replies)
    text = fetch_description(url, session, sleeps.append if sleeps is not None else lambda _: None)
    return text, session.urls


def test_greenhouse_uses_its_posting_api():
    html_text = "&lt;p&gt;" + BODY + "&lt;/p&gt;&lt;ul&gt;&lt;li&gt;SQL &amp;amp; Python&lt;/li&gt;&lt;/ul&gt;"
    text, urls = fetch("https://boards.greenhouse.io/acme/jobs/4001?gh_src=x",
                       {"boards-api": Reply(body={"content": html_text})})
    assert urls == ["https://boards-api.greenhouse.io/v1/boards/acme/jobs/4001"]
    assert text.startswith("Build data pipelines") and "- SQL & Python" in text


def test_greenhouse_embed_links_name_the_board_and_job():
    _, urls = fetch("https://boards.greenhouse.io/embed/job_app?for=acme&token=77",
                    {"boards-api": Reply(body={"content": BODY})})
    assert urls == ["https://boards-api.greenhouse.io/v1/boards/acme/jobs/77"]


def test_lever_joins_the_description_lists_and_closing_text():
    posting = {"descriptionPlain": BODY, "additionalPlain": "We value all applicants.",
               "lists": [{"text": "Requirements", "content": "<li>Python</li><li>SQL</li>"}]}
    text, urls = fetch("https://jobs.lever.co/globex/1a2b3c4d-0000-1111-2222-333344445555/apply",
                       {"api.lever.co": Reply(body=posting)})
    assert urls == ["https://api.lever.co/v0/postings/globex/1a2b3c4d-0000-1111-2222-333344445555"]
    assert "Requirements\n- Python\n- SQL" in text and text.endswith("all applicants.")


def test_workday_uses_the_json_feed_next_to_the_page():
    feed = {"jobPostingInfo": {"jobDescription": "<p>" + BODY + "</p>"}}
    text, urls = fetch("https://acme.wd5.myworkdayjobs.com/en-US/Careers/job/Austin-TX/Intern_R1?x=1",
                       {"wday/cxs": Reply(body=feed)})
    assert urls == ["https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/Careers/job/Austin-TX/Intern_R1"]
    assert text.startswith("Build data pipelines")


def test_other_sites_use_the_pages_job_posting_data():
    text, urls = fetch("https://careers.example.com/jobs/12",
                       {"careers.example.com": Reply(body=page("<p>" + BODY + "</p>"))})
    assert urls == ["https://careers.example.com/jobs/12"] and text.startswith("Build data")


def test_a_failed_api_falls_back_to_the_page():
    text, urls = fetch("https://boards.greenhouse.io/acme/jobs/4001",
                       {"boards-api": Reply(404, {}),
                        "boards.greenhouse.io": Reply(body=page(BODY))})
    assert len(urls) == 2 and text.startswith("Build data")


def test_other_kinds_of_page_data_are_ignored():
    with pytest.raises(DescriptionError, match="--description"):
        fetch("https://careers.example.com/jobs/12",
              {"careers.example.com": Reply(body=page(BODY, kind="Organization"))})


def test_a_short_description_is_refused_with_its_size():
    with pytest.raises(DescriptionError, match=r"only 11 characters.*--description"):
        fetch("https://careers.example.com/jobs/12",
              {"careers.example.com": Reply(body=page("Apply here."))})


def test_a_rate_limit_is_retried_once():
    sleeps = []
    text, urls = fetch("https://acme.wd5.myworkdayjobs.com/Careers/job/X/Intern_R1",
                       {"wday/cxs": [Reply(429, {}),
                                     Reply(body={"jobPostingInfo": {"jobDescription": BODY}})]},
                       sleeps)
    assert len(urls) == 2 and sleeps == [3.0] and text.startswith("Build")
    with pytest.raises(DescriptionError):
        fetch("https://acme.wd5.myworkdayjobs.com/Careers/job/X/Intern_R1",
              {"acme": [Reply(429, {}), Reply(429, {}), Reply(429, {}), Reply(429, {})]})


def test_network_trouble_and_bad_json_are_explained():
    for reply in (requests.ConnectionError("down"), Reply(200, "not json")):
        with pytest.raises(DescriptionError, match="Couldn't read"):
            fetch("https://boards.greenhouse.io/acme/jobs/4001", {"acme": reply})


def test_a_redirect_to_another_kind_of_address_is_not_followed_into():
    with pytest.raises(DescriptionError):
        fetch("https://careers.example.com/jobs/12",
              {"careers.example.com": Reply(body=page(BODY), url="http://169.254.1.1/x")})


@pytest.mark.parametrize("url", [
    "http://careers.example.com/jobs/1", "https://www.linkedin.com/jobs/view/1",
    "https://jobs.indeed.com/x", "https://localhost/x", "https://127.0.0.1/x",
    "https://intranet/x", "file:///etc/passwd", "ftp://example.com/x",
])
def test_only_public_https_pages_are_read(url):
    assert not public_https(url)
    session = Session()
    with pytest.raises(DescriptionError, match="public https"):
        fetch_description(url, session)
    assert session.urls == []


def test_text_is_tidied():
    assert text_of("<h2>Role</h2><p>Do  <b>things</b>&nbsp;well.</p><ul><li>One</li><li>Two</li></ul>"
                   ) == "Role\nDo things well.\n- One\n- Two"
    assert text_of(None) == ""
