"""所有脚本共用的配置和小工具。

配置文件：/opt/danmu-booster/booster.conf（可用环境变量 BOOSTER_CONF 换位置），KEY=VALUE 一行一个。
没写的项用下面 DEFAULTS 里的默认值；安装脚本会自动探测并写好。
"""
import datetime as dt
import glob
import gzip
import json
import os
import re
import subprocess
import time
import urllib.parse
import urllib.request

HOME = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONF_PATH = os.environ.get("BOOSTER_CONF", os.path.join(HOME, "booster.conf"))

DEFAULTS = {
    "DANMU_DIR": "/opt/danmu-api",          # danmu-api 的目录：里面有 config/.env 和 .cache
    "CONTAINER": "danmu-api",               # danmu-api 容器名
    "API_BASE": "http://127.0.0.1:9321",    # 本机访问 danmu-api 的地址（不经过反代）
    "ACCESS_LOG": "",                       # 反代访问日志路径（nginx / NPM 格式）；留空则读容器日志
    "SELF_IPS": "",                         # 本机公网 IP 等，逗号分隔；这些 IP 的请求不算播放器
    "TMDB_PROXY": "",                       # 查 TMDB 用的 HTTP 代理，留空直连
    "NOTIFY": "",                           # 推送：telegram / bark / ntfy，留空不推送
    "TG_TOKEN": "", "TG_CHAT": "", "BARK_URL": "", "NTFY_URL": "",
    "NOTIFY_UPDATES": "1",                  # 脚本自动更新后推送一条说明
    "AUTO_UPDATE": "1",                     # 每天从仓库更新脚本和补丁
    "AUTO_UPGRADE": "",                     # danmu-api 镜像：1 适配好后自动升级 / 0 只手动升级；没写见 danmu-image.py
    "REPO": "bear4f/danmu-api-booster",
    "BRANCH": "main",
    "HANJUTV_HEAL": "1",                    # 韩剧源被限流时自动重启容器
    "PRECHECK": "1",                        # 播放一部剧后，空闲时先核对这一季最新一集和前后两季
    "COUNT_CHECK": "1",                     # 每季首播和预检时比较各平台弹幕数，有平台多三成以上（至少多 500 条）就换
    "COUNT_CHECK_SKIP": "",                 # 不比较弹幕数的剧名（你指定了平台的剧），逗号分隔
    "NAME": "",                             # 服务器名字，多台时加在推送标题前，如 新加坡
}


def _load():
    conf = dict(DEFAULTS)
    try:
        with open(CONF_PATH, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    conf[k.strip()] = v.strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    return conf


C = _load()
DANMU_DIR = C["DANMU_DIR"].rstrip("/")
CONTAINER = C["CONTAINER"]
API_BASE = C["API_BASE"].rstrip("/")
ENV = f"{DANMU_DIR}/config/.env"
CACHE = f"{DANMU_DIR}/.cache"
ANIMES = f"{CACHE}/animes"
REPORT = f"{DANMU_DIR}/autofix-report.log"
PATCH_DIR = os.path.join(HOME, "patches")
COMPAT = os.path.join(HOME, "compat.json")
LOG_DIR = "/var/log"
EXCLUDE_IP_PREFIXES = ("127.", "172.", "::1", "::ffff:127.", "::ffff:172.") + tuple(
    ip.strip() for ip in C["SELF_IPS"].split(",") if ip.strip())


def now_s():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def log(msg):
    print(now_s(), msg, flush=True)


def env_get(key, default=""):
    try:
        with open(ENV, encoding="utf-8") as f:
            for line in f:
                if line.startswith(key + "="):
                    return line.split("=", 1)[1].strip()
    except FileNotFoundError:
        pass
    return default


def token():
    tok = env_get("TOKEN")
    if not tok:
        raise SystemExit(f"TOKEN not found in {ENV}")
    return tok


def api(tok, path, data=None, timeout=180, ua="danmu-booster"):
    body = json.dumps(data).encode() if data is not None else None
    headers = {"User-Agent": ua}
    if body:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"{API_BASE}/{tok}{path}", data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def report(msg, dry=False):
    line = f"{now_s()} {'[试运行] ' if dry else ''}{msg}"
    print(line, flush=True)
    if not dry:
        with open(REPORT, "a", encoding="utf-8") as f:
            f.write(line + "\n")


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return json.loads(data) if isinstance(data, str) else data
    except (OSError, ValueError):
        return default


def save_json(path, data, indent=None):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=indent)
    os.replace(tmp, path)


def compat():
    return load_json(COMPAT, {})


def manifest():
    return load_json(os.path.join(PATCH_DIR, "manifest.json"), {}).get("files", {})


# ---------- 推送 ----------

def push(title, body):
    """推送到手机。返回 True 表示已推送；没配置推送时只打印。"""
    conf = _load()
    kind = conf.get("NOTIFY", "").lower()
    if conf.get("NAME"):
        title = f"[{conf['NAME']}] {title}"
    try:
        if kind == "bark" and conf.get("BARK_URL"):
            data = json.dumps({"title": title, "body": body, "group": "弹幕服务"}).encode()
            req = urllib.request.Request(conf["BARK_URL"].rstrip("/") + "/", data=data,
                                         headers={"Content-Type": "application/json; charset=utf-8"})
        elif kind == "telegram" and conf.get("TG_TOKEN") and conf.get("TG_CHAT"):
            data = urllib.parse.urlencode({"chat_id": conf["TG_CHAT"], "text": f"{title}\n\n{body}"}).encode()
            req = urllib.request.Request(f"https://api.telegram.org/bot{conf['TG_TOKEN']}/sendMessage", data=data)
        elif kind == "ntfy" and conf.get("NTFY_URL"):
            u = urllib.parse.urlparse(conf["NTFY_URL"])
            data = json.dumps({"topic": u.path.strip("/"), "title": title, "message": body}).encode()
            req = urllib.request.Request(f"{u.scheme}://{u.netloc}/", data=data,
                                         headers={"Content-Type": "application/json"})
        else:
            log(f"未配置推送（{CONF_PATH}），只记录：{title} | {body}")
            return False
        with urllib.request.urlopen(req, timeout=20) as r:
            r.read()
        log(f"已推送：{title} | {body}")
        return True
    except Exception as e:
        log(f"推送失败（{type(e).__name__}）：{title} | {body}")
        return False


