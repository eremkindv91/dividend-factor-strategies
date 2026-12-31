"""Recompute the DELI cash bridge from reviewed, consolidated IFRS inputs."""
import functools
import hashlib
import math
import json
from pathlib import Path

INPUT = Path(__file__).resolve().parents[1] / "data/mapping/deli_cashflow.json"


def _fcfe_value(scenario):
    """Discount fully financed cash flows to equity, in million RUB."""
    flows = scenario["fcfe_mln"]
    shares = scenario["shares_mln"]
    rate, growth = scenario["cost_of_equity"], scenario["terminal_growth"]
    if (len(flows) < 3 or not all(math.isfinite(x) for x in [*flows, shares, rate, growth])
            or flows[-1] <= 0 or shares <= 0 or not 0 <= growth < rate < 1
            or scenario.get("cashflow_basis") != "after_leases_interest_and_net_borrowing"
            or not scenario.get("rationale") or not scenario.get("sources")
            or not all(url.startswith("https://") for url in scenario["sources"])):
        raise ValueError("Неполный проверенный сценарий FCFE")

    def fair(re, g):
        if not 0 <= g < re < 1:
            return None
        terminal = flows[-1] * (1 + g) / (re - g)
        value = sum(cf / (1 + re)**n for n, cf in enumerate(flows, 1))
        return round((value + terminal / (1 + re)**len(flows)) / shares, 2)

    rates = [rate - .02, rate, rate + .02]
    growths = [growth - .005, growth, growth + .005]
    estimate = fair(rate, growth)
    if estimate <= 0:
        raise ValueError("Отрицательная стоимость капитала в сценарии FCFE")
    return estimate, {"rates": rates, "growths": growths,
                      "values": [[fair(r, g) for g in growths] for r in rates]}


@functools.lru_cache(maxsize=1)
def _review(snapshot: bytes):
    facts = json.loads(snapshot)
    flows = facts["cash_flow"]
    annual, current, prior = (flows[k] for k in ("annual", "current_ytd", "prior_ytd"))
    ttm = {key: annual[key] + current[key] - prior[key] for key in annual}

    def cash_fcf(flow):
        return flow["cfo"] - flow["ppe_cash"] - flow["intangibles_cash"]

    fcf = cash_fcf(ttm)
    before_wc = fcf - ttm["working_capital"]
    service = ttm["interest_paid"] + ttm["lease_principal_paid"]
    result = {
        "method": "Проверка",
        "vclass": "MATURE",
        "fair_price": None,
        "alert": "Оценка ненадёжна",
        "note": (f"МСФО до {facts['period_end']}: TTM CFO − денежный CAPEX {fcf / 1000:.2f} млрд ₽, "
                 f"после процентов и погашения аренды {(fcf - service) / 1000:.2f} млрд ₽. "
                 + facts["missing_for_valuation"]),
        "assumptions": {
            "period_end": facts["period_end"],
            "published_at": facts["published_at"],
            "currency": facts["currency"],
            "unit": facts["unit"],
            "input_sha256": hashlib.sha256(snapshot).hexdigest(),
            "ytd_cfo_less_cash_capex": cash_fcf(current),
            "ttm_cfo_less_cash_capex": fcf,
            "ttm_cash_fcf_before_working_capital": before_wc,
            "ttm_cash_after_interest_and_lease_principal": fcf - service,
            "ttm_cash_after_interest_and_lease_before_working_capital": before_wc - service,
            "net_debt_including_leases": facts["borrowings"] + facts["lease_and_sale_leaseback"] - facts["cash"],
            "source": facts["interim_source"],
            "annual_source": facts["annual_source"],
        },
        "sensitivity": None,
    }
    scenario = facts.get("reviewed_fcfe")
    if scenario and scenario.get("period_end") == facts["period_end"]:
        try:
            fair, grid = _fcfe_value(scenario)
        except (ValueError, KeyError, TypeError, OverflowError):
            return result
        result.update(method="DCF (FCFE)", fair_price=fair, alert="", note=scenario["rationale"],
                      sensitivity={
                          "row_label": "Cost of equity", "col_label": "Terminal growth",
                          "rows": grid["rates"], "cols": grid["growths"],
                          "values": grid["values"],
                      })
        result["assumptions"]["cost_of_equity"] = scenario["cost_of_equity"]
        result["assumptions"]["terminal_growth"] = scenario["terminal_growth"]
        result["assumptions"]["scenario_sources"] = scenario["sources"]
    return result



def deli_valuation():
    try:
        return _review(INPUT.read_bytes())
    except (OSError, ValueError, KeyError, TypeError):
        return {
            "method": "Проверка", "vclass": "MATURE", "fair_price": None,
            "alert": "Оценка ненадёжна", "assumptions": {}, "sensitivity": None,
            "note": "Сопоставимые проверенные входы для оценки DELI недоступны.",
        }


if __name__ == "__main__":
    print(json.dumps(deli_valuation(), ensure_ascii=False, indent=2))
