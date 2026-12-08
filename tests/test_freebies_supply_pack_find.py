"""免费补给包查找顺序的回归测试。

背景（2026-12-07 / 12-08 长卿两次反馈）：

1. 12-07：礼包在第一位却连滑 8 次判找不到、当天不买。
2. 12-08 凌晨：改成「先 +x 推回开头、再 -x 往右找」后，任务**直接中断**。
   日志实锤（00:06 / 00:08 / 00:09 / 08:03 四次一致）：

       连续 8 次 (+x) 滑动 → 3~4 次 (-x) 滑动
       → [设备-点击] 按钮点击次数过多: SWIPE
       → GameTooManyClickError，整轮任务中断

   用户现场确认：列表进页面时就停在**最左边**（免费礼包在第一位），
   往 +x 推回开头是完全反方向的无效操作。

现在的契约（本测试锁定）：

    看当前屏 → 手指左移 (-x) 逐步往右翻页 → 连续数次无变化才认定到头

关键不变量：
1. 任何情况下都**不该**往 +x 滑（列表已经在最左）；
2. 滑动总数必须留在点击洪水阈值(12)以内，否则任务会被直接中断；
3. 每次滑动后先等待停稳再截图，不能拿滚动途中的帧下结论；
4. 画面连续无变化才判定到顶，单次无变化不算。
"""
import unittest
from unittest.mock import MagicMock

import numpy as np

from module.freebies.assets import FREE_SUPPLY_PACK
from module.freebies.supply_pack import SupplyPack

# 点击洪水阈值：同一操作名连续这么多次会被判死循环（module/device/device.py）
CLICK_FLOOD_THRESHOLD = 12


class FakeSupplyPack(SupplyPack):
    """绕过真实构造，只保留 appear/screenshot/swipe 三个被用到的能力。"""

    def __init__(self, hits=None, frames=None, hit_after_scrolls=None):
        """
        Args:
            hits: 每次 appear 的返回值序列（用完后按 hit_after_scrolls 规则）。
            frames: 每次截图后喂给 device.image 的帧序列。
            hit_after_scrolls: 若给定，滑够这么多次后才算找到；
                用来模拟「免费礼包被活动礼包挤到屏幕右侧外」。
        """
        self.device = MagicMock()
        self.device.image = np.zeros((720, 1280, 3), dtype=np.uint8)
        self.hits = list(hits or [])
        self.frames = frames
        self.hit_after_scrolls = hit_after_scrolls
        self.swipes = []
        self.sleeps = []
        self.frame_index = 0
        self.device.screenshot.side_effect = self._on_screenshot
        self.device.swipe_vector.side_effect = (
            lambda vector, box: self.swipes.append(vector)
        )
        self.device.sleep.side_effect = lambda sec: self.sleeps.append(sec)

    def _on_screenshot(self):
        if self.frames:
            self.device.image = self.frames[min(self.frame_index, len(self.frames) - 1)]
            self.frame_index += 1

    def appear(self, *args, **kwargs):
        if self.hits:
            return self.hits.pop(0)
        if self.hit_after_scrolls is not None:
            return len(self.swipes) >= self.hit_after_scrolls
        return False


def _changing_frames(n=40):
    """构造「每次截图都不一样」的帧，模拟列表一直在滚动。"""
    return [
        np.full((720, 1280, 3), i * 10 % 250, dtype=np.uint8)
        for i in range(n)
    ]


