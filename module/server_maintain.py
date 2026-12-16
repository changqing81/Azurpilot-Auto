"""游戏停服维护公告查询。

按游戏服务器（cn/en/jp/tw）查询官方停服维护公告，返回下一次维护的开始
时间。数据来自 api-blhx-maintain 聚合接口，作战委托的「维护当天作战委托」
与科研批量模式的「维护当天科研」共用这里的查询与解析。

查询只包含服务器名、不携带任何敏感数据，结果只影响任务调度判断。
"""

import re
from datetime import datetime, timedelta, timezone

import requests

from module.config.time_source import now as current_time
from module.config.utils import SERVER_TO_TIMEZONE
from module.logger import logger

# 停服维护时间接口，顶层是国服公告的聚合结果，servers 里按 cn/jp/en/tw 分别给出
# maintenance_date(YYYY-MM-DD) 与 start_time(HH:MM)
MAINTAIN_API = 'https://api-blhx-maintain.nanoda.work/api/maintenance'
# 接口里服务器时区的形状，如 `UTC+8`、`UTC-7`、`UTC+08:00`
MAINTAIN_TIMEZONE = re.compile(r'^UTC([+-])(\d{1,2})(?::?(\d{2}))?$')

# 公告一天只在这几个时间点查（用户设定），其余时间读缓存，避免频繁请求接口
MAINTAIN_CHECK_POINTS = ('00:05', '06:00', '18:00')
# 同一个检查点内查询失败的最多重试次数与间隔：接口抖动时能兜住，又不会变成轮询
MAINTAIN_FAILED_RETRY_LIMIT = 3
MAINTAIN_FAILED_RETRY_MINUTES = 30

# server -> 本检查点的查询结果，进程内缓存，不落盘
_check_cache = {}

# 备用源：聚合接口在公告切换期间可能仍返回上一期已结束的维护公告
# （2026-12-16 实测：16 日凌晨接口还报 12-10 10:00，Wiki 前一天 18:20 已
# 发布 16 日公告），导致调度器以为没有下一次维护。国服公告以 Wiki 新闻
# 公告页上的「YYYY年M月D日HH:MM港区改建」标题为准，只在聚合接口给出的
# 维护已经过去时补查未来最近的一期。仅覆盖国服（cn）。
MAINTAIN_WIKI_API = 'https://wiki.biligame.com/blhx/api.php'
MAINTAIN_WIKI_PAGE = '新闻公告'
MAINTAIN_WIKI_PATTERN = re.compile(
    r'title="(\d{4})年(\d{1,2})月(\d{1,2})日(\d{1,2}):(\d{2})港区改建"')
MAINTAIN_WIKI_HEADERS = {
    'User-Agent': (
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
        '(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36'
    ),
    'Accept-Language': 'zh-CN,zh;q=0.9',
}


def parse_wiki_maintain_starts(html):
    """从 Wiki 新闻公告页的 HTML 里解析国服维护开始时间（UTC+8 本地时间）。

    Args:
        html (str): Wiki 新闻公告页解析后的 HTML 文本。

    Returns:
        list[datetime.datetime]: 页面上所有「港区改建」公告开始时间（naive，
            按国服本地时区 UTC+8 解释），按时间升序。
    """
    starts = []
    for year, month, day, hour, minute in MAINTAIN_WIKI_PATTERN.findall(html or ''):
        try:
            starts.append(datetime(
                int(year), int(month), int(day), int(hour), int(minute)))
        except ValueError:
            continue
    return sorted(set(starts))


def _fetch_wiki_maintain_starts():
    """请求 Wiki 新闻公告页并解析出所有国服维护开始时间（本机 naive 时间）。

    Returns:
        tuple[list[datetime.datetime] | None, str]:
            (维护开始时间列表，失败原因)。成功但页面上没有公告时列表为空、原因空串。
    """
    try:
        response = requests.get(
            MAINTAIN_WIKI_API,
            params={
                'action': 'parse',
                'page': MAINTAIN_WIKI_PAGE,
                'prop': 'text',
                'format': 'json',
                'formatversion': '2',
            },
            headers=MAINTAIN_WIKI_HEADERS,
            timeout=10,
        )
        data = response.json()
        text = (data.get('parse') or {}).get('text') or ''
    except Exception as e:
        logger.warning(f'[维护公告] Wiki 备用源查询失败: {e}')
        return None, str(e)

    starts = parse_wiki_maintain_starts(text)
    converted_starts = []
    for start in starts:
        # 服务器本地时间 → 本机时间，与 _parse_maintain_start 的口径一致
        converted = start.replace(
            tzinfo=timezone(SERVER_TO_TIMEZONE['cn'])).astimezone().replace(tzinfo=None)
        converted_starts.append(converted)
    return converted_starts, ''


