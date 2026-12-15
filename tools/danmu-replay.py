#!/usr/bin/env python3
"""弹幕本地回放测试：判断"弹幕要 20~30 秒才出来"是网络/服务端慢，还是播放器自己处理慢。

只用 Python 标准库（3.8+），Windows / macOS 都能跑。

  录制（需要正式服务地址，含 token，不含 /api/v2；运行时会提示输入，不进命令历史）：
    python3 danmu-replay.py record 兰香如故 3 rec
  查看各档条数和体积：
    python3 danmu-replay.py stats rec
  回放（播放器的弹幕服务地址临时改成 http://这台电脑IP:19321/test）：
    python3 danmu-replay.py serve rec full            # 全量
    python3 danmu-replay.py serve rec n1000           # 均匀抽 1000 条
    python3 danmu-replay.py serve rec n5000 / n15000
  播放器在另一台电脑/手机上时，加 --bind 本机局域网IP。

回放服务对任何剧名、任何集都返回录好的那一集，接住弹弹play 的 match、search、bangumi、comment 接口，
每个请求打印到毫秒，方便对时。只在可信局域网用，测完把播放器地址改回去、Ctrl+C 关掉。
"""
import argparse
import getpass
import gzip
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MODES = ["full", "n1000", "n5000", "n15000"]


def fetch(base, path, data=None):
    req = urllib.request.Request(base + path, data=json.dumps(data).encode() if data else None,
                                 headers={"Content-Type": "application/json", "Accept-Encoding": "gzip",
                                          "User-Agent": "danmu-replay/1"})
    t = time.time()
    with urllib.request.urlopen(req, timeout=120) as r:
        body = r.read()
        if r.headers.get("Content-Encoding", "").lower() == "gzip":
            body = gzip.decompress(body)
    print(f"  {path.split('?')[0]}  {time.time() - t:.2f}s  {len(body)} 字节")
    return json.loads(body)


def record(a):
    base = (os.environ.get("DANMU_BASE") or getpass.getpass("正式服务地址（含 token，不含 /api/v2）: ")).rstrip("/")
    os.makedirs(a.dir, exist_ok=True)
    q = urllib.parse.urlencode({"anime": a.title, "episode": a.episode})
    se = fetch(base, f"/api/v2/search/episodes?{q}")
    animes = se.get("animes") or []
    if not animes or not animes[0].get("episodes"):
        sys.exit("search/episodes 没找到，换个剧名试试")
    an, ep = animes[0], animes[0]["episodes"][0]
    print(f"  -> {an.get('animeTitle')} / {ep.get('episodeTitle')}  (episodeId {ep['episodeId']})")
    out = {
        "search_episodes": se,
        "search_anime": fetch(base, "/api/v2/search/anime?" + urllib.parse.urlencode({"keyword": a.title})),
        "bangumi": fetch(base, f"/api/v2/bangumi/{an['animeId']}"),
        "match": {"success": True, "isMatched": True, "matches": [{
            "episodeId": ep["episodeId"], "animeId": an["animeId"], "animeTitle": an.get("animeTitle"),
            "episodeTitle": ep.get("episodeTitle"), "type": an.get("type", "tvseries"), "shift": 0}]},
        "comment": fetch(base, f"/api/v2/comment/{ep['episodeId']}?format=json"),
    }
    for k, v in out.items():
        with open(os.path.join(a.dir, k + ".json"), "w", encoding="utf-8") as f:
            json.dump(v, f, ensure_ascii=False, separators=(",", ":"))
    print(f"已录到 {a.dir}/，弹幕 {len(out['comment'].get('comments') or [])} 条")


def load(d):
    return {k: json.load(open(os.path.join(d, k + ".json"), encoding="utf-8"))
            for k in ("search_episodes", "search_anime", "bangumi", "match", "comment")}


def variant(comment, mode):
    rows = comment["comments"]
    if mode != "full":
        n = min(int(mode[1:]), len(rows))
        rows = [rows[i * len(rows) // n] for i in range(n)]
    return dict(comment, count=len(rows), comments=rows)


def stats(a):
    c = load(a.dir)["comment"]
    for m in MODES:
        b = json.dumps(variant(c, m), ensure_ascii=False, separators=(",", ":")).encode()
        print(f"{m:7s} {variant(c, m)['count']:6d} 条  JSON {len(b) / 1e6:5.2f} MB  gzip {len(gzip.compress(b, 6)) / 1e3:6.0f} KB")


def serve(a):
    rec = load(a.dir)
    enc = lambda o: json.dumps(o, ensure_ascii=False, separators=(",", ":")).encode()
    bodies = {k: enc(v) for k, v in rec.items() if k != "comment"}
    bodies["comment"] = enc(variant(rec["comment"], a.mode))
    gz = {k: gzip.compress(v, 6) for k, v in bodies.items()}
    routes = [("POST", r"/api/v2/match/?$", "match"), ("GET", r"/api/v2/search/episodes/?$", "search_episodes"),
              ("GET", r"/api/v2/search/anime/?$", "search_anime"), ("GET", r"/api/v2/bangumi/[^/]+/?$", "bangumi"),
              ("GET", r"/api/v2/comment/[^/]+/?$", "comment")]

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *x):
            pass

        def handle_one(self, method):
            path = urllib.parse.urlsplit(self.path).path
            if method == "POST":
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
            key = None
            if path.startswith("/test/"):
                key = next((k for m, p, k in routes if m == method and re.search(p, path[5:])), None)
            stamp = time.strftime("%H:%M:%S") + f".{int(time.time() * 1000) % 1000:03d}"
            if not key:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                print(f"{stamp}  404 {method} {path[5:] if path.startswith('/test/') else path}  （回放没模拟这个接口）", flush=True)
                return
            use_gz = "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
            body = gz[key] if use_gz else bodies[key]
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            if use_gz:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            extra = f"  {a.mode} {json.loads(bodies['comment'])['count']} 条" if key == "comment" else ""
            print(f"{stamp}  {key:15s} {len(body) / 1e3:7.0f} KB  gzip={use_gz}{extra}", flush=True)

        def do_GET(self):
            self.handle_one("GET")

        def do_POST(self):
            self.handle_one("POST")

    print(f"回放中：播放器弹幕服务地址填 http://{a.bind if a.bind != '0.0.0.0' else '本机IP'}:{a.port}/test   模式 {a.mode}，Ctrl+C 停止", flush=True)
    with ThreadingHTTPServer((a.bind, a.port), H) as s:
        try:
            s.serve_forever()
        except KeyboardInterrupt:
            pass


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("record"); r.add_argument("title"); r.add_argument("episode", type=int); r.add_argument("dir")
    s = sub.add_parser("stats"); s.add_argument("dir")
    v = sub.add_parser("serve"); v.add_argument("dir"); v.add_argument("mode", choices=MODES)
    v.add_argument("--bind", default="127.0.0.1"); v.add_argument("--port", type=int, default=19321)
    a = ap.parse_args()
    {"record": record, "stats": stats, "serve": serve}[a.cmd](a)


if __name__ == "__main__":
    main()