class SupplyPackFindTests(unittest.TestCase):
    def test_visible_target_never_swipes(self):
        """礼包就在当前屏时，一次都不该滑。"""
        pack = FakeSupplyPack([True])
        self.assertTrue(pack.supply_pack_find(FREE_SUPPLY_PACK))
        self.assertEqual(pack.swipes, [])

    def test_never_scrolls_backwards(self):
        """绝不允许往 +x 滑——列表本来就停在最左边。

        2026-12-08 的 bug 就是先滑 8 次 (+x)，纯属反向无效操作，
        还把点击记录占满，导致后面的 -x 滑动撞上点击洪水阈值。
        """
        pack = FakeSupplyPack(hit_after_scrolls=99)
        pack.SUPPLY_PACK_SETTLE_TIMEOUT = 0
        pack.frames = _changing_frames()
        pack.supply_pack_find(FREE_SUPPLY_PACK, skip_first_screenshot=False)
        self.assertTrue(pack.swipes, "应当有往 -x 的翻页")
        positive = [v for v in pack.swipes if v[0] > 0]
        self.assertEqual(positive, [], f"不该出现 +x 滑动: {pack.swipes}")

    def test_total_swipes_stay_below_click_flood_threshold(self):
        """最坏情况下的滑动总数必须低于点击洪水阈值。

        超出就会被 GameTooManyClickError 打断整轮任务（2026-12-08 凌晨实况）。
        """
        pack = FakeSupplyPack(hit_after_scrolls=99)
        pack.SUPPLY_PACK_SETTLE_TIMEOUT = 0
        pack.frames = _changing_frames()
        pack.supply_pack_find(FREE_SUPPLY_PACK, skip_first_screenshot=False)
        self.assertLess(
            len(pack.swipes), CLICK_FLOOD_THRESHOLD,
            f"滑动 {len(pack.swipes)} 次已达点击洪水阈值，会中断任务",
        )

    def test_scrolls_right_until_found(self):
        """免费礼包被挤到右侧外时，逐步往右翻页能找到。"""
        pack = FakeSupplyPack(hit_after_scrolls=2)
        pack.SUPPLY_PACK_SETTLE_TIMEOUT = 0
        pack.frames = _changing_frames()
        self.assertTrue(
            pack.supply_pack_find(FREE_SUPPLY_PACK, skip_first_screenshot=False)
        )
        self.assertEqual(len(pack.swipes), 2)
        self.assertTrue(all(v[0] < 0 for v in pack.swipes), "翻页方向必须是 -x")

    def test_waits_after_every_swipe(self):
        """每次滑动后都要等停稳，否则会拿滚动途中的帧判断。"""
        pack = FakeSupplyPack(hit_after_scrolls=99)
        pack.SUPPLY_PACK_SETTLE_TIMEOUT = 0
        pack.frames = _changing_frames()
        pack.supply_pack_find(FREE_SUPPLY_PACK, skip_first_screenshot=False)
        self.assertEqual(
            len(pack.sleeps), len(pack.swipes),
            "每次滑动都应有一次停稳等待",
        )

    def test_single_unchanged_frame_does_not_stop_search(self):
        """单次无变化不算到头，避免误判提前放弃。"""
        pack = FakeSupplyPack(hit_after_scrolls=99)
        pack.SUPPLY_PACK_SETTLE_TIMEOUT = 0
        # 前两张帧相同（前一次滑动后无变化），之后又变了
        frames = [np.zeros((720, 1280, 3), dtype=np.uint8)] * 2
        frames += _changing_frames()
        pack.frames = frames
        pack.supply_pack_find(FREE_SUPPLY_PACK, skip_first_screenshot=False)
        self.assertGreaterEqual(
            len(pack.swipes), 3,
            "单次无变化后应继续尝试，不能立刻判定到顶",
        )

    def test_scroll_distance_is_gentle(self):
        """单次滑动距离要小——甩太远会带惯性，把目标礼包直接甩过屏幕。

        2026-12-08 之前一次滑 400px，0.5s 内滑这么远列表会惯性冲出去，
        一冲就是好几袋礼包，等于盲滑。改成小步挪动后，每步都能看清。
        """
        pack = FakeSupplyPack(hit_after_scrolls=99)
        pack.SUPPLY_PACK_SETTLE_TIMEOUT = 0
        pack.frames = _changing_frames()
        pack.supply_pack_find(FREE_SUPPLY_PACK, skip_first_screenshot=False)
        self.assertTrue(pack.swipes)
        for vector in pack.swipes:
            self.assertLessEqual(
                abs(vector[0]), 300,
                f"单次滑动距离过大: {vector}",
            )

    def test_settle_wait_is_meaningful(self):
        """停稳等待不能是 0——必须给惯性滚动留时间。"""
        self.assertGreater(SupplyPack.SUPPLY_PACK_SCROLL_SETTLE[0], 0.2)

    def test_stops_when_list_stops_moving(self):
        """画面持续不变时认定到顶，提前结束不空转。"""
        pack = FakeSupplyPack(hit_after_scrolls=99)
        pack.SUPPLY_PACK_SETTLE_TIMEOUT = 0
        pack.frames = [np.zeros((720, 1280, 3), dtype=np.uint8) for _ in range(40)]
        pack.supply_pack_find(FREE_SUPPLY_PACK, skip_first_screenshot=False)
        self.assertLessEqual(
            len(pack.swipes), pack.SUPPLY_PACK_STUCK_LIMIT,
            "持续无变化时应尽快结束",
        )


if __name__ == '__main__':
    unittest.main()
