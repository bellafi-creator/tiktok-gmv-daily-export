#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TikTok access_token 统一解析（与 03 项目共用同一套托管 Worker）。

优先级：
  1) TT_TOKEN_URL + TT_TOKEN_KEY  ->  Cloudflare Worker /token（token 由 Worker 加密托管，
     失效后可经 Worker 的 /callback 重新 OAuth 写入，GitHub Secrets 不用改）
  2) TIKTOK_ACCESS_TOKEN         ->  旧静态 Secret 兜底（约 24h 过期，仅用于过渡）

环境变量：
  TT_TOKEN_URL         Worker 根地址或完整 /token 地址
  TT_TOKEN_KEY         Worker 的 WORKER_KEY，用作 ?key= 查询参数
  TIKTOK_ACCESS_TOKEN  兜底 access_token
"""
import json
import os
import urllib.parse
import urllib.request


def _log(msg):
    print("[tiktok-token] " + str(msg), flush=True)


def _fetch_from_worker(timeout=20):
    base = os.environ.get("TT_TOKEN_URL", "").strip()
    key = os.environ.get("TT_TOKEN_KEY", "").strip()
    if not base or not key:
        return ""

    url = base.rstrip("/")
    if not url.endswith("/token"):
        url += "/token"
    sep = "&" if "?" in url else "?"
    url = f"{url}{sep}key={urllib.parse.quote(key, safe='')}"

    try:
        # Cloudflare 会拦截默认 Python-urllib UA（返回 403），必须带正常 UA。
        req = urllib.request.Request(url, headers={"User-Agent": "tiktok-token-client/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            payload = json.loads(r.read().decode("utf-8"))
        token = payload.get("token", "")
        if token:
            _log("已从托管 Worker 获取 access_token")
            return token
        _log("Worker 未返回 token（" + ",".join(sorted(payload.keys())) + "），尝试兜底")
    except Exception as e:
        _log("从托管 Worker 获取 token 失败：" + str(e)[:200] + "，尝试兜底")
    return ""


def resolve_tiktok_access_token():
    """返回 (access_token, source)，source 为 worker / secret / 空字符串。"""
    token = _fetch_from_worker()
    if token:
        return token, "worker"

    token = os.environ.get("TIKTOK_ACCESS_TOKEN", "").strip()
    if token:
        _log("使用 TIKTOK_ACCESS_TOKEN Secret 兜底")
        return token, "secret"

    return "", ""
