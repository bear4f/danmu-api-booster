#!/usr/bin/env bash
# danmu-api 增强脚本一键安装：
#   bash <(curl -fsSL https://raw.githubusercontent.com/bear4f/danmu-api-booster/main/install.sh)
#
# 已经装了 danmu-api：自动找到容器、配置目录和端口，只装增强脚本。
# 还没装：先用 docker compose 装好 danmu-api（出新版时等补丁适配好再自动升级），再装增强脚本。
#
# 可选环境变量：
#   CONTAINER=danmu-api        容器名（默认自动找 logvar/danmu-api 镜像的容器；指定的名字不存在则用这个名字新装）
#   DANMU_DIR=/opt/danmu-api   新装 danmu-api 的目录
#   PORT=9321 BIND=0.0.0.0     新装 danmu-api 时对外端口和监听地址（放在反代后面可用 BIND=127.0.0.1）
#   OUTBOUND_PROXY=http://...  新装时让 danmu-api 出站请求走这个代理
#   ACCESS_LOG=/path/access.log  反代访问日志（不填自动找 Nginx Proxy Manager 日志，找不到就读容器日志）
#   BOOSTER_HOME=/opt/danmu-booster   安装目录
#   YES=1                      不询问，全部用默认值
#   NO_SYSTEM=1                不写定时任务、日志轮转和 /usr/local/bin 命令（测试用）
set -euo pipefail

REPO=${REPO:-bear4f/danmu-api-booster}
BRANCH=${BRANCH:-main}
HOME_DIR=${BOOSTER_HOME:-/opt/danmu-booster}
CONF="$HOME_DIR/booster.conf"

say()  { printf '\033[1;32m>>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!!\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31mxx\033[0m %s\n' "$*" >&2; exit 1; }
ask()  {  # ask "问题" 默认值 → 回答
  local a=""
  if [ "${YES:-0}" != 1 ] && [ -r /dev/tty ]; then read -rp "$1 [$2] " a </dev/tty || true; fi
  echo "${a:-$2}"
}

[ "$(id -u)" = 0 ] || die "请用 root 运行（sudo -i 后再执行）"

# ---------- 依赖 ----------
pkg_install() {
  if command -v apt-get >/dev/null; then DEBIAN_FRONTEND=noninteractive apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "$@" >/dev/null
  elif command -v dnf >/dev/null; then dnf install -y -q "$@" >/dev/null
  elif command -v yum >/dev/null; then yum install -y -q "$@" >/dev/null
  elif command -v apk >/dev/null; then apk add -q "$@" >/dev/null
  else die "请先手动安装：$*"; fi
}
command -v curl >/dev/null || pkg_install curl
command -v python3 >/dev/null || pkg_install python3
command -v flock >/dev/null || pkg_install util-linux
if ! command -v cron >/dev/null && ! command -v crond >/dev/null; then
  if command -v apt-get >/dev/null; then pkg_install cron; else pkg_install cronie; fi
  (systemctl enable --now cron 2>/dev/null || systemctl enable --now crond 2>/dev/null) || true
fi
python3 -c 'import sys; sys.exit(sys.version_info < (3, 7))' || die "需要 Python 3.7 以上"

# ---------- 取得程序文件 ----------
TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
SRC_DIR=$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || echo "")
if [ -n "$SRC_DIR" ] && [ -f "$SRC_DIR/bin/boostconf.py" ] && [ -f "$SRC_DIR/patches/manifest.json" ]; then
  SRC="$SRC_DIR"; SHA=$(git -C "$SRC" rev-parse HEAD 2>/dev/null || echo local)
  say "使用本地文件：$SRC"
