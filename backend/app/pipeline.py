"""
Pipeline Orchestrator: Chains all 6 stages of the Self-Driving Portfolio Agentic Architecture.
Supports dynamic macro scenarios, strategic FX hedge ratio propagation, covariance heatmap data,
peer-review revisions, multi-ensemble comparison, and Meta-Agent calibration logs.
"""

from datetime import datetime
from typing import Dict, Any, Optional
import numpy as np
from app.config import IPSConfig, DEFAULT_IPS, get_asset_classes
from app.agents.macro_agent import MacroAgent
from app.agents.asset_class_agent import AssetClassManager
from app.agents.covariance_agent import CovarianceAgent
from app.agents.pc_agents import PortfolioConstructionEngine
from app.agents.cro_agent import CROAgent
from app.agents.review_voting_agent import StrategyReviewEngine
from app.agents.cio_agent import CIOAgent
from app.data_loader import get_market_dataset


class SelfDrivingPortfolioPipeline:
    def __init__(self, ips: Optional[IPSConfig] = None):
        self.ips = ips or DEFAULT_IPS
        self.mode = self.ips.mode
        self.asset_classes = get_asset_classes(self.mode)
        self.macro_agent = MacroAgent()
        self.ac_manager = AssetClassManager(
            risk_free_rate=0.032 if self.mode == "nps" else 0.037,
            fx_hedge_pct=self.ips.fx_hedge_ratio,
            mode=self.mode,
        )
        self.cov_agent = CovarianceAgent()

    def run(self, custom_macro: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        # Step 1: Macro Agent (US FRED + NPS 한국 거시지표)
        macro_result = self.macro_agent.run(custom_macro, mode=self.mode)
        macro_regime = macro_result["regime"]

        # 동적 환헤지 스왑비용 (CIP: 미국 기준금리 - 한국 기준금리 + 25bps 베이시스, 기본 ~110bps)
        if self.ips.fx_cost_mode == "dynamic_cip" and self.mode == "nps":
            us_fed = float(macro_result.get("fred_indicators", {}).get("fed_funds", {}).get("value", 3.88))
            kr_bok = float(macro_result.get("kr_indicators", {}).get("BOK_RATE", {}).get("value", 2.75))
            fx_cost_bps = round(max(25.0, (us_fed - kr_bok) * 100.0 + 25.0), 1)
        else:
            fx_cost_bps = 40.0
        self.ac_manager.fx_cost_bps = fx_cost_bps

        # Step 2: Asset Class Agents & CMA Judge (시나리오 + 한국 거시 + 환헤지 비용 연동)
        cma_results = self.ac_manager.generate_all_cmas(macro_result, asset_classes=self.asset_classes)

        valid_ids = {a["id"] for a in self.asset_classes}
        asset_ids = [aid for aid in self.ips.universe_ids if aid in valid_ids]
        if not asset_ids:
            asset_ids = [a["id"] for a in self.asset_classes]
        expected_returns = np.array([cma_results[aid]["expected_return"] for aid in asset_ids])

        # Step 3: Covariance Agent (실데이터 표본 공분산 + 전략적 환헤지 + 동적 CIP 비용 + Ledoit-Wolf 수축)
        cov_result = self.cov_agent.estimate(
            asset_ids,
            macro_result,
            mode=self.mode,
            fx_hedge_pct=self.ips.fx_hedge_ratio,
            fx_cost_bps=fx_cost_bps,
        )
        cov_matrix = cov_result["covariance_matrix"]

        # Step 4: Portfolio Construction (PC) Agents (NPS 8 Core / Paper 21 Full)
        pc_engine = PortfolioConstructionEngine(
            asset_ids, expected_returns, cov_matrix, cma_results=cma_results, mode=self.mode
        )
        pc_methods = pc_engine.execute_all_pc_agents(
            min_vol=self.ips.volatility_min / 100.0,
            max_vol=self.ips.volatility_max / 100.0,
        )

        # Step 5: CRO Agent Risk Audit & Multi-Agent Strategy Review (계열 다양성 + Revision 전/후)
        cro_agent = CROAgent(self.ips, asset_ids, expected_returns, cov_matrix)
        cro_reports = cro_agent.audit_all_candidates(pc_methods)

        review_engine = StrategyReviewEngine(macro_regime)
        review_result = review_engine.run_review_and_voting(cro_reports, pc_methods=pc_methods, cro_agent=cro_agent)

        # Step 6: CIO Agent Ensemble Combination (4대 앙상블 비교) + 이행 포트폴리오 + 리스크 체계 비교
        eligible = [k for k, rep in cro_reports.items() if rep["is_compliant"]]
        cio_agent = CIOAgent(self.ips, asset_ids, expected_returns, cov_matrix)
        method_weights = cio_agent.calculate_ensemble_weights(pc_methods, cro_reports, eligible)
        ensemble_comparison = cio_agent.compare_ensemble_methods(pc_methods, cro_reports, review_result, eligible)
        portfolio_result = cio_agent.synthesize_portfolio(pc_methods, method_weights)
        transition_plan = cio_agent.build_transition_portfolio(
            portfolio_result["weights"],
            max_annual_shift_pct=self.ips.max_annual_shift_pct,
            alt_max_annual_shift_pct=self.ips.alt_max_annual_shift_pct,
        )
        stress_test_vs_cvar = cio_agent.run_historical_stress_tests(
            portfolio_result["weights"],
            portfolio_result["cvar_95_signed_pct"],
        )

        # 리스크 관리 방안 비교: 변동성·MDD 기준(vol_band) vs 국민연금 지침 제6조의2 95% CVaR 기준(nps_cvar)
        risk_framework_comparison = []
        for r_key, r_label, r_desc in [
            ("vol_band", "변동성·MDD 기준 (기존)", f"변동성 [{self.ips.volatility_min:g}~{self.ips.volatility_max:g}%] & MDD ≥ {self.ips.max_drawdown_limit:g}%"),
            ("nps_cvar", "국민연금 제6조의2 CVaR 기준", f"95% CVaR ≥ {self.ips.cvar_95_limit:g}% (꼬리위험 직접 통제)"),
        ]:
            ips_alt = self.ips.copy(update={"risk_regime": r_key})
            cro_alt = CROAgent(ips_alt, asset_ids, expected_returns, cov_matrix)
            reps_alt = cro_alt.audit_all_candidates(pc_methods)
            elig_alt = [k for k, rp in reps_alt.items() if rp["is_compliant"]]
            mw_alt = cio_agent.calculate_ensemble_weights(pc_methods, reps_alt, elig_alt)
            port_alt = cio_agent.synthesize_portfolio(pc_methods, mw_alt)
            risk_framework_comparison.append({
                "regime": r_key,
                "label": r_label,
                "rule": r_desc,
                "is_active": self.ips.risk_regime == r_key,
                "eligible_count": len(elig_alt),
                "candidate_count": len(reps_alt),
                "expected_return_pct": port_alt["expected_return_pct"],
                "volatility_pct": port_alt["volatility_pct"],
                "sharpe_ratio": port_alt["sharpe_ratio"],
                "tracking_error_pct": port_alt["tracking_error_pct"],
                "cvar_95_signed_pct": port_alt["cvar_95_signed_pct"],
                "equity_pct": port_alt["category_exposures"]["equity"],
            })

        final_vec = np.array([portfolio_result["weights"][aid] for aid in asset_ids])
        final_check = cro_agent.evaluate_portfolio("final", "최종 SAA", "최종안", final_vec)
        governance = self._governance(cro_reports, eligible, final_check)
        board_memo = cio_agent.generate_board_memo(
            portfolio_result,
            macro_result,
            review_result,
            method_weights,
            governance,
            ensemble_comparison=ensemble_comparison,
        )

        # Meta-Agent 사후 보정 로그 (과거 실현 연평균 수익률 vs 현재 CMA 기대수익률 편차)
        hist_data = get_market_dataset(asset_ids, mode=self.mode, fx_hedge_pct=self.ips.fx_hedge_ratio, fx_cost_bps=fx_cost_bps)
        calibration_log = []
        for i, aid in enumerate(asset_ids):
            realized_pct = round(float(hist_data["mean_returns"][i]) * 100, 2)
            cma_pct = cma_results[aid]["expected_return_pct"]
            gap = round(cma_pct - realized_pct, 2)
            calibration_log.append({
                "asset_id": aid,
                "ticker": cma_results[aid]["ticker"],
                "name": cma_results[aid]["asset_name"],
                "category": cma_results[aid]["category"],
                "realized_13y_pct": realized_pct,
                "cma_forecast_pct": cma_pct,
                "calibration_gap_pct": gap,
                "note": "밸류에이션 평균회귀 하향 보정" if gap < -1.5 else ("저평가/고금리 상향 보정" if gap > 1.5 else "역사적 실현치와 정합"),
            })
        calibration_log.sort(key=lambda x: abs(x["calibration_gap_pct"]), reverse=True)

        return {
            "mode": self.mode,
            "ips": self.ips.dict(),
            "macro_step": macro_result,
            "cma_step": {
                "cmas": cma_results,
                "asset_count": len(cma_results),
            },
            "covariance_step": {
                "shrinkage_intensity": cov_result["shrinkage_intensity"],
                "regime_stress_factor": cov_result["regime_stress_factor"],
                "fx_hedge_pct": cov_result["fx_hedge_pct"],
                "cond_number_raw": cov_result["cond_number_raw"],
                "cond_number_shrunk": cov_result["cond_number_shrunk"],
                "avg_corr_raw": cov_result["avg_corr_raw"],
                "avg_corr_shrunk": cov_result["avg_corr_shrunk"],
                "asset_labels": cov_result["asset_labels"],
                "raw_corr_list": cov_result["raw_corr_list"],
                "shrunk_corr_list": cov_result["shrunk_corr_list"],
                "narrative": cov_result["narrative"],
            },
            "pc_step": {
                "methods_count": len(pc_methods),
                "methods_summary": [
                    {"key": k, "name": v["name"], "category": v["category"]}
                    for k, v in pc_methods.items()
                ],
                "black_litterman_assumptions": pc_engine.bl_assumptions,
            },
            "cro_reports": cro_reports,
            "review_step": review_result,
            "ensemble_step": {
                "method_weights": method_weights,
                "ensemble_comparison": ensemble_comparison,
                "final_portfolio": portfolio_result,
                "transition_plan": transition_plan,
                "risk_framework_comparison": risk_framework_comparison,
                "stress_test_vs_cvar": stress_test_vs_cvar,
                "fx_cost_bps": fx_cost_bps,
            },
            "meta_calibration": calibration_log[:8],
            "governance": governance,
            "board_memo": board_memo,
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M KST"),
        }

    @staticmethod
    def _governance(cro_reports: Dict[str, Any], eligible: list, final_check: Dict[str, Any]) -> Dict[str, Any]:
        """IPS 적격 심사 결과와 최종안 재검사를 묶어 승인/위원회 개입 상태를 정한다."""
        n, total = len(eligible), len(cro_reports)
        approved = n > 0 and final_check["is_compliant"]
        if approved:
            message = f"IPS 적격 후보 {n}/{total}개만 결합했으며, 최종안도 IPS 한도를 충족합니다."
        elif n == 0:
            message = (
                f"IPS를 충족하는 후보가 {total}개 중 하나도 없어 권고안을 만들지 않았습니다. "
                "위원회 개입이 필요합니다. 화면의 배분은 전체 후보를 결합한 참고용이며 IPS를 충족하지 않습니다."
            )
        else:
            message = (
                f"적격 후보 {n}개를 결합했지만 최종안이 IPS를 위반합니다 "
                f"({'; '.join(final_check['violations'])}). 위원회 개입이 필요합니다."
            )
        return {
            "status": "approved" if approved else "escalated",
            "message": message,
            "eligible_count": n,
            "candidate_count": total,
            "eligible": [cro_reports[k]["name"] for k in eligible],
            "excluded": [
                {"key": k, "name": rep["name"], "violations": rep["violations"]}
                for k, rep in cro_reports.items()
                if not rep["is_compliant"]
            ],
            "final_check": {
                "is_compliant": final_check["is_compliant"],
                "violations": final_check["violations"],
            },
        }
