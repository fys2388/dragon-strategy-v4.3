# -*- coding: utf-8 -*-
"""回测引擎（策略有效性验证基础）。

核心能力：
1. 历史数据回测：在过去N天模拟策略运行
2. 绩效指标计算：胜率、平均收益、最大回撤、夏普比率
3. 参数优化：网格搜索找出最优参数区间
4. 策略准入判断：是否满足上线标准

设计原则：
- 轻量级，能在GitHub Actions中快速运行
- 基于真实历史K线数据，不编造
- 输出可解释的回测报告
"""
from __future__ import annotations

import os
import time
from typing import Dict, List, Any, Optional, Callable
from datetime import datetime, timedelta

from . import data_source as ds

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class BacktestEngine:
    """轻量级回测引擎。"""

    # A股交易成本配置
    COMMISSION_RATE = 0.00025    # 佣金万2.5
    COMMISSION_MIN = 5.0         # 最低佣金5元
    STAMP_TAX_RATE = 0.0005      # 印花税万5（卖出，2023-08-28 起减半；原为千1）
    SLIPPAGE_RATE = 0.001        # 滑点0.1%

    # 撮合规则配置（对齐真实可成交性）
    LOT_SIZE = 100               # 买入最小单位：100 股整数倍
    POSITION_PCT = 0.30          # 单只标的仓位
    PREHEAT = 30                 # 预热交易日

    def __init__(self, enable_cost: bool = True):
        self.trades = []
        self.enable_cost = enable_cost
        self.unfilled: List[Dict] = []   # 未成交记录（原因可追溯）

    # ---------------- 撮合判定 ----------------

    @staticmethod
    def _limit_pct(code: str) -> float:
        """涨跌停幅度：创业板/科创板 20%，其余 10%。

        注：ST 股 5%、北交所 30% 未覆盖（数据源无逐日 ST 标记）。
        """
        code = str(code)
        if code.startswith(("688", "689", "300", "301")):
            return 0.20
        return 0.10

    @staticmethod
    def _valid_price(*values) -> bool:
        """价格是否有效（非空、非 NaN、为正）。"""
        for v in values:
            if not isinstance(v, (int, float)) or v != v or v <= 0:
                return False
        return True

    def _bar_tradable(self, code: str, bar: Dict) -> tuple[bool, str]:
        """判断执行日能否成交，返回 (可成交, 原因)。

        覆盖三类现实约束：
        1. 停牌（成交量为 0）
        2. 一字涨停（全天最低价不低于涨停价，买不进）
        3. 一字跌停（全天最高价不高于跌停价，卖不出）
        """
        o, h, l, c, v = bar["open"], bar["high"], bar["low"], bar["close"], bar["volume"]
        if not self._valid_price(o, h, l, c):
            return False, "数据缺失"
        if v is None or float(v) <= 0:
            return False, "停牌"
        prev_close = bar["prev_close"]
        if not self._valid_price(prev_close):
            return True, ""
        limit = self._limit_pct(code)
        ceiling = prev_close * (1 + limit)
        floor = prev_close * (1 - limit)
        if l >= ceiling - 1e-6:
            return False, "一字涨停"
        if h <= floor + 1e-6:
            return False, "一字跌停"
        return True, ""

    def _calc_buy_cost(self, price: float, shares: int) -> Dict:
        """计算买入成本。"""
        if not self.enable_cost:
            return {"actual_price": price, "commission": 0, "total_cost": price * shares}
        actual_price = price * (1 + self.SLIPPAGE_RATE)
        commission = max(actual_price * shares * self.COMMISSION_RATE, self.COMMISSION_MIN)
        total_cost = actual_price * shares + commission
        return {"actual_price": round(actual_price, 3), "commission": round(commission, 2), "total_cost": round(total_cost, 2)}

    def _calc_sell_cost(self, price: float, shares: int) -> Dict:
        """计算卖出成本。"""
        if not self.enable_cost:
            return {"actual_price": price, "commission": 0, "stamp_tax": 0, "total_revenue": price * shares}
        actual_price = price * (1 - self.SLIPPAGE_RATE)
        commission = max(actual_price * shares * self.COMMISSION_RATE, self.COMMISSION_MIN)
        stamp_tax = actual_price * shares * self.STAMP_TAX_RATE
        total_revenue = actual_price * shares - commission - stamp_tax
        return {"actual_price": round(actual_price, 3), "commission": round(commission, 2),
                "stamp_tax": round(stamp_tax, 2), "total_revenue": round(total_revenue, 2)}

    def backtest_strategy(
        self,
        stock_code: str,
        strategy_func: Callable,
        days: int = 60,
        initial_capital: float = 10000.0,
    ) -> Dict[str, Any]:
        """回测单只股票的策略。

        Args:
            stock_code: 股票代码
            strategy_func: 策略函数，输入(history_data, current_index)返回(是否买入, 止损价, 止盈价)
            days: 回测天数
            initial_capital: 初始资金

        Returns:
            回测结果字典
        """
        df = ds.get_kline_daily(stock_code, count=days + 30)  # 多取30天作为预热
        if df.empty or len(df) < days:
            return {"status": "no_data", "code": stock_code, "message": "历史数据不足"}

        self.unfilled = []   # 每次回测重置，避免批量回测时串数据

        opens = df["open"].astype(float).values
        closes = df["close"].astype(float).values
        highs = df["high"].astype(float).values
        lows = df["low"].astype(float).values
        volumes = (df["volume"].astype(float).values if "volume" in df.columns
                   else [1.0] * len(df))
        # 数据源列名是 datetime，兼容旧列名 date
        if "datetime" in df.columns:
            dates = df["datetime"].values
        elif "date" in df.columns:
            dates = df["date"].values
        else:
            dates = list(range(len(df)))

        capital = initial_capital
        position = 0  # 持仓数量
        entry_price = 0.0
        entry_commission = 0.0
        entry_date = None
        entry_index = -1
        entry_stop_pct = 0.95
        entry_target_pct = 1.10
        trades = []
        nav: List[Dict] = []   # 逐日净值曲线（收盘估值）

        # i 为信号日，i+1 为执行日（次日开盘成交）
        for i in range(self.PREHEAT, len(df) - 1):
            history = {
                "closes": closes[: i + 1],
                "highs": highs[: i + 1],
                "lows": lows[: i + 1],
                "volumes": volumes[: i + 1],
                "dates": dates[: i + 1],
            }

            j = i + 1
            bar = {
                "open": opens[j], "high": highs[j], "low": lows[j],
                "close": closes[j], "volume": volumes[j],
                "prev_close": closes[i],   # 信号日收盘 = 执行日前收
            }
            tradable, block_reason = self._bar_tradable(stock_code, bar)

            # 如果持仓中，检查止损止盈（跳空按实际成交价，遵守 T+1）
            if position > 0:
                stop_price = round(entry_price * entry_stop_pct, 3)
                target_price = round(entry_price * entry_target_pct, 3)
                exit_price, exit_reason = None, ""
                if j > entry_index:  # T+1：买入当日不可卖
                    if bar["open"] <= stop_price:        # 跳空低开：按开盘价成交
                        exit_price, exit_reason = bar["open"], "stop_loss"
                    elif bar["low"] <= stop_price:
                        exit_price, exit_reason = stop_price, "stop_loss"
                    elif bar["open"] >= target_price:    # 跳空高开：按开盘价成交
                        exit_price, exit_reason = bar["open"], "take_profit"
                    elif bar["high"] >= target_price:
                        exit_price, exit_reason = target_price, "take_profit"

                if exit_price is not None:
                    if not tradable:
                        # 跌停/停牌当日卖不出，记录原因，信号顺延到下一交易日重试
                        self.unfilled.append(
                            {"date": str(dates[j]), "reason": f"卖出受阻：{block_reason}"})
                    else:
                        sell_info = self._calc_sell_cost(exit_price, position)
                        exit_fill = sell_info["actual_price"]
                        pnl = sell_info["total_revenue"] - entry_price * position - entry_commission
                        capital += sell_info["total_revenue"]
                        trades.append({
                            "entry_date": str(entry_date),
                            "exit_date": str(dates[j]),
                            "entry_price": round(entry_price, 2),
                            "exit_price": round(exit_fill, 2),
                            "return_pct": round(pnl / (entry_price * position) * 100, 2),
                            "pnl": round(pnl, 2),
                            "reason": exit_reason,
                            "buy_commission": entry_commission,
                            "sell_commission": sell_info["commission"],
                            "stamp_tax": sell_info["stamp_tax"],
                        })
                        position = 0
                        nav.append({"date": str(dates[j]), "equity": round(capital, 2)})
                        continue

            # 如果空仓，检查是否买入
            if position == 0:
                try:
                    signal = strategy_func(history, i)
                    if signal and signal.get("buy"):
                        if not tradable:
                            # 涨停/停牌买不进，记录原因后放弃本次信号
                            self.unfilled.append(
                                {"date": str(dates[j]), "reason": f"买入受阻：{block_reason}"})
                            nav.append({"date": str(dates[j]), "equity": round(capital, 2)})
                            continue
                        # 次日开盘价成交；开盘涨停但盘中打开时最多按涨停价成交
                        limit = self._limit_pct(stock_code)
                        signal_price = min(bar["open"], bar["prev_close"] * (1 + limit))
                        shares = (int(capital * self.POSITION_PCT / signal_price / self.LOT_SIZE)
                                  * self.LOT_SIZE)
                        if shares < self.LOT_SIZE:
                            self.unfilled.append(
                                {"date": str(dates[j]), "reason": "买入受阻：资金不足一手"})
                        else:
                            buy_info = self._calc_buy_cost(signal_price, shares)
                            entry_price = buy_info["actual_price"]
                            capital -= buy_info["total_cost"]
                            position = shares
                            entry_date = dates[j]
                            entry_index = j
                            entry_commission = buy_info["commission"]
                            # 止损止盈比例由策略函数给定，缺省 5% / 10%
                            entry_stop_pct = float(signal.get("stop_loss", 0.95))
                            entry_target_pct = float(signal.get("take_profit", 1.10))
                except Exception:
                    continue

            # 当日收盘估值，用于净值曲线与回撤
            nav.append({"date": str(dates[j]),
                        "equity": round(capital + position * closes[j], 2)})

        # 最后平仓（按末日收盘价强制结算，标记 reason=end）
        if position > 0:
            sell_info = self._calc_sell_cost(closes[-1], position)
            exit_price = sell_info["actual_price"]
            pnl = sell_info["total_revenue"] - entry_price * position - entry_commission
            capital += sell_info["total_revenue"]
            trades.append({
                "entry_date": str(entry_date),
                "exit_date": str(dates[-1]),
                "entry_price": round(entry_price, 2),
                "exit_price": round(exit_price, 2),
                "return_pct": round(pnl / (entry_price * position) * 100, 2),
                "pnl": round(pnl, 2),
                "reason": "end",
                "buy_commission": entry_commission,
                "sell_commission": sell_info["commission"],
                "stamp_tax": sell_info["stamp_tax"],
            })

        # 计算绩效指标
        return self._calculate_metrics(trades, initial_capital, capital, stock_code,
                                       nav=nav, unfilled=list(self.unfilled))

    def _calculate_metrics(
        self,
        trades: List[Dict],
        initial_capital: float,
        final_capital: float,
        stock_code: str,
        nav: Optional[List[Dict]] = None,
        unfilled: Optional[List[Dict]] = None,
    ) -> Dict[str, Any]:
        """计算回测绩效指标。

        最大回撤与夏普比率改为基于逐日净值曲线（nav），
        不再用逐笔收益累加近似——原口径在空仓期不反映真实波动。
        """
        nav = nav or []
        unfilled = unfilled or []

        if not trades:
            return {
                "status": "no_trades",
                "code": stock_code,
                "total_trades": 0,
                "unfilled_count": len(unfilled),
                "unfilled": unfilled,
                "nav_curve": nav,
                "message": "回测期内无交易信号",
            }

        returns = [t["return_pct"] for t in trades]
        win_trades = [r for r in returns if r > 0]
        loss_trades = [r for r in returns if r <= 0]

        win_rate = len(win_trades) / len(trades) * 100
        avg_return = sum(returns) / len(returns)
        max_return = max(returns)
        min_return = min(returns)

        # 最大回撤：基于逐日净值曲线
        equities = [initial_capital] + [p["equity"] for p in nav]
        peak = equities[0]
        max_drawdown = 0.0
        for eq in equities:
            peak = max(peak, eq)
            if peak > 0:
                max_drawdown = max(max_drawdown, (peak - eq) / peak * 100)

        # 夏普比率：基于逐日收益，年化 √252
        import statistics
        daily = [cur / prev - 1 for prev, cur in zip(equities, equities[1:]) if prev > 0]
        if len(daily) > 1:
            std = statistics.stdev(daily)
            mean = sum(daily) / len(daily)
            sharpe = (mean / std) * (252 ** 0.5) if std > 0 else 0.0
        else:
            sharpe = 0.0

        total_return = (final_capital - initial_capital) / initial_capital * 100

        return {
            "status": "ok",
            "code": stock_code,
            "total_trades": len(trades),
            "win_trades": len(win_trades),
            "loss_trades": len(loss_trades),
            "win_rate": round(win_rate, 1),
            "avg_return_pct": round(avg_return, 2),
            "max_return_pct": round(max_return, 2),
            "min_return_pct": round(min_return, 2),
            "max_drawdown_pct": round(max_drawdown, 2),
            "sharpe_ratio": round(sharpe, 2),
            "total_return_pct": round(total_return, 2),
            "initial_capital": initial_capital,
            "final_capital": round(final_capital, 2),
            "total_commission": round(sum(t.get("buy_commission", 0) + t.get("sell_commission", 0) for t in trades), 2),
            "total_stamp_tax": round(sum(t.get("stamp_tax", 0) for t in trades), 2),
            "total_trading_cost": round(sum(t.get("buy_commission", 0) + t.get("sell_commission", 0) + t.get("stamp_tax", 0) for t in trades), 2),
            "unfilled_count": len(unfilled),
            "unfilled": unfilled,
            "nav_curve": nav,
            "cost_enabled": self.enable_cost,
            "trades": trades,
        }

    def batch_backtest(
        self,
        stock_codes: List[str],
        strategy_func: Callable,
        days: int = 60,
    ) -> Dict[str, Any]:
        """批量回测多只股票。"""
        results = []
        for code in stock_codes:
            try:
                result = self.backtest_strategy(code, strategy_func, days)
                results.append(result)
                time.sleep(0.1)  # 避免请求过快
            except Exception as e:
                results.append({"status": "error", "code": code, "message": str(e)})

        # 汇总
        valid_results = [r for r in results if r["status"] == "ok"]
        if not valid_results:
            return {"status": "no_valid", "total": len(results), "valid": 0, "results": results}

        avg_win_rate = sum(r["win_rate"] for r in valid_results) / len(valid_results)
        avg_return = sum(r["avg_return_pct"] for r in valid_results) / len(valid_results)
        avg_drawdown = sum(r["max_drawdown_pct"] for r in valid_results) / len(valid_results)
        total_trades = sum(r["total_trades"] for r in valid_results)

        return {
            "status": "ok",
            "total_stocks": len(results),
            "valid_stocks": len(valid_results),
            "total_trades": total_trades,
            "avg_win_rate": round(avg_win_rate, 1),
            "avg_return_pct": round(avg_return, 2),
            "avg_max_drawdown_pct": round(avg_drawdown, 2),
            "results": valid_results,
        }

    def check_admission_criteria(self, backtest_result: Dict) -> Dict[str, Any]:
        """检查策略是否满足准入标准。

        准入标准：
        - 胜率 > 50%
        - 平均收益 > 3%
        - 最大回撤 < 10%
        - 交易次数 > 5（有统计意义）
        """
        if backtest_result.get("status") != "ok":
            return {"passed": False, "reason": "回测失败或无数据", "details": backtest_result}

        checks = {
            "win_rate": {
                "value": backtest_result.get("avg_win_rate", backtest_result.get("win_rate", 0)),
                "threshold": 50,
                "passed": backtest_result.get("avg_win_rate", backtest_result.get("win_rate", 0)) > 50,
            },
            "avg_return": {
                "value": backtest_result.get("avg_return_pct", 0),
                "threshold": 3,
                "passed": backtest_result.get("avg_return_pct", 0) > 3,
            },
            "max_drawdown": {
                "value": backtest_result.get("avg_max_drawdown_pct", backtest_result.get("max_drawdown_pct", 99)),
                "threshold": 10,
                "passed": backtest_result.get("avg_max_drawdown_pct", backtest_result.get("max_drawdown_pct", 99)) < 10,
            },
            "trade_count": {
                "value": backtest_result.get("total_trades", 0),
                "threshold": 5,
                "passed": backtest_result.get("total_trades", 0) > 5,
            },
        }

        all_passed = all(c["passed"] for c in checks.values())
        failed = [k for k, v in checks.items() if not v["passed"]]

        return {
            "passed": all_passed,
            "checks": checks,
            "failed_items": failed,
            "verdict": "通过准入" if all_passed else f"未通过（{', '.join(failed)}）",
        }


