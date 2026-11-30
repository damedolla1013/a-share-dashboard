# A股估值看板 · 三票分档

一个自包含的估值看板：按 **PB 分位定档 + 三指标投票** 给出权益仓位建议，
保留十年日频历史序列与逐日决策记录。

## 它解决什么

| 需求 | 实现方式 |
|---|---|
| 数据每天自动更新到最新 | 定时任务跑 `--auto`，比对最新交易日，过期才抓取 |
| 只用收盘价，不用盘中价 | **18:00 之前不把当天纳入统计**；18:00 后的快照才算当日收盘 |
| 历史数据可查 | `data/*.csv` 保存 10 年日频序列，页面可回看任意历史日 |
| 判断记录可查、跨设备可读 | `data/records.jsonl` 每个交易日一条；`data/positions.csv` 记录实际仓位 |
| 别的电脑也能看 | GitHub Pages 静态托管，或直接拷走 `dashboard.html`（完全离线可用） |

## 快速开始（本地）

```bash
pip install -r requirements.txt

# 刷新数据并重建页面（数据已最新时约 1 秒，需要抓取时约 100 秒）
python scripts/build_dashboard.py --auto

# 打开页面
open_dashboard.bat        # Windows：刷新 + 自动打开浏览器
```

也可以直接双击 `dashboard.html`——它是完全自包含的静态文件，不联网也能用。

## 目录结构

```
dashboard.html          页面（数据全部内嵌，双击即可打开）
index.html              Pages 根路径的跳转页
scripts/
  pb_snapshot.py        数据抓取与序列生成（东财接口）
  build_dashboard.py    构建页面 + 决策记录
data/
  hs300_pb_history.csv  沪深300 加权PB 日频序列
  all_a_below_history.csv 全A 破净率日频序列
  hs300_erp_history.csv ERP 日频序列
  records.jsonl         逐日决策记录（自动生成）
  positions.csv         实际仓位变动（手工维护）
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

## 记录实际仓位

交易后手工编辑 `data/positions.csv`，追加一行：

```csv
date,position,note
2026-11-27,30.0,初始仓位
2026-12-15,45.0,加至目标仓位
```

下次构建时，页面上的「当前仓位」会自动取最后一行的值，
决策记录里的「实际」「偏离」也会同步更新。

## 部署到 GitHub Pages

### 1. 建仓库并推送

```bash
git init
git add .
git commit -m "init: A-share valuation dashboard"
git branch -M main
git remote add origin https://github.com/<你的用户名>/<仓库名>.git
git push -u origin main
```

### 2. 开启 Pages

仓库 → **Settings → Pages** → Source 选 **GitHub Actions**。

### 3. 确认自动任务已启用

仓库 → **Actions** → 找到 "Daily refresh" → 右上角 **Enable workflow**。

之后每个交易日 **18:30（北京时间）** 自动运行，
新数据会提交回仓库，Pages 随即重新部署。

访问地址：`https://<你的用户名>.github.io/<仓库名>/`

### 手动触发一次

Actions 页面 → "Daily refresh" → 右侧 **Run workflow**。

## 已知风险

| 风险 | 说明与应对 |
|---|---|
| **东财接口变动或限流** | 无官方 API 承诺，字段可能变。CI 失败时日志在 artifact 里；页面顶部始终显示「数据至 X 日」，不会假装最新 |
| **GitHub Actions 在海外 IP** | 可能访问不到东财。首次运行请看日志；若持续失败，改用国内轻量云主机跑同一套脚本 |
| **仓库公开 = 数据公开** | 免费 Pages 要求公开仓库。若数据不宜公开，改用 Cloudflare Pages（支持私有仓库）或自建服务器 |
| **定时任务延迟** | 免费额度下 GitHub 的 cron 可能延迟 10~30 分钟，属正常 |

## 成本

- 本地运行：**¥0**
- GitHub Pages：**¥0**（需公开仓库）
- 国内轻量云（备选）：约 ¥5–30/月
