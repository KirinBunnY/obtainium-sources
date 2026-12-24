# obtainium-relay

自动抓取米游社安卓版的最新版本信息，生成 [Obtainium](https://obtainium.imranr.com/) 自定义源页面（`index.html`）。

本仓库的中转页面现在**只保留米游社**。原神、云·原神、云·星穹铁道、云·绝区零、植物大战僵尸2、TapTap、好游快爆、CHelper 已从中转源移除，不再由本仓库抓取或提供。

## 支持的应用

| 应用 | 版本 / 链接来源 |
| --- | --- |
| 米游社 | 米游社官方版本 API |

## 工作原理

- `update_source.py` 请求米游社官方版本 API，拼接官方 APK 下载地址，并按固定格式生成 `index.html`。
- 每次运行都会实时查询官方接口，正常情况下拿到当前最新版本。
- 抓取使用线程本地 `requests.Session`；重试、退避与预算判断统一由 `get_with_retry` 负责，超时会按本轮剩余预算收紧，不自动关闭 HTTPS 证书校验。
- 主抓取默认总预算为 180 秒，可用 `--budget` 调整。预算耗尽后会把未完成的抓取记为失败，不再无限等待。
- 当前页面行只包含版本和文件名参考，不包含发行或构建时间。
- 运行结束后会清理本地缓存目录（如 `__pycache__`），用 `--no-cleanup` 可关闭。

## 失败时沿用上次成功值

页面采用「尽力而为」的发布方式：

1. 抓取成功时，用最新结果生成页面；
2. 抓取失败时，沿用 `sources-last-good.json` 里上一次成功的版本与链接，并在页面上标注 `[沿用 …]` 与一行同步时间；
3. 抓取失败且没有任何历史值时不生成页面，保留上一次的 `index.html`。

如果状态文件丢失，脚本会退回到从现有 `index.html` 反推上次成功值（兼容没有 `data-*` 属性的旧页面）。

⚠️ 即使抓取失败，只要降级标记、页面内容或状态发生变化，仍可能产生一次提交。若连续失败且页面与状态都没有新变化，脚本会复用旧时间戳，Git 没有 diff 时才跳过提交。此时脚本会额外打印一条提示，并更新 `sources-status.json` 中的 `ok`、`stale` 与 `duration_ms`，便于区分抓取失败和正在沿用旧数据。

退出码：

| 退出码 | 含义 | GitHub Actions 表现 |
| --- | --- | --- |
| `0` | 抓取成功 | 绿色 |
| `1` | 抓取失败但已用上次成功值补齐并推送 | 红色（页面已更新，红灯表示上游接口需要处理） |
| `2` | 无法生成页面（无可用结果且无历史值） | 红色 |
| `3` | 命令行遇到未预期的程序异常 | 红色，不进入提交流程 |

不加 `--write`（且不在 GitHub Actions 中）时只是只读预览：不会写页面、状态或结果快照，但抓取失败或降级时仍会返回 `1`。加 `--strict` 后，任何抓取失败（包括只能沿用历史值）都返回 `2`，只读预览也一样。

## 自动更新

仓库内置 GitHub Actions 工作流（`.github/workflows/update.yml`）：

- 每天北京时间 06:30 自动运行一次；
- 每次生成后，只有 `index.html` 或 `sources-last-good.json` 的内容相比仓库版本确实有变化，才自动提交并推送（提交信息：`Auto-update: 同步应用最新版本`）。版本、链接、参考标识和抓取时间都没变时会复用旧时间戳，状态文件的 `updated_at` 也只在内容变化时刷新，因此不会仅仅因为每天运行就产生新的时间戳提交；
- 也可以在 Actions 页面手动触发（`workflow_dispatch`）；
- 定时任务与手动触发会排队执行（`concurrency`），不会互相抢着推送；
- 运行结束后写入运行摘要，列出本次抓取失败的来源与原因；
- 抓取失败时任务变红提醒，但页面已经推送完成。

另外还有 `.github/workflows/tests.yml`，每次推送或提交 PR 时运行单元测试。

## 本地运行

需要 Python 3.12+：

```bash
pip install -r requirements.txt
python update_source.py
```

本地运行默认只输出抓取结果，不会生成 `index.html`；`index.html` 由 GitHub Actions 自动更新时生成并提交到 GitHub。

可选参数：

```bash
python update_source.py --write                      # 允许写入文件
python update_source.py --output build/index.html    # 指定输出路径，默认 index.html
python update_source.py --state sources-last-good.json  # 上次成功结果记录，默认同名文件
python update_source.py --jobs 4                     # 调整并发线程数，默认 8
python update_source.py --budget 30                  # 整轮抓取总预算（秒），默认 180
python update_source.py --status sources-status.json # 本轮结果快照路径，默认同名文件
python update_source.py --strict                     # 任一次抓取失败即返回 2
python update_source.py --no-cleanup                 # 不清理缓存目录，便于反复运行
```

退出码见上文，可配合 `echo $?` 之类的检查使用。

## 测试

单元测试不访问网络，覆盖米游社版本号解析与链接拼接、降级合并、状态文件读写、时间戳复用与连续故障稳定性、页面格式、线程本地会话与重试预算、写入策略和退出码：

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```

## 在 Obtainium 中使用

自定义源地址：

```text
https://raw.githubusercontent.com/KirinBunnY/obtainium-relay/main/index.html
```

1. 打开 Obtainium，进入“添加应用”；
2. 选择自定义源（Custom），填入本仓库 `index.html` 的在线地址（GitHub Pages 或 raw 链接均可）；
3. 页面中的 `米游社: <a href="…">v版本</a> (文件名参考: mihoyobbs)` 行会被 Obtainium 解析为版本与 APK 下载地址。标注了 `[沿用 …]` 的行表示本次抓取失败，页面上是上一次成功的链接，仍然可以正常安装。

> 页面每行的结构是 Obtainium 解析的依据：`应用名: <a href="直链">v版本</a> (文件名参考: 标识)`。脚本只在 `<p>` 标签上附加 `data-source` / `data-fetched-at` 属性，并在有降级时于页面顶部加一行同步说明，其余部分保持不变。

## 免责声明

本项目仅供个人学习与自用。所有下载链接均来自应用官方渠道，版权归原厂商所有。
