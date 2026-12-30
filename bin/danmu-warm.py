#!/usr/bin/env python3
"""弹幕预热（每分钟由 cron 运行一次）。

1. 预取后两集（--prefetch，单独 cron，每 5 秒检查一次）：播放器刚请求了某集弹幕，就在后台把同一部剧后两集正片的弹幕拉进缓存，
   这样看下一集时不用再等服务端现场去各平台抓取。
2. 保温搜索：最近 24 小时播放器用过的搜索词 / 自动匹配文件名，在搜索缓存过期后几秒内立刻重搜，
   让搜索缓存几乎一直有效，打开剧集时不用等十几个平台的搜索。
   北京时间 02:00-08:00 不保温，减少对各平台的请求。

只读反代访问日志（或 danmu-api 容器日志），只请求本机的 danmu-api（booster.conf 里的 API_BASE）。
"""
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import boostconf as bc  # noqa: E402

ENV = bc.ENV
STATE = f"{bc.CACHE}/warm-state.json"
PF_STATE = f"{bc.CACHE}/prefetch-state.json"
CONTAINER = bc.CONTAINER

PREFETCH_LOOKBACK_MIN = 3      # 只看最近几分钟的弹幕请求
PREFETCH_TTL_MIN = 100         # 同一集多久内不重复预取（弹幕缓存为 120 分钟）
PREFETCH_AHEAD = 2             # 预取后面几集
PREFETCH_MAX_RUN = 4           # 每轮最多抓几集
PREFETCH_GAP = 3               # 每集之间隔几秒，免得触发平台限流
WARM_KEEP_HOURS = 24           # 多久没用过的搜索就不再保温
QUIET_UTC_HOURS = range(18, 24)  # 北京时间 02:00-08:00


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


token = bc.token


def api(tok, path, data=None, timeout=180):
    return bc.api(tok, path, data, timeout)


def load_state():
    try:
        with open(STATE) as f:
            return json.load(f)
    except Exception:
        return {"prefetched": {}, "keywords": {}, "matches": {}, "last_warm": 0}


def save_state(st):
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, ensure_ascii=False)
    os.replace(tmp, STATE)


def recent_npm_paths(minutes):
    """返回最近 N 分钟播放器的 (时间, 路径)。"""
    return [(ts, path) for ts, path, _, _ in bc.recent_requests(minutes)]


def load_animes():
    with open(bc.ANIMES) as f:
        d = json.load(f)
    return json.loads(d) if isinstance(d, str) else d


EXTRA = re.compile(r"花絮|预告|纯享|彩蛋|幕后|直拍|看点|陪看|片段|番外|特辑|加更|会员|精编|衍生")


def next_episode_ids(tok, comment_id, animes, ahead):
    """同一条目里排在这一集后面的 ahead 集正片（跳过花絮、预告等），用最新剧集列表。"""
    for a in reversed(animes):
        if not any(l.get("id") == comment_id for l in a.get("links", [])):
            continue
        try:
            eps = api(tok, f"/api/v2/bangumi/{a['animeId']}", timeout=60)["bangumi"]["episodes"]
        except Exception:
            continue
        ids = [int(e["episodeId"]) for e in eps]
        if comment_id in ids:
            i = ids.index(comment_id)
            return [int(e["episodeId"]) for e in eps[i + 1:]
                    if not EXTRA.search(e.get("episodeTitle") or "")][:ahead]
    return []


