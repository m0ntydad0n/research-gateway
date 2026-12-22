"""Offline reply contracts for news, social and dataset search."""

import httpx
import pytest

from rgw.adapters.tier1 import free_academia_ext, news_social
from rgw.core.coverage import annotate_envelope_coverage


POST = {"author": {"handle": "a.example"}, "uri": "at://x/app.bsky.feed.post/1", "record": {"text": "Hi"}}
ACTORS = {"actors": [{"handle": "a.example"}]}
RSS = "<rss><channel><item><title>Story</title><link>https://n.example/1</link></item></channel></rss>"


def _replies(monkeypatch, *replies):
    queue = iter(replies)

    def get(url, **kwargs):
        reply = next(queue, None)
        if reply is None:
            pytest.fail(f"Unexpected request: {url}")
        if isinstance(reply, Exception):
            raise reply
        request = httpx.Request("GET", url)
        if isinstance(reply, int):
            return httpx.Response(reply, request=request)
        if isinstance(reply, str):
            return httpx.Response(200, text=reply, request=request)
        return httpx.Response(200, json=reply, request=request)

    monkeypatch.setattr(news_social.httpx, "get", get)
    monkeypatch.setattr(free_academia_ext, "safe_fetch", get)


@pytest.mark.parametrize("search,query,key,stage", [
    (news_social.news_gdelt, "rain", "articles", "gdelt_doc"),
    (news_social.social_bluesky, "rain", "posts", "bsky_search_posts"),
    (news_social.social_bluesky, "@a.example", "feed", "bsky_author_feed"),
    (free_academia_ext.research_datacite, "rain", "data", "datacite_search"),
])
def test_explicit_empty_lists_are_success(monkeypatch, search, query, key, stage):
    _replies(monkeypatch, {key: []})
    env = search(query=query)
    assert env.ok and env.stage == stage and env.data["count"] == 0


@pytest.mark.parametrize("reply", [
    {"articles": None}, {"articles": {}}, {"articles": [], "error": "busy"},
    {"articles": [{"title": "Story", "url": " "}]},
    {"articles": [{"title": "No URL"}]}, {"articles": [None]}, "<html>busy</html>",
])
def test_gdelt_bad_reply_uses_labelled_rss(monkeypatch, reply):
    _replies(monkeypatch, reply, RSS)
    env = news_social.news_gdelt("rain", timespan="1d")
    assert env.ok and env.stage == "google_news_rss" and env.data["timespan_applied"]
    assert env.markdown and env.data["fallback_reason"] in env.markdown and env.data["count"] == 1
    assert annotate_envelope_coverage(env).coverage["availability"] == "partial"


@pytest.mark.parametrize("reply", [
    503, "<html>busy</html>", "<rss/>", "<rss><channel><error>busy</error></channel></rss>",
    "<rss><channel><item/></channel></rss>",
])
def test_gdelt_both_backends_failed(monkeypatch, reply):
    _replies(monkeypatch, 429, reply)
    env = news_social.news_gdelt("rain")
    assert not env.ok and env.error and "429" in env.error and "RSS" in env.error


def test_gdelt_empty_rss_is_not_empty_gdelt(monkeypatch):
    _replies(monkeypatch, 429, "<rss><channel/></rss>")
    env = news_social.news_gdelt("rain")
    assert env.ok and env.stage == "google_news_rss" and env.data["count"] == 0
    assert "429" in env.data["fallback_reason"]


@pytest.mark.parametrize("query,reply", [
    ("rain", {}), ("rain", {"posts": [], "error": "bad"}), ("rain", {"posts": None}),
    ("rain", {"posts": [{}]}), ("rain", {"posts": [{**POST, "author": {}}]}),
    ("@a.example", {"feed": {}}), ("@a.example", {"feed": [{}]}),
    ("@a.example", {"feed": [{"post": {"uri": "x"}}]}),
])
def test_bluesky_invalid_primary_reply(monkeypatch, query, reply):
    _replies(monkeypatch, reply)
    env = news_social.social_bluesky(query)
    assert not env.ok and env.error


@pytest.mark.parametrize("actors", [503, {}, {"actors": [{}]}, {"actors": [{"handle": "  "}]}, {"actors": [], "error": "bad"}])
def test_bluesky_invalid_fallback_actors(monkeypatch, actors):
    _replies(monkeypatch, 403, actors)
    env = news_social.social_bluesky("rain")
    assert not env.ok and env.error