def query_next_maintain_wiki(server, now=None):
    """从碧蓝航线 Wiki 补查还没开始的下一次停服维护（仅国服）。

    聚合接口（api-blhx-maintain）返回的是「最新一期」公告，不一定是最新
    已发布的那一期；公告切换滞后期会把已结束的上一期当成「没有下一次维护」。
    这里解析 Wiki 新闻公告页里的港区改建标题，只取晚于 now 的最近一期。
    仅 server == 'cn' 可用（Wiki 新闻公告是国服的内容）。

    Args:
        server (str): 游戏服务器标识，cn / en / jp / tw。
        now (datetime.datetime | None): 当前时间，缺省取 current_time()。

    Returns:
        tuple[datetime.datetime | None, str, bool]:
            (下一次维护开始时间（本机时区），原因，有没有从 Wiki 拿到有效结果)。
    """
    if server != 'cn':
        return None, 'Wiki 备用公告只覆盖国服', False
    if now is None:
        now = current_time()

    starts, error = _fetch_wiki_maintain_starts()
    if starts is None:
        return None, f'Wiki 备用源查询失败: {error}', False

    future = [start for start in starts if start > now]
    if not future:
        return None, 'Wiki 备用源没有查到还没开始的下一次维护', True

    start = min(future)
    reason = f'备用源（Wiki 新闻公告）下次维护 {start}'
    logger.info(f'[维护公告] {reason}')
    return start, reason, True


def query_today_maintain_wiki(server, now=None):
    """从碧蓝航线 Wiki 查今天有没有停服维护（仅国服）。

    仅用于聚合接口返回的公告明显过期（开始时间早于今天）时，替换
    「今天没有维护」的错误判断，让作战委托的「维护当天作战委托」也能
    在公告切换滞后时正常工作。

    Args:
        server (str): 游戏服务器标识，cn / en / jp / tw。
        now (datetime.datetime | None): 当前时间，缺省取 current_time()。

    Returns:
        tuple[datetime.datetime | None, str, bool]:
            (今天的维护开始时间（可能已经开始），原因，有没有成功从 Wiki 查到结果)。
    """
    if server != 'cn':
        return None, 'Wiki 备用公告只覆盖国服', False
    if now is None:
        now = current_time()

    starts, error = _fetch_wiki_maintain_starts()
    if starts is None:
        return None, f'Wiki 备用源查询失败: {error}', False

    today = [start for start in starts if start.date() == now.date()]
    if not today:
        return None, 'Wiki 备用源没有查到今天的维护公告', True

    # 同一天有多期时优先还没开始的那期（与 query_maintain_today 的语义一致）
    future = [start for start in today if start > now]
    start = min(future) if future else min(today)
    reason = f'备用源（Wiki 新闻公告）今天 {start} 停服维护'
    logger.info(f'[维护公告] {reason}')
    return start, reason, True


def query_maintain_payload(server):
    """查询停服维护接口，取出指定游戏服务器的那一份公告。

    接口顶层是国服新闻聚合出来的结果，各服务器自己的公告在 `servers` 里，
    并且带各自的时区。只有拿不到 `servers`（旧版接口）时才退回顶层数据。

    Args:
        server (str): 游戏服务器标识，cn / en / jp / tw。

    Returns:
        tuple[dict | None, datetime.timedelta, str]:
            (维护公告, 公告时间所用的兜底时区, 失败原因)。取不到公告时公告为 None。
    """
    try:
        response = requests.get(MAINTAIN_API, timeout=10).json()
    except Exception as e:
        logger.warning(f'[维护公告] 查询维护时间失败，按不维护处理: {e}')
        return None, timedelta(), '查询维护时间失败'

    data = response.get('data') or {}
    if not data:
        detail = response.get('message') or response.get('status')
        logger.warning(f'[维护公告] 维护接口没有返回数据，按不维护处理: {detail}')
        return None, timedelta(), '维护接口没有返回数据'

    servers = data.get('servers')
    if not isinstance(servers, dict) or not servers:
        # 顶层公告来自国服新闻，退回它时只能按国服时区解释
        logger.warning('[维护公告] 维护接口没有按服务器返回数据，退回顶层公告（国服）')
        return data, SERVER_TO_TIMEZONE['cn'], ''

    payload = servers.get(server)
    if not payload:
        reason = (data.get('server_errors') or {}).get(server) or '接口未返回该服务器'
        logger.warning(f'[维护公告] {server} 的维护公告查询失败，按不维护处理: {reason}')
        return None, timedelta(), f'{server} 维护公告查询失败'

    return payload, SERVER_TO_TIMEZONE.get(server, SERVER_TO_TIMEZONE['cn']), ''