def notify_configured():
    return bool(_load().get("NOTIFY"))


# ---------- 播放器请求 ----------

def is_external(ip):
    return bool(ip) and not ip.startswith(EXCLUDE_IP_PREFIXES)


_TS = re.compile(r"\[(\d{2}/\w{3}/\d{4}:\d{2}:\d{2}:\d{2}) ([+-]\d{4})\]")
_PATH = re.compile(r"(/[^\s\"/]+/api/v2/[^\s\"]+)")
_NPM_IP = re.compile(r"\[Client ([0-9a-fA-F:.]+)\]")
_LEAD_IP = re.compile(r"^([0-9a-fA-F:.]+) ")
_D_URL = re.compile(r"^(\S+) .*\[server\] request url: \"?([^\"\s]+)")
_D_IP = re.compile(r"\[server\] client ip: (\S+)")
RENUM = re.compile(r"\[编号补丁\] 弹幕编号 (\d+) 改为 (\d+|无)")


def renumber(path, old, new):
    """编号补丁把播放器"上一集编号 + 1"换成了真正的下一集：路径里也换成实际给出的编号；没有下一集时去掉编号。"""
    return re.sub(rf"(/api/v2/comment/){old}(?=$|[?/])", r"\g<1>" + ("" if new == "无" else new), path)


def _parse_access_line(line):
    m, p = _TS.search(line), _PATH.search(line)
    if not m or not p:
        return None
    ts = dt.datetime.strptime(f"{m.group(1)} {m.group(2)}", "%d/%b/%Y:%H:%M:%S %z").astimezone(dt.timezone.utc)
    ipm = _NPM_IP.search(line) or _LEAD_IP.match(line)
    ua = " ".join(re.findall(r'"([^"]*)"', line[p.end() + 1:]))  # 路径之后的引号字段（含 UA）
    return ts, p.group(1), ipm.group(1) if ipm else "", ua


def tail_lines(minutes):
    """docker logs 只带 --since 会从头扫整个日志文件（日志大了每次十几秒），所以同时限定 --tail。
    按每分钟最多约 3000 行估算，足够覆盖时间窗口。"""
    return str(max(20000, int(minutes * 3000)))


def docker_logs_cmd(minutes, timestamps=False, since=None):
    cmd = ["docker", "logs"] + (["-t"] if timestamps else [])
    cmd += ["--since", since or f"{int(minutes)}m", "--tail", tail_lines(minutes), CONTAINER]
    return cmd


def _docker_requests(minutes):
    try:
        r = subprocess.run(docker_logs_cmd(minutes, timestamps=True),
                           capture_output=True, timeout=90)
    except Exception:
        return []
    out, pending = [], None
    for line in (r.stdout + r.stderr).decode("utf-8", "replace").splitlines():
        m = _D_URL.search(line)
        if m:
            try:
                ts = dt.datetime.fromisoformat(m.group(1)[:26].rstrip("Z")).replace(tzinfo=dt.timezone.utc)
            except ValueError:
                pending = None
                continue
            u = urllib.parse.urlparse(m.group(2))
            if "/api/v2/" not in u.path:
                pending = None
                continue
            pending = [ts, u.path + ("?" + u.query if u.query else ""), "", ""]
            out.append(pending)
            continue
        m = RENUM.search(line)
        if m:
            row = next((x for x in reversed(out) if f"/api/v2/comment/{m.group(1)}" in x[1]), None)
            if row:
                row[1] = renumber(row[1], *m.groups())
            continue
        m = _D_IP.search(line)
        if m and pending is not None and not pending[2]:
            pending[2] = m.group(1)
            pending = None
    return [tuple(x) for x in out]


def recent_requests(minutes, all_rotated=False, external_only=True):
    """最近 N 分钟的 /api/v2 请求：[(UTC 时间, 路径, 客户端 IP, UA)]。

    配了 ACCESS_LOG 就读反代日志（all_rotated=True 时连 .1 .gz 等轮转文件一起读），
    否则读容器日志（容器日志里没有 UA）。external_only 去掉本机和容器网桥的请求。
    """
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=minutes)
    access = C["ACCESS_LOG"]
    rows = []
    if access:
        paths = sorted(glob.glob(access + "*")) if all_rotated else [access]
        for path in paths:
            opener = gzip.open if path.endswith(".gz") else open
            try:
                with opener(path, "rb") as f:
                    if not all_rotated and not path.endswith(".gz"):
                        f.seek(0, 2)
                        f.seek(max(0, f.tell() - 3_000_000))
                    for raw in f:
                        row = _parse_access_line(raw.decode("utf-8", "replace"))
                        if row and row[0] >= cutoff:
                            rows.append(row)
            except OSError:
                continue
    else:
        rows = [r for r in _docker_requests(minutes + 1) if r[0] >= cutoff]
    if external_only:
        rows = [r for r in rows if is_external(r[2]) or (access and not r[2])]
    rows.sort(key=lambda r: r[0])
    return rows
