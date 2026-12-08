"""模拟器卡死时按实例强制终止的安全约束测试。

背景（2026-12-07 凌晨）：模拟器整个卡死，MuMuManager 的 shutdown_player
命令发出去没有响应，实例 is_process_started 永远是 true，
wait_stopped() 必然超时 → 「未能确认目标实例完全停止，拒绝启动第二个实例」
→ 连撞 5 次重启额度 → 脚本放弃自愈，整夜停摆直到用户早上手动处理。

修复：常规关闭失败时，按厂商接口报告的本实例进程号强制终止，再确认一次。

本测试锁定的安全不变量（比功能本身更重要）：

1. **绝不终止多开共享的 GUI 主程序**。实测进程结构：
     MuMuNxMain.exe   50352   GUI 单例主程序，承载全部实例窗口
     MuMuNxDevice.exe 24648   本实例播放器，正是 info 里的 pid
   杀错前者会把用户其它实例一起关掉。
2. 只认厂商接口给出的 pid，取不到就放弃，不按进程名猜。
3. PID 重用防护：进程存在但可执行文件不在模拟器目录内，必须拒绝。
4. 取消检查照常生效，用户点停止时立刻放手。
"""
import unittest
from unittest.mock import MagicMock, patch

import psutil

from module.handler.emulator_target import RecoveryTarget


MUMU_MAIN = r'D:\mumu模拟器\MuMu Player 12\nx_main\MuMuNxMain.exe'
MUMU_DEVICE = r'D:\mumu模拟器\MuMu Player 12\nx_device\15.0\shell\MuMuNxDevice.exe'
FOREIGN_EXE = r'D:\Windows\System32\notepad.exe'


def make_target(kind='MuMuPlayer12', exe=MUMU_MAIN):
    """绕过构造函数，直接拼出被测对象需要的最小属性。"""
    target = RecoveryTarget.__new__(RecoveryTarget)
    target.identity = (kind, exe, 'MuMuPlayer-15.0-1')
    target.platform = MagicMock()
    target.instance = MagicMock()
    target.instance.MuMuPlayer12_id = 1
    target.instance.emulator.path = MUMU_MAIN
    return target


def fake_process(pid, exe):
    process = MagicMock()
    process.pid = pid
    process.exe.return_value = exe
    return process


class ForceKillSafetyTests(unittest.TestCase):
    def test_uses_pid_from_vendor_api_only(self):
        """pid 必须来自厂商接口；接口不可用时放弃，不按进程名猜。"""
        target = make_target()
        target.platform._mumu12_instances.return_value = None
        with patch('psutil.Process') as proc:
            self.assertFalse(target.force_kill(lambda: None))
        proc.assert_not_called()

    def test_kills_instance_process_not_main_program(self):
        """终止的是实例进程，不是多开共享的 GUI 主程序。"""
        target = make_target()
        target.platform._mumu12_instances.return_value = {
            '1': {'is_process_started': True, 'pid': 24648}
        }
        process = fake_process(24648, MUMU_DEVICE)
        with patch('psutil.Process', return_value=process):
            self.assertTrue(target.force_kill(lambda: None))
        process.kill.assert_called_once_with()

    def test_rejects_process_outside_emulator_directory(self):
        """PID 重用时可能指到别的程序，必须拒绝终止。"""
        target = make_target()
        target.platform._mumu12_instances.return_value = {
            '1': {'is_process_started': True, 'pid': 24648}
        }
        process = fake_process(24648, FOREIGN_EXE)
        with patch('psutil.Process', return_value=process):
            with self.assertRaises(Exception) as ctx:
                target.force_kill(lambda: None)
        self.assertIn('不在模拟器安装目录内', str(ctx.exception))
        process.kill.assert_not_called()

    def test_path_check_is_separator_agnostic(self):
        """路径白名单判断必须与宿主分隔符无关。

        2026-12-08 CI 实测：Linux runner 上被测路径是 Windows 风格
        （D:\\...\\MuMuNxMain.exe），而 os.path.dirname 不按反斜杠切分，
        安装根目录退化成空串，白名单直接失效——防护形同虚设。
        这条用 Windows 风格路径在任意平台上都要求拒绝外部进程。
        """
        target = make_target()  # identity 里是 Windows 风格路径
        target.platform._mumu12_instances.return_value = {
            '1': {'is_process_started': True, 'pid': 24648}
        }
        process = fake_process(24648, FOREIGN_EXE)
        with patch('psutil.Process', return_value=process):
            with self.assertRaises(Exception) as ctx:
                target.force_kill(lambda: None)
        self.assertIn('不在模拟器安装目录内', str(ctx.exception))
        process.kill.assert_not_called()

    def test_sibling_emulator_directory_is_rejected(self):
        """同盘不同安装目录的进程也必须拒绝，不能只比较盘符。"""
        target = make_target()
        target.platform._mumu12_instances.return_value = {
            '1': {'is_process_started': True, 'pid': 24648}
        }
        process = fake_process(24648, r'D:\mumu模拟器\别的模拟器\nx_device\x.exe')
        with patch('psutil.Process', return_value=process):
            with self.assertRaises(Exception):
                target.force_kill(lambda: None)
        process.kill.assert_not_called()

    def test_process_already_gone_counts_as_success(self):
        """进程已经没了，目标状态（已停止）本身就达成了。"""
        target = make_target()
        target.platform._mumu12_instances.return_value = {
            '1': {'is_process_started': True, 'pid': 24648}
        }
        with patch('psutil.Process', side_effect=psutil.NoSuchProcess(24648)):
            self.assertTrue(target.force_kill(lambda: None))

    def test_cancel_is_honored(self):
        """用户点停止后必须立刻放手，不再执行终止。"""
        target = make_target()
        target.platform._mumu12_instances.return_value = {
            '1': {'is_process_started': True, 'pid': 24648}
        }
        process = fake_process(24648, MUMU_DEVICE)

        def cancelled():
            raise RuntimeError('用户取消了恢复')

        with patch('psutil.Process', return_value=process):
            with self.assertRaises(RuntimeError):
                target.force_kill(cancelled)
        process.kill.assert_not_called()

    def test_non_mumu_platform_refuses(self):
        """其它平台没有经过验证的实例 pid，必须拒绝而不是乱杀。"""
        target = make_target(kind='LDPlayer9')
        self.assertFalse(target.force_kill(lambda: None))

    def test_access_denied_is_reported_not_swallowed(self):
        """无权限时必须抛错让上层放弃，不能装作已经终止。"""
        target = make_target()
        target.platform._mumu12_instances.return_value = {
            '1': {'is_process_started': True, 'pid': 24648}
        }
        process = fake_process(24648, MUMU_DEVICE)
        process.kill.side_effect = psutil.AccessDenied(24648)
        with patch('psutil.Process', return_value=process):
            with self.assertRaises(Exception) as ctx:
                target.force_kill(lambda: None)
        self.assertIn('手动关闭模拟器', str(ctx.exception))


if __name__ == '__main__':
    unittest.main()