def parse_maintain_timezone(payload, default):
    """解析维护公告所用的服务器时区。

    接口在每条服务器公告里给了 timezone（如 `UTC+8`），以它为准；缺失或者
    格式不认识时用兜底时区。

    Args:
        payload (dict): 一条服务器维护公告。
        default (datetime.timedelta): 兜底时区偏移。

    Returns:
        datetime.timedelta: 相对 UTC 的时区偏移。
    """
    text = str(payload.get('timezone', '')).strip().upper()
    match = MAINTAIN_TIMEZONE.match(text)
    if not match:
        logger.warning(f'[维护公告] 无法识别的服务器时区 {text!r}，按 {default} 处理')
        return default

    offset = timedelta(hours=int(match.group(2)), minutes=int(match.group(3) or 0))
    return offset if match.group(1) == '+' else -offset

def _parse_maintain_start(payload, default, server):
    """把一条维护公告解析成本机时间的维护开始时间。

    Args:
        payload (dict): query_maintain_payload 返回的该服务器公告。
        default (datetime.timedelta): 兜底时区偏移，公告没写时区时用它。
        server (str): 游戏服务器标识，取不到公告名时用作占位。

    Returns:
        tuple[datetime.datetime | None, str, str]:
            (维护开始时间, 公告名, 失败原因)。时间无法识别时开始时间为 None。
    """
    try:
        start = datetime.strptime(
            f"{payload.get('maintenance_date', '')} {payload.get('start_time', '')}",
            '%Y-%m-%d %H:%M')
    except ValueError:
        logger.warning(f'[维护公告] 维护公告时间无法识别，按不维护处理: '
                       f"{payload.get('maintenance_date')} {payload.get('start_time')}")
        return None, '', '维护公告时间无法识别'

    # 服务器本地时间 → 本机时间，后续调度用的都是本机时间
    offset = parse_maintain_timezone(payload, default)
    start = start.replace(tzinfo=timezone(offset)).astimezone().replace(tzinfo=None)
    return start, (payload.get('name') or server), ''


def query_maintain_today(server):
    """今天有没有停服维护，有的话返回维护开始时间（可能已经开始）。

    数据来自 api-blhx-maintain，按指定游戏服务器取对应公告，公告里的服务器
    本地时间先换算成本机时间。不是今天的维护一律返回 None；今天已经开始的
    维护仍然返回时间，好让调用方区分「今天没事了」和「等维护」。

    Args:
        server (str): 游戏服务器标识，cn / en / jp / tw。

    Returns:
        tuple[datetime.datetime | None, str, bool]:
            (今天的维护开始时间, 原因, 这次有没有成功查到公告)。
            没查到公告时第三个值为 False，调用方应过一会儿再查，而不是当成
            「今天没有维护」直接等到明天。
    """
    payload, default, error = query_maintain_payload(server)
    if payload is None:
        return None, error, False

    start, name, error = _parse_maintain_start(payload, default, server)
    if start is None:
        return None, error, False

    now = current_time()
    if start.date() != now.date():
        if start < now:
            # 聚合接口在公告切换期会返回已结束的上一期。这里只查今天有没有
            # 维护，公告不是今天的就说明接口数据过期：国服从 Wiki 新闻公告
            # 页补查今天有没有维护，补不到按查询失败让调用方稍后重试。
            fallback, fallback_reason, fallback_queried = query_today_maintain_wiki(server, now)
            if fallback is not None:
                return fallback, fallback_reason, True
            if fallback_queried:
                return None, f'{start} 已经过去（备用源也没有今天的维护）', True
            return None, f'{start} 已经过去，备用源查询失败：{fallback_reason}', False
        return None, f'下次维护 {start}，不是今天', True
    if start <= now:
        return start, f'今天 {start} 的维护已经过去', True

    return start, f'今天 {start} 停服维护（{name}）', True


