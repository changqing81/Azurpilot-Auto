"""模拟器恢复协调器：后台只请求，旧任务退出后由调度器恢复。"""

import json
import threading
from contextlib import contextmanager
from pathlib import Path

from module.device.session import DeviceSessionExpired, RecoveryStopped
from module.exception import EmulatorOpBusy, RecoveryCoolingDown, RecoveryFailed
from module.handler.emulator_health import AdbProbe
from module.handler.emulator_recovery_state import CoolingDown, InstanceLease, RecoveryBlocked
from module.logger import logger
from module.notify import handle_notify


RECOVERY_TIMEOUT = 420
# 纯启动（实例本来就停着）只下发一条拉起命令，风险远低于「先杀进程再启动」，
# 因此不消耗 CrashMaxRestarts 额度，只用短冷却限速，防止命令风暴。
LAUNCH_COOLDOWN_SECONDS = 30
LAUNCH_WINDOW_SECONDS = 1800


class EmulatorRecovery:
    """一次恢复持有完整实例租约；失败计账，禁止残留执行者与新任务并行。"""

    def __init__(self, alas):
        self.alas = alas
        self.owner = threading.get_ident()
        # 推送展示名：优先配置实例名；测试/工具用 SimpleNamespace 时降级为固定文案。
        self._display_name = getattr(alas, 'config_name', None) or 'AzurPilot'
        self._request_lock = threading.Lock()
        self.pending = None
        self.cancel = threading.Event()
        self.worker = None

    def option(self, group, key, default):
        """动作前读取落盘开关，任务长时间阻塞时也能响应 GUI 关闭。"""
        value = getattr(self.alas.config, f'{group}_{key}', default)
        name = getattr(self.alas, 'config_name', None)
        if isinstance(name, str):
            path = Path('config') / f'{name}.json'
            if path.is_file():
                try:
                    data = json.loads(path.read_text(encoding='utf-8'))
                    # 模拟器选项已迁到独立任务，新位置优先，兼容旧配置。
                    legacy = data.get('Alas', {}).get(group, {}).get(key, value)
                    if group == 'EmulatorManagement':
                        value = data.get('EmulatorSettings', {}).get(group, {}).get(key, legacy)
                    else:
                        value = legacy
                except (OSError, ValueError, AttributeError, TypeError):
                    # 无法确认配置时不允许破坏性动作。
                    return False if isinstance(default, bool) else default
        return value if type(value) is type(default) else default

    def _notify(self, title, content):
        """恢复结果推送：与"游戏卡住"等错误告警同通道（Error_OnePushConfig）。

        通知只是旁路动作：读取配置或发送失败一律只记日志，
        绝不反过来影响恢复流程本身。
        """
        try:
            handle_notify(getattr(self.alas.config, 'Error_OnePushConfig', ''),
                          title=title, content=content)
        except Exception as exc:
            logger.warning(f'[模拟器恢复] 结果推送发送失败: {exc}')

    def allowed(self, source):
        event = getattr(self.alas, 'stop_event', None)
        if event is not None and event.is_set():
            return False
        # cancel 仅在「执行者还活着」时视为有效中止信号（杀 runaway 线程用）；
        # 执行者已退出后的残留置位属历史污染，不得拦截新一轮恢复。
        worker_alive = self.worker is not None and self.worker.is_alive()
        if (worker_alive and self.cancel.is_set()) \
                or self.option('EmulatorManagement', 'CrashDryRun', False):
            return False
        # 2026-10-25 鹿管机事故根因：失败分支曾把 cancel 置位且无人清除，
        # 下一轮恢复在此被毒标记拦截，报「未允许自动恢复」误导排查方向。
        if source == 'crash':
            return self.option('EmulatorManagement', 'CrashProtection', False)
        if source in ('scheduled', 'force_scheduled_restart'):
            enabled = self.option('EmulatorManagement', 'ScheduledEmulatorRestart', False)
            return enabled and (source == 'scheduled' or self.option('EmulatorManagement', 'ForceScheduledRestart', False))
        if source == 'offline':
            return self.option('Error', 'AdbOfflineRestart', False)
        if source == 'game':
            return self.option('Error', 'GameStuckRestart', False)
        return self.option('Error', 'HandleError', True)

    def request(self, reason, source='crash', device=None):
        """不在检测线程启停或替换设备；旧任务在下一个设备边界退出。"""
        if not self.allowed(source):
            return False
        with self._request_lock:
            current = self.alas.__dict__.get('device')
            if device is not None and current is not device:
                return False
            if current is None or self.pending is not None:
                return False
            self.pending = (reason, source)
            current.invalidate_session(reason)
        logger.warning(f'[模拟器恢复] 已请求退出旧任务: {reason}')
        return True

    @contextmanager
    def task_scope(self):
        """在异常分类之前识别会话失效，底层重试改写异常也不会丢失请求。"""
        if self.pending is not None:
            raise DeviceSessionExpired('任务开始前存在设备恢复请求')
        try:
            yield
        except Exception as exc:
            if self.pending is not None:
                raise DeviceSessionExpired('设备恢复请求要求退出当前任务') from exc
            raise
        else:
            if self.pending is not None:
                raise DeviceSessionExpired('任务返回时存在设备恢复请求')

    def handle_pending(self):
        """只能在任务栈退出后调用；不能把旧任务的返回值当成成功。"""
        if self.pending is None:
            return False
        reason, source = self.pending
        self.pending = None
        if not self.allowed(source):
            raise RecoveryStopped('恢复请求已取消，旧设备保持失效，请重新启动配置')
        logger.warning(f'[模拟器恢复] 旧任务已退出，开始处理: {reason}')
        if not self.restart(source):
            raise RecoveryStopped('恢复开关已关闭，停止当前配置')
        self.alas.config.task_call('Restart')
        return True

    @staticmethod
    def _instance_running(target):
        """探测实例当前是否在运行，探测失败一律按「在运行」处理。

        保守方向很重要：把正在运行的实例误判成已停止，就会走上不受配额
        约束的纯启动路径，等于绕过卡死保护。已有的恢复流程里 stop() 幂等、
        多走一次无害，所以这里宁可严格。

        Returns:
            bool: True 表示在运行（或无法确认，按在运行处理）。
        """
        try:
            return bool(target.running())
        except Exception as exc:
            logger.warning(f'[模拟器恢复] 无法确认实例运行状态，按运行中处理: {exc}')
            return True

    def probe(self, platform=None):
        """冻结明确的 serial 和已解析 ADB 路径，删除 Device 不改变探测目标。"""
        device = self.alas.__dict__.get('device')
        target = platform if platform is not None else device
        if target is None:
            from module.device.platform import Platform
            target = Platform(self.alas.config, connect=False)
        return AdbProbe(target.adb_binary, target.serial,
                        getattr(self.alas.config, 'Emulator_PackageName', 'auto'))

    def restart(self, source='error'):
        """调度线程独占恢复；超时只取消后续动作，返回可重试的失败。

        Raises:
            RecoveryBlocked: 当前状态不允许执行（旧执行者存活、目标变更等）。
            RecoveryCoolingDown: 预算仍在冷却期，本轮未执行任何启停，等剩余秒数即可。
            RecoveryFailed: 本轮恢复未成功，属设备侧问题，调用方应退避重试。
        """
        if threading.get_ident() != self.owner:
            raise RecoveryBlocked('恢复只能在旧任务退出后的调度线程执行')
        if not self.allowed(source):
            return False
        if source == 'game' and self.probe().heartbeat():
            logger.warning('[模拟器恢复] 系统心跳正常，游戏异常不升级为模拟器重启')
            return False
        if self.worker is not None and self.worker.is_alive():
            raise RecoveryFailed('上一恢复执行者尚未退出，本次恢复跳过')
        # 上一执行者已退出：它遗留的 cancel 只可能是失败分支的历史置位
        #（本修复后已不再产生）或用户停止信号。用户停止信号在上方
        # allowed() 里经 stop_event 检查（同一来源），此处回收过期置位，
        # 保证「失败 → 退避 → 重试」链路不被毒标记拦截。
        self.cancel.clear()
        result = []
        error = []

        def checkpoint():
            if not self.allowed(source):
                # 用户主动关闭恢复开关/发出停止请求：这是人为终止条件，
                # 与"设备没能恢复"性质不同，仍按约定停止配置。
                raise RecoveryStopped('恢复过程中收到停止请求或开关已关闭')

        def recover():
            # 锁由实际执行者持有到结束；调用方超时不会释放另一线程的锁。
            lock = self.alas._emulator_lock
            if not lock.acquire(blocking=False):
                error.append(EmulatorOpBusy('已有模拟器恢复正在执行'))
                return
            try:
                from module.device.platform import Platform
                from module.handler.emulator_target import RecoveryTarget
                checkpoint()
                platform = Platform(self.alas.config, connect=False)
                target = RecoveryTarget(platform)
                previous = self.alas.__dict__.get('device')
                previous_serial = getattr(previous, 'serial', platform.serial)
                if previous_serial != platform.serial:
                    raise RecoveryBlocked('配置中的设备目标已改变，取消旧实例恢复')
                probe = self.probe(platform)
                with InstanceLease(target.identity) as lease:
                    checkpoint()
                    # 实例已经停着时本轮只会执行 start：这是开机、用户手动关闭
                    # 模拟器之后的正常路径，不该消耗「卡死重启」额度，也不该被
                    # 600 秒冷却拦在门外。2026-11-04 实测：手动叉掉模拟器后重启
                    # 脚本，冷却未过 → 一次都没有真正尝试启动，只刷了 6 分钟
                    # 「仍在恢复冷却期」，用户看到的就是"明明能启动却拉不起来"。
                    if self._instance_running(target):
                        lease.reserve(
                            maximum=max(1, self.option('EmulatorManagement', 'CrashMaxRestarts', 3)),
                            window=max(1, self.option('EmulatorManagement', 'CrashRestartWindowHours', 6)) * 3600,
                            cooldown=max(60, self.option('EmulatorManagement', 'CrashCooldownSeconds', 600)),
                        )
                    else:
                        logger.info('[模拟器恢复] 实例当前未运行，本轮只做拉起，不占用卡死重启额度')
                        lease.reserve(
                            maximum=None,
                            window=LAUNCH_WINDOW_SECONDS,
                            cooldown=LAUNCH_COOLDOWN_SECONDS,
                            bucket='launch',
                        )
                    old = self.alas.__dict__.get('device')
                    if old is not None:
                        old.close_session()
                    checkpoint()
                    # 每个事务只执行一轮停启，平台内部重试不能绕过统一额度。
                    target.stop(checkpoint)
                    stopped = target.wait_stopped(self.cancel, checkpoint)
                    if not stopped:
                        # 正常关闭失败 = 模拟器死机。此时厂商 shutdown 命令发出去
                        # 也没有响应，实例状态永远是「运行中」，不死心就只能一直
                        # 卡在这一步——2026-12-07 凌晨连撞 5 次额度上限放弃自愈。
                        # 这里按「本实例」的进程号补一刀，再确认一次；多开共享的
                        # GUI 主程序绝不触碰（见 emulator_target.force_kill）。
                        if self.option('EmulatorManagement', 'CrashForceKill', False):
                            logger.warning('[模拟器恢复] 常规关闭未生效，判定为模拟器卡死')
                            target.force_kill(checkpoint)
                            # 进程终止后厂商状态查询也要一点时间才刷新
                            stopped = target.wait_stopped(self.cancel, checkpoint, timeout=20)
                        else:
                            logger.warning(
                                '[模拟器恢复] 常规关闭未生效；「卡死时强制结束模拟器进程」'
                                '未开启，保持旧行为不再尝试'
                            )
                    if not stopped:
                        raise RecoveryBlocked('未能确认目标实例完全停止，拒绝启动第二个实例')
                    checkpoint()
                    target.start(checkpoint, self.cancel)
                    if not probe.ready(self.cancel, timeout=300):
                        raise RecoveryBlocked('系统、目标游戏包或截图未在期限内就绪')
                    checkpoint()
                    result.append(True)
            except BaseException as exc:
                error.append(exc)
            finally:
                lock.release()

        self.worker = threading.Thread(target=recover, name='alas-instance-recovery', daemon=True)
        self.worker.start()
        # 给关闭、系统启动和资源释放一个统一上限；每个命令仍有自身超时。
        self.worker.join(timeout=RECOVERY_TIMEOUT)
        if self.worker.is_alive():
            self.cancel.set()
            logger.critical('[模拟器恢复] 本轮恢复超时；旧执行者退出前禁止再发起新恢复')
            self._notify(f"AzurPilot <{self._display_name}> 警告",
                         f"<{self._display_name}> 模拟器恢复超时，稍后自动重试")
            # 设备侧超时不是脚本的错：抛可重试的 RecoveryFailed，
            # 由调度器退避后继续尝试，而不是结束整个配置进程。
            # 与失败分支同理：丢弃带失效标记的旧 Device 缓存，避免下一轮
            # Restart 在 session_guard 处抛 DeviceSessionExpired，
            # 进而以 RecoveryStopped(SystemExit) 无声杀死进程。
            self.alas.__dict__.pop('device', None)
            raise RecoveryFailed('模拟器恢复超时，需要人工检查')
        if error or not result:
            # 不再 cancel.set()：失败后调用方会退避重试，置位会毒死下一轮
            #（2026-10-25 鹿管机：一轮探测超时 → cancel 永久置位 → 后续恢复
            # 全部被 allowed() 拦截 → 调度器停机 6 小时）。cancel 只保留
            # 「用户停止」与「杀超时 runaway 执行者」两个语义。
            detail = str(error[0]) if error else '恢复未完成'
            # 人为终止（用户关开关/取消）沿用原语义；设备侧失败改为可重试。
            if any(isinstance(exc, RecoveryStopped) for exc in error):
                raise RecoveryStopped(detail)
            # 冷却中：本轮没有执行任何启停动作，等冷却结束再来，别当成设备故障。
            # 不推送、不计失败轮次——旧实现把它包装成 RecoveryFailed，600 秒
            # 冷却被报成连续 3 轮「恢复失败」并逐轮推送，掩盖了真实原因。
            cooling = next((item for item in error if isinstance(item, CoolingDown)), None)
            if cooling is not None:
                self.alas.__dict__.pop('device', None)
                logger.warning(f'[模拟器恢复] 冷却中，本轮未执行启停: {cooling}')
                raise RecoveryCoolingDown(str(cooling), remain=cooling.remain,
                                          record=cooling.record)
            # 锁竞争（EmulatorOpBusy）：与冷却期同性质 —— "本轮没干活，稍后自动重试"，
            # 不该推送打扰用户。实测场景：WebUI 重启实例的瞬间新旧进程短暂共存，
            # 新进程 open lock 文件撞上旧进程未释放的 msvcrt 锁
            # （2026-11-16 22:24 推送"[Errno 13] Permission denied ... .lock"就是它）。
            busy = next((item for item in error if isinstance(item, EmulatorOpBusy)), None)
            if busy is not None:
                self.alas.__dict__.pop('device', None)
                logger.warning(f'[模拟器恢复] 锁竞争，本轮未执行启停: {busy}')
                raise RecoveryCoolingDown(str(busy), remain=30.0)
            # 失败也要丢弃旧 Device：失效会话只在本对象上生效，缓存若留在
            # alas.__dict__，下一轮 Restart 的 session_guard 会立刻抛
            # DeviceSessionExpired——此时 pending 已消费完，run() 只能
            # raise RecoveryStopped(SystemExit) 无声杀死整个进程。
            # 2026-10-24 14:54 事故：MuMu 冷启动 info 超时 → 恢复失败 →
            # 3 秒后 Restart 踩中毒缓存，worker 无声退出。
            self.alas.__dict__.pop('device', None)
            logger.critical(f'[模拟器恢复] 本轮恢复未成功: {detail}')
            # 预算熔断（RecoveryBlocked）也走这里：额度耗尽/身份不明时
            # 同样推送给用户，让"脚本已放弃自动恢复"可被外部感知。
            self._notify(f"AzurPilot <{self._display_name}> 警告",
                         f"<{self._display_name}> 模拟器本轮重启未成功: {detail}，稍后自动重试")
            raise RecoveryFailed(detail)
        self.alas.__dict__.pop('device', None)
        logger.info('[模拟器恢复] 系统已就绪；下一轮重新建立设备并执行 Restart，尚未确认游戏登录成功')
        self._notify(f"AzurPilot <{self._display_name}> 模拟器已重启",
                     f"<{self._display_name}> 模拟器卡死保护已按实例重启模拟器，系统就绪，正在重新启动游戏")
        return True
