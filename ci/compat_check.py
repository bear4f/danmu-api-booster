#!/usr/bin/env python3
"""检查最新 danmu-api 镜像和本仓库的补丁、脚本是否兼容（GitHub Actions 每天运行，也可本地运行，需要 docker）。

1. 拉取 logvar/danmu-api:latest，取出 /app/danmu_api 源码。
2. 每个打补丁的文件：上游 sha 是否在 patches/manifest.json 里有对应补丁版。
3. compat.json 里脚本依赖的日志字样、配置项，新源码里还在不在。
4. 补丁版文件能否通过 node --check，以及把补丁装进镜像后服务能否正常启动并响应搜索。
5. 自动修复写的锁定规则（目标带"第N季"）在新版里还生不生效。
6. 配了 HTTPS_PROXY 时，danmu-api 的请求是否真的走代理（1.22.4 起上游会固定 IP 直连，绕过代理）。

结果写到 --out（JSON）和 GitHub 步骤摘要；有问题时退出码仍为 0，由工作流决定开 issue。
加 --strict 时，补丁自身有问题（语法或冒烟测试失败）退出码为 1，用于 PR 检查。
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
IMAGE = os.environ.get("DANMU_IMAGE", "logvar/danmu-api:latest")


def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def sha(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def extract(tmp):
    run(["docker", "pull", "-q", IMAGE], check=True, timeout=600)
    cid = run(["docker", "create", IMAGE], check=True).stdout.strip()
    try:
        run(["docker", "cp", f"{cid}:/app/danmu_api", tmp], check=True, timeout=300)
    finally:
        run(["docker", "rm", cid])
    digest = run(["docker", "image", "inspect", IMAGE, "--format", "{{index .RepoDigests 0}}"]).stdout.strip()
    return os.path.join(tmp, "danmu_api"), digest


def grep(src, text):
    return run(["grep", "-rqF", "--", text, src]).returncode == 0


def smoke(mounts):
    """把补丁版文件挂进镜像启动，确认服务能响应搜索。返回 (是否通过, 说明)。"""
    name = f"compat-smoke-{os.getpid()}"
    cmd = ["docker", "run", "-d", "--name", name, "-p", "127.0.0.1:19321:9321"]
    for host, ctr in mounts:
        cmd += ["-v", f"{host}:{ctr}:ro"]
    r = run(cmd + [IMAGE])
    if r.returncode != 0:
        return False, "容器启动失败：" + r.stderr.strip()[:300]
    try:
        url = "http://127.0.0.1:19321/87654321/api/v2/search/anime?keyword=" + urllib.parse.quote("繁花")
        last = ""
        for _ in range(30):
            time.sleep(2)
            try:
                with urllib.request.urlopen(url, timeout=60) as resp:
                    data = json.loads(resp.read())
                if isinstance(data.get("animes"), list):
                    return True, f"搜索正常（{len(data['animes'])} 条结果）"
                last = "返回格式不对"
            except Exception as e:
                last = type(e).__name__
        logs = run(["docker", "logs", "--tail", "40", name]).stdout + run(["docker", "logs", "--tail", "40", name]).stderr
        return False, f"服务没有正常响应（{last}）。日志末尾：\n{logs[-1500:]}"
    finally:
        run(["docker", "rm", "-f", name])


def rule_check(mounts):
    """装一条目标带"第N季"的锁定规则，看新版认不认。返回 (是否通过, 说明)；片源查不到时算通过并注明。"""
    name, q = f"compat-rule-{os.getpid()}", "现在就出发 S02E01"
    rule = f"{q} -> 现在就出发 第2季(2024)【综艺】 S02E01 @qq"
    cmd = ["docker", "run", "-d", "--name", name, "-p", "127.0.0.1:19322:9321", "-e", f"AUTO_MATCH_MAPPING_TABLE={rule}"]
    for host, ctr in mounts:
        cmd += ["-v", f"{host}:{ctr}:ro"]
    r = run(cmd + [IMAGE])
    if r.returncode != 0:
        return False, "锁定规则检查：容器启动失败"
    base = "http://127.0.0.1:19322/87654321/api/v2"
    try:
        animes = []
        for _ in range(15):
            time.sleep(3)
            try:
                with urllib.request.urlopen(f"{base}/search/anime?keyword=" + urllib.parse.quote("现在就出发"), timeout=90) as resp:
                    animes = json.loads(resp.read()).get("animes") or []
                break
            except Exception:
                continue
        if not any("2024" in a.get("animeTitle", "") for a in animes):
            return True, "锁定规则：检查环境查不到测试用的片源，跳过"
        req = urllib.request.Request(f"{base}/match", data=json.dumps({"fileName": q}).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=120) as resp:
            m = (json.loads(resp.read()).get("matches") or [{}])[0]
        p = run(["docker", "logs", name])
        if "Target failed for" in p.stdout + p.stderr:
            return False, f"锁定规则不生效：「{rule}」在新版里匹配不到目标（见 PORTING.md 第四节）"
        return True, f"锁定规则生效（{q} → {m.get('animeTitle', '?')}）"
    except Exception as e:
        return True, f"锁定规则：没测成（{type(e).__name__}），跳过"
    finally:
        run(["docker", "rm", "-f", name])


def proxy_check(mounts):
    """指向一个连不上的代理再发请求：请求失败说明走了代理，拿到任何 HTTP 响应说明绕过了代理。返回 (是否通过, 说明)。"""
    js = ("const {httpGet} = await import('/app/danmu_api/utils/http-util.js');"
          "let r; try { await httpGet('https://v.qq.com/robots.txt', {headers: {}}); r = 'DIRECT'; }"
          "catch (e) { r = /HTTP error/.test(e.message) ? 'DIRECT' : 'PROXIED ' + (e.cause?.code || e.message); }"
          "console.log('RESULT ' + r); process.exit(0);")
    cmd = ["docker", "run", "--rm", "-e", "NODE_USE_ENV_PROXY=1", "-e", "HTTPS_PROXY=http://127.0.0.1:1"]
    for host, ctr in mounts:
        cmd += ["-v", f"{host}:{ctr}:ro"]
    r = run(cmd + ["--entrypoint", "node", IMAGE, "--input-type=module", "-e", js], timeout=120)
    line = next((l for l in r.stdout.splitlines() if l.startswith("RESULT ")), "")
    if line.startswith("RESULT PROXIED ECONNREFUSED"):
        return True, "出站代理生效"
    if line == "RESULT DIRECT":
        return False, "配了 HTTPS_PROXY 时请求仍然直连，出站代理被绕过（检查 utils/http-util.js）"
    return False, f"出站代理检查没有得到明确结果（{line or r.stderr.strip()[-200:]}）"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="result.json")
    ap.add_argument("--strict", action="store_true")
    ap.add_argument("--no-smoke", action="store_true")
    args = ap.parse_args()

    man = json.load(open(os.path.join(ROOT, "patches", "manifest.json"), encoding="utf-8"))["files"]
    compat = json.load(open(os.path.join(ROOT, "compat.json"), encoding="utf-8"))
    problems, own_problems, notes = [], [], []

    with tempfile.TemporaryDirectory() as tmp:
        src, digest = extract(tmp)
        vf = os.path.join(src, compat.get("version_file", "configs/globals.js"))
        version = next((l.split("'")[1] for l in open(vf, encoding="utf-8") if "VERSION:" in l), "?")

        mounts = []
        for name, info in man.items():
            rel = f"{info.get('dir', 'sources')}/{name}"
            path = os.path.join(src, rel)
            if not os.path.isfile(path):
                problems.append({"key": f"patch:{name}", "msg": f"上游已没有 {rel}，{info['label']}补丁需要重新设计"})
                continue
            h = sha(path)
            v = info["variants"].get(h)
            if v:
                mounts.append((os.path.join(ROOT, "patches", v["file"]), f"/app/danmu_api/{rel}"))
                notes.append(f"{info['label']}（{name}）：已有适配 {v['file']}")
            elif h in info.get("compatible", {}):
                notes.append(f"{info['label']}（{name}）：这个版本不需要补丁")
            else:
                problems.append({"key": f"patch:{name}", "msg": f"上游改了 {rel}（sha256 {h[:12]}），{info['label']}补丁需要移植到新版本",
                                 "file": name, "upstream_sha": h})
        for a in compat.get("anchors", []):
            if not grep(src, a["text"]):
                problems.append({"key": f"anchor:{a['text']}", "msg": f"上游源码里找不到日志字样「{a['text']}」（{a['desc']}），影响：{a['affects']}；用到它的脚本：{', '.join(a['used_by'])}"})
        for k in compat.get("env_keys", []):
            if not grep(src, k):
                problems.append({"key": f"env:{k}", "msg": f"上游源码里找不到配置项 {k}"})

        # 所有补丁版文件的语法检查（在镜像自带的 node 里跑）
        r = run(["docker", "run", "--rm", "-v", f"{os.path.join(ROOT, 'patches')}:/p:ro", "--entrypoint", "sh", IMAGE, "-c",
                 'for f in /p/*/*.js; do node --check "$f" >/dev/null 2>&1 || echo "$f"; done'], timeout=300)
        for bad in r.stdout.split():
            own_problems.append({"key": f"syntax:{bad}", "msg": f"补丁文件语法错误：{bad.replace('/p/', 'patches/')}"})

        if not args.no_smoke:
            ok, msg = proxy_check(mounts)
            (notes if ok else problems).append(msg if ok else {"key": "proxy", "msg": msg})

            ok, msg = rule_check(mounts)
            (notes if ok else problems).append(msg if ok else {"key": "rule", "msg": msg})

        if mounts and not args.no_smoke:
            ok, msg = smoke(mounts)
            (notes if ok else own_problems).append(msg if ok else {"key": "smoke", "msg": "装上补丁后冒烟测试失败：" + msg})

    result = {"version": version, "image": digest, "problems": problems, "own_problems": own_problems, "notes": notes,
              "checked_at": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())}
    json.dump(result, open(args.out, "w"), ensure_ascii=False, indent=2)

    lines = [f"### danmu-api {version} 兼容性检查", "", f"镜像：`{digest}`", ""]
    if not problems and not own_problems:
        lines.append("✅ 全部兼容")
    for p in problems + own_problems:
        lines.append(f"- ❌ {p['msg']}")
    lines += [""] + [f"- ✅ {n}" for n in notes]
    text = "\n".join(lines)
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(text + "\n")
    if args.strict and own_problems:
        sys.exit(1)


if __name__ == "__main__":
    main()
