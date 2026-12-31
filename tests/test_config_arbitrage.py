from manabot.config import load_config


def test_arbitrage_demand_defaults(tmp_path, monkeypatch):
    monkeypatch.setenv("MANAPOOL_EMAIL", "x@example.com")
    monkeypatch.setenv("MANAPOOL_TOKEN", "t")
    cfg = load_config(tmp_path / "missing.yaml")
    assert cfg.arbitrage_max_edhrec_rank == 2000
    assert cfg.arbitrage_min_printing_sales == 3
    assert cfg.arbitrage_max_spike_pct == 50.0


def test_arbitrage_demand_yaml_and_env(tmp_path, monkeypatch):
    monkeypatch.setenv("MANAPOOL_EMAIL", "x@example.com")
    monkeypatch.setenv("MANAPOOL_TOKEN", "t")
    monkeypatch.setenv("ARBITRAGE_MAX_DROP_PCT", "30")
    path = tmp_path / "config.yaml"
    path.write_text("arbitrage:\n  max_edhrec_rank: 1000\n  min_printing_sales: 0\n", encoding="utf-8")
    cfg = load_config(path)
    assert cfg.arbitrage_max_edhrec_rank == 1000
    assert cfg.arbitrage_min_printing_sales == 0
    assert cfg.arbitrage_max_drop_pct == 30.0


def test_optimizer_arb_margin_default_yaml_env(tmp_path, monkeypatch):
    monkeypatch.setenv("MANAPOOL_EMAIL", "x@example.com")
    monkeypatch.setenv("MANAPOOL_TOKEN", "t")
    assert load_config(tmp_path / "missing.yaml").optimizer_arb_margin_pct == 10.0
    path = tmp_path / "config.yaml"
    path.write_text("optimizer:\n  arb_margin_pct: 25\n", encoding="utf-8")
    assert load_config(path).optimizer_arb_margin_pct == 25.0
    monkeypatch.setenv("OPTIMIZER_ARB_MARGIN_PCT", "30")
    assert load_config(path).optimizer_arb_margin_pct == 30.0
