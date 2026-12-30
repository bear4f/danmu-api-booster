#!/usr/bin/env python3
"""弹幕匹配自动核对 + 锁定 + 纠错（cron 每 2 分钟运行）。

读 danmu-api 容器日志里播放器的自动匹配（POST /api/v2/match，文件名带 SxxEyy），
每拉一集新剧集，2~4 分钟内就核对一次：

1. 核对：按 TMDB（Emby 的季号来源）查第 N 季的首播年份和每集播出日期，和匹配到的条目年份、
   集标题里的日期对比。新上的集 TMDB 缓存里还没有，会自动重新查。
2. 对了就锁定：第一次核对无误时，把"这部剧这一季 -> 这个条目"写成规则
   （综艺按播出日期逐集对齐，跳过平台多出来的特别篇/加更），以后每集都固定走它，
   不会因为各个源响应快慢不同跳到别的季/年份。
   综艺另外按"第N期上/下"核对：TMDB 分集名和平台分集标题对不上（配到了先导片/游戏特辑/直播回放）
   就算错。各源（360、腾讯……）把特辑插在不同位置，谁先返回就按谁的顺序数集数，所以把这些特辑的
   标题加进 EPISODE_TITLE_FILTER，让各源的正片顺序一致。
3. 错了就修：在同名剧的搜索结果里找年份/日期对得上的条目生成规则；已锁定的季如果新上的集
   对不上（平台中途插了特别篇），连同原条目一起按日期重新对齐。
4. 你手动改选：自动匹配后 15 分钟内你在同一设备搜索同名剧并改看别的条目，就按你的选择写规则，
   这类季以后不会被自动改动。
5. 预检：播放一部剧后，等播放器空闲几分钟，再核对这一季最新一集和前后两季的第 1 集、最新一集，
   错了就修（没播过的季也能提前改好，第一次打开就是对的）。每部剧每季 3 天最多一次。
6. 弹幕数兜底：每季第一次播放和预检时，比较其他平台同一集的弹幕数；有平台多出三成以上
   （且至少多 500 条）就改用弹幕最多的平台并推送。booster.conf 的 COUNT_CHECK_SKIP 里的剧不比较。
7. 没匹配到：服务端没有匹配结果、但 TMDB 有这一集时，找同名同年（或播出日期逐集对得上）的条目写规则；
   找不到只报告，不拿相近的剧顶替。

每次写规则都会用原文件名和另外几集重新匹配验证：结果对了才保留，不对立即撤回。
只管手机端这类走 POST match 的播放器；Hills 电脑版按剧名搜索自己挑结果，服务器规则管不到。
另外：韩剧源 hanjutv 搜韩剧持续失败（被限流）时自动重启容器换身份（每 6 小时最多一次）。

报告：<DANMU_DIR>/autofix-report.log（📌 锁定、✅ 修正、🔀 换源、⚠️ 可疑、🔁 重启 都写在这里）
修改前的 .env 备份：<DANMU_DIR>/config/.env.bak-autofix-<时间戳>（保留最近 10 份）
手动试运行（只分析不修改）：danmu-booster autofix --dry-run [--minutes 600]
"""
import argparse
import datetime as dt
import difflib
import glob
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import boostconf as bc  # noqa: E402

BASE = bc.API_BASE
ENV = bc.ENV
ANIMES = bc.ANIMES
STATE = f"{bc.CACHE}/autofix-state.json"
REPORT = bc.REPORT
CONTAINER = bc.CONTAINER
RULE_KEY = "AUTO_MATCH_MAPPING_TABLE="
FILTER_KEY = "EPISODE_TITLE_FILTER="
FAILED_RULES = set()          # 最近日志里服务端报"目标找不到"的规则原文

EXCLUDE_IP_PREFIXES = bc.EXCLUDE_IP_PREFIXES  # 本机、容器网桥、booster.conf 里的 SELF_IPS
CORRECTION_WINDOW = 15 * 60   # 自动匹配后多久内的手动改选算"纠正"
RESULT_WINDOW = 120           # 匹配后多久内拉的弹幕算"匹配结果"
LOOKBACK_MIN = 60             # 每次读最近多少分钟日志
TMDB_PROXY = bc.C["TMDB_PROXY"]  # 留空直连；配了代理时失败再直连
BAD_WORDS = re.compile(r"越南语|字幕版|VIP|加长|纯享|精编|特别版|重逢版|动态漫|会员|花絮|直拍|看点|陪看|衍生|番外|片段|预告|剧场版|【电影】")


def now_s():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def report(msg, dry):
    line = f"{now_s()} {'[试运行] ' if dry else ''}{msg}"
    print(line, flush=True)
    if not dry:
        with open(REPORT, "a") as f:
            f.write(line + "\n")


# ---------- API ----------

def token():
    for line in open(ENV):
        if line.startswith("TOKEN="):
            return line.split("=", 1)[1].strip()
    raise SystemExit("TOKEN not found")


