#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""云端每日 GMV Max 导出（GitHub Actions 运行版，自包含）。

每天北京时间 16:01 由 GitHub Actions 触发：
  1. 拉取美区/墨区/巴西三个 TikTok 账户「昨天」的 GMV Max campaign 维度数据
     （有消耗的链接；巴西账户首列店铺标记为 BR）
  2. 写入飞书表格「GMVMAX后台数据」顶部（插入 N 行）
  3. 成功/失败均通过飞书自定义机器人 webhook 通知

环境变量（GitHub Secrets 注入）：
  TIKTOK_ACCESS_TOKEN  TikTok Marketing API access token（兜底）
  TT_TOKEN_URL / TT_TOKEN_KEY   Cloudflare Worker 托管 token（优先）
  FEISHU_APP_ID              飞书自建应用 App ID（应用身份写表格用）
  FEISHU_APP_SECRET          飞书自建应用 App Secret（应用身份写表格用）
  FEISHU_WEBHOOK       飞书自定义机器人 webhook（通知用，可选）
  EXPORT_DATE          覆盖目标日期 YYYY-MM-DD（默认=北京时间昨天）
  DRY_RUN              =1 时只拉取打印，不写表格

飞书侧改造说明：已从个人 user token 改为应用身份 tenant_access_token，
脚本不再依赖任何个人的飞书登录态。需在飞书开放平台把该自建应用加为
目标表格所在知识库的协作者，并开通 sheets / wiki 相关权限。
"""
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

from tiktok_token import resolve_tiktok_access_token

# ────────────────────────── 固定业务配置 ──────────────────────────
TIKTOK_ACCOUNTS = [
    {"advertiser_id": "7493492086189113361", "store_id": "7495352939804002843",
     "region": "US", "shop_label": "1店", "account_name": ""},
    {"advertiser_id": "7650062062028439570", "store_id": "7494687738309805944",
     "region": "MX", "shop_label": "MX", "account_name": ""},
    # 巴西（2026-12-01 新增）：只给广告账户 ID，store_id 留空由 /gmv_max/store/list/ 自动解析；
    # 拉取异常只告警、不阻断美区/墨区导出。
    {"advertiser_id": "7711324699114192914", "store_id": "",
     "region": "BR", "shop_label": "BR",
     "account_name": "个护-064563-METOO-045864-BX-BJSL-01-SINO-TT-SINO-TT"},
]
FEISHU_WIKI_TOKEN = "BWDPwP8gvirqj8kIHzUcTaZ5nNf"   # wiki 节点 token（URL 里那串）
FEISHU_SHEET_ID = "WBx2Yz"                            # GMVMAX后台数据 sheet id
FEISHU_SHEET_TITLE = "GMVMAX后台数据"

TIKTOK_BASE = "https://business-api.tiktok.com/open_api/v1.3"
FEISHU_BASE = "https://open.feishu.cn"

RETRY_ATTEMPTS = 3        # 数据未就绪时的总尝试次数
RETRY_INTERVAL_S = 300    # 每次重试间隔（5 分钟）


def log(msg):
    print(msg, flush=True)


def app_id_check(v):
    return bool(v and v.strip())


def notify(webhook, text):
    """统一飞书通知：应用机器人 → 群B（oc_4267...），失败回退 webhook。

    保证 02 的 GMV/VSA/创意导出通知与其它脚本一样，统一由日报云端智能体
    机器人发出，不依赖自定义 webhook。webhook 参数保留仅为兜底兼容。
    """
    from feishu_notify import notify as _notify
    _notify(text, webhook=webhook, log=log)


# ────────────────────────── TikTok API ──────────────────────────
def tiktok_get(url, params, access_token):
    """GET 请求（带一次重试）。返回 data 部分。code!=0 抛异常。"""
    last_err = None
    for attempt in range(3):
        try:
            r = requests.get(url, params=params,
                             headers={"Access-Token": access_token}, timeout=60)
            r.raise_for_status()
            body = r.json()
            if body.get("code") != 0:
                raise RuntimeError(
                    f"TikTok API 错误 [{body.get('code')}] {body.get('message')} "
                    f"(request_id={body.get('request_id')})")
            return body.get("data") or {}
        except (requests.RequestException, RuntimeError) as e:
            last_err = e
            time.sleep(3 * (attempt + 1))
    raise last_err


def tiktok_get_all(url, params, access_token):
    """分页拉全。"""
    rows, page = [], 1
    while True:
        params["page"] = page
        data = tiktok_get(url, params, access_token)
        batch = data.get("list", [])
        rows.extend(batch)
        total_page = (data.get("page_info") or {}).get("total_page") or 1
        if page >= total_page or not batch:
            return rows
        page += 1


def fetch_campaigns(access_token, advertiser_id):
    params = {
        "advertiser_id": advertiser_id,
        "filtering": json.dumps({"gmv_max_promotion_types": ["PRODUCT_GMV_MAX"]}),
    }
    return tiktok_get_all(f"{TIKTOK_BASE}/gmv_max/campaign/get/", params,
                          access_token)


def fetch_report(access_token, advertiser_id, store_id, target_date):
    params = {
        "advertiser_id": advertiser_id,
        "start_date": target_date,
        "end_date": target_date,
        "metrics": json.dumps(["cost", "net_cost", "orders", "cost_per_order",
                               "gross_revenue", "roi"]),
        "dimensions": json.dumps(["campaign_id", "stat_time_day"]),
        "page_size": 1000,
    }
    # store_id 为空时不传该筛选项（返回该广告账户下全部可用店铺数据）
    if store_id:
        params["store_ids"] = json.dumps([str(store_id)])
    return tiktok_get_all(f"{TIKTOK_BASE}/gmv_max/report/get/", params,
                          access_token)


def resolve_store_id(access_token, advertiser_id, region=""):
    """通过官方 /gmv_max/store/list/ 解析广告账户可用的 TikTok Shop ID。

    巴西账户只提供了 advertiser_id，没有 store_id；这里按
    is_gmv_max_available=true + 目标地区码优先选取，避免误用其它店铺。
    """
    data = tiktok_get(f"{TIKTOK_BASE}/gmv_max/store/list/",
                      {"advertiser_id": advertiser_id}, access_token)
    stores = data.get("store_list") or []
    candidates = [s for s in stores if s.get("is_gmv_max_available")]
    if not candidates:
        candidates = stores
    if region:
        regional = [s for s in candidates
                    if region in (s.get("targeting_region_codes") or [])]
        if regional:
            candidates = regional
    if not candidates:
        return "", ""
    chosen = candidates[0]
    if len(candidates) > 1:
        log(f"  ⚠️ 账户 {advertiser_id} 有 {len(candidates)} 个可用店铺，"
            f"取第一个: store_id={chosen.get('store_id')} "
            f"name={chosen.get('store_name')}")
    return str(chosen.get("store_id") or ""), str(chosen.get("store_name") or "")


def fetch_data(access_token, target_date, warnings=None):
    """拉三个账户指定日期数据，返回整理后的行列表。

    warnings: 可选列表，收集非致命异常（目前仅巴西账户）。美区/墨区任何异常仍直接抛出。
    """
    results = []
    for acc in TIKTOK_ACCOUNTS:
        try:
            camps = fetch_campaigns(access_token, acc["advertiser_id"])
            name_map = {c["campaign_id"]: c.get("campaign_name", "") for c in camps}

            store_id = str(acc.get("store_id") or "")
            if not store_id:
                store_id, store_name = resolve_store_id(
                    access_token, acc["advertiser_id"], acc.get("region", ""))
                if store_id:
                    log(f"  {acc['shop_label']} 店铺: {store_name or '未知'} "
                        f"(store_id={store_id})")
                else:
                    log(f"  ⚠️ {acc['shop_label']} 未解析到 store_id，尝试不带店铺筛选拉报表")
            try:
                rows = fetch_report(access_token, acc["advertiser_id"],
                                    store_id, target_date)
            except Exception as e:
                # 有 store_id 但报表失败时，再尝试不带店铺筛选兜底
                if not store_id:
                    raise
                log(f"  ⚠️ {acc['shop_label']} 带店铺筛选拉取失败，尝试全店铺兜底: {str(e)[:200]}")
                rows = fetch_report(access_token, acc["advertiser_id"], "", target_date)

            acc_count = 0
            for r in rows:
                cid = r["dimensions"]["campaign_id"]
                m = r["metrics"]
                cost = float(m.get("cost") or 0)
                if cost <= 0:
                    continue   # 有消耗才写
                    # ⚠️ 不做 operation_status=ENABLE 过滤：campaign 关停后
                    # 历史数据仍需导出（2026-10-13 曾因此漏掉美区 10/01~10/03）
                orders = int(m.get("orders") or 0)
                acc_count += 1
                results.append([
                    acc["shop_label"],
                    str(cid),                  # 文本，防 19 位精度丢失
                    name_map.get(cid, ""),
                    round(cost, 2),
                    round(float(m.get("net_cost") or 0), 2),   # API 实际净消耗
                    orders,
                    round(float(m.get("cost_per_order") or 0), 2) if orders > 0 else 0,
                    round(float(m.get("gross_revenue") or 0), 2),
                    round(float(m.get("roi") or 0), 2),
                    "USD",
                    target_date.replace("-", "/"),
                ])
            log(f"  {acc['shop_label']} 拉到 {acc_count} 条有消耗数据")
        except Exception as e:
            if acc.get("region") != "BR":
                raise   # 美区/墨区数据异常属于致命错误，保持原行为
            msg = f"巴西账户拉取失败: {str(e)[:300]}"
            log(f"  ⚠️ {msg}（不影响美区/墨区写入）")
            if warnings is not None:
                warnings.append(msg)

    # 排序：美区 → 墨区 → 巴西，各区内 Cost 降序
    shop_order = {"1店": 0, "MX": 1, "BR": 2}
    results.sort(key=lambda x: (shop_order.get(x[0], 3), -x[3]))
    return results


def data_complete(results):
    """完整性：美区/墨区都至少 1 条。

    巴西账户可能某天没有消耗，或其 token 尚未授权；不将其纳入硬性完整性检查，
    避免阻断美区/墨区写表。巴西拉取失败会通过 warnings 单独告警。
    """
    for acc in TIKTOK_ACCOUNTS:
        if acc.get("region") == "BR":
            continue
        if not any(r[0] == acc["shop_label"] for r in results):
            return False, f"{acc['shop_label']} 无数据（TikTok 可能未更新）"
    return True, "OK"


# ────────────────────────── 飞书 OpenAPI ──────────────────────────
class FeishuClient:
    """使用应用身份（tenant_access_token）访问表格。

    应用身份不绑定任何个人飞书账号，账号离职/撤销不会影响脚本运行。
    前提：该自建应用需被加为目标表格所在知识库的协作者（读写权限）。

    环境变量：
      FEISHU_APP_ID / FEISHU_APP_SECRET  飞书自建应用凭证
    """

    def __init__(self, app_id, app_secret):
        if not (app_id and app_secret):
            raise RuntimeError("缺少 FEISHU_APP_ID / FEISHU_APP_SECRET")
        self.app_id = app_id
        self.app_secret = app_secret
        self._token = None
        self._token_expire_at = 0.0

    def _ensure_token(self):
        """获取/复用 tenant_access_token，过期前 5 分钟自动续期。"""
        if self._token and time.time() < self._token_expire_at - 300:
            return self._token
        r = requests.post(
            f"{FEISHU_BASE}/open-apis/auth/v3/tenant_access_token/internal",
            json={"app_id": self.app_id, "app_secret": self.app_secret},
            timeout=30)
        r.raise_for_status()
        body = r.json()
        token = body.get("tenant_access_token")
        if not token:
            raise RuntimeError(f"获取 tenant_access_token 失败: {body}")
        self._token = token
        self._token_expire_at = time.time() + int(body.get("expire", 7200))
        log("飞书应用身份 token 已获取/续期")
        return self._token

    def _headers(self):
        return {"Authorization": f"Bearer {self._ensure_token()}"}

    def _check(self, resp, action):
        if resp.status_code != 200 or resp.json().get("code") != 0:
            raise RuntimeError(f"{action} 失败: HTTP {resp.status_code} "
                               f"{resp.text[:300]}")

    def spreadsheet_token(self, wiki_token):
        """wiki 节点 token -> spreadsheet token。"""
        r = requests.get(
            f"{FEISHU_BASE}/open-apis/wiki/v2/spaces/get_node",
            params={"token": wiki_token}, headers=self._headers(), timeout=30)
        self._check(r, "解析 wiki 节点")
        node = (r.json().get("data") or {}).get("node") or {}
        if node.get("obj_type") != "sheet" or not node.get("obj_token"):
            raise RuntimeError(f"wiki 节点不是表格: {node.get('obj_type')}")
        return node["obj_token"]

    def read_range(self, ss_token, sheet_id, rng):
        """读取范围，返回 values 二维列表。"""
        r = requests.get(
            f"{FEISHU_BASE}/open-apis/sheets/v2/spreadsheets/{ss_token}/"
            f"values/{sheet_id}!{rng}",
            headers=self._headers(), timeout=30)
        self._check(r, "读取单元格")
        vr = (r.json().get("data") or {}).get("valueRange") or {}
        return vr.get("values") or []

    def sheet_row_count(self, ss_token, sheet_id):
        """读取 sheet 的最大行数（gridProperties.rowCount）。

        用于删除/清空前确定 sheet 实际尺寸，避免读超范围 range 或
        dimension endIndex 超过 sheetMaxRowCount 报错。
        """
        r = requests.get(
            f"{FEISHU_BASE}/open-apis/sheets/v3/spreadsheets/{ss_token}/"
            f"sheets/{sheet_id}",
            headers=self._headers(), timeout=30)
        self._check(r, "读取 sheet 元数据")
        sheet = (r.json().get("data") or {}).get("sheet") or {}
        gp = sheet.get("grid_properties") or {}
        return int(gp.get("row_count") or 0)

    def insert_rows(self, ss_token, sheet_id, count):
        """在表头（第1行）下插入 count 行。

        inheritStyle=AFTER：新行继承插入位置结束处（原数据首行）的样式，
        即与表格原有数据行格式完全一致（字号/数字格式/文本格式/对齐等）。
        """
        r = requests.post(
            f"{FEISHU_BASE}/open-apis/sheets/v2/spreadsheets/{ss_token}/"
            f"insert_dimension_range",
            params={"user_id_type": "open_id"},
            json={"dimension": {
                "sheetId": sheet_id,
                "majorDimension": "ROWS",
                "startIndex": 1,
                "endIndex": 1 + count,
                "inheritStyle": "AFTER",
            }},
            headers=self._headers(), timeout=30)
        self._check(r, "插入行")

    def delete_rows(self, ss_token, sheet_id, count, start_index=2):
        """删除从 start_index 开始的 count 行（1 基闭区间）。

        默认 start_index=2，即删除第 2~1+count 行；
        传入具体 start_index 可删除中间指定行。
        """
        r = requests.delete(
            f"{FEISHU_BASE}/open-apis/sheets/v2/spreadsheets/{ss_token}/"
            f"dimension_range",
            json={"dimension": {
                "sheetId": sheet_id,
                "majorDimension": "ROWS",
                "startIndex": start_index,
                "endIndex": start_index + count - 1,
            }},
            headers=self._headers(), timeout=30)
        self._check(r, "删除行")

    def write_values(self, ss_token, sheet_id, rng, values):
        """写入数据（RAW 模式：字符串按文本、数字按数值）。"""
        r = requests.put(
            f"{FEISHU_BASE}/open-apis/sheets/v2/spreadsheets/{ss_token}/values",
            params={"valueInputOption": "RAW"},
            json={"valueRange": {"range": f"{sheet_id}!{rng}", "values": values}},
            headers=self._headers(), timeout=60)
        self._check(r, "写入数据")

    def apply_styles(self, ss_token, style_ops):
        """批量设置单元格样式（逐个 op 独立提交，单个失败不影响其余样式）。

        style_ops: [(ranges:list[str], style:dict), ...]，
        后面的样式会覆盖前面重叠区域的样式（接口语义：多范围重叠时取最后一个）。
        注意：formatter 仅支持飞书内置格式（@ / 0 / #,##0.00 / yyyy/MM/dd 等），
        不支持 Excel 自定义分节格式（如 0.00_);(0.00) 会报 invalid formatter）。
        """
        for rngs, st in style_ops:
            r = requests.put(
                f"{FEISHU_BASE}/open-apis/sheets/v2/spreadsheets/"
                f"{ss_token}/styles_batch_update",
                json={"data": [{"ranges": rngs, "style": st}]},
                headers=self._headers(), timeout=60)
            self._check(r, f"设置样式 {rngs}")


def normalize_date(s):
    """2026-08-19 / 2026/08/19 / 2026/8/19 -> 2026/8/19"""
    s = str(s or "").strip().strip('"')
    s = s.replace("-", "/")
    parts = s.split("/")
    if len(parts) == 3 and all(p.isdigit() for p in parts):
        return f"{parts[0]}/{int(parts[1])}/{int(parts[2])}"
    return s


def date_exists(feishu, ss_token, target_date):
    """Date 列（K）已有目标日期则认为已写入。"""
    values = feishu.read_range(ss_token, FEISHU_SHEET_ID, "K1:K500")
    tgt = normalize_date(target_date)
    for row in values:
        if row and normalize_date(row[0]) == tgt:
            return True
    return False


def parse_backfill_dates(spec):
    """'2026-10-01~2026-10-12' 或 '2026-10-01,2026-10-05' -> 从旧到新的日期列表。"""
    out = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "~" in part:
            s, e = part.split("~", 1)
            d0 = datetime.strptime(s.strip(), "%Y-%m-%d").date()
            d1 = datetime.strptime(e.strip(), "%Y-%m-%d").date()
            cur = d0
            while cur <= d1:
                out.append(cur.isoformat())
                cur += timedelta(days=1)
        else:
            out.append(datetime.strptime(part, "%Y-%m-%d").date().isoformat())
    return sorted(set(out))


def format_written_rows(feishu, ss_token, n, start_row=2, sheet_id=None):
    """给新写入的数据行统一格式：
    - 字号 12（用户要求）
    - I 列（ROI）：数字格式保留两位小数，formatter=#,##0.00（官方枚举）
    - K 列（Date）：纯文本格式，formatter=@（官方枚举）
    其余格式（A 列店铺文本居中、白底黑字底对齐等）靠插入行继承，
    与原有数据一致。formatter 只能用官方附录《Data Formats Supported by Sheets》
    中的固定枚举（@ / 0 / #,##0.00 / yyyy/MM/dd 等），任意其他格式串
    （如 0.00、0.00_);(0.00)）都会报 invalid formatter(90204)。
    start_row/sheet_id 保留参数兼容。
    """
    sid = sheet_id or FEISHU_SHEET_ID
    last = start_row + n - 1
    ops = [
        ([f"{sid}!A{start_row}:K{last}"],
         {"font": {"fontSize": "12pt/1.5"}}),
        ([f"{sid}!I{start_row}:I{last}"],
         {"formatter": "#,##0.00"}),       # ROI 列：数字两位小数
        ([f"{sid}!K{start_row}:K{last}"],
         {"formatter": "@"}),              # Date 列：纯文本
    ]
    feishu.apply_styles(ss_token, ops)
    log(f"已设置 字号12 + ROI两位小数(#,##0.00) + Date纯文本(@) 于 A{start_row}:K{last}")


def _get_dropdown(feishu, ss_token, rng):
    """查询某范围的下拉列表(dataValidation)设置，返回 dataValidation dict 或 None。"""
    r = requests.get(
        f"{FEISHU_BASE}/open-apis/sheets/v2/spreadsheets/{ss_token}/dataValidation",
        params={"range": rng, "dataValidationType": "list"},
        headers=feishu._headers(), timeout=30)
    body = r.json()
    if body.get("code") != 0:
        log(f"[warn] 查询下拉列表 {rng} 失败: {str(body.get('msg', ''))[:120]}")
        return None
    dvs = (body.get("data") or {}).get("dataValidations") or []
    return dvs[0] if dvs else None


def _set_dropdown(feishu, ss_token, rng, dv):
    """对范围设置下拉列表。dv 为 _get_dropdown 返回的配置 dict。"""
    condition_values = dv.get("conditionValues") or []
    options = dv.get("options") or {}
    payload = {
        "range": rng,
        "dataValidationType": "list",
        "dataValidation": {
            "conditionValues": condition_values,
            "options": {
                "multipleValues": bool(options.get("multipleValues", False)),
                "highlightValidData": bool(options.get("highlightValidData", False)),
            },
        },
    }
    color_map = options.get("colorValueMap") or {}
    if color_map and options.get("highlightValidData"):
        colors = [color_map.get(cv, "") for cv in condition_values]
        if any(c for c in colors):
            payload["dataValidation"]["options"]["colors"] = colors
    r = requests.post(
        f"{FEISHU_BASE}/open-apis/sheets/v2/spreadsheets/{ss_token}/dataValidation",
        json=payload, headers=feishu._headers(), timeout=30)
    feishu._check(r, f"设置下拉列表 {rng}")


def sync_shop_dropdown(feishu, ss_token, sheet_id=None, scan_rows=80):
    """同步'店铺'列(A)下拉列表，保证新写入行与原数据样式一致。

    插入行(inheritStyle=AFTER)只继承单元格样式，不继承数据验证(下拉列表)。
    本函数从数据区查询已有下拉配置作为模板，覆盖式设置到 A2:A{1+scan_rows}，
    确保所有数据行(含新写入)都有与原数据一致的下拉列表。幂等无副作用。
    """
    sid = sheet_id or FEISHU_SHEET_ID
    dv = _get_dropdown(feishu, ss_token, f"{sid}!A2:A{scan_rows + 50}")
    if not dv:
        log("[warn] 未查到店铺列下拉配置，跳过同步")
        return
    target = f"{sid}!A2:A{1 + scan_rows}"
    _set_dropdown(feishu, ss_token, target, dv)
    cv = dv.get("conditionValues") or []
    log(f"已同步店铺下拉列表到 {target}（选项: {cv}）")


def write_to_feishu(feishu, results, target_date):
    ss_token = feishu.spreadsheet_token(FEISHU_WIKI_TOKEN)
    if date_exists(feishu, ss_token, target_date):
        log(f"表格已有 {target_date} 数据，跳过写入")
        try:
            sync_shop_dropdown(feishu, ss_token)
        except Exception as e:
            log(f"[warn] 店铺下拉列表同步失败: {e}")
        return "skipped"
    n = len(results)
    log(f"插入 {n} 行...")
    feishu.insert_rows(ss_token, FEISHU_SHEET_ID, n)
    log(f"写入 {n} 条数据（A2:K{n + 1}）...")
    feishu.write_values(ss_token, FEISHU_SHEET_ID,
                        f"A2:K{n + 1}", results)
    try:
        format_written_rows(feishu, ss_token, n)
    except Exception as e:
        log(f"[warn] 数据已写入但样式设置失败: {e}")
    try:
        sync_shop_dropdown(feishu, ss_token)
    except Exception as e:
        log(f"[warn] 店铺下拉列表同步失败: {e}")
    # 回读验证
    check = feishu.read_range(ss_token, FEISHU_SHEET_ID, f"A2:K{n + 1}")
    ok_rows = sum(1 for row in check
                  if row and normalize_date(row[10] if len(row) > 10 else "")
                  == normalize_date(target_date))
    log(f"回读验证: {ok_rows}/{n} 行日期匹配")
    if ok_rows != n:
        raise RuntimeError(f"回读验证失败: 期望 {n} 行, 实际 {ok_rows} 行")
    return "written"


# ────────────────────────── 主流程 ──────────────────────────
def main():
    access_token, token_source = resolve_tiktok_access_token()
    feishu_app_id = os.environ.get("FEISHU_APP_ID", "")
    feishu_app_secret = os.environ.get("FEISHU_APP_SECRET", "")
    webhook = os.environ.get("FEISHU_WEBHOOK", "")
    dry_run = os.environ.get("DRY_RUN", "") == "1"

    if not access_token:
        log("缺少可用的 TikTok access_token（Worker 与 TIKTOK_ACCESS_TOKEN 均不可用）")
        sys.exit(1)
    log(f"TikTok token 来源: {token_source}")

    # 批量回填模式：BACKFILL_DATES="2026-10-01~2026-10-12"
    # 从旧到新逐天拉取写入（insert 到顶部，最终最新日期在最上）；
    # 不做 data_complete 重试（回填时美区无数据属正常，直接写现有）。
    backfill = os.environ.get("BACKFILL_DATES", "").strip()
    if backfill:
        dates = parse_backfill_dates(backfill)
        log(f"批量回填模式: {len(dates)} 天（{dates[0]} ~ {dates[-1]}）")
        feishu = FeishuClient(feishu_app_id, feishu_app_secret)
        summary = []
        for d in dates:
            warnings = []
            try:
                results = fetch_data(access_token, d, warnings)
            except Exception as e:
                log(f"[{d}] 拉取失败: {str(e)[:200]}")
                summary.append(f"{d}: 拉取失败")
                continue
            us_n = sum(1 for r in results if r[0] == "1店")
            mx_n = sum(1 for r in results if r[0] == "MX")
            br_n = sum(1 for r in results if r[0] == "BR")
            log(f"[{d}] 美区 {us_n} 条，墨区 {mx_n} 条，巴西 {br_n} 条"
                + (f"；{'; '.join(warnings)}" if warnings else ""))
            for r in results:
                log(f"  {r[0]} | {r[2]} | cost=${r[3]} net=${r[4]} "
                    f"orders={r[5]} gmv=${r[7]} roi={r[8]}")
            if dry_run:
                summary.append(f"{d}: DRY_RUN 美区{us_n}/墨区{mx_n}/巴西{br_n}")
                continue
            if not results:
                summary.append(f"{d}: 无数据")
                continue
            try:
                status = write_to_feishu(feishu, results, d)
                if status == "written":
                    summary.append(f"{d}: 已写 美区{us_n}/墨区{mx_n}/巴西{br_n}"
                                   + (f"（{'; '.join(warnings)}）" if warnings else ""))
                else:
                    summary.append(f"{d}: 已存在跳过")
            except Exception as e:
                summary.append(f"{d}: 写入失败 {str(e)[:100]}")
        log("=== 回填汇总 ===")
        for s in summary:
            log("  " + s)
        return

    # 目标日期：北京时间昨天
    if os.environ.get("EXPORT_DATE"):
        target_date = os.environ["EXPORT_DATE"]
    else:
        now_bj = datetime.now(timezone.utc) + timedelta(hours=8)
        target_date = (now_bj.date() - timedelta(days=1)).isoformat()
    log(f"目标日期: {target_date}")

    # 拉取（数据未就绪自动重试）
    results = []
    warnings = []
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        warnings = []
        try:
            results = fetch_data(access_token, target_date, warnings)
        except RuntimeError as e:
            err = str(e)
            log(f"拉取失败({attempt}/{RETRY_ATTEMPTS}): {err}")
            if "access_token" in err.lower() or "40105" in err or "40005" in err:
                notify(webhook, f"[GMV导出] TikTok token 已失效，需要重新授权。\n{err[:200]}")
                sys.exit(2)  # token 失效，重试无意义
            if attempt == RETRY_ATTEMPTS:
                notify(webhook, f"[GMV导出] {target_date} 拉取失败：\n{err[:300]}")
                sys.exit(1)
            time.sleep(RETRY_INTERVAL_S)
            continue
        ok, msg = data_complete(results)
        if ok:
            break
        if attempt < RETRY_ATTEMPTS:
            log(f"数据不完整({msg})，{RETRY_INTERVAL_S}s 后重试 "
                f"({attempt}/{RETRY_ATTEMPTS})...")
            time.sleep(RETRY_INTERVAL_S)
        else:
            log(f"数据不完整({msg})，已达最大重试次数，写入现有数据")
            if not results:
                notify(webhook, f"[GMV导出] {target_date} 无数据且重试用尽：{msg}")
                sys.exit(1)

    us_n = sum(1 for r in results if r[0] == "1店")
    mx_n = sum(1 for r in results if r[0] == "MX")
    br_n = sum(1 for r in results if r[0] == "BR")
    log(f"美区 {us_n} 条，墨区 {mx_n} 条，巴西 {br_n} 条")
    for w in warnings:
        log(f"  ⚠️ {w}")
    for r in results:
        log(f"  {r[0]} | {r[2]} | cost=${r[3]} net=${r[4]} "
            f"orders={r[5]} gmv=${r[7]} roi={r[8]}")

    if dry_run:
        log("DRY_RUN 模式，跳过写入")
        return

    if not (app_id_check(feishu_app_id) and app_id_check(feishu_app_secret)):
        log("缺少 FEISHU_APP_ID / FEISHU_APP_SECRET，无法写表格")
        notify(webhook, f"[GMV导出] {target_date} 数据已拉取"
                        f"（美区{us_n}/墨区{mx_n}/巴西{br_n}）"
                        f"，但缺少飞书应用凭据未写入表格")
        sys.exit(1)

    try:
        feishu = FeishuClient(feishu_app_id, feishu_app_secret)
        status = write_to_feishu(feishu, results, target_date)
        if status == "written":
            log(f"✓ 写入成功: {target_date} 美区{us_n}条 墨区{mx_n}条 巴西{br_n}条")
            notify(webhook, f"[GMV导出] {target_date} 已写入飞书表格："
                            f"美区 {us_n} 条 / 墨区 {mx_n} 条 / 巴西 {br_n} 条"
                            + (f"\n⚠️ {'; '.join(warnings)}" if warnings else ""))
        else:
            log("跳过写入（已存在）")
    except Exception as e:
        log(f"写入飞书失败: {e}")
        notify(webhook, f"[GMV导出] {target_date} 写入飞书失败：\n{str(e)[:300]}")
        sys.exit(1)


if __name__ == "__main__":
    main()
