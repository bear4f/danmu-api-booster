#!/usr/bin/env python3
"""给 danmu-api 容器打"弹幕抓取提速"等补丁，并在镜像更新后自动补上（cron 每 5 分钟）。

补丁清单在 patches/manifest.json：每个文件按"上游原版 sha256 → 补丁版文件"记录，
可以同时有多个上游版本的补丁。每个文件单独判断：
- 已是某个补丁版：不动。
- 是清单里某个上游原版：拷入对应补丁版，最后统一重启一次容器。
- 是本仓库打过、但仓库里已经改过的旧补丁版：对照镜像里的原版文件，换成新补丁版。
- 是清单里标明不需要补丁的版本（compatible）：不动。
- 都不是（上游改了这个文件，仓库还没适配）：不动，只提醒一次；仓库适配后自动更新会补上。

补丁内容见 PORTING.md。
"""
import hashlib
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import boostconf as bc  # noqa: E402

APP_DIR = "/app/danmu_api"
STATE = f"{bc.CACHE}/patch-state.json"
MARK = "补丁]"  # 每个补丁版文件的注释里都有，用来认出"这个文件是本仓库改过的"


def sha_file(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def container_path(name, info):
    return f"{APP_DIR}/{info.get('dir', 'sources')}/{name}"


def impact(info):
    """没有补丁时的影响，用在提醒里。"""
    return info.get("impact") or f"{info['label']}弹幕首次加载会变慢"


def container_shas(files):
    r = subprocess.run(["docker", "exec", bc.CONTAINER, "sha256sum"] + [container_path(n, i) for n, i in files.items()],
                       capture_output=True, text=True, timeout=30)
    if r.returncode not in (0, 1) or not r.stdout:
        return None  # 容器没在跑
    return {os.path.basename(p): h for h, p in (l.split() for l in r.stdout.splitlines() if l.strip())}


def image_sha(name, info):
    """容器里的文件带本仓库的补丁标记时，返回镜像里原版文件的 sha256；不是本仓库改过的返回 None。"""
    path = container_path(name, info)
    if subprocess.run(["docker", "exec", bc.CONTAINER, "grep", "-qF", MARK, path], capture_output=True, timeout=30).returncode != 0:
        return None
    img = subprocess.run(["docker", "inspect", "-f", "{{.Image}}", bc.CONTAINER], capture_output=True, text=True, timeout=30).stdout.strip()
    r = subprocess.run(["docker", "run", "--rm", "--network", "none", "--entrypoint", "sha256sum", img, path],
                       capture_output=True, text=True, timeout=60)
    return r.stdout.split()[0] if r.returncode == 0 and r.stdout else None


def plan(files, cur):
    """返回 [(文件名, 中文名, 状态, 补丁文件路径)]，状态：patched / ok（不需要补丁）/ apply / unknown / missing。"""
    out = []
    for name, info in files.items():
        h = cur.get(name)
        variants = info.get("variants", {})
        patched = {sha_file(os.path.join(bc.PATCH_DIR, v["file"])): v["file"] for v in variants.values()}
        if h is None:
            out.append((name, info["label"], "missing", None))
        elif h in patched:
            out.append((name, info["label"], "patched", None))
        elif h in info.get("compatible", {}):
            out.append((name, info["label"], "ok", None))
        elif h in variants:
            out.append((name, info["label"], "apply", os.path.join(bc.PATCH_DIR, variants[h]["file"])))
        else:
            orig = image_sha(name, info)
            if orig in variants:
                out.append((name, info["label"], "apply", os.path.join(bc.PATCH_DIR, variants[orig]["file"])))
            else:
                out.append((name, info["label"], "unknown", h))
    return out


def main():
    files = bc.manifest()
    if not files:
        bc.log("补丁清单为空或读不到")
        return
    cur = container_shas(files)
    if cur is None:
        return
    st = bc.load_json(STATE, {})
    warned = st.get("warned", {}) if isinstance(st.get("warned"), dict) else {}
    applied = []
    for name, label, status, extra in plan(files, cur):
        if status == "apply":
            subprocess.run(["docker", "cp", extra, f"{bc.CONTAINER}:{container_path(name, files[name])}"], check=True, timeout=60)
            applied.append(label)
            warned.pop(name, None)
        elif status in ("patched", "ok"):
            warned.pop(name, None)
        elif status == "unknown" and warned.get(name) != extra:
            bc.report(f"⚠️ 上游更新了{label}的代码（{name}），仓库里还没有适配这个版本的补丁，暂不打；"
                      f"{impact(files[name])}，仓库适配后会自动补上")
            warned[name] = extra
    if applied:
        subprocess.run(["docker", "restart", bc.CONTAINER], capture_output=True, timeout=120)
        bc.report(f"🧩 已给{'、'.join(applied)}打上补丁，容器已重启")
    bc.save_json(STATE, {"warned": warned})


if __name__ == "__main__":
    main()
