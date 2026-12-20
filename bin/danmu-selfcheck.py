#!/usr/bin/env python3
"""弹幕服务自检 + 手机推送（/etc/cron.d/danmu-booster 每 10 分钟运行一次）。

平时全部正常就不推送。只有下面这些情况才推送，同一个问题同一版本只推一次：
- danmu-api 容器连续 20 分钟以上没在运行。
- watchtower 更新了镜像（版本号或镜像变了）15 分钟后做一次完整自检：
  · 平台提速补丁有没有重新打上（上游改了文件就打不上，需要重新适配）；
  · 自动修复 / 保温 / 韩剧源自愈依赖的日志字样，新版本源码里还在不在；
  · .env 里的配置项新版本还认不认；
  · 本机实际请求一次 匹配 → 弹幕，看接口和日志格式是否正常。
- 每小时做一次静态检查（补丁、日志字样、配置项），连续两次异常才推送，避免更新过程中误报。
- 自动修复、保温、补丁、追剧刷新、自动更新脚本出现 Python 报错（同一脚本 6 小时内最多推一次）。

推送方式写在 booster.conf（运行 danmu-booster notify 设置），三选一：
  NOTIFY=telegram  TG_TOKEN=机器人token  TG_CHAT=你的chat_id
  NOTIFY=bark      BARK_URL=https://api.day.app/你的key
  NOTIFY=ntfy      NTFY_URL=https://ntfy.sh/你的主题名
手动：--test 发一条测试推送；--full 立即完整自检并打印结果（不推送）；--status 打印当前状态。
只请求本机的 danmu-api 和推送服务。
"""
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import boostconf as bc  # noqa: E402

CONTAINER = bc.CONTAINER
BASE = bc.API_BASE
ENV = bc.ENV
CONF = bc.CONF_PATH
STATE = f"{bc.CACHE}/selfcheck-state.json"
ANIMES = bc.ANIMES
WARM_STATE = f"{bc.CACHE}/warm-state.json"
REPORT = bc.REPORT
SCRIPT_LOGS = {
    "自动修复": f"{bc.LOG_DIR}/danmu-autofix.log",
    "保温/预取": f"{bc.LOG_DIR}/danmu-warm.log",
    "补丁": f"{bc.LOG_DIR}/danmu-patch.log",
    "追剧刷新": f"{bc.LOG_DIR}/danmu-refresh.log",
    "自检": f"{bc.LOG_DIR}/danmu-selfcheck.log",
    "自动更新": f"{bc.LOG_DIR}/danmu-booster-update.log",
}
GRACE_MIN = 15          # 更新后等补丁脚本跑完再检查
STATIC_EVERY_MIN = 60   # 静态检查间隔
DOWN_ALERT_MIN = 20     # 容器停多久才推送
TRACEBACK_REPEAT_H = 6
RETRY_WAIT_SEC = 60     # 自检请求连接中断时，等多久再试

# 我们的脚本依赖的日志字样：(说明, 字样, 受影响的功能)，清单在 compat.json
ANCHORS = [(a["desc"], a["text"], a["affects"]) for a in bc.compat().get("anchors", [])]
RUNTIME_ANCHORS = [(a["desc"], a["text"], a["affects"]) for a in bc.compat().get("anchors", []) if a.get("runtime")]


def now_s():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def log(msg):
    print(f"{now_s()} {msg}", flush=True)


def load_state():
    try:
        with open(STATE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(st):
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE)


def sh(args, timeout=60):
    r = subprocess.run(args, capture_output=True, timeout=timeout)
    return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")


def dexec(cmd, timeout=60):
    return sh(["docker", "exec", CONTAINER, "sh", "-c", cmd], timeout)


# ---------- 推送 ----------

push = bc.push


def read_conf():
    return bc._load()


# ---------- 采集 ----------

def container_info():
    code, out, _ = sh(["docker", "inspect", CONTAINER, "--format", "{{.State.Running}} {{.Image}}"])
    if code != 0:
        return False, None, None
    running, image = (out.strip().split() + [None, None])[:2]
    version = None
    if running == "true":
        code, out, _ = dexec("grep -m1 \"VERSION:\" /app/danmu_api/configs/globals.js")
        m = re.search(r"VERSION:\s*'([^']+)'", out)
        version = m.group(1) if m else None
    return running == "true", image, version


def check_patches():
    """按补丁清单对比容器里的文件。"""
    import importlib.util
    spec = importlib.util.spec_from_file_location("dpatch", os.path.join(os.path.dirname(os.path.abspath(__file__)), "danmu-patch.py"))
    dp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dp)
    files = bc.manifest()
    if not files:
        return [("patch-table", "读不到补丁清单 patches/manifest.json")]
    cur = dp.container_shas(files) or {}
    issues = []
    for name, label, status, _ in dp.plan(files, cur):
        if status == "missing":
            issues.append((f"patch:{name}", f"新版本里没有 {name} 了，{label}补丁失效，需要重新适配"))
        elif status == "apply":
            issues.append((f"patch:{name}", f"{label}补丁还没打上（补丁脚本可能没在运行）"))
        elif status == "unknown":
            issues.append((f"patch:{name}", f"上游改了{label}的代码，仓库里还没有这个版本的补丁，{dp.impact(files[name])}（仓库每天自动检测适配，适配后会自动补上）"))
    return issues


