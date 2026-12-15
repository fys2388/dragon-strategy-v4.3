# -*- coding: utf-8 -*-
"""回测撮合规则单测（全离线，0 次真实网络请求）。

覆盖 2026-12 对齐真实可成交性的改造：
- 一字涨停买不进、停牌跳过
- 买入按次日开盘价成交 + 100 股取整
- 跳空低开止损按开盘价成交（不再按理论止损价成交）
- T+1 约束
- 最大回撤 / 夏普改为逐日净值口径
"""
import pandas as pd
import pytest

from strategies.macd_resonance import backtest_engine as be


def _make_rows(prices, opens=None):
    """按收盘价序列构造 K 线行，open 缺省等于 close。"""
    rows = []
    for i, c in enumerate(prices):
        o = opens[i] if opens else c
        rows.append({
            "datetime": f"2026-{(i // 28) + 1:02d}-{(i % 28) + 1:02d}",
            "open": o,
            "high": max(o, c),
            "low": min(o, c),
            "close": c,
            "volume": 100000.0,
        })
    return rows


def _df(rows):
    return pd.DataFrame(rows, columns=["datetime", "open", "high", "low", "close", "volume"])


def _buy_at(idx, stop=0.95, target=1.10):
    """只在指定信号日返回买入信号的策略函数。"""
    def _f(history, i):
        if i == idx:
            return {"buy": True, "stop_loss": stop, "take_profit": target}
        return {"buy": False}
    return _f


@pytest.fixture
def install_kline(monkeypatch):
    def _install(rows):
        monkeypatch.setattr(be.ds, "get_kline_daily", lambda *a, **k: _df(rows))
    return _install


def _run(initial_capital=10000.0, days=60, code="600000"):
    return be.BacktestEngine().backtest_strategy(
        code, _buy_at(30), days=days, initial_capital=initial_capital)


def test_stamp_tax_rate_is_halved():
    """2023-08-28 起卖出印花税降至万5。"""
    assert be.BacktestEngine.STAMP_TAX_RATE == pytest.approx(0.0005)


def test_limit_up_blocks_buy(install_kline):
    """执行日一字涨停（最低价 = 涨停价）应买不进，并记录未成交原因。"""
    rows = _make_rows([10.0] * 80)
    rows[31].update({"open": 11.0, "high": 11.0, "low": 11.0, "close": 11.0})
    install_kline(rows)

    r = _run()

    assert r["status"] == "no_trades"
    assert any("一字涨停" in u["reason"] for u in r["unfilled"])


def test_suspension_blocks_buy(install_kline):
    """执行日成交量为 0（停牌）应买不进。"""
    rows = _make_rows([10.0] * 80)
    rows[31]["volume"] = 0.0
    install_kline(rows)

    r = _run()

    assert r["status"] == "no_trades"
    assert any("停牌" in u["reason"] for u in r["unfilled"])


def test_buy_at_next_open_with_lot_rounding(install_kline):
    """买入按次日开盘价成交，且股数为 100 的整数倍。"""
    rows = _make_rows([10.0] * 80)
    rows[31]["open"] = 10.0
    install_kline(rows)

    r = _run(initial_capital=10000.0)

    assert r["status"] == "ok"
    trade = r["trades"][0]
    # 10.0 × (1 + 0.1% 滑点) = 10.01
    assert trade["entry_price"] == pytest.approx(10.01, abs=0.01)
    # 300 股 = 10000 × 30% ÷ 10.0，向下取整到 100 股；手续费按最低 5 元计
    # 买入成本 3003 + 5，卖出回款 2990.50，净亏约 17.5 元
    assert trade["pnl"] == pytest.approx(-17.50, abs=0.5)
    assert trade["reason"] == "end"   # 未触发止损止盈，末日强制结算


def test_gap_down_stop_uses_open_price(install_kline):
    """跳空低开跌破止损价时，按开盘价成交而非理论止损价。

    用创业板代码（涨跌幅 20%）才能构造出 -20% 的真实跳空缺口。
    """
    rows = _make_rows([10.0] * 80)
    # 执行日 j=32：开盘跳空到 8.0（跌停价），远低于止损价 9.51，但盘中打开
    rows[32].update({"open": 8.0, "high": 8.2, "low": 7.5, "close": 8.0})
    install_kline(rows)

    r = _run(initial_capital=10000.0, code="300001")

    stop_trades = [t for t in r["trades"] if t["reason"] == "stop_loss"]
    assert len(stop_trades) == 1
    # 8.0 × (1 - 0.1% 滑点) = 7.992
    assert stop_trades[0]["exit_price"] == pytest.approx(7.99, abs=0.02)
    assert stop_trades[0]["return_pct"] < -18   # 跳空缺口计入亏损


def test_t_plus_one_no_same_day_sell(install_kline):
    """买入当日（执行日）即便盘中跌破止损也不得卖出，只能次日卖。"""
    rows = _make_rows([10.0] * 80)
    rows[31].update({"open": 10.0, "high": 10.1, "low": 8.0, "close": 9.0})  # 买入当日大跌
    rows[32].update({"open": 9.0, "high": 9.2, "low": 8.8, "close": 9.0})     # 次日续跌
    install_kline(rows)

    r = _run(initial_capital=10000.0)

    trade = r["trades"][0]
    assert trade["entry_date"] == rows[31]["datetime"]
    assert trade["reason"] == "stop_loss"
    # 卖出日必须晚于买入日（T+1）
    assert trade["exit_date"] == rows[32]["datetime"]


def test_metrics_use_daily_nav_curve(install_kline):
    """最大回撤与夏普基于逐日净值，且净值曲线长度与回测天数一致。"""
    rows = _make_rows([10.0] * 80)
    install_kline(rows)

    r = _run(initial_capital=10000.0, days=60)

    assert r["status"] == "ok"
    assert len(r["nav_curve"]) == len(rows) - 1 - be.BacktestEngine.PREHEAT
    assert r["max_drawdown_pct"] >= 0
    assert isinstance(r["sharpe_ratio"], float)


def test_batch_backtest_does_not_leak_unfilled(install_kline):
    """批量回测时未成交记录不应在标的之间串数据。"""
    rows = _make_rows([10.0] * 80)
    rows[31].update({"open": 11.0, "high": 11.0, "low": 11.0, "close": 11.0})
    install_kline(rows)

    engine = be.BacktestEngine()
    first = engine.backtest_strategy("600000", _buy_at(30), days=60)
    second = engine.backtest_strategy("600001", _buy_at(30), days=60)

    assert len(first["unfilled"]) == len(second["unfilled"]) == 1
