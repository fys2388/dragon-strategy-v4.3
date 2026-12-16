# AGENTS.md — dragon-strategy-v4.3 协作手册

> 本文件是 Codex / 其它编码智能体的项目手册。**动手前先读完整份**。
> 一次性交接背景（并行代理痕迹、未决事项、凭据地图）见 `docs/HANDOFF.md`。

## 1. 项目是什么

A 股 **MACD 多周期共振**短线选股系统（日线 + 60min + 30min + 15min 四周期共振），
云端运行、结果推送飞书。**不做本地部署、不做本地定时任务。**

| 项 | 值 |
|---|---|
| 本地路径 | `E:\AI\策略\dragon-strategy-v4.3` |
| GitHub | `fys2388/dragon-strategy-v4.3`（public，直接推 `main`） |
| Python | 3.12.2 本地 / 3.11 GitHub Actions |
| 依赖 | requests, pandas, numpy, akshare（`requirements.txt`） |
| 测试 | **282 passed / 0 failed**，约 43s，**全程 0 次真实网络请求** |

## 2. 铁律（违反会导致推送中断或撞车）

1. **部署只在云端**：所有推送由 GitHub Actions 执行、经飞书 webhook 送达。
2. **交易时段工作流里不要再开 `schedule:`**。GitHub Actions 的 cron 延迟严重且稳定：
   本仓库实测 `daily_position_monitor.yml`（定 06:00 UTC）连续两日在 **10:23 / 10:32 UTC** 才执行，
   即延迟 **4h23m / 4h32m**；历史文档还记录过 5–12h（曾把 9:15 盘前拖到 10:31、盘中拖到半夜）。
   定时由外部调度器 `cloudflare-worker/worker.js`（Cloudflare Cron 每 15 分钟，UTC）
   调用 `workflow_dispatch` 完成 —— 实测调度到运行延迟约 **15 秒**（Worker 远快于 GitHub cron）。
3. **只留 `workflow_dispatch` 的 4 个交易时段工作流**：`strategy_cloud_deploy.yml`、
   `morning_noon_push.yml`、`strategy-push.yml`、`evening_review.yml`。
   `weekly_*`、`scheduler_health_check.yml` 保留了 `schedule`，
   属有意为之（它们不发交易推送，延迟几小时可接受），不要动。
   `daily_position_monitor.yml` 的定时已于 **2026-09-29 按用户要求停用**（仅留 `workflow_dispatch`），
   不要擅自加回 `schedule`。
   特别注意：`scheduler_health_check.yml` 的 schedule 是**监控系统本身**（见坑 12），删掉就等于取消监控。
4. **报告类型由 `REPORT_MODE` 决定，不要改回硬编码**：
   `premarket`=盘前报告（只发大盘概况+昨日回顾+持仓提醒，**不扫描**）；`scan`=盘中扫描。
5. **飞书 webhook 只允许存在于两处**：GitHub Secrets `FEISHU_WEBHOOK_URL`、`config/feishu_config.json`。
   不要打印、不要新增副本、不要写进日志。

## 3. 架构速查

