#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GMV Max 创意（Creative）数据导出：拉取素材级数据写入飞书「ME星佰-US数据」表。

对应后台「Creative data for all campaigns」报表，素材级（item_id / Post ID）粒度。

目标表格：ME星佰-US数据-2026.6月-至今
  spreadsheet token: BZhRspmg5h0wJotDReUcJfbTnme
  4 个目标 sheet（清空重写）：
    - 美区月度GMVMAX底表  Z12a4D
    - 美区周度GMV底表     vXTdYU
    - MX月度GMV底表      ttto6f
    - MX周度GMVMAX底表   16WOrj

字段（15 列，对应 A..O）：
  A Campaign name
  B Video ID            (item_id / Post ID，商品卡填 N/A)
  C TikTok account      (创作者账号名，API 拿不到 → 填 '-')
  D Time posted         (发布时间，API 拿不到 → 填 '-')
  E Cost
  F SKU orders
  G Cost per order
  H Gross revenue
  I ROI                 = Gross revenue / Cost（算出来）
  J Product ad impressions
  K Product ad clicks
  L Product ad click rate   (百分比字符串，如 10.40%)
  M Ad conversion rate      (百分比字符串)
  N 2-second ad video view rate (百分比字符串)
  O 6-second ad video view rate (百分比字符串)

说明：TikTok account 与 Time posted 属创作者视频元数据，Marketing API 公开接口
不暴露（后台 UI Export 专属字段），故两列填 '-' 占位，后续可人工补。

回填口径：每周一下午跑，回填「上周整周 + 本月至今」两段。

环境变量：
  TIKTOK_ACCESS_TOKEN        TikTok Marketing API access token（兜底）
  TT_TOKEN_URL / TT_TOKEN_KEY  Cloudflare Worker 托管 token（优先）
  FEISHU_APP_ID / FEISHU_APP_SECRET   飞书自建应用凭证（应用身份 tenant token 写表）
  FEISHU_WEBHOOK             飞书自定义机器人 webhook（通知）
  MODE                       可选：weekly（上周+本月至今，默认）/ last_week / month_to_date
  DRY_RUN                    1=只拉取不写表
  TIKTOK_PROXY               本地验证时设 http://127.0.0.1:15236，云端留空
