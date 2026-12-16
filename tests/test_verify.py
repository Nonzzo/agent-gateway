import os

from gateway.verify import load_env_file, main


def test_verify_passes_on_mock_config(capsys):
    assert main(["--config", "config/gateway.mock.yaml"]) == 0
    out = capsys.readouterr().out
    assert "[small] PASS" in out and "[frontier] PASS" in out


def test_env_file_overrides_shell_but_never_with_blank(tmp_path, monkeypatch):
    monkeypatch.setenv("AAA_KEY", "from-shell")
    monkeypatch.setenv("BBB_KEY", "keep-me")
    f = tmp_path / ".env"
    f.write_text("# comment\nAAA_KEY='from-file'\nBBB_KEY=\n")
    load_env_file(str(f))
    assert os.environ["AAA_KEY"] == "from-file" and os.environ["BBB_KEY"] == "keep-me"


def test_serve_entrypoint_env_file_beats_blank_shell_key(tmp_path, monkeypatch):
    import importlib
    import sys

    config = tmp_path / "gateway.yaml"
    tier = "{provider: anthropic, model: m, api_key_env: CCC_KEY, price_in_per_mtok: 1, price_out_per_mtok: 1}"
    config.write_text(f"tiers:\n  small: {tier}\n  frontier: {tier}\n")
    env = tmp_path / ".env"
    env.write_text("CCC_KEY=from-file\n")
    monkeypatch.setenv("CCC_KEY", "")  # exported but blank: used to crash `make serve`
    monkeypatch.setenv("GW_CONFIG", str(config))
    monkeypatch.setenv("GW_ENV_FILE", str(env))
    monkeypatch.delitem(sys.modules, "gateway.main", raising=False)
    assert importlib.import_module("gateway.main").app.title == "agent-gateway"
    sys.modules.pop("gateway.main")
