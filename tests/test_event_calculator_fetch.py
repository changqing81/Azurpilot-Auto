"""活动计算器取数逻辑测试：双源回退与风控冷却。"""

import unittest
from unittest.mock import Mock, patch

import requests

from module.webui import event_calculator as ec


def _http_error(status: int) -> requests.HTTPError:
    response = Mock()
    response.status_code = status
    return requests.HTTPError(f"{status} Server Error", response=response)


class TestFetchWikiText(unittest.TestCase):
    def test_raw_failure_falls_back_to_api(self):
        api_payload = {"parse": {"wikitext": "当前活动：[[某活动]]\n{|id=\"ECALC\"\n|A1||30||\n|}"}}
        ok = Mock()
        ok.raise_for_status.return_value = None
        ok.json.return_value = api_payload
        session = Mock()
        session.trust_env = True

        with patch.object(ec.requests, "Session", return_value=session), \
                patch.object(ec, "WIKI_API_URL", "https://api"):
            session.get.side_effect = [_http_error(567), ok]
            text, url = ec._fetch_wiki_text()

        self.assertEqual(url, "https://api")
        self.assertIn("某活动", text)
        self.assertEqual(session.get.call_count, 2)

    def test_both_sources_failed_reports_status(self):
        session = Mock()
        session.get.side_effect = _http_error(567)
        with patch.object(ec.requests, "Session", return_value=session):
            with self.assertRaises(RuntimeError) as ctx:
                ec._fetch_wiki_text()

        message = str(ctx.exception)
        self.assertIn("567", message)
        self.assertIn("action=raw", message)
        self.assertIn("api.php", message)

    def test_wiki_request_bypasses_system_proxy(self):
        """系统代理（Steam++ 等）会用自签证书解 HTTPS，requests 校验失败 →
        永远拿不到新活动数据、只剩旧缓存。Wiki 请求必须走独立 Session
        且 trust_env=False（直连，不信系统代理）。"""
        ok = Mock()
        ok.raise_for_status.return_value = None
        ok.text = "当前活动：[[某活动]]"
        session = Mock()
        session.trust_env = True
        session.get.return_value = ok

        with patch.object(ec.requests, "Session", return_value=session):
            text, _ = ec._fetch_wiki_text()

        self.assertIn("某活动", text)
        self.assertIs(session.trust_env, False)
        session.get.assert_called_once()
        session.close.assert_called_once()


class TestCacheExpiry(unittest.TestCase):
    SAMPLE = (
        "当前活动：[[新活动专题|新活动]]\n"
        "{|id=\"ECALCTime\"\n|-\n||2099/01/01||\n|}\n"
        "{|id=\"ECALCPt\"\n!项目||单价||个数\n|-\n|新道具||10||1\n|}\n"
        "{|id=\"ECALC\"\n!如果只打X||每次拿Y||还要打Z\n|-\n|A1||30||\n|}\n"
    )

    def setUp(self):
        ec._failure_state["at"] = 0.0
        ec._failure_state["message"] = ""

    def tearDown(self):
        ec._failure_state["at"] = 0.0
        ec._failure_state["message"] = ""

    @staticmethod
    def _cache(end_date: str) -> dict:
        return {
            "cache_version": ec.CACHE_VERSION,
            "event_name": "旧活动",
            "end_date": end_date,
            "shop_items": [{"name": "旧道具", "price": 10, "quantity": 1}],
            "stages": [{"name": "A1", "points": 30}],
            "daily": [],
            "extra": [],
            "shop_total": 10,
            "updated_at": "2026-11-25 13:13:42",
        }

    def test_ended_cache_triggers_network_refresh_without_force(self):
        """缓存里的活动已经结束 → 即使没点刷新也应自动尝试拉新。"""
        with patch.object(ec, "_read_cache", return_value=self._cache("2020-01-01")), \
                patch.object(ec, "_fetch_wiki_text", return_value=(self.SAMPLE, "https://wiki")) as get, \
                patch.object(ec, "_write_cache") as write:
            result = ec.load_event_calculator(force_refresh=False)

        get.assert_called_once()
        write.assert_called_once()
        self.assertEqual(result["event_name"], "新活动")
        self.assertFalse(result["from_cache"])

    def test_active_cache_skips_network(self):
        with patch.object(ec, "_read_cache", return_value=self._cache("2099-01-01")), \
                patch.object(ec, "_fetch_wiki_text") as get:
            result = ec.load_event_calculator(force_refresh=False)

        get.assert_not_called()
        self.assertTrue(result["from_cache"])
        self.assertEqual(result["event_name"], "旧活动")

    def test_ended_cache_falls_back_when_fetch_fails(self):
        with patch.object(ec, "_read_cache", return_value=self._cache("2020-01-01")), \
                patch.object(ec, "_fetch_wiki_text", side_effect=RuntimeError("boom")), \
                patch.object(ec, "_write_cache"):
            result = ec.load_event_calculator(force_refresh=False)

        self.assertTrue(result["from_cache"])
        self.assertEqual(result["event_name"], "旧活动")
        self.assertIn("boom", result["error"])


class TestFetchCooldown(unittest.TestCase):
    def setUp(self):
        ec._failure_state["at"] = 0.0
        ec._failure_state["message"] = ""

    def tearDown(self):
        ec._failure_state["at"] = 0.0
        ec._failure_state["message"] = ""

    def test_cooldown_skips_network(self):
        ec._record_fetch_failure("Wiki 请求失败（action=raw 返回 HTTP 567）")

        with patch.object(ec, "_read_cache", return_value={}), \
                patch.object(ec.requests, "get") as get:
            result = ec.load_event_calculator(force_refresh=True)

        get.assert_not_called()
        self.assertFalse(result["from_cache"])
        self.assertIn("秒后再试", result["error"])

    def test_cooldown_falls_back_to_cache_when_available(self):
        ec._record_fetch_failure("Wiki 请求失败（action=raw 返回 HTTP 567）")
        cached = {
            "cache_version": ec.CACHE_VERSION,
            "event_name": "缓存活动",
            "shop_items": [{"name": "x", "price": 1, "quantity": 1}],
        }

        with patch.object(ec, "_read_cache", return_value=cached), \
                patch.object(ec.requests, "get") as get:
            result = ec.load_event_calculator(force_refresh=True)

        get.assert_not_called()
        self.assertTrue(result["from_cache"])
        self.assertEqual(result["event_name"], "缓存活动")
        self.assertIn("567", result["error"])


if __name__ == "__main__":
    unittest.main()
