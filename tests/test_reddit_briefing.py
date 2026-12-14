from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest

from tele_home_supervisor import reddit_briefing
from tele_home_supervisor.models.reddit_settings import (
    RedditBriefingSettings,
    normalize_subreddit,
)


def test_reddit_settings_normalizes_and_clamps() -> None:
    settings = RedditBriefingSettings.from_dict(
        {
            "enabled_groups": ["tech", "invalid"],
            "custom_subreddits": ["r/Linux", "../bad", "python"],
            "post_count": 99,
            "mode": "RANDOM",
        }
    )

    assert settings.enabled_groups == {"tech"}
    assert settings.custom_subreddits == {"linux", "python"}
    assert settings.post_count == 5
    assert settings.mode == "random"
    assert normalize_subreddit("r/devops") == "devops"
    assert normalize_subreddit("bad/name") is None
    assert RedditBriefingSettings.from_dict(None).post_count == 3


def test_old_reddit_parser_extracts_metadata_and_filters_unsafe_posts() -> None:
    listing = """
    <div class="thing link" data-fullname="t3_safe"
         data-author="alice" data-subreddit="python" data-score="123"
         data-comments-count="45" data-permalink="/r/python/comments/safe"
         data-url="https://i.redd.it/safe.jpg" data-domain="i.redd.it"
         data-promoted="false" data-nsfw="false">
      <div class="entry"><a class="title may-blank">Safe &amp; useful</a></div>
      <video><source src="https://v.redd.it/safe/DASH_720.mp4"
                     type="video/mp4"></video>
    </div>
    <div class="thing link stickied" data-fullname="t3_sticky"
         data-author="mod" data-subreddit="python" data-score="1"
         data-comments-count="2" data-permalink="/r/python/comments/sticky"
         data-promoted="false" data-nsfw="false">
      <a class="title">Pinned post</a>
    </div>
    <div class="thing link" data-fullname="t3_nsfw"
         data-author="bob" data-subreddit="python"
         data-permalink="/r/python/comments/nsfw"
         data-promoted="false" data-nsfw="true">
      <a class="title">Filtered post</a>
    </div>
    """

    assert reddit_briefing._parse_old_reddit(listing) == [
        {
            "id": "safe",
            "subreddit": "python",
            "author": "alice",
            "score": 123,
            "num_comments": 45,
            "permalink": "/r/python/comments/safe",
            "url": "https://i.redd.it/safe.jpg",
            "domain": "i.redd.it",
            "media_url": "https://v.redd.it/safe/DASH_720.mp4",
            "title": "Safe & useful",
        }
    ]


def test_old_reddit_parser_extracts_self_post_text() -> None:
    listing = """
    <div class="thing link self" data-fullname="t3_text"
         data-author="writer" data-subreddit="news" data-score="8"
         data-comments-count="3" data-permalink="/r/news/comments/text"
         data-url="/r/news/comments/text" data-domain="self.news"
         data-promoted="false" data-nsfw="false">
      <a class="title">A text post</a>
      <div class="usertext-body may-blank-within md-container">
        <div class="md"><p>First paragraph.</p><p>Second paragraph.</p></div>
      </div>
    </div>
    """

    post = reddit_briefing._parse_old_reddit(listing)[0]

    assert post["selftext"] == "First paragraph.\nSecond paragraph."


@pytest.mark.asyncio
async def test_reddit_digest_formats_metadata(monkeypatch) -> None:
    settings = RedditBriefingSettings(
        enabled_groups=set(),
        custom_subreddits={"python"},
        post_count=2,
        mode="mixed",
    )
    fetch = AsyncMock(
        side_effect=[
            [
                {
                    "id": "one",
                    "title": "First <post>",
                    "subreddit": "python",
                    "author": "dev",
                    "score": 1234,
                    "num_comments": 45,
                    "permalink": "/r/python/comments/one",
                }
            ],
            [
                {
                    "id": "two",
                    "title": "Second post",
                    "subreddit": "python",
                    "author": "ops",
                    "score": 12,
                    "num_comments": 3,
                    "permalink": "/r/python/comments/two",
                }
            ],
        ]
    )
    monkeypatch.setattr(reddit_briefing, "_fetch_candidates", fetch)

    result = await reddit_briefing.get_reddit_digest(settings)

    assert "Reddit Radar" in result
    assert "First &lt;post&gt;" in result
    assert "↑ 1,234" in result
    assert "r/python" in result
    assert "https://www.reddit.com/r/python/comments/one" in result
    assert [call.args[1] for call in fetch.await_args_list] == ["top", "trending"]


