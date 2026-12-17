"""WebUI 活动计算器，从碧蓝航线 Wiki 同步活动数据并在本地渲染计算器。
支持活动商店物品的价格解析、资源需求计算，
以及计算结果的 HTML 界面展示。"""

# 从碧蓝航线 Wiki 活动计算器同步数据，并在 WebUI 中渲染本地计算器。
import json
import os
import re
import time
from datetime import datetime
from html import escape
from typing import Any, Dict, List, Tuple

import requests

from module.logger import logger


WIKI_RAW_URL = (
    "https://wiki.biligame.com/blhx/"
    "%E6%B4%BB%E5%8A%A8%E8%AE%A1%E7%AE%97%E5%99%A8?action=raw"
)
# 备用源：MediaWiki 标准 API。`action=raw` 走 CDN 裸取原文，偶发被站点风控拦成
# 非标准状态码（实测见过 567 Server Error），api.php 通常不在拦截名单里。
# 2026-09-18 实测两个源返回的 wikitext 解析结果逐字段一致（商品 29 / 总价 199575 / 关卡 12）。
WIKI_API_URL = (
    "https://wiki.biligame.com/blhx/api.php"
    "?action=parse&page=%E6%B4%BB%E5%8A%A8%E8%AE%A1%E7%AE%97%E5%99%A8"
    "&prop=wikitext&format=json&formatversion=2"
)
# 站点 CDN 会对脚本型 UA 更严格，统一带常规浏览器 UA
WIKI_REQUEST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9",
}
CACHE_FILE = "./cache/wiki_event_calculator.json"
CACHE_VERSION = 2

# 站点风控是按来源 IP 记的：连续点「重新拉取」会把 IP 拉进黑名单（两个源一起返回
# 非标准错误码）。失败后进入冷却期，期间不再打网络，直接复用缓存或提示稍后再试。
FETCH_FAILURE_COOLDOWN_SECONDS = 60
_failure_state: Dict[str, Any] = {"at": 0.0, "message": ""}


def _record_fetch_failure(message: str) -> None:
    _failure_state["at"] = time.time()
    _failure_state["message"] = message


def _fetch_cooldown_remaining() -> int:
    elapsed = time.time() - float(_failure_state.get("at") or 0.0)
    remain = FETCH_FAILURE_COOLDOWN_SECONDS - elapsed
    return int(remain) if remain > 0 else 0

EVENT_SHOP_FILTER_MAP = [
    ("深潜许可", "URpt"),
    ("建造券", "GachaTicket"),
    ("魔方", "Cube"),
    ("心智单元II", "Chip"),
    ("心智单元", "Array"),
    ("外观装备箱", "SkinBox"),
    ("META", "Meta"),
    ("定向蓝图·八期", "PRS8"),
    ("高级定向蓝图·八期", "DRS8"),
    ("定向蓝图", "PR"),
    ("高级定向蓝图", "DR"),
    ("特殊兵装核心", "AugmentCoreT3"),
    ("兵装强化石T2", "AugmentEnhanceT2"),
    ("兵装重构核心T2", "AugmentChangeT2"),
    ("兵装重构核心T1", "AugmentChangeT1"),
    ("喵箱SSR", "CatT3"),
    ("喵箱SR", "CatT2"),
    ("喵箱R", "CatT1"),
    ("科技箱T4", "BoxT4"),
    ("通用部件T3", "PlateGeneralT3"),
    ("主炮部件T3", "PlateGunT3"),
    ("鱼雷部件T3", "PlateTorpedoT3"),
    ("防空炮部件T3", "PlateAntiairT3"),
    ("舰载机部件T3", "PlatePlaneT3"),
    ("物资", "Coin"),
    ("石油", "Oil"),
    ("酸素可乐", "FoodT1"),
]


def _clean_wikitext(raw: str) -> str:
    return re.sub(r"<!--.*?-->", "", raw, flags=re.S)


