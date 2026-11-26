#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""VSA 数据导出：从 TikTok 拉 integrated report 写入飞书 VSA 后台数据表。

同时支持两种模式：
- 一次性回填：设置 START_DATE / END_DATE（默认 8/17~8/30）
- 每日增量：调用方传入 START_DATE=END_DATE=昨天

环境变量：
  TIKTOK_ACCESS_TOKEN                 兜底 access_token
  TT_TOKEN_URL / TT_TOKEN_KEY         Cloudflare Worker 托管 token（优先）
  FEISHU_APP_ID / FEISHU_APP_SECRET   （应用身份 tenant token 写表格）
  FEISHU_WEBHOOK
  START_DATE / END_DATE
  INCLUDE_ZERO_SPEND    1=写入 spend=0 行，0=过滤（默认 0，符合"有数据再写"）
  ADVERTISER_IDS       可选：逗号分隔的账户 ID（留空=从 VSA 表 A 列读取）
"""
import datetime as dt
import json
import os
import sys
import time

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cloud_export import (
    FeishuClient, log, notify, tiktok_get,
    FEISHU_WIKI_TOKEN,
)
from tiktok_token import resolve_tiktok_access_token

# ─── VSA 表配置 ───
FEISHU_VSA_SHEET_ID = "4WJCnI"
FEISHU_VSA_SHEET_TITLE = "VSA后台数据"

# ─── TikTok 配置 ───
TIKTOK_BASE = "https://business-api.tiktok.com/open_api/v1.3"
TIKTOK_ADVERTISER_INFO_URL = f"{TIKTOK_BASE}/advertiser/info/"
TIKTOK_INTEGRATED_REPORT_URL = f"{TIKTOK_BASE}/report/integrated/get/"

VSA_METRICS = [
    "spend", "cpc", "cpm",
    "impressions", "clicks", "ctr",
    "conversion", "cost_per_conversion", "conversion_rate_v2",
    "real_time_conversion", "real_time_cost_per_conversion",
    "real_time_conversion_rate",
    "reach",
    "skan_conversion", "skan_cost_per_conversion", "skan_conversion_rate",
]


def _str_id(v):
    """统一把单元格值转为 TikTok  advertiser_id 字符串。"""
    if v is None:
        return ""
    if isinstance(v, (int, float)):
        # 飞书可能把长数字当浮点返回，转成整数再字符串
        return str(int(v))
    s = str(v).strip()
    # 去掉可能的小数点 .0
    if "." in s:
        try:
            return str(int(float(s)))
        except Exception:
            pass
    return s


def _parse_iso_date(date_str):
    """2026-08-17 → date(2026, 8, 17)"""
    return dt.datetime.fromisoformat(date_str.replace("Z", "")).date()


def format_date_for_sheet(date_str):
    """2026-08-17 → '2026/8/17'（与 VSA 表历史格式一致）"""
    d = _parse_iso_date(date_str)
    return f"{d.year}/{d.month}/{d.day}"


def parse_sheet_date(cell_value):
    """把单元格里的日期值统一解析成 date 对象。

    支持历史字符串格式 '2026/8/16'、'2026-08-16'，
    也支持误写入的 Excel 序列号（如 46265）。
    """
    if cell_value is None or cell_value == "":
        return None
    if isinstance(cell_value, (int, float)):
        try:
            return dt.date(1899, 12, 30) + dt.timedelta(days=int(cell_value))
        except Exception:
            return None
    s = str(cell_value).strip()
    for fmt in ("%Y/%m/%d", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    # 兼容无前导零的单月单日格式
    try:
        parts = s.replace("-", "/").split("/")
        if len(parts) == 3:
            return dt.date(int(parts[0]), int(parts[1]), int(parts[2]))
    except Exception:
        pass
    return None


def read_advertiser_ids(feishu, ss_token):
    """从 VSA 表 A2:A500 读取已有账户 ID（飞书表是权威账户列表）。"""
    values = feishu.read_range(ss_token, FEISHU_VSA_SHEET_ID, "A2:A500")
    ids = []
    for row in values:
        if not row:
            continue
        v = _str_id(row[0])
        if v.isdigit():
            ids.append(v)
    ids = list(dict.fromkeys(ids))  # 去重保持顺序
    log(f"从 VSA 表读取到 {len(ids)} 个账户 ID: {ids}")
    return ids


def load_advertiser_info(access_token, ids):
    """批量查 /advertiser/info，取 name/currency/timezone。"""
    log(f"待拉取 {len(ids)} 个账户的 VSA 数据")
    headers = {"Access-Token": access_token}
    info = {}
    for i in range(0, len(ids), 100):
        batch = ids[i:i + 100]
        r = requests.get(TIKTOK_ADVERTISER_INFO_URL, timeout=30,
                         headers=headers,
                         params={"advertiser_ids": json.dumps(batch),
                                 "fields": json.dumps(["advertiser_id", "name",
                                                       "currency",
                                                       "display_timezone"])})
        body = r.json()
        if body.get("code") != 0:
            log(f"[warn] advertiser/info batch {i // 100} 失败: {body}")
            continue
        for item in (body.get("data") or {}).get("list") or []:
            aid = str(item.get("advertiser_id", ""))
            info[aid] = {
                "name": item.get("name", ""),
                "currency": item.get("currency", "USD"),
                "timezone": item.get("display_timezone", "Etc/GMT+8"),
                "account_type": "广告管理平台",
            }
    log(f"获取到 {len(info)} 个账户元数据")
    return info


def fetch_vsa_for_advertiser(access_token, advertiser_id, start_date, end_date):
    """拉单个 advertiser 在指定范围的 integrated report。

    返回 (rows, err)：err 为 None 表示成功（rows 可能为空=无数据）。
    """
    params = {
        "advertiser_id": advertiser_id,
        "report_type": "BASIC",
        "data_level": "AUCTION_ADVERTISER",
        "dimensions": json.dumps(["advertiser_id", "stat_time_day"]),
        "metrics": json.dumps(VSA_METRICS),
        "start_date": start_date,
        "end_date": end_date,
        "page_size": 1000,
    }
    headers = {"Access-Token": access_token}
    rows, page = [], 1
    while True:
        params["page"] = page
        try:
            r = requests.get(TIKTOK_INTEGRATED_REPORT_URL, timeout=60,
                             headers=headers, params=params)
            body = r.json()
        except Exception as e:
            return [], f"请求异常: {e}"
        if body.get("code") != 0:
            return [], f"[{body.get('code')}] {body.get('message')}"
        data = body.get("data") or {}
        batch = data.get("list", [])
        rows.extend(batch)
        page_info = data.get("page_info") or {}
        total_page = page_info.get("total_page", 1)
        if page >= total_page or not batch:
            break
        page += 1
    return rows, None


def rows_to_vsa_table_rows(rows, info_map, include_zero_spend=False):
    """API 行 → VSA 表 23 列格式。"""
    out = []
    for r in rows:
        d = r.get("dimensions") or {}
        m = r.get("metrics") or {}
        aid = str(d.get("advertiser_id", ""))
        sd = d.get("stat_time_day", "")
        try:
            date_str = format_date_for_sheet(sd[:10])
        except Exception:
            continue
        try:
            spend = float(m.get("spend") or 0)
        except Exception:
            spend = 0
        if not include_zero_spend and spend <= 0:
            continue
        info = info_map.get(aid, {})
        # 用户口径：CTR = 点击量/展示次数，CVR = 转化数/点击量
        impressions = int(m.get("impressions") or 0)
        clicks = int(m.get("clicks") or 0)
        conversion = int(m.get("conversion") or 0)
        ctr = round(clicks / impressions, 4) if impressions else 0
        cvr = round(conversion / clicks, 4) if clicks else 0
        out.append([
            aid,
            info.get("name", ""),
            info.get("timezone", "Etc/GMT+8"),
            date_str,
            info.get("currency", "USD"),
            round(spend, 2),
            round(float(m.get("cpc") or 0), 2),
            round(float(m.get("cpm") or 0), 2),
            impressions,
            clicks,
            ctr,
            conversion,
            round(float(m.get("cost_per_conversion") or 0), 2),
            cvr,
            int(m.get("real_time_conversion") or 0),
            round(float(m.get("real_time_cost_per_conversion") or 0), 2),
            round(float(m.get("real_time_conversion_rate") or 0), 4),
            int(m.get("reach") or 0),
            info.get("account_type", "广告管理平台"),
            int(m.get("skan_conversion") or 0),
            round(float(m.get("skan_cost_per_conversion") or 0), 2),
            round(float(m.get("skan_conversion_rate") or 0), 4),
            0,  # 总支付完成价值 (站内) 暂填 0
        ])
    return out


def existing_pairs(feishu, ss_token, max_rows=500):
    """读取 A2:D{max_rows}，返回已有 (advertiser_id, date_str) 集合。"""
    values = feishu.read_range(ss_token, FEISHU_VSA_SHEET_ID,
                               f"A2:D{max_rows + 1}")
    pairs = set()
    for row in values:
        if not row or len(row) < 4:
            continue
        aid = _str_id(row[0])
        cell_date = parse_sheet_date(row[3])
        if cell_date is None:
            continue
        date_str = format_date_for_sheet(cell_date.isoformat())
        if aid and aid.isdigit():
            pairs.add((aid, date_str))
    log(f"表中已有 {len(pairs)} 条 (账户, 日期) 记录")
    return pairs


def clean_leading_blank_rows(feishu, ss_token):
    """清理顶部连续空白行（失败运行遗留）。"""
    probe = feishu.read_range(ss_token, FEISHU_VSA_SHEET_ID, "A2:W30")
    blank = 0
    for row in probe:
        if not row or all(v in (None, "") for v in row):
            blank += 1
        else:
            break
    if blank:
        feishu.delete_rows(ss_token, FEISHU_VSA_SHEET_ID, blank)
        log(f"已清理 {blank} 行上次遗留的空白行")


def delete_existing_dates(feishu, ss_token, start_date_str, end_date_str):
    """删除 VSA 表中日期在 [start_date_str, end_date_str] 范围内的已有行。

    用于修正历史错误数据后重新回填。
    """
    start_date = _parse_iso_date(start_date_str)
    end_date = _parse_iso_date(end_date_str)
    values = feishu.read_range(ss_token, FEISHU_VSA_SHEET_ID, "A2:D500")
    rows_to_delete = []
    for idx, row in enumerate(values, start=2):  # 表格第 2 行起
        if not row or len(row) < 4:
            continue
        cell_date = parse_sheet_date(row[3])
        if cell_date is None:
            continue
        if start_date <= cell_date <= end_date:
            rows_to_delete.append(idx)
    if not rows_to_delete:
        return 0
    # 从后往前删，避免行号偏移
    deleted = 0
    for row_idx in sorted(rows_to_delete, reverse=True):
        try:
            feishu.delete_rows(ss_token, FEISHU_VSA_SHEET_ID,
                               count=1, start_index=row_idx)
            deleted += 1
        except Exception as e:
            log(f"[warn] 删除第 {row_idx} 行失败: {e}")
    log(f"已删除 {deleted} 行旧数据（日期范围 {start_date_str}~{end_date_str}）")
    return deleted


def main():
    access_token, token_source = resolve_tiktok_access_token()
    feishu_app_id = os.environ.get("FEISHU_APP_ID", "")
    feishu_app_secret = os.environ.get("FEISHU_APP_SECRET", "")
    webhook = os.environ.get("FEISHU_WEBHOOK", "")
    start_date = os.environ.get("START_DATE", "2026-08-17")
    end_date = os.environ.get("END_DATE", "2026-08-30")
    include_zero = os.environ.get("INCLUDE_ZERO_SPEND", "0") == "1"
    overwrite_dates = os.environ.get("OVERWRITE_DATES", "")

    log(f"VSA 导出日期范围: {start_date} ~ {end_date}")

    if not access_token:
        log("缺少可用的 TikTok access_token（Worker 与 TIKTOK_ACCESS_TOKEN 均不可用）")
        sys.exit(1)
    log(f"TikTok token 来源: {token_source}")
    if not (feishu_app_id and feishu_app_secret):
        log("缺少 FEISHU_APP_ID / FEISHU_APP_SECRET")
        sys.exit(1)

    # 1. 初始化 FeishuClient（应用身份，token 自动获取/续期）
    feishu = FeishuClient(feishu_app_id, feishu_app_secret)
    ss_token = feishu.spreadsheet_token(FEISHU_WIKI_TOKEN)

    # 1.5 若指定 OVERWRITE_DATES=2026-08-17~2026-08-31，先删除该范围旧数据
    if overwrite_dates and "~" in overwrite_dates:
        try:
            ds, de = overwrite_dates.split("~", 1)
            delete_existing_dates(feishu, ss_token, ds.strip(), de.strip())
        except Exception as e:
            log(f"[warn] OVERWRITE_DATES 解析失败: {e}")

    # 2. 读取账户 ID 列表
    ids_env = os.environ.get("ADVERTISER_IDS", "")
    if ids_env:
        advertiser_ids = [v.strip() for v in ids_env.split(",") if v.strip().isdigit()]
    elif os.path.exists("/tmp/tiktok_advertisers.json"):
        with open("/tmp/tiktok_advertisers.json", encoding="utf-8") as f:
            advertiser_ids = json.load(f)
    else:
        advertiser_ids = read_advertiser_ids(feishu, ss_token)

    if not advertiser_ids:
        log("VSA 表中没有可用账户 ID，跳过")
        notify(webhook, f"[VSA导出] {start_date}~{end_date} 无账户 ID")
        return

    # 3. 拉账户元数据
    info_map = load_advertiser_info(access_token, advertiser_ids)

    # 4. 拉所有账户的 VSA 数据
    all_rows = []
    failed, empty, ok = [], [], []
    for aid in advertiser_ids:
        name = info_map.get(aid, {}).get("name", "?")
        rows, err = fetch_vsa_for_advertiser(access_token, aid,
                                             start_date, end_date)
        if err:
            failed.append((aid, name, err))
            log(f"  [失败] {aid} ({name}): {err}")
        elif not rows:
            empty.append((aid, name))
            log(f"  [无数据] {aid} ({name}): API 成功但 0 行")
        else:
            spend_sum = sum(float((r.get("metrics") or {}).get("spend") or 0)
                            for r in rows)
            ok.append((aid, name))
            log(f"  [成功] {aid} ({name}): {len(rows)} 行, spend合计 {spend_sum:.2f}")
            all_rows.extend(rows)
        time.sleep(0.3)
    log(f"汇总: {len(all_rows)} 行（成功 {len(ok)} / 无数据 {len(empty)} / "
        f"失败 {len(failed)} 个账户）")

    # 5. 转换为 23 列（默认过滤 spend=0）
    table_rows = rows_to_vsa_table_rows(all_rows, info_map,
                                         include_zero_spend=include_zero)
    log(f"转换后 {len(table_rows)} 条数据行（include_zero_spend={include_zero}）")

    if not table_rows:
        log("无数据可写入")
        notify(webhook, f"[VSA导出] {start_date}~{end_date} 无数据，跳过写入")
        return

    # 6. 去重：按 (账户 ID, 日期) 跳过已存在
    pairs = existing_pairs(feishu, ss_token)
    new_rows = []
    skipped = 0
    for row in table_rows:
        key = (row[0], row[3])
        if key in pairs:
            skipped += 1
            continue
        new_rows.append(row)
    log(f"去重后待写入: {len(new_rows)} 条（已跳过 {skipped} 条已存在）")

    if not new_rows:
        log("全部 (账户, 日期) 已在表格中，跳过写入")
        notify(webhook, f"[VSA导出] {start_date}~{end_date} 无新增")
        return

    # 7. 排序：日期降序，账户名升序
    new_rows.sort(key=lambda x: (-parse_sheet_date(x[3]).toordinal(), x[1]))

    # 8. 清理 + 插入 + 写入
    clean_leading_blank_rows(feishu, ss_token)
    n = len(new_rows)
    feishu.insert_rows(ss_token, FEISHU_VSA_SHEET_ID, n)
    log(f"插入 {n} 行 → A2:W{n + 1}")
    feishu.write_values(ss_token, FEISHU_VSA_SHEET_ID,
                        f"A2:W{n + 1}", new_rows)
    log(f"已写入 {n} 条 VSA 数据")

    # 9. 字号 12
    feishu.apply_styles(ss_token, [(
        [f"{FEISHU_VSA_SHEET_ID}!A2:W{n + 1}"],
        {"font": {"fontSize": "12pt/1.5"}},
    )])
    log("已设置字号 12")

    # 10. 回读验证
    check = feishu.read_range(ss_token, FEISHU_VSA_SHEET_ID, f"A2:W{n + 1}")
    log(f"回读验证: {len(check)} 行（前 2 行预览）")
    for row in check[:2]:
        log(f"  {row[:8]}")

    fail_detail = "; ".join(f"{name}: {err}" for _, name, err in failed[:5])
    notify(webhook,
           f"[VSA导出] {start_date}~{end_date} 完成\n"
           f"写入 {n} 条（跳过 {skipped} 条已存在）\n"
           f"成功 {len(ok)} / 无数据 {len(empty)} / 失败 {len(failed)} 个账户\n"
           + (f"失败明细: {fail_detail}" if failed else ""))


if __name__ == "__main__":
    main()
