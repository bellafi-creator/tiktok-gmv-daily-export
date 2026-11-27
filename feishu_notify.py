#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一飞书通知模块（应用机器人身份 → 群B）。

所有云端脚本的通知统一由自建应用机器人 cli_aaff1ca1e3b99bc6 发送，
目标群固定为「其余消息群」oc_42671541d49f59c21fbf5a387dea3d9f。
群ID 可用环境变量 FEISHU_NOTIFY_CHAT_ID 覆盖，便于以后换群不改代码。

发送优先级：
  1. 应用机器人 API（FEISHU_APP_ID / FEISHU_APP_SECRET + chat_id）—— 统一身份，推荐
  2. 旧自定义机器人 webhook（调用方传入 webhook）—— 兜底，防止断通知
失败不抛异常，只打印告警，避免拖垮主流程。
"""
import os
import json
import urllib.request

# 群B：脚本提取 / 余额通知 / 导出通知统一发这里
DEFAULT_CHAT_ID = "oc_42671541d49f59c21fbf5a387dea3d9f"
FEISHU_BASE = "https://open.feishu.cn"


def _tenant_token(app_id, app_secret):
    body = json.dumps({"app_id": app_id, "app_secret": app_secret}).encode("utf-8")
    req = urllib.request.Request(
        f"{FEISHU_BASE}/open-apis/auth/v3/tenant_access_token/internal",
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": "feishu-notify/1.0"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        d = json.loads(r.read().decode("utf-8"))
    if d.get("code") != 0:
        raise RuntimeError(f"tenant_access_token failed: {d.get('code')} {d.get('msg')}")
    return d["tenant_access_token"]


def _send_bot(token, chat_id, text):
    body = json.dumps({
        "receive_id": chat_id,
        "msg_type": "text",
        "content": json.dumps({"text": text}, ensure_ascii=False),
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{FEISHU_BASE}/open-apis/im/v1/messages?receive_id_type=chat_id",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "feishu-notify/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        d = json.loads(r.read().decode("utf-8"))
    if d.get("code") != 0:
        raise RuntimeError(f"im send failed: {d.get('code')} {d.get('msg')}")
    return True


def _send_webhook(webhook, text):
    body = json.dumps({"msg_type": "text", "content": {"text": text}},
                      ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        webhook,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": "feishu-notify/1.0"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        r.read()
    return True


def notify(text, webhook=None, log=print):
    """统一发送通知。优先应用机器人 → 群B；失败回退 webhook。返回 True/False。"""
    app_id = os.environ.get("FEISHU_APP_ID", "")
    app_secret = os.environ.get("FEISHU_APP_SECRET", "")
    chat_id = os.environ.get("FEISHU_NOTIFY_CHAT_ID", "") or DEFAULT_CHAT_ID

    if app_id and app_secret and chat_id:
        try:
            token = _tenant_token(app_id, app_secret)
            _send_bot(token, chat_id, text)
            return True
        except Exception as e:
            log(f"[warn] 应用机器人通知失败，尝试 webhook 兜底: {e}")

    if webhook:
        try:
            _send_webhook(webhook, text)
            return True
        except Exception as e:
            log(f"[warn] webhook 通知发送失败: {e}")
    return False
