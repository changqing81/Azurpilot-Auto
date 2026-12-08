"""新 UI 工具页「启动」必须带任务名（func），否则拉起的是整套调度器。

背景（长卿 2026-12-07）：「工具 → 半自动点击」点启动，起来的是老的自动调度，
半自动被全自动接管。老 UI 走 alas_daemon_overview，按钮是 self.alas.start(task)
（app_overview.py:536），任务名直接当 func 交给 ProcessManager；新 UI 一开始
只 POST 空 body，后端 func=None → get_config_mod()="alas" → 整套调度循环。

本机没有前端测试框架，用源码断言锁住：
1. 启动必须 POST {func: <task>}，且 task 来自路由参数而不是写死；
2. 走 apiPost（带远控中继前缀），不能裸 fetch 绝对路径；
3. 停止不带 func。

⚠️ 断言一律在去掉注释后的代码上做：这段代码的注释里就写着
"以前只 POST 空 body → 起了整套调度"，直接对全文 indexOf 会误判。
"""

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOL_TASK = REPO_ROOT / "frontend" / "src" / "pages" / "tool" / "task.tsx"


def strip_comments(source: str) -> str:
    """去掉 TS 的 // 行注释与 /* */ 块注释，只留可执行代码。"""
    source = re.sub(r"/\*.*?\*/", "", source, flags=re.DOTALL)
    lines = []
    for line in source.splitlines():
        if line.lstrip().startswith("//"):
            continue
        lines.append(line)
    return "\n".join(lines)


class ToolPageStartFuncTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(TOOL_TASK.is_file(), "缺少 frontend/src/pages/tool/task.tsx")
        self.code = strip_comments(TOOL_TASK.read_text(encoding="utf-8"))

    def test_start_posts_task_name_as_func(self):
        """启动分支必须把任务名作为 func 传给后端。"""
        self.assertIn("{ func: task }", self.code)

    def test_start_uses_api_post_with_relay_prefix(self):
        """必须走 apiPost（带中继前缀），裸 fetch 绝对路径在远控下 502。"""
        self.assertIn("apiPost", self.code)
        self.assertNotIn(
            "fetch(",
            self.code,
            "工具页启停不能裸 fetch 绝对路径：远控中继只认带 peer 前缀的请求",
        )

    def test_stop_does_not_send_func(self):
        """停止不带 func：停的是当前 worker，与任务名无关。"""
        stop_lines = [
            line for line in self.code.splitlines()
            if "/stop" in line and "apiPost" in line
        ]
        self.assertTrue(stop_lines, "没找到停止调用")
        for line in stop_lines:
            self.assertNotIn("func", line, "停止请求不能带 func：%s" % line.strip())


if __name__ == "__main__":
    unittest.main()
