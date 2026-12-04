from __future__ import annotations

import json
import tempfile
import unittest
import urllib.error
from datetime import date, datetime, time, timezone
from email.message import Message
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

import eventernote_ics as en


class HtmlAndEventParsingTests(unittest.TestCase):
    def test_parse_actor_page_full_and_midnight_and_all_day(self) -> None:
        html = """
        <html><body>
        <ul class="breadcrumb">
          <li><a href="/">TOP</a></li>
          <li><a href="/actors/55045">渡瀬結月</a></li>
        </ul>
        <div class="gb_event_list clearfix">
          <ul>
            <li class=item>
              <div class="date"><p>2026-12-04 (金)</p></div>
              <div class="event">
                <h4><a href="/events/485639">EVANESCENCE 2026 JAPAN</a></h4>
                <div class="place"><a href="/places/3889">Zepp Osaka Bayside</a></div>
                <div class="place"><span>開場 18:00 開演 19:00 終演 21:00</span></div>
                <div class="actor"><ul><li><a href="/actors/a/1">Ave Mujica</a></li><li><a href="/actors/b/2">渡瀬結月</a></li></ul></div>
              </div>
            </li>
            <li>
              <div class="date"><p>2026-12-05 (土)</p></div>
              <div class="event">
                <h4><a href="/events/500001">深夜ラジオ公開収録</a></h4>
                <div class="place"><span class="badge">NEW</span><span>開場 24:00 開演 24:30 終演 26:00</span></div>
              </div>
            </li>
            <li>
              <div class="date"><p>2026-12-06 (日)</p></div>
              <div class="event">
                <h4><a href="/events/500002">時間未定イベント</a></h4>
              </div>
            </li>
          </ul>
        </div>
        </body></html>
        """
        events = en.parse_actor_page(html, strict_layout=True)
        self.assertEqual(len(events), 3)

        e0 = events[0]
        self.assertEqual(e0.id, "485639")
        self.assertEqual(e0.day, date(2026, 12, 4))
        self.assertEqual(e0.venue, "Zepp Osaka Bayside")
        self.assertEqual(e0.place_id, "3889")
        self.assertEqual(e0.open_time, en.ClockTime(18, 0))
        self.assertEqual(e0.start_time, en.ClockTime(19, 0))
        self.assertEqual(e0.end_time, en.ClockTime(21, 0))
        self.assertEqual(e0.performers, ["Ave Mujica", "渡瀬結月"])

        e1 = events[1]
        self.assertEqual(e1.open_time, en.ClockTime(24, 0))
        self.assertEqual(e1.start_time, en.ClockTime(24, 30))
        self.assertEqual(e1.end_time, en.ClockTime(26, 0))

        e2 = events[2]
        self.assertIsNone(e2.start_time)
        self.assertEqual(e2.venue, "")

    def test_empty_valid_actor_page_returns_empty_list(self) -> None:
        html = """
        <html><body>
        <ul class="breadcrumb"><li><a href="/actors/12345">新人声優</a></li></ul>
        <div class="gb_event_list"><ul></ul></div>
        </body></html>
        """
        self.assertEqual(en.parse_actor_page(html, strict_layout=True), [])

    def test_broken_page_raises_layout_changed(self) -> None:
        html = "<html><body><h1>503 Service Maintenance</h1></body></html>"
        with self.assertRaises(en.LayoutChangedError):
            en.parse_actor_page(html, strict_layout=True)