def query_next_maintain(server):
    """下一次停服维护的开始时间，不限「今天」。

    批量科研一次排程就跨 12~16 小时，经常跨过第二天的维护开始点。只认「今天」
    的查询在跨夜时查不到，排程会直接落到维护开始之后，维护前 1 小时的强制运行
    点永远醒不来（2026-11-05 实测：21:10 排到次日 10:08，9:00 一次没醒）。
    这里返回还没开始的下一次维护，让排程能提前钳到强制点。

    Args:
        server (str): 游戏服务器标识，cn / en / jp / tw。

    Returns:
        tuple[datetime.datetime | None, str, bool]:
            (下次维护开始时间, 原因, 这次有没有成功查到公告)。
            已经开始的维护不返回，调用方按「不在维护模式」处理。
    """
    payload, default, error = query_maintain_payload(server)
    if payload is None:
        return None, error, False

    start, name, error = _parse_maintain_start(payload, default, server)
    if start is None:
        return None, error, False

    now = current_time()
    if start <= now:
        if start.date() >= now.date():
            # 今天的维护已经开始：按原有语义「已经开始」，不必再找下一期
            return None, f'{start} 的维护已经开始', True
        # 聚合接口在公告切换期会返回已结束的上一期（2026-12-16 实测：当天
        # 02:30 还报 12-10 10:00 的维护已经开始）。这不能当成「确实没有
        # 下一次维护」：国服从 Wiki 新闻公告页补查未来最近的一期；补不到就
        # 按查询失败处理，让检查点内继续重试，而不是直接睡过真正的维护。
        fallback, fallback_reason, fallback_queried = query_next_maintain_wiki(server, now)
        if fallback is not None:
            return fallback, fallback_reason, True
        if fallback_queried:
            # Wiki 也查过且确实没有未来公告，才认定没有下一次维护
            return None, f'{start} 的维护已经开始（备用源也没有未来公告）', True
        return None, f'{start} 的维护已经开始，备用源查询失败：{fallback_reason}', False

    return start, f'下次维护 {start} 停服（{name}）', True


def _check_slot(now):
    """当前所处的公告检查点：不晚于 now 的最近一个检查点。

    检查点是 00:05 / 06:00 / 18:00，凌晨 00:05 之前算作前一天的 18:00，
    这样一个检查点窗口内只查一次公告。

    Args:
        now (datetime.datetime): 当前时间。

    Returns:
        datetime.datetime: 检查点时间。
    """
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    points = []
    for days in (0, 1):
        base = today - timedelta(days=days)
        for text in MAINTAIN_CHECK_POINTS:
            hour, minute = (int(x) for x in text.split(':'))
            point = base.replace(hour=hour, minute=minute)
            if point <= now:
                points.append(point)
    return max(points)


def next_maintain_check_point(now):
    """严格晚于 now 的下一个公告检查点。

    调度器在 wait_until 长等待里不轮询任务；如果不提前在检查点醒来，公告
    更新了也不会被发现（2026-12-16 实测：Research 02:30 被排到 15:29，
    06:00 检查点没人查，Wiki 已发的 16 日公告一直没读到）。

    Args:
        now (datetime.datetime): 当前时间。

    Returns:
        datetime.datetime: 下一个检查点时间（00:05 / 06:00 / 18:00）。
    """
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    points = []
    for days in (0, 1):
        base = today + timedelta(days=days)
        for text in MAINTAIN_CHECK_POINTS:
            hour, minute = (int(x) for x in text.split(':'))
            point = base.replace(hour=hour, minute=minute)
            if point > now:
                points.append(point)
    return min(points)


def query_next_maintain_cached(server):
    """按固定检查点查询下一次维护，同一检查点内只请求一次接口。

    调度器每次挑任务都会调用本函数，所以命中缓存时必须是纯内存操作。
    查询失败时允许在同一检查点内每 MAINTAIN_FAILED_RETRY_MINUTES 分钟重试，
    至多累计 MAINTAIN_FAILED_RETRY_LIMIT 次，避免接口抖动让整段窗口失去公告，
    又不会把固定检查变成轮询。

    Args:
        server (str): 游戏服务器标识，cn / en / jp / tw。

    Returns:
        tuple[datetime.datetime | None, str, bool]:
            (下次维护开始时间, 原因, 这次有没有成功查到公告)。
    """
    now = current_time()
    slot = _check_slot(now)
    entry = _check_cache.get(server)

    attempts = 1
    if entry is not None and entry['slot'] == slot:
        retry = (
            not entry['queried']
            and entry['attempts'] < MAINTAIN_FAILED_RETRY_LIMIT
            and now - entry['last_attempt'] >= timedelta(minutes=MAINTAIN_FAILED_RETRY_MINUTES)
        )
        if not retry:
            return entry['maintain'], entry['reason'], entry['queried']
        attempts = entry['attempts'] + 1

    maintain, reason, queried = query_next_maintain(server)
    _check_cache[server] = {
        'slot': slot,
        'maintain': maintain,
        'reason': reason,
        'queried': queried,
        'attempts': attempts,
        'last_attempt': now,
    }
    logger.info(f'[维护公告] 检查点 {slot:%m-%d %H:%M} 查询：{reason}'
                + ('' if queried else '（查询失败，暂按无维护处理）'))
    return maintain, reason, queried
