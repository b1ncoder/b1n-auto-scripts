# WorkBuddy 自动签到 / 提醒（青龙版）

WorkBuddy 客户端每日签到领积分，并把「记得去提问」这件事变成定时消息推到微信 / 钉钉。

> 由 `b1ncoder/wb-checkin` 迁移而来。本目录是**唯一源**，青龙每天自动从 GitHub 拉取。

## 文件

| 文件 | 作用 |
|---|---|
| `wb_checkin.py` | 全部实现：token 续期、查签到状态、签到、推送、按天去重 |
| `wb_remind.py` | 早晚提醒入口，只做转发（独立文件才能让青龙把两个任务的日志分开） |

运行时产生的状态**不在本仓库**：

- `/ql/scripts/wb_state.json` — accessToken / refreshToken / 到期时间
- `/ql/scripts/wb_notify.json` — 当日通知去重标记

脚本会优先复用 `/ql/scripts/wb_state.json`；没有时才用环境变量里的引导 token。

## ⚠️ 本目录不含任何密钥

所有敏感值走青龙面板 **环境变量**：

| 名称 | 说明 |
|---|---|
| `WB_REFRESH_TOKEN` | 引导用 refreshToken（只有 state 缺失时才用到） |
| `SCT_SENDKEY` | Server酱 SendKey（微信推送，免费 5 条/天） |
| `DINGTALK_TOKEN` | 钉钉机器人 AccessToken |
| `DINGTALK_SECRET` | 钉钉机器人 加签密钥 |

**原因**：`ql repo` 每天会用仓库里的版本覆盖脚本文件。如果密钥写在代码里，第二天就会被冲掉，签到静默失效。

## 青龙部署

面板 → 定时任务 → 新建：

```
名称：拉取 WorkBuddy 脚本
命令：ql repo https://github.com/b1ncoder/b1n-auto-scripts.git "^workbuddy/" "" "" "main"
定时：5 6 * * *
```

拉取后脚本落在 `/ql/scripts/b1ncoder_b1n-auto-scripts/`（`ql repo` 会拍平子目录）。

再建两条任务：

```
WorkBuddy 签到     task b1ncoder_b1n-auto-scripts/wb_checkin.py     19 8,11,14 * * *
WorkBuddy 早晚提醒  task b1ncoder_b1n-auto-scripts/wb_remind.py      7 9,21 * * *
```

## 为什么是这三个时间点

WorkBuddy 的签到与「每日提问」任务在早上重置。`8/11/14` 三次是为了：第一次正常签、第二次补漏、第三次兜底，且避开 Server酱 5 条/天的额度。

## 手动运行

```
task b1ncoder_b1n-auto-scripts/wb_checkin.py
task b1ncoder_b1n-auto-scripts/wb_checkin.py --remind     # 只发提醒
task b1ncoder_b1n-auto-scripts/wb_checkin.py --status     # 只查状态，不签到不推送
```

## 历史

早期走 GitHub Actions `schedule`，本仓库与多个同类项目实测均不触发（GitHub 侧问题），遂迁青龙。仓库里的 `.github/workflows` 仅占位，未启用。