def prefetch(tok, st):
    """播放器刚拉了某集弹幕，就把同一部剧后面 PREFETCH_AHEAD 集的弹幕抓进缓存。"""
    now = time.time()
    st["prefetched"] = {k: v for k, v in st["prefetched"].items() if now - v < 86400}
    st["expanded"] = {k: v for k, v in st.get("expanded", {}).items() if now - v < PREFETCH_TTL_MIN * 60}
    # 抓失败的集（超时、限流）1 分钟、5 分钟后各重试一次；以前失败也记成"已预取"，要等 100 多分钟才会再试
    retry = st.setdefault("prefetch_retry", {})
    for k, (after, n) in sorted(retry.items(), key=lambda x: x[1][0]):
        if after <= now:
            del retry[k]
            prefetch_one(tok, st, int(k), "retry", n)
    seen = []
    for _, path in recent_npm_paths(PREFETCH_LOOKBACK_MIN):
        m = re.search(r"/api/v2/comment/(\d+)", path)
        if m and int(m.group(1)) not in seen:
            seen.append(int(m.group(1)))
    if not seen:
        return
    for cid in seen:  # 播放器自己拉过的集本身就在缓存里
        st["prefetched"].setdefault(str(cid), now)
    animes = load_animes()
    done = 0
    for cid in reversed(seen):  # 最近看的优先
        if str(cid) in st["expanded"]:
            continue  # 这一集的后两集已经安排过
        if done + PREFETCH_AHEAD > PREFETCH_MAX_RUN:
            break  # 本轮够了，剩下的 5 秒后再说
        st["expanded"][str(cid)] = now
        for nxt in next_episode_ids(tok, cid, animes, PREFETCH_AHEAD):
            if now - st["prefetched"].get(str(nxt), 0) < PREFETCH_TTL_MIN * 60:
                continue
            if done:
                time.sleep(PREFETCH_GAP)
            done += 1
            prefetch_one(tok, st, nxt, f"after {cid}")


def prefetch_one(tok, st, cid, why, tries=0):
    st["prefetched"][str(cid)] = time.time()
    t = time.time()
    try:
        d = api(tok, f"/api/v2/comment/{cid}?withRelated=true", timeout=180)
        log(f"prefetched comment {cid} ({why}): {d.get('count')} danmu in {time.time() - t:.1f}s")
    except Exception as e:
        log(f"prefetch {cid} failed: {e}")
        st["prefetched"].pop(str(cid), None)  # 失败不算预取过
        if tries < 2:
            st["prefetch_retry"][str(cid)] = [time.time() + (60 if tries == 0 else 300), tries + 1]


MATCH_LINE = re.compile(r"\[match\] Processing anime match for query: (.+)$")
IP_LINE = re.compile(r"\[server\] client ip: (\S+)")


def collect_usage(st):
    """记录播放器最近用过的搜索词和自动匹配文件名（排除本机请求）。"""
    now = time.time()
    for _, path in recent_npm_paths(PREFETCH_LOOKBACK_MIN):
        u = urllib.parse.urlparse(path)
        q = urllib.parse.parse_qs(u.query)
        kw = None
        if u.path.endswith("/api/v2/search/episodes"):
            kw = (q.get("anime") or [None])[0]
        elif u.path.endswith("/api/v2/search/anime"):
            kw = (q.get("keyword") or [None])[0]
        if kw:
            st["keywords"][kw] = now
    try:
        out = subprocess.run(bc.docker_logs_cmd(PREFETCH_LOOKBACK_MIN),
                             capture_output=True, text=True, errors="replace", timeout=60)
        ip = ""
        for line in (out.stdout + out.stderr).splitlines():
            m = IP_LINE.search(line)
            if m:
                ip = m.group(1)
                continue
            m = MATCH_LINE.search(line)
            if m and bc.is_external(ip):
                q = m.group(1).strip()
                # 同一部剧同一季只保留最新一条（缓存按剧名+季，不按集）
                series = re.sub(r"E\d+$", "", q, flags=re.I).strip()
                st["matches"][series] = {"q": q, "t": now}
    except Exception as e:
        log(f"read docker logs failed: {e}")


