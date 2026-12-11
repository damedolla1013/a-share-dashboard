# 权益配置-三票分档制

一个自包含的估值看板：按 **PB 分位定档 + 三指标投票** 给出权益仓位建议，
保留十年日频历史序列与逐日决策记录。

## 它解决什么

| 需求 | 实现方式 |
|---|---|
| 数据每天自动更新到最新 | 计划任务跑 `refresh_job.py`，比对最新交易日，过期才抓取；被东财封锁时自动冷却重试 |
| 只用收盘价，不用盘中价 | **18:00 之前不把当天纳入统计**；18:00 后的快照才算当日收盘 |
| 历史数据可查 | `data/*.csv` 保存 10 年日频序列，页面可回看任意历史日 |
| 判断记录可查、跨设备可读 | `data/records.jsonl` 每个交易日一条；`data/positions.csv` 记录实际仓位 |
| 别的电脑也能看 | GitHub Pages 静态托管（本地抓数后推送，服务器只部署），或直接拷走 `择时-评估体系(权益).html`（完全离线可用） |

## 快速开始（本地 · 日常一键）

**双击项目根目录的 `启动.bat`** 就够：

1. 打开一个控制台窗口，跑一遍 `refresh_only.bat` 的完整链路（找 Python → 陈旧锁自动放行 → 抓数补洞 → 重建页面 → 提交推送）；
2. 打印本次日志的最后 14 行 + 一行状态摘要（**数据日期 / PB / 破净率 / ERP / 上证 / 档位/目标/实际/偏离**）；
3. 拉起本地服务 `http://127.0.0.1:8899/` 并用默认浏览器打开看板（根路径自动跳转到页面）；
4. 窗口停住等你按键，方便看清是成功还是哪一步失败。

计划任务哪天没跑（电脑睡眠、被锁挡住、依赖被重置），双击它就能补上，不用记命令。加参数 `启动.bat --no-pause` 则不等待按键。

```bash
pip install -r requirements.txt      # 换过 Python 环境后先跑一次

# 下面是它内部做的事，手动执行等价：
python scripts/build_dashboard.py --auto   # 数据已最新时约 1 秒
python scripts/refresh_job.py              # 抓数 + 重试 + 重建 + 推送
open_dashboard.bat                         # 只打开页面（不刷新数据）
```

页面数据全部内嵌，直接双击 `择时-评估体系(权益).html`（`file://`）也能看，但**「写入 positions.csv」需要 http/https 来源**——浏览器不允许 `file://` 页面写本地文件。所以本地要用 `open_dashboard.bat`（走 127.0.0.1），或直接开线上 Pages 地址。

## 目录结构

```
启动.bat                  一键：刷新数据 + 打印状态 + 起服务并打开浏览器（日常用这个）
open_dashboard.bat        只刷新一次数据并打开页面（不推送、不打印状态）
refresh_only.bat          计划任务调用：静默刷新 + 写日志（不打开浏览器）
run_hidden.vbs            配合计划任务隐藏控制台窗口
择时-评估体系(权益).html  页面（数据全部内嵌，双击即可打开）
index.html              Pages 根路径的跳转页
.github/workflows/
  deploy.yml            推送后自动部署到 GitHub Pages（不抓数）
scripts/
  pb_snapshot.py        数据抓取与序列生成（东财接口）
  build_dashboard.py    构建页面 + 决策记录
  serve.py              本地静态服务（127.0.0.1:8899，直写 positions.csv 需要 http 来源）
  status_line.py        从页面数据块里压出一行状态摘要（启动.bat 用）
  lock_guard.py         每日作业的锁守卫（陈旧锁 3 小时自动接管）
  gh_api.py             git push 不通时的 GitHub API 推送兜底
  refresh_job.py        每日作业：抓数 + 抗封锁重试 + 重建 + 提交推送
data/
  hs300_pb_history.csv  沪深300 加权PB 日频序列
  all_a_below_history.csv 全A 破净率日频序列
  hs300_erp_history.csv ERP 日频序列
  sse_index_history.csv 上证指数日收盘点位（走势图 / 年化收益率表，仅展示不投票）
  records.jsonl         逐日决策记录（自动生成）
  positions.csv         实际仓位变动（页面「写入 positions.csv」直接写盘，也可手工编辑）
logs/                   运行日志（不入库）
```

## 数据口径

