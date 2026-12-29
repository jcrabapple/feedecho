"""End-to-end tests for streamlined primary navigation, utility chrome,
shared Echoes / Curation Queue sub-navigation, and unified domain terms."""

import re

import pytest
from fastapi.testclient import TestClient

import database
import scheduler
import settings
from app import app


@pytest.fixture
def single_client(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "MULTI", False)
    monkeypatch.setattr(settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(settings, "ALLOW_INSECURE", True)
    monkeypatch.setattr(settings, "DATABASE_URL", "")
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "nav_terms.db")
    database.init_db()
    monkeypatch.setattr(scheduler, "check_all_feeds", lambda: None)
    with TestClient(app) as client:
        yield client


def _seed_feed_and_dest():
    with database.get_db() as db:
        db.execute(
            "INSERT INTO feeds (name, url, user_id) VALUES (?, ?, 1)",
            ("Blog Feed", "https://example.com/feed.xml"),
        )
        db.execute(
            "INSERT INTO accounts (name, username, instance, access_token, user_id)"
            " VALUES (?, ?, ?, ?, 1)",
            ("Mastodon Main", "alice", "https://mastodon.social", "tok"),
        )
        db.execute(
            "INSERT INTO echoes (feed_id, destination_type, destination_id, template, user_id)"
            " VALUES (1, 'mastodon', 1, '{{ title }}', 1)"
        )


def test_navbar_has_six_primary_links_utility_cluster_and_footer_only_howto(single_client):
    html = single_client.get("/").text
    nav = re.search(r'<nav class="navbar".*?</nav>', html, re.S).group(0)
    primary = re.search(r'<div class="nav-links">(.*?)</div>', nav, re.S).group(1)
    labels = [label.strip() for label in re.findall(r">([^<]+)</a>", primary)]
    assert labels == ["Dashboard", "Feeds", "Reader", "Destinations", "Echoes", "History"]

    utility = re.search(r'<div class="nav-utility-links">(.*?)</div>', nav, re.S).group(1)
    assert 'href="/settings"' in utility
    assert "Settings" in utility

    # Queue and How To are removed from top-level navbar; How To appears once in footer
    assert 'href="/queue"' not in nav
    assert 'href="/howto"' not in nav
    footer = re.search(r'<footer class="site-footer".*?</footer>', html, re.S).group(0)
    assert 'href="/howto"' in footer
    assert html.count('href="/howto"') == 1


def test_echoes_and_queue_share_subnav_with_staged_count_badge(single_client):
    _seed_feed_and_dest()

    # Empty queue: switcher appears on both /echoes and /queue without count pill
    echoes_html = single_client.get("/echoes").text
    subnav = re.search(r'<nav class="page-subnav".*?</nav>', echoes_html, re.S).group(0)
    assert 'href="/echoes"' in subnav
    assert 'href="/queue"' in subnav
    assert "Curation Queue" in subnav
    assert 'class="count-pill"' not in subnav

    queue_html = single_client.get("/queue").text
    q_subnav = re.search(r'<nav class="page-subnav".*?</nav>', queue_html, re.S).group(0)
    assert 'href="/echoes"' in q_subnav
    assert 'href="/queue" class="subnav-tab active" aria-current="page"' in q_subnav
    assert 'class="count-pill"' not in q_subnav

    # Add 2 staged items -> count pill "2" appears on Curation Queue tab on both pages
    with database.get_db() as db:
        db.execute(
            "INSERT INTO queued_posts (user_id, item_id, feed_id, destination_type, destination_id,"
            " content, scheduled_at, status)"
            " VALUES (1, 'i-1', 1, 'mastodon', 1, 'Draft one', '2026-12-29 12:00:00', 'draft'),"
            "        (1, 'i-2', 1, 'mastodon', 1, 'Queued two', '2026-12-29 16:00:00', 'queued')"
        )

    echoes_html_2 = single_client.get("/echoes").text
    subnav_2 = re.search(r'<nav class="page-subnav".*?</nav>', echoes_html_2, re.S).group(0)
    assert '<span class="count-pill">2</span>' in subnav_2

    queue_html_2 = single_client.get("/queue").text
    q_subnav_2 = re.search(r'<nav class="page-subnav".*?</nav>', queue_html_2, re.S).group(0)
    assert '<span class="count-pill">2</span>' in q_subnav_2


def test_unified_destinations_and_drip_waiting_terminology(single_client):
    # Zero-state Dashboard checklist uses Destination copy
    zero_dash = single_client.get("/").text
    assert "Connect a destination" in zero_dash
    assert "Connect destination" in zero_dash
    assert "Connect account" not in zero_dash

    # /accounts page uses Destinations title and heading
    accounts_html = single_client.get("/accounts").text
    assert "<title>FeedEcho — Destinations</title>" in accounts_html
    assert "<h1>Destinations</h1>" in accounts_html

    # Seed a drip-held post and verify Dashboard, History, and Echoes copy
    _seed_feed_and_dest()
    with database.get_db() as db:
        db.execute(
            "INSERT INTO posted_items (echo_id, item_id, item_title, item_url, status, posted_at)"
            " VALUES (1, 'd-1', 'Drip Post', 'https://example.com/1', 'queued', '2026-12-28 10:00:00')"
        )

    dash_html = single_client.get("/").text
    assert '<th scope="col">Destination</th>' in dash_html
    assert '<th scope="col">Account</th>' not in dash_html
    assert '<span class="badge badge-info">Drip-waiting</span><br><small>held for hourly drip limit</small>' in dash_html

    history_html = single_client.get("/history").text
    assert "Audit every delivered, filtered, drip-waiting, or failed item" in history_html
    assert '<option value="queued">Drip-waiting</option>' in history_html
    assert '<th scope="col">Destination</th>' in history_html
    assert '<th scope="col">Account</th>' not in history_html
    assert '<span class="badge badge-info">Drip-waiting</span><br><small>held for hourly drip limit</small>' in history_html

    echoes_html = single_client.get("/echoes").text
    assert "wait as drip-waiting" in echoes_html
    assert "wait in a queue" not in echoes_html