```
strategies/macd_resonance/   40 个模块，主链路：
  scanner.py                ① 扫描入口（标的池→初筛→硬过滤→共振信号→去重冷却）
  market_gate.py            大盘门控（7 分制：≥3 分可开仓=宽松档，≥4 分=标准档严格信号）
  signal_engine.py          多周期共振信号（多/空/离场）
  filters.py                硬过滤（一票否决）
  data_source.py            多数据源（东财/新浪/腾讯/AkShare + Cloudflare 代理）
  data_validator.py         数据源降级链 + 飞书告警
  portfolio_manager.py      持仓与离场信号
  config.py                 参数集中配置（1 万本金风控）
  oversold_rebound.py       ② 超跌反弹（第二策略，由 v43_push.py 串行调用）
  breakout.py               ③ 趋势突破（第三策略，由 v43_push.py 串行调用）
  fundamental_filter.py / huangyang_scorer.py   基本面打分
  tracking.py / weekly_optimizer.py / evolution_engine.py   Agent 学习闭环

scripts/
  v43_push.py               ★ 推送入口（云端唯一入口，REPORT_MODE 分派）
  morning_noon_push.py      盘前/午间报告生成（被 v43_push 复用）
  scheduler_health_check.py 调度器健康检查（数 workflow_dispatch 次数，异常才推飞书）

.github/workflows/           12 个工作流
  strategy_cloud_deploy.yml ★ 盘中/盘前/尾盘推送（仅 workflow_dispatch）
  morning_noon_push.yml         已停定时，手动兜底
  strategy-push.yml           旧工作流，已停定时
  evening_review.yml        收盘复盘（已停定时，Worker 15:30 触发）
  daily_position_monitor.yml    持仓监控（定时已停用，仅 workflow_dispatch）
  scheduler_health_check.yml    15:00 调度器健康检查（保留 schedule，监控 Worker/GITHUB_TOKEN 停摆）
  weekly_{performance,optimization,training,evolution}.yml  周日任务（保留 schedule）
  weekly_replay_validation.yml  周日 23:00 历史回放验证（保留 schedule，周报类；手动档默认不推飞书）
  user_feedback.yml         用户反馈录入（仅 workflow_dispatch，Agent 学习闭环的输入端）

cloudflare-worker/          外部调度器 + 东财 API 代理
  worker.js                 调度表（北京时间）→ workflow_dispatch；/proxy/* 东财代理
  api-proxy.js              代理实现
  wrangler.toml             ⚠️ 未入库（含 account_id，已 gitignore）；模板见 wrangler.toml.example

config/feishu_config.json   本地飞书配置（含 webhook_url）
data/                       运行产物与 Agent 学习数据
logs/                       运行日志（scanner_YYYYMMDD.log 等）
archive/                    V4.3 旧策略归档 + 一次性补丁脚本(patch_scripts/) + 已废弃文档
                            （含 README_LOCAL_RUN_DEPRECATED.md，勿按其中的本机定时推送执行）
knowledge/                  知识库文档
```

## 4. 环境变量与凭据

| 变量 | 值 / 来源 | 作用 |
|---|---|---|
| `FEISHU_WEBHOOK_URL` | GitHub Secrets；本地兜底 `config/feishu_config.json` | 飞书推送 |
| `IS_CLOUD` | `true`（仅 Actions 设置） | 云端跳过东财直连新浪/腾讯，绕过海外 IP 限流 |
| `TEST_MODE` | `true` | 跳过交易时段检查（手动验证用） |
| `REPORT_MODE` | `premarket` / `scan` / 空(自动) | 报告类型分派（见铁律 4） |
| `TRIGGER` | `schedule` / `workflow_dispatch` | 仅记录用，**守卫已不再依赖它**（见坑 8） |
| `PUSH_FEISHU` / `PUSH_ALL_POSITIONS` | 脚本内读取 | 推送开关 |
| Worker secret `GITHUB_TOKEN` | Cloudflare Worker Secrets，需 `repo` 权限 | 调度器触发 workflow_dispatch |
| Actions `GITHUB_TOKEN` | 工作流内置（`scheduler_health_check.yml` 用，`permissions: actions: read`） | 统计 workflow 运行次数 |

本地 `gh` 已认证（`gh auth token` 可用）；**匿名 API 会限流，一律用 gh**。

## 5. 开发循环（本机必知）