class OfficialLinksTests(unittest.TestCase):
    def test_website_prioritized_over_x_and_twitter_fallback(self) -> None:
        html = """
        <table>
          <tr>
            <td>関連リンク</td>
            <td>
              <a href="https://www.eventernote.com/events/123">self</a>
              <a href="https://x.com/anisama/status/12345">X</a>
              <a href="https://anisama.tv/2027/fukuoka/">Official</a>
              <a href="https://twitter.com/anisama/status/999">Twitter</a>
              <a href="mailto:test@example.com">Mail</a>
            </td>
          </tr>
        </table>
        """
        self.assertEqual(
            en.parse_official_links(html),
            ["https://anisama.tv/2027/fukuoka/", "https://x.com/anisama/status/12345"],
        )

    def test_two_official_websites_exclude_social_fallback(self) -> None:
        links = [
            "https://x.com/official/status/1",
            "https://example.jp/event",
            "https://tickets.example.jp/buy",
            "https://sub.eventernote.com/foo",
            "https://not-eventernote.com/ok",
        ]
        self.assertEqual(
            en._prioritize_links(links),
            ["https://example.jp/event", "https://tickets.example.jp/buy"],
        )

    def test_only_x_link_is_kept_as_fallback(self) -> None:
        links = ["https://x.com/event/status/1", "https://x.com/event/status/1"]
        self.assertEqual(en._prioritize_links(links), ["https://x.com/event/status/1"])

    def test_populate_official_links_does_not_cache_failures_and_respects_empty_ttl(self) -> None:
        today = date(2026, 12, 4)
        e_fail = en.Event(id="1", title="Fail", day=today, url="https://www.eventernote.com/events/1")
        e_empty_fresh = en.Event(id="2", title="FreshEmpty", day=today, url="https://www.eventernote.com/events/2")
        e_empty_stale = en.Event(id="3", title="StaleEmpty", day=today, url="https://www.eventernote.com/events/3")
        e_reorder = en.Event(id="4", title="Reorder", day=today, url="https://www.eventernote.com/events/4")

        cache: dict = {
            "2": {"links": [], "checked_at": "2026-12-03"},  # 1 day old -> fresh
            "3": {"links": [], "checked_at": "2026-11-30"},  # 4 days old -> stale
            "4": ["https://x.com/foo/status/1", "https://official.example.jp/"],
        }
        called: list[str] = []

        def fake_fetch(eid: str) -> list[str]:
            called.append(eid)
            if eid == "1":
                raise RuntimeError("timeout")
            if eid == "3":
                return ["https://new-official.example.jp/"]
            return []

        fetched = en.populate_official_links(
            [e_fail, e_empty_fresh, e_empty_stale, e_reorder],
            cache,
            today,
            fetch_links=fake_fetch,
        )
        self.assertEqual(called, ["1", "3"])
        self.assertEqual(fetched, 1)
        self.assertNotIn("1", cache)
        self.assertEqual(e_empty_fresh.official_links, [])
        self.assertEqual(e_empty_stale.official_links, ["https://new-official.example.jp/"])
        self.assertEqual(cache["3"], ["https://new-official.example.jp/"])
        self.assertEqual(
            e_reorder.official_links,
            ["https://official.example.jp/", "https://x.com/foo/status/1"],
        )


class TimezoneTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tz_table = en.load_timezones()

    def test_parse_place_info_uses_breadcrumb_not_footer(self) -> None:
        jp_html = """
        <ul class="breadcrumb">
          <li><a href="/">TOP</a></li>
          <li><a href="/places/tokyo">東京都の会場一覧</a></li>
        </ul>
        <table><tr><td>所在地</td><td>〒100-0001 東京都千代田区</td></tr></table>
        <footer><a href="/places/overseas">海外の会場一覧</a></footer>
        """
        self.assertEqual(
            en.parse_place_info(jp_html),
            {"address": "〒100-0001 東京都千代田区", "overseas": False},
        )

        overseas_html = """
        <ul class="breadcrumb">
          <li><a href="/">TOP</a></li>
          <li><a href="/places/overseas">海外の会場一覧</a></li>
        </ul>
        <table><tr><td>所在地</td><td>04399 서울특별시 용산구 이태원로 294</td></tr></table>
        """
        self.assertEqual(
            en.parse_place_info(overseas_html),
            {"address": "04399 서울특별시 용산구 이태원로 294", "overseas": True},
        )

    def test_resolve_timezone_korean_address_without_english_title(self) -> None:
        ev = en.Event(
            id="100",
            title="ファンミーティング 2027",
            day=date(2027, 1, 24),
            url="https://www.eventernote.com/events/100",
            venue="BLUE SQUARE",
            place_id="25899",
        )
        cache = {"25899": {"address": "04399 서울특별시 용산구 이태원로 294", "overseas": True}}
        en.resolve_timezone(ev, self.tz_table, cache)
        self.assertEqual(ev.tz_name, "Asia/Seoul")
        self.assertEqual(ev.tz_note, "")

    def test_resolve_timezone_prefers_address_over_title(self) -> None:
        ev = en.Event(
            id="101",
            title="Asia Tour (After Seoul) Final",
            day=date(2027, 2, 1),
            url="https://www.eventernote.com/events/101",
            venue="AsiaWorld-Expo",
            place_id="13925",
        )
        cache = {"13925": {"address": "Lantau Hong Kong", "overseas": True}}
        en.resolve_timezone(ev, self.tz_table, cache)
        self.assertEqual(ev.tz_name, "Asia/Hong_Kong")

    def test_resolve_timezone_us_state_zip_and_no_cache_on_failure(self) -> None:
        ev_us = en.Event(
            id="102",
            title="Anime Concert",
            day=date(2026, 9, 26),
            url="https://www.eventernote.com/events/102",
            venue="The Wiltern",
            place_id="6794",
        )
        cache = {"6794": {"address": "3790 Wilshire Blvd, CA 90010", "overseas": True}}
        en.resolve_timezone(ev_us, self.tz_table, cache)
        self.assertEqual(ev_us.tz_name, "America/Los_Angeles")

        ev_fail = en.Event(
            id="103",
            title="Unknown Venue",
            day=date(2026, 10, 1),
            url="https://www.eventernote.com/events/103",
            place_id="99999",
        )
        cache2: dict = {}

        def failing_fetch(_pid: str) -> dict:
            raise RuntimeError("502 Bad Gateway")

        en.resolve_timezone(ev_fail, self.tz_table, cache2, fetch_place=failing_fetch)
        self.assertEqual(ev_fail.tz_name, "Asia/Tokyo")
        self.assertNotIn("99999", cache2)


class GroupFormattingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = en.load_groups()

    def test_cross_franchise_event_does_not_suppress_overall_group(self) -> None:
        performers = [
            "アイドルマスターシャイニーカラーズ",
            "関根瞳",
            "近藤玲奈",
            "Ave Mujica",
            "渡瀬結月",
        ]
        lines = en.build_performer_lines(performers, self.registry)
        self.assertEqual(
            lines,
            [
                "・アイドルマスターシャイニーカラーズ（関根瞳、近藤玲奈）",
                "・Ave Mujica（渡瀬結月）",
            ],
        )

    def test_same_franchise_subunit_suppresses_overall_group(self) -> None:
        performers = [
            "アイドルマスターシャイニーカラーズ",
            "illumination STARS",
            "関根瞳",
            "礒部花凜",
        ]
        lines = en.build_performer_lines(performers, self.registry)
        self.assertEqual(
            lines,
            [
                "・illumination STARS（関根瞳）",
                "・礒部花凜",
            ],
        )

    def test_duplicate_cv_for_twin_characters_no_duplication(self) -> None:
        self.assertEqual(
            en.build_performer_lines(["THE IDOLM@STER", "下田麻美"], self.registry),
            ["・THE IDOLM@STER（下田麻美）"],
        )
        self.assertEqual(
            en.build_performer_lines(["THE IDOLM@STER", "下田麻美", "双海亜美"], self.registry),
            ["・THE IDOLM@STER（双海亜美/下田麻美）"],
        )
        self.assertEqual(
            en.build_performer_lines(["THE IDOLM@STER", "下田麻美", "双海亜美", "双海真美"], self.registry),
            ["・THE IDOLM@STER（双海亜美/下田麻美、双海真美/下田麻美）"],
        )

    def test_individuals_deduped_by_normalized_name(self) -> None:
        lines = en.build_performer_lines(["川村 玲奈", "川村玲奈", "湊みや"], self.registry)
        self.assertEqual(lines, ["・川村 玲奈、湊みや"])


class IcsAndTimeFormattingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = en.load_groups()

    def test_midnight_and_late_night_description_formatting(self) -> None:
        # 23:00..00:30 JST -> end is next day 00:30 JST = same day 23:30 BJT (not 前日!)
        e_cross = en.Event(
            id="200",
            title="深夜ライブ",
            day=date(2026, 12, 4),
            url="https://www.eventernote.com/events/200",
            start_time=time(23, 0),
            end_time=time(0, 30),
        )
        desc = en.build_description(e_cross, self.registry)
        self.assertIn("开演 J23:00（B22:00）", desc)
        self.assertIn("终演 J00:30（B23:30）", desc)
        self.assertNotIn("前日", desc)

        # 23:00..01:30 JST -> end is next day 01:30 JST = next day 00:30 BJT -> 次日
        e_next = en.Event(
            id="201",
            title="オールナイト",
            day=date(2026, 12, 4),
            url="https://www.eventernote.com/events/201",
            start_time=time(23, 0),
            end_time=time(1, 30),
        )
        self.assertIn("终演 J01:30（B次日00:30）", en.build_description(e_next, self.registry))

        # 00:30 JST start -> B前日23:30
        e_early = en.Event(
            id="202",
            title="早朝",
            day=date(2026, 12, 4),
            url="https://www.eventernote.com/events/202",
            start_time=time(0, 30),
        )
        self.assertIn("开演 J00:30（B前日23:30）", en.build_description(e_early, self.registry))

        # 24:30 JST notation -> Dec 5 00:30 JST = Dec 4 23:30 BJT
        e_2430 = en.Event(
            id="203",
            title="24時半開演",
            day=date(2026, 12, 4),
            url="https://www.eventernote.com/events/203",
            start_time=en.ClockTime(24, 30),
            end_time=en.ClockTime(26, 0),
        )
        desc_2430 = en.build_description(e_2430, self.registry)
        self.assertIn("开演 J24:30（B23:30）", desc_2430)
        self.assertIn("终演 J26:00（B次日01:00）", desc_2430)

        ics = en.build_ics([e_2430], self.registry, datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc))
        self.assertIn("DTSTART;TZID=Asia/Tokyo:20261205T003000\r\n", ics)
        self.assertIn("DTEND;TZID=Asia/Tokyo:20261205T020000\r\n", ics)

    def test_overseas_event_written_as_utc_with_dst_and_rfc5545_folding(self) -> None:
        la_summer = en.Event(
            id="300",
            title="LA Summer Live",
            day=date(2026, 9, 26),
            url="https://www.eventernote.com/events/300",
            tz_name="America/Los_Angeles",
            start_time=time(20, 0),
            end_time=time(22, 0),
        )
        la_winter = en.Event(
            id="301",
            title="LA Winter Live",
            day=date(2026, 12, 10),
            url="https://www.eventernote.com/events/301",
            tz_name="America/Los_Angeles",
            start_time=time(20, 0),
            end_time=time(22, 0),
        )
        ics = en.build_ics([la_summer, la_winter], self.registry, datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc))
        # PDT = UTC-7 -> 20:00 = next day 03:00Z
        self.assertIn("DTSTART:20260927T030000Z\r\n", ics)
        self.assertIn("DTEND:20260927T050000Z\r\n", ics)
        # PST = UTC-8 -> 20:00 = next day 04:00Z
        self.assertIn("DTSTART:20261211T040000Z\r\n", ics)
        self.assertIn("DTEND:20261211T060000Z\r\n", ics)
        self.assertNotIn("TZID=America/Los_Angeles", ics)
        self.assertIn("REFRESH-INTERVAL;VALUE=DURATION:PT12H\r\n", ics)
        self.assertIn("X-PUBLISHED-TTL:PT12H\r\n", ics)

        # Verify every line <= 75 UTF-8 octets and CRLF terminated
        raw = ics.encode("utf-8")
        self.assertEqual(raw.count(b"\r\n"), raw.count(b"\n"))
        for line in raw.splitlines():
            self.assertLessEqual(len(line), 75)

    def test_dtstamp_preserved_for_unchanged_events(self) -> None:
        e1 = en.Event(id="401", title="Same", day=date(2026, 12, 10), url="https://www.eventernote.com/events/401")
        e2 = en.Event(id="402", title="WillChange", day=date(2026, 12, 11), url="https://www.eventernote.com/events/402")
        t1 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
        t2 = datetime(2026, 12, 2, 0, 0, tzinfo=timezone.utc)

        ics1 = en.build_ics([e1, e2], self.registry, t1)
        # Identical events -> byte-for-byte identical output
        ics_same = en.build_ics([e1, e2], self.registry, t2, existing_ics=ics1)
        self.assertEqual(ics_same, ics1)

        # Modify only e2 -> e1 keeps t1 DTSTAMP, e2 gets t2 DTSTAMP
        e2_mod = en.Event(id="402", title="Changed!", day=date(2026, 12, 11), url="https://www.eventernote.com/events/402")
        ics_mod = en.build_ics([e1, e2_mod], self.registry, t2, existing_ics=ics1)
        self.assertIn("UID:eventernote-401@eventernote-ics\r\nDTSTAMP:20261201T000000Z\r\n", ics_mod)
        self.assertIn("UID:eventernote-402@eventernote-ics\r\nDTSTAMP:20261202T000000Z\r\n", ics_mod)

    def test_ics_escape_handles_bare_cr(self) -> None:
        self.assertEqual(en.ics_escape("a\rb\r\nc\nd;e,f\\g"), r"a\nb\nc\nd\;e\,f\\g")