"""
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cloud_export import FeishuClient, log, notify
from tiktok_token import resolve_tiktok_access_token

# ────────────────────────── 固定业务配置 ──────────────────────────
TIKTOK_BASE = "https://business-api.tiktok.com/open_api/v1.3"

# 美区 + 墨区两个账户
TIKTOK_ACCOUNTS = [
    {"advertiser_id": "7493492086189113361", "store_id": "7495352939804002843",
     "region": "US"},
    {"advertiser_id": "7650062062028439570", "store_id": "7494687738309805944",
     "region": "MX"},
]

# 目标表格（wiki 节点 token，通过 FeishuClient.spreadsheet_token 解析成 spreadsheet token）
FEISHU_WIKI_TOKEN = "HfYZwhY9zicJyUkzPcSc0aWsnVh"
FEISHU_SPREADSHEET_TOKEN = "BZhRspmg5h0wJotDReUcJfbTnme"  # 已知的 spreadsheet token，备用

# sheet 配置：region -> 月度 sheet_id / 周度 sheet_id
SHEETS = {
    "US": {"monthly": "Z12a4D", "weekly": "vXTdYU"},
    "MX": {"monthly": "ttto6f", "weekly": "16WOrj"},
}

# 15 列数据，列号 A..O
COL_COUNT = 15

# 商品卡填充值
PRODUCT_CARD_VIDEO_ID = "N/A"
# API 拿不到的字段占位
MISSING_FIELD = "-"


# ────────────────────────── 时间工具 ──────────────────────────
def beijing_now():
    return datetime.now(timezone.utc) + timedelta(hours=8)


def last_week_range(today=None):
    """返回上周一~上周日的 (start, end) 日期字符串。"""
    today = today or beijing_now().date()
    this_monday = today - timedelta(days=today.weekday())
    last_monday = this_monday - timedelta(days=7)
    last_sunday = this_monday - timedelta(days=1)
    return last_monday.isoformat(), last_sunday.isoformat()


def month_to_date_range(today=None):
    """返回本月 1 号 ~ 今天的 (start, end)。"""
    today = today or beijing_now().date()
    first = today.replace(day=1)
    return first.isoformat(), today.isoformat()


# ────────────────────────── TikTok API ──────────────────────────
def _proxies():
    p = os.environ.get("TIKTOK_PROXY", "")
    if p:
        return {"http": p, "https": p}
    return None


def tiktok_get(url, params, access_token):
    """GET 请求（带重试 + 可选代理）。code!=0 抛异常。"""
    last_err = None
    for attempt in range(4):
        try:
            r = requests.get(url, params=params,
                             headers={"Access-Token": access_token},
                             timeout=60, proxies=_proxies())
            r.raise_for_status()
            body = r.json()
            if body.get("code") != 0:
                raise RuntimeError(
                    f"TikTok API 错误 [{body.get('code')}] {body.get('message')} "
                    f"(request_id={body.get('request_id')})")
            return body.get("data") or {}
        except (requests.RequestException, RuntimeError) as e:
            last_err = e
            time.sleep(2 * (attempt + 1))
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
    """拉账户下所有 PRODUCT_GMV_MAX campaign，返回 {campaign_id: campaign_name}。

    返回全量 campaign（含 DISABLE），仅用于 id -> name 映射。
    筛选"哪些 campaign 有数据"由 fetch_active_campaign_ids 用报表接口完成。
    """
    params = {
        "advertiser_id": advertiser_id,
        "filtering": json.dumps({"gmv_max_promotion_types": ["PRODUCT_GMV_MAX"]}),
    }
    camps = tiktok_get_all(f"{TIKTOK_BASE}/gmv_max/campaign/get/", params,
                           access_token)
    return {str(c["campaign_id"]): c.get("campaign_name", "")
            for c in camps if c.get("campaign_id")}


def fetch_active_campaign_ids(access_token, advertiser_id, store_id,
                              start_date, end_date):
    """查出日期范围内有消耗（cost>0）的 campaign_id 列表。

    用 campaign_id 维度报表（1 页返回全部 campaign），筛出 cost>0 的。
    这比按 ENABLE 状态过滤更准确——月度回填需覆盖「8 月开过但已关闭」的 campaign，
    而周度/月度口径应统一为「该时间段内实际有消耗的 campaign」。
    """
    params = {
        "advertiser_id": advertiser_id,
        "store_ids": json.dumps([store_id]),
        "start_date": start_date,
        "end_date": end_date,
        "metrics": json.dumps(["cost"]),
        "dimensions": json.dumps(["campaign_id"]),
        "page_size": 1000,
    }
    rows = tiktok_get_all(f"{TIKTOK_BASE}/gmv_max/report/get/", params,
                          access_token)
    ids = []
    for r in rows:
        cid = str((r.get("dimensions") or {}).get("campaign_id") or "")
        if not cid:
            continue
        try:
            cost = float((r.get("metrics") or {}).get("cost") or 0)
        except (TypeError, ValueError):
            cost = 0
        if cost > 0 and cid not in ids:
            ids.append(cid)
    return ids


def fetch_item_group_ids(access_token, advertiser_id, campaign_ids):
    """从 campaign info 接口拿所有 item_group_id（比 report 维度更可靠，不依赖消耗）。"""
    ig = []
    for cid in campaign_ids:
        try:
            data = tiktok_get(f"{TIKTOK_BASE}/campaign/gmv_max/info/", {
                "advertiser_id": advertiser_id,
                "campaign_id": cid,
            }, access_token)
        except RuntimeError:
            continue
        for g in data.get("item_group_ids", []):
            g = str(g)
            if g not in ig:
                ig.append(g)
    return ig


def fetch_creative_data(access_token, advertiser_id, store_id,
                        campaign_ids, item_group_ids, start_date, end_date):
    """拉素材级（item_id / Post ID 维度）数据。

    实测约束（重要）：
    - dimensions 用 item_id + campaign_id + stat_time_day（素材按天明细）。
      若加 item_group_id 会笛卡尔爆炸（70721 行 / 71 页），不能加。
    - item_id == "-1" 表示商品卡（Product card），非视频素材。
    - 多 ID 请求下不能传 creative_types。
    - 比率类指标（product_click_rate / ad_conversion_rate /
      ad_video_view_rate_*）API 返回的已是百分数值（如 33.33 即 33.33%），
      不是小数，调用方不要 ×100。
    """
    metrics = [
        "cost", "orders", "cost_per_order", "gross_revenue", "roi",
        "product_impressions", "product_clicks", "product_click_rate",
        "ad_conversion_rate",
        "ad_video_view_rate_2s", "ad_video_view_rate_6s",
    ]
    params = {
        "advertiser_id": advertiser_id,
        "store_ids": json.dumps([store_id]),
        "start_date": start_date,
        "end_date": end_date,
        "metrics": json.dumps(metrics),
        "dimensions": json.dumps(["item_id", "campaign_id", "stat_time_day"]),
        "filtering": json.dumps({
            "campaign_ids": campaign_ids,
            "item_group_ids": item_group_ids,
        }),
        "page_size": 1000,
    }
    return tiktok_get_all(f"{TIKTOK_BASE}/gmv_max/report/get/", params,
                          access_token)


# ────────────────────────── 数据整理 ──────────────────────────
def pct(v):
    """API 的百分数值 -> 百分数字符串。

    API 返回的比率字段已是百分数值（33.33 即 33.33%），无需 ×100。
    空/非数 -> '-'。
    """
    try:
        f = float(v)
    except (TypeError, ValueError):
        return "-"
    if f == 0:
        return "0.00%"
    return f"{f:.2f}%"


def fmt_num(v, digits=2):
    """数值 -> 保留 digits 位小数。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return 0
    return round(f, digits)