@pytest.mark.asyncio
async def test_reddit_digest_handles_empty_and_failure(monkeypatch) -> None:
    empty = RedditBriefingSettings(enabled_groups=set())
    assert "No subreddits configured" in await reddit_briefing.get_reddit_digest(empty)

    configured = RedditBriefingSettings(
        enabled_groups=set(),
        custom_subreddits={"python"},
        post_count=1,
        mode="trending",
    )
    fetch = AsyncMock(side_effect=RuntimeError("offline"))
    monkeypatch.setattr(
        reddit_briefing,
        "_fetch_candidates",
        fetch,
    )
    assert "Reddit unavailable" in await reddit_briefing.get_reddit_digest(configured)
    fetch.assert_awaited_once()


@pytest.mark.asyncio
async def test_reddit_digest_uses_archive_when_old_reddit_requires_login(
    monkeypatch,
) -> None:
    reddit_briefing.get_runtime_state().reset()
    await reddit_briefing.clients.close_http_clients()
    settings = RedditBriefingSettings(
        enabled_groups=set(), custom_subreddits={"technology"}, post_count=2, mode="top"
    )
    post = {
        "subreddit": "technology",
        "author": "alice",
        "over_18": False,
        "score": 4,
        "num_comments": 2,
    }
    requested_hosts = []

    def respond(request: httpx.Request) -> httpx.Response:
        requested_hosts.append(request.url.host)
        if request.url.host == "old.reddit.com" and request.url.path != "/login/":
            return httpx.Response(302, headers={"Location": "/login/"})
        if request.url.host == "old.reddit.com":
            return httpx.Response(403)
        if request.url.host == "www.reddit.com":
            return httpx.Response(404)

        assert request.url.host == "arctic-shift.photon-reddit.com"
        assert request.url.path == "/api/posts/search"
        assert request.url.params["subreddit"] == "technology"
        assert request.url.params["after"] == "1d"
        return httpx.Response(
            200,
            json={
                "data": [
                    {**post, "id": "one", "title": "Less activity"},
                    {**post, "id": "two", "title": "More activity", "score": 20},
                    {**post, "id": "three", "title": "Adult", "over_18": True},
                    {**post, "id": "four", "title": "Pinned", "stickied": True},
                    {
                        **post,
                        "id": "five",
                        "title": "Removed",
                        "removed_by_category": "moderator",
                    },
                ]
            },
        )

    monkeypatch.setattr(
        httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(respond)
    )

    result = await reddit_briefing.get_reddit_digest(settings)

    assert "Reddit Radar" in result
    assert "https://www.reddit.com/r/technology/comments/two/" in result
    assert result.index("More activity") < result.index("Less activity")
    assert all(title not in result for title in ("Adult", "Pinned", "Removed"))
    assert requested_hosts == [
        "old.reddit.com",
        "old.reddit.com",
        "arctic-shift.photon-reddit.com",
    ]


@pytest.mark.asyncio
async def test_fetch_candidates_scrapes_and_caches(monkeypatch) -> None:
    reddit_briefing.get_runtime_state().reset()
    await reddit_briefing.clients.close_http_clients()
    scraped = [
        {
            "id": "one",
            "title": "Scraped",
            "subreddit": "python",
            "author": "dev",
            "score": 5,
            "num_comments": 2,
            "permalink": "/r/python/comments/one",
        }
    ]
    scrape = AsyncMock(return_value=scraped)
    archive = AsyncMock()
    monkeypatch.setattr(reddit_briefing, "_fetch_html_candidates", scrape)
    monkeypatch.setattr(reddit_briefing, "_fetch_archive_candidates", archive)

    first = await reddit_briefing._fetch_candidates("python", "trending")
    first[0]["title"] = "mutated"
    second = await reddit_briefing._fetch_candidates("python", "trending")

    assert second[0]["title"] == "Scraped"
    scrape.assert_awaited_once()
    archive.assert_not_awaited()