```bash
# 1. 改完先编译 + 跑全量单测
python -m py_compile scripts/v43_push.py strategies/macd_resonance/scanner.py
python -m pytest tests -q            # 当前基线 282 passed / 0 failed，约 43s
#    出现任何 failed = 回归；耗时明显变长 = 有单测在打真实行情接口（见坑 11）

# 2. 提交（中文提交信息，与现有历史一致）
git add <files> && git commit -m "feat: xxx"

# 3. 推送 —— ★ 本机直连 GitHub 会超时，必须走代理
git -c http.proxy=http://127.0.0.1:7897 push origin main

# 4. 手动触发云端验证（report_mode 可选 premarket / scan）
gh workflow run "V1.0 MACD多周期共振策略云推送" --repo fys2388/dragon-strategy-v4.3 -f report_mode=premarket
gh workflow run "V1.0 MACD多周期共振策略云推送" --repo fys2388/dragon-strategy-v4.3 -f test_mode=true

# 5. 查运行状态
gh api "repos/fys2388/dragon-strategy-v4.3/actions/runs?per_page=20" \
  --jq '.workflow_runs[] | [.id, .status, .conclusion] | @tsv'

# 6. 拉运行日志（gh api 不支持 --output，必须用 Invoke-WebRequest）
$token = gh auth token
Invoke-WebRequest -Uri "https://api.github.com/repos/fys2388/dragon-strategy-v4.3/actions/runs/<RUN_ID>/logs" \
  -Headers @{Authorization="Bearer $token"; "User-Agent"="dsh"; Accept="application/vnd.github+json"} \
  -OutFile "$env:TEMP\run.zip"
Expand-Archive "$env:TEMP\run.zip" "$env:TEMP\runlogs" -Force

# 7. 看远端文件内容（raw 模式；注意加 --jq 会报 invalid character '#'，raw 不是 JSON）
gh api "repos/fys2388/dragon-strategy-v4.3/contents/scripts/v43_push.py" -H "Accept: application/vnd.github.raw"
```

**本地扫描不要用来测性能**：本机有代理问题，AkShare 会 `ProxyError`，完整扫描可能跑 6 分钟以上；
真实性能以云端运行为准（见 §6）。

## 6. 性能基线（改扫描前先对照）

| 项 | 值 | 位置 |
|---|---|---|
| 标的池规模 | 1200 只（按成交额降序） | `v43_push.py SCAN_MAX_STOCKS` |
| 并发 | 12 worker（硬过滤 / 信号分析各 1 个池） | `scanner.py` |
| 扫描硬超时 | 480s（超时告警 + 中断） | `v43_push.py SCAN_TIMEOUT_S` |
| 成交额预过滤 | 金额 > 0 且 < 0.5 直接剔除 | `scanner.py _quick_filter` |
| 云端实测耗时 | 335s ~ 444s | Actions 运行日志 |
| 推送节奏 | 盘中每 30 分钟（10:00/10:30/11:00/11:30、13:00/13:30/14:00/14:30、14:45 尾盘） | `cloudflare-worker/worker.js SCHEDULE` |

节奏从每 10 分钟降到每 30 分钟是为省 GitHub Actions 免费配额（提交 `63df125`）。
**不要把扫描变重到逼近 480s**，否则看门狗会告警并中断。

## 7. 数据源

降级链：**东财 → 新浪 → AkShare**。
- `IS_CLOUD=true` 时跳过东财，直连新浪/腾讯（海外 IP 东财常挂死）。
- GitHub Actions 出网 IP 对东财有限流 → 走 `cloudflare-worker` 的 `/proxy/{sector,moneyflow,fundamental,news}`。
- Yahoo Finance 实测 404 不可用，不要再尝试。
- 连通性验证以 `data_validator.py` 的三源降级 + 飞书告警为准。

## 8. 已知坑（踩过，别重复）

