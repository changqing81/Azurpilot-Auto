import json
import os
import re
import shutil
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta

import inflection
from cached_property import cached_property

from module.base.decorator import del_cached_property
from module.base.ssh import clear_ssh_host_key
from module.config.config import AzurLaneConfig, TaskEnd
from module.config.deep import deep_get, deep_set
from module.config.time_source import now as current_time
from module.config.utils import (
    DEFAULT_CONFIG_NAME,
    ensure_time,
    filepath_i18n,
    get_server_last_update,
    get_server_next_update,
    read_file,
)
from module.exception import *
from module.handler.emulator_crash_guard import CrashGuard
from module.handler.emulator_recovery import EmulatorRecovery
from module.device.session import DeviceSessionExpired, RecoveryStopped
from module.handler.task_failure_protection import (
    PROTECTION_EXEMPT_TASKS,
    RESTART_OPERATION_TIMEOUT,
    Watchdog,
    emulator_op_with_timeout,
)
from module.logger import logger
from module.notify import handle_notify, notify_webui

# 缓存 i18n 任务名查找
_i18n_task_names = None
def _get_task_display_name(task_command):
    """从 i18n 获取任务的本地化显示名，找不到则返回英文名"""
    global _i18n_task_names
    if _i18n_task_names is None:
        _i18n_task_names = {}
        try:
            # 优先使用 deploy.yaml 中配置的语言，否则默认 zh-CN
            deploy_cfg = read_file('./config/deploy.yaml')
            lang = 'zh-CN'
            if isinstance(deploy_cfg, dict):
                lang = deploy_cfg.get('Language', 'zh-CN')
        except Exception:
            lang = 'zh-CN'

        try:
            i18n_file = filepath_i18n(lang)
            if os.path.exists(i18n_file):
                with open(i18n_file, encoding='utf-8') as f:
                    data = json.load(f)
                _i18n_task_names = {
                    k: v.get('name', k)
                    for k, v in data.get('Task', {}).items()
                }
        except Exception:
            pass
    return _i18n_task_names.get(task_command, task_command)



# 游戏维护期间关闭模拟器时，查询服务器状态的间隔（秒）。
# 开服时间只能靠轮询发现，间隔越短发现越早，请求也越频繁。
MAINTENANCE_POLL_SECONDS = 60
# 关着模拟器等开服的最长时长（小时）：超过就放弃关闭等待，交回调度器处理，
# 避免服务器状态接口异常导致模拟器整夜不开。
MAINTENANCE_MAX_WAIT_HOURS = 24
# 「服务器已开服」绿色横幅的停留时长（秒）。实例写完这份状态就不再管它，
# 由 WebUI 按这个 TTL 自行隐藏，避免残留状态文件让横幅一直亮着。
MAINTENANCE_OPENED_TTL = 8


