"""回归 2026-12-16：维护公告检查点到达时，调度器必须醒来并重新钳科研排程。

事故链路：
1. 聚合接口在公告切换期仍返回上一期已结束的维护（12-10 10:00），
   `query_next_maintain` 把它判成「已经开始」→ 科研没进维护前强制运行；
2. 科研 02:30 被排到 15:29，06:00 检查点到达时选中任务不是 Research，
   旧实现 `_clamp_research_maintain` 第一行 `task.command != 'Research'`
   直接 return False，公告下午恢复了也没人再查。
"""

import unittest
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

from alas import AzurLaneAutoScript
from module.config.config import name_to_function
from module.research.research import RESEARCH_MAINTAIN_LEAD_MINUTES
from tests.test_research_maintain import make_config


NOW = datetime(2026, 12, 16, 2, 30)
MAINTAIN = datetime(2026, 12, 16, 10, 0)
LATE_RESEARCH = datetime(2026, 12, 16, 15, 29, 56)


def make_script(**research):
    config = make_config(Research=research)
    config.data['Research']['Scheduler']['NextRun'] = LATE_RESEARCH
    config.task = name_to_function('Commission')
    config.bind('Commission')
    # 模拟从未选中过 Research 的调度器：bind() 只写不绑定的属性，之前绑定过
    # Research 时留在实例上的旧属性要清掉，才能暴露「读属性回落默认值」的问题
    for name in ('Research_BatchMode', 'Research_MaintainFill'):
        config.__dict__.pop(name, None)
    script = AzurLaneAutoScript.__new__(AzurLaneAutoScript)
    script.config = config
    script.stop_event = None
    return script, config


class TestResearchMaintainClamp(unittest.TestCase):
    def test_non_research_selected_still_clamps_research(self):
        """选中的是 Commission，也要检查并钳制 Research 的 NextRun。"""
        script, config = make_script(BatchMode=True, MaintainFill=True)
        commission_before = config.cross_get('Commission.Scheduler.NextRun')
        task = name_to_function('Commission')
        task.next_run = NOW

        with patch('alas.current_time', return_value=NOW), \
                patch('module.server_maintain.query_next_maintain_cached',
                      autospec=True, return_value=(MAINTAIN, '下次维护', True)):
            changed = script._clamp_research_maintain(task)

        self.assertTrue(changed)
        self.assertEqual(
            config.cross_get('Research.Scheduler.NextRun'),
            MAINTAIN - timedelta(minutes=RESEARCH_MAINTAIN_LEAD_MINUTES))
        # 不能改错任务：被选中的 Commission 排程不变
        self.assertEqual(config.cross_get('Commission.Scheduler.NextRun'), commission_before)

    def test_switch_read_from_data_not_bound_attributes(self):
        """绑定 Commission 后 Research_BatchMode 属性回落到默认值 False。

        开关必须从 data 直接读，否则非 Research 任务选中时永远不生效。
        """
        script, _ = make_script(BatchMode=True, MaintainFill=True)
        self.assertIs(script.config.Research_BatchMode, False)
        self.assertTrue(script._research_maintain_enabled())

    def test_switches_off_disables_check(self):
        for kwargs in ({'BatchMode': False, 'MaintainFill': True},
                       {'BatchMode': True, 'MaintainFill': False},
                       {'BatchMode': False, 'MaintainFill': False}):
            script, config = make_script(**kwargs)
            task = name_to_function('Commission')
            task.next_run = NOW
            with patch('alas.current_time', return_value=NOW), \
                    patch('module.server_maintain.query_next_maintain_cached',
                          autospec=True) as fake_query:
                self.assertFalse(script._clamp_research_maintain(task))
                fake_query.assert_not_called()


class TestWaitUntilWakesAtCheckPoint(unittest.TestCase):
    """长等待（wait_until）里跨过公告检查点时必须醒来查公告。"""

    @staticmethod
    def make_wake_script(enabled=True):
        script = AzurLaneAutoScript.__new__(AzurLaneAutoScript)
        config = Mock()
        config.data = {'Research': {'Research': {
            'BatchMode': enabled, 'MaintainFill': enabled}}}
        config.start_watching = Mock()
        config.should_reload = Mock(return_value=False)
        script.config = config
        script.stop_event = None
        return script

    def test_wakes_at_check_point_and_returns_false(self):
        """5:59 开始等 15:29；sleep 推进到 6:04，应触发检查点查询并返回 False。"""
        script = self.make_wake_script()
        clock = {'now': datetime(2026, 12, 16, 5, 59)}
        fake_clamp = Mock(return_value=True)

        def fake_sleep(seconds):
            clock['now'] += timedelta(seconds=305)

        with patch.object(AzurLaneAutoScript, '_clamp_research_maintain', fake_clamp), \
                patch('alas.current_time', lambda: clock['now']), \
                patch('alas.time.sleep', fake_sleep):
            result = script.wait_until(datetime(2026, 12, 16, 15, 29, 56))

        self.assertIs(result, False)
        fake_clamp.assert_called_once()
        self.assertGreaterEqual(clock['now'], datetime(2026, 12, 16, 6, 0))

    def test_no_extra_check_when_switch_off(self):
        """开关关闭：即使跨过检查点也不查公告，等了就到点返回 True。"""
        script = self.make_wake_script(enabled=False)
        clock = {'now': datetime(2026, 12, 16, 5, 59)}
        fake_clamp = Mock(return_value=True)

        def fake_sleep(seconds):
            clock['now'] += timedelta(seconds=305)

        with patch.object(AzurLaneAutoScript, '_clamp_research_maintain', fake_clamp), \
                patch('alas.current_time', lambda: clock['now']), \
                patch('alas.time.sleep', fake_sleep):
            result = script.wait_until(datetime(2026, 12, 16, 5, 59, 30))

        self.assertIs(result, True)
        fake_clamp.assert_not_called()

    def test_clamp_returns_true_at_real_check_point(self):
        """真实 _clamp 路径：检查点醒来后 Research.NextRun 被钳到 09:00。"""
        script, config = make_script(BatchMode=True, MaintainFill=True)
        clock = {'now': datetime(2026, 12, 16, 5, 59)}

        def fake_sleep(seconds):
            clock['now'] += timedelta(seconds=305)

        with patch('alas.current_time', lambda: clock['now']), \
                patch('alas.time.sleep', fake_sleep), \
                patch('module.server_maintain.query_next_maintain_cached',
                      autospec=True, return_value=(MAINTAIN, '下次维护', True)):
            result = script.wait_until(datetime(2026, 12, 16, 15, 29, 56))

        self.assertIs(result, False)
        self.assertEqual(
            config.cross_get('Research.Scheduler.NextRun'),
            MAINTAIN - timedelta(minutes=RESEARCH_MAINTAIN_LEAD_MINUTES))


if __name__ == '__main__':
    unittest.main()