def _extract_table(raw: str, table_id: str) -> str:
    match = re.search(rf'\{{\|[^\n]*id="{re.escape(table_id)}"[^\n]*\n', raw)
    if match is None:
        return ""
    start = match.end()
    end_candidates = []
    for marker in ("\n{|", "\n|}", "\n=="):
        pos = raw.find(marker, start)
        if pos >= 0:
            end_candidates.append(pos)
    end = min(end_candidates) if end_candidates else len(raw)
    return raw[start:end]


def _strip_cell_attr(cell: str) -> str:
    if re.match(r'^[A-Za-z0-9_:-]+="[^"]*"\|', cell):
        return cell.split("|", 1)[1]
    return cell


def _parse_table_rows(table: str) -> List[List[str]]:
    rows: List[List[str]] = []
    for block in re.split(r"\n\|-\s*\n", table):
        cells: List[str] = []
        for raw_line in block.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("!") or line.startswith("|}"):
                continue
            if line.startswith("|-"):
                continue
            if line.startswith("||"):
                cell_line = line[2:]
            elif line.startswith("|"):
                cell_line = line[1:]
            else:
                continue
            cell_line = _strip_cell_attr(cell_line.strip())
            cells.extend(part.strip() for part in cell_line.split("||"))
        if cells:
            rows.append(cells)
    return rows