def write_count_skip():
    """把 COUNT_CHECK_SKIP（你指定了平台的剧）写到容器能读到的配置目录：搜索列表按弹幕数排序时跳过它们。"""
    path = os.path.join(os.path.dirname(ENV), "danmu-count-skip.txt")
    text = "\n".join(x.strip() for x in re.split(r"[,，;；]", bc.C["COUNT_CHECK_SKIP"]) if x.strip())
    text = text + "\n" if text else ""
    try:
        try:
            with open(path, encoding="utf-8") as f:
                old = f.read()
        except FileNotFoundError:
            old = ""
        if text != old:
            with open(path + ".tmp", "w", encoding="utf-8") as f:
                f.write(text)
            os.chmod(path + ".tmp", 0o644)
            os.replace(path + ".tmp", path)
    except OSError as e:
        log(f"写 danmu-count-skip.txt 失败: {e}")


def search_cache_minutes():
    try:
        with open(ENV) as f:
            for line in f:
                if line.startswith("SEARCH_CACHE_MINUTES="):
                    return float(line.split("=", 1)[1].strip())
    except Exception:
        pass
    return 15.0


def warm(tok, st):
    """搜索缓存命中时不会续期，到点（创建后 N 分钟）才过期，过期后第一个请求要现场搜十几个平台。
    所以这里记下每个词最近一次"真正搜索"的时间，在它过期后几秒内立刻重搜，
    让播放器几乎碰不到过期窗口。命中缓存（<1s）说明别人刚搜过、时间未知，就每分钟探一次。"""
    now = time.time()
    keep = WARM_KEEP_HOURS * 3600
    st["keywords"] = {k: v for k, v in st["keywords"].items() if now - v < keep}
    st["matches"] = {k: v for k, v in st["matches"].items() if now - v["t"] < keep}
    fresh = st.setdefault("fresh", {})
    if dt.datetime.now(dt.timezone.utc).hour in QUIET_UTC_HOURS:
        return
    ttl = search_cache_minutes() * 60
    jobs = [("s:" + kw, kw) for kw in st["keywords"]] + [("m:" + s, v["q"]) for s, v in st["matches"].items()]
    for key in list(fresh):
        if key not in dict(jobs):
            del fresh[key]
    # 只处理接下来 50 秒内到期的，剩下的交给下一分钟的 cron
    due = sorted((fresh.get(key, 0) + ttl + 3, key, arg) for key, arg in jobs)
    for when, key, arg in due:
        if when > time.time() + 50:
            break
        if when > time.time():
            time.sleep(when - time.time())
        t = time.time()
        try:
            if key.startswith("s:"):
                api(tok, "/api/v2/search/anime?keyword=" + urllib.parse.quote(arg))
            else:
                api(tok, "/api/v2/match", {"fileName": arg})
        except Exception as e:
            log(f"warm {key} failed: {e}")
            fresh[key] = time.time() - ttl + 60  # 一分钟后重试
            continue
        dur = time.time() - t
        if dur > 0.3:  # 命中缓存约 0.02 秒；animeko 冷却后整轮重搜也可能不到 1 秒
            fresh[key] = time.time()
            log(f"re-searched {key} in {dur:.1f}s")
        else:
            fresh[key] = time.time() - ttl + 60  # 命中缓存，创建时间未知，一分钟后再探
        save_state(st)


def main():
    tok = token()
    if "--prefetch" in sys.argv:
        # 单独一个 cron 每分钟启动，本轮内每 5 秒看一次有没有新的弹幕请求，切集快也来得及
        try:
            with open(PF_STATE) as f:
                pst = json.load(f)
        except Exception:
            pst = {"prefetched": {}}
        start = time.time()
        while time.time() - start < 55:
            prefetch(tok, pst)
            tmp = PF_STATE + ".tmp"
            with open(tmp, "w") as f:
                json.dump(pst, f)
            os.replace(tmp, PF_STATE)
            time.sleep(5)
        return
    write_count_skip()
    st = load_state()
    collect_usage(st)
    save_state(st)
    warm(tok, st)
    save_state(st)


if __name__ == "__main__":
    main()