- **加权PB** = Σ总市值 ÷ Σ净资产（不复权价 ÷ 当期每股净资产）
- **破净率** = 全A 股中 PB < 1 的只数占比
- **ERP** = 沪深300 盈利收益率(TTM) − 10 年期国债收益率
- **分位** = 滚动窗口内「小于等于当前值」的样本占比，**不含当日**
- 分位窗口取 3 / 5 / 10 年，**主口径 5 年**
- 序列自 2016 年起自建，与中证指数官方 PB 可能存在小差异

### ⚠ 收盘口径（重要）

A 股 15:00 收盘，但数据商要到收盘后才完成结算。因此本项目规定：

> **18:00 之后的快照才视为「当日收盘数据」写入历史序列；18:00 之前一律不把当天纳入统计。**

这样可以避免把盘中价当成收盘价，永久污染分位基准。
如果计划任务在 17:59 提前触发，脚本会自动等待到 18:00 再取数。

> **时区**：18:00 一律指**北京时间**。脚本用 `zoneinfo` 显式取北京时间，
> 不依赖运行机器的系统时区——这样在本地（UTC+8）、GitHub Actions（UTC）、
> 或任何服务器上口径都一致。

## 记录实际仓位

仓位有两个入口，**页面上的「权益仓位」只有一个来源：仓位比例分配里三项金额推算的比例**
（权益 ÷ 三项合计）。页面不再有单独的「真实仓位」输入框，避免两套数字打架。

**入口 1 · 页面直写**（推荐，Chrome / Edge）：填好三项金额 → 点「确认」→「写入 positions.csv」，
选一次项目里的 `data` 目录，之后每次确认都自动覆盖同日行。

**入口 2 · 下载后覆盖**（直写不可用时的兜底）：点「下载 positions.csv」，把下载到的文件覆盖到
`data/positions.csv`，再运行一次刷新。适用于提示「目录无效」、`file://` 打开、或换过浏览器的情况。
下载内容是「页面已知台账 + 今天这行」，日期升序、同日只留一行、带 BOM（Excel 直接识别中文）。

**入口 3 · 手工编辑** `data/positions.csv`，追加一行：

```csv
date,position,note
2026-11-27,30.0,初始仓位
2026-12-15,45.0,加至目标仓位
```

下次构建时，页面上的「当前仓位」会自动取最后一行的值，
决策记录里的「实际」「偏离」也会同步更新。

改完后提交并推送，线上站点才会更新：

```bash
git add data/positions.csv
git commit -m "update position"
git push
```

## 部署到 GitHub Pages

### 架构：本地抓数，服务器只部署

```
本地电脑（Windows 计划任务，18:10）
  └─ refresh_only.bat → refresh_job.py
       ├─ 抓东财（失败自动重试，扛临时封锁）
       ├─ 重建 择时-评估体系(权益).html + records.jsonl
       └─ git commit & push
                    ↓
         GitHub 仓库（存数据 + 托管页面）
                    ↓
         GitHub Actions（.github/workflows/deploy.yml）
           └─ 打包静态站点 → 部署到 Pages
                    ↓
   https://<你的用户名>.github.io/<仓库名>/
```

**为什么不让 CI 抓数？** 东财会对触发风控的 IP 做临时封锁（表现为连接被
直接掐断，而非返回 429）。GitHub 的 runner 在海外机房 IP，被封概率远高于
家用宽带——这是实测确认的。所以把「抓数」放在本地，把「部署」放在云端。

### 1. 建仓库并推送

本地仓库已初始化并提交，直接加远程并推送即可：

```bash
cd /d "D://workbuddy save//2026-11-28-17-13-42"
git remote add origin https://github.com/<你的用户名>/<仓库名>.git
git push -u origin master
```

> 路径含空格（`workbuddy save`），`cd /d` 后一定要加引号。
> 推送时提示输入密码，请用 **Personal Access Token**（勾选 `repo` 权限），
> GitHub 已不接受账号密码推送。

### 2. 把仓库设为 Public（免费 Pages 的硬性前提）

仓库 → **Settings → General** → 最下方 **Danger Zone** →
**Change visibility** → **Change visibility** → 选 **Public** → 确认。

> **GitHub 免费账户的 Pages 只支持公开仓库。** 私有仓库在 Settings → Pages
> 里无法选择 Build source，会一直 404。
> 仓库里放的是市场数据（PB / 破净率 / ERP 序列）和自己的仓位记录，
> 不含账号密码等敏感信息。若仍希望保持私有，可改用 Cloudflare Pages
> （支持私有仓库），但要多注册一个账号并配置授权。

### 3. 开启 Pages

仓库 → **Settings → Pages** → **Build and deployment** → **Source** 选
**GitHub Actions** → Save。

