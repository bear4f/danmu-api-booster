#!/usr/bin/env python3
"""定时刷新"最近在看的剧"的剧集列表。

Hills 等播放器记住剧集后只请求 /api/v2/bangumi/{id}，而服务端的剧集列表
是上次搜索时的快照，连载剧更新后不会自动变长；播放器找不到新一集时会用
"上一集 ID + 1" 去拉弹幕，结果拉到别的剧。这里定期按剧名重新搜索一次，
让缓存里的剧集列表保持最新。

由 /etc/cron.d/danmu-booster 每 30 分钟运行一次。
"""
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import boostconf as bc  # noqa: E402

STATE = f"{bc.CACHE}/watching.json"
ANIMES = bc.ANIMES
KEEP_DAYS = 10
API = bc.API_BASE

BANGUMI = re.compile(r"/api/v2/bangumi/(\w+)")


def log(msg):
    print(time.strftime("%F %T"), msg, flush=True)


load_json = bc.load_json
token = bc.token


def keyword_of(title):
    # "云初令(2026)【国产剧】from iqiyi" -> "云初令"
    return re.split(r"\(\d{4}\)|【| from ", title)[0].strip()


def main():
    now = time.time()
    state = load_json(STATE, {})

    # 1. 从反代日志（或容器日志）里收集最近请求过的剧集 ID
    minutes = KEEP_DAYS * 1440 if bc.C["ACCESS_LOG"] else 45
    for ts, path, _, _ in bc.recent_requests(minutes, all_rotated=True):
        m = BANGUMI.search(path)
        if m:
            entry = state.setdefault(m.group(1), {})
            entry["seen"] = max(entry.get("seen", 0), ts.timestamp())

    # 2. 补上剧名，丢掉 KEEP_DAYS 天没看过的
    animes = load_json(ANIMES, [])
    titles = {}
    for a in animes:
        for k in ("animeId", "bangumiId"):
            if a.get(k) is not None:
                titles[str(a[k])] = a.get("animeTitle", "")
    for aid in list(state):
        if now - state[aid].get("seen", 0) > KEEP_DAYS * 86400:
            del state[aid]
        elif titles.get(aid):
            state[aid]["title"] = titles[aid]

    # 3. 按剧名重新搜索（同名只搜一次）
    tok = token()
    keywords = sorted({keyword_of(e["title"]) for e in state.values() if e.get("title")} - {""})
    for kw in keywords:
        url = f"{API}/{tok}/api/v2/search/anime?keyword={urllib.parse.quote(kw)}"
        try:
            with urllib.request.urlopen(url, timeout=180) as r:
                n = len(json.load(r).get("animes", []))
            log(f"refreshed {kw}: {n} results")
        except Exception as e:  # noqa: BLE001 - 单个失败不影响其他剧
            log(f"refresh {kw} failed: {e}")

    with open(STATE, "w") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
