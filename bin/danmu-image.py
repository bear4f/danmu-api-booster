#!/usr/bin/env python3
"""danmu-api 镜像"先适配再升级"（cron 每 6 小时，在脚本自动更新之后运行；也可 danmu-booster upgrade 手动运行）。

1. 查 Docker Hub 上 latest 的摘要，和正在跑的镜像一样就结束。
2. 按摘要拉下新镜像（不动本地的 latest 标签），取出源码检查：补丁有没有对应版本、脚本依赖的日志字样
   和配置项还在不在。不通过就继续用旧版，等仓库适配；超过 36 小时还没适配时推送一次。
3. 通过才升级：记下几条锁定规则现在匹配到哪一集 → 用 compose 重建容器 → 打补丁 → 再匹配一遍对比。
   服务起不来、补丁没打上或匹配结果变了，就退回旧镜像并推送说明；仓库更新前不再自动尝试这个版本。

booster.conf 的 AUTO_UPGRADE：1 自动升级 / 0 只手动升级。没写这一项时：容器是用本仓库的安装脚本装的
（带 <容器名>-watchtower）就接管过来（停掉这个 watchtower，写入 AUTO_UPGRADE=1），否则当作 0。

手动：danmu-booster upgrade            立即检查，适配好了就升级（不看 AUTO_UPGRADE 和失败记录）
      danmu-booster upgrade --force    没适配也升级（对不上的补丁会跳过）
      danmu-booster upgrade --rollback 退回上一个镜像
"""
import fcntl
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import boostconf as bc  # noqa: E402

REPO = "logvar/danmu-api"
LATEST = f"{REPO}:latest"
PREVIOUS = f"{REPO}:booster-previous"
STATE = f"{bc.CACHE}/image-state.json"
PATCH_LOCK = "/run/danmu-patch.lock"
WAIT_ADAPT_H = 36   # 新版出来多久还没适配才推送
PROBE_RULES = 6     # 升级前后对比几条规则
ACCEPT = ", ".join(["application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json",
                    "application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json"])


def run(cmd, timeout=120, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kw)