class AzurLaneAutoScript:
    stop_event: threading.Event = None

    def __init__(self, config_name=DEFAULT_CONFIG_NAME):
        logger.hr('Start', level=0)
        self.config_name = config_name
        # 跳过启动后的第一次 Restart 任务
        self.is_first_task = True
        # 任务失败计数器，key 为任务名，value 为连续失败次数
        self.failure_record = {}
        # 连续卡死/ADB 离线计数，用于判断是否需要重启模拟器
        self.consecutive_game_stuck = 0
        self.consecutive_adb_offline = 0
        # 未预期异常连续计数，先重启游戏，连续多次才重启模拟器
        self.consecutive_unexpected_error = 0
        # ScriptError 连续计数，重试 3 次后才退出（代码 bug 缓冲）
        self.script_error_count = 0
        # 上次计划重启模拟器的时间戳
        self.last_emulator_restart_time = time.monotonic()
        # 最近一次任务执行的错误原因（异常类名），供失败保护模块使用
        self._last_task_error: str | None = None
        # 模拟器启停操作锁：防止主线程（_try_restart_emulator / app_restart）和
        # 看门狗线程（Watchdog._recover）并发操作模拟器导致进程状态竞态
        self._emulator_lock = threading.Lock()
        # 任务失败保护：失败记录跟踪器 + 看门狗守护线程
        from module.handler.task_failure_protection import TaskFailureTracker
        self.failure_tracker = TaskFailureTracker(config_name)
        self.watchdog = Watchdog(self)
        # 模拟器卡死保护：独立守护线程，通过 ADB 心跳探测判定「底层通信彻底失效」。
        # Watchdog 记录任务超时；CrashGuard 复核通信故障并请求退出旧任务。
        # 唯一恢复协调器在旧任务栈退出后执行实例级恢复。
        self.recovery = EmulatorRecovery(self)
        self.crash_guard = CrashGuard(self)
        # 任务失败保护自动关闭的任务名集合（运行时禁用列表）。
        # 命中此列表的任务在 ``get_next_task`` 阶段直接跳过，
        # 确保被保护关闭的任务不会再被调度，即使配置尚未持久化。
        self._disabled_tasks_by_protection: set = set()
        # 任务预热实测耗时（秒）；None 表示尚无实测，用配置 WarmupMinutes 兜底。
        # 「冷启动（模拟器曾关闭）」与「仅启动游戏（模拟器保持运行）」耗时差异大，分别记录。
        self._warmup_measured_cold_seconds = None       # 模拟器曾关闭（冷启动）
        self._warmup_measured_game_only_seconds = None  # 模拟器保持运行，仅启动游戏
        # 渠道服悬浮球会话标志：调度器启动/游戏重启后仅处理一次
        self._channel_float_done = False
        # 维护等待标志：主线程在静默轮询开服（可能数小时），供 Watchdog
        # 跳过心跳/超时检测。维护期间轮询循环刻意不打日志，若不置位，
        # Watchdog 会每 30 秒刷一条「无日志输出」误报（2026-11-12）。
        self._maintenance_waiting = False
        # 维护等待开始时间戳（epoch 秒），供状态文件与 WebUI 计算已等待时长
        self._maintenance_since = 0.0

    @cached_property
    def recovery(self):
        """测试或工具绕过构造器时也使用同一恢复协调器。"""
        return EmulatorRecovery(self)

    def _error_task_display(self, command, exc=None):
        """获取错误推送用的任务显示名：优先读异常携带的子任务标记。

        聚合调度（大世界智能调度/岛屿计划）代跑子任务出错时，异常对象上
        带有子任务名标记（见 module.exception.mark_task_on_exception），
        比调度器传入的父任务名更能反映真实出错位置（如智能调度代跑侵蚀1
        出错时应报"侵蚀1"而不是"智能调度"），因此优先采用。

        Args:
            command (str): 调度器传入的任务方法名（下划线或驼峰形式均可）。
            exc (BaseException): 触发推送的异常对象，可能携带子任务标记。

        Returns:
            str: 任务的本地化显示名；获取失败时降级返回英文任务名。
        """
        task_name = None
        try:
            # 1) 优先取异常对象上的子任务标记（代跑场景的真实出错任务）
            if exc is not None:
                task_name = get_task_from_exception(exc)
            # 2) 退回调度器传入的任务名（统一转驼峰，与 i18n 的 Task 键一致）
            if not task_name:
                task_name = inflection.camelize(command)
            # 3) 翻译成本地化显示名（如 OpsiHazard1Leveling → 侵蚀1练级）
            return _get_task_display_name(task_name)
        except Exception:
            # 任务名获取链路任何一步失败都降级为原始英文名，保证推送可发
            return command or '未知任务'

    def _error_notify(self, command, title, content, exc=None):
        """发送错误推送：正文开头注入【当前任务名】前缀。

        通过 _error_task_display() 解析当前任务（含代跑子任务标记），
        将正文改写为"【任务显示名】原始错误信息"后走原 handle_notify
        通道发送。前缀拼接包在 try/except 里：任何环节失败都降级为
        原样发送，绝不因为拼接任务名而吞掉原本的错误推送。

        Args:
            command (str): 调度器传入的任务方法名。
            title (str): 原推送标题（不注入任务名，避免超出渠道标题长度限制）。
            content (str): 原推送正文。
            exc (BaseException): 触发推送的异常对象，用于提取子任务标记。
        """
        try:
            task_display = self._error_task_display(command, exc)
            content = f'【{task_display}】{content}'
        except Exception:
            # 拼接前缀失败时保持原文发送，推送本身不能被影响
            pass
        handle_notify(self.config.Error_OnePushConfig, title=title, content=content)

    def _try_restart_emulator(self, source=None):
        """旧任务栈已退出后提交一轮恢复；所有入口共享实例预算。

        重启失败、冷却和熔断会停止当前配置，避免全局异常处理继续重启。
        """
        if source is None:
            error = getattr(self, '_last_task_error', '')
            # 设备已失去响应（ADB 离线 / 原生 IPC 超时）都按"离线"处理，
            # 由 Error.AdbOfflineRestart 管辖，而不是落到通用 HandleError。
            source = 'offline' if error in ('EmulatorNotRunningError', 'NativeIpcTimeout') else 'error'
            if error in ('GameStuckError', 'GameTooManyClickError'):
                source = 'game'
        self.consecutive_adb_offline += 1
        try:
            return self.recovery.restart(source)
        except RecoveryCoolingDown:
            # 冷却中不是恢复失败：剩余秒数要留给调度器决定等多久。
            # 这里吞成 False 会让 device 属性一律报「本轮恢复未成功」，
            # 于是退避 20 秒一轮反复重建 Device，注定再次撞上同一条冷却。
            raise
        except RecoveryFailed as e:
            # 设备侧恢复失败（停不下来、起不来、超时、预算耗尽）不是脚本的错。
            # 返回 False 让调用方按既有退避逻辑重试，绝不终止调度进程。
            logger.error(f'[Alas] 本轮模拟器恢复未成功，稍后重试: {e}')
            return False
        except RecoveryStopped:
            # 人为终止条件（开关被关闭、请求被取消）仍按约定停止配置。
            for name in ('watchdog', 'crash_guard'):
                guard = self.__dict__.get(name)
                if guard is not None:
                    guard.stop()
            raise

    def _wait_recovery_cooldown(self, exc):
        """冷却期主动等到点，避免 20 秒一轮的无效探测把日志刷满。

        冷却期内没有执行任何启停动作，此时重建 Device 只会重复失败：
        每轮 5 个端口的设备探测约 10 秒，却注定被同一条预算记录拦下。
        按剩余秒数分段睡眠，同时保持对停止事件的响应。

        Args:
            exc (RecoveryCoolingDown): 携带 remain 秒数与预算记录路径。
        """
        total = max(1, int(getattr(exc, 'remain', 1)) + 1)
        record = getattr(exc, 'record', None)
        logger.warning(
            f'[Alas] 模拟器恢复冷却中，{total} 秒后重试（本轮未执行任何启停动作）'
            + (f'；预算记录 {record}' if record else '')
        )
        deadline = time.monotonic() + total
        # stop_event 声明为类属性（默认 None），外部注入时才在实例字典里，
        # 所以必须用 getattr：直接查 __dict__ 会漏掉类默认值导致无法响应停止。
        event = getattr(self, 'stop_event', None)
        while True:
            remain = deadline - time.monotonic()
            if remain <= 0:
                return
            if event is not None:
                if event.wait(min(5.0, remain)):
                    logger.info('[Alas] 冷却等待期间收到停止信号')
                    return
            else:
                time.sleep(min(5.0, remain))

    def _wait_adb_ready_after_restart(self):
        """只验证系统就绪，不在探测中创建 Device 或嵌套启动模拟器。"""
        return self.recovery.probe().ready(self.recovery.cancel, timeout=300)

    def _start_emulator_after_long_wait(self):
        """
        长时间等待关闭模拟器后，显式启动模拟器。

        这是省资源功能的正常恢复路径，不受 ADB 离线重启开关和次数限制。

        Returns:
            bool: 启动成功返回 True，失败返回 False。
        """
        logger.hr('[Alas] 长时间等待后启动模拟器', level=1)
        try:
            from module.device.platform import Platform

            platform = Platform(self.config, connect=False)
            if platform.emulator_instance is None:
                logger.warning('[Alas] 未找到模拟器实例，无法在长时间等待后启动模拟器')
                return False

            if emulator_op_with_timeout(
                platform.emulator_start,
                timeout=RESTART_OPERATION_TIMEOUT,
                operation_name='长时间等待后启动模拟器',
            ):
                logger.info('[Alas] 长时间等待后模拟器启动完成')
                if 'device' in self.__dict__:
                    del_cached_property(self, 'device')
                return True

            logger.warning('[Alas] 长时间等待后启动模拟器失败，继续调度恢复流程')
            return False
        except EmulatorOpBusy as e:
            # 与 _try_restart_emulator 同理：已有启停操作在跑时不要插队，
            # 否则会打断对方正在进行的冷启动
            logger.warning(f'[Alas] 已有模拟器启停操作在进行，跳过本次启动：{e}')
            return False
        except Exception as e:
            logger.warning(f'[Alas] 长时间等待后启动模拟器失败，继续调度恢复流程: {e}')
            return False

    def _log_poll_error_once(self, error):
        """维护等待中的轮询失败只提示一次，之后降级为 debug。

        维护通常持续几个小时，接口或网络抽风时会每轮都失败；每次都打
        WARNING 会把日志区刷满，而"仍在等"这件事本身没有变化。

        Args:
            error (Exception): 本次轮询抛出的异常。
        """
        if not getattr(self, '_poll_error_reported', False):
            logger.warning(f'[Alas] 服务器状态查询失败，继续等待开服: {error}')
            self._poll_error_reported = True
        else:
            logger.debug(f'[Alas] 服务器状态查询仍然失败: {error}')

    @contextmanager
    def _maintenance_wait(self, emulator_closed=False):
        """标记当前处于维护等待：主线程在静默轮询开服，不是卡死。

        维护可能持续数小时，而两条等待路径（关模拟器轮询 / 开模拟器轮询）
        都刻意不打日志以免刷屏。`watchdog.deactivate()` 要等任务返回才执行，
        所以 Watchdog 整段时间都认为「任务执行中 + 无日志输出」，会每
        `WATCHDOG_CHECK_INTERVAL` 秒（30 秒）刷一条 WARNING，把真正的
        日志全淹掉（2026-11-12：持续一小时 120+ 条）。

        置位窗口内 Watchdog 跳过心跳告警、任务超时与强制定时重启。
        用 try/finally 保证异常、超时、停止信号三种退出都会清掉标志。
        """
        self._maintenance_waiting = True
        self._maintenance_since = time.time()
        self._write_maintenance_state(emulator_closed=emulator_closed)
        opened = False
        try:
            yield
            # 正常退出 = 等到开服（异常/停止信号走 finally 的清除分支）。
            # 写一份「已开服」状态留给 WebUI 亮绿色横幅，由它按 TTL 自行隐藏。
            opened = True
        finally:
            self._maintenance_waiting = False
            self._maintenance_since = 0.0
            if opened:
                self._write_maintenance_state(
                    emulator_closed=emulator_closed, opened=True
                )
            else:
                self._clear_maintenance_state()

    def _maintenance_state_path(self):
        """维护状态文件路径：WebUI 是独立进程，只能靠文件读这份状态。

        取不到 config_name 时返回 None：状态文件是纯展示信息，用
        SimpleNamespace 之类的轻量替身对象调用维护等待（单测、工具脚本）时
        不该因为缺这一个字段就把主流程带崩。
        """
        name = getattr(self, 'config_name', None)
        if not name:
            return None
        return os.path.join('log', f'{name}.maintenance.json')

    def _maintenance_server_name(self):
        """当前配置的服务器名，读不到返回空串（不影响等待本身）。

        注意：`self.config` 是 cached_property，取不到时会 `exit(1)`（SystemExit
        不是 Exception 子类），所以这里必须连 BaseException 一起兜住——
        但只兜读取失败，不能吞掉 KeyboardInterrupt 之外的退出语义。
        """
        try:
            return str(self.config.Emulator_ServerName or '')
        except SystemExit:
            return ''
        except Exception:
            return ''

    def _write_maintenance_state(self, emulator_closed=False, opened=False):
        """写维护状态供 WebUI 展示（横幅：已等待时长 / 下次查询倒计时）。

        Args:
            emulator_closed (bool): 等待时模拟器是否已关闭。决定横幅描述的
                措辞（"模拟器已关闭" vs "模拟器保持运行"）。
            opened (bool): True 表示维护已结束、服务器开服。WebUI 据此把
                横幅切成绿色"服务器已开服"，停留 MAINTENANCE_OPENED_TTL 秒
                后自行隐藏（不需要实例再写一次文件）。

        写失败只降级 debug：这是纯展示信息，不能反过来影响维护等待。
        """
        now = time.time()
        payload = {
            'waiting': not opened,
            'opened': bool(opened),
            'since': self._maintenance_since or now,
            'last_poll': now,
            'finished_at': now if opened else 0.0,
            'poll_seconds': MAINTENANCE_POLL_SECONDS,
            'server': self._maintenance_server_name(),
            'emulator_closed': bool(emulator_closed),
        }
        path = self._maintenance_state_path()
        if not path:
            return
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'w', encoding='utf-8') as f:
                json.dump(payload, f, ensure_ascii=False)
        except OSError as e:
            logger.debug(f'[维护等待] 状态文件写入失败（不影响等待）: {e}')

    def _clear_maintenance_state(self):
        """清除维护状态文件：WebUI 据此隐藏横幅。"""
        path = self._maintenance_state_path()
        if not path:
            return
        try:
            os.remove(path)
        except OSError:
            pass

    def _close_emulator_for_maintenance(self, checker):
        """服务器维护中时关闭模拟器，关着轮询到开服。

        背景：维护期间游戏登录不了，旧逻辑是模拟器一直开着、用 HTTP 轮询
        服务器状态（ServerChecker），开服后 task_call('Restart')。模拟器白占
        几个小时内存和 CPU。开启 EmulatorOptimization.CloseEmulatorDuringMaintenance
        后改为：先关模拟器，再关着轮询（查询走 HTTP，不需要模拟器），开服后
        交给 Restart 拉起并登录。

        只处理本地可管理的模拟器实例：远程设备（无线 ADB / SSH）没有可关闭的
        进程，直接返回 False 走原有等待逻辑。

        Args:
            checker (ServerChecker): 服务器状态检查器。

        Returns:
            bool: True 表示本次确实关闭过模拟器且服务器已恢复可用，调用方必须
                调用 task_call('Restart') 把模拟器拉起来；False 表示没有关闭，
                调用方按原有逻辑 wait_until_available()。
        """
        if not getattr(self.config, 'EmulatorOptimization_CloseEmulatorDuringMaintenance', False):
            return False
        if checker.is_available():
            return False
        if 'device' not in self.__dict__:
            # 设备还没初始化，说明模拟器本来就没在跑，没有可关的东西
            return False
        try:
            emulator_instance = self.device.emulator_instance
        except Exception as e:
            logger.warning(f'[Alas] 维护期间读取模拟器实例失败，按常规等待: {e}')
            return False
        if emulator_instance is None:
            logger.info('[Alas] 远程设备没有可关闭的本地模拟器实例，按常规等待维护结束')
            return False

        from module.base.resource import release_resources

        logger.hr('[Alas] 游戏维护中，关闭模拟器等待开服', level=1)
        release_resources()
        self.device.release_during_wait()
        try:
            stopped = bool(self.device.emulator_stop())
        except Exception as e:
            logger.warning(f'[Alas] 维护期间关闭模拟器失败，按常规等待: {e}')
            stopped = False
        # 关成功必须丢掉设备缓存，否则后续代码会拿着断开的连接继续操作；
        # 关失败也要丢，下次访问会重建。
        del_cached_property(self, 'device')
        if not stopped:
            logger.warning('[Alas] 维护期间关闭模拟器失败，保持模拟器运行继续等待')
            return False

        logger.info(
            f'[Alas] 已关闭模拟器，每 {MAINTENANCE_POLL_SECONDS} 秒查询一次服务器状态，'
            '开服后自动启动'
        )
        started_at = time.monotonic()
        self._poll_error_reported = False
        with self._maintenance_wait(emulator_closed=True):
            while True:
                # 整个轮询体都必须兜住异常：等待期间任何一处抛出去，都会落到调度器
                # 的全局异常处理、把已经关掉的模拟器丢在"已关闭"状态里跑飞。
                # 查询失败只提示一次，后续降级 debug，免得维护期间刷屏。
                try:
                    if checker.is_available():
                        logger.info('[Alas] 服务器已开服，准备启动模拟器')
                        return True
                except Exception as poll_error:
                    self._log_poll_error_once(poll_error)
                if self.stop_event is not None and self.stop_event.is_set():
                    logger.info('[Alas] 检测到更新事件，停止维护等待（模拟器保持关闭）')
                    return True
                if time.monotonic() - started_at > MAINTENANCE_MAX_WAIT_HOURS * 3600:
                    logger.warning(
                        f'[Alas] 关闭模拟器等待已超过 {MAINTENANCE_MAX_WAIT_HOURS} 小时仍未开服，'
                        '放弃关闭等待，交回调度器处理'
                    )
                    return True
                if self.stop_event is not None:
                    self.stop_event.wait(MAINTENANCE_POLL_SECONDS)
                else:
                    time.sleep(MAINTENANCE_POLL_SECONDS)
                try:
                    checker.check_now()
                except Exception as poll_error:
                    self._log_poll_error_once(poll_error)
                # 刷新状态文件：WebUI 横幅的「下次查询」倒计时按 last_poll 推算
                self._write_maintenance_state(emulator_closed=True)

    def _long_wait_close_emulator_minutes(self):
        """读取「长时间等待时关闭模拟器」的等待阈值（分钟）。

        配置项 EmulatorSettings.EmulatorOptimization.CloseEmulatorLongWaitMinutes
        是自由填写的输入框，前端校验只在 GUI 生效，因此这里做兜底：读不到、
        非数字、小于 1 一律回落到默认 180 分钟（即改造前硬编码的 3 小时），
        避免脏配置把模拟器关得过于频繁或永不关闭。

        Returns:
            int: 触发关闭模拟器所需的等待时长，单位分钟。
        """
        try:
            minutes = int(
                getattr(self.config, 'EmulatorOptimization_CloseEmulatorLongWaitMinutes', 180)
            )
        except (TypeError, ValueError):
            return 180
        return minutes if minutes >= 1 else 180

    def _warmup_lead_seconds(self, cold):
        """按场景计算任务预热提前量（秒）。

        有实测记录时用「上次实测 + 2 分钟」，否则回退配置
        EmulatorSettings.EmulatorOptimization.WarmupMinutes。
        预留 2 分钟余量，使游戏就绪后仅空转约 2 分钟：既不会延误任务，也不过度提前空转。

        Args:
            cold (bool): True 为冷启动场景（模拟器曾关闭），False 为仅启动游戏。

        Returns:
            int: 提前量（秒）。
        """
        measured = (
            self._warmup_measured_cold_seconds if cold
            else self._warmup_measured_game_only_seconds
        )
        if measured:
            return measured + 120
        minutes = int(getattr(self.config, 'EmulatorOptimization_WarmupMinutes', 15) or 15)
        return max(minutes, 1) * 60

    @staticmethod
    def _warmup_duration_text(seconds):
        """把秒数格式化为人类可读的耗时文本，如 '3 分 15 秒'。"""
        seconds = max(0, int(seconds))
        h, m = divmod(seconds, 3600)
        m, s = divmod(m, 60)
        if h:
            return f'{h} 小时 {m} 分 {s} 秒'
        if m:
            return f'{m} 分 {s} 秒'
        return f'{s} 秒'

    def _warmup_prestart(self, *, cold):
        """同步执行任务预热：启动资源 → 建立设备连接 → 启动并登录到主界面。

        整段收敛异常、绝不外抛：失败（返回 False）由调用方走与现状一致的
        task_call('Restart') 兜底恢复，避免落入 loop() 全局兜底触发的
        「全模拟器重启 + 指数退避」，把刚启动/登录一半的模拟器再杀一遍。

        Args:
            cold (bool): True 为冷启动场景（模拟器此前已关闭，需先启动模拟器）；
                调用前其 device 缓存应已被删除，此方法负责重建并等待 ADB 就绪。

        Returns:
            bool: 预热成功（资源已启动并登录到主界面）返回 True，失败返回 False。
        """
        from module.device.device import Device
        from module.handler.login import LoginHandler

        start = current_time()
        try:
            if cold:
                if not self._start_emulator_after_long_wait():
                    return False
            # 构建 device：优先复用已缓存的实例（cached_property 已缓存时不再执行
            # getter）；冷启动场景 device 已被删除，须直接构造 Device 并写回缓存，
            # 供 loop() 与后续任务复用。切勿在此触发 self.device 属性——其 getter
            # 在初始化失败时会 exit(1) 杀死调度器，而这里应返回 False 走 Restart 兜底。
            if 'device' in self.__dict__:
                device = self.device
                device.config = self.config  # 防旧缓存持有重载前的 config
            else:
                device = Device(config=self.config)
                self.__dict__['device'] = device
            # 与 Restart 任务一致的耐性启动与登录流程（含重试、观察、登录宽容时间）
            LoginHandler(self.config, device=device).app_restart()
            seconds = (current_time() - start).total_seconds()
            attr = (
                '_warmup_measured_cold_seconds' if cold
                else '_warmup_measured_game_only_seconds'
            )
            setattr(self, attr, seconds)
            logger.hr('[预热] 提前启动完成（模拟器/游戏 + 登录成功）', level=2)
            logger.info(
                f'[预热] 本次启动耗时 {self._warmup_duration_text(seconds)}，'
                f'下次该场景将提前 {self._warmup_duration_text(seconds + 120)} 启动'
            )
            return True
        except Exception as e:
            logger.warning(f'[预热] 任务预热失败，回退到 Restart 恢复: {e}')
            return False

    @cached_property
    def config(self):
        try:
            config = AzurLaneConfig(config_name=self.config_name)
            return config
        except RequestHumanTakeover:
            logger.error_context(
                title='配置初始化需要人工介入',
                reason='配置加载或配置校验未通过，自动修复无法继续。',
                impact='调度器无法启动。',
                action='检查配置文件和最近一次错误堆栈，修正配置后重新启动。',
                level=50,
            )
            exit(1)
        except Exception as e:
            logger.exception_context(
                title='配置初始化失败', exc=e,
                impact='调度器无法启动。',
                action='检查 config 目录中的配置格式、参数名称和文件权限。',
                level=50,
            )
            exit(1)

    @cached_property
    def device(self):
        try:
            from module.device.device import Device
            try:
                device = Device(config=self.config, auto_start_emulator=False)
            except EmulatorNotRunningError:
                # 区分两种"没能重启"：用户不允许恢复（人为终止，按约定停止配置），
                # 与设备本轮恢复失败（设备问题，退避后重试，绝不终止脚本进程）。
                if not self._try_restart_emulator(source='offline'):
                    if not self.recovery.allowed('offline'):
                        raise RecoveryStopped('模拟器离线且未允许自动恢复')
                    raise RecoveryFailed('模拟器离线且本轮恢复未成功，稍后重试')
                device = Device(config=self.config, auto_start_emulator=False)
            return device
        except RequestHumanTakeover:
            logger.error_context(
                title='设备初始化需要人工介入',
                reason='设备连接或设备参数校验未通过，自动修复无法继续。',
                impact='调度器无法控制模拟器。',
                action='确认模拟器已启动、ADB 可用且分辨率为 1280x720，然后重新启动。',
                level=50,
            )
            exit(1)
        except RecoveryFailed:
            # 设备侧恢复失败不是配置错误：原样上抛，由调度循环退避重试。
            # 历史缺陷（2026-10-26 04:42）：这里被下方 except Exception 抓住
            # 后走 exit(1)，模拟器恢复失败一次就杀死整个调度进程，停机 3.5 小时
            # （04:42:39 → 08:13:30 无任何日志）。恢复失败本属设备侧问题，
            # 7x24 场景下必须靠退避重试自愈，而不是终止进程。
            raise
        except Exception as e:
            logger.exception_context(
                title='设备初始化失败', exc=e,
                impact='调度器无法控制模拟器。',
                action='检查模拟器、ADB 连接和当前截图/控制方案配置。',
                level=50,
            )
            exit(1)

    @property
    def checker(self):
        """构造服务器状态检查器；查询失败降级为"未知状态"，不终止调度。

        检查器只用于回答"服务器是否在维护"，属于辅助信息：网络抖动、
        API 超时、代理不可达都会让构造期的那次查询抛异常。这类失败
        并不影响挂机本身，因此绝不能像历史实现那样 exit(1) 杀掉整个
        调度进程（2026-10-26 事故同一模板：device 属性因 RecoveryFailed
        走 exit(1)，停机 3.5 小时）。

        ServerChecker.__init__ 内部会立即执行一次 check_now()，其抛出的
        ReadTimeout / TooManyRedirects 等不属于 ConnectionError 子类，
        不会被 _load_server 的 (ConnectionError, ConnectTimeout) 分支吸收，
        而是原样逸出——实测确认。这里捕获后返回 None，由调用方按"未知"
        处理，下一次访问会重新构造并再次尝试。

        实现说明：不用 @cached_property，因为它会在函数返回后无条件写缓存
        （连 None 一起写，实测确认），网络恢复后就再也不会重建 —— 降级会
        变成永久失效。这里用显式缓存，只在构造成功时写入。
        """
        from module.server_checker import ServerChecker

        cached = self.__dict__.get('_checker_instance')
        if cached is not None:
            return cached
        try:
            instance = ServerChecker(server=self.config.Emulator_ServerName)
        except Exception as e:
            logger.warning(
                f'[服务器检查] 初始化失败，本次跳过服务器状态检查（不影响挂机）: {e}'
            )
            return None
        self.__dict__['_checker_instance'] = instance
        return instance

    def _check_sensitive_exit(self, command, error):
        """
        检查当前任务是否为敏感任务，如果是则直接退出。

        敏感任务出错时不做任何重启或恢复，完全停止 Alas 运行。

        Args:
            command (str): 任务方法名（下划线形式，如 opsi_cross_month）。
            error (Exception): 触发的异常对象。

        Returns:
            bool: True 表示已退出（不会返回），False 表示非敏感任务，继续原有逻辑。
        """
        task_name = inflection.camelize(command)
        sensitive = self.config.cross_get(
            keys=f'{task_name}.Scheduler.Sensitive', default=False
        )
        if not sensitive:
            return False

        logger.error_context(
            title=f'敏感任务失败，禁止自动重启（{task_name}）',
            reason=f'任务抛出了 {type(error).__name__}，且该任务被配置为重启敏感任务。',
            impact='为避免状态或数据损坏，AzurPilot 将停止运行。',
            action='查看错误现场并手动确认游戏状态；修复配置或根因后再启动。',
            exc=error,
            level=50,
        )
        # 错误推送正文注入【当前任务名】前缀（_error_notify 内部含降级保护）
        self._error_notify(
            command,
            title=f"AzurPilot <{self.config_name}> 敏感任务出错",
            content=f"<{self.config_name}> 敏感任务 `{task_name}` 出错，AzurPilot 已停止运行\n{error}",
            exc=error,
        )
        notify_webui(
            self.config_name,
            title=f"敏感任务 {task_name} 出错喵！AzurPilot 已停止喵！",
            content=f"因为 {task_name} 是敏感任务，出错后不会重启喵~\n{error}",
        )
        exit(1)

    def _check_task_failure_protection(self, task: str, success) -> bool:
        """检查并执行任务失败保护。

        当用户启用了 ``TaskFailureProtection`` 时，在时间窗口内同一错误原因
        累计达到阈值则自动关闭该任务（设置 ``Scheduler.Enable = False``），
        并生成通知供 WebUI 弹窗展示。

        Args:
            task: 任务名称（如 ``Main``）。
            success: ``run()`` 的返回值（True / False / 'recoverable'）。

        Returns:
            如果任务被自动关闭返回 True，否则返回 False。
        """
        try:
            if not self.config.TaskFailureProtection_Enable:
                return False
        except Exception:
            return False

        # 任务成功时不记录失败
        if success == True:
            return False

        # 获取错误原因
        reason = self._last_task_error or 'UnknownError'

        max_failures = int(self.config.TaskFailureProtection_MaxFailures)
        time_window = int(self.config.TaskFailureProtection_TimeWindowHours)

        # 定期清理过期记录
        self.failure_tracker.cleanup_old_failures(time_window)

        # 记录本次失败
        count = self.failure_tracker.record_failure(task, reason)

        # 系统恢复关键任务豁免自动关闭（如 Restart）：Restart 是所有恢复路径
        # 的基石（游戏未运行/卡死/异常均依赖 task_call('Restart')），且 GUI 中
        # 该开关设计上不可关闭（override.yaml 仅有 true 选项），一旦被自动关闭，
        # 游戏永远无法启动且用户无恢复手段。此类任务失败达到 3 次时由调度器
        # 的连续失败退出逻辑终止程序，请求人工介入。
        if task in PROTECTION_EXEMPT_TASKS:
            logger.warning(
                f'[Alas] 任务 `{task}` 是系统恢复关键任务，失败保护不会自动关闭它'
                f'（当前累计 {count}/{max_failures} 次）'
            )
            return False

        # 检查是否达到阈值
        if self.failure_tracker.should_disable_task(task, reason, max_failures, time_window):
            logger.warning(
                f'[Alas] 任务失败保护触发：任务 `{task}` 因 `{reason}` '
                f'在 {time_window} 小时内失败 {count}/{max_failures} 次，'
                f'正在自动关闭该任务'
            )

            # 关闭任务：设置 Scheduler.Enable = False
            self.config.modified[f'{task}.Scheduler.Enable'] = False
            self.config.save()

            # 加入运行时禁用列表，即使配置持久化未生效也确保不再调度该任务
            self._disabled_tasks_by_protection.add(task)

            # 生成通知
            self.failure_tracker.add_notification(task, reason, count)

            # 推送通知（仅当 PushNotify 开启时发送）
            try:
                push_enabled = self.config.TaskFailureProtection_PushNotify
            except Exception:
                push_enabled = False

            task_display = _get_task_display_name(task)

            # 汇总所有未读通知，构造暂停任务列表
            all_unread = self.failure_tracker.get_unread_notifications()
            paused_tasks = [
                _get_task_display_name(n.get('task', ''))
                for n in all_unread
            ]
            paused_count = len(paused_tasks)
            paused_list = '、'.join(paused_tasks)

            title = (
                f"[AzurPilot] <{self.config_name}> {paused_count} 个任务已自动关闭"
                if paused_count > 1
                else f"[AzurPilot] <{self.config_name}> 1 个任务已自动关闭"
            )

            if push_enabled:
                content = (
                    f"<{self.config_name}> 本次任务 {task_display} 因 {reason} "
                    f"连续失败 {count} 次已自动关闭。\n\n"
                    f"当前共暂停 {paused_count} 个任务：{paused_list}\n\n"
                    f"请检查各任务配置后重新启用。"
                )
                handle_notify(
                    self.config.Error_OnePushConfig,
                    title=title,
                    content=content,
                )

            notify_webui(
                self.config_name,
                title=title,
                content=f"当前共暂停 {paused_count} 个任务：{paused_list}",
            )

            # 重置该任务的失败计数器，避免下次启用后立即触发
            deep_set(self.failure_record, keys=task, value=0)
            self._last_task_error = None
            return True

        return False

    def handle_channel_float(self):
        """处理渠道服（4399）启动悬浮球（每个会话仅一次）。

        调度器启动或游戏重启后的首个主界面回合中检测并处理悬浮球；
        处理后本会话不再重复检查，直至调度器重启或游戏再次重启。
        """
        from module.config.deep import deep_get
        from module.handler.channel_float import ChannelFloatHandler

        # 开关未开启时直接返回，不构造 handler、不触碰 device，
        # 避免在无设备上下文（如单元测试）中触发设备连接
        if not bool(deep_get(self.config.data, 'Restart.Restart.MoveChannelFloat', default=False)):
            self._channel_float_done = True
            return

        if ChannelFloatHandler(self.config, self.device).run():
            self._channel_float_done = True

    def run(self, command, skip_first_screenshot=False):
        """
        执行指定任务命令，捕获异常并决定后续行为。

        根据异常类型自动判断：重启游戏、重启模拟器、请求人工介入或直接终止。
        敏感任务出错时直接停止，不做任何重启。

        普通任务执行前会进行一次截图（除非 skip_first_screenshot=True）。Restart 在启动游戏前不截图，
        避免 Android 虚拟屏尚无首帧时因截图失败而阻断 app_restart()。

        Args:
            command (str): 任务方法名（驼峰转下划线后的形式）。
            skip_first_screenshot (bool): 是否跳过执行前的首次截图。

        Returns:
            bool | str:
                True — 任务成功完成。
                False — 不可恢复的失败，计入连续失败限制。
                'recoverable' — 可恢复的失败，不计入连续失败限制。
        """
        from module.campaign.recovery import campaign_recovery_scope
        from module.runtime.preview import set_task
        command = inflection.underscore(command)
        set_task(inflection.camelize(command))
        # 会话按任务隔离；换船入口恢复持久扫描计时，不因任务重开而重扫。
        rotation_context = self.__dict__.setdefault('_fleet_rotation_context', {})
        if rotation_context.get('task') != inflection.camelize(command):
            rotation_context.clear()
            rotation_context['task'] = inflection.camelize(command)
        recovery = self.__dict__.get('_campaign_recovery')
        if recovery is not None and command not in (
                'restart', inflection.underscore(recovery.runner.config.task.command)):
            logger.info('[战役续接] 已切换任务，丢弃原关卡凭据')
            self._campaign_recovery = None
        try:
            with self.recovery.task_scope():
                # Restart 的职责就是把游戏从“未运行/未出首帧”恢复起来。
                # Android 虚拟屏在没有实际内容提交前不会产生可读帧；若这里先截图，
                # screencap 会 no-frame，导致永远执行不到 restart() -> app_restart()。
                if not skip_first_screenshot and command != 'restart':
                    self.device.screenshot()
                # 游戏重启后悬浮球会再次显示，重置会话标志
                if command == 'restart':
                    logger.info('[Alas] 游戏重启，重置渠道服悬浮球处理状态')
                    self._channel_float_done = False
                # 渠道服悬浮球：调度器启动/游戏重启后仅处理一次（主界面时）
                # getattr 兜底：测试等场景可能绕过 __init__ 创建实例
                recovery = self.__dict__.get('_campaign_recovery')
                resuming = (recovery is not None and command != 'restart'
                            and recovery.ready and recovery.matches(self.config))
                if command != 'restart' and not resuming and not getattr(self, '_channel_float_done', False):
                    self.handle_channel_float()
                # 来源：3e9407a7。断点只在原任务内消费，异常仍交给本地恢复协调器。
                with campaign_recovery_scope(self):
                    if command != 'restart':
                        self._campaign_recovery = None
                    if resuming:
                        self._resuming_campaign_recovery = recovery
                        try:
                            recovery.resume(self.config, self.device)
                        finally:
                            self._resuming_campaign_recovery = None
                    else:
                        self.__getattribute__(command)()
                self._last_task_error = None
                return True
        except MindCalculatorScanError as e:
            logger.error_context(
                title='舰船科技扫描未完成' if command == 'fleet_tech_scan' else '心智单元船坞扫描未完成', reason=str(e), exc=e,
                impact='本次扫描结束，保留上次完整舰船清单，不重启模拟器。',
                action='查看错误截图和具体原因，确认船坞布局及控制方式后重新启动扫描。',
                level=50,
            )
            self.save_error_log()
            self._check_sensitive_exit(command, e)
            return False
        except DeviceSessionExpired as e:
            self._check_sensitive_exit(command, e)
            try:
                if self.recovery.handle_pending():
                    return 'recoverable'
            except RecoveryCoolingDown as cooling:
                # 冷却中：等到点再重试，本轮不计失败、不推送。
                self._wait_recovery_cooldown(cooling)
                return 'recoverable'
            except RecoveryFailed as failed:
                # 恢复没成功是设备侧问题：退避后继续，不结束脚本进程。
                # 返回 False 会累计失败次数并可能触发停止，因此按可恢复处理。
                logger.error(f'[Alas] 旧设备会话失效后的恢复未成功，稍后重试: {failed}')
                return 'recoverable'
            raise RecoveryStopped('旧设备会话已失效，停止当前配置')
        except RecoveryCoolingDown as e:
            # 冷却中：本轮没有执行任何启停动作，等剩余时间过去再试。
            self._last_task_error = 'RecoveryCoolingDown'
            self._wait_recovery_cooldown(e)
            return 'recoverable'
        except RecoveryFailed as e:
            # 设备初始化阶段的重启没能成功（例如 device 属性里那一轮）。
            # 这是设备侧问题，退避后继续调度；不计入任务失败次数。
            self._last_task_error = 'RecoveryFailed'
            logger.error_context(
                title='模拟器本轮恢复未成功',
                reason='设备初始化或会话恢复期间发起的模拟器重启没有成功。',
                impact='当前任务跳过，调度器将退避后继续尝试恢复，不会退出。',
                action='通常无需处理；反复出现时检查模拟器进程和宿主机资源。',
                exc=e,
                level=30,
            )
            return 'recoverable'
        except TaskEnd:
            if self.recovery.handle_pending():
                return 'recoverable'
            self._last_task_error = None
            return True
        except GameNotRunningError as e:
            self._last_task_error = 'GameNotRunningError'
            # 游戏未运行，调度 Restart 任务自动恢复
            logger.error_context(
                title='游戏进程未运行',
                reason='任务执行前未检测到碧蓝航线游戏进程。',
                impact='当前任务跳过，调度器将自动安排 Restart 任务。',
                action='通常无需处理；若反复发生，请检查游戏包名、模拟器状态和登录流程。',
                exc=e,
                level=30,
                # 预期恢复路径仅保留异常摘要，避免堆栈淹没后续重启日志。
                with_traceback=False,
            )
            self._check_sensitive_exit(command, e)
            # 错误推送正文注入【当前任务名】前缀（_error_notify 内部含降级保护）
            self._error_notify(
                command,
                title=f"AzurPilot <{self.config_name}> 警告",
                content=f"<{self.config_name}> 游戏未运行 - 将自动重启游戏",
                exc=e,
            )
            notify_webui(
                self.config_name,
                title=f" <{self.config_name}> 发出了警告喵！",
                content=f"<{self.config_name}> 游戏未运行喵 将自动重启游戏喵~",
            )
            self.config.task_call('Restart')
            return 'recoverable'
        except (GameStuckError, GameTooManyClickError) as e:
            # 服务器维护时，游戏会停在维护公告／登录后的空白页不动：画面持续静止、
            # 点什么都推进不了，和"真卡死"长得一模一样。判定卡死之前先查一次
            # 服务器状态，确认是维护就直接按维护处理——不要走卡死流程（那会白等
            # 几分钟、推一条"游戏卡住"的告警、再白白重启一次游戏）。
            checker = self.checker
            in_maintenance = False
            if checker is not None:
                # 状态查询本身可能因网络抖动抛异常（ServerChecker.check_now 对
                # 非 ScriptError 会原样外抛）。查不到就当"不是维护"，走原有卡死
                # 流程，绝不因为一次探测失败把卡死处理变成新的崩溃。
                try:
                    checker.check_now()
                    in_maintenance = not checker.is_available()
                except Exception as probe_error:
                    logger.warning(f'[Alas] 卡死判定前查询服务器状态失败，按普通卡死处理: {probe_error}')
                    in_maintenance = False
            if in_maintenance:
                logger.warning('[Alas] 画面无法推进，但服务器正在维护，按维护处理而不是卡死')
                self._last_task_error = 'ServerMaintenance'
                if self._close_emulator_for_maintenance(checker):
                    self.last_emulator_restart_time = time.monotonic()
                else:
                    # 开关关闭／远程设备／关闭失败：就地关开着等开服，
                    # 也不要反复重启游戏
                    with self._maintenance_wait():
                        checker.wait_until_available()
                self.config.task_call('Restart')
                return 'recoverable'

            self._last_task_error = type(e).__name__
            # 游戏卡住或点击过多，尝试重启游戏；连续卡死则重启模拟器
            logger.error_context(
                title='游戏状态无法推进',
                reason='截图状态在限定时间内没有变化，或同一按钮被连续点击过多。',
                impact='当前任务已中断，将尝试重启游戏；重复发生时会重启模拟器。',
                action='确认模拟器没有被手动操作，检查截图方案、游戏分辨率和资源版本。',
                exc=e,
            )
            self.save_error_scene()
            self._check_sensitive_exit(command, e)

            if self.config.Error_GameStuckRestart:
                self.consecutive_game_stuck += 1
                limit = int(self.config.Error_GameStuckThreshold)
                logger.warning(f'[Alas] GameStuckError: {self.consecutive_game_stuck}/{limit}')
                if self.consecutive_game_stuck >= limit:
                    logger.warning('[Alas] 游戏卡住次数过多，正在重启模拟器...')
                    if self._try_restart_emulator():
                        self.consecutive_game_stuck = 0
                        self.config.task_call('Restart')
                        return 'recoverable'

            logger.warning(f'[Alas] 游戏卡住，{self.device.package} 将在10秒后重启')
            logger.warning('[Alas] 如果您正在手动操作，请停止 AzurPilot')
            # 错误推送正文注入【当前任务名】前缀（_error_notify 内部含降级保护）
            self._error_notify(
                command,
                title=f"AzurPilot <{self.config_name}> 警告",
                content=f"<{self.config_name}> 游戏卡住 - 将自动重启游戏",
                exc=e,
            )
            notify_webui(
                self.config_name,
                title=f"<{self.config_name}> 发出了警告喵！",
                content=f"<{self.config_name}> 游戏卡住 将自动重启游戏喵~",
            )
            self.config.task_call('Restart')
            self.device.sleep(10)
            return 'recoverable'
        except GameBugError as e:
            self._last_task_error = 'GameBugError'
            # 游戏客户端 bug，重启游戏修复
            logger.error_context(
                title='游戏客户端发生异常',
                reason='检测到碧蓝航线客户端的异常状态。',
                impact='当前任务已中断，正在重启游戏尝试恢复。',
                action='等待自动重启；若反复出现，请更新游戏和 AzurPilot，并保留错误现场。',
                exc=e,
            )
            self.save_error_scene()
            self._check_sensitive_exit(command, e)
            logger.warning('[Alas] 碧蓝航线游戏客户端发生错误，AzurPilot 无法处理')
            logger.warning(f'[Alas] 正在重启 {self.device.package} 以修复问题')
            # 错误推送正文注入【当前任务名】前缀（_error_notify 内部含降级保护）
            self._error_notify(
                command,
                title=f"AzurPilot <{self.config_name}> 警告",
                content=f"<{self.config_name}> 游戏客户端错误 - 将自动重启游戏",
                exc=e,
            )
            notify_webui(
                self.config_name,
                title=f"<{self.config_name}> 发出了警告喵！",
                content=f"<{self.config_name}> 游戏客户端错误 将自动重启游戏喵~",
            )
            self.config.task_call('Restart')
            self.device.sleep(10)
            return 'recoverable'
        except GamePageUnknownError as e:
            self._last_task_error = 'GamePageUnknownError'
            logger.info('[Alas] 游戏服务器可能正在维护或网络连接中断，正在检查服务器状态')
            # 检查器可能因网络问题降级为 None：此时"是否维护"无法判断，
            # 按"不可判定"处理，走下面的等待分支，绝不因查不到状态而终止进程。
            checker = self.checker
            if checker is not None:
                checker.check_now()
            if checker is not None and checker.is_available():
                logger.error_context(
                    title='无法识别游戏页面',
                    reason='服务器可用，但当前截图不符合任何已知游戏页面。',
                    impact='无法安全继续任务，调度器即将终止。',
                    action='确认游戏版本、服务器和分辨率；若更新后出现，请更新 AzurPilot 资源。',
                    exc=e,
                    level=50,
                )
                self.save_error_scene()
                # 错误推送正文注入【当前任务名】前缀（_error_notify 内部含降级保护）
                self._error_notify(
                    command,
                    title=f"AzurPilot <{self.config_name}> 崩溃",
                    content=f"<{self.config_name}> GamePageUnknownError",
                    exc=e,
                )
                notify_webui(
                    self.config_name,
                    title=f"出大问题了喵！{self.config_name} 崩溃了喵！",
                    content=f"因为 GamePageUnknownError 喵！",
                )
                exit(1)
            else:
                if checker is not None and self._close_emulator_for_maintenance(checker):
                    # 维护期间关掉模拟器并等到了开服：交给 Restart 重新拉起并登录。
                    # 服务器维护属于可自动恢复的情况，不计入任务失败次数。
                    self.last_emulator_restart_time = time.monotonic()
                    self.config.task_call('Restart')
                    return 'recoverable'
                if checker is not None:
                    with self._maintenance_wait():
                        checker.wait_until_available()
                return False
        except ScriptError as e:
            # 代码 bug，先重试 3 次再退出，给瞬时性脚本错误缓冲
            self.script_error_count += 1
            self._last_task_error = 'ScriptError'
            logger.exception_context(
                title=f'任务脚本执行失败（第 {self.script_error_count}/3 次）', exc=e,
                impact='当前任务无法继续，将尝试重启恢复。',
                action='根据堆栈定位脚本错误；如果是新版本回归，请提交错误日志和截图。',
                level=50,
            )
            self.save_error_scene()
            self._check_sensitive_exit(command, e)

            if self.script_error_count >= 3:
                logger.error_context(
                    title='ScriptError 重试次数已达上限',
                    reason=f'脚本错误已连续发生 {self.script_error_count} 次，可能是代码 bug。',
                    impact='重试无意义，AzurPilot 将退出。',
                    action='查看错误现场中的 log.txt 和截图，修复代码后重新启动。',
                    level=50,
                )
                # 错误推送正文注入【当前任务名】前缀（_error_notify 内部含降级保护）
                self._error_notify(
                    command,
                    title=f"AzurPilot <{self.config_name}> 崩溃",
                    content=f"<{self.config_name}> ScriptError (连续 {self.script_error_count} 次)",
                    exc=e,
                )
                notify_webui(
                    self.config_name,
                    title=f"出大问题了喵！{self.config_name}崩溃了喵！",
                    content=f"因为 ScriptError 连续 {self.script_error_count} 次喵！",
                )
                raise

            logger.warning(f'[Alas] ScriptError 第 {self.script_error_count}/3 次，尝试重启恢复')
            # 错误推送正文注入【当前任务名】前缀（_error_notify 内部含降级保护）
            self._error_notify(
                command,
                title=f"AzurPilot <{self.config_name}> 警告",
                content=f"<{self.config_name}> ScriptError - 将尝试重启恢复 ({self.script_error_count}/3)",
                exc=e,
            )
            notify_webui(
                self.config_name,
                title=f"<{self.config_name}> 发出了警告喵！",
                content=f"<{self.config_name}> ScriptError 将尝试重启恢复喵~",
            )
            self.config.task_call('Restart')
            return 'recoverable'
        except EmulatorNotRunningError as e:
            # NativeIpcTimeout 是本类子类：设备原生接口一分钟无响应，
            # 也属于"模拟器失去运行"，走同一条恢复路径——重启实例后继续
            # 挂机，绝不把还能管理实例的脚本进程一起结束。
            ipc_timeout = isinstance(e, NativeIpcTimeout)
            self._last_task_error = 'NativeIpcTimeout' if ipc_timeout else 'EmulatorNotRunningError'
            # 模拟器离线或死机，尝试自动重启
            if ipc_timeout:
                logger.error_context(
                    title='模拟器失去响应（原生 IPC 超时）',
                    reason='截图或触摸使用的模拟器原生接口超过一分钟没有返回，'
                           '该句柄已停止复用，不再进行任何输入。',
                    impact='当前任务中断，系统将按配置重启模拟器，重启成功后继续挂机。',
                    action='通常无需人工处理；若反复发生，检查模拟器版本、宿主机负载'
                           '和 MuMu 渲染进程状态。',
                    exc=e,
                )
            else:
                logger.error_context(
                    title='模拟器连接中断',
                    reason='任务执行期间无法访问模拟器或 ADB 设备。',
                    impact='当前任务中断，系统将按配置尝试重启模拟器。',
                    action='确认模拟器进程和 ADB 服务正常；连续失败时检查端口、代理和模拟器保活设置。',
                    exc=e,
                )
            self.save_error_scene()
            self._check_sensitive_exit(command, e)
            # Error.AdbOfflineRestart 开关：历史缺陷——该开关从未被任何代码读取，
            # _try_restart_emulator 无条件执行，导致用户在 GUI 关掉它也没用
            # （模拟器离线照样被杀重启）。此处补上真正的读取判断。
            # 只管辖本分支（ADB 离线）；游戏卡死 / 未预期异常 / 计划重启
            # 各有独立开关，不受影响。
            if not self.config.Error_AdbOfflineRestart:
                # 开关关闭：不自动重启模拟器。
                # 返回 False 而非 'recoverable'——可恢复错误不计入失败次数，
                # 模拟器持续离线时会陷入无限快速重试。返回 False 让失败计数
                # 正常累积，由任务失败保护接管（连续失败达阈值后关闭任务并
                # 通知用户），语义上也更贴合"需人工确认模拟器状态"。
                self.consecutive_adb_offline += 1
                limit = int(self.config.Error_AdbOfflineThreshold)
                wait_seconds = min(300, 30 * max(1, self.consecutive_adb_offline))
                logger.warning(
                    '[Alas] 模拟器失去响应或连接中断，但 Error.AdbOfflineRestart 未启用，'
                    f'不自动重启模拟器（连续 {self.consecutive_adb_offline} 次）。'
                    f'{wait_seconds} 秒后重试，请手动确认模拟器状态。'
                )
                time.sleep(wait_seconds)
                return False
            if self._try_restart_emulator():
                # 重启成功，调度 Restart 任务恢复游戏
                self.config.task_call('Restart')
                if ipc_timeout:
                    # 错误推送正文注入【当前任务名】前缀（_error_notify 内部含降级保护）
                    self._error_notify(
                        command,
                        title=f"AzurPilot <{self.config_name}> 警告",
                        content=f"<{self.config_name}> 模拟器失去响应 - 已自动重启模拟器",
                        exc=e,
                    )
                    notify_webui(
                        self.config_name,
                        title=f"{self.config_name} 出了点小问题喵~",
                        content="模拟器卡住了喵 已经重启模拟器继续挂机喵",
                    )
                else:
                    # 错误推送正文注入【当前任务名】前缀（_error_notify 内部含降级保护）
                    self._error_notify(
                        command,
                        title=f"AzurPilot <{self.config_name}> 警告",
                        content=f"<{self.config_name}> 模拟器离线 - 已自动重启模拟器",
                        exc=e,
                    )
                    notify_webui(
                        self.config_name,
                        title=f"{self.config_name} 出了点小问题喵~",
                        content=f"模拟器离线喵 所以重启了喵",
                    )
                return 'recoverable'
            else:
                # 重启失败：退避等待后继续重试，7×24 场景下永不放弃
                limit = int(self.config.Error_AdbOfflineThreshold)
                wait_seconds = min(300, 30 * max(1, self.consecutive_adb_offline))
                logger.error_context(
                    title='模拟器本次重启失败',
                    reason='模拟器离线重启失败或已达到自动重启次数限制。',
                    impact=f'调度器不会退出，将在 {wait_seconds} 秒后继续尝试恢复。',
                    action='若长时间无法恢复，请手动检查模拟器进程、端口和 ADB 服务。',
                    level=30,
                )
                time.sleep(wait_seconds)
                self.config.task_call('Restart')
                return 'recoverable'
        except RequestHumanTakeover as e:
            self._last_task_error = 'RequestHumanTakeover'
            logger.error_context(
                title='任务需要人工介入（将尝试自动恢复）',
                reason='当前状态无法由自动化流程安全判断或修复。',
                impact='调度器将先尝试重启模拟器恢复，恢复失败才终止。',
                action='查看错误现场和堆栈；若自动恢复失败，再手动处理。',
                level=50,
            )
            self.save_error_log()
            self._check_sensitive_exit(command, e)
            # 先通过重启模拟器自愈一次，失败才退出
            if self._try_restart_emulator():
                logger.warning('[Alas] RequestHumanTakeover: 模拟器重启成功，调度 Restart 任务恢复')
                self.config.task_call('Restart')
                # 错误推送正文注入【当前任务名】前缀（_error_notify 内部含降级保护）
                self._error_notify(
                    command,
                    title=f"AzurPilot <{self.config_name}> 警告",
                    content=f"<{self.config_name}> 需要人工介入 - 已自动重启模拟器恢复",
                    exc=e,
                )
                notify_webui(
                    self.config_name,
                    title=f"{self.config_name} 出了点小问题喵~",
                    content=f"遇到需要人工介入的问题喵 已重启模拟器恢复喵",
                )
                return 'recoverable'
            logger.error_context(
                title='自动恢复失败',
                reason='模拟器重启未能解决需要人工介入的状态。',
                impact='调度器将终止，避免继续执行造成误操作。',
                action='查看错误现场和堆栈，按日志中的具体建议处理后重新启动。',
                level=50,
            )
            self.save_error_scene()
            # 错误推送正文注入【当前任务名】前缀（_error_notify 内部含降级保护）
            self._error_notify(
                command,
                title=f"AzurPilot <{self.config_name}> 崩溃",
                content=f"<{self.config_name}> RequestHumanTakeover",
                exc=e,
            )
            notify_webui(
                self.config_name,
                title=f"出大问题了喵！{self.config_name}崩溃了喵！",
                content=f"因为 需要人工介入 喵！",
            )
            exit(1)
        except AutoSearchSetError as e:
            self._last_task_error = 'AutoSearchSetError'
            logger.error_context(
                title='自动搜索设置失败',
                reason='无法将游戏切换到所需的自动搜索状态。',
                impact='当前任务无法安全继续，调度器将终止。',
                action='检查编队、关卡限制和游戏页面；确认后手动设置自动搜索并重新启动。',
                exc=e,
                level=50,
            )
            self.save_error_scene()
            exit(1)
        except Exception as e:
            self._last_task_error = type(e).__name__
            self.consecutive_unexpected_error += 1
            logger.exception_context(
                title=f'任务执行发生未处理异常（{command}）', exc=e,
                impact='当前任务无法确认执行结果，调度器将保留现场并终止。',
                action='查看错误现场中的 log.txt、截图和完整堆栈，确认是否需要更新资源或提交问题。',
                level=50,
            )
            self.save_error_scene()
            self._check_sensitive_exit(command, e)

            # 历史缺陷：此处曾重复 += 1（上一行已有一次），导致第一次未预期异常
            # 就变成 2，第二次变成 4，直接击穿下方 ">= 3" 的分级恢复阈值，
            # 使"先重启游戏、连续 3 次才重启模拟器"的设计实际失效。已删除重复自增。
            limit = int(self.config.Error_GameStuckThreshold)
            if self.consecutive_unexpected_error >= limit:
                # 连续多次未预期异常，说明重启游戏无法解决，重启模拟器
                logger.warning(
                    f'[Alas] 未处理异常连续 {self.consecutive_unexpected_error}/{limit} 次，'
                    f'重启模拟器恢复'
                )
                self._try_restart_emulator()
                self.consecutive_unexpected_error = 0
            else:
                # 首次或前几次异常，先尝试重启游戏（较轻的恢复）
                logger.warning(
                    f'[Alas] 未处理异常 {self.consecutive_unexpected_error}/{limit} 次，'
                    f'先尝试重启游戏恢复'
                )
            self.config.task_call('Restart')
            # 错误推送正文注入【当前任务名】前缀（_error_notify 内部含降级保护）
            self._error_notify(
                command,
                title=f"AzurPilot <{self.config_name}> 崩溃",
                content=f"<{self.config_name}> 发生异常",
                exc=e,
            )
            notify_webui(
                self.config_name,
                title=f"出大问题了喵！{self.config_name}崩溃了喵！",
                content=f"因为 发生异常 喵！",
            )
            # 分级恢复：先重启游戏，连续多次失败才重启模拟器
            if self.consecutive_unexpected_error >= 3:
                logger.warning('[Alas] 未预期异常连续发生 3 次，正在重启模拟器...')
                if self._try_restart_emulator():
                    self.consecutive_unexpected_error = 0
                    self.config.task_call('Restart')
                    return 'recoverable'
                else:
                    raise
            else:
                logger.warning(
                    f'[Alas] 未预期异常（第 {self.consecutive_unexpected_error}/3 次），'
                    f'尝试重启游戏恢复'
                )
                self.config.task_call('Restart')
                return 'recoverable'

    def keep_last_errlog(self, folder_path, n: int = 30):
        """
        清理旧的错误日志文件夹，只保留最近的 n 个。

        Args:
            folder_path (str): 错误日志根目录路径。
            n (int): 保留的文件夹数量，<=0 时不清理。
        """
        if n <= 0:
            return
        folders = sorted(
            os.path.join(folder_path, f)
            for f in os.listdir(folder_path)
            if os.path.isdir(os.path.join(folder_path, f))
        )
        for folder in folders[:-n]:
            shutil.rmtree(folder)

    def save_error_log(self):
        """
        保存错误现场：最近截图和日志文件到 ./log/error/<config-name>/<timestamp>/。

        同时触发 LLM 错误分析（如果启用）。
        """
        import pathlib
        from module.base.utils import save_image
        from module.handler.sensitive_info import (handle_sensitive_image,
                                                   handle_sensitive_logs)
                                                   
        # LLM 错误分析放在最前面，避免后续截图保存时二次崩溃导致分析未执行
        try:
            if hasattr(self, 'config') and getattr(self.config, 'Error_LlmAnalysis', False):
                from module.llm import analyze_exception
                import sys
                _, exc_value, _ = sys.exc_info()
                if exc_value is not None:
                    analyze_exception(self.config, exc_value)
        except Exception as e:
            logger.exception_context(
                title='LLM 错误分析失败',
                exc=e,
                impact='不影响任务恢复，但本次错误不会生成 LLM 分析结果。',
                action='检查 LLM API 配置、网络和配额；直接根据错误现场排查。',
                level=30,
            )

        if getattr(self.config, 'Error_SaveError', False):
            config_folder = pathlib.Path(f"./log/error/{self.config_name}")
            folder = config_folder.joinpath(str(int(time.time() * 1000)))
            folder.mkdir(parents=True, exist_ok=True)
            logger.warning(f'[Alas] 保存错误日志: {folder}')

            try:
                # 只在已经初始化了设备时才尝试保存截图，避免按需初始化时二次崩溃
                if 'device' in self.__dict__:
                    for data in self.device.screenshot_deque:
                        image_time = datetime.strftime(data['time'], '%Y-%m-%d_%H-%M-%S-%f')
                        image = handle_sensitive_image(data['image'])
                        save_image(image, f'{folder}/{image_time}.png')
            except Exception as e:
                logger.error(f"[Alas] 保存错误截图失败: {e}")

            try:
                with open(logger.log_file, 'r', encoding='utf-8') as f:
                    lines = f.readlines()
                    start = 0
                    for index, line in enumerate(lines):
                        line = line.strip(' \r\t\n')
                        if re.match('^═{15,}$', line):
                            start = index
                    lines = lines[start - 2:]
                    lines = handle_sensitive_logs(lines)
                with open(f'{folder}/log.txt', 'w', encoding='utf-8') as f:
                    f.writelines(lines)
            except Exception as e:
                logger.error(f"[Alas] 保存错误日志失败: {e}")
                
            self.keep_last_errlog(config_folder, getattr(self.config, 'Error_SaveErrorCount', 0))

    def save_error_scene(self):
        """保存错误现场并标记本次任务已落盘。

        与 save_error_log 的区别：额外设置 _error_scene_saved 标记，供
        调度器循环判断同一异常是否已保存过，避免错误现场重复落盘、
        完整堆栈在运行日志里重复倾倒。

        调用方均位于异常处理分支中，本方法自身不再向外抛出异常。
        """
        try:
            self.save_error_log()
            self._error_scene_saved = True
        except Exception as e:
            logger.error(f'[Alas] 保存错误现场失败: {e}')

    def restart(self):
        from module.handler.login import LoginHandler
        if self.delay_due_restart():
            # 延迟期间不计为失败，正常返回成功
            return True
        login = LoginHandler(self.config, device=self.device)
        recovery = self.__dict__.get('_campaign_recovery')
        if recovery is not None and (recovery.ready or recovery.restart_attempts >= recovery.MAX_ATTEMPTS
                                    or not recovery.matches(self.config, task=recovery.runner.config.task.command)):
            self._campaign_recovery = None
            recovery = None
        if recovery is not None:
            recovery.restart_attempts += 1
            recovery.bind_device(self.device)
            login.campaign_recovery_check = recovery.runner.campaign.auto_search_recovery_state
        try:
            login.app_restart()
        except Exception:
            # app_restart 异常时清理延迟标记，避免 PrivateQuarters 等模块
            # 误判仍在延迟窗口内而推迟执行
            self.restart_delay_until = None
            raise
        else:
            if recovery is not None:
                recovery.ready = True
            # 重启成功后清除延迟标记
            self.restart_delay_until = None
            self.delay_next_restart()

    def restart_random_delay_minutes(self):
        """获取每日重启的随机延后分钟数。"""
        random_delay = getattr(self.config, 'Restart_RandomDelay', 0)
        if isinstance(random_delay, list) and len(random_delay) == 2:
            random_delay = tuple(random_delay)
        try:
            delay = int(ensure_time(random_delay, n=1, precision=0))
        except (TypeError, ValueError):
            logger.warning(f'[Alas] 无效的重启随机延后设置: {random_delay}, 使用 0 分钟')
            delay = 0

        return max(delay, 0)

    def delay_due_restart(self):
        """把已排在服务器刷新整点的每日重启改排到随机延后时间。"""
        current = self.config.Scheduler_NextRun
        if not isinstance(current, datetime):
            return False

        last_update = get_server_last_update(self.config.Scheduler_ServerUpdate).replace(microsecond=0)
        if current.replace(microsecond=0) != last_update:
            return False

        delay = self.restart_random_delay_minutes()
        if delay <= 0:
            return False

        next_run = last_update + timedelta(minutes=delay)
        if next_run <= current_time().replace(microsecond=0):
            logger.info(f'[Alas] 每日重启随机延后 {delay} 分钟已到达，继续重启')
            return False

        logger.info(f'[Alas] 每日重启命中服务器刷新时间，随机延后 {delay} 分钟至 {next_run}')
        self.config.task_delay(target=next_run)
        return True

    def delay_next_restart(self):
        """将下一次每日重启延后到服务器刷新后的随机时间。"""
        delay = self.restart_random_delay_minutes()
        next_run = get_server_next_update(self.config.Scheduler_ServerUpdate) + timedelta(minutes=delay)
        if delay:
            logger.info(f'[Alas] 每日重启随机延后 {delay} 分钟')
        self.config.task_delay(target=next_run)

    def start(self):
        from module.handler.login import LoginHandler
        LoginHandler(self.config, device=self.device).app_start()

    def goto_main(self):
        from module.handler.login import LoginHandler
        from module.ui.ui import UI
        if self.device.app_is_running():
            logger.info('[Alas] 应用已在运行，前往主页面')
            UI(self.config, device=self.device).ui_goto_main()
        else:
            logger.info('[Alas] 应用未运行，启动应用并前往主页面')
            LoginHandler(self.config, device=self.device).app_start()
            UI(self.config, device=self.device).ui_goto_main()

    def research(self):
        from module.research.research import RewardResearch
        RewardResearch(config=self.config, device=self.device).run()

    def commission(self):
        from module.commission.commission import RewardCommission
        RewardCommission(config=self.config, device=self.device).run()

    def tactical(self):
        from module.tactical.tactical_class import RewardTacticalClass
        RewardTacticalClass(config=self.config, device=self.device).run()

    def dorm(self):
        from module.dorm.dorm import RewardDorm
        RewardDorm(config=self.config, device=self.device).run()


    def meowfficer(self):
        from module.meowfficer.meowfficer import RewardMeowfficer
        RewardMeowfficer(config=self.config, device=self.device).run()

    def guild(self):
        from module.guild.guild_reward import RewardGuild
        RewardGuild(config=self.config, device=self.device).run()

    def reward(self):
        from module.reward.reward import Reward
        Reward(config=self.config, device=self.device).run()

    def secretary(self):
        from module.secretary.secretary import Secretary
        Secretary(config=self.config, device=self.device).run()

    def awaken(self):
        from module.awaken.awaken import Awaken
        Awaken(config=self.config, device=self.device).run()

    def shop_frequent(self):
        from module.shop.shop_reward import RewardShop
        RewardShop(config=self.config, device=self.device).run_frequent()

    def shop_once(self):
        from module.shop.shop_reward import RewardShop
        RewardShop(config=self.config, device=self.device).run_once()

    def event_shop(self):
        from module.shop_event.shop_event import EventShop
        EventShop(config=self.config, device=self.device).run()

    def shipyard(self):
        from module.shipyard.shipyard_reward import RewardShipyard
        RewardShipyard(config=self.config, device=self.device).run()

    def gacha(self):
        from module.gacha.gacha_reward import RewardGacha
        RewardGacha(config=self.config, device=self.device).run()

    def freebies(self):
        from module.freebies.freebies import Freebies
        Freebies(config=self.config, device=self.device).run()

    def minigame(self):
        from module.minigame.minigame import Minigame
        Minigame(config=self.config, device=self.device).run()

    def private_quarters(self):
        from module.private_quarters.private_quarters import PrivateQuarters
        PrivateQuarters(config=self.config, device=self.device).run()

    def island(self):
        from module.island.island import Island
        Island(config=self.config, device=self.device).run()

    def island_plan(self):
        from module.island.island_scheduling import IslandScheduling
        IslandScheduling(config=self.config, device=self.device).run()

    def island_mine_forest(self):
        from module.island.island_mine_forest import IslandMineForest
        IslandMineForest(config=self.config, device=self.device).run()

    def island_farm(self):
        from module.island.island_farm import IslandFarm
        IslandFarm(config=self.config, device=self.device).run()

    def island_rancher(self):
        from module.island.island_rancher import IslandRancher
        IslandRancher(config=self.config, device=self.device).run()

    def island_fishery(self):
        from module.island.island_fishery import IslandFishery
        IslandFishery(config=self.config, device=self.device).run()

    def island_grill(self):
        from module.island.island_grill import IslandGrill
        IslandGrill(config=self.config, device=self.device).run()

    def island_teahouse(self):
        from module.island.island_teahouse import IslandTeahouse
        IslandTeahouse(config=self.config, device=self.device).run()

    def island_restaurant(self):
        from module.island.island_restaurant import IslandRestaurant
        IslandRestaurant(config=self.config, device=self.device).run()

    def island_juu_coffee(self):
        from module.island.island_juu_coffee import IslandJuuCoffee
        IslandJuuCoffee(config=self.config, device=self.device).run()

    def island_juu_eatery(self):
        from module.island.island_juu_eatery import IslandJuuEatery
        IslandJuuEatery(config=self.config, device=self.device).run()

    def island_daily_gather(self):
        from module.island.island_daily_gather import IslandDailyGather
        IslandDailyGather(config=self.config, device=self.device).run()

    def island_manufacture(self):
        from module.island.island_manufacture import IslandManufacture
        IslandManufacture(config=self.config, device=self.device).run()

    def island_air_drop(self):
        from module.island.island_air_drop import IslandAirDrop
        IslandAirDrop(config=self.config, device=self.device).run()

    def island_cargo_preparation(self):
        from module.island.island_cargo_preparation import IslandCargoPreparation
        IslandCargoPreparation(config=self.config, device=self.device).run()

    def island_business(self):
        from module.island.island_business import IslandBusiness
        IslandBusiness(config=self.config, device=self.device).run()

    def island_daily_order(self):
        from module.island.island_daily_order import IslandDailyOrder
        IslandDailyOrder(config=self.config, device=self.device).run()

    def island_daily_interact(self):
        from module.island.island_daily_interact import IslandDailyInteract
        IslandDailyInteract(config=self.config, device=self.device).run()

    def island_pearl_sell(self):
        from module.island.island_pearl_sell import IslandPearlSell
        IslandPearlSell(config=self.config, device=self.device).run()

    def daily(self):
        from module.daily.daily import Daily
        Daily(config=self.config, device=self.device).run()

    def hard(self):
        from module.hard.hard import CampaignHard
        CampaignHard(config=self.config, device=self.device).run()

    def operation_handover(self):
        from module.handover.handover import OperationHandover
        OperationHandover(config=self.config, device=self.device).run()

    def exercise(self):
        from module.exercise.exercise import Exercise
        Exercise(config=self.config, device=self.device).run()

    def sos(self):
        from module.sos.sos import CampaignSos
        CampaignSos(config=self.config, device=self.device).run()

    def war_archives(self):
        from module.war_archives.war_archives import CampaignWarArchives
        CampaignWarArchives(config=self.config, device=self.device).run(
            name=self.config.Campaign_Name, folder=self.config.Campaign_Event, mode=self.config.Campaign_Mode)

    def raid_daily(self):
        from module.raid.daily import RaidDaily
        RaidDaily(config=self.config, device=self.device).run()

    def event_a(self):
        from module.event.campaign_abcd import CampaignABCD
        CampaignABCD(config=self.config, device=self.device).run()

    def event_b(self):
        from module.event.campaign_abcd import CampaignABCD
        CampaignABCD(config=self.config, device=self.device).run()

    def event_c(self):
        from module.event.campaign_abcd import CampaignABCD
        CampaignABCD(config=self.config, device=self.device).run()

    def event_d(self):
        from module.event.campaign_abcd import CampaignABCD
        CampaignABCD(config=self.config, device=self.device).run()

    def event_sp(self):
        from module.event.campaign_sp import CampaignSP
        CampaignSP(config=self.config, device=self.device).run()

    def maritime_escort(self):
        from module.event.maritime_escort import MaritimeEscort
        MaritimeEscort(config=self.config, device=self.device).run()

    def opsi_ash_assist(self):
        from module.os_ash.meta import AshBeaconAssist
        AshBeaconAssist(config=self.config, device=self.device).run()

    def opsi_ash_beacon(self):
        from module.os_ash.meta import OpsiAshBeacon
        OpsiAshBeacon(config=self.config, device=self.device).run()

    def opsi_explore(self):
        from module.campaign.os_run import OSCampaignRun
        OSCampaignRun(config=self.config, device=self.device).opsi_explore()

    def opsi_shop(self):
        from module.campaign.os_run import OSCampaignRun
        OSCampaignRun(config=self.config, device=self.device).opsi_shop()

    def opsi_voucher(self):
        from module.campaign.os_run import OSCampaignRun
        OSCampaignRun(config=self.config, device=self.device).opsi_voucher()

    def opsi_daily(self):
        from module.campaign.os_run import OSCampaignRun
        OSCampaignRun(config=self.config, device=self.device).opsi_daily()

    def opsi_obscure(self):
        from module.campaign.os_run import OSCampaignRun
        OSCampaignRun(config=self.config, device=self.device).opsi_obscure()

    def opsi_month_boss(self):
        from module.campaign.os_run import OSCampaignRun
        OSCampaignRun(config=self.config, device=self.device).opsi_month_boss()

    def opsi_abyssal(self):
        from module.campaign.os_run import OSCampaignRun
        OSCampaignRun(config=self.config, device=self.device).opsi_abyssal()

    def opsi_archive(self):
        from module.campaign.os_run import OSCampaignRun
        OSCampaignRun(config=self.config, device=self.device).opsi_archive()

    def opsi_stronghold(self):
        from module.campaign.os_run import OSCampaignRun
        OSCampaignRun(config=self.config, device=self.device).opsi_stronghold()

    def opsi_meowfficer_farming(self):
        from module.campaign.os_run import OSCampaignRun
        OSCampaignRun(config=self.config, device=self.device).opsi_meowfficer_farming()

    def opsi_hazard1_leveling(self):
        from module.campaign.os_run import OSCampaignRun
        OSCampaignRun(config=self.config, device=self.device).opsi_hazard1_leveling()

    def opsi_scheduling(self):
        from module.campaign.os_run import OSCampaignRun
        OSCampaignRun(config=self.config, device=self.device).opsi_scheduling()

    def opsi_prevent_action_point_overflow(self):
        from module.campaign.os_run import OSCampaignRun
        OSCampaignRun(config=self.config, device=self.device).opsi_prevent_action_point_overflow()

    def opsi_cross_month(self):
        from module.campaign.os_run import OSCampaignRun
        OSCampaignRun(config=self.config, device=self.device).opsi_cross_month()

    def opsi_daily_delay(self):
        from module.campaign.os_run import OSCampaignRun
        OSCampaignRun(config=self.config, device=self.device).opsi_daily_delay()

    def _run_campaign(self):
        """主线与普通活动槽位的战役调用；断点由公共 CampaignRun 保存。"""
        from module.campaign.run import CampaignRun
        runner = CampaignRun(config=self.config, device=self.device)
        runner._fleet_rotation_context = self.__dict__.setdefault('_fleet_rotation_context', {})
        runner.run(
            name=self.config.Campaign_Name, folder=self.config.Campaign_Event, mode=self.config.Campaign_Mode)

    def main(self):
        self._run_campaign()

    def main2(self):
        self._run_campaign()

    def main3(self):
        self._run_campaign()

    def event(self):
        self._run_campaign()

    def event2(self):
        self._run_campaign()

    def event3(self):
        self._run_campaign()

    def raid(self):
        from module.raid.run import RaidRun
        RaidRun(config=self.config, device=self.device).run()

    def raid_scuttle(self):
        from module.raid.scuttle import RaidScuttleRun
        RaidScuttleRun(config=self.config, device=self.device).run()

    def hospital(self):
        from module.event_hospital.hospital import Hospital
        Hospital(config=self.config, device=self.device).run()

    def hospital_event(self):
        from module.event_hospital.hospital_event import HospitalEvent
        HospitalEvent(config=self.config, device=self.device).run()

    def coalition(self):
        from module.coalition.coalition import Coalition
        Coalition(config=self.config, device=self.device).run()

    def coalition_sp(self):
        from module.coalition.coalition_sp import CoalitionSP
        CoalitionSP(config=self.config, device=self.device).run()

    def coalition_scuttle(self):
        from module.coalition.coalition_scuttle import CoalitionScuttleRun
        CoalitionScuttleRun(config=self.config, device=self.device).run()

    def c72_mystery_farming(self):
        from module.campaign.run import CampaignRun
        CampaignRun(config=self.config, device=self.device).run(
            name=self.config.Campaign_Name, folder=self.config.Campaign_Event, mode=self.config.Campaign_Mode)

    def c122_medium_leveling(self):
        from module.campaign.run import CampaignRun
        CampaignRun(config=self.config, device=self.device).run(
            name=self.config.Campaign_Name, folder=self.config.Campaign_Event, mode=self.config.Campaign_Mode)

    def c124_large_leveling(self):
        from module.campaign.run import CampaignRun
        CampaignRun(config=self.config, device=self.device).run(
            name=self.config.Campaign_Name, folder=self.config.Campaign_Event, mode=self.config.Campaign_Mode)

    def gems_farming(self):
        from module.campaign.gems_farming import GemsFarming
        GemsFarming(config=self.config, device=self.device).run(
            name=self.config.Campaign_Name, folder=self.config.Campaign_Event, mode=self.config.Campaign_Mode)

    def gems_farming2(self):
        from module.campaign.gems_farming import GemsFarming
        GemsFarming(config=self.config, device=self.device).run(
            name=self.config.Campaign_Name, folder=self.config.Campaign_Event, mode=self.config.Campaign_Mode)

    def three_oil_low_cost(self):
        from module.campaign.gems_farming import GemsFarming
        GemsFarming(config=self.config, device=self.device).run(
            name=self.config.Campaign_Name, folder=self.config.Campaign_Event, mode=self.config.Campaign_Mode)

    def ambush11(self):
        from module.campaign.ambush_1_1 import Ambush11
        Ambush11(config=self.config, device=self.device).run()

    def daemon(self):
        from module.daemon.daemon import AzurLaneDaemon
        AzurLaneDaemon(config=self.config, device=self.device, task="Daemon").run()

    def opsi_daemon(self):
        from module.daemon.os_daemon import AzurLaneDaemon
        AzurLaneDaemon(config=self.config, device=self.device, task="OpsiDaemon").run()

    def event_story(self):
        from module.eventstory.eventstory import EventStory
        EventStory(config=self.config, device=self.device, task="EventStory").run()

    def box_disassemble(self):
        from module.storage.box_disassemble import StorageBox
        StorageBox(config=self.config, device=self.device, task="BoxDisassemble").run()

    def auto_equip(self):
        from module.auto_equip.auto_equip import AutoEquip
        AutoEquip(config=self.config, device=self.device, task="AutoEquip").run()

    def azur_lane_uncensored(self):
        from module.daemon.uncensored import AzurLaneUncensored
        AzurLaneUncensored(config=self.config, device=self.device, task="AzurLaneUncensored").run()

    def benchmark(self):
        from module.daemon.benchmark import run_benchmark
        run_benchmark(config=self.config)

    def ocr_benchmark(self):
        from module.daemon.ocr_benchmark import run_ocr_benchmark
        run_ocr_benchmark(config=self.config)

    def fleet_scan(self):
        from module.retire.fleet_management import FleetManagement
        FleetManagement(config=self.config, device=self.device, task="FleetScan").run()

    def meowfficer_score(self):
        from module.meowfficer.score_task import run_meowfficer_score
        run_meowfficer_score(config=self.config, device=self.device)

    def mind_calculator_scan(self):
        from module.retire.mind_scan import MindCalculatorScan
        MindCalculatorScan(config=self.config, device=self.device, task="MindCalculatorScan").run()

    def fleet_tech_scan(self):
        from module.retire.fleet_tech_scan import FleetTechScan
        FleetTechScan(config=self.config, device=self.device, task="FleetTechScan").run()

    def island_production_planner(self):
        from module.island_planner.planner import IslandProductionPlanner
        IslandProductionPlanner(config=self.config, device=self.device, task="IslandProductionPlanner").run()

    def game_manager(self):
        from module.daemon.game_manager import GameManager
        GameManager(config=self.config, device=self.device, task="GameManager").run()

    def emulator_manager(self):
        import subprocess
        # 优先使用 EmulatorInfo 中的 SSH 配置
        if getattr(self.config, 'EmulatorInfo_EnableRemoteSSH', False):
            host = getattr(self.config, 'EmulatorInfo_RemoteSSHHost', '')
            port = getattr(self.config, 'EmulatorInfo_RemoteSSHPort', 22)
            user = getattr(self.config, 'EmulatorInfo_RemoteSSHUser', '')
            command = getattr(self.config, 'EmulatorInfo_RemoteStartCommand', '')
            key = getattr(self.config, 'EmulatorInfo_RemoteSSHPublicKey', '')
        else:
            # 回退到 EmulatorManager 配置
            enable = deep_get(self.config.data, 'EmulatorManager.EmulatorManager.EnableRemoteSSH', False)
            if not enable:
                logger.warning('[Alas-SSH] 模拟器管理器设置中未启用远程SSH')
                return

            host = deep_get(self.config.data, 'EmulatorManager.EmulatorManager.RemoteSSHHost', '')
            port = deep_get(self.config.data, 'EmulatorManager.EmulatorManager.RemoteSSHPort', 22)
            user = deep_get(self.config.data, 'EmulatorManager.EmulatorManager.RemoteSSHUser', '')
            command = deep_get(self.config.data, 'EmulatorManager.EmulatorManager.RemoteStartCommand', '')
            if not command:
                command = deep_get(self.config.data, 'EmulatorManager.EmulatorManager.RemoteCommand', '')
            key = deep_get(self.config.data, 'EmulatorManager.EmulatorManager.RemoteSSHPublicKey', '')

        if not host or not command:
            logger.warning(f'[Alas-SSH] 远程SSH主机 ({host}) 或远程启动命令 ({command}) 为空，跳过远程SSH命令')
            return

        logger.hr('远程SSH命令', level=1)
        target = f'{user}@{host}' if user else host
        clear_ssh_host_key(host, port)
        # -n: 禁用标准输入  -T: 禁用伪终端分配  BatchMode: 避免密码提示导致挂起
        cmd = [
            'ssh', '-n', '-T', '-p', str(port),
            '-o', 'StrictHostKeyChecking=no',
            '-o', f'UserKnownHostsFile={os.devnull}',
            '-o', f'GlobalKnownHostsFile={os.devnull}',
            '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10',
        ]
        
        key_file = None
        if key and len(key) > 50:
            import tempfile
            try:
                fd, key_file = tempfile.mkstemp()
                with os.fdopen(fd, 'w') as f:
                    f.write(key.strip() + '\n')
                
                if os.name == 'nt':
                    import subprocess
                    user_env = os.environ.get('USERNAME')
                    subprocess.run(['icacls', key_file, '/reset'], capture_output=True)
                    subprocess.run(['icacls', key_file, '/inheritance:r'], capture_output=True)
                    subprocess.run(['icacls', key_file, '/grant:r', f'{user_env}:F'], capture_output=True)
                else:
                    os.chmod(key_file, 0o600)

                cmd += ['-i', key_file]
                logger.info(f'[Alas-SSH] 使用提供的私钥进行认证')
            except Exception as e:
                logger.error(f'[Alas-SSH] 创建或保护临时密钥文件失败: {e}')

        cmd += [target, command]
        logger.info(f'[Alas-SSH] 执行远程命令: {" ".join(cmd)}')

        try:
            process = subprocess.Popen(
                cmd, 
                stdout=subprocess.PIPE, 
                stderr=subprocess.PIPE, 
                text=True, 
                bufsize=1,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
            )

            # 缓存 stderr 输出，仅在失败时打印
            stderr_content = []
            import threading
            
            def collect_stderr():
                for line in process.stderr:
                    stderr_content.append(line.strip())
            
            def collect_stdout():
                for line in process.stdout:
                    logger.info(f'[Alas-SSH] 远程输出: {line.strip()}')

            stderr_thread = threading.Thread(target=collect_stderr)
            stdout_thread = threading.Thread(target=collect_stdout)
            stderr_thread.start()
            stdout_thread.start()

            try:
                # 主线程等待进程退出
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()
                logger.error('[Alas-SSH] 远程SSH命令超时（30秒）')
                return
            finally:
                stderr_thread.join(timeout=5)
                stdout_thread.join(timeout=5)

            if process.returncode == 0:
                logger.info('[Alas-SSH] 远程命令执行成功')
            else:
                logger.error(f'[Alas-SSH] 远程命令失败，返回码 {process.returncode}')
                for line in stderr_content:
                    logger.error(f'[Alas-SSH] 远程错误: {line}')
        except Exception as e:
            logger.error(f'[Alas-SSH] 执行远程SSH命令失败: {e}')
        finally:
            if key_file and os.path.exists(key_file):
                try:
                    os.remove(key_file)
                except:
                    pass

    def wait_until(self, future):
        """
        阻塞等待直到指定时间到达。

        等待期间每 5 秒检查一次配置文件变更和停止事件。
        若开启了「维护当天科研」，跨过一个维护公告检查点（00:05 / 06:00 / 18:00）
        时会先查一次公告，科研排程需要钳制时返回 False，让上层重新选任务。

        Args:
            future (datetime): 目标等待时间。

        Returns:
            bool: 正常等到返回 True，检测到配置变更返回 False。
        """
        future = future + timedelta(seconds=1)
        self.config.start_watching()
        from module.server_maintain import (
            MAINTAIN_FAILED_RETRY_MINUTES, next_maintain_check_point,
        )

        def next_wake(now):
            """下一次主动查公告的时间：下一个检查点，或失败重试时间。"""
            if not self._research_maintain_enabled():
                return None
            return min(
                next_maintain_check_point(now),
                now + timedelta(minutes=MAINTAIN_FAILED_RETRY_MINUTES),
            )

        wake_at = next_wake(current_time())
        while 1:
            if current_time() > future:
                return True
            if wake_at is not None and current_time() >= wake_at:
                # 长等待期间没人进 get_next_task，到检查点/重试时间就主动查一次公告。
                # query_next_maintain_cached 命中缓存时是纯内存操作，30 分钟一次的
                # 空查开销可以忽略；真正联网只在检查点或失败重试时发生。
                if self._clamp_research_maintain():
                    logger.info(f'[维护公告] 检查点 {wake_at:%m-%d %H:%M} 重新查询后'
                                '科研排程提前，结束当前等待')
                    return False
                wake_at = next_wake(current_time())
            if self.stop_event is not None:
                if self.stop_event.is_set():
                    logger.info('[Alas] 检测到更新事件')
                    logger.info(f'[{self.config_name}] 已退出。原因: 更新 | Reason: Update')
                    exit(0)

            time.sleep(5)

            if self.config.should_reload():
                return False

    def _research_maintain_enabled(self):
        """科研批量模式 + 维护当天科研 是否同时开启。

        用配置字典直接读，而不是 `self.config.Research_BatchMode`：调度器
        选中的任务不是 Research 时，bind() 不会绑定 Research 的属性，读到
        的只是类默认值 False。
        """
        return bool(deep_get(self.config.data, 'Research.Research.BatchMode', False)) \
            and bool(deep_get(self.config.data, 'Research.Research.MaintainFill', False))

    def _clamp_research_maintain(self, task=None):
        """科研排程跨过下一次维护时，拉回维护前 1 小时强制运行一次。

        公告按固定检查点（00:05 / 06:00 / 18:00）查询，其余时间读缓存，
        所以这里通常只是一次内存查表，不会拖慢任务切换。

        看的是「Research.Scheduler.NextRun」而不是当前选中的任务：科研
        批量模式一次排 12~16 小时，期间选中的都是别的任务。旧实现只在
        task.command == 'Research' 时检查，2026-12-16 实测 Research 02:30
        被排到 15:29 后，06:00 检查点更新了公告也没人再查。

        Args:
            task (Function | None): 本轮调度选中的任务；None 表示在 wait_until
                检查点直接查 Research 的排程。

        Returns:
            bool: True 表示已改写 NextRun，调用方应重新选任务。
        """
        if not self._research_maintain_enabled():
            return False
        if task is not None and task.command == 'Research':
            research_next_run = task.next_run
        else:
            research_next_run = self.config.cross_get(
                keys='Research.Scheduler.NextRun', default=None
            )
        if not isinstance(research_next_run, datetime):
            return False

        from module.research.research import maintain_clamp_target
        from module.server_maintain import query_next_maintain_cached

        maintain, _, _ = query_next_maintain_cached(self.config.SERVER)
        target = maintain_clamp_target(research_next_run, maintain, current_time())
        if target is None:
            return False

        logger.info(f'[科研-维护] NextRun {research_next_run} 跨过维护 {maintain}，'
                    f'钳到强制运行点 {target}')
        self.config.task_delay(target=target, task='Research')
        return True

    def get_next_task(self):
        """
        获取下一个待执行的任务。

        如果任务尚未到执行时间，根据 Optimization_WhenTaskQueueEmpty 设置
        选择等待策略（关闭游戏 / 前往主页 / 停留原地），然后阻塞等待。

        同时检查任务是否在运行时禁用列表中（因失败保护被自动关闭）。
        由于 ``get_next()`` 只会返回配置中已启用的任务，能从调度中取到
        禁用列表中的任务，说明用户已在 WebUI 重新启用它（或 task_call
        强制启用），此时解除运行时禁用并恢复正常调度，避免任务被无限
        跳过形成调度循环。

        Returns:
            str: 下一个任务的方法名（如 'Restart'、'Commission'）。
        """
        while 1:
            task = self.config.get_next()
            self.config.task = task
            self.config.bind(task)

            # 任务因失败保护被自动关闭后的运行时双保险。
            # get_next() 已过滤 Enable=False 的任务，此处命中说明配置中
            # 该任务已重新启用，解除禁用即可；仅当配置仍未持久化启用状态
            # 时（异常场景）才跳过并延迟。
            if task.command in self._disabled_tasks_by_protection:
                enabled = self.config.cross_get(
                    keys=f'{task.command}.Scheduler.Enable', default=False
                )
                if enabled:
                    logger.info(
                        f'[Alas] 任务 `{task.command}` 已重新启用，解除失败保护禁用'
                    )
                    self._disabled_tasks_by_protection.discard(task.command)
                else:
                    logger.info(
                        f'[Alas] 任务 `{task.command}` 因失败保护处于禁用状态，跳过调度'
                    )
                    self.config.task_delay(task.command, target=current_time() + timedelta(hours=24))
                    del_cached_property(self, 'config')
                    continue

            # 科研跨夜维护兜底：排程越过维护前 1 小时时拉回来强制运行一次。
            # 公告只在 00:05 / 06:00 / 18:00 三个检查点查询，其余时间读缓存。
            if self._clamp_research_maintain(task):
                del_cached_property(self, 'config')
                continue

            from module.base.resource import release_resources
            if self.config.task.command != 'Alas':
                release_resources(next_task=task.command)

            if task.next_run > current_time():
                logger.info(f'[Alas] 等待直到 {task.next_run} 执行任务 `{task.command}`')
                self.is_first_task = False
                method = self.config.Optimization_WhenTaskQueueEmpty
                wait_duration = task.next_run - current_time()
                warmup_enable = bool(getattr(self.config, 'EmulatorOptimization_WarmupEnable', True))

                # 任务预热可用性：仅对非 Restart 任务预热（Restart 任务自身会启动
                # 模拟器/游戏并登录，无需也不应预热），且剩余等待须超过对应场景
                # 提前量，确保预热点（next_run - 提前量）落在未来、尚可等待。
                def can_warmup(cold):
                    """返回当前是否应当执行某场景（cold / 仅游戏）的任务预热。"""
                    if not warmup_enable or task.command == 'Restart':
                        return False
                    lead = self._warmup_lead_seconds(cold)
                    return task.next_run - current_time() > timedelta(seconds=lead)

                close_wait_minutes = self._long_wait_close_emulator_minutes()
                if (
                    self.config.EmulatorOptimization_CloseEmulatorDuringLongWait
                    and wait_duration > timedelta(minutes=close_wait_minutes)
                    and 'device' in self.__dict__ and self.device.emulator_instance is not None  # 远程设备（无线 ADB / SSH）没有本地模拟器实例可管理，跳过关闭流程，走常规等待逻辑
                ):
                    logger.info(
                        f'下一个任务 `{task.command}` 将在 {wait_duration} 后运行，'
                        f'超过设定的 {close_wait_minutes} 分钟，等待期间关闭模拟器'
                        + ('，并启用任务预热提前启动' if can_warmup(True) else '')
                    )
                    release_resources()
                    self.device.release_during_wait()
                    stopped = False
                    try:
                        stopped = bool(self.device.emulator_stop())
                        if stopped:
                            logger.info('[Alas] 等待期间已关闭模拟器')
                        else:
                            logger.warning('[Alas] 等待期间关闭模拟器失败，继续等待')
                    except Exception as e:
                        logger.warning(f'[Alas] 等待期间关闭模拟器失败，继续等待: {e}')
                    if 'device' in self.__dict__:
                        del_cached_property(self, 'device')
                    if stopped and can_warmup(True):
                        # 预热路径：等到预热点，提前启动模拟器并登录到主界面，再
                        # 补足剩余等待后直接执行该任务（跳过 Restart 冷启动）。
                        # 预热成功后的剩余等待恒小于提前量，配置热重载导致 re-entry
                        # 时不会二次关闭/二次预热，无需额外防抖状态。关闭模拟器后、
                        # 到达预热点前绝不触碰 self.device，以免 Device.__init__
                        # 自动把模拟器提前拉起、破坏省资源等待。
                        if not self.wait_until(task.next_run - timedelta(
                                seconds=self._warmup_lead_seconds(True))):
                            del_cached_property(self, 'config')
                            continue
                        if self._warmup_prestart(cold=True):
                            if not self.wait_until(task.next_run):
                                del_cached_property(self, 'config')
                                continue
                            break
                        # 预热失败：与现状一致，交由 Restart 有耐心地恢复
                        self.config.task_call('Restart')
                        del_cached_property(self, 'config')
                        continue
                    # 原逻辑（未启用预热 / Restart 任务 / 关闭模拟器失败）
                    if not self.wait_until(task.next_run):
                        del_cached_property(self, 'config')
                        continue
                    self._start_emulator_after_long_wait()
                    if task.command != 'Restart':
                        self.config.task_call('Restart')
                        del_cached_property(self, 'config')
                        continue
                elif method == 'close_game':
                    if can_warmup(cold=False):
                        # 预热路径：关闭游戏 → 等到预热点提前启动登录 → 直接执行任务
                        logger.info('[Alas] 等待期间关闭游戏，并在任务开始前预热启动')
                        self.device.app_stop()
                        release_resources()
                        self.device.release_during_wait()
                        if not self.wait_until(task.next_run - timedelta(
                                seconds=self._warmup_lead_seconds(False))):
                            del_cached_property(self, 'config')
                            continue
                        if self._warmup_prestart(cold=False):
                            if not self.wait_until(task.next_run):
                                del_cached_property(self, 'config')
                                continue
                            break
                        self.config.task_call('Restart')
                        del_cached_property(self, 'config')
                        continue
                    elif warmup_enable and task.command != 'Restart':
                        # 预热开启但剩余等待不足提前量：关掉再提前启动得不偿失。
                        # 游戏仍在运行时保留运行，原地等待后直接执行任务；若游戏已被
                        # 此前的预热流程关闭（如配置热重载打断预热后重入本分支），
                        # 则保持关闭等待，结束后交由 Restart 重新拉起，避免带着已
                        # 关闭的游戏直接执行任务。
                        if self.device.app_is_running_bounded():
                            remaining = task.next_run - current_time()
                            logger.info(
                                f'[Alas] 预热开启但剩余等待 {remaining} 不超过提前量，'
                                '跳过关闭游戏，原地等待'
                            )
                            release_resources()
                            self.device.release_during_wait()
                            if not self.wait_until(task.next_run):
                                del_cached_property(self, 'config')
                                continue
                        else:
                            logger.info(
                                '[Alas] 预热开启但游戏未运行，保持关闭等待，'
                                '结束后交由 Restart 恢复'
                            )
                            release_resources()
                            self.device.release_during_wait()
                            if not self.wait_until(task.next_run):
                                del_cached_property(self, 'config')
                                continue
                            self.config.task_call('Restart')
                            del_cached_property(self, 'config')
                            continue
                    else:
                        # 原 close_game 逻辑（未启用预热 / Restart 任务）
                        logger.info('[Alas] 等待期间关闭游戏')
                        self.device.app_stop()
                        release_resources()
                        self.device.release_during_wait()
                        if not self.wait_until(task.next_run):
                            del_cached_property(self, 'config')
                            continue
                        if task.command != 'Restart':
                            self.config.task_call('Restart')
                            del_cached_property(self, 'config')
                            continue
                elif method == 'goto_main':
                    logger.info('[Alas] 等待期间前往主页面')
                    self.run('goto_main')
                    release_resources()
                    self.device.release_during_wait()
                    if not self.wait_until(task.next_run):
                        del_cached_property(self, 'config')
                        continue
                elif method == 'stay_there':
                    release_resources()
                    self.device.release_during_wait()
                    if not self.wait_until(task.next_run):
                        del_cached_property(self, 'config')
                        continue
                else:
                    logger.warning(f'[Alas] 无效的 Optimization_WhenTaskQueueEmpty: {method}, 回退到 stay_there')
                    release_resources()
                    self.device.release_during_wait()
                    if not self.wait_until(task.next_run):
                        del_cached_property(self, 'config')
                        continue
            break

        AzurLaneConfig.is_hoarding_task = False
        return task.command

    def loop(self):
        logger.set_file_logger(self.config_name)
        logger.info(f'[Alas] 启动调度器循环: {self.config_name}')

        from module.config.utils import is_oobe_needed

        if is_oobe_needed():
            logger.error_context(
                title='未检测到配置文件',
                reason='项目尚未完成首次配置，或 config 目录中的配置文件缺失。',
                impact='调度器无法启动。',
                action='运行 `uv run python gui.py` 打开 WebUI，完成初次设置后再启动调度器。',
                level=50,
            )
            exit(1)

        # 每日自动备份
        try:
            from module.base.backup import backup
            today = datetime.now().strftime('%Y-%m-%d')
            if getattr(self, 'last_backup_date', None) != today:
                backup()
                self.last_backup_date = today
        except Exception as e:
            logger.warning(f'每日自动备份失败，已跳过本次备份：{e}')

        # 全局异常连续失败计数与阈值
        consecutive_global_failures = 0
        MAX_GLOBAL_FAILURES = 3
        RESTART_DELAY = 20
        LONG_WAIT = 300

        # 自愈：Restart 任务设计上不可关闭（GUI 中无开关）。历史版本的任务
        # 失败保护曾可能误关闭它，导致游戏永远无法启动且用户无恢复手段。
        # 启动时强制恢复启用状态，覆盖存量损坏配置。
        try:
            if not self.config.cross_get(keys='Restart.Scheduler.Enable', default=True):
                logger.warning('[Alas] 检测到 Restart 任务被禁用（设计上不可关闭），自动恢复启用')
                self.config.modified['Restart.Scheduler.Enable'] = True
                self.config.save()
                self._disabled_tasks_by_protection.discard('Restart')
        except Exception as e:
            logger.warning(f'[Alas] Restart 任务启用状态自愈失败: {e}')

        # 启动看门狗守护线程
        self.watchdog.start()
        # 启动模拟器卡死保护守护线程（独立于 Watchdog，检测 ADB 心跳）
        self.crash_guard.start()

        while 1:
            try:
                # 每进入一轮新调度就重置"错误现场已保存"标记：上一轮任务级异常
                # 保存过现场后，若调度停在等待里（如维护等待、长等待）没走到
                # 下一个"开始任务"，标记会一直留着，导致下一轮真正的未处理异常
                # 被当成"已保存"而丢掉堆栈（2026-11-05 10:21 EOFError 现场丢失）。
                self._error_scene_saved = False
                # 检查来自GUI的更新事件
                if self.stop_event is not None:
                    if self.stop_event.is_set():
                        logger.info('[Alas] 检测到更新事件')
                        logger.info(f"[Alas] [{self.config_name}] 已退出。原因: 更新 | Reason: Update")
                        self.watchdog.stop()
                        self.crash_guard.stop()
                        break
                try:
                    if self.recovery.handle_pending():
                        continue
                except RecoveryCoolingDown as cooling:
                    # 冷却中：等到点再说，不累计连续失败轮次，也不推送。
                    del_cached_property(self, 'device')
                    self._wait_recovery_cooldown(cooling)
                    continue
                except RecoveryFailed as failed:
                    # 后台请求的恢复没成功：退避后继续调度，绝不结束进程。
                    # 7x24 场景下一次设备故障不该让整台机器停工；连续失败只
                    # 拉长退避并告警，恢复开关或人工处置才是终止条件。
                    logger.error(f'[Alas] 模拟器恢复未成功，稍后重试: {failed}')
                    consecutive_global_failures += 1
                    wait_seconds = min(300, RESTART_DELAY * max(1, consecutive_global_failures))
                    if consecutive_global_failures >= MAX_GLOBAL_FAILURES:
                        logger.error_context(
                            title='模拟器连续恢复失败',
                            reason=f'已连续 {consecutive_global_failures} 轮恢复未成功。',
                            impact=f'调度器不会退出，将退避 {wait_seconds} 秒后继续尝试。',
                            action='检查模拟器进程是否卡死、宿主机资源是否耗尽；'
                                   '必要时手动重启模拟器或关闭 CrashProtection。',
                            level=30,
                        )
                        handle_notify(
                            self.config.Error_OnePushConfig,
                            title=f"AzurPilot <{self.config_name}> 警告",
                            content=f"<{self.config_name}> 模拟器连续恢复失败，仍在重试",
                        )
                    time.sleep(wait_seconds)
                    continue
                # 检查游戏服务器维护（检查器降级为 None 时跳过，
                # 不能因为查不到服务器状态而阻断挂机）
                checker = self.checker
                if checker is not None:
                    if self._close_emulator_for_maintenance(checker):
                        # 维护期间关掉的模拟器已经等到开服：重置定时重启基准，
                        # 让 Restart 重新拉起模拟器并登录（等价于做过一次重启）
                        self.last_emulator_restart_time = time.monotonic()
                        del_cached_property(self, 'config')
                        self.config.task_call('Restart')
                        continue
                    with self._maintenance_wait():
                        checker.wait_until_available()
                if checker is not None and checker.is_recovered():
                    # 服务器恢复后强制刷新配置，修复阻塞期间配置未更新的问题
                    del_cached_property(self, 'config')
                    logger.info('[Alas] 服务器或网络已恢复。重启游戏客户端')
                    self.config.task_call('Restart')
                # 检查计划的模拟器重启（在任务之间，不会中断正在运行的任务）
                if self.config.EmulatorManagement_ScheduledEmulatorRestart:
                    elapsed_hours = (time.monotonic() - self.last_emulator_restart_time) / 3600
                    interval = self.config.EmulatorManagement_RestartIntervalHours
                    if elapsed_hours >= interval:
                        logger.hr('[Alas] 计划的模拟器重启', level=1)
                        logger.info(f'[Alas] 模拟器已运行 {elapsed_hours:.1f} 小时, '
                                    f'计划重启间隔为 {interval} 小时')
                        if self._try_restart_emulator(source='scheduled'):
                            self.last_emulator_restart_time = time.monotonic()
                            self.config.task_call('Restart')
                            del_cached_property(self, 'config')
                            continue
                        else:
                            logger.warning('[Alas] 计划的模拟器重启失败，继续正常运行')

                # 获取任务
                task = self.get_next_task()
                # 初始化设备并更改服务器
                _ = self.device
                self.device.config = self.config
                # 跳过第一次重启
                if self.is_first_task and task == 'Restart':
                    logger.info('[Alas] 调度器启动时跳过任务 `Restart`')
                    self.delay_next_restart()
                    del_cached_property(self, 'config')
                    continue

                # PrivateQuarters 守卫：当天 Restart 尚未执行时延迟 PrivateQuarters
                # 避免在每日刷新前执行导致亲密度次数读取为 0/3
                if task == 'PrivateQuarters':
                    restart_next_run = self.config.cross_get(
                        keys='Restart.Scheduler.NextRun'
                    )
                    now = current_time()
                    if (
                        isinstance(restart_next_run, datetime)
                        and restart_next_run > now
                        and restart_next_run.date() == now.date()
                    ):
                        new_run = (restart_next_run + timedelta(minutes=1))
                        logger.info('[Alas] PrivateQuarters 等待 Restart 完成')
                        logger.info(f'[Alas] 延迟 PrivateQuarters 到 {new_run}')
                        self.config.cross_set(
                            'PrivateQuarters.Scheduler.NextRun', new_run
                        )
                        del_cached_property(self, 'config')
                        continue

                # 运行
                logger.info(f'[Alas] 调度器: 开始任务 `{task}`')
                self.device.stuck_record_clear()
                self.device.click_record_clear()
                logger.hr(task, level=0)
                # 每个任务开始前清除错误现场已保存标记；任务级异常保存后，
                # 调度器循环据此去重，避免重复落盘和重复倾倒堆栈
                self._error_scene_saved = False
                # 激活看门狗：任务执行期间监控日志心跳和运行时间
                self.watchdog.activate(task)
                # 激活卡死保护：任务执行期间探测 ADB 心跳
                self.crash_guard.activate(task)
                success = self.run(inflection.underscore(task))
                # 任务结束，暂停看门狗与卡死保护（等待期间不监控）
                self.watchdog.deactivate()
                self.crash_guard.deactivate()
                logger.info(f'[Alas] 调度器: 结束任务 `{task}`')
                self.is_first_task = False

                # 每任务推送通知（须在 config_generated 刷新前读取）
                if success is not None:
                    try:
                        if getattr(self.config, 'Scheduler_PushNotification', False):
                            if success == True:
                                status = '成功'
                            elif success == 'recoverable':
                                status = '成功（有可恢复错误需关注）'
                            else:
                                status = '失败'
                            task_display = _get_task_display_name(task)
                            handle_notify(
                                self.config.Error_OnePushConfig,
                                title=f"[AzurPilot] <{self.config_name}> {task_display} {status}",
                                content=f"<{self.config_name}> 任务 {task_display} —— {status}",
                            )
                    except Exception:
                        logger.warning('[Alas] 每任务推送通知异常，已跳过')

                # 检查失败
                # 单个任务连续失败三次终止程序
                # 注意：可恢复错误 (success == 'recoverable') 不计入失败次数
                failed = deep_get(self.failure_record, keys=task, default=0)
                if success == True:
                    failed = 0  # 成功，重置计数
                elif success == 'recoverable':
                    # 可恢复错误（如 GameStuckError），不增加失败计数
                    # 但也不重置，保持之前的计数
                    logger.info(f'[Alas] 任务 `{task}` 遇到可恢复错误，不计入失败限制')
                else:
                    failed = failed + 1  # 不可恢复错误，增加计数
                deep_set(self.failure_record, keys=task, value=failed)

                # 任务失败保护：在时间窗口内同一错误原因累计达到阈值时自动关闭任务
                if self._check_task_failure_protection(task, success):
                    # 任务已被自动关闭，跳过后续的退出逻辑，继续调度其他任务
                    # 同时重置 failure_record，避免残留计数在用户重新启用任务后误触发退出
                    deep_set(self.failure_record, keys=task, value=0)
                    del_cached_property(self, 'config')
                    checker = self.checker
                    if checker is not None:
                        checker.check_now()
                    continue

                # 当 TaskFailureProtection 启用时，由 TFP 统一控制失败次数阈值，
                # 跳过硬编码 3 次退出逻辑，避免 TFP 配置 >3 时被提前终止
                try:
                    tfp_enabled = self.config.TaskFailureProtection_Enable
                except Exception:
                    tfp_enabled = False

                strict_restart = self.config.Error_StrictRestart and failed >= 1 and self.config.cross_get(
                    keys=f'{task}.Scheduler.Sensitive', default=False
                )
                # 豁免任务（如 Restart）不允许被 TFP 自动关闭，因此不能被 TFP
                # 接管失败阈值——否则会无限失败无限重启，必须保留 3 次退出逻辑
                tfp_exempt = task in PROTECTION_EXEMPT_TASKS
                if (failed >= 3 and (not tfp_enabled or tfp_exempt)) or strict_restart:
                    reason = '任务配置或使用方式不符合要求，也可能是任务本身存在问题。'
                    action = '检查任务选项帮助和错误现场；确认配置正确后再重试。'
                    if strict_restart:
                        reason += '该任务是重启敏感任务，失败后禁止自动重启。'
                        action += '如需自动恢复，请关闭对应任务的 StrictRestart；否则手动接管游戏。'
                    logger.error_context(
                        title=f'任务连续失败，需要人工介入（{task}）',
                        reason=f'该任务已连续失败 {failed} 次。{reason}',
                        impact='调度器将停止，避免继续执行造成重复操作或数据异常。',
                        action=action,
                        level=50,
                    )
                    # 错误推送正文注入【当前任务名】前缀（_error_notify 内部含降级保护）
                    self._error_notify(
                        task,
                        title=f"AzurPilot <{self.config_name}> crashed",
                        content=f"<{self.config_name}> RequestHumanTakeover\nTask `{task}` failed {failed} or more times.",
                    )
                    notify_webui(
                        self.config_name,
                        title=f"诶呀！{self.config_name}出现了问题喵！",
                        content=f"因为 {task} 任务失败次数过多喵！",
                    )
                    exit(1)

                if success == True:
                    del_cached_property(self, 'config')
                    consecutive_global_failures = 0 # 任务成功时重置全局失败计数器
                    self.consecutive_game_stuck = 0
                    self.consecutive_adb_offline = 0
                    self.consecutive_unexpected_error = 0
                    self.script_error_count = 0
                    # 任务成功，清除该任务的失败保护记录
                    self.failure_tracker.clear_task_failures(task)
                    continue
                elif success == 'recoverable' or self.config.Error_HandleError:
                    # 可恢复错误或启用了错误处理，刷新配置后继续循环
                    del_cached_property(self, 'config')
                    checker = self.checker
                    if checker is not None:
                        checker.check_now()
                    continue
                else:
                    self.watchdog.stop()
                    self.crash_guard.stop()
                    break

            # RecoveryStopped 继承 SystemExit，except Exception 抓不住。
            # 历史缺陷：它从 run() 冒泡到这里直接穿出循环，worker 进程
            # 无声退出（无 traceback、无收尾日志）。2026-10-24 14:54 事故
            # 即此路径：恢复失败遗留中毒 Device 缓存，下一轮 Restart 的
            # session_guard 抛 DeviceSessionExpired，pending 已消费，
            # run() 596 行 raise RecoveryStopped 杀死进程。
            # 这里捕获后留一行明确日志再按约定停止配置，消灭无声死亡。
            except RecoveryStopped as e:
                logger.error_context(
                    title='恢复流程要求停止当前配置',
                    reason=f'{e}',
                    impact='调度器将停止运行（人为终止条件，非崩溃）。',
                    action='重新启动配置前请先确认模拟器状态；反复出现时检查恢复开关。',
                    level=30,
                )
                self.watchdog.stop()
                self.crash_guard.stop()
                break

            # 冷却期不执行任何启停，等到点再来：不计入连续失败、不推送、
            # 也不走指数退避（否则 600 秒冷却会被报成 3 轮「恢复失败」）。
            except RecoveryCoolingDown as e:
                del_cached_property(self, 'device')
                self._wait_recovery_cooldown(e)
                continue

            # 设备侧恢复失败（模拟器没能重启起来）不是脚本缺陷：退避后继续，
            # 绝不累计到全局失败上限而退出进程。
            # 历史缺陷（2026-10-26 04:42）：device 属性抛出 RecoveryFailed 后
            # 落入下方 except Exception，被当成未处理异常；三次即 exit(1)，
            # 表现为"模拟器起不来 → 脚本自杀 → 停机数小时"。
            # 与 2059 行 handle_pending 的失败分支保持同一套退避口径。
            except RecoveryFailed as e:
                consecutive_global_failures += 1
                self.is_first_task = False
                del_cached_property(self, 'device')
                wait_seconds = min(300, RESTART_DELAY * max(1, consecutive_global_failures))
                logger.error(
                    f'[Alas] 本轮设备恢复未成功，{wait_seconds} 秒后重试: {e}'
                )
                if consecutive_global_failures >= MAX_GLOBAL_FAILURES:
                    logger.error_context(
                        title='模拟器连续恢复失败',
                        reason=f'已连续 {consecutive_global_failures} 轮恢复未成功。',
                        impact=f'调度器不会退出，将退避 {wait_seconds} 秒后继续尝试。',
                        action='检查模拟器进程是否卡死、宿主机资源是否耗尽；'
                               '必要时手动重启模拟器或关闭崩溃保护。',
                        level=30,
                    )
                self.watchdog.deactivate()
                self.crash_guard.deactivate()
                time.sleep(wait_seconds)
                continue

            # 捕获全局异常并执行重启
            except Exception as e:
                consecutive_global_failures += 1
                self.is_first_task = False
                # 暂停看门狗与卡死保护，避免恢复期间误触发
                self.watchdog.deactivate()
                self.crash_guard.deactivate()
                import traceback

                # 任务失败保护：全局异常也计入失败次数
                try:
                    current_task = None
                    try:
                        current_task = task
                    except NameError:
                        pass
                    if current_task is not None:
                        if self._check_task_failure_protection(current_task, False):
                            # 任务已被自动关闭，跳过重启，继续调度其他任务
                            del_cached_property(self, 'config')
                            checker = self.checker
                            if checker is not None:
                                checker.check_now()
                            consecutive_global_failures = 0
                            continue
                except Exception:
                    logger.warning('[Alas] 失败保护检查异常，已跳过')

                already_saved = getattr(self, '_error_scene_saved', False)
                if already_saved:
                    # 任务级异常处理已保存错误现场并输出完整堆栈，这里只记
                    # 摘要，避免同一异常重复落盘、重复倾倒运行日志
                    logger.warning(
                        f'[Alas] 调度器捕获异常（错误现场已保存，详见 log/error/{self.config_name}）: '
                        f'{type(e).__name__}: {e}'
                    )
                else:
                    logger.exception_context(
                        title='调度器循环发生未处理异常',
                        exc=e,
                        impact='本轮任务中断，调度器将尝试执行 Restart 后继续运行。',
                        action='关注下方堆栈；若连续发生，请检查设备连接、配置和最近更新的资源。',
                    )
                    # 调度器级异常同样保存错误现场，避免只留在运行日志里无法回溯
                    self.save_error_scene()
                    # 即使没有达到重启或失败上限，也第一时间自动请求分析崩溃原因
                    try:
                        if hasattr(self, 'config') and getattr(self.config, 'Error_LlmAnalysis', False):
                            from module.llm import analyze_exception
                            analyze_exception(self.config, e)
                    except Exception as ex:
                        logger.error(f'[Alas] LLM错误分析失败: {ex}')
                self._error_scene_saved = False
                logger.warning(
                    f">>> 这是第 {consecutive_global_failures} 次连续全局失败，共 {MAX_GLOBAL_FAILURES} 次。"
                )

                # 检查是否达到重试上限
                if consecutive_global_failures >= MAX_GLOBAL_FAILURES:
                    logger.error_context(
                        title='调度器达到连续失败上限',
                        reason=f'全局异常已连续发生 {MAX_GLOBAL_FAILURES} 次。',
                        impact='自动恢复已停止，AzurPilot 将退出。',
                        action='查看错误现场中的 log.txt 和截图，修复根因后重新启动；提交问题时请附带该现场。',
                        exc=e,
                        level=50,
                    )
                    self.save_error_scene()
                    exit(1)

                # 尝试重启
                logger.warning("[Alas] 尝试通过强制执行 RESTART 任务来恢复...")
                try:
                    # 注入 Restart 任务
                    self.config.task_call('Restart')
                    # 重新加载配置
                    del_cached_property(self, 'config')
                    logger.info("[Alas] 已为下一个循环安排了 `Restart` 任务。")
                except Exception as restart_e:
                    logger.exception_context(
                        title='无法安排 Restart 恢复任务',
                        exc=restart_e,
                        impact='调度器无法自动恢复，本轮循环结束后仍可能再次失败。',
                        action='检查配置是否可读、Restart 任务是否启用，以及设备是否仍在线。',
                    )

                # 等待一段时间后开始下一次循环
                wait_seconds = RESTART_DELAY if consecutive_global_failures < 4 else LONG_WAIT
                logger.info(
                    f"调度器将在 {wait_seconds} 秒后从头重试。"
                )
                time.sleep(wait_seconds)

if __name__ == '__main__':
    alas = AzurLaneAutoScript()
    alas.loop()
