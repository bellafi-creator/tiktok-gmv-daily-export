# TikTok GMV 每日云端导出

每天北京时间 **16:01** 由 GitHub Actions 自动执行（电脑关机不影响）：
拉取美区+墨区前一天的 GMV Max 数据（在投且有消耗的链接）→ 写入飞书表格「GMVMAX后台数据」顶部 → 飞书机器人通知结果。

## 工作原理

```
GitHub Actions (cron UTC 08:01 = 北京 16:01)
    │
    ├─ 1. TikTok Marketing API：拉取两账户 campaign 维度报表
    │      （美区 7493492086189113361 / 墨区 7650062062028439570）
    │      仅保留在投 ENABLE 且 cost>0 的链接，net_cost 用 API 实际净值
    │
    ├─ 2. 飞书 OpenAPI（应用身份 tenant_access_token）：
    │      wiki 节点 → spreadsheet token → 查重（Date 列 K）→ 插入行 → 写入 A2:K
    │      → 回读验证行数
    │      应用身份不绑定任何个人飞书账号，离职/账号撤销不影响运行
    │
    ├─ 3. token 自动续期：tenant_access_token 每次运行自动获取/续期，
    │      无需 user token，也无需回写 GitHub Secrets
    │
    └─ 4. 结果通知：成功/失败均推送到飞书自定义机器人 webhook
```

## Secrets（仓库 → Settings → Secrets and variables → Actions）

| 名称 | 说明 |
|---|---|
| `TIKTOK_ACCESS_TOKEN` | 兜底 TikTok access token（Marketing API 广告主授权 token 长期有效；配了 Worker 后仅在 Worker 不可用时生效） |
| `TT_TOKEN_URL` | 托管 Worker 根地址，如 `https://xxx.workers.dev` |
| `TT_TOKEN_KEY` | 与 Worker `WORKER_KEY` 相同，用于 `/token?key=` 鉴权 |
| `FEISHU_APP_ID` | 飞书自建应用 App ID（`cli_` 开头，建议新建归接手人所有） |
| `FEISHU_APP_SECRET` | 飞书自建应用 App Secret |
| `FEISHU_WEBHOOK` | 飞书自定义机器人 webhook（通知用） |
| `GH_PAT` | GitHub 个人访问令牌（repo+workflow，仅第二档兜底闸门查询运行记录用） |

> 飞书侧前提：把该自建应用加为「GMVMAX数据」知识库的**协作者**并开通
> sheets / wiki 读写权限，应用身份才有权限写表格（见迁移清单）。

## 手动触发（任意时间补跑）

- GitHub 网页 → Actions → **Daily GMV Export** → Run workflow
  - `date`：导出日期 `YYYY-MM-DD`（留空 = 昨天）
  - `dry_run`：`true` 只拉取不写入
- 或命令行：`gh workflow run "Daily GMV Export" -f date=2026-08-20`

## 日常维护

**TikTok token（已接入 03/02 共用的 Cloudflare Worker）**

三个脚本都优先从 `TT_TOKEN_URL + TT_TOKEN_KEY` 拉取最新 token，失败才回退到
`TIKTOK_ACCESS_TOKEN` Secret。因此重新授权时**不用改 GitHub Secret**：

1. 浏览器打开 `https://<Worker域名>/login`
2. 用有广告账户权限的 TikTok 账号登录同意
3. Worker 自动加密替换 token，下一次定时任务自动用新 token

**当前应用已过审，走的是 Marketing API 广告主授权**，这种 token 长期有效、不会 24h 过期，
也没有 `refresh_token` 这个概念——所以正常情况下第 1~3 步都不用做，是真正的完全自动化。
只有在广告主于 TikTok 后台撤销了应用授权（token 失效）时，才需要走一次上面的 `/login` 重新授权。

飞书侧已改为应用身份，token 每次自动获取，**无需手动维护**。

## 防重复 / 防延迟

- 防重复：写表前读 Date 列（K）比对，同一日期只写一次
- 防延迟：数据未就绪自动等 5 分钟重试，最多 3 次（16:01 → 16:06 → 16:11）
- 告警：拉取/写入失败时飞书 webhook 通知
- keepalive：定时任务每次运行生成空提交，防止 60 天无活动被 GitHub 停用

## 结构

- `cloud_export.py` — 主脚本（自包含，只依赖 requests）
- `.github/workflows/daily-export.yml` — 定时任务 + 手动触发 + token 回写