def grep_many(strings):
    """一次 docker exec 判断多段文字是否出现在容器源码里。"""
    data = "\n".join(strings).encode()
    r = subprocess.run(["docker", "exec", "-i", CONTAINER, "sh", "-c",
                        'while IFS= read -r s; do grep -rqF -- "$s" /app/danmu_api && echo 1 || echo 0; done'],
                       input=data + b"\n", capture_output=True, timeout=180)
    flags = r.stdout.decode().split()
    if len(flags) != len(strings):
        raise RuntimeError("grep_many failed")
    return {s: f == "1" for s, f in zip(strings, flags)}


def anchor_presence():
    return grep_many([s for _, s, _ in ANCHORS])


def env_keys():
    try:
        with open(ENV) as f:
            keys = [m.group(1) for m in (re.match(r"^([A-Z][A-Z0-9_]+)=", l) for l in f) if m]
    except Exception:
        return {}
    return grep_many(keys) if keys else {}


def sh_quote(s):
    return "'" + s.replace("'", "'\"'\"'") + "'"


def static_issues(st):
    """和基线比：基线里存在、现在消失的日志字样 / 配置项才算问题。"""
    issues = check_patches()
    base = st.setdefault("baseline", {})
    anchors = anchor_presence()
    keys = env_keys()
    if not base.get("anchors"):
        base["anchors"] = anchors
    if not base.get("env"):
        base["env"] = keys
    for desc, s, affects in ANCHORS:
        if base["anchors"].get(s) and not anchors.get(s):
            issues.append((f"anchor:{s}", f"新版本改了「{desc}」的写法，{affects}可能失效，需要适配脚本"))
    lost = [k for k, ok in keys.items() if base["env"].get(k) and not ok]
    if lost:
        issues.append(("env:" + ",".join(sorted(lost)),
                       f"新版本不再认识这些配置项，对应设置不生效了：{'、'.join(sorted(lost))}"))
    # 新增的配置项也记进基线，后面消失了也能发现
    for k, ok in keys.items():
        if ok:
            base["env"][k] = True
    return issues


def api(path, data=None, timeout=90):
    tok = None
    with open(ENV) as f:
        for line in f:
            if line.startswith("TOKEN="):
                tok = line.split("=", 1)[1].strip()
    req = urllib.request.Request(f"{BASE}/{tok}{path}",
                                 data=json.dumps(data).encode() if data is not None else None,
                                 headers={"Content-Type": "application/json", "User-Agent": "danmu-selfcheck"})
    for attempt in (1, 2):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError:
            raise
        except (ConnectionError, urllib.error.URLError) as e:  # 连接断开：可能正赶上容器重启，等一会儿再试一次
            if attempt == 2:
                raise
            log(f"本机请求连接中断（{type(e).__name__}），{RETRY_WAIT_SEC} 秒后重试")
            time.sleep(RETRY_WAIT_SEC)


def functional_issues():
    """本机走一遍 匹配 → 弹幕，并确认日志里出现了脚本要读的那几行。"""
    issues = []
    queries = []
    try:
        with open(WARM_STATE) as f:
            ms = json.load(f).get("matches", {})
        queries = [v["q"] for v in sorted(ms.values(), key=lambda v: -v["t"])][:3]
    except Exception:
        pass
    queries.append("繁花 S01E01")
    since = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    try:
        hit = None
        for q in queries:  # 最近几次播放里有一个能匹配上就算接口正常（有的剧本来就匹配不上）
            m = api("/api/v2/match", {"fileName": q})
            if m.get("isMatched") and m.get("matches"):
                hit = (q, m["matches"][0].get("episodeId"))
                break
        if not hit:
            issues.append(("func:match", f"本机测试匹配 {len(queries)} 个剧名都没匹配上，匹配接口可能有变化"))
        else:
            c = api(f"/api/v2/comment/{hit[1]}?withRelated=true&chConvert=1")
            if not isinstance(c.get("comments"), list) or not c["comments"]:
                issues.append(("func:comment", f"本机测试拉弹幕（{hit[0]}）返回 0 条，弹幕接口可能有变化"))
    except Exception as e:
        issues.append(("func:api", f"本机测试请求失败（{type(e).__name__}），接口地址或返回格式可能变了"))
    time.sleep(2)
    code, out, err = sh(bc.docker_logs_cmd(5, since=since), timeout=60)
    text = out + err
    for desc, s, affects in RUNTIME_ANCHORS:
        if s not in text:
            issues.append((f"logline:{s}", f"测试请求后日志里没出现「{desc}」，{affects}可能失效，需要适配脚本"))
    try:
        d = json.load(open(ANIMES))
        d = json.loads(d) if isinstance(d, str) else d
        if not isinstance(d, list) or (d and "links" not in d[0]):
            raise ValueError
    except Exception:
        issues.append(("file:animes", "缓存文件 .cache/animes 的格式变了，自动修复读不到剧集信息"))
    return issues