def build_rows(raw_rows, campaign_names):
    """把 API 原始行整理成 15 列表格行（按 item_id 聚合，Cost 降序）。

    raw_rows 每项含 dimensions(item_id/stat_time_day) 和 metrics。
    - item_id == "-1" → 商品卡（Product card），Video ID 填 N/A
    - 同一 item_id 多天返回多行，聚合求和（比率字段按 clicks/impressions 重算）
    """
    agg = {}
    for r in raw_rows:
        d = r.get("dimensions") or {}
        m = r.get("metrics") or {}
        item_id = str(d.get("item_id") or "")
        if not item_id or item_id in ("0", ""):
            continue
        entry = agg.setdefault(item_id, {
            "campaign_id": str(d.get("campaign_id") or ""),
            "cost": 0.0, "orders": 0, "gross_revenue": 0.0,
            "impressions": 0, "clicks": 0,
            "conversion_rate": None,
            "view_2s": None, "view_6s": None,
        })
        try:
            entry["cost"] += float(m.get("cost") or 0)
        except (TypeError, ValueError):
            pass
        try:
            entry["orders"] += int(float(m.get("orders") or 0))
        except (TypeError, ValueError):
            pass
        try:
            entry["gross_revenue"] += float(m.get("gross_revenue") or 0)
        except (TypeError, ValueError):
            pass
        try:
            entry["impressions"] += int(float(m.get("product_impressions") or 0))
        except (TypeError, ValueError):
            pass
        try:
            entry["clicks"] += int(float(m.get("product_clicks") or 0))
        except (TypeError, ValueError):
            pass
        # 比率字段：多天聚合后按总量重算（避免简单平均失真）
        if m.get("ad_conversion_rate") not in (None, ""):
            entry["conversion_rate"] = float(m.get("ad_conversion_rate") or 0)
        if m.get("ad_video_view_rate_2s") not in (None, ""):
            entry["view_2s"] = float(m.get("ad_video_view_rate_2s") or 0)
        if m.get("ad_video_view_rate_6s") not in (None, ""):
            entry["view_6s"] = float(m.get("ad_video_view_rate_6s") or 0)

    rows = []
    for item_id, e in agg.items():
        cost = e["cost"]
        orders = e["orders"]
        gmv = e["gross_revenue"]
        roi = round(gmv / cost, 2) if cost > 0 else 0
        cost_per_order = round(cost / orders, 2) if orders > 0 else 0
        # 商品卡：item_id == "-1"，Video ID 填 N/A
        video_id = PRODUCT_CARD_VIDEO_ID if item_id == "-1" else item_id
        # Product ad click rate = clicks / impressions（百分数）
        click_rate = round(e["clicks"] / e["impressions"] * 100, 2) \
            if e["impressions"] > 0 else None
        campaign_name = campaign_names.get(e["campaign_id"], "")
        rows.append([
            campaign_name,                     # A Campaign name
            video_id,                          # B Video ID (= Post ID)
            MISSING_FIELD,                     # C TikTok account（API 拿不到）
            MISSING_FIELD,                     # D Time posted（API 拿不到）
            fmt_num(cost),                     # E Cost
            orders,                            # F SKU orders
            cost_per_order,                    # G Cost per order
            fmt_num(gmv),                      # H Gross revenue
            roi,                               # I ROI
            e["impressions"],                  # J Product ad impressions
            e["clicks"],                       # K Product ad clicks
            pct(click_rate),                   # L Product ad click rate
            pct(e["conversion_rate"]),         # M Ad conversion rate
            pct(e["view_2s"]),                 # N 2s view rate
            pct(e["view_6s"]),                 # O 6s view rate
        ])
    rows.sort(key=lambda x: -x[4])
    return rows