# ============================================================
# 预设策略函数（用于回测）
# ============================================================

def macd_resonance_strategy(history: Dict, idx: int) -> Dict:
    """MACD多周期共振策略（简化版，用于回测）。"""
    closes = history["closes"]
    if len(closes) < 26:
        return {"buy": False}

    # 计算MACD（简化版）
    import numpy as np
    close_arr = np.array(closes)
    ema12 = _ema(close_arr, 12)
    ema26 = _ema(close_arr, 26)
    dif = ema12 - ema26
    dea = _ema(dif, 9)
    macd = (dif - dea) * 2

    # 金叉条件：DIF上穿DEA
    if len(dif) >= 2 and dif[-1] > dea[-1] and dif[-2] <= dea[-2]:
        # 均线多头
        ma5 = close_arr[-5:].mean()
        ma10 = close_arr[-10:].mean()
        ma20 = close_arr[-20:].mean()
        if ma5 > ma10 > ma20:
            return {"buy": True, "stop_loss": 0.95, "take_profit": 1.10}

    return {"buy": False}


def oversold_rebound_strategy(history: Dict, idx: int) -> Dict:
    """超跌反弹策略（简化版，用于回测）。"""
    closes = history["closes"]
    volumes = history["volumes"]
    if len(closes) < 25:
        return {"buy": False}

    # 20日跌幅
    drop_20d = (closes[-21] - closes[-1]) / closes[-21] * 100
    if drop_20d < 25:
        return {"buy": False}

    # 当日涨幅
    today_gain = (closes[-1] - closes[-2]) / closes[-2] * 100
    if today_gain < 4:
        return {"buy": False}

    # 放量
    if len(volumes) >= 6:
        avg_vol_5d = sum(volumes[-6:-1]) / 5
        if avg_vol_5d > 0 and volumes[-1] / avg_vol_5d < 1.8:
            return {"buy": False}

    return {"buy": True, "stop_loss": 0.95, "take_profit": 1.10}