class SnapshotFallbackAndHttpTests(unittest.TestCase):
    def test_single_actor_failure_uses_snapshot_and_prunes_removed_actors(self) -> None:
        now = datetime(2026, 12, 4, 12, 0, tzinfo=ZoneInfo("Asia/Tokyo"))
        cutoff = date(2026, 11, 27)
        targets = [("ActorA", "1"), ("ActorB", "2")]
        old_cache = {
            "2": {
                "name": "ActorB",
                "updated_at": "2026-12-03T20:00:00Z",
                "events": [
                    en.Event(id="900", title="KeptCached", day=date(2026, 12, 1), url="https://www.eventernote.com/events/900").to_cache_dict(),
                    en.Event(id="899", title="ExpiredCached", day=date(2026, 11, 20), url="https://www.eventernote.com/events/899").to_cache_dict(),
                ],
            },
            "999": {"name": "RemovedActor", "updated_at": "2026-12-01T00:00:00Z", "events": []},
        }

        def fake_collect(label: str, actor_id: str, _cutoff: date, **_kwargs: object) -> list[en.Event]:
            if actor_id == "1":
                return [
                    en.Event(id="910", title="FreshB", day=date(2026, 12, 10), url="https://www.eventernote.com/events/910"),
                    en.Event(id="905", title="FreshA", day=date(2026, 12, 10), url="https://www.eventernote.com/events/905"),
                ]
            raise RuntimeError("network error")

        events, new_cache, failed = en.collect_all_targets(
            targets, cutoff, now, old_cache, collect_fn=fake_collect
        )
        self.assertEqual(failed, 1)
        # Sorted deterministically by (day, start_time, int(id))
        self.assertEqual([e.id for e in events], ["900", "905", "910"])
        self.assertIn("1", new_cache)
        self.assertIn("2", new_cache)
        self.assertNotIn("999", new_cache)

    def test_all_actors_failing_raises(self) -> None:
        now = datetime(2026, 12, 4, 12, 0, tzinfo=ZoneInfo("Asia/Tokyo"))
        targets = [("ActorA", "1")]

        def always_fail(*_args: object, **_kwargs: object) -> list[en.Event]:
            raise RuntimeError("down")

        with self.assertRaises(RuntimeError):
            en.collect_all_targets(targets, date(2026, 11, 27), now, {}, collect_fn=always_fail)

    def test_http_client_does_not_retry_404_but_retries_503(self) -> None:
        client = en.HttpClient(delay=0.0, retries=3)

        def raise_404(*_args: object, **_kwargs: object) -> None:
            raise urllib.error.HTTPError("https://example.com", 404, "Not Found", Message(), None)

        with mock.patch("urllib.request.urlopen", side_effect=raise_404) as m_open, mock.patch("time.sleep"):
            with self.assertRaises(RuntimeError):
                client.get("https://example.com/missing")
            self.assertEqual(m_open.call_count, 1)

        class _FakeResp:
            headers = Message()

            def read(self) -> bytes:
                return b"ok"

            def __enter__(self) -> _FakeResp:
                return self

            def __exit__(self, *_exc: object) -> None:
                return None

        attempts = [
            urllib.error.HTTPError("https://example.com", 503, "Unavailable", Message(), None),
            _FakeResp(),
        ]
        with mock.patch("urllib.request.urlopen", side_effect=attempts) as m_open, mock.patch("time.sleep"):
            self.assertEqual(client.get("https://example.com/flaky"), "ok")
            self.assertEqual(m_open.call_count, 2)


