import pytest
from pydantic import ValidationError

from gateway.config import load_config
from gateway.cost import compute_cost_usd


def test_cost_uses_config_prices(cfg):
    # 1M input + 1M output tokens on the frontier tier == its two prices summed
    c = compute_cost_usd(cfg.tiers["frontier"], 1_000_000, 1_000_000)
    assert c == pytest.approx(cfg.tiers["frontier"].price_in_per_mtok + cfg.tiers["frontier"].price_out_per_mtok)


def test_example_config_refuses_to_load_with_placeholder_prices():
    with pytest.raises(ValidationError, match="placeholder"):
        load_config("config/gateway.example.yaml")


def test_cached_tokens_billed_at_cached_price_or_full_price_if_unset():
    from gateway.config import TierConfig

    t = TierConfig(provider="mock", model="m", price_in_per_mtok=1.0, price_out_per_mtok=0,
                   price_in_cached_per_mtok=0.1)
    assert compute_cost_usd(t, 1_000_000, 0, cached_input_tokens=500_000) == pytest.approx(0.5 + 0.05)
    t2 = TierConfig(provider="mock", model="m", price_in_per_mtok=1.0, price_out_per_mtok=0)
    assert compute_cost_usd(t2, 1_000_000, 0, cached_input_tokens=500_000) == pytest.approx(1.0)


def test_placeholder_cached_price_refuses_to_load():
    from gateway.config import TierConfig

    with pytest.raises(ValidationError, match="placeholder"):
        TierConfig(provider="mock", model="m", price_in_per_mtok=1, price_out_per_mtok=1, price_in_cached_per_mtok=-1)