def breakout_strategy(history: Dict, idx: int) -> Dict:
    """趋势突破策略（简化版，用于回测）。"""
    closes = history["closes"]
    volumes = history["volumes"]
    if len(closes) < 25:
        return {"buy": False}

    # 突破20日新高
    recent_high = max(closes[-21:-1])  # 前20日最高（不含当日）
    if closes[-1] <= recent_high:
        return {"buy": False}

    # 放量
    if len(volumes) >= 6:
        avg_vol_5d = sum(volumes[-6:-1]) / 5
        if avg_vol_5d > 0 and volumes[-1] / avg_vol_5d < 1.5:
            return {"buy": False}

    # 均线多头
    ma5 = sum(closes[-5:]) / 5
    ma10 = sum(closes[-10:]) / 10
    if ma5 <= ma10:
        return {"buy": False}

    return {"buy": True, "stop_loss": 0.96, "take_profit": 1.08}


def _ema(data, period):
    """计算EMA。"""
    import numpy as np
    alpha = 2 / (period + 1)
    ema = np.zeros_like(data)
    ema[0] = data[0]
    for i in range(1, len(data)):
        ema[i] = alpha * data[i] + (1 - alpha) * ema[i - 1]
    return ema


def build_backtest_report(result: Dict, strategy_name: str) -> str:
    """生成回测报告。"""
    lines = [
        f"📊 策略回测报告：{strategy_name}",
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━",
    ]

    if result.get("status") == "no_trades":
        lines.append("❌ 回测期内无交易信号，策略可能过于严格")
        return "\n".join(lines)

    if result.get("status") == "no_valid":
        lines.append("❌ 无有效回测结果")
        return "\n".join(lines)

    lines.append(f"📈 回测股票数：{result.get('valid_stocks', result.get('code', 'N/A'))}")
    lines.append(f"🔄 总交易次数：{result.get('total_trades', 0)}")
    lines.append("")
    lines.append("【绩效指标】")
    lines.append(f"  胜率：{result.get('avg_win_rate', result.get('win_rate', 0))}%")
    lines.append(f"  平均收益：{result.get('avg_return_pct', result.get('avg_return_pct', 0))}%")
    lines.append(f"  最大回撤：{result.get('avg_max_drawdown_pct', result.get('max_drawdown_pct', 0))}%")
    lines.append(f"  最佳单笔：{result.get('max_return_pct', 0)}%")
    lines.append(f"  最差单笔：{result.get('min_return_pct', 0)}%")
    if result.get("cost_enabled"):
        lines.append(f"  总交易成本：佣金{result.get('total_commission', 0)}元 + 印花税{result.get('total_stamp_tax', 0)}元 = {result.get('total_trading_cost', 0)}元")
    lines.append("")

    # 准入检查
    engine = BacktestEngine()
    admission = engine.check_admission_criteria(result)
    lines.append("【准入检查】")
    for key, check in admission.get("checks", {}).items():
        status = "✅" if check["passed"] else "❌"
        lines.append(f"  {status} {key}: {check['value']} (阈值{check['threshold']})")
    lines.append("")
    lines.append(f"🎯 结论：{admission.get('verdict', '未知')}")

    return "\n".join(lines)
