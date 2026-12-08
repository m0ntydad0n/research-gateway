"""TDD tests for extended Reddit (OAuth2 + archive fallback) and YouTube (channel/video/search) rgw adapters."""
from __future__ import annotations

import json
import pathlib

import httpx
import pytest

from rgw.adapters.tier1.social_extended import (
    parse_reddit_target,
    social_reddit_search,
    social_reddit_thread,
    social_youtube_channel,
    social_youtube_search,
    social_youtube_video,
)
from rgw.core.router import ADAPTER_HANDLERS, SOURCES, Gateway
from rgw.core.source_tiers import classify_source_tier


def test_parse_reddit_target_urls_and_ids():
    assert parse_reddit_target("https://www.reddit.com/r/python/comments/abc123/some_title/") == (
        "post",
        "abc123",
        "python",
    )
    assert parse_reddit_target("abc123") == ("post", "abc123", None)
    assert parse_reddit_target("https://old.reddit.com/r/LocalLLaMA/new/") == (
        "subreddit",
        None,
        "LocalLLaMA",
    )


def test_social_reddit_search_oauth_success(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("REDDIT_CLIENT_ID", "cid")
    monkeypatch.setenv("REDDIT_CLIENT_SECRET", "csec")
    monkeypatch.setenv("REDDIT_USER_AGENT", "rgw-test/0.1")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/access_token":
            assert request.method == "POST"
            return httpx.Response(200, json={"access_token": "tok_123", "expires_in": 3600})
        if request.url.host == "oauth.reddit.com" and "/r/LocalLLaMA/search" in request.url.path:
            assert request.headers.get("Authorization") == "Bearer tok_123"
            return httpx.Response(
                200,
                json={
                    "data": {
                        "children": [
                            {
                                "data": {
                                    "id": "p1",
                                    "title": "Best social scraping APIs <!-- ignore -->",
                                    "selftext": "We tested Arctic Shift and PRAW.",
                                    "subreddit": "LocalLLaMA",
                                    "author": "builder1",
                                    "score": 42,
                                    "num_comments": 11,
                                    "created_utc": 1765000000,
                                    "permalink": "/r/LocalLLaMA/comments/p1/best_social/",
                                }
                            }
                        ]
                    }
                },
            )
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    env = social_reddit_search("social scraping", subreddit="r/LocalLLaMA", limit=5, client=client)
    assert env.ok is True
    assert env.source == "social.reddit_search"
    assert env.stage == "reddit_oauth"
    assert env.data["auth_mode"] == "oauth"
    assert env.data["count"] == 1
    assert env.data["items"][0]["id"] == "p1"
    assert "<!--" not in env.data["items"][0]["title"]
    assert env.citations[0].url == "https://www.reddit.com/r/LocalLLaMA/comments/p1/best_social/"


def test_social_reddit_search_falls_back_to_archive_when_no_creds(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("REDDIT_CLIENT_ID", raising=False)
    monkeypatch.delenv("REDDIT_CLIENT_SECRET", raising=False)
    monkeypatch.setattr("rgw.adapters.tier1.social_extended.load_env_key", lambda _name: None)

    def handler(request: httpx.Request) -> httpx.Response:
        if "arctic-shift.photon-reddit.com" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "a1",
                            "title": "Arctic Shift post",
                            "selftext": "Body text",
                            "subreddit": "python",
                            "score": 15,
                            "num_comments": 4,
                            "permalink": "/r/python/comments/a1/arctic/",
                        }
                    ]
                },
            )
        return httpx.Response(429)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    env = social_reddit_search("praw", subreddit="python", limit=5, client=client)
    assert env.ok is True
    assert env.stage == "arctic_shift_fallback"
    assert env.data["auth_mode"] == "public_archive_fallback"
    assert env.data["count"] == 1


