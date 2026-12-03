#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WorkBuddy 每日自动签到（青龙版）

与 GitHub Actions 版的区别：
  * 不使用 openssl 加解密，token 状态直接存 JSON（wb_state.json）
  * 首次 refreshToken 从环境变量 WB_REFRESH_TOKEN 读取，之后脚本自己续期并写回
  * 不依赖 GITHUB_STEP_SUMMARY 等 CI 环境变量
  * 签到结果推送到微信（Server酱），按天去重

环境变量（全部在青龙面板「环境变量」里配，本文件不含任何密钥）：
  WB_REFRESH_TOKEN   首次引导用的 refreshToken（只有 state 缺失时才用）
  SCT_SENDKEY        Server酱 SendKey
  DINGTALK_TOKEN     钉钉机器人 AccessToken
  DINGTALK_SECRET    钉钉机器人 加签密钥
  WB_STATE_DIR       可选，state 落盘目录，默认自动判定

用法：
  python3 wb_checkin.py              # 签到
  python3 wb_checkin.py --remind     # 只发早晚提醒，不签到
  python3 wb_checkin.py --status     # 只查状态并打印，不签到不推送
"""
import json
import base64
import hashlib
import hmac
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))


def _pick_state_dir():
    """state 落盘目录。

    青龙 `ql repo` 会把脚本拉进 /ql/scripts/<作者>_<仓库>/ 子目录，
    而历史 state 仍在 /ql/scripts 根目录。优先复用根目录那份，
    免得丢掉已经轮换过的 token 链。本机调试没有 /ql/scripts 时退回脚本目录。
    """
    env = (os.environ.get("WB_STATE_DIR") or "").strip()
    if env:
        return env
    root = "/ql/scripts"
    if os.path.isdir(root) and os.path.abspath(HERE) != os.path.abspath(root):
        if os.path.exists(os.path.join(root, "wb_state.json")):
            return root
    return HERE


STATE_DIR = _pick_state_dir()
STATE_FILE = os.path.join(STATE_DIR, "wb_state.json")
NOTE_FILE = os.path.join(STATE_DIR, "wb_notify.json")

AUTH_BASE = "https://www.workbuddy.cn"
API_BASE = "https://copilot.tencent.com/v2"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36")
SCT_API = "https://sctapi.ftqq.com/%s.send"
TITLE_MAX = 32

REFRESH_AHEAD_DAYS = 7

# ⚠️ 本文件由青龙 `ql repo` 每天从 GitHub 自动拉取覆盖，因此**不放任何密钥**。
# 全部敏感值从青龙「环境变量」读取（环境变量优先级最高）：
#   WB_REFRESH_TOKEN / SCT_SENDKEY / DINGTALK_TOKEN / DINGTALK_SECRET
BOOT_REFRESH_TOKEN = ""
SCT_SENDKEY = ""
DT_TOKEN = ""
DT_SECRET = ""


def env_or(key, fallback):
    v = (os.environ.get(key) or "").strip()
    return v if v else fallback


def log(msg=""):
    print(msg, flush=True)


class CheckinError(Exception):
    """业务失败。外层捕获后仍会推送一条告警到微信，避免静默漏签。"""


def die(msg, code=1):
    log("[FAIL] " + msg)
    raise CheckinError(msg)


# ---------------------------------------------------------------- 状态文件
def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                obj = json.load(f)
            if isinstance(obj, dict):
                return obj
        except Exception as e:
            log("[!] state 文件解析失败，将重新初始化：%r" % e)
    boot = env_or("WB_REFRESH_TOKEN", BOOT_REFRESH_TOKEN)
    if not boot:
        die("缺少 state 文件，且未配置 WB_REFRESH_TOKEN（环境变量或脚本常量）")
    log("[i] 首次运行，使用 WB_REFRESH_TOKEN 初始化状态")
    return {"refreshToken": boot, "accessToken": "", "expiresAt": 0,
            "tokenType": "Bearer"}


def save_state(state):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_FILE)
    try:
        os.chmod(STATE_FILE, 0o600)
    except Exception:
        pass


# ---------------------------------------------------------------- HTTP
def _headers(token=None):
    h = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Accept-Language": "zh-CN",
        "User-Agent": UA,
        "Origin": "https://www.codebuddy.cn",
        "Referer": "https://www.codebuddy.cn/",
    }
    if token:
        h["Authorization"] = "Bearer " + token
    return h


def _post(url, headers, body=b"{}"):
    req = urllib.request.Request(url, data=body, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read().decode("utf-8", "ignore"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "ignore")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"code": -1, "msg": raw[:300]}
    except Exception as e:
        return -1, {"code": -1, "msg": repr(e)}


def refresh_token(refresh):
    h = _headers()
    h["X-Refresh-Token"] = refresh
    h["X-Auth-Refresh-Source"] = "plugin"
    h["X-Domain"] = "www.workbuddy.cn"
    st, body = _post(AUTH_BASE + "/v2/plugin/auth/token/refresh", h)
    data = body.get("data") if isinstance(body, dict) else None
    if isinstance(data, dict) and isinstance(data.get("data"), dict):
        data = data["data"]
    if st != 200 or not isinstance(data, dict) or not data.get("accessToken"):
        die("刷新 token 失败（HTTP %s）：%s" % (st, str(body)[:300]))
    return data


def api(path, token):
    return _post(API_BASE + path, _headers(token))


def ensure_access(state):
    """保证手里有一个可用的 accessToken，必要时续期。返回 (access, rotated)"""
    access = state.get("accessToken") or ""
    refresh = state.get("refreshToken") or ""
    if not refresh:
        die("state 里没有 refreshToken，请在环境变量 WB_REFRESH_TOKEN 填入新的")
    now_ms = int(time.time() * 1000)
    expires_at = int(state.get("expiresAt") or 0)
    left_days = (expires_at - now_ms) / 86400000.0 if (expires_at and access) else -1
    rotated = False
    if left_days < REFRESH_AHEAD_DAYS:
        log("[1/3] accessToken 剩余 %.1f 天，执行续期" % left_days)
        new = refresh_token(refresh)
        access = new["accessToken"]
        state["accessToken"] = access
        state["refreshToken"] = new.get("refreshToken") or refresh
        state["expiresAt"] = now_ms + int(new.get("expiresIn") or 2419200) * 1000
        state["tokenType"] = new.get("tokenType") or "Bearer"
        rotated = True
        log("      新 accessToken 有效期 %.1f 天" % (int(new.get("expiresIn") or 0) / 86400.0))
    else:
        log("[1/3] accessToken 仍有效（剩余 %.1f 天），跳过续期" % left_days)
    return access, rotated


def fetch_status(state):
    """查签到状态，token 被拒时强制续期一次。返回 (data, rotated)"""
    access, rotated = ensure_access(state)
    st, body = api("/billing/meter/checkin-activity-status", access)
    if st in (401, 403):
        log("[2/3] token 被拒（HTTP %s），强制续期后重试" % st)
        new = refresh_token(state["refreshToken"])
        access = new["accessToken"]
        state["accessToken"] = access
        state["refreshToken"] = new.get("refreshToken") or state["refreshToken"]
        state["expiresAt"] = int(time.time() * 1000) + int(new.get("expiresIn") or 2419200) * 1000
        rotated = True
        st, body = api("/billing/meter/checkin-activity-status", access)
    if st != 200 or (isinstance(body, dict) and body.get("code") != 0):
        die("查询签到状态失败（HTTP %s）：%s" % (st, str(body)[:300]))
    d = body.get("data") or {}
    log("[2/3] 活动：%s · 连续 %s 天 · 累计 %s 积分 · 今日已签：%s"
        % (d.get("activity_name"), d.get("streak_days"),
           d.get("total_credits"), "是" if d.get("today_checked_in") else "否"))
    return d, access, rotated


# ---------------------------------------------------------------- 微信通知
def bj_now():
    return time.gmtime(time.time() + 8 * 3600)


def _bj_str(fmt):
    g = bj_now()
    return time.strftime(fmt, g)


def load_note():
    try:
        with open(NOTE_FILE, "r", encoding="utf-8") as f:
            obj = json.load(f)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def save_note(note):
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(NOTE_FILE, "w", encoding="utf-8") as f:
        json.dump(note, f, ensure_ascii=False, indent=1)


def push_wechat(title, desp):
    key = env_or("SCT_SENDKEY", SCT_SENDKEY)
    if not key:
        log("[!] 未配置 SCT_SENDKEY，跳过微信通知")
        return False
    data = urllib.parse.urlencode(
        {"title": title[:TITLE_MAX], "desp": desp}).encode("utf-8")
    req = urllib.request.Request(
        SCT_API % key, data=data, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    body = ""
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            body = r.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        # Server酱 把业务错误也放在 HTTP 400 + 响应体里，必须读 body 才能分辨
        body = e.read().decode("utf-8", "ignore")
        try:
            obj = json.loads(body)
        except Exception:
            obj = {}
        if str(obj.get("code")) == "40001":
            log("[!] 微信通知今日额度已用完（免费 5 条/天，次日 0 点重置），本条改走钉钉")
        else:
            log("[!] 微信通知发送失败：HTTP %s %s" % (e.code, (obj or body[:150])))
        return False
    except Exception as e:
        log("[!] 微信通知发送失败：%s" % e)
        return False
    try:
        obj = json.loads(body)
    except Exception:
        obj = {}
    if obj.get("code") != 0:
        log("[!] 微信通知被拒：%s" % (obj or body[:150]))
        return False
    log("[i] 微信通知已发送（pushid=%s）" % (obj.get("data") or {}).get("pushid"))
    return True


def push_dingtalk(title, desp):
    """钉钉群机器人（加签模式）。无每日条数限制，作为主力通道。"""
    token = env_or("DINGTALK_TOKEN", DT_TOKEN)
    secret = env_or("DINGTALK_SECRET", DT_SECRET)
    if not token:
        log("[!] 未配置钉钉机器人，跳过")
        return False
    url = "https://oapi.dingtalk.com/robot/send?access_token=" + token
    if secret:
        ts = str(int(time.time() * 1000))
        sign = base64.b64encode(
            hmac.new(secret.encode(), ("%s\n%s" % (ts, secret)).encode(),
                     hashlib.sha256).digest()).decode()
        url += "&timestamp=%s&sign=%s" % (ts, urllib.parse.quote_plus(sign))
    payload = {
        "msgtype": "markdown",
        # 钉钉群消息只认 markdown 正文里的标题，title 仅用于通知栏
        "markdown": {"title": title[:TITLE_MAX],
                     "text": "### %s\n\n%s" % (title[:TITLE_MAX], desp)},
    }
    req = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            obj = json.loads(r.read().decode("utf-8", "ignore"))
    except Exception as e:
        log("[!] 钉钉推送失败：%s" % e)
        return False
    if obj.get("errcode") != 0:
        log("[!] 钉钉推送被拒：%s" % obj)
        return False
    log("[i] 钉钉已发送：%s" % title[:24])
    return True


def push_all(title, desp):
    """双通道推送：钉钉（无额度）+ Server酱（进微信）。任一成功即视为成功。"""
    dt = push_dingtalk(title, desp)
    wx = push_wechat(title, desp)
    if not dt and not wx:
        log("[!] 两个通道都失败")
    return dt or wx


def notify_result(note, ok, result=None, data=None, reason=""):
    today = _bj_str("%Y-%m-%d")
    clock = _bj_str("%H:%M")
    if note.get("date") != today:
        note.clear()
        note.update({"date": today, "ok": False, "fail": False})

    if ok:
        if note.get("ok"):
            log("[i] 今天已推过签到结果，不再重复通知")
            return
        d = data or {}
        streak = d.get("streak_days") or 0
        total = d.get("total_credits") or 0
        if result == "ok":
            title = "签到成功 · 连续%d天" % streak
            desp = ("- 今日已领取：**+100 积分**\n"
                    "- 连续签到：**%d 天**\n"
                    "- 本季累计：**%d 积分**\n"
                    "- 时间：%s\n" % (streak, total, clock))
        else:
            title = "今日已签到 · 连续%d天" % streak
            desp = ("- 本次是兜底运行，今天更早时已签到，无需操作\n"
                    "- 连续签到：**%d 天**\n"
                    "- 本季累计：**%d 积分**\n"
                    "- 时间：%s\n" % (streak, total, clock))
        if push_all(title, desp):
            note["ok"] = True
    else:
        if note.get("fail"):
            log("[i] 今天已推过失败告警，不再重复通知")
            return
        title = "签到失败 · 需要处理"
        desp = ("- 时间：%s\n"
                "- 原因：%s\n\n"
                "> 今天可能没签上，建议看一眼青龙容器里的签到日志。\n"
                % (clock, reason or "未知"))
        if push_all(title, desp):
            note["fail"] = True


# ---------------------------------------------------------------- 业务
def do_checkin():
    state = load_state()
    note = load_note()
    rotated = False
    d = {}
    try:
        d, access, rotated = fetch_status(state)
        if d.get("today_checked_in"):
            log("[3/3] 今天已经签过了，无需操作")
            result = "already"
        else:
            st2, b2 = api("/billing/meter/daily-checkin", access)
            msg = str((b2 or {}).get("msg", ""))
            code2 = (b2 or {}).get("code")
            if (st2 == 200 and code2 == 0) or "已签到" in msg:
                log("[3/3] 签到成功：%s  %s" % (msg or "OK", b2.get("data") or ""))
                result = "ok"
            else:
                die("签到失败（HTTP %s）：%s" % (st2, msg or str(b2)[:300]))
            st3, b3 = api("/billing/meter/checkin-activity-status", access)
            d3 = (b3.get("data") or {}) if st3 == 200 else {}
            if d3.get("today_checked_in"):
                log("      复查通过：今日已签到，连续 %s 天" % d3.get("streak_days"))
                d = d3
            else:
                die("复查未通过，今日状态仍为未签到")
    except CheckinError as e:
        notify_result(note, ok=False, reason=str(e))
        save_note(note)
        return 1
    except Exception as e:
        notify_result(note, ok=False, reason=repr(e))
        save_note(note)
        raise
    # 续期过就先落盘，避免后面推送失败导致新 token 丢失
    if rotated:
        save_state(state)
        log("[i] 新 token 已写回 %s" % STATE_FILE)
    else:
        log("[i] token 未变动")
    notify_result(note, ok=True, result=result, data=d)
    save_note(note)
    return 0


def do_remind():
    """早晚提醒：查状态后推一条，签到是否成功不影响提醒本身"""
    evening = bj_now().tm_hour >= 12
    head = "晚上" if evening else "早上"
    clock = _bj_str("%H:%M")

    d = {}
    try:
        state = load_state()
        d, _access, rotated = fetch_status(state)
        if rotated:
            save_state(state)
    except Exception as e:
        log("[!] 查状态失败（不影响提醒）：%s" % e)

    streak = d.get("streak_days") or 0
    total = d.get("total_credits") or 0
    signed = bool(d.get("today_checked_in"))

    if evening:
        tail = ("今天还没签到，记得去领一下 👉 https://www.codebuddy.cn"
                if d and not signed else "今天已签到，明天见")
    else:
        tail = ("今天还没签到，云端会在稍后自动领取；记得在 WorkBuddy 里发一次对话"
                if not signed else
                "今天已签到；记得在 WorkBuddy 里发一次对话，完成活跃地图")

    title = "%s · WorkBuddy" % head
    desp = "- 时间：%s\n" % clock
    if d:
        desp += ("- 今日签到：**%s**\n- 连续签到：**%d 天**\n- 本季累计：**%d 积分**\n"
                 % ("已签" if signed else "未签", streak, total))
    else:
        desp += "- 签到状态：查询失败（不影响提醒）\n"
    desp += "\n> %s\n" % tail

    ok = push_all(title, desp)
    log("[%s] 提醒%s" % ("ok" if ok else "!", "已发送" if ok else "发送失败"))
    return 0 if ok else 1


def do_status():
    state = load_state()
    d, _access, rotated = fetch_status(state)
    if rotated:
        save_state(state)
    log(json.dumps(d, ensure_ascii=False, indent=1))
    return 0


def main():
    argv = [a for a in sys.argv[1:] if a.strip()]
    if "--remind" in argv:
        return do_remind()
    if "--status" in argv:
        return do_status()
    return do_checkin()


if __name__ == "__main__":
    sys.exit(main())