def patch_mod():
    spec = importlib.util.spec_from_file_location("danmu_patch", os.path.join(bc.HOME, "bin", "danmu-patch.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------- 镜像 ----------

def container():
    r = run(["docker", "inspect", bc.CONTAINER])
    return json.loads(r.stdout)[0] if r.returncode == 0 else None


def follows_latest(c):
    """只管跟着 Docker Hub latest 走的容器；固定了版本号或换了仓库的不动。"""
    return re.sub(r"^docker\.io/", "", c["Config"]["Image"]) in (REPO, LATEST)


def remote_digest():
    url = f"https://auth.docker.io/token?service=registry.docker.io&scope=repository:{REPO}:pull"
    with urllib.request.urlopen(url, timeout=30) as r:
        tok = json.loads(r.read())["token"]
    req = urllib.request.Request(f"https://registry-1.docker.io/v2/{REPO}/manifests/latest", method="HEAD",
                                 headers={"Authorization": f"Bearer {tok}", "Accept": ACCEPT})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.headers["Docker-Content-Digest"]


def booster_commit():
    try:
        with open(os.path.join(bc.HOME, ".commit")) as f:
            return f.read().strip()
    except OSError:
        return ""


def image_info(ref):
    r = run(["docker", "image", "inspect", ref])
    return json.loads(r.stdout)[0] if r.returncode == 0 else None


def has_digest(ref, digest):
    info = image_info(ref)
    return bool(info) and any(d.endswith("@" + digest) for d in info.get("RepoDigests") or [])


def drop_image(image_id, keep):
    """删掉不再用的旧镜像。还有别的标签或容器在用时 docker 会拒绝，正好不删。"""
    if image_id and image_id not in keep:
        run(["docker", "image", "rm", image_id])


def version_in(src):
    try:
        with open(os.path.join(src, bc.compat().get("version_file", "configs/globals.js")), encoding="utf-8") as f:
            m = re.search(r"VERSION:\s*'([^']+)'", f.read())
        return m.group(1) if m else "?"
    except OSError:
        return "?"


def inspect_source(ref):
    """取出镜像里的源码检查。返回 (版本号, [对不上的地方])。"""
    sha_file = patch_mod().sha_file
    with tempfile.TemporaryDirectory() as tmp:
        r = run(["docker", "create", ref])
        if r.returncode != 0:
            raise RuntimeError("docker create 失败：" + r.stderr.strip()[-200:])
        cid = r.stdout.strip()
        try:
            run(["docker", "cp", f"{cid}:/app/danmu_api", tmp], timeout=300, check=True)
        finally:
            run(["docker", "rm", cid])
        src = os.path.join(tmp, "danmu_api")
        bad = []
        for name, info in bc.manifest().items():
            path = os.path.join(src, info.get("dir", "sources"), name)
            if not os.path.isfile(path):
                bad.append(f"{info['label']}的文件没了（{name}）")
                continue
            h = sha_file(path)
            if h not in info.get("variants", {}) and h not in info.get("compatible", {}):
                bad.append(f"{info['label']}的代码变了（{name}）")
        text = []
        for root, _, names in os.walk(src):
            for n in names:
                if n.endswith((".js", ".mjs", ".json")):
                    with open(os.path.join(root, n), encoding="utf-8", errors="replace") as f:
                        text.append(f.read())
        text = "\n".join(text)
        bad += [f"找不到{a['desc']}" for a in bc.compat().get("anchors", []) if a["text"] not in text]
        bad += [f"没有配置项 {k}" for k in bc.compat().get("env_keys", []) if k not in text]
        return version_in(src), bad


def running_version():
    path = "/app/danmu_api/" + bc.compat().get("version_file", "configs/globals.js")
    m = re.search(r"VERSION:\s*'([^']+)'", run(["docker", "exec", bc.CONTAINER, "cat", path]).stdout)
    return m.group(1) if m else "?"


# ---------- 重建容器 ----------

def compose_cmd(c):
    """从容器标签找回 compose 项目。返回 (命令前缀, 服务名, 工作目录, 是否 v1)；不是 compose 起的返回 None。"""
    lb = c["Config"].get("Labels") or {}
    project, service = lb.get("com.docker.compose.project"), lb.get("com.docker.compose.service")
    wd = lb.get("com.docker.compose.project.working_dir") or ""
    files = [os.path.join(wd, f) for f in (lb.get("com.docker.compose.project.config_files") or "").split(",") if f]
    if not project or not service or not files or not all(os.path.isfile(f) for f in files):
        return None
    if run(["docker", "compose", "version"]).returncode == 0:
        cmd, v1 = ["docker", "compose"], False
    elif run(["sh", "-c", "command -v docker-compose"]).returncode == 0:
        cmd, v1 = ["docker-compose"], True
    else:
        return None
    for f in files:
        cmd += ["-f", f]
    env_file = lb.get("com.docker.compose.project.environment_file")
    if env_file and not v1 and all(os.path.isfile(f) for f in env_file.split(",")):
        for f in env_file.split(","):
            cmd += ["--env-file", f]
    return cmd + ["-p", project], service, wd or os.path.dirname(files[0]), v1


def recreate(comp):
    cmd, service, wd, v1 = comp
    if v1:  # docker-compose v1 直接重建会报 KeyError: 'ContainerConfig'，要先删再起
        run(cmd + ["rm", "-sf", service], timeout=180, cwd=wd)
    r = run(cmd + ["up", "-d", "--no-deps", service], timeout=300, cwd=wd)
    if r.returncode != 0:
        raise RuntimeError("compose 重建失败：" + (r.stderr or r.stdout).strip()[-300:])


def wait_up(seconds=120):
    end = time.time() + seconds
    while time.time() < end:
        try:
            urllib.request.urlopen(bc.API_BASE + "/", timeout=10).read()
            return True
        except urllib.error.HTTPError:
            return True
        except Exception:
            time.sleep(3)
    return False


# ---------- 升级前后对比 ----------

def search_ok():
    for i in range(3):
        try:
            if bc.api(bc.token(), "/api/v2/search/anime?keyword=" + urllib.parse.quote("繁花"), timeout=90).get("animes"):
                return True
        except Exception:
            pass
        if i < 2:
            time.sleep(5)
    return False


def probe_queries():
    """挑几条锁定规则来对比：目标带季号的优先（最容易受上游匹配逻辑影响），其余取最近写入的。"""
    rows = []
    for r in bc.env_get("AUTO_MATCH_MAPPING_TABLE").strip('"').split(";"):
        left, _, right = r.partition("->")
        m = re.match(r"^\s*(.+? S\d+E\d+)", left)
        if m and right:
            rows.append((m.group(1).strip(), bool(re.search(r"第\s*[二三四五六七八九十\d]+\s*季", right))))
    rows.reverse()
    picked = [q for q, season in rows if season][:PROBE_RULES // 2 + 1]
    return (picked + [q for q, _ in rows if q not in picked])[:PROBE_RULES]


def fingerprint(q):
    """匹配结果的要点：年份 + 期/集号。同一季在不同平台标题写法不同，所以不比完整标题。查不到返回 None。"""
    try:
        m = (bc.api(bc.token(), "/api/v2/match", {"fileName": q}, timeout=120).get("matches") or [None])[0]
    except Exception:
        return None
    if not m:
        return None
    year = re.search(r"\((\d{4})\)", m.get("animeTitle") or "")
    ep = re.sub(r"^【[^】]*】\s*", "", m.get("episodeTitle") or "")
    num = re.search(r"第\s*0*(\d+)\s*[集期话回]\s*([上中下]?)", ep) or re.search(r"(?:^|\D)0*(\d{1,3})()(?!\d)", ep)
    return (year.group(1) if year else "", num.groups() if num else ep[:20])


def changed_matches(before):
    """返回升级后结果变了的规则。源偶尔抽风，所以不一致的过一会儿再试一次。"""
    bad = [q for q, v in before.items() if fingerprint(q) != v]
    if bad:
        time.sleep(20)
        bad = [q for q in bad if fingerprint(q) != before[q]]
    return bad


# ---------- 升级 / 退回 ----------

def switch(comp, image_id):
    """latest 指向 image_id，重建容器并打补丁。"""
    run(["docker", "tag", image_id, LATEST], check=True)
    recreate(comp)
    if not wait_up():
        raise RuntimeError("新容器 2 分钟内没有响应")
    r = run([sys.executable, os.path.join(bc.HOME, "bin", "danmu-patch.py")], timeout=400)
    if r.returncode != 0:
        raise RuntimeError("补丁脚本出错：" + r.stderr.strip()[-200:])
    if not wait_up():
        raise RuntimeError("打补丁后 2 分钟内没有响应")


def check_after(before, force):
    mod = patch_mod()
    files = bc.manifest()
    left = [label for _, label, st, _ in mod.plan(files, mod.container_shas(files) or {}) if st not in ("patched", "ok")]
    if left and not force:
        raise RuntimeError("补丁没打上：" + "、".join(left))
    if not search_ok():
        raise RuntimeError("搜索没有结果")
    bad = changed_matches(before)
    # 只有一条变了可能是片源自己更新，两条以上（或总共就这几条）才算新版的问题
    if bad and (len(bad) >= 2 or len(before) <= 2):
        raise RuntimeError(f"{len(bad)}/{len(before)} 条锁定规则匹配结果变了（{'、'.join(bad[:3])}）")
    return bad


def upgrade(c, comp, new_id, ver, old_ver, force):
    """返回 (是否成功, 说明)。失败时已退回旧镜像。"""
    old_id = c["Image"]
    if not search_ok():
        return None, "现在的版本搜索就没有结果（可能是网络或片源问题），这次先不升级"
    before = {q: v for q, v in ((q, fingerprint(q)) for q in probe_queries()) if v}
    prev = image_info(PREVIOUS)
    with open(PATCH_LOCK, "w") as lock:  # 和每 5 分钟的补丁任务互斥
        fcntl.flock(lock, fcntl.LOCK_EX)
        run(["docker", "tag", old_id, PREVIOUS], check=True)
        try:
            switch(comp, new_id)
            odd = check_after(before, force)
        except Exception as e:
            why = str(e) or type(e).__name__
            bc.log(f"升级到 {ver} 失败：{why}，退回 {old_ver}")
            if prev:
                run(["docker", "tag", prev["Id"], PREVIOUS])
            try:
                switch(comp, old_id)
            except Exception as e2:
                return False, f"{why}；退回 {old_ver} 也失败（{e2}），请尽快登录服务器检查"
            return False, f"{why}；已退回 {old_ver}，服务正常"
    if prev:
        drop_image(prev["Id"], {old_id, new_id})
    note = f"，锁定规则抽查 {len(before) - len(odd)}/{len(before)} 条一致" if before else ""
    return True, f"{old_ver} → {ver}，补丁已打上{note}"


def rollback(c, comp):
    prev = image_info(PREVIOUS)
    if not prev or prev["Id"] == c["Image"]:
        print("没有可以退回的旧镜像")
        return 1
    st = bc.load_json(STATE, {})
    cur = image_info(c["Image"]) or {}
    old_ver = running_version()
    with open(PATCH_LOCK, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        switch(comp, prev["Id"])
        run(["docker", "tag", c["Image"], PREVIOUS])
    for d in cur.get("RepoDigests") or []:
        st.setdefault("bad", {})[d.split("@")[-1]] = {"why": "手动退回"}
    bc.save_json(STATE, st)
    bc.report(f"↩️ 已手动把 danmu-api 从 {old_ver} 退回 {running_version()}，{old_ver} 不再自动升级")
    return 0


# ---------- watchtower ----------

def watchtowers(c):
    """会更新本容器的 watchtower：[(名字, 是不是本仓库安装脚本装的)]。"""
    project = (c["Config"].get("Labels") or {}).get("com.docker.compose.project")
    out = []
    names = run(["docker", "ps", "--format", "{{.Names}} {{.Image}}"]).stdout.splitlines()
    for name in [l.split()[0] for l in names if "watchtower" in l.lower()]:
        w = json.loads(run(["docker", "inspect", name]).stdout)[0]
        cfg = w["Config"]
        if "watchtower" not in cfg["Image"]:
            continue
        args = cfg.get("Cmd") or []
        targets = [a for a in args if not a.startswith("-") and not re.fullmatch(r"[\d.]+[smh]?", a)]
        lb = cfg.get("Labels") or {}
        ours = (name == f"{bc.CONTAINER}-watchtower" and targets == [bc.CONTAINER] and bool(project)
                and lb.get("com.docker.compose.project") == project
                and lb.get("com.docker.compose.service") == "watchtower")
        if not targets or bc.CONTAINER in targets:
            out.append((name, ours))
    return out


def set_conf(key, val):
    with open(bc.CONF_PATH, encoding="utf-8") as f:
        lines = [l for l in f.read().splitlines() if not l.startswith(key + "=")]
    tmp = bc.CONF_PATH + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(lines + [f"{key}={val}"]) + "\n")
    os.replace(tmp, bc.CONF_PATH)


def settle_watchtower(c, comp, st):
    """返回是否开启自动升级；开启时停掉安装脚本装的 watchtower，免得它抢在适配前升级。"""
    mode = bc.C["AUTO_UPGRADE"]
    if mode == "0":
        return False
    wts = watchtowers(c)
    ours = [n for n, o in wts if o]
    if mode != "1" and not (ours and comp):
        return False
    for n in ours:
        run(["docker", "rm", "-f", n])
        bc.report(f"🔁 已停掉 {n}：danmu-api 改由 danmu-booster 在适配好之后再升级")
    if mode != "1":
        set_conf("AUTO_UPGRADE", "1")
        bc.push("弹幕服务 · 升级方式已更改", "danmu-api 出新版后，等补丁适配好、检查通过才自动升级；"
                "没适配好就继续用旧版。原来的 watchtower 已停用。")
    others = [n for n, o in wts if not o]
    if others and st.get("warned_watchtower") != others:
        st["warned_watchtower"] = others
        bc.push("弹幕服务需要处理", f"{'、'.join(others)} 也在自动更新 danmu-api，可能抢在适配前升级。"
                f"请让它跳过 {bc.CONTAINER}。")
    return True


# ---------- 主流程 ----------

def status():
    st = bc.load_json(STATE, {})
    c = container()
    mode = {"1": "适配后自动升级", "0": "只手动升级（danmu-booster upgrade）"}.get(bc.C["AUTO_UPGRADE"], "未设置，按手动处理")
    print(f"danmu-api 版本: {running_version() if c else '容器不在'}   升级方式: {mode}")
    if st.get("note"):
        print(f"  {st['note']}")


def main():
    if "--status" in sys.argv:
        return status()
    manual, force = "--now" in sys.argv, "--force" in sys.argv
    say = print if manual or "--rollback" in sys.argv else bc.log
    c = container()
    if not c:
        return say(f"找不到容器 {bc.CONTAINER}")
    if not follows_latest(c):
        return say(f"容器用的镜像是 {c['Config']['Image']}，不是 {LATEST}，不自动升级") if manual else None
    comp = compose_cmd(c)
    if "--rollback" in sys.argv:
        return rollback(c, comp) if comp else say("容器不是用 docker compose 启动的，请手动退回")
    st = bc.load_json(STATE, {})
    auto = settle_watchtower(c, comp, st)
    bc.save_json(STATE, st)
    if not auto and not manual:
        return
    try:
        digest = remote_digest()
    except Exception as e:
        return say(f"查询 Docker Hub 失败：{type(e).__name__}")
    if has_digest(c["Image"], digest):
        st["note"] = ""
        bc.save_json(STATE, st)
        return say(f"已是最新版 {running_version()}")
    failed = st.get("bad", {}).get(digest)
    if failed and not manual and failed.get("commit") in (None, booster_commit()):
        return  # 手动退回的、或失败后仓库还没更新过的，不再自动尝试
    ref = f"{REPO}@{digest}"
    if not image_info(ref):
        say("发现新镜像，正在下载…")
        r = run(["docker", "pull", "-q", ref], timeout=900)
        if r.returncode != 0:
            return say("下载新镜像失败：" + r.stderr.strip()[-200:])
    new_id = image_info(ref)["Id"]
    pending = st.get("pending") or {}
    if pending.get("digest") != digest:
        drop_image(pending.get("id"), {new_id, c["Image"], (image_info(PREVIOUS) or {}).get("Id")})
        pending = {"digest": digest, "id": new_id, "since": time.time()}
        st["pending"] = pending
    ver, bad = inspect_source(ref)
    old_ver = running_version()
    if bad and not force:
        st["note"] = f"新版 {ver} 还没适配（{'；'.join(bad)}），继续用 {old_ver}"
        if time.time() - pending["since"] > WAIT_ADAPT_H * 3600 and not pending.get("pushed"):
            pending["pushed"] = True
            bc.push("弹幕服务 · 新版暂不升级", f"danmu-api {ver} 还没适配：{'；'.join(bad)}。继续用 {old_ver}，不影响使用；"
                    "适配合并后会自动升级（仓库里可能有等你合并的 PR）。")
        bc.save_json(STATE, st)
        return say(st["note"])
    if not comp:
        st["note"] = f"新版 {ver} 可以升级；容器不是用 docker compose 启动的，需要你手动重建"
        if not pending.get("pushed"):
            pending["pushed"] = True
            bc.push("弹幕服务 · 可以升级", f"danmu-api {ver} 已适配。容器不是用 docker compose 启动的，不能自动升级，请手动重建。")
        bc.save_json(STATE, st)
        return say(st["note"])
    bc.save_json(STATE, st)
    say(f"升级 {old_ver} → {ver} …")
    ok, msg = upgrade(c, comp, new_id, ver, old_ver, force)
    if ok is None:
        st["note"] = msg
    elif ok:
        st.pop("pending", None)
        st.get("bad", {}).pop(digest, None)
        st["note"] = ""
        bc.report(f"⬆️ danmu-api 已升级：{msg}")
        if bc.C["NOTIFY_UPDATES"] == "1":
            bc.push("弹幕服务 · 已升级", f"danmu-api {msg}。")
    else:
        st.setdefault("bad", {})[digest] = {"why": msg, "commit": booster_commit()}
        st["note"] = f"升级到 {ver} 没成功：{msg}"
        bc.report(f"⚠️ danmu-api 升级到 {ver} 没成功：{msg}")
        bc.push("弹幕服务 · 升级没成功", f"danmu-api {ver}：{msg}。仓库更新前不再自动尝试，也可以手动运行 danmu-booster upgrade。")
    bc.save_json(STATE, st)
    say(msg)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main() or 0)
