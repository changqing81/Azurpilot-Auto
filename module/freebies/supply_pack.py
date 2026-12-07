"""补给包处理器，自动购买每周和每日补给包。
根据星期和服务器时间判断可购买的补给包类型。
"""

from calendar import day_name

import numpy as np

from module.base.timer import Timer
from module.base.utils import crop
from module.campaign.campaign_status import CampaignStatus
from module.combat.assets import GET_ITEMS_1, GET_ITEMS_2
from module.config.utils import get_server_weekday
from module.freebies.assets import *
from module.logger import logger
from module.ocr.ocr import Digit
from module.shop.assets import SHOP_OCR_OIL, SHOP_OCR_OIL_CHECK
from module.ui.page import page_shop, page_supply_pack


class SupplyPack(CampaignStatus):
    # 进入补给包后，等列表渲染稳定的最长时间（秒）。
    # 列表本身是静态的，等不到目标只是「当前屏没有」，不是加载慢。
    SUPPLY_PACK_SETTLE_TIMEOUT = 3
    # 单方向最多滑动次数（列表里礼包再多也不会超过这个数）
    SUPPLY_PACK_SCROLL_TIMES = 8
    # 滑动区域，与原来一致
    SUPPLY_PACK_SCROLL_BOX = (230, 200, 1060, 600)
    # 判定「画面还在变化」的平均像素差阈值；低于它说明已经滑到头
    SUPPLY_PACK_SCROLL_EPS = 1.0

    def supply_pack_find(self, supply_pack, skip_first_screenshot=True):
        """在补给包列表中查找指定补给包。

        顺序：先看当前屏 → 把列表推回开头 → 从开头往右找。

        Args:
            supply_pack (Button): 目标补给包按钮。
            skip_first_screenshot (bool): 是否跳过首次截图。

        Returns:
            bool: 是否找到补给包。

        Pages:
            in: page_supply_pack
            out: page_supply_pack
        """
        # 阶段一：先在当前屏找，不要一进来就判定「不在列表里」。
        # 补给包列表是进入页面后才滑入的，进页面那一瞬间的截图往往还是空位或
        # 动画中间态。2026-12-07 实测：同一份礼包列表，19:20 判定找不到、连滑 8 次
        # 失败，19:30 再跑一下就找到并购买成功。
        if self.supply_pack_settle(supply_pack, skip_first_screenshot=skip_first_screenshot):
            return True

        # 阶段二：当前屏确实没有，先把列表推回开头。
        # 免费周礼包是列表里的第一个，能一屏放下时根本不用滑；但列表的滚动位置
        # 会被游戏记住（上次滑到中途，下次进来还停在那儿），这时它就在屏幕左侧外，
        # 只往一个方向滑是永远找不到的。手指右移（+x）才是「看左边」。
        for _ in range(self.SUPPLY_PACK_SCROLL_TIMES):
            found, moved = self.supply_pack_scroll(supply_pack, (400, 0))
            if found:
                return True
            if not moved:
                break

        # 阶段三：从开头往右找（礼包多时免费礼包在屏幕右侧外，手指左移 -x）。
        for _ in range(self.SUPPLY_PACK_SCROLL_TIMES):
            found, moved = self.supply_pack_scroll(supply_pack, (-400, 0))
            if found:
                return True
            if not moved:
                break

        logger.warning(f'[免费福利-补给] 滑动查找后仍未找到 {supply_pack}')
        return False

    def supply_pack_settle(self, supply_pack, skip_first_screenshot=True):
        """在当前屏原地等列表渲染稳定；期间只要出现目标就返回 True。

        Args:
            supply_pack (Button): 目标补给包按钮。
            skip_first_screenshot (bool): 是否跳过首次截图。

        Returns:
            bool: 当前屏是否出现目标补给包。

        Pages:
            in: page_supply_pack
            out: page_supply_pack
        """
        settle = Timer(self.SUPPLY_PACK_SETTLE_TIMEOUT, count=3).start()
        while 1:
            if skip_first_screenshot:
                skip_first_screenshot = False
            else:
                self.device.screenshot()

            if self.appear(supply_pack, offset=(0, -20, 400, 20)):
                return True
            if settle.reached():
                return False

    def supply_pack_scroll(self, supply_pack, vector):
        """滑动一次列表并重新截图判断。

        Args:
            supply_pack (Button): 目标补给包按钮。
            vector (tuple[int, int]): 滑动向量，x 为正表示手指右移（视口看左边）。

        Returns:
            tuple[bool, bool]: (是否找到, 画面是否还在变化)。
                画面不再变化说明已经滑到头，调用方可以提前结束。

        Pages:
            in: page_supply_pack
            out: page_supply_pack
        """
        before = crop(self.device.image, self.SUPPLY_PACK_SCROLL_BOX)
        self.device.swipe_vector(vector, box=self.SUPPLY_PACK_SCROLL_BOX)
        self.device.screenshot()

        if self.appear(supply_pack, offset=(0, -20, 400, 20)):
            return True, True

        after = crop(self.device.image, self.SUPPLY_PACK_SCROLL_BOX)
        moved = np.abs(
            before.astype(np.int16) - after.astype(np.int16)
        ).mean() > self.SUPPLY_PACK_SCROLL_EPS
        return False, moved

    def supply_pack_buy(self, supply_pack, skip_first_screenshot=True):
        """
        Args:
            supply_pack (Button): Button of supply pack, click to buy.
            skip_first_screenshot (bool):

        Returns:
            bool: If bought.
        """
        logger.hr('购买补给包')
        if not self.supply_pack_find(supply_pack, skip_first_screenshot=skip_first_screenshot):
            return False
        [self.interval_clear(asset) for asset in [GET_ITEMS_1, GET_ITEMS_2, supply_pack, BUY_CONFIRM]]

        logger.info(f'[免费福利-补给] 购买 {supply_pack}')
        executed = False
        click_count = 0
        confirm_timer = Timer(1, count=3).start()
        while 1:
            if skip_first_screenshot:
                skip_first_screenshot = False
            else:
                self.device.screenshot()

            if self.appear(supply_pack, offset=(200, 20), interval=3):
                if click_count >= 3:
                    logger.warning(f'[免费福利-补给] 购买 {supply_pack} 尝试3次后失败，可能达到资源限制，跳过')
                    break
                self.device.click(supply_pack)
                click_count += 1
                confirm_timer.reset()
                continue
            if self.appear_then_click(BUY_CONFIRM, offset=(20, 20), interval=3):
                confirm_timer.reset()
                continue
            if self.handle_popup_confirm('BUY_SUPPLY_PACK'):
                self.interval_reset(supply_pack)
                self.interval_reset(BUY_CONFIRM)
                executed = True
                continue
            for button in [GET_ITEMS_1, GET_ITEMS_2]:
                if self.appear_then_click(button, offset=(30, 30), interval=3):
                    confirm_timer.reset()
                    continue

            # End
            if self.appear(page_supply_pack.check_button, offset=(20, 20)) \
                    and not self.appear(supply_pack, offset=(20, 20)):
                if confirm_timer.reached():
                    break
            else:
                confirm_timer.reset()

        logger.info(f'购买补给包 finished, executed={executed}')
        return executed

    def goto_supply_pack(self, skip_first_screenshot=True):
        """
        Pages:
            in: page_shop
            out: page_supply_pack, supply pack tab
        """
        self.ui_goto(page_supply_pack, skip_first_screenshot=skip_first_screenshot)

    def run(self):
        """
        Pages:
            in: Any page
            out: page_supply_pack, supply pack tab
        """
        self.ui_ensure(page_shop)
        self.goto_supply_pack()
        if self.get_oil() < 21000:
            server_today = get_server_weekday()
            target = self.config.SupplyPack_DayOfWeek
            target_name = day_name[target]
            if server_today >= target:
                self.supply_pack_buy(FREE_SUPPLY_PACK)
            else:
                logger.info(f'[免费福利-补给] 将免费周补给包延迟到 {target_name}')
        else:
            logger.info('石油超限，无法购买免费周补给包')


class SupplyPack_250814(SupplyPack):
    def get_oil(self, skip_first_screenshot=True):
        """
        Returns:
            int: Oil amount
        """
        amount = 0
        timeout = Timer(1, count=2).start()
        while 1:
            if skip_first_screenshot:
                skip_first_screenshot = False
            else:
                self.device.screenshot()

            if timeout.reached():
                logger.warning('获取石油超时')
                break

            if not self.appear(SHOP_OCR_OIL_CHECK, offset=(10, 2)):
                logger.info('无石油图标')
                continue
            ocr = Digit(SHOP_OCR_OIL, name='OCR_OIL', letter=(247, 247, 247), threshold=128)
            amount = ocr.ocr(self.device.image)
            if amount >= 100:
                break

        return amount

    def goto_supply_pack(self, skip_first_screenshot=True):
        """
        Pages:
            in: page_shop
            out: page_supply_pack, supply pack tab
        """
        logger.info('前往补给包')
        for _ in self.loop():

            if self.match_template_color(page_supply_pack.check_button, offset=(20, 20)):
                logger.info('在补给包')
                break

            elif self.appear_then_click(page_supply_pack.check_button, offset=(20, 20), interval=3):
                continue
