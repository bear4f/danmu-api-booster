# 上游更新后的适配方法

每天的兼容性检查（`.github/workflows/compat.yml` → `ci/compat_check.py`）发现最新 `logvar/danmu-api` 镜像和本仓库不兼容时，会开一个带 `compat` 标签的 issue。适配的人（或云端适配任务）照下面做，然后提 PR。

## 取得上游新源码

镜像就是用上游 [huangxd-/danmu_api](https://github.com/huangxd-/danmu_api) 的 `main` 分支构建的，`danmu_api/` 目录即镜像里的 `/app/danmu_api/`。

```bash
git clone --depth 50 https://github.com/huangxd-/danmu_api /tmp/upstream
sha256sum /tmp/upstream/danmu_api/sources/{hanjutv,tencent,iqiyi,mango,base,animeko}.js /tmp/upstream/danmu_api/utils/{http-util,cache-util}.js /tmp/upstream/danmu_api/apis/dandan-api.js
```

用 issue 里写的 sha256 核对：上游 main 上的文件 sha 要和 issue 里的一致。不一致说明 main 又变了，以 main 为准，提 PR 后兼容性检查会再核对镜像。

## 一、补丁移植（issue 里出现"补丁需要移植"）

`patches/manifest.json` 记录"上游原版 sha256 → 补丁版文件"。**旧版本的条目不要删**：还没更新镜像的服务器要靠它们。

1. 先试着直接套用旧补丁：
   ```bash
   cp /tmp/upstream/danmu_api/sources/mango.js /tmp/mango.js
   patch /tmp/mango.js < patches/mango/<旧sha前12位>.diff
   ```
   能干净套上就看一眼结果有没有套错位置。套不上就按下面每个补丁的**意图**在新代码上手工重写。
2. 新补丁版保存为 `patches/<名字>/<新上游sha前12位>.js`，同时生成 diff：
   ```bash
   diff -u --label a/danmu_api/sources/mango.js --label b/danmu_api/sources/mango.js \
     /tmp/upstream/danmu_api/sources/mango.js patches/mango/<新sha12>.js > patches/mango/<新sha12>.diff
   ```
3. 在 manifest 对应文件的 `variants` 里加一条：`"<新上游完整sha256>": {"file": "mango/<新sha12>.js", "upstream_version": "<版本号>"}`。
4. `node --check patches/mango/<新sha12>.js`。
   补丁版文件的注释里必须有 `[…补丁]` 字样（如 `[并发补丁]`）：打补丁脚本靠它认出自己改过的文件，以后同一上游版本的补丁再改时能自动换成新版。
5. 如果上游已经自己做了同样的优化（比如已改成工作池并发、已删掉网页标题请求），这个文件就不用再打补丁：把新版 sha256 加进它的 `compatible`（`{"<sha256>": "<版本号>，上游已内置"}`），并在 PR 里说明。旧条目保留。**每个文件的新 sha 必须出现在 `variants` 或 `compatible` 里**，否则服务器会一直停在旧版不升级。

### 各补丁的意图

1.23.0 起腾讯、爱奇艺、芒果有"通道回退"（主接口抓不到就换备用接口），工作池里要调用 `this.getEpisodeSegmentDanmu(...)`，不要自己拼请求，否则会丢掉回退。

`sources/` 下的补丁（`animeko.js` 除外）都只改"怎么并发抓取"，不改抓取结果：返回的弹幕列表、顺序、日志里的错误提示要和原版一致。

| 文件 | 原来的问题 | 补丁做法 |
|---|---|---|
| `hanjutv.js` | 弹幕接口按 `fromAxis/toAxis` 时间窗翻页，一集 50+ 页串行翻，约 15 秒 | 把整集按 10 分钟切成段（最多 24 段），4 个并发工作者各自按原逻辑翻页；某段返回 `nextAxis >= MAX_AXIS` 或整段 10 分钟没有弹幕时记为片尾，后面的段不再抓；单页超时从 10 秒降到 4 秒、重试 2 次；最后按时间顺序拼回并按 `did` 去重；全部失败时抛出第一个错误 |
| `tencent.js` | ①抓弹幕前先请求一次视频网页，只为在日志里打印标题（每集白等 0.5–1.6 秒）；②分段按批次并发，每批要等最慢的那段 | ①删掉网页请求和标题日志；②改成工作池：`concurrency`（读 `TENCENT_CONCURRENCY`）个工作者，谁空了谁接下一段，结果按原分段顺序放回，失败的段照原样记 warn 日志；③1.23.0 起处理弹幕更吃内存，17 万条的电影要约 340 MB 堆（1.22.4 约 250 MB），小内存机器会崩：每段到手后只留 `formatComments` 用到的 `time_offset` / `content` / `content_style` / `up_count` 四个字段，降回约 250 MB。上游 `formatComments` 若用到新字段，这里要一起加上 |
| `iqiyi.js` | 同腾讯 ①② | 同腾讯，并发数读 `IQIYI_CONCURRENCY`；③1.22.4 起每段都过一遍 dan-any（WASM），补丁去掉这步，直接用原有的 `_parseIqiyiXmlDanmu` / `_parseIqiyiProtoDanmu`（1.23.0 起这步在 `parseIqiyiPayload` 里）；④1.23.0 改用 `decompressDanAnyBytes` 解压，会把碰巧以 `1f 8b` 开头的 brotli 分段当成 gzip、丢掉整段，补丁对 `.br` 分段传 `codecHint: 'BROTLI'` |
| `mango.js` | 一次性同时发出全部分段请求（常见约 100 个），叠加其他抓取会超过出站代理连接上限，部分请求卡到超时 | 改成最多 32 个同时进行的工作池，结果顺序与原来一致 |
| `base.js` | 1.22.4 起 `normalizeComments` 先用 dan-any 解析，1.7 万条弹幕要 4–5 秒，期间整个服务不响应 | 优先用各平台自带的 `formatComments`（1.22.3 的做法），出错才走 dan-any。代价：腾讯等平台的渐变色弹幕按单色显示 |
| `utils/http-util.js` | 1.22.4 起，①请求公网地址时用自带的 undici dispatcher 固定 IP 直连，绕过 `NODE_USE_ENV_PROXY` / `HTTPS_PROXY`；②每个请求都单独查一次 DNS，几十个分段要排队几秒；③`httpGet` 收到响应头就取消超时，正文传到一半卡住会一直等（实测 120 秒，1.22.3 也有） | ①配了环境变量代理时不传这个 dispatcher，交给 Node 内置 fetch 走代理；没配代理时行为和原版一样；域名、解析地址的公网校验保留；②同一主机的解析结果缓存 60 秒，并发请求共用一次解析；③`httpGet` 收到响应头后继续给正文计时：有重试的请求 8 秒、没有重试的 30 秒。1.22.5 起上游自带环境变量代理支持，补丁只剩 ②③ |
| `utils/cache-util.js` | 1.22.5 起过期弹幕移进"兜底池"，至少留 24 小时、最多 200 集，不看条数；热门剧一集几万条，内存会越积越多直到服务崩溃重启；正常缓存同样只限 500 集，1.23.0 连续加载 4 部 17 万条的电影就会撑爆 499 MB 的堆 | `trimCommentCacheTotal()`：每次写入缓存后，兜底池和正常缓存合计超过 20 万条就从最早的删起（先删兜底池），刚写入的那一集总是保留。1.22.4 及更早没有兜底池、每集占用也小，同样的测试不会崩，不用这一项 |
| `utils/cache-util.js`（编号） | 弹幕编号全局递增：连载剧后来更新的集，编号隔着别的剧（第 6 集 62086，第 7 集 62212）。播放器点"下一集"是直接把编号加 1，于是拿到别的剧的弹幕 | 标记 `[编号补丁]`。`pickEpisodeId()`：`addAnime` 里新的集优先接着上一集的编号往下排（没人用，或同一个播放地址只是改了标题）；接不上就另起一段，和前面隔 `EPISODE_ID_GAP`（100）个空号，留给前面那部剧以后更新。单独调用的 `addEpisode` 不变。上游测试会多 2 个预期内的失败，都是钉住"紧接着编号"的："each anime batch scans references once…"、"Local Redis priority…"（里面的 overflow 一项） |
| `apis/dandan-api.js` | ①匹配：多集剧固定加 100 分，平台得 0 分的候选也算"命中第一个平台"，`PLATFORM_ORDER` 第二个及以后的平台没有机会，常选到弹幕很少的平台（如咪咕）；②`/search/episodes` 按来源顺序返回，播放器取第一条，可能是别的剧或弹幕很少的平台；③搜不到想要的季时，原版拿别的季、番外、衍生节目、剧场版顶替 | ①`matchAniAndEp` 返回 `platformHit`；没真正命中平台的结果先留着，在同名同年、集号相同的条目里按 `PLATFORM_ORDER` 继续找，找到就换平台，找不到仍用原结果；②`orderEpisodeSearchResults()`：剧名和搜索词一致的排前面，同名同年的按 `PLATFORM_ORDER` 重排，没有想要的那一集的排后面；③`selectAnimeMatch` 入口用 `isRelatedCandidate()` 去掉不相干的候选（`SPINOFF_WORDS` 里的番外、衍生、加长等版本，剧集查询遇到的剧场版，年份差一年以上的，片名没有共同字词的），`candidateSeasonFor()` 判断候选是第几季，季号不同的不顶替，`conflictsWithEpisode()` 去掉片名不完全一致、集号又不同的结果；都没有就返回不匹配，由 `danmu-autofix.py` 再找。换平台和重排不动动漫库（dandan / bahamut / animeko）的条目；手动选过的、`TITLE_PLATFORM_MAP` 指定的不受③影响。这个补丁会改变匹配结果，上游测试会多约 765 个失败，都属于预期：绝大多数是 `match-regression` 里的随机用例"旧命中保持"（钉住原版拿错季、错剧顶替的行为，补丁后变成不匹配），另有 "D 全集无集号的附加集条目保留可匹配"、"a wrong-season fallback is replaced only with a verified episode"、"第一季、电影模式…旧 fallback 命中保持不变"、"fallback matching prefers the candidate of the target season"。移植后要确认失败里没有"原来配对、现在配错"的 |
| `apis/dandan-api.js`（编号） | 同上。编号补丁只管以后新排的编号，缓存里已经断号的剧、动漫库里分季拼起来的条目仍会断 | `getComment` 入口的 `correctNextEpisodeId()`：看这个客户端 2 分钟内最后打开的 `/bangumi`（没有就看它上一次取弹幕的剧）。要的编号不在这部剧里、又紧跟在它某一集后面（最多差 5），就换成它真正的下一集；还没有下一集就返回空，不给别的剧的。最后一次操作是 `/match` 或搜索、编号所属的剧 10 分钟内被这个客户端打开过、请求来自本机或容器网桥（脚本）时都不改。改动会记日志 `[编号补丁] 弹幕编号 A 改为 B：…`，`boostconf.py` 和 `danmu-autofix.py` 靠它认出播放器实际拿到的是哪一集，改字样要一起改 |
| `apis/dandan-api.js`（弹幕数） | 手动搜索（`/search/anime`、`/search/episodes`）的列表按来源顺序排，弹幕很少的平台可能排在前面；脚本里的弹幕数比较只管自动匹配（`/match`），手动选剧用不上 | 标记 `[弹幕数补丁]`。`orderByDanmuCount()`：片名、季、年份都相同的条目之间比同一集的弹幕数（电影比正片），多的排前面，只在它们原来占的位置里互换，别的剧、别的季不动。`estimateDanmuCount()` 每个平台取 4 个分段估算，不抓整集（整集抓取会让内存接近翻倍，400 MB 上限的容器会崩）；分段表里开始时间超过片长的要去掉（B 站会补到 100 段）。结果记 12 小时，每次搜索最多比 8 组、最多等 4 秒，没量完的下次搜索用。只在 `searchAnime` 收到 1 个参数时（`worker.js` 的外部请求）才排，内部调用不受影响。`TITLE_PLATFORM_MAP` 命中的、`config/danmu-count-skip.txt` 里的剧（`danmu-warm.py` 按 `COUNT_CHECK_SKIP` 写）不动。移植时确认：`worker.js` 仍只传 1 个参数；各源的 `getEpisodeDanmuSegments` / `getEpisodeSegmentDanmu` 还在 |
| `animeko.js` | Bangumi 搜索依次试镜像域名、官方 API，每个等 5 秒；某个节点长期不通（如新加坡连不上部分镜像）时，每次搜索都白等它的超时，整次搜索要等最慢的源，实测固定多 10–15 秒 | 只改 `search()` 里的两处搜索 POST：经 `searchNodePost()` 发送，按节点（origin）记连续失败次数，连续 2 次失败后冷却 5 分钟，再失败依次加倍到 60 分钟封顶，冷却中直接抛错交给原有失败处理试下一个节点；成功即清零；空结果不算失败；超时仍是 5 秒。注意：这个补丁会改变行为（冷却期间该节点的结果拿不到），不是纯并发优化 |

清单字段：`dir` 是文件在 `danmu_api/` 下的目录（默认 `sources`）；`compatible` 列出不需要补丁的上游版本。

`http-util.js` 变了时，先看上游是否还会绕过代理：兼容性检查的"出站代理"一项会实测。新版原版已经能走代理、也不再逐个请求查 DNS，就把它的 sha 加进 `compatible`，不用再出补丁；否则照上表移植。

## 二、日志字样变了（issue 里出现"找不到日志字样"）

`compat.json` 的 `anchors` 列出脚本靠哪些日志行工作、哪些脚本用到（`used_by`）。

1. 在上游新源码里找到对应日志的新写法（`grep -rn` 原字样的一部分，或看 git log 里这行的改动）。
2. 修改 `used_by` 里的脚本，让它**同时认新旧两种写法**（服务器上新旧镜像会并存一阵子）。
3. 把 `compat.json` 里的 `text` 改成新写法；旧写法不再需要检查。
4. 如果上游删掉了这条日志、没有替代：在 PR 里说明影响，相关功能降级（脚本里跳过），不要让脚本报错。

## 三、配置项不见了（"找不到配置项"）

看上游 changelog / git log 是改名还是删除。改名：更新 `compat.json` 的 `env_keys`、`templates/recommended.env` 和用到它的脚本。删除：从清单里去掉，在 PR 里说明。

## 四、锁定规则失效（"锁定规则不生效"）

自动修复把匹配结果写进 `AUTO_MATCH_MAPPING_TABLE`，格式如 `现在就出发 S02E01 -> 现在就出发 第2季(2024)【综艺】 S02E01 @qq`。检查会把这样一条规则装进新镜像实测；不生效说明上游改了规则的解析或搜索过滤（2026-12 就改过：目标的季号必须和标题里的"第N季"一致）。

1. 看上游 `danmu_api/apis/dandan-api.js` 里处理这张表的代码，弄清新版认什么写法。
2. 改 `bin/danmu-autofix.py` 的 `seg_rules`（写规则）和 `rule_broken`（认出要重写的旧规则），新旧版本都要能用。

## 提 PR 前

```bash
python3 -m py_compile bin/*.py ci/*.py tools/*.py
bash -n install.sh bin/danmu-booster
```

PR 会自动跑兼容性检查（带 `--strict`：补丁语法错误或冒烟测试失败会让检查不通过）。PR 描述里写清楚：上游版本、每个文件是"套用旧 diff 成功 / 手工重写 / 上游已内置"、改了哪些脚本。合并前各服务器停在旧版；合并后 6 小时内自动更新脚本，再升级镜像并打上新补丁（`bin/danmu-image.py`）。
