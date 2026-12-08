"""工具页「启动」必须只启动工具任务，不许拉起整套调度器。

背景（长卿 2026-12-07）：新 UI「工具 → 半自动点击」点启动，起的是老的 alas
调度循环，半自动直接被全自动接管。根因在两处：

1. 前端 pages/tool/task.tsx 只 POST 空 body，func=None；
2. 后端 start_scheduler 拿到 None 就交给 ProcessManager.start(None)，
   process_manager.py:171-172 回落 get_config_mod() = "alas" → 整套调度。

老 UI 的做法（app_overview.py:536）是把任务名当 func 传进去：
`self.alas.start(task)`，于是 on_daemon 只跑 alas.daemon()。

这里锁住四件事：
1. 传了工具任务名时，func 必须原样透传给 ProcessManager.start；
2. 不传 func 时仍是旧行为（None，拉起调度循环）；
3. worker 已存活时不静默 no-op，明确报「先停止」；
4. 停止走 stop_by_user（与老 UI 一致，含关游戏收尾）。
"""
import unittest
from unittest.mock import patch

from module.webapi import data


class _FakeManager:
    """记录 start 入参的最小 ProcessManager 替身。"""

    def __init__(self, alive=False):
        self.alive = alive
        self.started = []
        self.stopped_by_user = 0

    def start(self, func=None, ev=None):
        self.started.append(func)

    def stop_by_user(self):
        self.stopped_by_user += 1
        self.alive = False
        return True


class StartSchedulerFuncTests(unittest.TestCase):
    def setUp(self):
        self.pm = _FakeManager()
        patcher = patch(
            "module.webui.process_manager.ProcessManager._processes",
            {"alas": self.pm},
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_tool_task_name_is_passed_through(self):
        """工具页启动 → func 必须是任务名，而不是 None（None 会起整套调度）。"""
        result = data.start_scheduler("alas", "Daemon")
        self.assertTrue(result.get("success"))
        self.assertEqual(self.pm.started, ["Daemon"])

    def test_no_func_keeps_full_scheduler_behaviour(self):
        """总览页启动（func=None）行为不变：交给 ProcessManager 自己回落 alas。"""
        result = data.start_scheduler("alas")
        self.assertTrue(result.get("success"))
        self.assertEqual(self.pm.started, [None])

    def test_alive_worker_reports_instead_of_silent_noop(self):
        """worker 存活时 ProcessManager.start 是 no-op，必须明确报错而不是假成功。"""
        self.pm.alive = True
        result = data.start_scheduler("alas", "Daemon")
        self.assertFalse(result.get("success"))
        self.assertIn("停止", result.get("error", ""))
        self.assertEqual(self.pm.started, [])

    def test_alive_full_scheduler_keeps_old_error(self):
        self.pm.alive = True
        result = data.start_scheduler("alas")
        self.assertFalse(result.get("success"))
        self.assertEqual(result.get("error"), "调度器已在运行")


class StopSchedulerTests(unittest.TestCase):
    def setUp(self):
        self.pm = _FakeManager(alive=True)
        patcher = patch(
            "module.webui.process_manager.ProcessManager._processes",
            {"alas": self.pm},
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_stop_uses_stop_by_user(self):
        """停止必须走 stop_by_user（老 UI 同款），否则跳过关游戏收尾。"""
        data.stop_scheduler("alas")
        self.assertEqual(self.pm.stopped_by_user, 1)

    def test_unknown_instance_is_noop_success(self):
        result = data.stop_scheduler("not-exist")
        self.assertTrue(result.get("success"))


class SingleRunToolDetectionTests(unittest.TestCase):
    def test_known_tools_are_recognised(self):
        for name in ("Daemon", "OpsiDaemon", "EventStory", "BoxDisassemble",
                     "AutoEquip", "Benchmark", "OcrBenchmark",
                     "AzurLaneUncensored", "GameManager", "EmulatorManager",
                     "MeowfficerScore"):
            self.assertTrue(data._is_single_run_tool(name), name)

    def test_none_and_scheduler_are_not_tools(self):
        self.assertFalse(data._is_single_run_tool(None))
        self.assertFalse(data._is_single_run_tool(""))
        self.assertFalse(data._is_single_run_tool("alas"))


if __name__ == "__main__":
    unittest.main()