工作流里的 `actions/configure-pages` 也会自动尝试开启，手动确认一次更稳妥。

### 4. 试跑一次部署

1. 仓库顶部 → **Actions** 标签
2. 左侧选 **Deploy to Pages**（若显示 `This workflow was disabled`，
   点横幅上的 **Enable workflow**）
3. 右侧 → **Run workflow** → 分支选 `master` → 点绿色 **Run workflow**
4. 等 1~2 分钟，状态变绿后右侧会出现站点链接

访问地址：`https://<你的用户名>.github.io/<仓库名>/`

### 5. 日常自动运行

| 环节 | 在哪里跑 | 频率 |
|---|---|---|
| 抓数 + 重建 + 推送 | 本地 Windows 计划任务 | 每交易日 18:10 |
| 部署 Pages | GitHub Actions（推送触发） | 每次推送后自动 |

页面上的「数据至 X 日」永远反映**本地最后一次成功抓取**的日期——
服务器端不产生任何数据，所以不会出现「网页比本地新」或「比本地旧」的错觉。

### ⏰ 关于时区

「18:00 收盘口径」一律按**北京时间**判断。脚本用 `zoneinfo` 显式取北京时间，
不依赖运行机器的系统时区——这样在本地（UTC+8）、GitHub Actions（UTC）、
或任何服务器上口径都一致。

### ⛡️ 关于东财的临时封锁

东财对高频访问会按 IP 做临时封锁。已做三重防护：

1. **保守请求间隔**（1.0s / 批次 1.5s），不做「提速」压测
2. **内层退避**：识别「连接被掐断」特征，冷却 10→20→40→60 秒后重试
3. **外层长冷却**：`refresh_job.py` 按 5 / 15 / 30 分钟重试，累计约 1 小时，
   足以等到封锁解除

封锁是临时的，通常几十分钟到几小时。日志里的 `[封锁]` 行会明确提示。

## 已知风险

| 风险 | 说明与应对 |
|---|---|
| **东财接口变动** | 无官方 API 承诺，字段可能变。抓取失败时日志会明确报错；页面顶部始终显示「数据至 X 日」，不会假装最新 |
| **东财按 IP 临时封锁** | 实测会发生（连接被直接掐断）。已做三重防护（保守间隔 + 内层退避 + 外层长冷却）；封锁通常是临时的 |
| **仓库公开 = 数据公开** | 免费 Pages 要求公开仓库。若数据不宜公开，改用 Cloudflare Pages（支持私有仓库）或自建服务器 |
| **CI 不抓数** | 部署工作流只做部署，不访问东财——这正是为了避开海外 IP 被封。代价是：本地电脑不开机时，站点就不会更新 |
| **本地与远程推送冲突** | 本地任务会 `git push`；推不上去（冲突、或 `github.com` 被链路掐断）时会自动改用 **GitHub API 推送兜底**，见下节。仍失败时日志会给出原因 |
| **定时任务延迟** | Windows 计划任务在 18:10 触发；若电脑当时关机/睡眠，当天不会更新，**双击 `启动.bat` 补跑**（自动刷新 + 打印状态 + 打开页面） |
| **写入提示「目录无效 · 未找到 positions.csv」** | 浏览器记住的那个文件夹里没有 `positions.csv`（当初选错目录，或文件被挪走）。点「改目录」重选项目里的 `data`；不想折腾就直接点**「下载 positions.csv」**，覆盖到 `data/positions.csv` 后重跑刷新 |

### 推送通道：git 优先，API 兜底

本机网络下 `git push`（走 `github.com`）经常被掐断（`schannel: server closed abruptly` / `CONNECT tunnel 502`），而 `api.github.com` 仍可达。所以 `refresh_job.py` 在 `git push` 失败后会自动调用 `scripts/gh_api.py`，用 Git Data API 把文件写进远端 `master`，Pages 照常重新部署。

- token 放在项目根目录 **`github_token.txt`**（明文，仅本机；已加入 `.gitignore`，不会进公开仓库），或改用环境变量 `GITHUB_TOKEN`
- API 推送按 **blob sha 比对**，只上传真正变化的文件（每天通常 3~7 个），内容取自 `git cat-file`，不受工作区 CRLF 影响；无差异时直接返回「远端已一致」
- 想确认通道状态：`python -c "import sys;sys.path.insert(0,'scripts');import gh_api;print(gh_api.push_files('git','noop'))"`

## 成本

- 本地运行：**¥0**
- GitHub Pages：**¥0**（需公开仓库）
- 国内轻量云（备选）：约 ¥5–30/月
