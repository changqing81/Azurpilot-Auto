"""免费补给包查找顺序的回归测试。

背景（2026-12-07 长卿反馈）：礼包下架后免费周礼包就在列表第一位，
根本不用滑动，但脚本仍然先左滑 8 次、最后判定找不到、于是当天不买。
当天日志实锤：

    19:20:58  <<< 购买补给包 >>>  → 连滑 8 次 → 「左滑 8 次后仍未找到」
    19:30:55  <<< 购买补给包 >>>  → 当场找到并买成功

同一份礼包列表，两次结果相反，说明问题在查找顺序而不是礼包本身：
进入补给包那一帧截图还在渲染；列表的滚动位置又会被游戏记住，
滑到中途时免费礼包在屏幕左侧外，只往一个方向滑永远找不到。

现在的顺序（本测试锁定）：
    看当前屏 → 把列表推回开头（手指右移 +x） → 从开头往右找（手指左移 -x）

用假设备替代真机，验证的是调用顺序与方向，不依赖图像内容。
"""
import unittest
from unittest.mock import MagicMock

import numpy as np

from module.freebies.assets import FREE_SUPPLY_PACK
from module.freebies.supply_pack import SupplyPack


class FakeSupplyPack(SupplyPack):
    """绕过真实构造，只保留 appear/screenshot/swipe 三个被用到的能力。"""

    def __init__(self, hits=None, frames=None, hit_after_positive=None):
        """
        Args:
            hits: 每次 appear 的返回值序列（用完后一律 False）。
            frames: 每次截图后喂给 device.image 的帧序列。
            hit_after_positive: 若给定，则往 +x（看左边）滑够这么多次后才算找到；
                用来模拟「列表停在中途，推回开头才看见免费礼包」。
        """
        # 不调用父类 __init__：它需要真实配置和设备。
        self.device = MagicMock()
        self.device.image = np.zeros((720, 1280, 3), dtype=np.uint8)
        self.hits = list(hits or [])
        self.frames = frames
        self.hit_after_positive = hit_after_positive
        self.swipes = []
        self.frame_index = 0
        self.device.screenshot.side_effect = self._on_screenshot
        self.device.swipe_vector.side_effect = (
            lambda vector, box: self.swipes.append(vector)
        )

    def _on_screenshot(self):
        if self.frames:
            self.device.image = self.frames[min(self.frame_index, len(self.frames) - 1)]
            self.frame_index += 1

    def appear(self, *args, **kwargs):
        if self.hits:
            return self.hits.pop(0)
        if self.hit_after_positive is not None:
            positive = len([v for v in self.swipes if v[0] > 0])
            return positive >= self.hit_after_positive
        return False


class SupplyPackFindTests(unittest.TestCase):
    def test_visible_target_never_swipes(self):
        """礼包就在当前屏时，一次都不该滑。"""
        pack = FakeSupplyPack([True])
        self.assertTrue(pack.supply_pack_find(FREE_SUPPLY_PACK))
        self.assertEqual(pack.swipes, [])

    def test_scrolls_back_to_head_before_searching_right(self):
        """当前屏没有时，先往 +x（看左边）推回开头，找不到才往 -x 找。

        之前只往 -x 滑，列表停在中途时免费礼包在左侧外，永远找不到。
        """
        # 模拟：列表停在中途 → 当前屏和推回开头第一步都看不到，
        # 推回开头之后才出现。若代码只往 -x 滑，这里必然找不到。
        pack = FakeSupplyPack(hit_after_positive=1)
        pack.SUPPLY_PACK_SETTLE_TIMEOUT = 0
        # 画面一直在变，避免触发「滑到头提前结束」。
        pack.frames = [
            np.full((720, 1280, 3), i * 10 % 250, dtype=np.uint8)
            for i in range(40)
        ]
        self.assertTrue(pack.supply_pack_find(FREE_SUPPLY_PACK, skip_first_screenshot=False))
        self.assertGreater(len(pack.swipes), 0)
        self.assertGreater(pack.swipes[0][0], 0, "第一步必须是往 +x 推回开头")

    def test_gives_up_after_both_directions(self):
        """两个方向都滑满仍未找到时返回 False，并且每次都先截图再判断。"""
        pack = FakeSupplyPack([])
        pack.SUPPLY_PACK_SETTLE_TIMEOUT = 0
        # 画面一直在变，避免触发「滑到头提前结束」。
        frames = [
            np.full((720, 1280, 3), i * 10 % 250, dtype=np.uint8)
            for i in range(40)
        ]
        pack.frames = frames
        self.assertFalse(pack.supply_pack_find(FREE_SUPPLY_PACK, skip_first_screenshot=False))
        self.assertGreaterEqual(len(pack.swipes), 2)
        positive = [v for v in pack.swipes if v[0] > 0]
        negative = [v for v in pack.swipes if v[0] < 0]
        self.assertTrue(positive, "应有往 +x 的推回开头")
        self.assertTrue(negative, "应有往 -x 的继续查找")
        self.assertLessEqual(len(positive), pack.SUPPLY_PACK_SCROLL_TIMES)
        self.assertLessEqual(len(negative), pack.SUPPLY_PACK_SCROLL_TIMES)
        # 每次滑动之后都要重新截图判断，不能拿滑动前的旧帧下结论。
        self.assertGreaterEqual(pack.device.screenshot.call_count, len(pack.swipes))

    def test_stops_when_list_stops_moving(self):
        """滑到头（画面不再变化）时提前结束，不空转满 8+8 次。"""
        pack = FakeSupplyPack([])
        pack.SUPPLY_PACK_SETTLE_TIMEOUT = 0
        # 画面恒定：滑不动了
        pack.frames = [np.zeros((720, 1280, 3), dtype=np.uint8) for _ in range(40)]
        self.assertFalse(pack.supply_pack_find(FREE_SUPPLY_PACK, skip_first_screenshot=False))
        self.assertLessEqual(len(pack.swipes), 2)


if __name__ == "__main__":
    unittest.main()