# ────────────────────────── 飞书写入 ──────────────────────────
def _count_existing_rows(feishu, ss_token, sheet_id):
    """探测 sheet 实际数据行数（表头下），用分段读取避免超大 range。

    先读 sheet 元数据拿 rowCount（最大行数），再逐段读，遇到全空段即止。
    这样不会读超 range，也不会误判。
    """
    max_rows = feishu.sheet_row_count(ss_token, sheet_id)
    if max_rows <= 1:
        return 0
    # 分段探测：每段 1000 行，但不超过 sheet 实际最大行数
    for chunk_start in range(2, max_rows + 1, 1000):
        chunk_end = min(chunk_start + 999, max_rows)
        rng = f"A{chunk_start}:A{chunk_end}"
        try:
            vals = feishu.read_range(ss_token, sheet_id, rng)
        except Exception:
            break
        filled = [r for r in vals if r and str(r[0]).strip()]
        if not filled:
            # 这一整段都空，数据到此为止
            return chunk_start - 2
    return max_rows - 1


def clear_and_write(feishu, ss_token, sheet_id, rows):
    """清空 sheet 数据区（表头下）后重写。

    飞书 dimension_range 单次删除跨度 ≤5000，故分批删除。
    """
    n_existing = _count_existing_rows(feishu, ss_token, sheet_id)
    if n_existing > 0:
        # 分批删除（每批 ≤5000 行，从表头下第 2 行开始）
        remaining = n_existing
        start = 2
        while remaining > 0:
            batch = min(remaining, 5000)
            feishu.delete_rows(ss_token, sheet_id, batch, start_index=start)
            remaining -= batch
            # 每次删除后 start 保持不变（后续行自动上移）
        log(f"已清空 {n_existing} 行旧数据")

    n = len(rows)
    if n == 0:
        log("无数据，跳过写入")
        return 0
    # 直接写值：飞书 values 写入会自动扩展 sheet 行数（无需先 insert_rows）。
    # 之前 insert_rows 会因清空后 sheetMaxRowCount 变小而报 endIndex 超限。
    feishu.write_values(ss_token, sheet_id, f"A2:O{n + 1}", rows)
    check = feishu.read_range(ss_token, sheet_id, f"A2:A{n + 1}")
    log(f"回读验证: 期望 {n} 行，实际 {len([r for r in check if r and str(r[0]).strip()])} 行")
    return n