1. **GitHub Actions cron 延迟 4h23m 起步（实测）** → 交易时段一律走外部调度器（见铁律 2）。
2. **AkShare 的 `_em` 底层仍走东财**，不能当独立备用源。
3. **腾讯 K 线第 7 字段可能是 dict/list**，解析前要判类型。
4. **本机 git push 必须带代理**（`-c http.proxy=http://127.0.0.1:7897`），否则 21 秒超时。
5. **`gh api` 匿名请求会 403 限流**；`gh api` 不支持 `--output`，下载用 `Invoke-WebRequest`。
6. **YAML 加 `-H "Accept: application/vnd.github.raw"` 后再用 `--jq` 会报错**（raw 不是 JSON）。
7. **PowerShell 里嵌套双引号正则易解析失败**，复杂表达式改用 Python 或简单 Select-String。
8. **盘前守卫只认时间，窗口外补发要走另一个工作流**：守卫条件是
   `mode == "premarket" and hm >= 945 → skip`，**不看触发来源**
   （早期版本要求 `TRIGGER == "schedule"`，但 schedule 已禁用、Worker 走 workflow_dispatch，
   条件永不成立 = 空转，已修）。
   所以 9:45 之后手动触发 `strategy_cloud_deploy.yml -f report_mode=premarket` 会被跳过；
   **窗口外补发盘前报告**请用 `morning_noon_push.yml`（`workflow_dispatch`，不经守卫）。
9. **调度器是单点，但已有监控（✅ 2026-09-17）**：Cloudflare Worker + 其 `GITHUB_TOKEN` 仍是单点，
   Worker 挂掉或 token 过期 = 静默停推。监控方案是 `scheduler_health_check.yml`
   （`scripts/scheduler_health_check.py`）：用 GitHub `schedule` 每天 15:00 BJT 触发
   （实测约 19:30 才执行，故意晚于当日最后档位 15:30，避免把「还没到点」误判成停推），
   统计最近 3 个完整交易日的 `workflow_dispatch` 运行次数，异常才推飞书，正常时静默。
   为什么必须挂在 `schedule` 上：其它推送工作流本身也是 Worker 触发的，
   用它们监控 Worker 等于用停摆的系统监控停摆的系统。
    改 `worker.js` 的节奏时**同步改** `scheduler_health_check.py` 的
    `EXPECTED_PUSH_PER_DAY` / `EXPECTED_REVIEW_PER_DAY`，否则会出现「实际正常但天天告警」。

    ✅ 已封堵的盲区（2026-09-17）：`v43_push.py` 原先推送失败被吞（只判 `requests.post`
    是否抛异常、且 `main()` 从不读返回值），webhook 失效时 workflow 仍绿、健康检查仍报正常。
    现在校验飞书正文 `StatusCode/code`，推送未被接受即 `sys.exit(1)` 让 workflow 变红 →
    被健康检查的 `failed_run` 抓到。另有可选 KV 心跳比对，可区分 Worker 停摆 / GitHub 未接单 /
    dispatch 401（见 `docs/HANDOFF.md` §6.2.1 / §6.2.2）。
10. **`.workbuddy/` 是另一个代理留下的状态目录**（memory/automations），与本项目代码无关，别提交。
11. **单测 mock 必须打到真正的请求入口**：有两处会绕过 `_request_get`——
    `data_source._get_em_limit_pool_count()` 直接 `requests.get`；
    `signal_engine.check_long_entry(mode="auto")` 实时调 `get_market_score()`（→ 东财行情）。
    只 mock `_request_get` 会让单测发起真实 HTTP（实测 72 次/轮）。
    当前全量基线约 43s（282 项）；改单测后若耗时明显超出这个量级，就是漏了 mock（见 `docs/HANDOFF.md` §6.0）。
12. **写监控/告警时「查不到」≠「没发生」**：`scheduler_health_check.py` 踩过这个坑 ——
    GitHub API 调用失败（401/限流）时若仍把计数当 0，会半夜误报「Worker 停摆」，
    让人去 Cloudflare 控制台白查一轮。正确做法：API 失败时该条不参与判定（表里显示 ❓），
    并单独出一档「⚠️ 本次未能完整判定」，与真正的 🚨 停推分开。
    另外：**workflow 结论 success 不等于飞书真的收到**（推送失败可能被脚本吞掉），
    现有监控只能保证「调度发生了」，不能保证「消息送达」。