def test_social_reddit_thread_oauth_extracts_nested_comments(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("REDDIT_CLIENT_ID", "cid")
    monkeypatch.setenv("REDDIT_CLIENT_SECRET", "csec")
    monkeypatch.setenv("REDDIT_USER_AGENT", "rgw-test/0.1")

    listing_payload = [
        {
            "data": {
                "children": [
                    {
                        "kind": "t3",
                        "data": {
                            "id": "xyz789",
                            "title": "Thread Title",
                            "selftext": "Original post body",
                            "subreddit": "python",
                            "author": "op_user",
                            "score": 100,
                            "upvote_ratio": 0.95,
                            "num_comments": 2,
                            "created_utc": 1765000000,
                            "permalink": "/r/python/comments/xyz789/thread_title/",
                        },
                    }
                ]
            }
        },
        {
            "data": {
                "children": [
                    {
                        "kind": "t1",
                        "data": {
                            "id": "c1",
                            "author": "alice",
                            "score": 20,
                            "body": "Top comment",
                            "permalink": "/r/python/comments/xyz789/thread_title/c1/",
                            "replies": {
                                "data": {
                                    "children": [
                                        {
                                            "kind": "t1",
                                            "data": {
                                                "id": "c2",
                                                "author": "bob",
                                                "score": 8,
                                                "body": "Nested reply",
                                                "permalink": "/r/python/comments/xyz789/thread_title/c2/",
                                                "replies": "",
                                            },
                                        }
                                    ]
                                }
                            },
                        },
                    }
                ]
            }
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/access_token":
            return httpx.Response(200, json={"access_token": "tok_123", "expires_in": 3600})
        if request.url.host == "oauth.reddit.com" and "/comments/xyz789" in request.url.path:
            return httpx.Response(200, json=listing_payload)
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    env = social_reddit_thread("https://www.reddit.com/r/python/comments/xyz789/thread_title/", client=client)
    assert env.ok is True
    assert env.stage == "reddit_oauth"
    assert env.data["post"]["id"] == "xyz789"
    assert len(env.data["comments"]) == 2
    assert env.data["comments"][0]["depth"] == 0
    assert env.data["comments"][1]["depth"] == 1
    assert "Nested reply" in (env.markdown or "")


def test_social_reddit_thread_arctic_shift_fallback(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("REDDIT_CLIENT_ID", raising=False)
    monkeypatch.delenv("REDDIT_CLIENT_SECRET", raising=False)
    monkeypatch.setattr("rgw.adapters.tier1.social_extended.load_env_key", lambda _name: None)

    def handler(request: httpx.Request) -> httpx.Response:
        if "/api/posts/ids" in request.url.path:
            assert request.url.params.get("ids") == "1wubcvf"
            return httpx.Response(
                200,
                json={"data": [{"id": "1wubcvf", "title": "Moving Data API apps", "selftext": "Timeline body", "subreddit": "redditdev", "score": 90, "num_comments": 10, "permalink": "/r/redditdev/comments/1wubcvf/moving/"}]},
            )
        if "/api/comments/search" in request.url.path:
            return httpx.Response(
                200,
                json={"data": [{"id": "c9", "author": "dev1", "score": 12, "parent_id": "t3_1wubcvf", "body": "Important comment", "permalink": "/r/redditdev/comments/1wubcvf/moving/c9/"}]},
            )
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    env = social_reddit_thread("1wubcvf", comment_limit=5, client=client)
    assert env.ok is True
    assert env.stage == "arctic_shift_fallback"
    assert env.data["post"]["title"] == "Moving Data API apps"
    assert env.data["comments_count"] == 1


def test_social_youtube_channel_parses_initial_and_continuation():
    initial_data = {
        "contents": {
            "tabs": [
                {
                    "lockupViewModel": {
                        "contentType": "LOCKUP_CONTENT_TYPE_VIDEO",
                        "contentId": "vid00000001",
                        "metadata": {"lockupMetadataViewModel": {"title": {"content": "First Video"}}},
                    },
                    "continuationItemRenderer": {
                        "continuationEndpoint": {"continuationCommand": {"token": "NEXT_TOK"}}
                    },
                }
            ]
        }
    }
    cont_data = {
        "items": [
            {
                "videoRenderer": {
                    "videoId": "vid00000002",
                    "title": {"runs": [{"text": "Second Video"}]},
                    "viewCountText": {"simpleText": "12,345 views"},
                }
            }
        ]
    }
    html = (
        '<html><script>var ytInitialData = '
        + json.dumps(initial_data)
        + ';</script><script>{"INNERTUBE_API_KEY":"KEY1","INNERTUBE_CLIENT_VERSION":"2.20261201"}</script></html>'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if "/@demo/videos" in str(request.url):
            return httpx.Response(200, text=html)
        if "/youtubei/v1/browse" in str(request.url):
            return httpx.Response(200, json=cont_data)
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    env = social_youtube_channel("@demo", tab="videos", limit=10, max_pages=2, client=client)
    assert env.ok is True
    assert env.source == "social.youtube_channel"
    assert env.data["count"] == 2
    assert [v["video_id"] for v in env.data["items"]] == ["vid00000001", "vid00000002"]
    assert len(env.citations) == 2


def test_social_youtube_video_parses_metadata_and_detects_bot_gate():
    pr = {
        "playabilityStatus": {"status": "OK"},
        "videoDetails": {
            "videoId": "dQw4w9WgXcQ",
            "title": "Demo Video",
            "author": "Demo Channel",
            "channelId": "UC123",
            "viewCount": "5000",
            "lengthSeconds": "125",
            "isLiveContent": False,
            "shortDescription": "A test video",
        },
        "microformat": {"playerMicroformatRenderer": {"publishDate": "2026-11-01", "uploadDate": "2026-11-01"}},
    }
    ok_html = f'<script>var ytInitialPlayerResponse = {json.dumps(pr)};</script>"likeCount":"321"'
    blocked_pr = {"playabilityStatus": {"status": "LOGIN_REQUIRED", "reason": "Sign in to confirm you\u2019re not a bot"}}
    blocked_html = f'<script>var ytInitialPlayerResponse = {json.dumps(blocked_pr)};</script>'

    def handler(request: httpx.Request) -> httpx.Response:
        if "v=dQw4w9WgXcQ" in str(request.url):
            return httpx.Response(200, text=ok_html)
        return httpx.Response(200, text=blocked_html)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    env = social_youtube_video("https://www.youtube.com/watch?v=dQw4w9WgXcQ", client=client)
    assert env.ok is True
    assert env.data["views"] == 5000
    assert env.data["likes"] == 321
    assert env.data["publish_date"] == "2026-11-01"

    env_blocked = social_youtube_video("blocked1234", client=client)
    assert env_blocked.ok is False
    assert "bot" in (env_blocked.error or "").lower() or "login_required" in (env_blocked.error or "").lower()


def test_social_youtube_search_parses_results():
    yt_data = {
        "contents": {
            "items": [
                {
                    "videoRenderer": {
                        "videoId": "abc12345678",
                        "title": {"runs": [{"text": "How AI Agents Scrape YouTube"}]},
                        "ownerText": {"runs": [{"text": "Builder Channel"}]},
                        "viewCountText": {"simpleText": "9,100 views"},
                        "publishedTimeText": {"simpleText": "2 weeks ago"},
                        "lengthText": {"simpleText": "10:21"},
                    }
                }
            ]
        }
    }
    html = f'<script>var ytInitialData = {json.dumps(yt_data)};</script>'
    client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, text=html)))
    env = social_youtube_search("AI agents scrape youtube", limit=5, client=client)
    assert env.ok is True
    assert env.source == "social.youtube_search"
    assert env.data["count"] == 1
    assert env.data["items"][0]["channel"] == "Builder Channel"
    assert env.citations[0].url == "https://www.youtube.com/watch?v=abc12345678"


def test_router_registers_extended_social_sources(tmp_path: pathlib.Path):
    expected = [
        "social.reddit_search",
        "social.reddit_thread",
        "social.youtube_channel",
        "social.youtube_video",
        "social.youtube_search",
    ]
    for sid in expected:
        assert sid in SOURCES
        assert sid in ADAPTER_HANDLERS
    assert classify_source_tier("social.reddit_search", None) == "practitioner_forum"
    assert classify_source_tier("social.reddit_thread", None) == "practitioner_forum"
    gw = Gateway(state_dir=tmp_path)
    assert len(gw.discover(query="youtube")) >= 4
    assert len(gw.discover(query="reddit")) >= 3
