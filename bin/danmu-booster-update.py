#!/usr/bin/env python3
"""从 GitHub 仓库自动更新脚本和补丁（cron 每 6 小时；也可 danmu-booster update 手动运行）。

只在仓库 main 分支有新提交时更新：下载 → 语法和清单检查 → 替换 bin/ patches/ 等程序文件
（booster.conf、状态和缓存都不动）→ 重写 cron → 立刻跑一次补丁脚本。
检查不通过就不更新，并推送提醒。booster.conf 里 AUTO_UPDATE=0 可关闭（手动 update 不受影响）。
"""
import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import boostconf as bc  # noqa: E402

COMMIT_FILE = os.path.join(bc.HOME, ".commit")
PROGRAM_ITEMS = ["bin", "patches", "templates", "tools", "compat.json", "install.sh", "PORTING.md", "README.md", "LICENSE"]
UA = {"User-Agent": "danmu-booster-update", "Accept": "application/vnd.github+json"}


def gh(path):
    req = urllib.request.Request(f"https://api.github.com/repos/{bc.C['REPO']}{path}", headers=UA)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def installed_commit():
    try:
        return open(COMMIT_FILE).read().strip()
    except OSError:
        return ""


def validate(src):
    for name in os.listdir(os.path.join(src, "bin")):
        if name.endswith(".py"):
            path = os.path.join(src, "bin", name)
            # 只做语法检查、不写 .pyc（Python 3.13 起不允许把 .pyc 写到 /dev/null）
            with open(path, encoding="utf-8") as f:
                compile(f.read(), path, "exec")
    man = json.load(open(os.path.join(src, "patches", "manifest.json"), encoding="utf-8"))["files"]
    for name, info in man.items():
        for v in info["variants"].values():
            if not os.path.isfile(os.path.join(src, "patches", v["file"])):
                raise RuntimeError(f"清单里的补丁文件不存在：{v['file']}")
    json.load(open(os.path.join(src, "compat.json"), encoding="utf-8"))["anchors"]


def install_files(src, sha):
    for item in PROGRAM_ITEMS:
        s, d = os.path.join(src, item), os.path.join(bc.HOME, item)
        if not os.path.exists(s):
            continue
        if os.path.isdir(s):
            tmp = d + ".new"
            shutil.rmtree(tmp, ignore_errors=True)
            shutil.copytree(s, tmp)
            old = d + ".old"
            shutil.rmtree(old, ignore_errors=True)
            if os.path.exists(d):
                os.rename(d, old)
            os.rename(tmp, d)
            shutil.rmtree(old, ignore_errors=True)
        else:
            shutil.copy2(s, d + ".new")
            os.replace(d + ".new", d)
    for name in os.listdir(os.path.join(bc.HOME, "bin")):
        os.chmod(os.path.join(bc.HOME, "bin", name), 0o755)
    with open(COMMIT_FILE, "w") as f:
        f.write(sha + "\n")


def write_cron():
    tpl = open(os.path.join(bc.HOME, "templates", "cron"), encoding="utf-8").read()
    minute = int(hashlib.md5(socket.gethostname().encode()).hexdigest()[:4], 16) % 60  # 各台错开
    text = tpl.replace("@HOME@", bc.HOME).replace("@UPDATE_MIN@", str(minute))
    with open("/etc/cron.d/danmu-booster.new", "w") as f:
        f.write(text)
    os.chmod("/etc/cron.d/danmu-booster.new", 0o644)
    os.replace("/etc/cron.d/danmu-booster.new", "/etc/cron.d/danmu-booster")


def main():
    manual = "--now" in sys.argv
    if bc.C["AUTO_UPDATE"] != "1" and not manual:
        return
    cur = installed_commit()
    try:
        head = gh(f"/commits/{bc.C['BRANCH']}")
    except Exception as e:
        bc.log(f"查询仓库失败：{type(e).__name__}")
        return
    sha = head["sha"]
    if sha == cur:
        if manual:
            print(f"已是最新：{sha[:7]}")
        return
    msgs = []
    if cur:
        try:
            cmp = gh(f"/compare/{cur}...{sha}")
            msgs = [c["commit"]["message"].splitlines()[0] for c in cmp.get("commits", [])]
        except Exception:
            pass
    if not msgs:
        msgs = [head["commit"]["message"].splitlines()[0]]
    url = f"https://codeload.github.com/{bc.C['REPO']}/tar.gz/{sha}"
    with tempfile.TemporaryDirectory() as tmp:
        try:
            data = urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=120).read()
            with tarfile.open(fileobj=io.BytesIO(data)) as tf:
                for m in tf.getmembers():
                    if m.name.startswith("/") or ".." in m.name.split("/") or m.issym() or m.islnk():
                        raise RuntimeError(f"压缩包里有异常路径：{m.name}")
                tf.extractall(tmp)
            src = os.path.join(tmp, os.listdir(tmp)[0])
            validate(src)
        except Exception as e:
            bc.report(f"⚠️ 自动更新到 {sha[:7]} 失败（{type(e).__name__}: {e}），继续用当前版本")
            bc.push("弹幕服务需要处理", f"脚本自动更新失败（{type(e).__name__}），继续用当前版本 {cur[:7]}")
            return
        install_files(src, sha)
    write_cron()
    text = "；".join(msgs[-5:])
    bc.report(f"🔄 脚本已自动更新到 {sha[:7]}：{text}")
    if bc.C["NOTIFY_UPDATES"] == "1" and cur:
        bc.push("弹幕服务 · 脚本已更新", text)
    subprocess.run([sys.executable, os.path.join(bc.HOME, "bin", "danmu-patch.py")], timeout=300)
    if manual:
        print(f"已更新到 {sha[:7]}：{text}")


if __name__ == "__main__":
    main()