13. **`git add` 只要有一个 pathspec 不存在就整批失败（exit 128），连已存在的文件也不会被 stage**。
    `strategy_cloud_deploy.yml` 的回传步骤曾把 7 个路径写在一行、再用 `2>/dev/null || true`
    吞掉错误 → 干净 checkout 里不存在的文件让整个 `git add` 直接失败 → `git diff --cached --quiet`
    返回 0（报无变化）→ 每次都打印「无学习数据变化，跳过提交」。
    **后果**：`data/tracking.jsonl` 每次运行都被写完又清掉，永远进不了仓库 →
    Agent 周度优化累计样本恒为 0（每周只推「继续收集数据」）、`health_monitor` 与 `breakout`
    的饥饿度机制因读不到 tracking 数据永远停在 Level 0、永远不会自动放宽。
    **修复（2026-09-18）**：改成逐文件 `if [ -f "$f" ]; then git add "$f"; fi` 循环，
    并把 `data/system_health.json` 补进列表。**写 Actions 里的 git 步骤时不要用
    `|| true` / `2>/dev/null` 掩盖错误**——那等于把唯一的失败信号也删掉了。
    验证方法：跑完看日志里有没有 `已暂存学习数据: <file>` 和 `学习数据已回传仓库`。
    完整诊断 + 「为什么长期无推荐」的遗留分析见 `docs/HANDOFF.md` §6.4 / §6.4.1。
14. **回测引擎的成交假设已对齐真实可成交性（2026-12-14）**。旧版有三个会系统性夸大收益的假设：
    ① 用**次日收盘价**买入（`closes[i+1]`，注释却写"次日开盘价"）；
    ② 止损止盈一律按**理论价**成交（`entry_price*0.95`），跳空低开时仍按 9.51 卖出，凭空抹掉缺口；
    ③ 完全没有涨跌停 / 停牌 / T+1 / 100 股整手约束，1 万本金能"买 1 股"茅台。
    现已改为：次日**开盘价**成交；一字涨停不买、一字跌停不卖、停牌跳过，并写入 `unfilled` 原因；
    跳空低开按开盘价止损；T+1；买入按 100 股取整（不足一手记 `资金不足一手`）；
    印花税千1 → **万5**（2023-08-28 起）；最大回撤与夏普改用**逐日净值曲线**（旧版用逐笔收益累加，
    空仓期不反映真实波动）。
    **实测影响**（30 只大盘股 / 250 交易日 / 单只 10 万本金）：趋势突破策略平均收益
    −0.64% → **−1.53%**，平均胜率 35.4% → **25.6%**；MACD 共振 −1.03% → −0.24%（差异较小）。
    ⚠️ 单只 1 万本金下 14/30 只标的**买不起一手**（茅台一手 15.25 万），旧版却显示"可买 1 股"——
    任何在小本金账户上跑的回测结论都要先看 `unfilled` 里有多少"资金不足一手"。
    回归测试见 `tests/test_backtest_execution.py`（8 项，全离线）。
15. **回测引擎内置的三个策略函数 ≠ 线上策略**。`backtest_engine.py` 底部的
    `macd_resonance_strategy` / `oversold_rebound_strategy` / `breakout_strategy` 是
    **为回测单独写的简化版**，不是 `scanner.py` / `oversold_rebound.py` / `breakout.py` 的同一套逻辑。
    实测 `oversold_rebound_strategy`（要求 20 日跌幅≥25% + 当日涨≥4% + 放量≥1.8 倍）
    在 250 日窗口内**从未触发过任何一笔**（8 只标的三条件同时满足次数均为 0）；
    而线上 `oversold_rebound.py` 另有一套"牛市趋势回调"口径（20 日高点回落），回测版完全没有。
    **结论：目前回测结果不能用来判断线上策略好坏**，只能验证回测引擎自身。
    要让回测有意义，必须先让回测复用线上策略函数，或至少对齐参数与口径。
