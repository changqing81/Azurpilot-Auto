"""锁住明石多模板匹配的契约。

背景（2026-12-12 用户实录）：大世界侵蚀 1 练级时明石刷新在屏幕下方，
主模板在真实画面上相似度不足，导致 predict_enemy_genre 判不出 Akashi，
四支舰队的雷达与全图重扫都报告「无事件」，这一只猫被直接跳过。

演进：
- wess09 5e34228a 先补了独立的 A/B 两个外观模板。
- wess09 fa0bbe55 把 A/B 直接并入主模板的多帧 GIF（帧 0-1 正面、帧 2-3 翻面）
  并删除了独立文件，同时把明石阈值从 0.9 降到 0.83。
- 本仓库保留 Lme 上游最终采纳的单帧版作为 C 模板兜底。

本测试锁住四条契约：
1. _os_template_enemy['Akashi'] 是 [主, C] 两个模板的列表；
2. 明石使用独立阈值 _os_similarity_akashi，且低于其他装置的 0.9；
3. predict_enemy_genre 对列表模板逐个尝试，任一命中即返回 'Akashi'；
4. 主模板是多帧 GIF（A/B 已并入），独立 A/B 文件不应再存在。
"""

import ast
import unittest
from pathlib import Path

OS_GRID = Path(__file__).resolve().parent.parent / 'module' / 'map_detection' / 'os_grid.py'
ASSETS = Path(__file__).resolve().parent.parent / 'module' / 'template' / 'assets.py'
ROOT = Path(__file__).resolve().parent.parent


def _predictor_class():
    tree = ast.parse(OS_GRID.read_text(encoding='utf-8-sig'))
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == 'OSGridPredictor':
            return node
    raise AssertionError('未找到 OSGridPredictor 类')


class TestAkashiTemplateList(unittest.TestCase):
    """锁住明石模板列表的构成与顺序。"""

    def _akashi_entry(self):
        for node in _predictor_class().body:
            if not isinstance(node, ast.Assign):
                continue
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == '_os_template_enemy':
                    if not isinstance(node.value, ast.Dict):
                        continue
                    for key, value in zip(node.value.keys, node.value.values):
                        if isinstance(key, ast.Constant) and key.value == 'Akashi':
                            return value
        return None

    def test_akashi_is_template_list(self):
        entry = self._akashi_entry()
        self.assertIsNotNone(entry, "未找到 _os_template_enemy 中的 'Akashi' 条目")
        self.assertIsInstance(entry, ast.List, '明石模板必须是列表，任一命中即可')

    def test_akashi_has_two_templates(self):
        entry = self._akashi_entry()
        self.assertEqual(
            len(entry.elts), 2,
            f'明石模板应为 2 个（主 + C），实际 {len(entry.elts)} 个；'
            f'A/B 已在 wess09 fa0bbe55 并入主模板，不应再单独列出',
        )

    def test_akashi_template_order(self):
        entry = self._akashi_entry()
        names = [e.id for e in entry.elts if isinstance(e, ast.Name)]
        self.assertEqual(
            names, ['TEMPLATE_SIREN_Akashi', 'TEMPLATE_SIREN_Akashi_C'],
            '明石模板顺序必须是 主 → C，日志里的 Akashi模板 字段依赖这个顺序',
        )


class TestAkashiSimilarity(unittest.TestCase):
    """锁住明石专用阈值。"""

    def _class_int_attr(self, name):
        for statement in _predictor_class().body:
            if not isinstance(statement, ast.Assign):
                continue
            for target in statement.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    if isinstance(statement.value, ast.Constant):
                        return statement.value.value
        return None

    def test_akashi_similarity_defined(self):
        value = self._class_int_attr('_os_similarity_akashi')
        self.assertIsNotNone(value, '必须定义 _os_similarity_akashi 类属性')

    def test_akashi_similarity_lower_than_default(self):
        value = self._class_int_attr('_os_similarity_akashi')
        self.assertLess(
            value, 0.9,
            f'_os_similarity_akashi={value} 不应高于其他装置的 0.9：'
            f'明石会被舰队模型部分遮挡，0.9 在真实画面上经常判不出来',
        )

    def test_akashi_similarity_not_too_low(self):
        value = self._class_int_attr('_os_similarity_akashi')
        self.assertGreaterEqual(
            value, 0.8,
            f'_os_similarity_akashi={value} 过低，会把地图上的普通白色元素误判成明石',
        )

    def test_predict_uses_akashi_threshold(self):
        for node in _predictor_class().body:
            if isinstance(node, ast.FunctionDef) and node.name == 'predict_enemy_genre':
                source = ast.unparse(node)
                self.assertIn(
                    '_os_similarity_akashi', source,
                    'predict_enemy_genre 必须按名称切换阈值，'
                    '不能所有装置都用 0.9',
                )
                return
        self.fail('未找到 predict_enemy_genre 方法')


