#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Tests for RSS parsing helpers.
"""

from datetime import datetime, timezone

import pytest

from backend import tools


def test_future_rss_article_cannot_displace_an_observed_headline():
    xml_text = """<rss><channel>
      <item><title>Apple reports future earnings</title><link>https://example.com/future</link>
        <pubDate>Fri, 09 Jan 2026 13:00:00 GMT</pubDate></item>
      <item><title>Apple reports quarterly earnings</title><link>https://example.com/observed</link>
        <pubDate>Fri, 09 Jan 2026 11:00:00 GMT</pubDate></item>
    </channel></rss>"""
    lines, ok = tools._parse_rss_items(xml_text, limit=1, now=datetime(2026, 1, 9, 12))
    assert ok is True
    assert len(lines) == 1
    assert "observed" in lines[0]
    assert "future" not in lines[0]


@pytest.mark.parametrize("now", [datetime(2026, 1, 9, 12), datetime(2026, 1, 9, 12, tzinfo=timezone.utc)])
def test_rss_time_window_accepts_equivalent_naive_and_aware_utc(now):
    xml_text = """<rss><channel><item><title>Apple reports quarterly earnings</title>
      <link>https://example.com/observed</link><pubDate>Fri, 09 Jan 2026 11:00:00 GMT</pubDate>
    </item></channel></rss>"""
    lines, ok = tools._parse_rss_items(xml_text, limit=1, now=now)
    assert ok is True
    assert len(lines) == 1 and "observed" in lines[0]


def test_parse_rss_items_filters_recent():
    xml_text = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0">
      <channel>
        <item>
          <title>Old Item</title>
          <link>https://example.com/old</link>
          <pubDate>Mon, 01 Jan 2024 10:00:00 GMT</pubDate>
        </item>
        <item>
          <title>Recent Item</title>
          <link>https://example.com/recent</link>
          <pubDate>Thu, 09 Jan 2026 08:00:00 GMT</pubDate>
        </item>
      </channel>
    </rss>
    """
    now = datetime(2026, 1, 9, 12, 0, 0)
    lines, ok = tools._parse_rss_items(xml_text, limit=5, max_age_days=2, now=now)
    assert ok is True
    assert any("Recent Item" in line for line in lines)
    assert all("Old Item" not in line for line in lines)
