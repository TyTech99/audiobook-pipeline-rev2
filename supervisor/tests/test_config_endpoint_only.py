"""Supervisor LLM config stays YAML-first with env fallback; empty model is valid."""

import yaml

from supervisor.config import load_settings


def _write_config(tmp_path, model_value):
    path = tmp_path / "supervisor.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "node": {"id": "node-1"},
                "coordinator": {"url": "http://coordinator:8000/api/v1"},
                "queues": ["convert"],
                "llm": {"base_url": "http://llm:8080/v1", "model": model_value},
            }
        )
    )
    return path


def test_empty_yaml_model_is_valid_without_env(tmp_path, monkeypatch):
    monkeypatch.delenv("LLM_MODEL", raising=False)
    settings = load_settings(_write_config(tmp_path, ""))
    assert settings.llm_model == ""
    assert settings.llm_base_url == "http://llm:8080/v1"


def test_env_fills_blank_yaml_model(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "env-model")
    assert load_settings(_write_config(tmp_path, "")).llm_model == "env-model"


def test_yaml_model_still_wins_over_env(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "env-model")
    assert load_settings(_write_config(tmp_path, "yaml-model")).llm_model == "yaml-model"