16. **超跌反弹「长期 0 推荐」的三个真 bug（2026-12-16 修复）**。此前一直以为是「参数太严」，
    实测线上 run 49737687914（2026-12-16 震荡市）：**全市场 1200 只扫描 → 初筛 290 只 →
    超跌条件 0 只**。同一天 MACD 共振推 3 只、趋势突破推 2 只，只有超跌反弹全灭。
    逐层拆解出三个叠加 bug：
    - **① `_calc_pullback_vol_ratio` 切片恒空**：`volumes.iloc[max(-1, ref_end-20):ref_end]`
      下界写成 `-1`，而 `ref_end = -1-pullback_days` 恒小于 -1 → start > stop → 切片恒空
      → **只要 `pullback_days>=1` 就返回 0.0**。后果：配置 `volume_shrink_min>0` 的环境
      （牛市/震荡市 = 0.6）「回调期量比≥0.6」这一关**永远过不去**。下界应为 `-len(volumes)`。
      修复后同一批样本该关从「全拒」变成 17 只全过。
    - **② `drop_20d_min=0` 语义与注释相反**：原写法 `if drop < cfg["drop_20d_min"]`，
      而 `drop<0` 表示**上涨**，所以「0 = 不做跌幅下限过滤」实际变成「只接受下跌股」，
      把所有上涨标的也拒了。已改为 `if drop_floor > 0 and drop < drop_floor`。
    - **③ 震荡市/强反弹违反「两口径二选一」**：`run()` 里跌幅下限与高点回调区间是 AND 关系，
      `sideways` 原配置 `drop_20d_min=18` + `high=[8,20]` 同时设，
      等于要求「20日跌≥18% 且 高点回调∈[8,20]%」，数学上几乎互斥。
      `strong_rebound` 同样（15 + [6,18]）。已按设计约定改成二选一
      （震荡市走回调口径 `drop_20d_min=0`，强反弹走真超跌 `high=[0,100]`）。
    **修复后状态**：不再是「永久死」，但当天（2026-12-16）仍 0 通过——
    卡在最后两关（`今日涨≥3.5%` 只剩 2 只、`量比≥1.8` 剩 0 只），属当日市场确实无信号。
    ⚠️ 遗留观察（**未改，需人工决策**）：`pullback_days_max=8` 与 `high=[8,20]%` 不匹配——
    实测高点回调落在 [8,20]% 的 79 只标的，回调天数中位数 **20 天**，≤8 天的只有 6 只；
    放宽到 15 天可多放 14 只过第 2 关。是否放宽属策略保守性选择，需回测证据支撑，
    不要为了让策略「出信号」而随意放宽。
    回归测试见 `tests/test_oversold_regime_params.py`（22 项，全离线，锁定口径约定与量比计算）。

## 9. 常见任务

- **改盘中节奏** → 改 `cloudflare-worker/worker.js` 的 `SCHEDULE` 数组（北京时间），然后重部署 Worker（需要 `wrangler.toml`，见 `docs/HANDOFF.md`）。工作流端不用改。
- **改盘前报告内容** → `scripts/morning_noon_push.py` 的 `build_premarket_report()`。
- **窗口外手动补发盘前报告** → `gh workflow run "Morning & Noon Report Push" --repo fys2388/dragon-strategy-v4.3`
  （走 `morning_noon_push.yml`，不经盘前守卫；`strategy_cloud_deploy.yml` 在 9:45 后会跳过 premarket）。
- **改盘中报告格式** → `scripts/v43_push.py` 的 `build_message()`（实际在 `scanner.py`）。
- **改选股逻辑** → `strategies/macd_resonance/{scanner,filters,signal_engine,market_gate}.py`。
- **加数据源** → `data_source.py` + `data_validator.py` 降级链。
- **回测** → `python -m strategies.macd_resonance.backtest --codes 600519,000001 --days 365`。

## 10. 当前状态（截至本文件写入）

- 远端 `main` 已同步本地。**测试基线 282 passed / 0 failed**（全离线、0 次真实网络请求，约 43s）；
  原 11 项失败的根因与修复逐项记录在 `docs/HANDOFF.md` §6.0；
  2026-09-21 新增 26 项 Agent 学习闭环单测（`tests/test_agent_loop.py`）；2026-09-22 新增 5 项共振闸门单测（`tests/test_signal_engine.py` `TestLongEntryStateBased`）；
  2026-12-14 新增 8 项回测撮合单测（`tests/test_backtest_execution.py`，见坑 14）；
  2026-12-16 新增 22 项超跌反弹参数口径单测（`tests/test_oversold_regime_params.py`，见坑 16）。