class TestPredictEnemyGenreSupportsList(unittest.TestCase):
    """锁住 predict_enemy_genre 对列表模板的展开逻辑。"""

    def _method_source(self):
        for node in _predictor_class().body:
            if isinstance(node, ast.FunctionDef) and node.name == 'predict_enemy_genre':
                return ast.unparse(node)
        raise AssertionError('未找到 predict_enemy_genre 方法')

    def test_method_expands_list(self):
        self.assertIn(
            'isinstance', self._method_source(),
            'predict_enemy_genre 必须判断模板值是否为列表，'
            '否则明石的多模板会被当成单个 Template 直接 match 而报错',
        )

    def test_akashi_template_logged(self):
        self.assertIn(
            'Akashi', self._method_source(),
            '命中明石时应记录具体是哪个模板命中，便于真机排查漏检',
        )


class TestTemplateAssetsDefined(unittest.TestCase):
    """锁住模板在 assets.py 中的定义。"""

    def test_main_and_c_defined(self):
        assets = ASSETS.read_text(encoding='utf-8-sig')
        for name in ('TEMPLATE_SIREN_Akashi', 'TEMPLATE_SIREN_Akashi_C'):
            with self.subTest(name=name):
                self.assertIn(
                    f'{name} = Template(', assets,
                    f'{name} 未在 module/template/assets.py 中定义；'
                    f'新增模板 GIF 后必须复跑 dev_tools.button_extract',
                )

    def test_ab_no_longer_defined(self):
        assets = ASSETS.read_text(encoding='utf-8-sig')
        for name in ('TEMPLATE_SIREN_Akashi_A', 'TEMPLATE_SIREN_Akashi_B'):
            with self.subTest(name=name):
                self.assertNotIn(
                    f'{name} = Template(', assets,
                    f'{name} 已并入主模板，不应再定义；'
                    f'若文件残留会导致重复匹配',
                )


class TestTemplateFiles(unittest.TestCase):
    """锁住四服模板文件的存在性。"""

    def test_main_and_c_exist(self):
        for server in ('cn', 'en', 'jp', 'tw'):
            for suffix in ('', '_C'):
                path = ROOT / 'assets' / server / 'template' / f'TEMPLATE_SIREN_Akashi{suffix}.gif'
                with self.subTest(path=str(path.relative_to(ROOT))):
                    self.assertTrue(path.exists(), f'缺少模板文件 {path}')

    def test_ab_files_removed(self):
        for server in ('cn', 'en', 'jp', 'tw'):
            for suffix in ('_A', '_B'):
                path = ROOT / 'assets' / server / 'template' / f'TEMPLATE_SIREN_Akashi{suffix}.gif'
                with self.subTest(path=str(path.relative_to(ROOT))):
                    self.assertFalse(
                        path.exists(),
                        f'{path.name} 已并入主模板，不应再存在',
                    )


class TestMainTemplateIsMultiframe(unittest.TestCase):
    """锁住主模板是多帧 GIF（A/B 已并入）。"""

    def test_cn_main_is_multiframe(self):
        try:
            from PIL import Image
        except ImportError:  # pragma: no cover
            self.skipTest('PIL 不可用')
        path = ROOT / 'assets' / 'cn' / 'template' / 'TEMPLATE_SIREN_Akashi.gif'
        with Image.open(path) as im:
            frames = getattr(im, 'n_frames', 1)
        self.assertGreaterEqual(
            frames, 4,
            f'cn 主模板应为多帧（A/B 已并入，至少 4 帧），实际 {frames} 帧；'
            f'若只有 1~3 帧说明用的还是旧版，A/B 形态会漏检',
        )


if __name__ == '__main__':
    unittest.main()
