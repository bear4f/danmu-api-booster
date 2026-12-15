#!/usr/bin/env python3
"""弹幕匹配自动核对 + 锁定 + 纠错（cron 每 2 分钟运行）。

读 danmu-api 容器日志里播放器的自动匹配（POST /api/v2/match，文件名带 SxxEyy），
每拉一集新剧集，2~4 分钟内就核对一次：

1. 核对：按 TMDB（Emby 的季号来源）查第 N 季的首播年份和每集播出日期，和匹配到的条目年份、
   集标题里的日期对比。新上的集 TMDB 缓存里还没有，会自动重新查。
2. 对了就锁定：第一次核对无误时，把"这部剧这一季 -> 这个条目"写成规则
   （综艺按播出日期逐集对齐，跳过平台多出来的特别篇/加更），以后每集都固定走它，
   不会因为各个源响应快慢不同跳到别的季/年份。
3. 错了就修：在同名剧的搜索结果里找年份/日期对得上的条目生成规则；已锁定的季如果新上的集
   对不上（平台中途插了特别篇），连同原条目一起按日期重新对齐。
4. 你手动改选：自动匹配后 15 分钟内你在同一设备搜索同名剧并改看别的条目，就按你的选择写规则，
   这类季以后不会被自动改动。

每次写规则都会用原文件名和另外几集重新匹配验证：结果对了才保留，不对立即撤回。
只管手机端这类走 POST match 的播放器；Hills 电脑版按剧名搜索自己挑结果，服务器规则管不到。
另外：韩剧源 hanjutv 搜韩剧持续失败（被限流）时自动重启容器换身份（每 6 小时最多一次）。

报告：<DANMU_DIR>/autofix-report.log（📌 锁定、✅ 修正、⚠️ 可疑、🔁 重启 都写在这里）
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
                d = {"year": int(first[:4]), "eps": eps, "n": len(se.get("episodes", []))}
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


def write_rules(rules):
    ts = int(time.time())
    with open(ENV) as f:
        lines = f.readlines()
    with open(f"{ENV}.bak-autofix-{ts}", "w") as f:
        f.writelines(lines)
    for old in sorted(glob.glob(f"{ENV}.bak-autofix-*"))[:-10]:
        os.remove(old)
    new = RULE_KEY + ";".join(rules) + "\n"
    found = False
    for i, line in enumerate(lines):
        if line.startswith(RULE_KEY):
            lines[i], found = new, True
    if not found:
        lines.append(new)
    with open(ENV, "w") as f:  # 原地写，保持文件权限和 inode（容器在监听这个文件热更新）
        f.writelines(lines)


def try_rule(tok, q, rules, ok, dry, extra=()):
    """写入规则 -> 重新匹配验证（q 和 extra 里的 (查询, 判定) 都要通过）-> 不通过就恢复原规则。
    返回 (是否成功, 验证时 q 的匹配结果)。"""
    rules = [rules] if isinstance(rules, str) else list(rules)
    before = read_rules()
    key = rule_key(rules[0])
    after = [r for r in before if rule_key(r) != key] + rules
    if dry:
        return True, None
    write_rules(after)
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
                break
    finally:
        if not good:
            write_rules(before)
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
    for k in [n, i1 + 1]:
        if k and k not in ks:
            ks.append(k)
    want_title = norm_ep(l1.get("title"))
    ok = lambda m: m.get("episodeId") == chosen["cid"] or norm_ep(m.get("episodeTitle")) == want_title
    for k in ks:
        if k - (e - 1) >= 1:
            rule = f"{title} S{s:02d}E01 -> {tgt} S01E{k - (e - 1):02d}{plat_sfx}"
        else:
            rule = f"{title} S{s:02d}E{e:02d} -> {tgt} S01E{k:02d}{plat_sfx}"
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
    runs = []
    for n, k in pairs:
        if runs and n == runs[-1][2] + 1 and k == runs[-1][3] + 1:
            runs[-1][2], runs[-1][3] = n, k
        else:
            runs.append([n, k, n, k])
    if len(runs) == 1 or len(runs) > 15:
        return None  # 一段就用普通规则；太碎说明对不齐
    rules = []
    for i, (n0, k0, n1, k1) in enumerate(runs):
        if i == len(runs) - 1:
            rules.append(f"{title} S{s:02d}E{n0:02d} -> {tgt} S01E{k0:02d}")
        else:
            rules.append(f"{title} S{s:02d}E{n0:02d}~{n1:02d} -> {tgt} S01E{k0:02d}~{k1:02d}")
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
    runs = []
    for n, k in enumerate(idx, 1):
        if runs and k == runs[-1][3] + 1:
            runs[-1][2], runs[-1][3] = n, k
        else:
            runs.append([n, k, n, k])
    rules = []
    for i, (n0, k0, n1, k1) in enumerate(runs):
        if i == len(runs) - 1:
            rules.append(f"{title} S{s:02d}E{n0:02d} -> {tgt} S01E{k0:02d}")
        else:
            rules.append(f"{title} S{s:02d}E{n0:02d}~{n1:02d} -> {tgt} S01E{k0:02d}~{k1:02d}")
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
    k = m0.get("k")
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
    dr = None
    if exp and ud and m0.get("animeId"):
        dr = date_rules(tok, title, s, exp, {"animeId": m0["animeId"], "animeTitle": m0["animeTitle"]}, tgt)
    if dr:
        rules = dr[0]
    elif k - (e - 1) >= 1:
        rules = [f"{title} S{s:02d}E01 -> {tgt} S01E{k - (e - 1):02d}{plat}"]
    else:
        rules = [f"{title} S{s:02d}E{e:02d} -> {tgt} S01E{k:02d}{plat}"]
    good, _ = try_rule(tok, q, rules, ok, dry, extra)
    if not good and dr:
        rules = [f"{title} S{s:02d}E01 -> {tgt} S01E{k - (e - 1):02d}{plat}"] if k - (e - 1) >= 1 else \
            [f"{title} S{s:02d}E{e:02d} -> {tgt} S01E{k:02d}{plat}"]
        good, _ = try_rule(tok, q, rules, ok, dry, extra)
    if not good:
        print(f"{now_s()} pin {q} 未通过验证，不锁定：{'; '.join(rules)}", flush=True)
    if good:
        report(f"📌 已锁定：{q} 匹配「{desc(m0)}」核对无误，固定这一季以后都走这个条目，规则：{'; '.join(rules)}", dry)
    return good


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
    if exp:
        v, why = verdict(m0, exp, e)
        if v == "bad" and "播出日期" in why and m0.get("animeId") and not dates_ok(tok, state, m0["animeId"]):
            v, why = verdict(m0, exp, e, use_date=False)  # 这个条目的日期不可信，只比年份
            why += "（该条目集标题日期不可信，按年份判断）"
        bad = v == "bad"
        if not bad and is_extra(tok, m0):
            bad, why = True, "匹配到的是花絮/特辑，不是正片"
    else:
        bad, why = (s0 is not None and s0 != s), f"标题是第{s0}季"
        if not bad and not audit and ep_number(m0.get("episodeTitle")) is None:
            ek = f"extra|{core(title)}|{s}|{e}"
            if time.time() - state["handled"].get(ek, 0) > 86400:
                state["handled"][ek] = time.time()
                report(f"⚠️ 集数可疑（只报告）：{q} 匹配到「{desc(m0)}」，标题里没有集/期号，可能是花絮或片段", dry)
    if not bad and not exp and is_extra(tok, m0):
        bad, why = True, "匹配到的是花絮/特辑，不是正片"
    have_rule = any(rule_key(r) == (core(title), s) for r in read_rules())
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
    if have_rule and (core(title), s) in {tuple(x) for x in state.get("user_keys", [])}:
        report(f"⚠️ 匹配可疑：{q} →「{desc(m0)}」（{why}），但这一季是你手动选过的，未改动，需人工确认", dry)
        return "rule-exists"
    try:
        cur = m0 if audit else match(tok, q)
        if not audit and cur and not is_extra(tok, cur) and \
                (verdict(cur, exp, e)[0] == "ok" if exp else season_of(cur.get("animeTitle", "")) == s):
            return "ok"  # 现在已经匹配对了，不加规则
        if cur and is_extra(tok, cur) and (not exp or verdict(cur, exp, e, False)[0] != "bad"):
            return fix_extra(tok, q, cur, dry, state, why)
        # 已有规则但这一集对不上（多半是新上的集，平台插了特别篇），连同当前条目一起重新对齐
        order = candidates(tok, title, cur, keep_cur=have_rule)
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
        rules, chk = [f"{title} S{s:02d}E01 -> {tgt} S01E01"], extra
        dr = date_rules(tok, title, s, exp, c, tgt) if exp else None
        if exp and rank(c and (c, tgt))[0] == 2 and not dr:
            continue
        if dr:
            rules = dr[0]
            starts = [n for n in dr[1] if n != e][:4]
            chk = [(f"{title} S{s:02d}E{n:02d}", ok_for(n)) for n in starts]
        good, res = try_rule(tok, q, rules, ok, dry, chk)
        if not good and dr:  # 分段对不上就退回普通规则再试一次
            rules = [f"{title} S{s:02d}E01 -> {tgt} S01E01"]
            good, res = try_rule(tok, q, rules, ok, dry, extra)
        if good:
            note = f"（按播出日期分 {len(rules)} 段对齐，跳过了平台多出的特别篇）" if len(rules) > 1 else ""
            report(f"✅ 已修正：{q} 原匹配「{desc(m0)}」（{why}）→「{desc(res) if res else tgt}」{note}，"
                   f"新增规则：{'; '.join(rules)}", dry)
            return "fixed"
    report(f"⚠️ 匹配可疑：{q} →「{desc(m0)}」（{why}），没找到能验证通过的条目，需人工处理", dry)
    return "unfixed"


def run_audit(tok, names, dry, state):
    """按 TMDB 季列表逐季检查第 1 集。"""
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
            r = handle_auto(tok, q, {"animeTitle": m.get("animeTitle"), "episodeTitle": m.get("episodeTitle")},
                            dry, state, audit=True)
            print(f"{r:12} {q} -> {desc(m)}", flush=True)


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
        if not auto or auto["cid"] not in idx:
            continue

        # 第一步（播放后 2 分钟内就做）：按 TMDB 核对这次自动匹配，对了就锁定这一季，错了就修
        if not old_done and ("a|" + eid) not in state["done"]:
            state["done"]["a|" + eid] = now
            a0, i0, l0 = idx[auto["cid"]]
            handle_auto(tok, ev["q"], {"animeTitle": a0.get("animeTitle"), "episodeTitle": l0.get("title"),
                                       "animeId": a0.get("animeId"), "k": i0 + 1}, dry, state)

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

    save_state(state, dry)
    print(f"{now_s()} checked {len(events)} requests ({hills_pc} Hills PC title searches, not fixable server-side)", flush=True)


if __name__ == "__main__":
    main()