def api(tok, path, data=None, timeout=180):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(f"{BASE}/{tok}{path}", data=body,
                                 headers={"Content-Type": "application/json"} if body else {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def env_get(key):
    for line in open(ENV):
        if line.startswith(key + "="):
            return line.split("=", 1)[1].strip()
    return ""


_openers = ([urllib.request.build_opener(urllib.request.ProxyHandler({"https": TMDB_PROXY}))] if TMDB_PROXY else []) + \
    [urllib.request.build_opener()]


def tmdb(path, **q):
    q.update(api_key=env_get("TMDB_API_KEY"), language="zh-CN")
    url = "https://api.themoviedb.org/3" + path + "?" + urllib.parse.urlencode(q)
    err = None
    for op in _openers:
        try:
            return json.loads(op.open(url, timeout=20).read())
        except urllib.error.HTTPError as ex:
            if ex.code == 404:
                raise
            err = ex
        except Exception as ex:
            err = ex
    raise err


def tmdb_show(state, title):
    """按剧名找 TMDB 剧集，优先名字完全一致的。缓存 3 天。"""
    c = state.setdefault("tmdb", {}).get("show|" + title)
    if c and time.time() - c["t"] < 3 * 86400:
        return c["d"]
    res = tmdb("/search/tv", query=title).get("results", [])
    exact = [r for r in res if core(title) in (core(r.get("name", "")), core(r.get("original_name", "")))]
    tv = (exact or res[:1] or [None])[0]
    d = None
    if tv:
        info = tmdb(f"/tv/{tv['id']}")
        d = {"id": tv["id"], "name": info.get("name") or title,
             "seasons": [[x["season_number"], (x.get("air_date") or "")[:4], x.get("episode_count", 0)]
                         for x in info.get("seasons", []) if x.get("season_number", 0) >= 1 and x.get("air_date")]}
    state["tmdb"]["show|" + title] = {"t": time.time(), "d": d}
    return d


def tmdb_season(state, title, s, need_ep=None):
    """第 s 季的首播年份和每集播出日期 {year, eps:{"1":"2025-01-04",...}}。缓存 3 天，查不到返回 None。
    need_ep：缓存里还没有这一集（新上的）且缓存超过 6 小时，就重新查一次。"""
    key = f"season|{title}|{s}"
    c = state.setdefault("tmdb", {}).get(key)
    if c and time.time() - c["t"] < 3 * 86400:
        stale = (need_ep and c["d"] and str(need_ep) not in c["d"]["eps"] and time.time() - c["t"] > 6 * 3600)
        if not stale:
            if c["d"] is None or "names" in c["d"]:
                return c["d"]
    try:
        show = tmdb_show(state, title)
        d = None
        if show:
            try:
                se = tmdb(f"/tv/{show['id']}/season/{s}")
            except urllib.error.HTTPError:
                se = {}
            eps = {str(x["episode_number"]): x["air_date"] for x in se.get("episodes", []) if x.get("air_date")}
            first = se.get("air_date") or (min(eps.values()) if eps else None)
            if first:
                d = {"year": int(first[:4]), "eps": eps, "n": len(se.get("episodes", [])),
                     "names": {str(x["episode_number"]): x.get("name") or "" for x in se.get("episodes", [])}}
    except Exception:
        return None  # 网络问题不缓存
    state["tmdb"][key] = {"t": time.time(), "d": d}
    return d


def year_of(anime_title):
    m = re.search(r"\((\d{4})\)", anime_title or "")
    return int(m.group(1)) if m else None


def ep_date(ep_title, year):
    t = ep_title or ""
    m = re.search(r"(20\d\d)[-./](\d\d)[-./](\d\d)", t) or re.search(r"(?<!\d)(20\d\d)(\d\d)(\d\d)(?!\d)", t)
    try:
        if m:
            return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        m = re.search(r"(?<!\d)(\d\d)(\d\d)\s*第\s*\d+\s*期", t)  # 咪咕：0704第3期
        if m and year:
            return dt.date(year, int(m.group(1)), int(m.group(2)))
    except ValueError:
        pass
    return None


def verdict(m, exp, e, use_date=True):
    """用 TMDB 信息判断匹配结果对不对：('ok'|'bad'|'unsure', 说明)。"""
    if not m:
        return "bad", "没有匹配结果"
    y = year_of(m.get("animeTitle"))
    d = ep_date(m.get("episodeTitle"), y) if use_date else None
    ed = exp["eps"].get(str(e))
    if d and ed:
        diff = abs((d - dt.date.fromisoformat(ed)).days)
        return ("ok" if diff <= 3 else "bad"), f"该集播出日期 {d}，TMDB 是 {ed}"
    if y:
        if y == exp["year"]:
            return "ok", f"年份 {y} 一致"
        if abs(y - exp["year"]) == 1:
            return "unsure", f"年份 {y}，TMDB 该季 {exp['year']}"
        return "bad", f"年份 {y}，TMDB 该季是 {exp['year']} 年"
    return "unsure", "没有年份信息"


def match(tok, q):
    d = api(tok, "/api/v2/match", {"fileName": q})
    m = d.get("matches") or []
    return m[0] if m else None


# ---------- 标题工具 ----------

CN_NUM = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def cn2int(s):
    if s.isdigit():
        return int(s)
    if s == "十":
        return 10
    if "十" in s:
        a, _, b = s.partition("十")
        return (CN_NUM.get(a, 1) if a else 1) * 10 + (CN_NUM.get(b, 0) if b else 0)
    return CN_NUM.get(s)


def strip_meta(title):
    """去掉 (2026)【综艺】from 360 之类后缀。"""
    t = re.sub(r"\s*from\s+\S+\s*$", "", title)
    t = re.sub(r"【[^】]*】", "", t)
    t = re.sub(r"\(\d{4}\)", "", t)
    return t.strip()


def season_of(title):
    t = strip_meta(title)
    m = re.search(r"第([零一二两三四五六七八九十\d]+)季", t)
    if m:
        return cn2int(m.group(1))
    m = re.search(r"(?:Season\s*|\bS)(\d{1,2})\b", t, re.I)
    if m:
        return int(m.group(1))
    # 紧跟在中文后的 1-2 位数字，如"乘风破浪的姐姐2"（4 位的是年份，不算）
    m = re.search(r"[一-鿿](\d{1,2})(?!\d)", t)
    if m:
        return int(m.group(1))
    return None


def core(title):
    t = strip_meta(title)
    t = re.sub(r"第[零一二两三四五六七八九十\d]+季|Season\s*\d+|\bS\d+\b|(?<=[一-鿿])\d{1,2}(?!\d)", "", t, flags=re.I)
    return re.sub(r"[\s·・:：,，!！?？\-_.()（）'\"“”]", "", t).lower()


def similar(a, b):
    ca, cb = core(a), core(b)
    if not ca or not cb:
        return False
    return ca in cb or cb in ca or difflib.SequenceMatcher(None, ca, cb).ratio() >= 0.6


def ep_number(title):
    m = re.search(r"第\s*(\d+)\s*[集期话話]", title or "")
    return int(m.group(1)) if m else None


def norm_ep(title):
    return re.sub(r"^【[^】]*】\s*", "", title or "").strip()


PART = re.compile(r"^(?:20\d\d[-./]?\d\d[-./]?\d\d期?\s*)?第\s*([零一二两三四五六七八九十\d]+)\s*期\s*[（(]?([上中下])?(?:集|部|篇)?[)）]?\s*(?:$|[：:\s])")


def part_key(title):
    """综艺正片的"第N期上/下" -> (N, "上")；加更、特辑、先导片等返回 None。"""
    m = PART.match(norm_ep(title))
    n = cn2int(m.group(1)) if m else None
    return (n, m.group(2) or "") if n else None


def same_part(a, b):
    return bool(a and b and a[0] == b[0] and (a[1] == b[1] or not a[1] or not b[1]))


def aired(exp):
    """已经播出的集号（TMDB 会提前列出没播的集，名字是"第 N 集"）。"""
    last = (dt.date.today() + dt.timedelta(days=1)).isoformat()
    return sorted(int(n) for n, d in exp["eps"].items() if d <= last)


def title_season(tgt):
    """规则目标里该写的季号。上游 2026-12 起（1.22.3 后期的镜像就有）按季号过滤搜索结果：目标标题写明"第N季"时
    必须写 SN，写 S01 一条也搜不到；标题没写季号的写 S01。"""
    m = re.search(r"第([零一二两三四五六七八九十\d]+)季|\bSeason\s*(\d+)", strip_meta(tgt), re.I)
    return (cn2int(m.group(1) or m.group(2)) if m else None) or 1


def seg_rules(title, s, tgt, runs, plat=""):
    """[[n0, k0, n1, k1], …]（剧集 n0~n1 对平台第 k0~k1 条）-> 规则列表，最后一段不封口。"""
    left, right = f"{title} S{s:02d}", f"{tgt} S{title_season(tgt):02d}"
    out = [f"{left}E{a:02d}~{b:02d} -> {right}E{k:02d}~{j:02d}{plat}" for a, k, b, j in runs[:-1]]
    a, k = runs[-1][:2]
    return out + [f"{left}E{a:02d} -> {right}E{k:02d}{plat}"]


def to_runs(pairs):
    runs = []
    for n, k in pairs:
        if runs and n == runs[-1][2] + 1 and k == runs[-1][3] + 1:
            runs[-1][2], runs[-1][3] = n, k
        else:
            runs.append([n, k, n, k])
    return runs


def parse_query(q):
    m = re.match(r"^(?P<t>.+?)[\s._\-]*S(?P<s>\d{1,2})E(?P<e>\d{1,4})\b", q.strip(), re.I)
    if not m:
        return None
    return m.group("t").strip(), int(m.group("s")), int(m.group("e"))


# ---------- 日志解析 ----------

TS = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)\.\d+Z (.*)$")


def read_events(minutes):
    out = subprocess.run(bc.docker_logs_cmd(minutes, timestamps=True),
                         capture_output=True, text=True, errors="replace", timeout=120)
    events, pending = [], None
    for line in (out.stdout + out.stderr).splitlines():
        m = TS.match(line)
        if not m:
            continue
        t = dt.datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc).timestamp()
        msg = m.group(2)
        if "[server] request url: " in msg:
            url = msg.split("request url: ", 1)[1].strip().strip('"')
            u = urllib.parse.urlparse(url)
            path = u.path[u.path.find("/api/"):] if "/api/" in u.path else u.path
            pending = {"t": t, "path": path, "qs": urllib.parse.parse_qs(u.query)}
        elif "[server] client ip: " in msg and pending:
            pending["ip"] = msg.split("client ip: ", 1)[1].strip()
            events.append(pending)
            pending = None
        elif "[match] Processing anime match for query: " in msg:
            q = msg.split("query: ", 1)[1].strip()
            for e in reversed(events):
                if e["path"].endswith("/api/v2/match") and "q" not in e:
                    e["q"] = q
                    break
        elif "[auto-match-mapping] Target failed for " in msg:
            fm = re.search(r'Target failed for "(.+?)", falling back', msg)
            if fm:
                FAILED_RULES.add(fm.group(1).strip())
        elif "[编号补丁]" in msg:
            rn = bc.RENUM.search(msg)
            e = rn and next((x for x in reversed(events) if x["path"].endswith(f"/api/v2/comment/{rn.group(1)}")), None)
            if e:
                e["path"] = bc.renumber(e["path"], *rn.groups())
        elif "[LogVar-API] comment title... " in msg:
            title = msg.split("comment title... ", 1)[1].strip()
            for e in reversed(events):
                if "/api/v2/comment/" in e["path"] and "title" not in e:
                    e["title"] = title
                    break
    for e in events:
        m = re.search(r"/api/v2/comment/(\d+)", e["path"])
        if m:
            e["cid"] = int(m.group(1))
    return events


def load_animes():
    d = json.load(open(ANIMES))
    d = json.loads(d) if isinstance(d, str) else d
    idx = {}
    for a in d:
        for i, l in enumerate(a.get("links", [])):
            idx.setdefault(l.get("id"), (a, i, l))
    return idx


# ---------- 规则读写 ----------

def read_rules():
    for line in open(ENV):
        if line.startswith(RULE_KEY):
            v = line[len(RULE_KEY):].strip()
            return [r.strip() for r in v.split(";") if r.strip()]
    return []


def rule_key(rule):
    left = rule.split("->", 1)[0].strip()
    p = parse_query(left)
    return (core(p[0]), p[1]) if p else None