- **超跌反弹「长期 0 推荐」已定位并修复三个 bug（2026-12-16，见坑 16）**：
  量比切片恒空、`drop_20d_min=0` 语义相反、震荡市/强反弹双口径 AND 叠加。
  修复后策略不再恒死，但**仍需观察后续运行**是否恢复出信号
  （2026-12-16 当日最后两关 `今日涨≥3.5%`/`量比≥1.8` 仍 0，属市场无信号）。
  ⚠️ 遗留：`pullback_days_max=8` 与 `high=[8,20]%` 不匹配，未改，需回测证据后再决策。
- **Agent 能力提分改造已落地（2026-09-21，详见 `docs/HANDOFF.md` §9）**：
  - P0 阻断级：完成窗口 20 交易日 → **第 3 个交易日**、样本门槛 5/10 → **3**（`loop_config.py` 唯一事实源）；
    `min_score` 量纲 40–80 → **1.0–4.0**（原量纲错位会让 MACD 共振恒 0 推荐）；
    健康度降级覆盖重写成 `macd/oversold/breakout/general` 四组并由三个扫描器真正应用；
    回传清单补齐 `data/optimized_params.json` 等 6 个文件。
  - P1：AI 打分诚实化（`rule_score` + `score_basis`，无模型不写 `ai_probability`）；
    训练模型改为提交进仓库 + 推送环境补装 `lightgbm`；15min 共振条件改状态型；
    `evolution_engine.get_evolution_report()` 去掉落盘副作用；策略权重纳入 breakout。
  - P2：新增 `scripts/submit_feedback.py` + `user_feedback.yml`、`weekly_replay_validation.yml`。
  ⚠️ 仍未决（需人工决策，本轮未动）：market_cluster vs market_regime 口径冲突；
  样本攒够后把冷启动门槛回调到 5；A/B 测试框架仍是死代码。见 `docs/HANDOFF.md` §9.5。
- 盘前报告已并入 `strategy_cloud_deploy.yml` 的 `premarket` 档，`morning_noon_push.yml` 定时已停用。
- 云端双分支已验证：`premarket` 与 `scan` 均推送成功（HTTP 200）。
- 盘前守卫已改为纯时间判断（9:45 后跳过），不再依赖 `TRIGGER`。
- **Agent 学习链死结已修（2026-09-18，见坑 13）**：`strategy_cloud_deploy.yml` 的回传步骤
  原先用 `git add 多路径 2>/dev/null || true`，因 `git add` 一个路径不存在就整批失败，
  `data/tracking.jsonl` 永远进不了仓库 → 累计样本恒为 0、健康度/饥饿度机制永久失效。
  已改为逐文件存在性判断，并补入 `data/system_health.json`。
  **下一次运行后请确认**：日志出现 `已暂存学习数据: data/tracking.jsonl` 且仓库里真的多出一个
  提交（`gh api .../actions/commits` 或 `git log -- data/tracking.jsonl`）。
  ⚠️ 修好之后才真正开始积累样本，短期（1-2 周）周度优化仍会因样本不足而不做参数调整。
- 调度器单点监控已上线（`scheduler_health_check.yml` + `scripts/scheduler_health_check.py`）：
  每天 15:00 BJT 检查最近 3 个完整交易日的 `workflow_dispatch` 次数，异常才推飞书。
  实测 Worker 当前健康（09-14~09-16 各 10+/1 次，调度延迟约 15s）。
  改 `worker.js` 的 `SCHEDULE` 时须同步改脚本里的 `EXPECTED_PUSH_PER_DAY` / `EXPECTED_REVIEW_PER_DAY`。
- 未决事项与未跟踪文件清单 → `docs/HANDOFF.md`。
