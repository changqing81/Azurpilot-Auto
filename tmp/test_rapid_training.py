# -*- coding: utf-8 -*-
"""半自动测试：战术学院「快速学习自动档位 + T4 教材优先」的纯逻辑。"""
import sys
from types import SimpleNamespace

sys.path.insert(0, r"D:\Alas\AzurPilot - 02")
import module.tactical.tactical_class as TC
from module.tactical.tactical_class import RewardTacticalClass as R

failures = []


def check(name, cond, detail=''):
    if cond:
        print(f'PASS  {name}')
    else:
        print(f'FAIL  {name}  {detail}')
        failures.append(name)


def make(slot='auto', t4=True):
    obj = R.__new__(R)
    obj.config = SimpleNamespace(
        Tactical_RapidTrainingSlot=slot,
        Tactical_RapidTrainingT4=t4,
        Tactical_TacticalFilter='SameT4 > first',
    )
    return obj


def fake_filter(t4_books, normal_books):
    """替换 BOOK_FILTER：按 load 进来的字符串决定返回哪个列表。"""
    class FakeFilter:
        def __init__(self):
            self.filter = []

        def load(self, string):
            self.filter = [s.strip() for s in string.replace('\n', ' ').split('>') if s.strip()]

        def apply(self, grids):
            if any('T4' in f for f in self.filter):
                return list(t4_books)
            return list(normal_books)

    return FakeFilter()


print('=== 1. 档位解析 ===')
check('do_not_use -> 空', make('do_not_use')._rapid_training_slot_indexes() == [])
check('auto -> 0..3', make('auto')._rapid_training_slot_indexes() == [0, 1, 2, 3])
check('slot_3 -> [2]', make('slot_3')._rapid_training_slot_indexes() == [2])
check('slot_1 -> [0]', make('slot_1')._rapid_training_slot_indexes() == [0])

print('=== 2. 启用判定 ===')
check('do_not_use 未启用', make('do_not_use')._rapid_training_enabled() is False)
check('auto 已启用', make('auto')._rapid_training_enabled() is True)
check('slot_2 已启用', make('slot_2')._rapid_training_enabled() is True)

print('=== 3. T4 优先 ===')
books = SimpleNamespace(grids=['grey'])
orig = TC.BOOK_FILTER
try:
    TC.BOOK_FILTER = fake_filter(t4_books=['t4'], normal_books=['normal'])
    check('未启用快速学习时不干预', make('do_not_use')._tactical_books_filter_rapid(books) is None)
    check('T4 开关关闭时不干预', make('auto', t4=False)._tactical_books_filter_rapid(books) is None)
    got = make('auto')._tactical_books_filter_rapid(books)
    check('启用后选中 T4', got == ['t4'], f'got={got}')

    TC.BOOK_FILTER = fake_filter(t4_books=[], normal_books=['normal'])
    got = make('auto')._tactical_books_filter_rapid(books)
    check('没有 T4 教材时回退（返回 None）', got is None, f'got={got}')
finally:
    TC.BOOK_FILTER = orig

print('=== 4. 快速学习点击路径（模拟 appear） ===')
clicks = []


class AppearOnly:
    """只有指定槽位能识别到快速学习按钮。"""

    def __init__(self, hit_slot):
        self.hit_slot = hit_slot
        self.interval_clear = lambda *a, **k: None
        self.interval_timer = {}
        self.device = SimpleNamespace(click=lambda btn: clicks.append(self.current_slot))

    def appear(self, button, offset=0, interval=0):
        slot = (offset[0] + 20) // 220
        self.current_slot = slot
        return slot == self.hit_slot


for hit in (0, 2, 3):
    obj = make('auto')
    proxy = AppearOnly(hit)
    obj.appear = proxy.appear
    obj.interval_clear = proxy.interval_clear
    obj.device = proxy.device
    clicks.clear()
    ok = obj.handle_rapid_training()
    check(f'auto 模式命中第 {hit + 1} 号位', ok is True and clicks == [hit], f'ok={ok} clicks={clicks}')

obj = make('slot_2')
proxy = AppearOnly(0)  # 只有 1 号位有按钮，但配置指定 2 号位
obj.appear = proxy.appear
obj.interval_clear = proxy.interval_clear
obj.device = proxy.device
clicks.clear()
check('固定档位不会误点其它位置', obj.handle_rapid_training() is False and clicks == [], f'clicks={clicks}')

obj = make('do_not_use')
proxy = AppearOnly(0)
obj.appear = proxy.appear
obj.interval_clear = proxy.interval_clear
obj.device = proxy.device
check('do_not_use 完全不点击', obj.handle_rapid_training() is False)

print()
if failures:
    print(f'FAILED: {failures}')
    sys.exit(1)
print('ALL PASS')