def rule_target(rule):
    """规则目标 -> (标题, 季号)。"""
    m = re.match(r"^(.+?)\s+S(\d+)E\d+", rule.split("->", 1)[-1].strip(), re.I)
    return (m.group(1).strip(), int(m.group(2))) if m else ("", 0)


_strict = []


def strict_season():
    """容器里的版本是不是按季号严格过滤目标（上游 2026-12 起）。"""
    if not _strict:
        r = subprocess.run(["docker", "exec", CONTAINER, "grep", "-c", "candidateSeason !== null",
                            "/app/danmu_api/apis/dandan-api.js"], capture_output=True, text=True, timeout=30)
        _strict.append((r.stdout.strip() or "0") != "0")
    return _strict[0]


def rule_broken(rule):
    """规则现在不起作用：服务端刚报过"目标找不到"，或者季号写法是旧版的。"""
    if rule in FAILED_RULES:
        return True
    tgt, ts = rule_target(rule)
    return ts == 1 and title_season(tgt) != 1 and strict_season()


def read_filter(tok):
    """现在生效的集标题过滤正则（.env 没写就是程序自带的默认值）。"""
    v = env_get(FILTER_KEY[:-1])
    if v:
        return v
    d = api(tok, "/api/config")
    return (d.get("originalEnvVars") or {}).get(FILTER_KEY[:-1]) or ""


def set_line(lines, key, value):
    for i, line in enumerate(lines):
        if line.startswith(key):
            lines[i] = key + value + "\n"
            return
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    lines.append(key + value + "\n")


def write_rules(rules, filt=None):
    ts = int(time.time())
    with open(ENV) as f:
        lines = f.readlines()
    with open(f"{ENV}.bak-autofix-{ts}", "w") as f:
        f.writelines(lines)
    os.chmod(f"{ENV}.bak-autofix-{ts}", 0o600)
    for old in sorted(glob.glob(f"{ENV}.bak-autofix-*"))[:-10]:
        os.remove(old)
    set_line(lines, RULE_KEY, ";".join(rules))
    if filt is not None:
        set_line(lines, FILTER_KEY, filt)
    with open(ENV, "w") as f:  # 原地写，保持文件权限和 inode（容器在监听这个文件热更新）
        f.writelines(lines)


def target_failed(rules, since):
    """验证期间服务端是否报过这些规则"目标找不到"。报了的话匹配结果是回退到原标题再搜一轮得来的：
    结果可能碰巧对，但每次都要多搜一整轮（十几秒），而且目标搜索结果为空、不会进缓存，重复请求次次都慢。"""
    try:
        r = subprocess.run(bc.docker_logs_cmd(10, since=since), capture_output=True, text=True,
                           errors="replace", timeout=90)
    except Exception:
        return False
    txt = r.stdout + r.stderr
    return any(f'Target failed for "{x}"' in txt for x in rules)


def plain_target(rule):
    """把规则目标里的季号字样去掉，只留"剧名(年份)【类型】 SnnEkk"：
    "现在就出发 第四季(2026)【综艺】 S04E01" -> "现在就出发(2026)【综艺】 S04E01"。
    各平台对"第四季/第4季"写法不一，目标标题带季号字样时经常一个源都搜不到；
    去掉后按剧名搜（和回退时一样），由季号和年份挑条目。没有季号字样的返回 None。"""
    left, sep, right = rule.partition("->")
    m = re.match(r"^\s*(.+?)\s+(S\d+E\d+.*)$", right)
    if not sep or not m:
        return None
    t = re.sub(r"\s*(第[零一二两三四五六七八九十\d]+季|Season\s*\d+)\s*", "", m.group(1), flags=re.I).strip()
    return None if t == m.group(1).strip() or not t else f"{left.rstrip()} -> {t} {m.group(2)}"


def try_rule(tok, q, rules, ok, dry, extra=(), filt=None):
    """写入规则 -> 重新匹配验证（q 和 extra 里的 (查询, 判定) 都要通过）-> 不通过就恢复原规则。
    验证通过但服务端报"目标找不到"（结果是回退得来的）也算不通过，改用去掉季号字样的目标再试一次。
    filt：同时换上的集标题过滤正则。返回 (是否成功, 验证时 q 的匹配结果)。"""
    rules = [rules] if isinstance(rules, str) else list(rules)
    good, last = _try_rule(tok, q, rules, ok, dry, extra, filt)
    if good is None:  # 目标找不到
        alt = [plain_target(r) or r for r in rules]
        good, last = (False, last) if alt == rules else _try_rule(tok, q, alt, ok, dry, extra, filt)
        if good:
            print(f"{now_s()} 规则目标去掉季号字样: {alt[-1]}", flush=True)
    return bool(good), last


def _try_rule(tok, q, rules, ok, dry, extra=(), filt=None):
    before = read_rules()
    old_filt = env_get(FILTER_KEY[:-1]) if filt is not None else None
    key = rule_key(rules[0])
    after = [r for r in before if rule_key(r) != key] + rules
    if dry:
        return True, None
    since = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    write_rules(after, filt)
    last, good = None, False
    try:  # 中途被杀（SIGTERM）也会走 finally 把规则恢复，不留没验证过的规则
        for _ in range(6):
            time.sleep(4)  # 等 .env 热更新
            try:
                last = match(tok, q)
            except Exception:
                continue
            if last and ok(last):
                try:
                    good = all(ok2(match(tok, q2)) for q2, ok2 in extra)
                except Exception:
                    pass
                if good and target_failed(rules, since):
                    good = None
                break
    finally:
        if not good:
            write_rules(before, old_filt)
    return good, last


# ---------- 主逻辑 ----------

def target_of(anime_title, link_title):
    t = re.sub(r"\s*from\s+\S+\s*$", "", anime_title).strip()
    m = re.match(r"^【([^】&]+)】", link_title or "")
    return t, (m.group(1) if m else None)


def handle_correction(tok, ev, auto, chosen, idx, dry, state=None):
    q = ev["q"]
    title, s, e = parse_query(q)
    a1, i1, l1 = idx[chosen["cid"]]
    tgt, plat = target_of(a1["animeTitle"], l1.get("title"))
    plat_sfx = f" @{plat}" if plat else ""
    ks = []
    n = ep_number(l1.get("title"))
    for k in [n, list_index(tok, a1.get("animeId"), l1.get("title")), i1 + 1]:
        if k and k not in ks:
            ks.append(k)
    want_title = norm_ep(l1.get("title"))
    ok = lambda m: m.get("episodeId") == chosen["cid"] or norm_ep(m.get("episodeTitle")) == want_title
    for k in ks:
        if k - (e - 1) >= 1:
            rule = seg_rules(title, s, tgt, [[1, k - (e - 1)]], plat_sfx)[0]
        else:
            rule = seg_rules(title, s, tgt, [[e, k]], plat_sfx)[0]
        good, res = try_rule(tok, q, rule, ok, dry)
        if good:
            if state is not None and not dry:
                uk = [core(title), s]
                state.setdefault("user_keys", [])
                if uk not in state["user_keys"]:
                    state["user_keys"].append(uk)
            report(f"✅ 已修正（依据你的手动改选）：{q} 原匹配「{auto_desc(auto, idx)}」→ 改为「{a1['animeTitle']} / {l1.get('title')}」，新增规则：{rule}", dry)
            return True
    report(f"⚠️ 你手动改选了 {q} 的弹幕（→「{a1['animeTitle']} / {l1.get('title')}」），但生成的规则验证不通过，已撤回，需人工处理", dry)
    return False


def auto_desc(auto, idx):
    if auto and auto.get("cid") in idx:
        a, _, l = idx[auto["cid"]]
        return f"{a['animeTitle']} / {l.get('title')}"
    return (auto or {}).get("title") or "未知"


def desc(m):
    return f"{m.get('animeTitle')} / {m.get('episodeTitle')}" if m else "无"


def candidates(tok, title, cur, keep_cur=False):
    """同名剧的搜索结果（去重，排除当前匹配到的那部），返回 [(条目, 规则目标标题)]。"""
    cands = api(tok, "/api/v2/search/anime?keyword=" + urllib.parse.quote(title)).get("animes", [])
    kind = lambda t: (re.search(r"【([^】]+)】", t or "") or [None, None])[1]
    cur_kind = kind(cur.get("animeTitle")) if cur else None
    seen, order = set(), []
    for c in cands:
        at = c.get("animeTitle", "")
        tgt = re.sub(r"\s*from\s+\S+\s*$", "", at).strip()
        if tgt in seen or not (similar(at, title) or core(title) in core(at)):
            continue
        # 类型不同（综艺↔动漫）或名字多出一长串（同名不同作品）都不要
        if cur_kind and kind(at) and kind(at) != cur_kind:
            continue
        if len(core(at).replace(core(title), "", 1)) > 6:
            continue
        if cur and not keep_cur and tgt == re.sub(r"\s*from\s+\S+\s*$", "", cur.get("animeTitle", "")).strip():
            continue
        seen.add(tgt)
        order.append((c, tgt))
    return order