def _clean_name(text: str) -> str:
    text = re.sub(r"\[\[文件:[^\]]+\]\]", "", text)
    text = re.sub(r"\[\[[^\]|]+\|([^\]]+)\]\]", r"\1", text)
    text = re.sub(r"\[\[([^\]]+)\]\]", r"\1", text)
    # 只取模板的第一个参数：`{{道具2|结晶：胜利·META|ext=png}}` -> `结晶：胜利·META`。
    # 旧写法 `([^{}]+?)` 会把后续参数一并吞进名称里（页面显示成「结晶：胜利·META|ext=png」）。
    text = re.sub(r"\{\{[^{}|]+\|([^|{}]+)(?:\|[^{}]*)?\}\}", r"\1", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = text.replace("'''", "").replace("''", "")
    return text.strip()


def _to_int(value: str, default: int = 0) -> int:
    match = re.search(r"-?\d+", str(value).replace(",", ""))
    if match is None:
        return default
    return int(match.group(0))


def match_event_shop_filter(name: str, price: int, quantity: int) -> str:
    for pattern, filter_name in EVENT_SHOP_FILTER_MAP:
        if pattern in name:
            return filter_name
    if price == 8000 and quantity <= 2:
        return "ShipSSR"
    if price == 2000 and quantity == 1:
        return "EquipSSR"
    if price == 10000:
        return "EquipUR"
    return ""


def _parse_shop(rows: List[List[str]]) -> List[Dict[str, Any]]:
    out = []
    for row in rows:
        if len(row) < 3:
            continue
        price = _to_int(row[1])
        quantity = _to_int(row[2])
        if price <= 0 or quantity < 0:
            continue
        out.append(
            {
                "name": _clean_name(row[0]) or "未命名项目",
                "price": price,
                "quantity": quantity,
                "filter": match_event_shop_filter(_clean_name(row[0]), price, quantity),
            }
        )
    return out


def _parse_shop_vardefine(raw: str) -> List[Dict[str, Any]]:
    """解析新版 Wiki 的商品清单（`{{#vardefine:_shop_items|...}}`）。

    2026-09-18 起 Wiki 把商品数据从 `ECALCPt` 表格挪进 `#vardefine` 变量：
    表格只剩模板循环（`{{#arraymap:{{#var:_shop_items}}...}}`），按表格解析会得到
    0 项，于是 `load_event_calculator` 判定「table is incomplete」直接失败。
    变量块里每行是 `项目,单价,个数`，项目本身是完整 wikitext、可能自带逗号
    （如 `{{道具2|外观装备箱（幽影奇谈）|ext=png}}`），因此从右侧拆两段。

    Returns:
        list[dict]: 与 `_parse_shop` 同构的商品列表；旧版页面返回空列表。
    """
    match = re.search(r"\{\{#vardefine:_shop_items\|(.*?)\n\}\}", raw, flags=re.S)
    if match is None:
        return []

    rows = []
    for line in match.group(1).splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.rsplit(",", 2)
        if len(parts) != 3:
            continue
        rows.append([parts[0], parts[1], parts[2]])
    return _parse_shop(rows)


def _parse_points(rows: List[List[str]], key_name: str) -> List[Dict[str, Any]]:
    out = []
    for row in rows:
        if len(row) < 2:
            continue
        points = _to_int(row[1])
        if points <= 0:
            continue
        out.append({"name": _clean_name(row[0]), key_name: points})
    return out


def _parse_event_name(raw: str) -> str:
    match = re.search(r"当前活动：\[\[[^\]|]+(?:\|([^\]]+))?\]\]", raw)
    if match is None:
        return ""
    return _clean_name(match.group(1) or match.group(0))


def parse_event_calculator(raw: str) -> Dict[str, Any]:
    """解析 Wiki 活动计算器页面原文。"""
    cleaned = _clean_wikitext(raw)
    time_rows = _parse_table_rows(_extract_table(cleaned, "ECALCTime"))
    end_date = time_rows[0][0] if time_rows and time_rows[0] else ""

    # 商品清单优先读 `#vardefine:_shop_items`（新版 Wiki），读不到再按旧版的
    # `ECALCPt` 表格解析 —— 两种版式都要能跑，Wiki 改版不应让功能整体失效。
    shop_items = _parse_shop_vardefine(cleaned)
    if not shop_items:
        shop_items = _parse_shop(_parse_table_rows(_extract_table(cleaned, "ECALCPt")))

    data = {
        "event_name": _parse_event_name(cleaned),
        "end_date": end_date.replace("/", "-"),
        "shop_items": shop_items,
        "daily": _parse_points(
            _parse_table_rows(_extract_table(cleaned, "ECALCDaily")), "points"
        ),
        "extra": _parse_points(
            _parse_table_rows(_extract_table(cleaned, "ECALCExtra")), "points"
        ),
        "stages": _parse_points(
            _parse_table_rows(_extract_table(cleaned, "ECALC")), "points"
        ),
        "source_url": WIKI_RAW_URL,
        "updated_at": datetime.now().replace(microsecond=0).isoformat(sep=" "),
    }
    data["shop_total"] = sum(
        item["price"] * item["quantity"] for item in data["shop_items"]
    )
    return data


def _read_cache() -> Dict[str, Any]:
    try:
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except Exception as e:
        logger.warning(f"[WebUI-计算器] 读取Wiki活动计算器缓存失败: {e}")
        return {}


def _write_cache(data: Dict[str, Any]) -> None:
    try:
        os.makedirs(os.path.dirname(CACHE_FILE), exist_ok=True)
        data["cache_version"] = CACHE_VERSION
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.warning(f"[WebUI-计算器] 写入Wiki活动计算器缓存失败: {e}")


def _fetch_wiki_text() -> Tuple[str, str]:
    """拉取活动计算器页面原文，返回 (wikitext, 实际生效的地址)。

    依次尝试 `action=raw` 与 `api.php`：前者走 CDN 裸取、偶发被风控拦成非标准状态码
    （实测 567），后者是标准 API，通常可用。两个源都失败才抛错。

    使用独立 Session 且 `trust_env=False`：系统代理（Steam++/SteamTools 等）会
    用自签证书解密 HTTPS，requests 校验证书失败 → 永远拉不到 Wiki 新数据、只剩旧缓存。
    Wiki 是公开只读页面，直连即可。

    Raises:
        RuntimeError: 附上每个源的失败原因，便于用户判断是网络还是站点风控。
    """
    errors = []
    session = requests.Session()
    session.trust_env = False
    try:
        for url, from_api in ((WIKI_RAW_URL, False), (WIKI_API_URL, True)):
            try:
                response = session.get(url, timeout=10, headers=WIKI_REQUEST_HEADERS)
                response.raise_for_status()
                if from_api:
                    payload = response.json()
                    text = (payload.get("parse") or {}).get("wikitext") or ""
                else:
                    text = response.text
                if text.strip():
                    return text, url
                errors.append(f"{'api.php' if from_api else 'action=raw'} 返回内容为空")
            except requests.HTTPError as e:
                code = e.response.status_code if e.response is not None else "?"
                errors.append(f"{'api.php' if from_api else 'action=raw'} 返回 HTTP {code}")
            except Exception as e:
                errors.append(f"{'api.php' if from_api else 'action=raw'} {type(e).__name__}")
    finally:
        session.close()

    raise RuntimeError("Wiki 请求失败（" + "；".join(errors) + "），稍后重试即可")


def _cache_expired(cache: Dict[str, Any]) -> bool:
    """缓存里的活动是否已经结束（按 end_date 判断）。

    活动结束后 Wiki 页面会被换成新一期；旧缓存就不该再当当前活动展示。
    没有 end_date 或格式不认识时按未过期处理，保持原有行为。
    """
    raw = str(cache.get("end_date") or "").strip().replace("/", "-")
    if not raw:
        return False
    try:
        end = datetime.strptime(raw[:10], "%Y-%m-%d").date()
    except ValueError:
        return False
    return end < datetime.now().date()


def load_event_calculator(force_refresh: bool = False) -> Dict[str, Any]:
    """读取 Wiki 活动计算器数据，失败时回退到缓存。"""
    cache = _read_cache()
    cache_valid = cache.get("cache_version") == CACHE_VERSION
    if cache and cache_valid and not force_refresh and not _cache_expired(cache):
        return {**cache, "from_cache": True}

    # 冷却期内不再打网络：连点「重新拉取」只会让风控把 IP 关得更久
    cooldown = _fetch_cooldown_remaining()
    if cooldown:
        message = _failure_state.get("message") or "Wiki 请求失败"
        if cache:
            return {**cache, "from_cache": True, "error": message}
        return {
            "error": f"{message}；请 {cooldown} 秒后再试（短时间内重复请求会被站点风控）",
            "from_cache": False,
        }

    try:
        wikitext, source_url = _fetch_wiki_text()
        data = parse_event_calculator(wikitext)
        if not data["shop_items"] or not data["stages"]:
            # 两种版式都解析不出来，基本是 Wiki 又改版了 —— 提示直接说明原因，
            # 免得用户以为是自己网络或配置的问题
            raise ValueError("Wiki 页面未解析出商品/关卡数据，页面版式可能已更新")
        data["source_url"] = source_url
        _write_cache(data)
        _failure_state["at"] = 0.0
        return {**data, "from_cache": False}
    except Exception as e:
        logger.warning(f"[WebUI-计算器] 获取Wiki活动计算器失败: {e}")
        _record_fetch_failure(str(e))
        if cache:
            return {**cache, "from_cache": True, "error": str(e)}
        return {"error": str(e), "from_cache": False}


def build_event_calculator_html(scope_id: str) -> str:
    return f"""
<style>
#{scope_id}.event-calculator {{
  margin-top: 18px;
  padding-bottom: 8px;
  color: inherit;
}}
#{scope_id} .event-calc-toolbar {{
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  margin-bottom: 10px;
}}
#{scope_id} .event-calc-write-actions {{
  display: inline-flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
}}
#{scope_id} .event-calc-write-actions > div {{
  display: inline-flex;
  gap: 8px;
  align-items: center;
}}
#{scope_id} .event-calc-badge {{
  display: inline-flex;
  align-items: center;
  min-height: 26px;
  padding: 3px 8px;
  border: 1px solid rgba(128, 128, 128, .28);
  border-radius: 4px;
  font-size: 12px;
  opacity: .82;
}}
#{scope_id} .event-calc-grid {{
  display: grid;
  grid-template-columns: minmax(260px, 380px) minmax(360px, 1fr);
  gap: 14px;
}}
#{scope_id} .event-calc-panel {{
  border: 1px solid rgba(128, 128, 128, .24);
  border-radius: 6px;
  padding: 10px;
  overflow: auto;
  background: rgba(128, 128, 128, .03);
}}
#{scope_id} .event-calc-title {{
  font-weight: 600;
  margin-bottom: 8px;
}}
#{scope_id} .event-calc-fields {{
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 8px;
  margin-bottom: 10px;
}}
#{scope_id} label {{
  display: grid;
  gap: 3px;
  margin: 0;
  font-size: 12px;
}}
#{scope_id} input[type="number"],
#{scope_id} input[type="date"] {{
  min-width: 0;
  height: 30px;
  padding: 3px 6px;
  border: 1px solid rgba(128, 128, 128, .45);
  border-radius: 4px;
  color: inherit;
  background: rgba(128, 128, 128, .16);
}}
#{scope_id} button {{
  min-height: 28px;
  border: 1px solid rgba(128, 128, 128, .38);
  border-radius: 4px;
  color: inherit !important;
  background: rgba(128, 128, 128, .14) !important;
  box-shadow: none !important;
  cursor: pointer;
}}
#{scope_id} button:hover {{
  background: rgba(128, 128, 128, .22) !important;
}}
/* 表格骨架：display 必须显式写回 table。计算器挂在 #markdown-body 下面，
   PyWebIO 自带的 markdown.min.css（GitHub 风格）会命中这几张表：
   .markdown-body table {{ display: block; width: 100%; overflow: auto }}，
   表格变成块级滚动容器后，表头与表体各自独立排版 —— 浏览器不再按
   列宽对齐，宽列（滑杆）被挤扁、窄列被撑开，暗色下更明显。 */
#{scope_id} table {{
  display: table;
  width: 100%;
  border-collapse: collapse;
  font-size: 12px;
}}
/* 同一份 markdown.min.css 还给 tr / td / th 定了浅色底和 1px 浅灰线：
   tr 是 #fff 底、偶数行是 #f6f8fa 斑马纹、格子线是 #dfe2e5。
   深色面板里整张表就是一块白底 + 浅灰斑马，白字压白底几乎看不见。
   这里把行底色清成透明，让面板/主题底色透上来，并清掉斑马纹与那条
   浅色分隔线；格子线沿用下面 td/th 的半透明灰，四套主题都适用。 */
#{scope_id} tr {{
  background-color: transparent;
  border-top: 0;
}}
#{scope_id} tr:nth-child(2n) {{
  background-color: transparent;
}}
#{scope_id} th,
#{scope_id} td {{
  border: 1px solid rgba(128, 128, 128, .25);
  padding: 4px 6px;
  vertical-align: middle;
}}
#{scope_id} th {{
  font-weight: 600;
  background: rgba(128, 128, 128, .12);
}}
#{scope_id} .event-calc-number {{
  width: 70px;
}}
#{scope_id} .event-calc-range {{
  width: 100%;
}}
#{scope_id} .event-calc-total {{
  font-weight: 700;
  color: #e53935;
}}
#{scope_id} input[type="range"] {{
  accent-color: #3b82f6;
}}
#{scope_id} input[type="checkbox"] {{
  accent-color: #6f5bb8;
}}
#{scope_id} .event-calc-muted {{
  opacity: .68;
}}
@media (max-width: 860px) {{
  #{scope_id} .event-calc-grid {{
    grid-template-columns: 1fr;
  }}
}}
</style>
<div id="{scope_id}" class="event-calculator">
  <div class="event-calc-toolbar">
    <span class="event-calc-badge" data-role="event-name"></span>
    <span class="event-calc-badge" data-role="source"></span>
    <span class="event-calc-badge">总价 <span class="event-calc-total" data-role="shop-total" style="margin-left:4px;"></span></span>
    <label class="event-calc-badge" style="gap:6px;">
      <input data-field="auto-target" type="checkbox" checked>
      商店变动同步目标
    </label>
    <button type="button" data-action="import-shop">导入商店总价</button>
    <button type="button" data-action="clear-shop">清空兑换</button>
    <button type="button" data-action="fill-shop">重置兑换</button>
    <span id="pywebio-scope-{scope_id}_write_actions" class="event-calc-write-actions"></span>
  </div>
  <div class="event-calc-grid">
    <div class="event-calc-panel">
      <div class="event-calc-title">目标与每日收益</div>
      <div class="event-calc-fields">
        <label>目标点数<input data-field="target" type="number" min="0" step="1"></label>
        <label>已有点数<input data-field="owned" type="number" min="0" step="1"></label>
        <label>结束日期<input data-field="end-date" type="date"></label>
        <label>剩余天数<input data-field="remaining-days" type="number" readonly></label>
      </div>
      <div class="event-calc-title">日常任务</div>
      <table data-role="daily"></table>
      <div class="event-calc-title" style="margin-top:10px;">每日额外</div>
      <table data-role="extra"></table>
    </div>
    <div class="event-calc-panel">
      <div class="event-calc-title">兑换商店</div>
      <table data-role="shop"></table>
    </div>
    <div class="event-calc-panel">
      <div class="event-calc-title">出击数计算</div>
      <table data-role="stages"></table>
    </div>
  </div>
</div>
"""


def build_event_calculator_js(scope_id: str, data: Dict[str, Any], initial: Dict[str, Any]) -> str:
    payload = json.dumps(data, ensure_ascii=False)
    initial_payload = json.dumps(initial, ensure_ascii=False, default=str)
    escaped_scope = json.dumps(scope_id)
    return f"""
(function() {{
  const scopeId = {escaped_scope};
  const data = {payload};
  const initial = {initial_payload};
  const root = document.getElementById(scopeId);
  if (!root) return;
  window.alasEventCalculator = window.alasEventCalculator || {{}};

  const dailyDefaults = initial.daily || {{}};
  const extraDefaults = initial.extra || {{}};
  const state = {{
    shop: (data.shop_items || []).map(item => Object.assign({{}}, item, {{ value: item.quantity || 0 }})),
    daily: (data.daily || []).map(item => {{
      const defaults = dailyDefaults[item.name] || {{}};
      return Object.assign({{}}, item, {{
        never: Boolean(defaults.never),
        already: Boolean(defaults.already)
      }});
    }}),
    extra: (data.extra || []).map(item => {{
      const defaults = extraDefaults[item.name] || {{}};
      return Object.assign({{}}, item, {{
        never: Boolean(defaults.never),
        already: Boolean(defaults.already)
      }});
    }})
  }};

  function intValue(value) {{
    const number = Number.parseInt(value, 10);
    return Number.isFinite(number) ? number : 0;
  }}

  function remainingDays(dateValue) {{
    if (!dateValue) return 0;
    const end = new Date(dateValue + "T00:00:00+08:00");
    const now = new Date();
    const chinaNow = new Date(now.getTime() + (8 + now.getTimezoneOffset() / 60) * 3600000);
    return Math.max(Math.ceil((end - chinaNow) / 86400000) + 1, 0);
  }}

  function shopTotal() {{
    return state.shop.reduce((sum, item) => sum + intValue(item.price) * intValue(item.value), 0);
  }}

  function selectedShopFilter() {{
    const amounts = new Map();
    const order = [];
    const missing = [];
    for (const item of state.shop) {{
      const value = intValue(item.value);
      if (value <= 0) continue;
      if (item.filter && item.filter !== "URpt") {{
        if (!amounts.has(item.filter)) order.push(item.filter);
        amounts.set(item.filter, (amounts.get(item.filter) || 0) + value);
      }} else if (item.filter === "URpt") {{
        missing.push(`${{item.name || "URpt"}}（由UR兑换逻辑单独处理）`);
      }} else {{
        missing.push(item.name || "未命名项目");
      }}
    }}
    return {{
      filters: order.map(name => `${{name}}:${{amounts.get(name)}}`),
      missing
    }};
  }}

  function syncTargetFromShop() {{
    const autoTarget = root.querySelector('[data-field="auto-target"]');
    if (autoTarget && autoTarget.checked) {{
      root.querySelector('[data-field="target"]').value = shopTotal();
    }}
  }}

  function renderDailyTable(role, rows) {{
    const table = root.querySelector(`[data-role="${{role}}"]`);
    table.innerHTML = `<thead><tr><th>项目</th><th>点数</th><th>不做/不打</th><th>今天已做/已打</th></tr></thead><tbody></tbody>`;
    const tbody = table.querySelector("tbody");
    rows.forEach((item, index) => {{
      const tr = document.createElement("tr");
      tr.innerHTML = `
        <td>${{item.name || ""}}</td>
        <td>${{item.points || 0}}</td>
        <td style="text-align:center"><input type="checkbox" data-role="${{role}}" data-index="${{index}}" data-field="never" ${{item.never ? "checked" : ""}}></td>
        <td style="text-align:center"><input type="checkbox" data-role="${{role}}" data-index="${{index}}" data-field="already" ${{item.already ? "checked" : ""}}></td>
      `;
      tbody.appendChild(tr);
    }});
  }}

  function renderShopTable() {{
    const table = root.querySelector('[data-role="shop"]');
    table.innerHTML = `<thead><tr><th>项目</th><th>单价</th><th>个数</th><th></th><th>总价</th></tr></thead><tbody></tbody>`;
    const tbody = table.querySelector("tbody");
    state.shop.forEach((item, index) => {{
      const tr = document.createElement("tr");
      tr.innerHTML = `
        <td>${{item.name || ""}}</td>
        <td>${{item.price || 0}}</td>
        <td><input class="event-calc-number" type="number" min="0" max="${{item.quantity || 0}}" value="${{item.value || 0}}" data-shop-number="${{index}}"></td>
        <td><input class="event-calc-range" type="range" min="0" max="${{item.quantity || 0}}" value="${{item.value || 0}}" data-shop-range="${{index}}"></td>
        <td data-shop-total="${{index}}"></td>
      `;
      tbody.appendChild(tr);
    }});
  }}

  function renderStages() {{
    const table = root.querySelector('[data-role="stages"]');
    table.innerHTML = `<thead><tr><th>如果只打</th><th>每次拿</th><th>还要打</th></tr></thead><tbody></tbody>`;
    const tbody = table.querySelector("tbody");
    (data.stages || []).forEach((item, index) => {{
      const tr = document.createElement("tr");
      tr.innerHTML = `<td>${{item.name || ""}}</td><td>${{item.points || 0}}</td><td data-stage-result="${{index}}"></td>`;
      tbody.appendChild(tr);
    }});
  }}

  function calculate() {{
    const targetEl = root.querySelector('[data-field="target"]');
    const ownedEl = root.querySelector('[data-field="owned"]');
    const endDateEl = root.querySelector('[data-field="end-date"]');
    const remaining = remainingDays(endDateEl.value);
    root.querySelector('[data-field="remaining-days"]').value = remaining;

    let target = intValue(targetEl.value) - intValue(ownedEl.value);
    for (const item of state.daily) {{
      if (!item.never) {{
        target -= remaining * intValue(item.points);
        if (item.already) target += intValue(item.points);
      }}
    }}
    for (const item of state.extra) {{
      if (!item.never) {{
        target -= remaining * intValue(item.points);
        if (item.already) target += intValue(item.points);
      }}
    }}

    root.querySelector('[data-role="shop-total"]').textContent = shopTotal();
    state.shop.forEach((item, index) => {{
      const total = intValue(item.price) * intValue(item.value);
      const totalEl = root.querySelector(`[data-shop-total="${{index}}"]`);
      if (totalEl) totalEl.textContent = total;
    }});
    (data.stages || []).forEach((item, index) => {{
      const resultEl = root.querySelector(`[data-stage-result="${{index}}"]`);
      if (resultEl) resultEl.textContent = Math.max(Math.ceil(target / intValue(item.points)), 0);
    }});
  }}

  function setShopValue(index, value) {{
    const item = state.shop[index];
    if (!item) return;
    const max = intValue(item.quantity);
    item.value = Math.min(Math.max(intValue(value), 0), max);
    const number = root.querySelector(`[data-shop-number="${{index}}"]`);
    const range = root.querySelector(`[data-shop-range="${{index}}"]`);
    if (number) number.value = item.value;
    if (range) range.value = item.value;
    syncTargetFromShop();
    calculate();
  }}

  root.querySelector('[data-role="event-name"]').textContent = data.event_name ? `当前活动：${{data.event_name}}` : "当前活动：未知";
  root.querySelector('[data-role="source"]').textContent = data.from_cache ? "来源：缓存" : "来源：Wiki";
  root.querySelector('[data-field="target"]').value = intValue(initial.target) || intValue(data.shop_total);
  root.querySelector('[data-field="owned"]').value = intValue(initial.owned);
  root.querySelector('[data-field="end-date"]').value = (initial.end_date || data.end_date || "").replaceAll("/", "-").slice(0, 10);

  renderDailyTable("daily", state.daily);
  renderDailyTable("extra", state.extra);
  renderShopTable();
  renderStages();

  root.addEventListener("input", function(event) {{
    const target = event.target;
    if (target.matches("[data-shop-number]")) setShopValue(Number(target.dataset.shopNumber), target.value);
    else if (target.matches("[data-shop-range]")) setShopValue(Number(target.dataset.shopRange), target.value);
    else calculate();
  }});
  root.addEventListener("change", function(event) {{
    const target = event.target;
    const role = target.dataset.role;
    if ((role === "daily" || role === "extra") && target.dataset.field) {{
      state[role][Number(target.dataset.index)][target.dataset.field] = target.checked;
    }}
    calculate();
  }});
  root.querySelector('[data-action="import-shop"]').addEventListener("click", function() {{
    root.querySelector('[data-field="target"]').value = shopTotal();
    calculate();
  }});
  root.querySelector('[data-action="clear-shop"]').addEventListener("click", function() {{
    state.shop.forEach((_, index) => setShopValue(index, 0));
  }});
  root.querySelector('[data-action="fill-shop"]').addEventListener("click", function() {{
    state.shop.forEach((item, index) => setShopValue(index, item.quantity || 0));
  }});

  window.alasEventCalculator[scopeId] = {{
    getState: function() {{
      const shopFilter = selectedShopFilter();
      return {{
        target: intValue(root.querySelector('[data-field="target"]').value),
        owned: intValue(root.querySelector('[data-field="owned"]').value),
        endDate: root.querySelector('[data-field="end-date"]').value,
        shopTotal: shopTotal(),
        shopFilter: shopFilter.filters,
        shopFilterMissing: shopFilter.missing
      }};
    }}
  }};
  calculate();
}})();
"""


def build_error_html(message: str) -> str:
    return (
        '<div style="border:1px solid rgba(200,80,80,.35);border-radius:6px;'
        'padding:10px;margin-top:10px;">'
        f"活动计算器数据加载失败：{escape(message)}"
        "</div>"
    )
