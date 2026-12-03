#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WorkBuddy 早晚提醒（青龙独立入口，日志与签到任务分开）

真正的实现都在 wb_checkin.py 里，这里只做转发，保证：
  * 两个定时任务的日志互不覆盖
  * 青龙的 task 包装能正常捕获输出与退出码
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import wb_checkin  # noqa: E402

# 密钥全部由青龙「环境变量」注入，本文件不放任何明文
wb_checkin.SCT_SENDKEY = wb_checkin.env_or("SCT_SENDKEY", wb_checkin.SCT_SENDKEY)
wb_checkin.DT_TOKEN = wb_checkin.env_or("DINGTALK_TOKEN", wb_checkin.DT_TOKEN)
wb_checkin.DT_SECRET = wb_checkin.env_or("DINGTALK_SECRET", wb_checkin.DT_SECRET)

if __name__ == "__main__":
    sys.exit(wb_checkin.do_remind())
