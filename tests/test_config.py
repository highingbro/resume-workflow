from workflow import config


def test_model_is_read_from_env_file_because_config_loads_before_dotenv(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("LLM_MODEL=from-file\nLLM_BASE_URL=\n", encoding="utf-8")
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    assert config._read_setting("LLM_MODEL", "default") == "from-file"
    assert config._read_setting("LLM_BASE_URL", "default") == "default"      # 留空等于没填


def test_environment_wins_and_empty_variable_falls_back(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    monkeypatch.setenv("LLM_MODEL", "from-env")
    assert config._read_setting("LLM_MODEL", "default") == "from-env"
    monkeypatch.setenv("LLM_MODEL", "")                 # Actions 上没设 Variable 时传进来的是空串
    assert config._read_setting("LLM_MODEL", "default") == "default"
