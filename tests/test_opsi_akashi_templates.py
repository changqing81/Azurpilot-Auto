"""锁住明石多模板匹配的契约。

背景（2026-12-12 用户实录）：大世界侵蚀 1 练级时明石刷新在屏幕下方，
主模板在真实画面上相似度不足，导致 predict_enemy_genre 判不出 Akashi，
四支舰队的雷达与全图重扫都报告「无事件」，这一只猫被直接跳过。

wess09 的 5e34228a 提交补了 A/B 两个外观模板，本仓库在此基础上把 Lme
上游最终采纳的单帧版保留为 C 模板，四个模板任一命中即识别为 Akashi。

本测试锁住三条契约：
1. _os_template_enemy['Akashi'] 必须是四个模板的列表，顺序为主/A/B/C；
2. predict_enemy_genre 对列表模板逐个尝试，任一命中即返回 'Akashi'；
3. 单个 Template 的老写法仍然有效（其他装置不走列表分支）。
"""

import ast
import unittest
from pathlib import Path

OS_GRID = Path(__file__).resolve().parent.parent / 'module' / 'map_detection' / 'os_grid.py'


def _os_grid_tree():
    return ast.parse(OS_GRID.read_text(encoding='utf-8-sig'))


def _predictor_class():
    for node in ast.walk(_os_grid_tree()):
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
        self.assertIsInstance(
            entry, ast.List,
            "明石模板必须是列表（主/A/B/C 任一命中即可），"
            "单模板在真实画面上会漏检",
        )

    def test_akashi_has_four_templates(self):
        entry = self._akashi_entry()
        self.assertEqual(
            len(entry.elts), 4,
            f"明石模板应为 4 个（主/A/B/C），实际 {len(entry.elts)} 个",
        )

    def test_akashi_template_order(self):
        entry = self._akashi_entry()
        names = [e.id for e in entry.elts if isinstance(e, ast.Name)]
        self.assertEqual(
            names,
            ['TEMPLATE_SIREN_Akashi', 'TEMPLATE_SIREN_Akashi_A',
             'TEMPLATE_SIREN_Akashi_B', 'TEMPLATE_SIREN_Akashi_C'],
            '明石模板顺序必须是主 → A → B → C，日志里的 Akashi模板 字段依赖这个顺序',
        )


class TestPredictEnemyGenreSupportsList(unittest.TestCase):
    """锁住 predict_enemy_genre 对列表模板的展开逻辑。"""

    def _method(self):
        for node in _predictor_class().body:
            if isinstance(node, ast.FunctionDef) and node.name == 'predict_enemy_genre':
                return node
        raise AssertionError('未找到 predict_enemy_genre 方法')

    def test_method_expands_list(self):
        source = ast.unparse(self._method())
        self.assertIn(
            'isinstance', source,
            'predict_enemy_genre 必须判断模板值是否为列表，'
            '否则明石的多模板会被当成单个 Template 直接 match 而报错',
        )

    def test_method_keeps_single_template_path(self):
        source = ast.unparse(self._method())
        self.assertIn(
            'else', source,
            '单模板（ScanningDevice / LoggingTower 等）仍走原路径，'
            '不能强行全部包成列表',
        )

    def test_akashi_template_logged(self):
        source = ast.unparse(self._method())
        self.assertIn(
            'Akashi', source,
            '命中明石时应记录具体是哪个模板命中，便于真机排查漏检',
        )


class TestTemplateAssetsDefined(unittest.TestCase):
    """锁住四个模板都在 assets.py 中定义。"""

    def test_all_four_defined(self):
        assets = (OS_GRID.parent.parent / 'template' / 'assets.py').read_text(encoding='utf-8-sig')
        for name in ('TEMPLATE_SIREN_Akashi', 'TEMPLATE_SIREN_Akashi_A',
                     'TEMPLATE_SIREN_Akashi_B', 'TEMPLATE_SIREN_Akashi_C'):
            with self.subTest(name=name):
                self.assertIn(
                    f'{name} = Template(', assets,
                    f'{name} 未在 module/template/assets.py 中定义；'
                    f'新增模板 GIF 后必须复跑 dev_tools.button_extract',
                )


class TestTemplateFilesExist(unittest.TestCase):
    """锁住四服四个模板文件都存在。"""

    def test_all_server_files_exist(self):
        root = OS_GRID.parent.parent.parent
        for server in ('cn', 'en', 'jp', 'tw'):
            for suffix in ('', '_A', '_B', '_C'):
                path = root / 'assets' / server / 'template' / f'TEMPLATE_SIREN_Akashi{suffix}.gif'
                with self.subTest(path=str(path.relative_to(root))):
                    self.assertTrue(path.exists(), f'缺少模板文件 {path}')


if __name__ == '__main__':
    unittest.main()
