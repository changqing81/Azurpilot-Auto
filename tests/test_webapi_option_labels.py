"""新 UI 配置下拉框选项标签的回归测试。

背景（2026-12-07 长卿截图）：白嫖奖励 → 优惠礼包 → 「延长至周几」的下拉框
显示成 0/1/2/…/6，老 UI 显示「周一…周日」。

根因不在译文：i18n JSON 里的键本来就是字符串（"0"…"6"），老 UI 走
t("SupplyPack.DayOfWeek.0") 拼字符串键，查得到。新 UI 后端
module/webapi/data.py 的 get_task_config 直接拿 args.json 里的**整数**选项
去 arg_i18n.get(opt)，int 0 永远取不到 str "0" 的译文，于是回退成原始值。

这里锁三件事：
1. 「延长至周几」必须显示周一到周日；
2. 其它数字型选项（浮点、带单位标签）也不许退回原始值；
3. i18n 的选项键是字符串，代码里必须用 str(option) 查。
"""
import unittest

from module.config.utils import filepath_args, filepath_i18n, read_file
from module.webapi import data

ZH_CN = "zh-CN"


def _groups_of(task):
    """取某任务的配置分组，按组名索引（一次调用即可，内部自带缓存）。"""
    payload = data.get_task_config("alas", task)
    return {g["group"]: {a["name"]: a for a in g["args"]} for g in payload["groups"]}


class DayOfWeekLabelTests(unittest.TestCase):
    """「延长至周几」必须显示中文星期。"""

    def test_labels_are_weekday_names(self):
        args = _groups_of("Freebies")["SupplyPack"]
        self.assertIn("DayOfWeek", args)
        self.assertEqual(
            [o["label"] for o in args["DayOfWeek"]["option"]],
            ["周一", "周二", "周三", "周四", "周五", "周六", "周日"],
        )

    def test_values_stay_numeric(self):
        """值必须还是 int，否则保存配置时 option 校验失败。"""
        args = _groups_of("Freebies")["SupplyPack"]
        for option in args["DayOfWeek"]["option"]:
            self.assertIsInstance(option["value"], int)


class NumericOptionLabelTests(unittest.TestCase):
    """数字型选项的 label 不能退回原始值。"""

    def test_float_options_keep_units(self):
        args = _groups_of("Main")["LowCostCheck"]
        self.assertEqual(
            [o["label"] for o in args["Window"]["option"]][:3],
            ["0.5 小时", "1 小时", "1.5 小时"],
        )

    def test_no_numeric_option_falls_back_to_raw_value(self):
        """全量扫描：凡是有译文的数字型选项，label 都必须是译文。

        2026-12-07 之前这类参数共 107 个全部退化成原始值，
        这条防止同类问题在别的参数上复发。
        """
        zh = read_file(filepath_i18n(ZH_CN))
        args = read_file(filepath_args())
        problems = []
        groups_cache = {}

        for task, groups in args.items():
            if not isinstance(groups, dict):
                continue
            for group_name, group_body in groups.items():
                if not isinstance(group_body, dict) or group_name.startswith("_"):
                    continue
                for arg_name, arg in group_body.items():
                    if not isinstance(arg, dict) or arg.get("display") == "hide":
                        continue
                    numeric = [
                        o for o in (arg.get("option") or [])
                        if isinstance(o, (int, float)) and not isinstance(o, bool)
                    ]
                    if not numeric:
                        continue
                    translations = zh.get(group_name, {}).get(arg_name, {})
                    if not isinstance(translations, dict):
                        continue
                    # 只看「译文确实不同于原始值」的项，
                    # 否则 "1 -> 1" 这种本来就等于原文的会被误判成漏译。
                    expected = {
                        str(o): translations[str(o)]
                        for o in numeric
                        if translations.get(str(o)) not in (None, str(o))
                    }
                    if not expected:
                        continue

                    if task not in groups_cache:
                        groups_cache[task] = _groups_of(task)
                    target = groups_cache[task]
                    if group_name not in target or arg_name not in target[group_name]:
                        continue
                    actual = {
                        str(o["value"]): o["label"]
                        for o in target[group_name][arg_name]["option"]
                    }
                    for key, want in expected.items():
                        if key in actual and actual[key] != want:
                            problems.append(
                                f"{task}.{group_name}.{arg_name}[{key}] "
                                f"-> {actual[key]!r}, 期望 {want!r}"
                            )
        self.assertEqual(problems, [], "\n".join(problems[:20]))


class I18nKeyTypeTests(unittest.TestCase):
    """i18n 字典的选项键是字符串，代码必须 str(option) 去查。"""

    def test_integer_key_lookup_misses(self):
        zh = read_file(filepath_i18n(ZH_CN))
        day_of_week = zh["SupplyPack"]["DayOfWeek"]
        # 整数键取不到，这正是原来的 bug
        self.assertIsNone(day_of_week.get(0))
        self.assertEqual(day_of_week["0"], "周一")


if __name__ == "__main__":
    unittest.main()
