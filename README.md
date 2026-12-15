# danmu-api-booster

给 [danmu_api](https://github.com/huangxd-/danmu_api)（Docker 镜像 `logvar/danmu-api`）加一层**自动维护**：匹配更准、打开更快、出问题推送到手机，上游更新后自动检测并适配。

不改 danmu-api 本身的镜像；全部是主机上的定时脚本，加上对几个平台抓取文件的小补丁（镜像更新后自动重打）。

## 一键安装

在服务器上用 root 运行：

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/bear4f/danmu-api-booster/main/install.sh)
```

- **已经装了 danmu-api**：自动找到容器、配置目录和端口，只装增强脚本，不动你的配置。
- **还没装**：会问端口，然后用 docker compose 装好 danmu-api（附带 watchtower 每 6 小时更新镜像、日志大小上限），生成令牌并写入推荐配置，最后打印播放器地址。

装完设置手机推送（Telegram / Bark / ntfy 三选一）：

```bash
danmu-booster notify
```

要求：Linux、Docker、Python 3.7+。danmu-api 容器需要把 `/app/config` 和 `/app/.cache` 挂载到主机目录，并把 9321 端口映射到主机（`127.0.0.1:9321:9321` 即可）。

## 它做什么

| 脚本 | 频率 | 作用 |
|---|---|---|
| 自动修复 `danmu-autofix.py` | 2 分钟 | 核对播放器的自动匹配（按 TMDB 季号、首播年份、播出日期），对了就锁定、错了就改，写入 `AUTO_MATCH_MAPPING_TABLE`；韩剧源被限流时自动重启换身份 |
| 预取 + 保温 `danmu-warm.py` | 每分钟 | 看一集就把后两集弹幕抓进缓存；最近看过的剧在搜索缓存过期后立刻重搜 |
| 追剧刷新 `danmu-refresh.py` | 30 分钟 | 连载剧更新后刷新剧集列表，避免拉到别的剧 |
| 补丁 `danmu-patch.py` | 5 分钟 | 给韩剧源、腾讯、爱奇艺、芒果打并发抓取补丁（大集弹幕约 15 秒 → 5 秒内）；镜像更新后自动重打 |
| 自检 `danmu-selfcheck.py` | 10 分钟 | 容器停了、脚本报错、镜像更新后补丁或日志格式对不上时推送到手机；正常时不打扰 |
| 自动更新 `danmu-booster-update.py` | 6 小时 | 仓库有新提交就更新脚本和补丁（先做语法检查，失败不更新） |

报告写在 `<danmu-api 目录>/autofix-report.log`，`danmu-booster report` 查看。

## 上游更新怎么办

```
上游发新版 ──► GitHub Actions 每天对比最新镜像（补丁对应的文件、脚本依赖的日志字样、配置项）
                │
                ├─ 兼容 ──► 什么都不做
                └─ 不兼容 ─► 开 compat issue（可推送 Telegram）
                              └─► 云端适配任务按 PORTING.md 移植补丁、提 PR
                                    └─► 你确认合并 ──► 各服务器 6 小时内自动更新、打上新补丁
```

在适配合并前，服务器上对不上的那个补丁会自动跳过（该平台恢复原速度），其他功能照常；自检会推送说明。

可选：在仓库 Settings → Secrets and variables → Actions 添加 `TG_TOKEN`、`TG_CHAT`，出现需要适配的情况和适配 PR 时会推送到 Telegram。

## 配置

`/opt/danmu-booster/booster.conf`（安装时自动探测生成，`danmu-booster config` 编辑）：

| 项 | 说明 |
|---|---|
| `DANMU_DIR` | danmu-api 目录（含 `config/.env`、`.cache`） |
| `CONTAINER` / `API_BASE` | 容器名、本机访问地址 |
| `ACCESS_LOG` | 反代访问日志（nginx / Nginx Proxy Manager 格式）；留空读容器日志 |
| `SELF_IPS` | 这些 IP 的请求不算播放器（本机公网 IP 等） |
| `TMDB_PROXY` | 查 TMDB 用的 HTTP 代理，留空直连 |
| `NOTIFY` 等 | 推送设置，用 `danmu-booster notify` 写入 |
| `AUTO_UPDATE` | 1 自动更新 / 0 关闭 |
| `HANJUTV_HEAL` | 1 韩剧源被限流时自动重启容器 / 0 关闭 |
| `NAME` | 服务器名字；装了多台时填上，推送标题会带上它，如 `[新加坡]` |

## 命令

```
danmu-booster status | notify | test | check | update | patch | report | logs <名> | config | uninstall
```

## 许可

本仓库的补丁文件基于 danmu_api 源码修改，按 [AGPL-3.0](LICENSE) 发布，与上游一致。