def date_rules(tok, title, s, exp, cand, tgt):
    """按播出日期把 TMDB 第 s 季每一集对到平台分集（跳过平台多出来的特别篇/加更），
    生成分段规则。返回 (规则列表, 每段起始集号) 或 None。"""
    if not exp["eps"]:
        return None
    try:
        eps = api(tok, f"/api/v2/bangumi/{cand['animeId']}")["bangumi"]["episodes"]
    except Exception:
        return None
    y = year_of(cand["animeTitle"])
    pd = [ep_date(x.get("episodeTitle"), y) for x in eps]
    if not pd or sum(1 for d in pd if d) < len(pd) * 0.6:
        return None
    pairs, last_k = [], 0
    for n in sorted(int(k) for k in exp["eps"]):
        ted = dt.date.fromisoformat(exp["eps"][str(n)])
        for k in range(last_k + 1, len(pd) + 1):
            if pd[k - 1] and abs((pd[k - 1] - ted).days) <= 1:
                pairs.append((n, k))
                last_k = k
                break
    if len(pairs) < max(2, len(exp["eps"]) * 0.5):
        return None
    runs = to_runs(pairs)
    if len(runs) == 1 or len(runs) > 15:
        return None  # 一段就用普通规则；太碎说明对不齐
    rules = seg_rules(title, s, tgt, runs)
    return rules, [r[0] for r in runs]


def dates_ok(tok, state, anime_id):
    """条目的集标题日期靠不靠谱（有的源整季每集都标同一个日期，比如都写首播日）。缓存 3 天。"""
    key = f"dq|{anime_id}"
    c = state.setdefault("tmdb", {}).get(key)
    if c:
        return c["d"]
    try:
        eps = api(tok, f"/api/v2/bangumi/{anime_id}")["bangumi"]["episodes"]
    except Exception:
        return True
    ds = [x for x in (ep_date(x.get("episodeTitle"), None) for x in eps) if x]
    ok = not (len(ds) >= 4 and max(ds.count(d) for d in set(ds)) > 0.4 * len(ds))
    state["tmdb"][key] = {"t": time.time(), "d": ok}
    return ok


def list_index(tok, anime_id, ep_title):
    """这一集在服务端过滤后的分集列表里排第几（规则里的集号就是按这个列表数的），找不到返回 None。"""
    try:
        eps = api(tok, f"/api/v2/bangumi/{anime_id}")["bangumi"]["episodes"]
    except Exception:
        return None
    return next((k for k, x in enumerate(eps, 1) if norm_ep(x.get("episodeTitle")) == norm_ep(ep_title)), None)


def numbered(tok, anime_id):
    """条目的分集列表，以及其中正片（标题带 第N集/期/话）的位置（从 1 起）。"""
    eps = api(tok, f"/api/v2/bangumi/{anime_id}")["bangumi"]["episodes"]
    return eps, [k for k, x in enumerate(eps, 1) if ep_number(x.get("episodeTitle")) is not None]


def is_extra(tok, m):
    """匹配到的是不是花絮/特辑：这集标题没有集/期号，而这个条目大部分分集都有。"""
    if not m or not m.get("animeId") or ep_number(m.get("episodeTitle")) is not None:
        return False
    try:
        eps, idx = numbered(tok, m["animeId"])
    except Exception:
        return False
    return len(idx) >= 0.5 * len(eps)


def fix_extra(tok, q, cur, dry, state, why):
    """匹配到花絮时：按正片顺序（跳过花絮）把第 e 集对到第 e 个正片，生成分段规则。"""
    title, s, e = parse_query(q)
    eps, idx = numbered(tok, cur["animeId"])
    if e > len(idx):
        report(f"⚠️ {q}：平台上暂时还没有这一集正片（匹配到的是「{desc(cur)}」），1 小时后再核对", dry)
        state["handled"][f"season|{core(title)}|{s}"] = time.time() - 86400 + 3600
        return "missing"
    tgt = re.sub(r"\s*from\s+\S+\s*$", "", cur.get("animeTitle", "")).strip()
    rules = seg_rules(title, s, tgt, to_runs(list(enumerate(idx, 1))))
    def want(n):
        w = {"animeTitle": cur["animeTitle"], "episodeTitle": eps[idx[n - 1] - 1].get("episodeTitle")}
        return lambda m: same_ep(m, w)
    extra = [(f"{title} S{s:02d}E{n:02d}", want(n)) for n in (1, e - 1) if 1 <= n != e]
    good, res = try_rule(tok, q, rules, want(e), dry, extra)
    if good:
        report(f"✅ 已修正：{q} 原匹配「{desc(cur)}」（{why}）→「{desc(res) if res else tgt}」（按正片顺序跳过花絮，分 {len(rules)} 段），"
               f"新增规则：{'; '.join(rules)}", dry)
        return "fixed"
    report(f"⚠️ 匹配可疑：{q} →「{desc(cur)}」（{why}），按正片顺序对齐验证不通过，需人工处理", dry)
    return "unfixed"


def same_ep(a, b):
    """两次匹配是不是同一集（同一部剧；集标题一致，或集号+日期一致——不同源的标题格式不一样）。"""
    if not (a and b) or strip_meta(a.get("animeTitle", "")) != strip_meta(b.get("animeTitle", "")):
        return False
    ta, tb = a.get("episodeTitle"), b.get("episodeTitle")
    if norm_ep(ta) == norm_ep(tb):
        return True
    na, nb = ep_number(ta), ep_number(tb)
    y = year_of(a.get("animeTitle"))
    return na is not None and na == nb and ep_date(ta, y) == ep_date(tb, y)


def pin(tok, q, m0, exp, dry, state):
    """匹配是对的：把这部剧这一季锁定到当前条目（写规则），以后每集都固定走它，不会因为
    各个源响应快慢不同而跳到别的季/年份。写入后用几集重新匹配验证，结果和锁定前一致才保留。"""
    title, s, e = parse_query(q)
    tgt = re.sub(r"\s*from\s+\S+\s*$", "", m0.get("animeTitle", "")).strip()
    k = list_index(tok, m0.get("animeId"), m0.get("episodeTitle")) or m0.get("k")
    if not tgt or not k:
        return False
    pk = f"pin|{core(title)}|{s}"
    if time.time() - state["handled"].get(pk, 0) < 86400:
        return False
    state["handled"][pk] = time.time()
    m_pl = re.match(r"^【([^】&]+)】", m0.get("episodeTitle") or "")
    plat = f" @{m_pl.group(1)}" if m_pl else ""
    same = same_ep
    ok = lambda m: same(m, m0)
    ud = dates_ok(tok, state, m0["animeId"]) if m0.get("animeId") else True
    # 抽查其它几集：有 TMDB 播出日期就按日期判，否则要求锁定前后结果一致
    probes = [n for n in (1, e - 1, e + 1) if n >= 1 and n != e]
    if exp and exp["eps"]:
        probes = [n for n in probes if str(n) in exp["eps"]]
    extra = []
    for n in probes[:2]:
        qn = f"{title} S{s:02d}E{n:02d}"
        if exp and str(n) in exp["eps"]:
            extra.append((qn, (lambda nn: lambda m: verdict(m, exp, nn, ud)[0] == "ok")(n)))
        else:
            try:
                b = match(tok, qn)
            except Exception:
                continue
            if b and b.get("animeTitle") == m0.get("animeTitle"):
                extra.append((qn, (lambda bb: lambda m: same(m, bb))(b)))
    plain = seg_rules(title, s, tgt, [[1, k - (e - 1)] if k - (e - 1) >= 1 else [e, k]], plat)
    dr = None
    if exp and ud and m0.get("animeId"):
        dr = date_rules(tok, title, s, exp, {"animeId": m0["animeId"], "animeTitle": m0["animeTitle"]}, tgt)
    if dr:
        rules = dr[0]
    else:
        rules = plain
    good, _ = try_rule(tok, q, rules, ok, dry, extra)
    if not good and dr:
        rules = plain
        good, _ = try_rule(tok, q, rules, ok, dry, extra)
    if not good:
        print(f"{now_s()} pin {q} 未通过验证，不锁定：{'; '.join(rules)}", flush=True)
    if good:
        report(f"📌 已锁定：{q} 匹配「{desc(m0)}」核对无误，固定这一季以后都走这个条目，规则：{'; '.join(rules)}", dry)
    return good