else
  SHA=$(curl -fsSL -H "User-Agent: danmu-booster-install" "https://api.github.com/repos/$REPO/commits/$BRANCH" \
        | python3 -c 'import json,sys; print(json.load(sys.stdin)["sha"])') || die "连不上 GitHub"
  curl -fsSL "https://codeload.github.com/$REPO/tar.gz/$SHA" | tar -xz -C "$TMP" || die "下载失败"
  SRC=$(echo "$TMP"/*/)
  SRC=${SRC%/}
  say "已下载 $REPO@${SHA:0:7}"
fi

# ---------- danmu-api ----------
command -v docker >/dev/null || NEED_DOCKER=1
find_container() {
  [ -n "${NEED_DOCKER:-}" ] && return 0
  if [ -n "${CONTAINER:-}" ]; then docker inspect "$CONTAINER" >/dev/null 2>&1 && echo "$CONTAINER" || true; return 0; fi
  docker ps -a --format '{{.Names}} {{.Image}}' | awk '$2 ~ /danmu-api/ && $2 !~ /booster/ {print $1; exit}'
}
CT=$(find_container || true)

if [ -z "$CT" ]; then
  say "没找到 danmu-api 容器，将新装一个。"
  FRESH=1
  DANMU_DIR=${DANMU_DIR:-/opt/danmu-api}
  PORT=$(ask "对外端口" "${PORT:-9321}")
  BIND=$(ask "监听地址（放在反代后面填 127.0.0.1）" "${BIND:-0.0.0.0}")
  if [ -n "${NEED_DOCKER:-}" ]; then
    say "安装 Docker"; curl -fsSL https://get.docker.com | sh >/dev/null
  fi
  if docker compose version >/dev/null 2>&1; then DC="docker compose"; DCUP="up -d --quiet-pull"
  elif command -v docker-compose >/dev/null 2>&1; then DC="docker-compose"; DCUP="up -d"   # 老系统只有 v1
  else die "需要 docker compose（插件版或 docker-compose 均可）"; fi
  mkdir -p "$DANMU_DIR/config" "$DANMU_DIR/.cache"
  PROXY_ENV=""
  if [ -n "${OUTBOUND_PROXY:-}" ]; then
    PROXY_ENV="      - NODE_USE_ENV_PROXY=1\n      - HTTPS_PROXY=$OUTBOUND_PROXY\n      - HTTP_PROXY=$OUTBOUND_PROXY\n      - NO_PROXY=localhost,127.0.0.1"
  fi
  if [ ! -f "$DANMU_DIR/docker-compose.yml" ]; then
    sed -e "s|@PORT@|$PORT|" -e "s|@BIND@|$BIND|" -e "s|@NAME@|${CONTAINER:-danmu-api}|g" "$SRC/templates/docker-compose.yml" \
      | awk -v p="$PROXY_ENV" '{ if ($0 == "@PROXY_ENV@") { if (p != "") { gsub(/\\n/, "\n", p); print p } } else print }' \
      > "$DANMU_DIR/docker-compose.yml"
    # docker-compose v1 不认识顶层 name:，项目名改由 -p 指定
    if [ "$DC" = "docker-compose" ]; then sed -i '/^name: /d' "$DANMU_DIR/docker-compose.yml"; fi
  fi
  if [ ! -f "$DANMU_DIR/config/.env" ]; then
    docker pull -q logvar/danmu-api:latest >/dev/null
    docker run --rm --entrypoint cat logvar/danmu-api:latest /app/config_example/.env.example > "$DANMU_DIR/config/.env"
    TOKEN=$(python3 -c 'import secrets; print(secrets.token_hex(12))')
    ADMIN=$(python3 -c 'import secrets; print(secrets.token_hex(16))')
    python3 - "$DANMU_DIR/config/.env" "$SRC/templates/recommended.env" "$TOKEN" "$ADMIN" <<'PY'
import re, sys
env, rec, tok, adm = sys.argv[1:]
lines = open(env, encoding="utf-8").read().splitlines()
want = {"TOKEN": tok, "ADMIN_TOKEN": adm}
for l in open(rec, encoding="utf-8"):
    if "=" in l and not l.startswith("#"):
        k, v = l.rstrip("\n").split("=", 1); want[k] = v
out, seen = [], set()
for l in lines:
    m = re.match(r"^#?\s*([A-Z][A-Z0-9_]*)=", l)
    if m and m.group(1) in want and m.group(1) not in seen:
        out.append(f"{m.group(1)}={want[m.group(1)]}"); seen.add(m.group(1))
    else:
        out.append(l)
out += [f"{k}={v}" for k, v in want.items() if k not in seen]
open(env, "w", encoding="utf-8").write("\n".join(out) + "\n")
PY
    chmod 600 "$DANMU_DIR/config/.env"
    NEW_TOKEN=1
  fi
  (cd "$DANMU_DIR" && $DC -p "${CONTAINER:-danmu-api}" $DCUP 2>&1) | grep -iE "error|denied" || true
  CT=${CONTAINER:-danmu-api}
  API_BASE="http://127.0.0.1:$PORT"
  for _ in $(seq 1 30); do curl -fs -o /dev/null "$API_BASE/" && break; sleep 2; done
else
  say "找到 danmu-api 容器：$CT"
  DANMU_DIR=$(docker inspect "$CT" --format '{{range .Mounts}}{{if eq .Destination "/app/config"}}{{.Source}}{{end}}{{end}}')
  [ -n "$DANMU_DIR" ] || die "容器没有把 /app/config 挂载到主机目录，脚本读不到 .env。请用 -v 目录:/app/config 重新创建容器。"
  DANMU_DIR=$(dirname "$DANMU_DIR")
  CACHE_SRC=$(docker inspect "$CT" --format '{{range .Mounts}}{{if eq .Destination "/app/.cache"}}{{.Source}}{{end}}{{end}}')
  [ "$CACHE_SRC" = "$DANMU_DIR/.cache" ] || warn "容器的 /app/.cache 没挂载到 $DANMU_DIR/.cache，自动修复和预取会读不到剧集缓存。"
  HP=$(docker inspect "$CT" --format '{{with index .NetworkSettings.Ports "9321/tcp"}}{{(index . 0).HostPort}}{{end}}' 2>/dev/null || true)
  [ -n "$HP" ] || die "容器的 9321 端口没有映射到主机。请加上 -p 127.0.0.1:9321:9321（只给本机用即可）。"
  API_BASE="http://127.0.0.1:$HP"
  LOGSZ=$(docker inspect "$CT" --format '{{.HostConfig.LogConfig.Config}}')
  case "$LOGSZ" in *max-size*) ;; *) warn "容器日志没有设置大小上限，会一直变大。建议在 compose 里加 logging: options: max-size: \"50m\"。";; esac
fi
CT=${CT:-danmu-api}

# ---------- 安装程序文件 ----------
mkdir -p "$HOME_DIR"
for item in bin patches templates tools compat.json install.sh PORTING.md README.md LICENSE; do
  [ -e "$SRC/$item" ] || continue
  rm -rf "$HOME_DIR/$item.new"; cp -a "$SRC/$item" "$HOME_DIR/$item.new"
  rm -rf "$HOME_DIR/$item"; mv "$HOME_DIR/$item.new" "$HOME_DIR/$item"
done
chmod 755 "$HOME_DIR"/bin/*
echo "$SHA" > "$HOME_DIR/.commit"
[ -n "${NO_SYSTEM:-}" ] || ln -sf "$HOME_DIR/bin/danmu-booster" /usr/local/bin/danmu-booster

# ---------- 配置 ----------
OLD="$DANMU_DIR/danmu-autofix.py"   # 旧版（脚本直接放在 danmu-api 目录里）
if [ ! -f "$CONF" ]; then
  SELF_IP=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src") print $(i+1)}' | head -1)
  if [ -z "${ACCESS_LOG:-}" ] && [ -z "${NEW_TOKEN:-}" ] && [ -z "${FRESH:-}" ]; then   # 新装的没有历史日志，不探测
    ACCESS_LOG=$(for f in /home/npm/data/logs/proxy-host-*_access.log /data/logs/proxy-host-*_access.log \
                          /opt/*/data/logs/proxy-host-*_access.log /root/*/data/logs/proxy-host-*_access.log; do
                   [ -f "$f" ] && n=$(tail -n 3000 "$f" | grep -c '/api/v2/' || true) && [ "${n:-0}" -gt 0 ] && echo "$n $f" || true
                 done | sort -rn | awk 'NR==1{print $2}')
  fi
  TMDB_PROXY=""
  if [ -f "$OLD" ]; then
    TMDB_PROXY=$(grep -oE '^TMDB_PROXY = "[^"]*"' "$OLD" | cut -d'"' -f2 || true)
    EXTRA_IPS=$(grep -oE '^EXCLUDE_IP_PREFIXES = \([^)]*\)' "$OLD" | grep -oE '"[0-9][0-9.]+[0-9]"' | tr -d '"' | grep -vE '^(127|172)\.' | paste -sd, - || true)
    [ -z "$EXTRA_IPS" ] || SELF_IP=$(printf '%s,%s' "$SELF_IP" "$EXTRA_IPS" | tr ',' '\n' | awk 'NF && !s[$0]++' | paste -sd, -)
  fi
  # 新装的由本脚本负责升级；已有的容器不擅自改升级方式（带安装脚本装的 watchtower 时会自动接管）
  if [ -n "${FRESH:-}" ]; then UPGRADE_LINE="AUTO_UPGRADE=1"; else UPGRADE_LINE="#AUTO_UPGRADE=1"; fi
  umask 077
  cat > "$CONF" <<EOF
# danmu-booster 配置（安装时自动探测生成；改完不用重启，下一轮定时任务生效）
DANMU_DIR=$DANMU_DIR
CONTAINER=$CT
API_BASE=$API_BASE
# 反代访问日志（nginx / Nginx Proxy Manager 格式）。留空 = 读容器日志
ACCESS_LOG=${ACCESS_LOG:-}
# 这些 IP 发来的请求不算播放器（本机公网 IP 等），逗号分隔
SELF_IPS=$SELF_IP
# 查 TMDB 用的 HTTP 代理，留空直连
TMDB_PROXY=$TMDB_PROXY
# 每天从仓库自动更新脚本和补丁：1 开 / 0 关
AUTO_UPDATE=1
NOTIFY_UPDATES=1
# danmu-api 镜像出新版：1 等补丁适配好、检查通过后自动升级 / 0 只手动升级（danmu-booster upgrade）
${UPGRADE_LINE}
REPO=$REPO
BRANCH=$BRANCH
# 推送设置请运行：danmu-booster notify
NOTIFY=
EOF
  if [ -f "$DANMU_DIR/notify.conf" ]; then   # 旧版推送设置
    grep -E '^(NOTIFY|TG_TOKEN|TG_CHAT|BARK_URL|NTFY_URL)=' "$DANMU_DIR/notify.conf" > "$TMP/n" || true
    python3 - "$CONF" "$TMP/n" <<'PY'
import sys
conf, add = sys.argv[1:]
new = dict(l.rstrip("\n").split("=", 1) for l in open(add) if "=" in l)
lines = [l for l in open(conf).read().splitlines() if l.split("=", 1)[0] not in new]
open(conf, "w").write("\n".join(lines + [f"{k}={v}" for k, v in new.items()]) + "\n")
PY
    say "已沿用原来的推送设置"
  fi
  chmod 600 "$CONF"
fi

# ---------- 旧版迁移：停掉旧定时任务，旧脚本移走备份 ----------
if [ -f "$OLD" ]; then
  BK="$DANMU_DIR/old-scripts-$(date +%Y%m%d%H%M)"
  mkdir -p "$BK"
  for f in /etc/cron.d/danmu-*; do
    if [ "$f" = /etc/cron.d/danmu-booster ]; then continue; fi
    if grep -qE "$DANMU_DIR/(danmu-[a-z]+|refresh-watching)\.py" "$f" 2>/dev/null; then mv "$f" "$BK/cron.$(basename "$f")"; fi
  done
  for f in danmu-autofix.py danmu-warm.py danmu-patch.py danmu-selfcheck.py danmu-replay.py refresh-watching.py notify.conf patches; do
    if [ -e "$DANMU_DIR/$f" ]; then mv "$DANMU_DIR/$f" "$BK/"; fi
  done
  say "旧版脚本和定时任务已移到 $BK"
fi

# ---------- 定时任务、日志轮转 ----------
if [ -z "${NO_SYSTEM:-}" ]; then
MIN=$(( $(hostname | cksum | cut -d' ' -f1) % 60 ))
sed -e "s|@HOME@|$HOME_DIR|g" -e "s|@UPDATE_MIN@|$MIN|" "$HOME_DIR/templates/cron" > /etc/cron.d/danmu-booster
chmod 644 /etc/cron.d/danmu-booster
fi
if [ -z "${NO_SYSTEM:-}" ] && [ -d /etc/logrotate.d ]; then
  sed "s|@DANMU_DIR@|$DANMU_DIR|" "$HOME_DIR/templates/logrotate" > /etc/logrotate.d/danmu-booster
fi
touch /var/log/danmu-{autofix,warm,patch,refresh,selfcheck,booster-update}.log

# ---------- 首次运行 ----------
say "检查并打提速补丁…"
export BOOSTER_CONF="$CONF"
python3 "$HOME_DIR/bin/danmu-patch.py" || warn "补丁脚本运行出错，见上方信息"
python3 "$HOME_DIR/bin/danmu-selfcheck.py" >> /var/log/danmu-selfcheck.log 2>&1 || true

echo
say "安装完成"
"$HOME_DIR/bin/danmu-booster" status || true
if [ -n "${NEW_TOKEN:-}" ]; then
  IP=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src") print $(i+1)}' | head -1)
  echo
  echo "  播放器弹幕地址：http://$IP:${PORT}/$(grep -E '^TOKEN=' "$DANMU_DIR/config/.env" | cut -d= -f2)"
  echo "  管理后台：      http://$IP:${PORT}/$(grep -E '^ADMIN_TOKEN=' "$DANMU_DIR/config/.env" | cut -d= -f2)"
  echo "  （令牌保存在 $DANMU_DIR/config/.env，请勿外传）"
  if [ "${BIND:-}" = 127.0.0.1 ]; then echo "  端口只对本机开放：请在反代里把你的域名转发到 127.0.0.1:${PORT}，播放器里用域名地址。"; fi
fi
echo
if grep -qE '^NOTIFY=.' "$CONF"; then echo "  推送已设置。danmu-booster help 查看全部命令。"
else echo "  下一步：运行 danmu-booster notify 设置手机推送；danmu-booster help 查看全部命令。"; fi