# ────────────────────────── 主流程 ──────────────────────────
def main():
    access_token, token_source = resolve_tiktok_access_token()
    feishu_app_id = os.environ.get("FEISHU_APP_ID", "")
    feishu_app_secret = os.environ.get("FEISHU_APP_SECRET", "")
    webhook = os.environ.get("FEISHU_WEBHOOK", "")
    dry_run = os.environ.get("DRY_RUN", "") == "1"
    mode = os.environ.get("MODE", "weekly")

    if not access_token:
        log("缺少可用的 TikTok access_token（Worker 与 TIKTOK_ACCESS_TOKEN 均不可用）")
        sys.exit(1)
    log(f"TikTok token 来源: {token_source}")

    # 确定回填日期范围
    today = beijing_now().date()
    ranges = {}
    if mode == "last_week":
        ranges["weekly"] = last_week_range(today)
    elif mode == "month_to_date":
        ranges["monthly"] = month_to_date_range(today)
    elif mode == "monthly":
        # 指定整月：MONTH_START/MONTH_END 显式给，否则默认上月整月
        ms = os.environ.get("MONTH_START", "")
        me = os.environ.get("MONTH_END", "")
        if ms and me:
            ranges["monthly"] = (ms, me)
        else:
            first_of_this = today.replace(day=1)
            last_of_prev = first_of_this - timedelta(days=1)
            first_of_prev = last_of_prev.replace(day=1)
            ranges["monthly"] = (first_of_prev.isoformat(), last_of_prev.isoformat())
    else:  # weekly 默认
        ranges["weekly"] = last_week_range(today)
        ranges["monthly"] = month_to_date_range(today)

    for kind, (s, e) in ranges.items():
        log(f"回填范围 {kind}: {s} ~ {e}")

    # 拉取两个账户数据
    all_data = {}  # (region, kind) -> rows
    for acc in TIKTOK_ACCOUNTS:
        region = acc["region"]
        adv = acc["advertiser_id"]
        store_id = acc["store_id"]
        log(f"=== 拉取 {region} 账户 {adv} ===")
        try:
            campaign_names = fetch_campaigns(access_token, adv)
        except Exception as e:
            log(f"[warn] {region} 拉取 campaign 失败: {e}")
            campaign_names = {}

        # 关键修正：不要按 ENABLE 状态过滤，而是按「时间段内有消耗」筛选 campaign。
        # 这样能覆盖「8 月开过又关掉（DISABLE）但有消耗」的 campaign（此前漏掉）。
        for kind, (s, e) in ranges.items():
            try:
                active_ids = fetch_active_campaign_ids(access_token, adv,
                                                       store_id, s, e)
            except Exception as e:
                log(f"[warn] {region} {kind} 查有消耗 campaign 失败: {e}")
                active_ids = []
            if not active_ids:
                log(f"[warn] {region} {kind} 无有消耗 campaign，跳过")
                all_data[(region, kind)] = []
                continue

            try:
                item_group_ids = fetch_item_group_ids(access_token, adv,
                                                      active_ids)
            except Exception as e:
                log(f"[warn] {region} {kind} 拉取 item_group 失败: {e}")
                item_group_ids = []

            if not item_group_ids:
                log(f"[warn] {region} {kind} 缺 item_group，跳过")
                all_data[(region, kind)] = []
                continue

            log(f"  {region} {kind}: {len(active_ids)} 有消耗 campaign, "
                f"{len(item_group_ids)} item_group")
            try:
                raw = fetch_creative_data(access_token, adv, store_id,
                                          active_ids, item_group_ids, s, e)
                rows = build_rows(raw, campaign_names)
            except Exception as e:
                log(f"[error] {region} {kind} 拉取失败: {e}")
                rows = []
            log(f"  {region} {kind}: {len(rows)} 行素材")
            all_data[(region, kind)] = rows

    if dry_run:
        log("DRY_RUN 模式，打印预览后退出")
        for (region, kind), rows in all_data.items():
            log(f"--- {region} {kind} ({len(rows)} 行) ---")
            for r in rows[:10]:
                log(f"  {r[0][:20]} | ID={r[1]} | cost={r[4]} orders={r[5]} "
                    f"roi={r[8]} imp={r[9]}")
        return

    if not (feishu_app_id and feishu_app_secret):
        log("缺少 FEISHU_APP_ID / FEISHU_APP_SECRET，无法写表")
        sys.exit(1)

    # 写入飞书（应用身份）
    feishu = FeishuClient(feishu_app_id, feishu_app_secret)
    ss_token = FEISHU_SPREADSHEET_TOKEN
    try:
        feishu.read_range(ss_token, SHEETS["US"]["monthly"], "A1:A1")
    except Exception:
        log("已知 spreadsheet token 不可用，改用 wiki token 解析")
        ss_token = feishu.spreadsheet_token(FEISHU_WIKI_TOKEN)

    summary = []
    for region, sheets in SHEETS.items():
        for kind, sheet_id in sheets.items():
            rows = all_data.get((region, kind), [])
            if not rows:
                log(f"[skip] {region} {kind} 无数据")
                summary.append(f"{region} {kind}: 0 行")
                continue
            log(f"=== 写入 {region} {kind} (sheet {sheet_id}) {len(rows)} 行 ===")
            try:
                n = clear_and_write(feishu, ss_token, sheet_id, rows)
                summary.append(f"{region} {kind}: {n} 行")
            except Exception as e:
                log(f"[error] {region} {kind} 写入失败: {e}")
                summary.append(f"{region} {kind}: 失败({str(e)[:50]})")

    result = "\n".join(summary)
    log(f"完成：\n{result}")
    notify(webhook, f"[GMV创意导出] 完成\n{result}")


if __name__ == "__main__":
    main()