def extra_frag(ep_title):
    """特辑标题 -> 只认这一条的过滤片段。标点各源写法不一，用通配；太短会误伤别的剧，返回 None。"""
    t = re.sub(r"\s*20\d\d-\d\d-\d\d期?\s*$", "", norm_ep(ep_title))
    words = re.findall(r"[一-鿿A-Za-z0-9]+", t)
    out, n = [], 0
    for w in words:
        out.append(w[:14 - n])
        n += len(out[-1])
        if n >= 14:
            break
    return ".{1,4}".join(out) if n >= 7 else None


def align_parts(tok, q, m0, exp, dry, state, bad, why, have_rule, force=False):
    """综艺整季按"第N期上/下"对齐。不适用（TMDB 和平台都没有期号，或对不齐）返回 None，走原来的逻辑。

    同一季在 360 和腾讯等源各有一个条目，规则的目标标题一样、分不出来，谁先返回用谁；而 360 会把
    游戏特辑、直播回放插在正片前面或中间，同一个集号在两边就不是同一集。所以把这些特辑加进
    EPISODE_TITLE_FILTER，各条目剩下的都只有正片、顺序一致，再写一条普通规则固定年份/季。"""
    title, s, e = parse_query(q)
    pk = f"part|{core(title)}|{s}"
    if not force and time.time() - state["handled"].get(pk, 0) < 86400:
        return None
    ns = aired(exp)
    if len(ns) < 2 or e not in ns:
        return None
    state["handled"][pk] = time.time()
    if not bad and year_of(m0.get("animeTitle")) != exp["year"]:
        bad, why = True, f"年份 {year_of(m0.get('animeTitle'))}，TMDB 该季是 {exp['year']} 年"
    entries = []
    for c in api(tok, "/api/v2/search/anime?keyword=" + urllib.parse.quote(title)).get("animes", []):
        at = c.get("animeTitle", "")
        if year_of(at) != exp["year"] or BAD_WORDS.search(at) or core(at) != core(title):
            continue
        try:
            eps = [x.get("episodeTitle") for x in api(tok, f"/api/v2/bangumi/{c['animeId']}")["bangumi"]["episodes"]]
        except Exception:
            continue
        if eps:
            entries.append((re.sub(r"\s*from\s+\S+\s*$", "", at).strip(), eps, [part_key(t) for t in eps]))
    want = {n: part_key(exp["names"].get(str(n))) for n in ns}
    if not all(want.values()):
        # TMDB 分集名不带期号：平台正片数正好等于已播集数时，按期号顺序一一对应
        want = None
        for _, _, keys in entries:
            ks = sorted({k for k in keys if k}, key=lambda k: (k[0], " 上中下".find(k[1]) if k[1] else 0))
            if len(ks) == len(ns) and ns == list(range(1, len(ns) + 1)) and ks[0][0] == 1:
                want = dict(zip(ns, ks))
                break
    if not want or len(set(want.values())) != len(want):
        return None
    good = [x for x in entries if len(set(want.values()) & set(x[2])) >= max(2, 0.8 * len(want)) and want[e] in x[2]]
    if not good:
        return None
    # 规则能指定平台：只看一个平台的条目（优先现在用的平台），别的平台怎么排不影响
    plat_of = lambda x: (re.match(r"^【([^】&]+)】", next(t for t, k in zip(x[1], x[2]) if k)) or [None, ""])[1]
    cur_pl = re.match(r"^【([^】&]+)】", m0.get("episodeTitle") or "")
    pl = cur_pl.group(1) if cur_pl and any(plat_of(x) == cur_pl.group(1) for x in good) else plat_of(good[0])
    good = [x for x in good if plat_of(x) == pl]
    plat = f" @{pl}" if pl else ""
    airing = len(ns) < exp["n"] or exp["eps"][str(ns[-1])] >= (dt.date.today() - dt.timedelta(days=14)).isoformat()
    frags = []
    for _, eps, keys in good:
        last = max(i for i, k in enumerate(keys) if k)
        for i, (t, k) in enumerate(zip(eps, keys)):
            if not k and (i < last or airing):
                f = extra_frag(t)
                if f not in frags:
                    frags.append(f)
    tgt, eps, keys = good[0]
    same_tgt = [r for r in read_rules() if strip_meta(rule_target(r)[0]) == strip_meta(tgt)
                and rule_key(r) != (core(title), s)]
    mains = [[k for k in x[2] if k] for x in good]  # 去掉特辑后各条目的正片顺序
    base = max(mains, key=len)
    filt = None
    if all(base[:len(x)] == x for x in mains) and None not in frags and len(frags) <= 40 and not (frags and same_tgt):
        if frags:
            cur = read_filter(tok)
            if not cur:
                return None
            filt = "|".join([cur] + [f for f in frags if f not in cur.split("|")])
        keys = base
    runs = to_runs([(n, keys.index(want[n]) + 1) for n in ns if want[n] in keys])
    if len(runs) > 25:
        return None
    if runs[0][0] == runs[0][1] and len(runs) == 1:
        runs = [[1, 1]]
    rules = seg_rules(title, s, tgt, runs, plat)
    if not bad and not frags and have_rule:
        return "ok"  # 各源顺序本来就一致，规则也有效
    def ok_for(n):
        return lambda m: bool(m) and year_of(m.get("animeTitle")) == exp["year"] and \
            same_part(part_key(m.get("episodeTitle")), want[n])
    have = [n for n in ns if want[n] in keys]
    probes = [n for n in dict.fromkeys([have[0], have[len(have) // 2], have[-1]]) if n != e]
    extra = [(f"{title} S{s:02d}E{n:02d}", ok_for(n)) for n in probes]
    done, res = try_rule(tok, q, rules, ok_for(e), dry, extra, filt)
    if not done:
        report(f"⚠️ {q} →「{desc(m0)}」{'（' + why + '）' if bad else ''}，按「第N期」对齐验证不通过，已撤回", dry)
        return None
    note = f"，并过滤掉 {len(frags)} 条混在正片里的特辑/直播回放" if filt else ""
    if bad:
        report(f"✅ 已修正：{q} 原匹配「{desc(m0)}」（{why}）→「{desc(res) if res else tgt}」（整季按「第N期」对齐{note}），"
               f"规则：{'; '.join(rules)}", dry)
        return "fixed"
    report(f"📌 已锁定：{q} 匹配「{desc(m0)}」核对无误，整季按「第N期」对齐{note}，规则：{'; '.join(rules)}", dry)
    return "ok"


def handle_auto(tok, q, m0, dry, state, audit=False):
    """检查一次自动匹配结果 m0（{animeTitle, episodeTitle, animeId, k}），
    对了就锁定这一季（以后不再跳），错了就尝试加规则修正。"""
    title, s, e = parse_query(q)
    exp = None
    try:
        exp = tmdb_season(state, title, s, need_ep=e)
    except Exception:
        pass
    s0 = season_of(m0.get("animeTitle", ""))
    if not m0 and not (exp and str(e) in exp["eps"]):
        return "skip"  # 没有匹配结果、TMDB 也没有这一集：没有可核对的依据，不猜
    if exp:
        v, why = verdict(m0, exp, e)
        if v == "bad" and "播出日期" in why and m0.get("animeId") and not dates_ok(tok, state, m0["animeId"]):
            v, why = verdict(m0, exp, e, use_date=False)  # 这个条目的日期不可信，只比年份
            why += "（该条目集标题日期不可信，按年份判断）"
        bad = v == "bad"
        if not bad and is_extra(tok, m0):
            bad, why = True, "匹配到的是花絮/特辑，不是正片"
        name = exp["names"].get(str(e), "")
        if not bad and part_key(name) and not same_part(part_key(name), part_key(m0.get("episodeTitle"))):
            bad, why = True, f"TMDB 这一集是「{name}」"
    else:
        bad, why = (s0 is not None and s0 != s), f"标题是第{s0}季"
        if not bad and not audit and ep_number(m0.get("episodeTitle")) is None:
            ek = f"extra|{core(title)}|{s}|{e}"
            if time.time() - state["handled"].get(ek, 0) > 86400:
                state["handled"][ek] = time.time()
                report(f"⚠️ 集数可疑（只报告）：{q} 匹配到「{desc(m0)}」，标题里没有集/期号，可能是花絮或片段", dry)
    if not bad and not exp and is_extra(tok, m0):
        bad, why = True, "匹配到的是花絮/特辑，不是正片"
    mine = [r for r in read_rules() if rule_key(r) == (core(title), s)]
    have_rule = bool(mine) and not any(rule_broken(r) for r in mine)
    user_set = bool(mine) and (core(title), s) in {tuple(x) for x in state.get("user_keys", [])}
    if exp and not user_set:
        try:
            r = align_parts(tok, q, m0, exp, dry, state, bad, why, have_rule, force=audit)
        except Exception as ex:
            print(f"{now_s()} {q} 按期号对齐出错：{ex}", flush=True)
            r = None
        if r:
            return r
    if not bad:
        # 有正面证据才锁定：TMDB 日期/年份核对通过，或没有 TMDB 时集号和季号都对得上
        sure = (exp and v == "ok") or (not exp and ep_number(m0.get("episodeTitle")) == e
                                       and (s0 == s or (s0 is None and s == 1)))
        if sure and not have_rule and not audit:
            pin(tok, q, m0, exp, dry, state)
        return "ok"
    hk = f"season|{core(title)}|{s}"
    if not audit and time.time() - state["handled"].get(hk, 0) < 86400:
        return "skip"
    state["handled"][hk] = time.time()
    if user_set:
        report(f"⚠️ 匹配可疑：{q} →「{desc(m0)}」（{why}），但这一季是你手动选过的，未改动，需人工确认", dry)
        return "rule-exists"
    try:
        cur = m0 if audit else match(tok, q)
        if not audit and cur and not is_extra(tok, cur) and \
                not why.startswith("TMDB 这一集是") and \
                (verdict(cur, exp, e)[0] == "ok" if exp else season_of(cur.get("animeTitle", "")) == s):
            return "ok"  # 现在已经匹配对了，不加规则
        if cur and is_extra(tok, cur) and (not exp or verdict(cur, exp, e, False)[0] != "bad"):
            return fix_extra(tok, q, cur, dry, state, why)
        # 已有规则但这一集对不上（多半是新上的集，平台插了特别篇），连同当前条目一起重新对齐
        order = candidates(tok, title, cur, keep_cur=bool(mine))
    except Exception as ex:
        report(f"⚠️ 匹配可疑：{q} →「{desc(m0)}」（{why}），搜索候选失败：{ex}", dry)
        return "error"

    if exp:
        def ok_for(ep):
            return lambda m: verdict(m, exp, ep)[0] == "ok"
        def rank(ct):
            c, tgt = ct
            y = year_of(c["animeTitle"])
            return (0 if y == exp["year"] else 1 if y and abs(y - exp["year"]) == 1 else 2,
                    1 if BAD_WORDS.search(c["animeTitle"]) else 0)
        order = sorted(order, key=rank)[:6]  # 年份对不上的排最后，只接受按日期对齐验证
        mid = min(max(exp.get("n") or 1, 1), 5)
        extra = [(f"{title} S{s:02d}E{mid:02d}", ok_for(mid))] if mid != e and str(mid) in exp["eps"] else []
        ok = ok_for(e)
    else:
        def ok(m):
            if season_of(m.get("animeTitle", "")) != s:
                return False
            n = ep_number(m.get("episodeTitle"))
            return n is None or n == e
        order = [ct for ct in order if season_of(ct[0]["animeTitle"]) == s][:5]
        extra = []
    for c, tgt in order:
        rules, chk = seg_rules(title, s, tgt, [[1, 1]]), extra
        dr = date_rules(tok, title, s, exp, c, tgt) if exp else None
        if exp and rank((c, tgt))[0] == 2 and not dr:
            continue
        # 名字不一样的（衍生节目、同名系列），或者标明是别的版本的，只有按播出日期对得上才用；宁可报告也不配错
        if exp and not dr and (core(c["animeTitle"]) != core(title) or BAD_WORDS.search(c["animeTitle"])):
            continue
        if dr:
            rules = dr[0]
            starts = [n for n in dr[1] if n != e][:4]
            chk = [(f"{title} S{s:02d}E{n:02d}", ok_for(n)) for n in starts]
        good, res = try_rule(tok, q, rules, ok, dry, chk)
        if not good and dr:  # 分段对不上就退回普通规则再试一次
            rules = seg_rules(title, s, tgt, [[1, 1]])
            good, res = try_rule(tok, q, rules, ok, dry, extra)
        if good:
            note = f"（按播出日期分 {len(rules)} 段对齐，跳过了平台多出的特别篇）" if len(rules) > 1 else ""
            report(f"✅ 已修正：{q} 原匹配「{desc(m0)}」（{why}）→「{desc(res) if res else tgt}」{note}，"
                   f"新增规则：{'; '.join(rules)}", dry)
            return "fixed"
    report(f"⚠️ 匹配可疑：{q} →「{desc(m0)}」（{why}），没找到能验证通过的条目，需人工处理", dry)
    return "unfixed"


# ---------- 预检：没播过的相邻季先核对好 ----------

def queue_precheck(state, title, s, e):
    """播放了 title 第 s 季：排进预检队列（同一季 3 天内只排一次）。"""
    k = f"pre|{core(title)}|{s}"
    if bc.C["PRECHECK"] != "1" or k in state["handled"]:
        return
    state.setdefault("precheck", {}).setdefault(k, [title, s, e, time.time(), 0])


def precheck_plan(state, title, s, e):
    """要核对的 [(季, 集)]：这一季最新一集（刚播的那集已经核对过），前后两季的第 1 集和最新一集。"""
    show = tmdb_show(state, title)
    have = {x[0] for x in show["seasons"]} if show else set()
    plan = []
    for ss in (s, s - 1, s + 1):
        if ss < 1 or ss not in have:
            continue
        exp = tmdb_season(state, title, ss)
        if exp is None:
            raise RuntimeError(f"TMDB 第{ss}季查询失败")
        ns = aired(exp) if exp else []
        if not ns:
            continue
        for n in dict.fromkeys([ns[-1]] if ss == s else [ns[0], ns[-1]]):
            if (ss, n) != (s, e):
                plan.append((ss, n))
    return plan


def run_precheck(tok, dry, state):
    """播放器空闲（3 分钟没请求）时，每轮处理队列里最早的 1 部。"""
    queue = state.get("precheck") or {}
    for k in [k for k, v in queue.items() if time.time() - v[3] > 3 * 86400 or v[4] >= 3]:
        queue.pop(k)
    if not queue or player_active(3):
        return
    k = min(queue, key=lambda x: queue[x][3])
    title, s, e = queue[k][:3]
    try:
        plan = precheck_plan(state, title, s, e)
    except Exception as ex:
        queue[k][4] += 1  # TMDB 暂时查不到，下轮再试，最多 3 次
        print(f"{now_s()} 预检 {title} 第{s}季：{ex}", flush=True)
        return
    queue.pop(k)
    state["handled"][k] = time.time()
    for ss, n in plan:
        q = f"{title} S{ss:02d}E{n:02d}"
        try:
            m = match(tok, q)
            if not m:
                handle_empty(tok, q, dry, state)
                continue
            r = handle_auto(tok, q, {"animeTitle": m.get("animeTitle"), "episodeTitle": m.get("episodeTitle"),
                                     "animeId": m.get("animeId")}, dry, state, audit=True)
            print(f"{now_s()} 预检 {r} {q} -> {desc(m)}", flush=True)
            if r in ("ok", "fixed"):
                recheck_count(tok, q, dry, state)
        except Exception as ex:
            print(f"{now_s()} 预检 {q} 出错：{ex}", flush=True)


# ---------- 弹幕数兜底：选中的源弹幕太少就换平台 ----------

def plat_of(ep_title):
    m = re.match(r"^【([^】]+)】", ep_title or "")
    return m.group(1) if m else None


def comment_count(tok, cid):
    r = api(tok, f"/api/v2/comment/{cid}?format=json", timeout=90)
    return int(r.get("count") or len(r.get("comments") or []))


def find_ep(eps, n, want):
    """第 n 集在分集列表里的位置（从 1 起，规则就按这个数）：综艺按"第N期上/下"，剧集按"第N集"。"""
    for k, x in enumerate(eps, 1):
        t = x.get("episodeTitle")
        if same_part(part_key(t), want) if want else ep_number(t) == n:
            return k
    return None


def count_skipped(title, s, state):
    skip = {core(x) for x in re.split(r"[,，;；]", bc.C["COUNT_CHECK_SKIP"]) if x.strip()}
    mapped = {core(x.split("->")[0]) for x in env_get("TITLE_PLATFORM_MAP").split(";") if "->" in x}
    return core(title) in skip | mapped or [core(title), s] in state.get("user_keys", [])


def better(best, cur):
    """弹幕多出三成以上且至少多 500 条才值得换，差不多的不来回换。"""
    return best >= 1.3 * max(cur, 1) and best - cur >= 500


def check_count(tok, q, m0, dry, state):
    """每季第一次播放和空闲预检时（核对无误后）：比较各平台同一集的弹幕数，有平台明显更多（见 better）
    就把这一季改到弹幕最多的平台（写规则并验证）。多得不到一倍的，再比另一集，两集都多才换。
    取弹幕失败的，下次再比。"""
    title, s, e = parse_query(q)
    hk = f"cnt|{core(title)}|{s}"
    cur_pl = plat_of(m0.get("episodeTitle"))
    if bc.C["COUNT_CHECK"] != "1" or hk in state["handled"] or not m0.get("cid") or \
            not cur_pl or "&" in cur_pl or count_skipped(title, s, state):
        return
    exp = tmdb_season(state, title, s, need_ep=e)
    if not exp or str(e) not in exp["eps"]:
        return
    state["handled"][hk] = time.time()
    want = part_key(exp["names"].get(str(e)))
    s0 = season_of(m0.get("animeTitle") or "")
    others = {}
    for c in api(tok, "/api/v2/search/anime?keyword=" + urllib.parse.quote(title)).get("animes", []):
        at = c.get("animeTitle", "")
        if year_of(at) != exp["year"] or BAD_WORDS.search(at) or core(at) != core(title):
            continue
        if season_of(at) not in (None, s, s0):
            continue  # 同一年出了两季的，季号要对得上
        try:
            eps = api(tok, f"/api/v2/bangumi/{c['animeId']}")["bangumi"]["episodes"]
        except Exception:
            continue
        k = find_ep(eps, e, want)
        pl = plat_of(eps[k - 1].get("episodeTitle")) if k else None
        if not pl or "&" in pl or pl == cur_pl or pl in others:
            continue
        if verdict({"animeTitle": at, "episodeTitle": eps[k - 1].get("episodeTitle")}, exp, e)[0] == "bad" and \
                dates_ok(tok, state, c["animeId"]):
            continue  # 播出日期对不上，不是同一集
        others[pl] = (c, eps, k)
        if len(others) >= 4:
            break
    if not others:
        return
    try:
        cur_n = comment_count(tok, m0["cid"])
    except Exception as ex:
        print(f"{now_s()} 弹幕数 {q}：取当前弹幕失败 {ex}", flush=True)
        state["handled"].pop(hk, None)
        return
    counts = {}
    for pl, (c, eps, k) in others.items():
        try:
            counts[pl] = comment_count(tok, eps[k - 1]["episodeId"])
        except Exception as ex:
            print(f"{now_s()} 弹幕数 {q}：{pl} 取弹幕失败 {ex}", flush=True)
            state["handled"].pop(hk, None)
    print(f"{now_s()} 弹幕数 {q}：当前 {cur_pl} {cur_n}；" + "、".join(f"{p} {n}" for p, n in counts.items()), flush=True)
    ns = aired(exp)
    # 从多到少试：最多的那个平台分集对不齐时，退而用第二多的
    for pl in sorted(counts, key=counts.get, reverse=True):
        if not better(counts[pl], cur_n):
            return
        if switch_platform(tok, q, exp, ns, want, cur_pl, cur_n, pl, counts[pl], others[pl], dry):
            return


def switch_platform(tok, q, exp, ns, want, cur_pl, cur_n, pl, best, entry, dry):
    """把这一季改到平台 pl。返回 True 表示已有结论（换了，或另一集比下来不值得换）；False 表示这个平台用不了。"""
    title, s, e = parse_query(q)
    c, eps, _ = entry
    tgt = re.sub(r"\s*from\s+\S+\s*$", "", c["animeTitle"]).strip()
    msg = f"{q} 用的 {cur_pl} 只有 {cur_n} 条弹幕，{pl} 有 {best} 条"
    kmap = {}
    for n in ns:
        kk = find_ep(eps, n, part_key(exp["names"].get(str(n))) if want else None)
        if kk:
            kmap[n] = kk
    runs = to_runs(sorted(kmap.items()))
    if e not in kmap or len(kmap) < 0.8 * len(ns) or len(runs) > 25:
        report(f"⚠️ {msg}，但 {pl} 这一季分集不全/对不齐，未换源", dry)
        return False
    have = sorted(kmap)
    n2 = next((n for n in (have[0], have[-1], have[len(have) // 2]) if n != e), None)
    if n2 and best < 2 * max(cur_n, 1):
        try:
            m2 = match(tok, f"{title} S{s:02d}E{n2:02d}")
            if m2 and plat_of(m2.get("episodeTitle")) == cur_pl:
                a, b = comment_count(tok, m2["episodeId"]), comment_count(tok, eps[kmap[n2] - 1]["episodeId"])
                print(f"{now_s()} 弹幕数 {title} S{s:02d}E{n2:02d}：当前 {cur_pl} {a}；{pl} {b}", flush=True)
                if b <= a:
                    return True  # 只有这一集多，整季不换
        except Exception as ex:
            print(f"{now_s()} 弹幕数 {q}：比较第 {n2} 集失败 {ex}", flush=True)
            return True
    rules = seg_rules(title, s, tgt, runs, f" @{pl}")
    def ok_for(n):
        x = eps[kmap[n] - 1]
        return lambda m: bool(m) and (m.get("episodeId") == x.get("episodeId") or (
            plat_of(m.get("episodeTitle")) == pl and norm_ep(m.get("episodeTitle")) == norm_ep(x.get("episodeTitle"))))
    extra = [(f"{title} S{s:02d}E{n:02d}", ok_for(n)) for n in dict.fromkeys([have[0], have[-1]]) if n != e]
    good, _ = try_rule(tok, q, rules, ok_for(e), dry, extra)
    if not good:
        report(f"⚠️ {msg}，换源规则验证不通过，已撤回", dry)
        return False
    report(f"🔀 已换源：{msg}，这一季改用 {pl}（「{tgt}」），规则：{'; '.join(rules)}", dry)
    return True


def recheck_count(tok, q, dry, state):
    """刚修正过匹配：按修正后的结果再比一次弹幕数。"""
    m = None if dry else match(tok, q)
    if m:
        check_count(tok, q, {**m, "cid": m.get("episodeId")}, dry, state)


def handle_empty(tok, q, dry, state):
    """播放器匹配后没有拉弹幕：确认服务端确实没有匹配结果，再按 TMDB 找对的条目加规则。每季每天一次。"""
    title, s, e = parse_query(q)
    k = f"empty|{core(title)}|{s}"
    if s < 1 or time.time() - state["handled"].get(k, 0) < 86400:
        return
    state["handled"][k] = time.time()
    if match(tok, q):
        return  # 有匹配结果，只是播放器没拉弹幕
    r = handle_auto(tok, q, {}, dry, state)
    print(f"{now_s()} 没有匹配结果 {q}：{r}", flush=True)
    if r == "fixed":
        recheck_count(tok, q, dry, state)


def run_audit(tok, names, dry, state):
    """按 TMDB 季列表逐季检查第 1 集。"""
    try:
        read_events(360)  # 收集近 6 小时服务端报"目标找不到"的规则，这些规则即使结果对也要重写
    except Exception:
        pass
    for name in names:
        try:
            show = tmdb_show(state, name)
        except Exception as ex:
            print(f"{name}: TMDB 查询失败 {ex}", flush=True)
            continue
        if not show:
            print(f"{name}: TMDB 无结果", flush=True)
            continue
        title = show["name"]
        for s, y, n in show["seasons"][-6:]:
            q = f"{title} S{s:02d}E01"
            try:
                m = match(tok, q)
            except Exception as ex:
                print(f"{q}: 匹配出错 {ex}", flush=True)
                continue
            if not m:
                print(f"{q}: 无匹配", flush=True)
                continue
            r = handle_auto(tok, q, {"animeTitle": m.get("animeTitle"), "episodeTitle": m.get("episodeTitle"),
                                      "animeId": m.get("animeId")}, dry, state, audit=True)
            print(f"{r:12} {q} -> {desc(m)}", flush=True)


def repair_rules(tok, dry, state):
    """升级后失效的规则（目标写了"第N季"却还是 S01）不等下次播放，每轮重新核对 1 部。"""
    for r in read_rules():
        key = rule_key(r)
        tgt, ts = rule_target(r)
        if not key or ts != 1 or title_season(tgt) == 1:
            continue
        hk = f"broken|{key[0]}|{key[1]}"
        if time.time() - state["handled"].get(hk, 0) < 86400 or not strict_season():
            continue
        state["handled"][hk] = time.time()
        if [key[0], key[1]] in state.get("user_keys", []):
            # 你手动选过的：目标不变，只把季号写对
            mine = [x for x in read_rules() if rule_key(x) == key]
            new = [re.sub(r"(->.*\s)S01E", rf"\g<1>S{title_season(tgt):02d}E", x) for x in mine]
            q = new[0].split("->")[0].split("~")[0].strip()
            want = strip_meta(tgt)
            good, res = try_rule(tok, q, new, lambda m: strip_meta(m.get("animeTitle", "")) == want, dry)
            report(f"{'🔧 已更新规则写法' if good else '⚠️ 规则写法更新后验证不通过，已撤回'}（新版按季号过滤）：{q} →「{desc(res)}」", dry)
            return
        q = r.split("->")[0].split("~")[0].strip()
        m = match(tok, q)
        if m:
            print(f"{now_s()} 复查失效规则 {q}: {handle_auto(tok, q, dict(m), dry, state)}", flush=True)
        return


def save_state(state, dry):
    if not dry:
        with open(STATE + ".tmp", "w") as f:
            json.dump(state, f, ensure_ascii=False)
        os.replace(STATE + ".tmp", STATE)


def player_active(minutes):
    """最近 N 分钟有没有外部播放器请求过 /api/v2。"""
    for _, _, _, ua in bc.recent_requests(minutes):
        if "curl/" not in ua and "python" not in ua.lower():
            return True
    return False


def heal_hanjutv(state, dry):
    """韩剧源 hanjutv 的手机身份会被对方限流（之后搜什么都返回空壳，要 12 小时才换身份）。
    只看"本来在韩剧源能搜到的剧"（缓存里有 from hanjutv 条目的剧名）：最近 30 分钟这类搜索（s5 和 TV 接口）
    整体失败至少 3 次、而韩剧源一次都没成功，才重启容器换新身份；每 6 小时最多一次；
    最近 20 分钟有播放器在用就先不重启（重启会清空弹幕缓存），等空闲再说。
    中国综艺、国产剧在韩剧源本来就搜不到，返回空是正常的，不算限流——以前把它们也算进去，
    导致每 2 个多小时误重启一次，把弹幕和搜索缓存全清掉，播放时全部要现场重抓。"""
    if bc.C["HANJUTV_HEAL"] != "1":
        return
    try:
        r = subprocess.run(bc.docker_logs_cmd(30), capture_output=True, timeout=60)
        out = (r.stdout + r.stderr).decode("utf-8", "replace")
    except Exception:
        return
    try:
        d = json.load(open(ANIMES))
        d = json.loads(d) if isinstance(d, str) else d
        korean = {a.get("animeTitle", "").split("(")[0] for a in d if a.get("source") == "hanjutv"}
        korean = {t for t in korean if t}
    except Exception:
        return
    fail = good = 0
    kw = None
    for line in out.splitlines():
        m = re.search(r"hxqapi\.hiyun\.tv/api/search/s5\?k=([^&\s]+)", line)
        if m:
            kw = urllib.parse.unquote(m.group(1))
        elif "[hanjutv] 搜索找到" in line:
            good += 1
        elif "s5 与 TV 接口均无有效结果" in line and kw and any(similar(kw, t) for t in korean):
            fail += 1
    last = state.get("hanjutv_restart", 0)
    if fail >= 3 and good == 0 and time.time() - last > 6 * 3600:
        if player_active(20):
            return
        report(f"🔁 韩剧源 hanjutv 最近 30 分钟韩剧搜索失败 {fail} 次、成功 0 次（身份被限流），重启容器换新身份", dry)
        if not dry:
            subprocess.run(["docker", "restart", CONTAINER], capture_output=True, timeout=120)
            state["hanjutv_restart"] = time.time()


def main():
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只分析不修改")
    ap.add_argument("--minutes", type=int, default=LOOKBACK_MIN, help="读最近多少分钟日志")
    ap.add_argument("--audit", nargs="+", metavar="剧名", help="按 TMDB 逐季体检这些剧")
    args = ap.parse_args()
    dry = args.dry_run

    try:
        state = json.load(open(STATE))
    except Exception:
        state = {"done": {}, "handled": {}}
    now = time.time()
    state["done"] = {k: v for k, v in state["done"].items() if now - v < 3 * 86400}
    state["handled"] = {k: v for k, v in state["handled"].items() if now - v < 3 * 86400}
    state["tmdb"] = {k: v for k, v in state.get("tmdb", {}).items() if now - v["t"] < 3 * 86400}

    tok = token()
    if args.audit:
        run_audit(tok, args.audit, dry, state)
        save_state(state, dry)
        return
    heal_hanjutv(state, dry)
    events = read_events(args.minutes)
    idx = load_animes()
    hills_pc = 0
    try:
        repair_rules(tok, dry, state)
    except Exception as ex:
        print(f"{now_s()} 复查失效规则出错：{ex}", flush=True)

    for i, ev in enumerate(events):
        ip = ev.get("ip", "")
        if ip.startswith(EXCLUDE_IP_PREFIXES):
            continue
        if ev["path"].endswith("/api/v2/search/episodes"):
            hills_pc += 1
        if not ev["path"].endswith("/api/v2/match") or "q" not in ev or not parse_query(ev["q"]):
            continue
        if ev["t"] > now - RESULT_WINDOW - 10:
            continue  # 播放器还没来得及拉弹幕，下次再看
        eid = f"{int(ev['t'])}|{ip}|{ev['q']}"
        old_done = eid in state["done"]  # 旧版本处理过的
        title, s, e = parse_query(ev["q"])
        later = [x for x in events[i + 1:] if x.get("ip") == ip and x["t"] <= ev["t"] + CORRECTION_WINDOW + RESULT_WINDOW]
        auto = next((x for x in later if "cid" in x and x["t"] <= ev["t"] + RESULT_WINDOW), None)
        if not auto:
            # 同一台设备 2 分钟内又匹配了别的，多半是划过去了，不算没匹配到
            again = any(x["path"].endswith("/api/v2/match") and x["t"] <= ev["t"] + RESULT_WINDOW for x in later)
            if not again and not old_done and ("e|" + eid) not in state["done"]:
                state["done"]["e|" + eid] = now
                try:
                    handle_empty(tok, ev["q"], dry, state)
                except Exception as ex:
                    print(f"{now_s()} 处理没有匹配结果的 {ev['q']} 出错：{ex}", flush=True)
            continue
        if auto["cid"] not in idx:
            continue

        # 第一步（播放后 2 分钟内就做）：按 TMDB 核对这次自动匹配，对了就锁定这一季，错了就修
        if not old_done and ("a|" + eid) not in state["done"]:
            state["done"]["a|" + eid] = now
            a0, i0, l0 = idx[auto["cid"]]
            m0 = {"animeTitle": a0.get("animeTitle"), "episodeTitle": l0.get("title"),
                  "animeId": a0.get("animeId"), "k": i0 + 1, "cid": auto["cid"]}
            r = handle_auto(tok, ev["q"], dict(m0), dry, state)
            queue_precheck(state, title, s, e)
            if r in ("ok", "fixed"):
                try:
                    if r == "ok":
                        check_count(tok, ev["q"], m0, dry, state)
                    else:
                        recheck_count(tok, ev["q"], dry, state)
                except Exception as ex:
                    print(f"{now_s()} 弹幕数比较出错：{ex}", flush=True)

        # 第二步（15 分钟后）：看你有没有手动改选别的条目，有就按你的选择改规则（优先级最高）
        if ev["t"] > now - CORRECTION_WINDOW - 30 or old_done or ("c|" + eid) in state["done"]:
            continue
        state["done"]["c|" + eid] = now
        a0 = idx[auto["cid"]][0]
        # 同一设备又发起了别的匹配（另一部剧，或同一部剧的另一集/另一季）就停止往后看：
        # 之后的手动选择属于新播放的那一集，不能算作对这一集的纠正
        seq = []
        for x in later:
            if x["path"].endswith("/api/v2/match") and x.get("q") and parse_query(x["q"]) and \
                    (not similar(parse_query(x["q"])[0], title) or parse_query(x["q"])[1:] != (s, e)):
                break
            seq.append(x)
        searched_at = None
        chosen = None
        for x in seq:
            if x["t"] <= auto["t"]:
                continue
            if x["path"].endswith("/api/v2/search/anime"):
                kw = (x["qs"].get("keyword") or [""])[0]
                if similar(kw, title) or similar(kw, a0["animeTitle"]):
                    searched_at = x["t"]
            if searched_at and "cid" in x and x["t"] > searched_at and x["cid"] in idx and x["cid"] != auto["cid"]:
                a1 = idx[x["cid"]][0]
                if a1.get("animeId") != a0.get("animeId") and similar(a1["animeTitle"], title):
                    chosen = x
                    break
        if chosen:
            handle_correction(tok, ev, auto, chosen, idx, dry, state)

    try:
        run_precheck(tok, dry, state)
    except Exception as ex:
        print(f"{now_s()} 预检出错：{ex}", flush=True)
    save_state(state, dry)
    print(f"{now_s()} checked {len(events)} requests ({hills_pc} Hills PC title searches, not fixable server-side)", flush=True)


if __name__ == "__main__":
    main()