def traceback_issues(st):
    issues = []
    offs = st.setdefault("log_offsets", {})
    for name, path in SCRIPT_LOGS.items():
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        start = offs.get(path, size)
        if start > size:
            start = 0  # 日志被轮转
        if size > start:
            with open(path, "rb") as f:
                f.seek(start)
                chunk = f.read(min(size - start, 2_000_000)).decode("utf-8", "replace")
            if "Traceback (most recent call last)" in chunk:
                tail = [l for l in chunk.splitlines() if l.strip()]
                last = next((l for l in reversed(tail) if re.match(r"^\w*(Error|Exception)\b", l)), tail[-1])
                issues.append((f"tb:{name}", f"{name}脚本报错：{last.strip()[:160]}"))
        offs[path] = size
    return issues


# ---------- 主流程 ----------

def alert(st, key, msg, ver, repeat_h=None):
    sent = st.setdefault("alerted", {})
    k = f"{ver}|{key}"
    last = sent.get(k)
    if last and (repeat_h is None or time.time() - last < repeat_h * 3600):
        return
    with open(REPORT, "a") as f:
        f.write(f"{now_s()} 🩺 自检：{msg}\n")
    if push("弹幕服务需要处理", msg):
        sent[k] = time.time()
    elif not bc.notify_configured():
        sent[k] = time.time()  # 没配推送就别每 10 分钟写一遍报告


def run_full(st, ver):
    issues = static_issues(st) + functional_issues()
    return issues


def main():
    if "--test" in sys.argv:
        ok = push("弹幕服务 · 测试推送", "能收到这条，说明自检推送已接通。平时没问题不会打扰你。")
        sys.exit(0 if ok else 1)
    st = load_state()
    if "--status" in sys.argv:
        print(json.dumps({k: v for k, v in st.items() if k != "log_offsets"}, ensure_ascii=False, indent=1))
        return
    running, image, ver = container_info()
    now = time.time()

    if "--full" in sys.argv:
        issues = run_full(st, ver)
        save_state(st)
        print(f"版本 {ver}，完整自检：" + ("全部正常" if not issues else ""))
        for _, msg in issues:
            print(" - " + msg)
        return

    # 1. 容器是否在运行
    if not running:
        st.setdefault("down_since", now)
        if now - st["down_since"] > DOWN_ALERT_MIN * 60:
            alert(st, "down", f"容器 {CONTAINER} 已经 {int((now - st['down_since']) / 60)} 分钟没在运行", "any", repeat_h=6)
        save_state(st)
        return
    st.pop("down_since", None)

    # 2. 脚本报错
    for key, msg in traceback_issues(st):
        alert(st, key, msg, "any", repeat_h=TRACEBACK_REPEAT_H)

    # 3. 版本变化 → 等补丁脚本跑完再完整自检
    if st.get("image") != image or st.get("version") != ver:
        if st.get("image"):
            st["pending"] = {"since": now, "from": st.get("version"), "to": ver}
            log(f"发现更新：{st.get('version')} → {ver}，{GRACE_MIN} 分钟后自检")
        else:
            log(f"首次运行，记录基线：版本 {ver}")
            static_issues(st)
            st["last_static"] = now
        st["image"], st["version"] = image, ver
    pend = st.get("pending")
    if pend and now - pend["since"] >= GRACE_MIN * 60:
        issues = run_full(st, ver)
        log(f"更新后自检（{pend['from']} → {pend['to']}）：{len(issues)} 个问题")
        for key, msg in issues:
            alert(st, key, f"更新到 {ver} 后：{msg}", ver)
        if not issues:
            # 新版本一切正常：把它当作新基线
            st["baseline"] = {}
            static_issues(st)
        st.pop("pending", None)
        st["last_static"] = now
        st["suspect"] = []
    elif not pend and now - st.get("last_static", 0) >= STATIC_EVERY_MIN * 60:
        # 4. 每小时静态检查：连续两次都有的问题才推送
        issues = static_issues(st)
        keys = [k for k, _ in issues]
        for key, msg in issues:
            if key in st.get("suspect", []):
                alert(st, key, msg, ver)
        st["suspect"] = keys
        st["last_static"] = now
    save_state(st)


if __name__ == "__main__":
    main()
