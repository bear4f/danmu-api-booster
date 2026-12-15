#!/usr/bin/env python3
"""给 danmu-api 容器打"弹幕抓取提速"补丁，并在镜像更新后自动补上（cron 每 5 分钟）。

补丁清单在 patches/manifest.json：每个文件按"上游原版 sha256 → 补丁版文件"记录，
可以同时有多个上游版本的补丁。每个文件单独判断：
- 已是某个补丁版：不动。
- 是清单里某个上游原版：拷入对应补丁版，最后统一重启一次容器。
- 都不是（上游改了这个文件，仓库还没适配）：不动，只提醒一次；仓库适配后自动更新会补上。

补丁内容见 PORTING.md。
"""
import hashlib
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import boostconf as bc  # noqa: E402

SRC_DIR = "/app/danmu_api/sources"
STATE = f"{bc.CACHE}/patch-state.json"


def sha_file(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def container_shas(names):
    r = subprocess.run(["docker", "exec", bc.CONTAINER, "sha256sum"] + [f"{SRC_DIR}/{n}" for n in names],
                       capture_output=True, text=True, timeout=30)
    if r.returncode not in (0, 1) or not r.stdout:
        return None  # 容器没在跑
    return {os.path.basename(p): h for h, p in (l.split() for l in r.stdout.splitlines() if l.strip())}


def plan(files, cur):
    """返回 [(文件名, 中文名, 状态, 补丁文件路径)]，状态：patched / apply / unknown / missing。"""
    out = []
    for name, info in files.items():
        h = cur.get(name)
        variants = info.get("variants", {})
        patched = {sha_file(os.path.join(bc.PATCH_DIR, v["file"])): v["file"] for v in variants.values()}
        if h is None:
            out.append((name, info["label"], "missing", None))
        elif h in patched:
            out.append((name, info["label"], "patched", None))
        elif h in variants:
            out.append((name, info["label"], "apply", os.path.join(bc.PATCH_DIR, variants[h]["file"])))
        else:
            out.append((name, info["label"], "unknown", h))
    return out


def main():
    files = bc.manifest()
    if not files:
        bc.log("补丁清单为空或读不到")
        return
    cur = container_shas(list(files))
    if cur is None:
        return
    st = bc.load_json(STATE, {})
    warned = st.get("warned", {}) if isinstance(st.get("warned"), dict) else {}
    applied = []
    for name, label, status, extra in plan(files, cur):
        if status == "apply":
            subprocess.run(["docker", "cp", extra, f"{bc.CONTAINER}:{SRC_DIR}/{name}"], check=True, timeout=60)
            applied.append(label)
            warned.pop(name, None)
        elif status == "patched":
            warned.pop(name, None)
        elif status == "unknown" and warned.get(name) != extra:
            bc.report(f"⚠️ 上游更新了{label}弹幕代码（{name}），仓库里还没有适配这个版本的提速补丁，暂不打；"
                      f"{label}首次抓取恢复原来的速度，仓库适配后会自动补上")
            warned[name] = extra
    if applied:
        subprocess.run(["docker", "restart", bc.CONTAINER], capture_output=True, timeout=120)
        bc.report(f"🧩 已给{'、'.join(applied)}打上弹幕抓取提速补丁，容器已重启")
    bc.save_json(STATE, {"warned": warned})


if __name__ == "__main__":
    main()
