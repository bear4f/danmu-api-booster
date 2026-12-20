#!/usr/bin/env python3
"""根据 compat_check 的结果开 / 更新 / 关闭"需要适配"的 issue（用 gh 命令，需要 GH_TOKEN）。

有问题：已有打开的 compat issue 就更新它的标题和内容，没有就新开一个。
没问题：关闭所有打开的 compat issue。
这个 issue 是云端适配任务的触发信号：它看到打开的 compat issue 就去移植补丁并提 PR。
"""
import json
import os
import subprocess
import sys
import urllib.parse
import urllib.request

LABEL = "compat"


def gh(*args, check=True):
    return subprocess.run(["gh", *args], capture_output=True, text=True, check=check).stdout


def telegram(text):
    """可选：仓库 Secrets 里有 TG_TOKEN / TG_CHAT 就推送（用 GITHUB_TOKEN 开的 issue 不会触发其他工作流，所以在这里直接推）。"""
    tok, chat = os.environ.get("TG_TOKEN"), os.environ.get("TG_CHAT")
    if not tok or not chat:
        return
    data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
    try:
        urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/sendMessage", data=data, timeout=20).read()
    except Exception as e:
        print("telegram failed:", type(e).__name__)


def main():
    res = json.load(open(sys.argv[1], encoding="utf-8"))
    problems = res["problems"] + res["own_problems"]
    gh("label", "create", LABEL, "--color", "D93F0B", "--description", "上游更新后需要适配", check=False)
    open_issues = json.loads(gh("issue", "list", "--label", LABEL, "--state", "open", "--json", "number,title"))
    if not problems:
        for i in open_issues:
            gh("issue", "close", str(i["number"]), "--comment", f"✅ 上游 {res['version']} 已全部兼容（{res['checked_at']}）")
        return
    title = f"上游 danmu-api {res['version']} 需要适配"
    body = "\n".join([
        f"每日兼容性检查（{res['checked_at']}）发现最新镜像和本仓库不兼容：", "",
        f"- 版本：{res['version']}", f"- 镜像：`{res['image']}`", "",
        "## 问题", *[f"- [ ] {p['msg']}" for p in problems], "",
        "## 已兼容", *[f"- {n}" for n in res["notes"]], "",
        "移植方法见 [PORTING.md](../blob/main/PORTING.md)。云端适配任务会据此提 PR；在此之前各服务器停在旧版；合并后 6 小时内自动更新脚本、再升级镜像。",
        "", "```json", json.dumps(problems, ensure_ascii=False, indent=1), "```",
    ])
    if open_issues:
        n = str(open_issues[0]["number"])
        gh("issue", "edit", n, "--title", title, "--body", body)
    else:
        url = gh("issue", "create", "--title", title, "--body", body, "--label", LABEL).strip()
        telegram(f"弹幕增强 · 上游更新需要适配\n{title}\n服务器先留在旧版。云端任务会自动移植并提 PR，好了会再通知你。\n{url}")


if __name__ == "__main__":
    main()
