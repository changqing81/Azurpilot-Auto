"""新 UI 配置下拉按当前服务器过滤选项的回归测试。

背景（2026-12-16 长卿截图）：CN 服活动下拉同时列出「飓风与雾霭回廊」
（event_20261022_cn）和「致我的主角」（event_20261216_cn）。
args.json 的 option 是各服务器 option_{server} 的并集，老 UI 的
_iter_group_arguments 会按当前 PackageName 对应的服务器再过滤一次；
新 UI 后端 get_task_config 直接输出了并集，于是把其它服的旧活动也露出来了。

这里锁住：CN 只见 CN 当期活动，切服按对应 option_{server}，只剩一个且
属于 option_bold 的活动变成只读 state（老 UI 同样收窄成状态框）。
"""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from module.config import config as config_module
from module.webapi import data

ARGS = {
    "Event": {
        "Campaign": {
            "Event": {
                "type": "select",
                "value": "campaign_main",
                "option": ["event_20261022_cn", "event_20261216_cn"],
                "option_cn": ["event_20261216_cn"],
                "option_en": ["event_20261216_cn"],
                "option_jp": ["event_20261216_cn"],
                "option_tw": ["event_20261022_cn"],
                "option_bold": ["event_20261022_cn", "event_20261216_cn"],
            }
        }
    }
}


def _payload(package_name):
    cfg = SimpleNamespace(
        data={"EmulatorSettings": {"Emulator": {"PackageName": package_name}}}
    )
    class FakeConfig:
        def __new__(cls, *args, **kwargs):
            return cfg
    with (
        patch.object(data, "_load_i18n", return_value={}),
        patch.object(config_module, "AzurLaneConfig", FakeConfig),
        patch.object(data, "read_file", return_value=ARGS),
    ):
        return data.get_task_config("alas", "Event")


class EventOptionsByServerTests(unittest.TestCase):
    def _event_arg(self, package_name):
        payload = _payload(package_name)
        return payload["groups"][0]["args"][0]

    def test_cn_only_lists_current_event_and_is_readonly_state(self):
        arg = self._event_arg("com.bilibili.azurlane")
        self.assertEqual([o["value"] for o in arg["option"]], ["event_20261216_cn"])
        self.assertEqual(arg["type"], "state")

    def test_tw_lists_tw_options(self):
        arg = self._event_arg("com.hkmanjuu.azurlane.gp")
        self.assertEqual([o["value"] for o in arg["option"]], ["event_20261022_cn"])
        self.assertEqual(arg["type"], "state")

    def test_en_lists_en_options(self):
        arg = self._event_arg("com.YoStarEN.AzurLane")
        self.assertEqual([o["value"] for o in arg["option"]], ["event_20261216_cn"])
        self.assertEqual(arg["type"], "state")


if __name__ == "__main__":
    unittest.main()