class ConfigValidationTests(unittest.TestCase):
    def test_repo_configs_are_valid(self) -> None:
        targets, registry, tz_table = en.validate_configs()
        self.assertGreater(len(targets), 0)
        self.assertGreater(len(registry.groups), 0)
        self.assertIn("cities", tz_table)

    def test_invalid_configs_raise_config_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            bad_targets = root / "targets.json"
            bad_targets.write_text('[{"name": "Test", "id": "abc"}]', encoding="utf-8")
            with self.assertRaises(en.ConfigError):
                en.load_targets(bad_targets)

            bad_tz = root / "timezones.json"
            bad_tz.write_text('{"cities": {"Mars": "Mars/Olympus"}}', encoding="utf-8")
            with self.assertRaises(en.ConfigError):
                en.load_timezones(bad_tz)

            bad_groups = root / "groups.json"
            bad_groups.write_text(
                json.dumps({"overall_subunits": {"Missing": ["Sub"]}, "groups": {"Sub": ["CV"]}}),
                encoding="utf-8",
            )
            with self.assertRaises(en.ConfigError):
                en.load_groups(bad_groups)

    def test_repo_overseas_places_cache_all_resolve(self) -> None:
        tz_table = en.load_timezones()
        places_cache = en.load_cache_json(en.PLACES_CACHE_PATH, {})
        for place_id, info in places_cache.items():
            if not info.get("overseas"):
                continue
            ev = en.Event(
                id="1",
                title="Untitled Event",
                day=date(2027, 1, 1),
                url="https://www.eventernote.com/events/1",
                place_id=place_id,
            )
            en.resolve_timezone(ev, tz_table, places_cache)
            self.assertNotEqual(ev.tz_name, "Asia/Tokyo", f"overseas place {place_id} failed to resolve")
            self.assertEqual(ev.tz_note, "")

    def test_collect_actor_pagination_stops_at_cutoff(self) -> None:
        pages_fetched: list[str] = []

        def fake_fetch(url: str) -> str:
            pages_fetched.append(url)
            if "page=1" in url:
                return """
                <div class="gb_event_list"><ul>
                  <li><div class="date"><p>2026-12-10</p></div><div class="event"><h4><a href="/events/10">Future</a></h4></div></li>
                  <li><div class="date"><p>2026-11-30</p></div><div class="event"><h4><a href="/events/11">RecentPast</a></h4></div></li>
                </ul></div>
                """
            return """
            <div class="gb_event_list"><ul>
              <li><div class="date"><p>2026-11-28</p></div><div class="event"><h4><a href="/events/12">EdgePast</a></h4></div></li>
              <li><div class="date"><p>2026-11-20</p></div><div class="event"><h4><a href="/events/13">TooOld</a></h4></div></li>
            </ul></div>
            """

        kept = en.collect_actor("TestActor", "123", date(2026, 11, 27), max_pages=5, fetch=fake_fetch)
        self.assertEqual(len(pages_fetched), 2)
        self.assertEqual([e.id for e in kept], ["10", "11", "12"])


if __name__ == "__main__":
    unittest.main()
