# -*- coding: utf-8 -*-
"""超跌反弹参数口径约定单测（全离线）。

锁定 2026-12-16 修复的两个 bug：
1. 两口径必须二选一，不能同时设 drop_20d_min>0 和 drop_from_20d_high_min>0
   （run() 里是 AND 关系，同时设会让通过率≈0）
2. drop_20d_min <= 0 表示「不启用跌幅下限」，不能拒掉上涨标的
"""
import pytest

from strategies.macd_resonance.adaptive_config import OVERSOLD_PARAMS, get_oversold_params
from strategies.macd_resonance.config import OVERSOLD_REBOUND


class TestOversoldRegimeExclusivity:
    """各市场环境的超跌参数必须遵守「二选一」约定。"""

    @pytest.mark.parametrize("regime", list(OVERSOLD_PARAMS.keys()))
    def test_not_both_filters_enabled(self, regime):
        """不能同时启用跌幅下限和高点回调区间。"""
        p = OVERSOLD_PARAMS[regime]
        drop_min = float(p.get("drop_20d_min", 0) or 0)
        high_min = float(p.get("drop_from_20d_high_min", 0) or 0)
        assert not (drop_min > 0 and high_min > 0), (
            f"{regime} 同时设了 drop_20d_min={drop_min} 和 "
            f"drop_from_20d_high_min={high_min}；run() 里两条件是 AND，"
            f"叠加后通过率≈0。必须二选一。"
        )

    @pytest.mark.parametrize("regime", list(OVERSOLD_PARAMS.keys()))
    def test_at_least_one_filter_enabled(self, regime):
        """至少要启用一个口径，否则等于不过滤。"""
        p = OVERSOLD_PARAMS[regime]
        drop_min = float(p.get("drop_20d_min", 0) or 0)
        high_min = float(p.get("drop_from_20d_high_min", 0) or 0)
        assert drop_min > 0 or high_min > 0, (
            f"{regime} 两个口径都没启用，等于不做超跌筛选"
        )

    def test_sideways_uses_pullback_filter(self):
        """震荡市走高点回调口径（指数横盘，个股无深度超跌）。"""
        p = get_oversold_params("sideways")
        assert float(p["drop_20d_min"]) == 0.0
        assert float(p["drop_from_20d_high_min"]) == 8.0
        assert float(p["drop_from_20d_high_max"]) == 20.0

    def test_bear_uses_true_oversold(self):
        """熊市走真超跌口径，不设高点回调区间。"""
        p = get_oversold_params("bear_market")
        assert float(p["drop_20d_min"]) == 25.0
        assert float(p["drop_from_20d_high_min"]) == 0.0
        assert float(p["drop_from_20d_high_max"]) == 100.0

    def test_bull_uses_pullback_filter(self):
        """牛市走趋势回调口径。"""
        p = get_oversold_params("bull_market")
        assert float(p["drop_20d_min"]) == 0.0
        assert float(p["drop_from_20d_high_min"]) == 8.0

    def test_strong_rebound_uses_true_oversold(self):
        """强反弹走真超跌口径。"""
        p = get_oversold_params("strong_rebound")
        assert float(p["drop_20d_min"]) == 15.0
        assert float(p["drop_from_20d_high_min"]) == 0.0


class TestDropFloorSemantics:
    """drop_20d_min <= 0 必须表示「不启用跌幅下限」。"""

    @staticmethod
    def _judge_drop(drop_pct, drop_floor):
        """复刻 run() 第 4 步的跌幅判定（修复后的写法）。"""
        return not (drop_floor > 0 and drop_pct < drop_floor)

    def test_zero_floor_accepts_rising_stock(self):
        """drop_20d_min=0 时，上涨的股票（drop 为负）不应被跌幅条件拒掉。

        这是原 bug：`if drop < cfg["drop_20d_min"]` 在 0 时会拒掉 -0.7%。
        """
        assert self._judge_drop(-0.7, 0.0) is True
        assert self._judge_drop(-10.5, 0.0) is True
        assert self._judge_drop(5.0, 0.0) is True

    def test_positive_floor_still_filters(self):
        """drop_20d_min>0 时正常过滤。"""
        assert self._judge_drop(-0.7, 25.0) is False
        assert self._judge_drop(10.0, 25.0) is False
        assert self._judge_drop(30.0, 25.0) is True


class TestPullbackVolRatio:
    """_calc_pullback_vol_ratio 的切片 bug（2026-12-16 修复）。

    原写法 `volumes.iloc[max(-1, ref_end-20):ref_end]` 中下界写成 -1，
    而 ref_end = -1-pullback_days 恒 < -1，导致 start > stop → 切片恒空
    → 只要 pullback_days>=1 就返回 0.0，缩量确认这一关永远过不去。
    """

    @staticmethod
    def _vols():
        import pandas as pd
        # 前 10 天放量 1000，后 20 天缩量 500
        return pd.Series([1000.0] * 10 + [500.0] * 20)

    def test_returns_positive_for_all_pullback_days(self):
        """pullback_days 在有效范围内时必须返回正数（不能恒为 0）。"""
        from strategies.macd_resonance.oversold_rebound import OversoldReboundScanner
        vols = self._vols()
        for pb in (1, 2, 3, 5, 8, 10, 15, 18, 20):
            v = OversoldReboundScanner._calc_pullback_vol_ratio(vols, pb)
            assert v > 0, f"pullback_days={pb} 返回 {v}，切片 bug 复发"

    def test_shrinking_volume_below_one(self):
        """回调期缩量时，量比应 < 1。"""
        from strategies.macd_resonance.oversold_rebound import OversoldReboundScanner
        vols = self._vols()
        v = OversoldReboundScanner._calc_pullback_vol_ratio(vols, 3)
        assert 0 < v < 1, f"缩量场景量比应为 (0,1)，实际 {v}"

    def test_expanding_volume_above_one(self):
        """回调期放量时，量比应 > 1。"""
        import pandas as pd
        from strategies.macd_resonance.oversold_rebound import OversoldReboundScanner
        vols = pd.Series([500.0] * 10 + [1000.0] * 20)
        v = OversoldReboundScanner._calc_pullback_vol_ratio(vols, 3)
        assert v > 1, f"放量场景量比应 >1，实际 {v}"

    def test_zero_and_negative_pullback_days(self):
        """pullback_days<=0 表示无回调，返回 0.0。"""
        from strategies.macd_resonance.oversold_rebound import OversoldReboundScanner
        vols = self._vols()
        assert OversoldReboundScanner._calc_pullback_vol_ratio(vols, 0) == 0.0
        assert OversoldReboundScanner._calc_pullback_vol_ratio(vols, -1) == 0.0

    def test_insufficient_data(self):
        """数据不足 6 根时返回 0.0。"""
        import pandas as pd
        from strategies.macd_resonance.oversold_rebound import OversoldReboundScanner
        vols = pd.Series([100.0] * 5)
        assert OversoldReboundScanner._calc_pullback_vol_ratio(vols, 2) == 0.0


class TestDefaultConfigConsistency:
    """默认 OVERSOLD_REBOUND 也应遵守二选一约定。"""

    def test_default_not_both_filters(self):
        drop_min = float(OVERSOLD_REBOUND.get("drop_20d_min", 0) or 0)
        high_min = float(OVERSOLD_REBOUND.get("drop_from_20d_high_min", 0) or 0)
        assert not (drop_min > 0 and high_min > 0), (
            f"OVERSOLD_REBOUND 同时设了两个口径：drop_20d_min={drop_min}, "
            f"drop_from_20d_high_min={high_min}"
        )
