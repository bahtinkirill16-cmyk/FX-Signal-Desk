"""Offline regression tests, no network or access to configured recipients."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from storyline.agent import deliver, digest, news_risk, scan, window
from storyline.feeds import Event, headlines, separate, stamp
from storyline.model import HOUR, Bar, outcome, ready, swing

T = stamp("2026-12-28T11:00:00Z")


def fixture():
    x = [Bar(T - (25 - i) * HOUR, 95, 99, 94, 97) for i in range(24)]
    x[10] = Bar(x[10].t, 98, 125, 94, 110)
    x[-4:] = [Bar(b.t, 102, 105, 100, 103) for b in x[-4:]]
    x.append(Bar(T - HOUR, 100, 104, 99, 102))
    return x, Bar(T, 102, 103, 101, 102)


class TestDesk(unittest.TestCase):
    def setUp(self):
        self.x, self.forming = fixture()
        self.plan = swing("XAUUSD", self.x, 24)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "state.json"

    def test_long_no_future(self):
        p = self.plan
        self.assertEqual(p.side, 1)
        self.assertLess(p.stop, p.entry)
        self.assertTrue(p.entry < p.target <= p.b)
        self.assertEqual(p, swing("XAUUSD", self.x + [self.forming], 24))

    def test_short(self):
        inv = [Bar(b.t, 220 - b.o, 220 - b.l, 220 - b.h, 220 - b.c) for b in self.x]
        p = swing("XAUUSD", inv, 24)
        self.assertEqual(p.side, -1)
        self.assertTrue(p.b <= p.target < p.entry < p.stop)

    def test_bad_candles(self):
        with self.assertRaises(ValueError):
            Bar(T, 100, 99, 97, 98)
        with self.assertRaises(ValueError):
            Bar(T, 1, float("nan"), 1, 1)
        with self.assertRaises(ValueError):
            separate(self.x + self.x, T)
        with self.assertRaises(ValueError):
            separate(self.x + [Bar(T + HOUR, 1, 1, 1, 1)], T)

    def test_forming_is_not_a_signal(self):
        bars, forming = separate(self.x + [self.forming], T)
        self.assertEqual(bars, self.x)
        self.assertEqual(forming, self.forming)
        self.assertFalse(ready(self.plan, T - 1, forming))
        self.assertTrue(ready(self.plan, T + 600, forming))
        self.assertFalse(ready(self.plan, T + HOUR - 60, forming))
        self.assertFalse(ready(self.plan, T + 60, None))
        self.assertFalse(ready(self.plan, T + 60, Bar(T, 102, 140, 100, 102)))

    def test_calendar(self):
        self.assertTrue(news_risk(self.plan, None))
        self.assertFalse(news_risk(self.plan, []))
        self.assertTrue(news_risk(self.plan, [Event(T + 5000, "USD", "CPI", "high")]))
        self.assertFalse(news_risk(self.plan, [Event(T + 5000, "EUR", "CPI", "high")]))
        self.assertFalse(news_risk(self.plan, [Event(T + 5500, "USD", "NFP", "high")]))
        self.assertTrue(news_risk(self.plan, [Event(T + 7200, "USD", "FOMC", "high", exact=False)]))

    def test_outcome(self):
        self.assertIsNone(outcome(self.plan, [self.forming]))
        self.assertEqual(outcome(self.plan, [self.forming, Bar(T + HOUR, 102, 130, 80, 102)])[0], "SL")
        self.assertEqual(outcome(self.plan, [self.forming, Bar(T + HOUR, 102, 130, 100, 110)])[0], "TP")
        self.assertEqual(
            outcome(self.plan, [self.forming, Bar(T + HOUR, 106, 108, 100, 107)])[0], "cancel"
        )
        self.assertEqual(outcome(self.plan, [Bar(T, 102, 130, 100, 102)])[0], "cancel")
        self.assertEqual(
            outcome(self.plan, [self.forming, Bar(T + 2 * HOUR, 102, 105, 101, 104)])[0], "cancel"
        )

    def test_private_only(self):
        with (
            patch.dict(os.environ, TELEGRAM_CHAT_ID="-1001", TELEGRAM_BOT_TOKEN="test"),
            patch("storyline.agent.urlopen") as mock,
        ):
            with self.assertRaises(RuntimeError):
                deliver("never send")
            mock.assert_not_called()

    def test_redact_and_require_confirmation(self):
        with (
            patch.dict(os.environ, TELEGRAM_CHAT_ID="123", TELEGRAM_BOT_TOKEN="redacted"),
            patch("storyline.agent.urlopen") as mock,
        ):
            mock.side_effect = OSError("redacted")
            with self.assertRaises(RuntimeError) as err:
                deliver("hello")
            self.assertNotIn("redacted", str(err.exception))
            mock.side_effect = None
            mock.return_value.__enter__.return_value.read.return_value = b'{"ok":false}'
            with self.assertRaises(RuntimeError):
                deliver("hello")

    def test_scan_once_and_report_outcome(self):
        messages = []
        data = {"XAUUSD": (self.x, self.forming), "calendar": ([], "demo")}

        def run(ts):
            return scan(
                True,
                False,
                clock=lambda: ts,
                collector=lambda *a: (data, []),
                sender=messages.append,
                path=self.path,
            )

        self.assertEqual(run(T + 60), 2)
        self.assertEqual(run(T + 120), 0)
        self.assertIn("LONG", messages[0])
        self.assertIn("Обзор", messages[1])
        data["XAUUSD"] = (self.x + [self.forming, Bar(T + HOUR, 102, 130, 90, 102)], None)
        run(T + 2 * HOUR + 30)
        run(T + 2 * HOUR + 60)
        self.assertEqual(sum("итог сценария" in x for x in messages), 1)
        self.assertEqual(json.loads(self.path.read_text())["pending"], {})

    def test_error_not_marked_sent(self):
        data = {"XAUUSD": (self.x, self.forming), "calendar": ([], "demo")}

        def fail(text):
            raise RuntimeError("offline")

        with self.assertRaises(RuntimeError):
            scan(
                True, clock=lambda: T + 100, collector=lambda *a: (data, []), sender=fail, path=self.path
            )
        self.assertFalse(self.path.exists())

    def test_missing_calendar_disables_setup(self):
        messages = []
        with self.assertRaises(RuntimeError):
            scan(
                True,
                clock=lambda: T + 200,
                collector=lambda *a: ({"XAUUSD": (self.x, self.forming)}, ["calendar"]),
                sender=messages.append,
                path=self.path,
            )
        self.assertFalse(any("LONG" in text for text in messages))

    def test_time_and_markup(self):
        self.assertIsNone(window(stamp("2026-12-28T04:59:00Z")))
        self.assertEqual(window(stamp("2026-12-28T05:00:00Z")), "brief-20261228-8")
        text, _ = digest(T, {"calendar": ([Event(T + 10, "USD", "<&", "high")], "test")}, [], {})
        self.assertIn("&lt;&amp;", text)

    def test_subject_feed_and_safe_links(self):
        items = [
            ("DAX Aktien Monday", "https://news.google.com/market"),
            ("Other story", "https://news.google.com/other"),
            ("DAX Aktien Tuesday", "https://news.google.com.example.org/test"),
        ]
        xml = (
            "<rss><channel>"
            + "".join(
                f"<item><title>{title}</title><link>{url}</link><pubDate>Mon, 28 Dec 2026 10:00:00 GMT</pubDate></item>"
                for title, url in items
            )
            + "</channel></rss>"
        )
        with patch("storyline.feeds.fetch", return_value=xml.encode()):
            result = headlines("Индекс DAX", T)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0][2], items[0][0])
        msg, _ = digest(T, {"Индекс DAX": result}, ["FXStreet"], {})
        self.assertIn("DAX Aktien Monday", msg)
        self.assertIn("Недоступны · FXStreet", msg)

    def test_deploy_with_cached_launch_does_not_repeat(self):
        sent = []
        data = {"XAUUSD": (self.x, None), "calendar": ([], "demo")}
        for _ in range(2):
            scan(
                True,
                True,
                clock=lambda: T - 9 * HOUR,
                collector=lambda *a: (data, []),
                sender=sent.append,
                path=self.path,
            )
        self.assertEqual(len(sent), 1)
        self.assertIn("Агент запущен", sent[0])

    def test_economic_notice_once(self):
        messages = []
        calendar = [Event(T + 600, "USD", "CPI", "high")]
        data = {"XAUUSD": (self.x, self.forming), "calendar": (calendar, "demo")}
        for s in (60, 120, 700, 800):
            if s == 700:
                calendar[0] = Event(T + 600, "USD", "CPI", "high", actual="2%")
            scan(
                True,
                clock=lambda: T + s,
                collector=lambda *a: (data, []),
                sender=messages.append,
                path=self.path,
            )
        self.assertEqual(sum("Важные события" in msg for msg in messages), 1)
        self.assertEqual(sum("Вышли данные" in msg for msg in messages), 1)
        self.assertFalse(any("LONG" in msg for msg in messages))