@pytest.mark.parametrize("feed", [
    503, httpx.ReadTimeout("timeout"), {}, {"feed": [], "error": "bad"},
    {"feed": [{"post": {}}]},
])
def test_bluesky_failed_optional_feed_keeps_only_labelled_accounts(monkeypatch, feed):
    _replies(monkeypatch, 403, ACTORS, feed)
    env = news_social.social_bluesky("rain")
    assert env.ok and env.stage == "bsky_actors_and_feed"
    assert env.data["actor_count"] == 1 and env.data["post_count"] == 0
    assert env.markdown and "getAuthorFeed" in env.data["fallback_reason"] and env.data["fallback_reason"] in env.markdown
    assert "not a post search" in env.markdown
    assert annotate_envelope_coverage(env).coverage["availability"] == "partial"


def test_bluesky_mixed_fallback_feed_preserves_good_post(monkeypatch):
    _replies(monkeypatch, 403, ACTORS, {"feed": [{"post": POST}, {"post": {}}]})
    env = news_social.social_bluesky("rain")
    assert env.ok and env.data["post_count"] == 1 and env.data["actor_count"] == 1
    assert "Partial" in (env.markdown or "") and "not a post search" in (env.markdown or "")


def test_bluesky_valid_fallback_feed(monkeypatch):
    _replies(monkeypatch, 403, ACTORS, {"feed": [{"post": POST}]})
    env = news_social.social_bluesky("rain")
    assert env.ok and env.data["post_count"] == 1 and env.data["actor_count"] == 1
    assert env.markdown and "not a post search" in env.markdown
    assert env.citations[-1].url == "https://bsky.app/profile/a.example/post/1"


def test_bluesky_empty_actor_search_is_not_empty_post_search(monkeypatch):
    _replies(monkeypatch, 403, {"actors": []})
    env = news_social.social_bluesky("rain")
    assert env.ok and env.stage == "bsky_actors_and_feed" and env.data["count"] == 0
    assert "not a post search" in env.data["fallback_reason"]


def test_valid_primary_news_and_post_results(monkeypatch):
    _replies(monkeypatch, {"articles": [{"title": "Story", "url": "https://n.example/1"}]}, {"posts": [POST]})
    news = news_social.news_gdelt("rain")
    posts = news_social.social_bluesky("rain")
    assert news.ok and news.stage == "gdelt_doc" and news.citations[0].url == "https://n.example/1"
    assert posts.ok and posts.stage == "bsky_search_posts" and posts.data["post_count"] == 1


@pytest.mark.parametrize("reply", [
    503, "<html>busy</html>", {}, {"data": {}}, {"data": None}, {"data": [], "errors": [{"status": "429"}]},
    {"data": [None]}, {"data": [{}]}, {"data": [{"attributes": {"doi": " "}}]},
    {"data": [{"id": "10.1234/a", "attributes": []}]},
])
def test_datacite_rejects_invalid_search(monkeypatch, reply):
    _replies(monkeypatch, reply)
    env = free_academia_ext.research_datacite(query="rain")
    assert not env.ok and env.error


def test_datacite_preserves_both_doi_sources(monkeypatch):
    _replies(monkeypatch, {"data": [{"id": "10.1234/a", "attributes": {}}, {"attributes": {"doi": "10.1234/b"}}]})
    env = free_academia_ext.research_datacite(query="rain")
    assert env.ok and [item["doi"] for item in env.data["items"]] == ["10.1234/a", "10.1234/b"]


def test_mixed_rss_preserves_articles_and_fallback_label(monkeypatch):
    mixed = RSS.replace("</channel>", "<item/><item><link>https://n.example/2</link></item></channel>")
    _replies(monkeypatch, 429, mixed)
    env = news_social.news_gdelt("rain", timespan="12h")
    assert env.ok and len(env.citations) == 2 and env.data["skipped_records"] == 1
    assert "Partial" in (env.markdown or "") and "fallback" in (env.markdown or "")


@pytest.mark.parametrize('limit,more', [(1, True), (5, None)])
def test_rss_length_is_not_a_match_total(monkeypatch, limit, more):
    rss = RSS.replace('</channel>', '<item><title>B</title><link>https://n.example/2</link></item></channel>')
    _replies(monkeypatch, 429, rss)
    env = news_social.news_gdelt('rain', limit=limit)
    page = annotate_envelope_coverage(env).coverage['pagination']
    assert env.ok and page['total'] is None and page['has_more'] is more


def test_unsupported_window_never_uses_fallback(monkeypatch):
    _replies(monkeypatch, 429)
    env = news_social.news_gdelt('rain', timespan='3m')
    assert not env.ok and annotate_envelope_coverage(env).coverage['fallback_used'] is False
