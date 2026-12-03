"""Test which links the bot recognises."""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# bot.py reads its config on import; tests need no real token.
os.environ.setdefault("BOT_TOKEN", "123:test")
os.environ.setdefault("STORAGE_CHAT_ID", "-100")

import bot  # noqa: E402


def test_instagram_share_links_are_recognised():
    """instagram.com/share/<code> links are recognised and resolved."""
    for url in (
        "https://www.instagram.com/share/BAZcuVeSvv",
        "https://www.instagram.com/share/reel/BAZcuVeSvv",
        "https://instagram.com/share/p/BAZcuVeSvv/?igsh=x",
    ):
        assert bot.LINK_RE.search(f"look {url}")
        assert bot.platform_of(url) == "instagram"
        assert not bot.is_direct(url)


def test_full_link_falls_back_to_share_link(monkeypatch):
    """A login page instead of the post keeps the share link."""
    share = "https://www.instagram.com/share/BAZcuVeSvv"
    monkeypatch.setattr(
        bot, "resolve_url", lambda u: "https://www.instagram.com/reel/ABC/"
    )
    assert bot.full_link(share) == "https://www.instagram.com/reel/ABC/"
    assert not bot.is_instagram_post(share)
    monkeypatch.setattr(
        bot,
        "resolve_url",
        lambda u: "https://www.instagram.com/accounts/login/",
    )
    assert bot.full_link(share) == share


def test_regular_instagram_links_unchanged():
    """Reels and posts are direct and need no network."""
    assert bot.is_direct("https://www.instagram.com/reel/ABC/")
    assert bot.is_instagram_post("https://www.instagram.com/p/ABC/")
    assert bot.full_link("https://www.instagram.com/p/ABC/").endswith(
        "/p/ABC/"
    )


def test_consent_page_is_not_a_profile():
    """Instagram's consent wall must not be taken for an account."""
    url = (
        "https://www.instagram.com/consent/?flow=ad_free_subscription"
        "&source=ad_free_subscription_blocking_flow"
    )
    assert bot.not_video_kind(url) is None
