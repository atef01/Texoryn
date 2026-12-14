"""CLI initialization workflow tests."""

import io
import os
import sys
from pathlib import Path

import pytest

from app.__main__ import main
from app.core.config import get_settings, load_settings
from app.core.config_file import read_configuration


def _clear_texoryn_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.casefold().startswith("texoryn_"):
            monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def isolate_cli_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_texoryn_environment(monkeypatch)
    get_settings.cache_clear()


def test_non_interactive_init_writes_loadable_secret_free_defaults(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TEXORYN_LLM_API_KEY", "never-write-this")

    main(["init", "--non-interactive"])

    output = capsys.readouterr().out
    config_path = tmp_path / "texoryn.yaml"
    config = read_configuration(config_path)
    settings = load_settings(config_path)

    assert config is not None
    assert config.version == 2
    assert config.database.provider == "sqlite"
    assert config.parser.provider == "rust"
    assert config.llm.provider is None
    assert config.semantic.enabled is False
    assert settings.environment == "development"
    assert settings.database_path == Path.home() / ".local/share/texoryn/texoryn.sqlite3"
    assert "never-write-this" not in config_path.read_text(encoding="utf-8")
    assert "never-write-this" not in output
    assert str(config_path) in output
    assert config_path.stat().st_mode & 0o777 == 0o600


def test_non_interactive_init_supports_openai_without_writing_a_secret(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)

    main(["init", "--non-interactive", "--llm-provider", "openai"])

    config = read_configuration(tmp_path / "texoryn.yaml")
    settings = load_settings(tmp_path / "texoryn.yaml")
    assert config is not None
    assert config.llm.provider == "openai"
    assert settings.llm_provider == "openai"
    assert settings.llm_api_key is None


def test_non_interactive_init_can_enable_default_semantic_search(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)

    main(["init", "--non-interactive", "--semantic-search"])

    config = read_configuration(tmp_path / "texoryn.yaml")
    settings = load_settings(tmp_path / "texoryn.yaml")
    assert config is not None
    assert config.version == 2
    assert config.semantic.enabled is True
    assert settings.embedding_model == "BAAI/bge-m3"
    assert settings.embedding_dimension == 1024
    assert settings.vector_store_provider == "qdrant"


def test_non_interactive_init_requires_openai_embedding_model_and_dimension(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)

    with pytest.raises(SystemExit, match="2"):
        main(
            [
                "init",
                "--non-interactive",
                "--semantic-search",
                "--embedding-provider",
                "openai",
            ]
        )

    assert not (tmp_path / "texoryn.yaml").exists()
    assert "explicit embedding model" in capsys.readouterr().err


def test_interactive_init_prompts_and_accepts_defaults(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)

    class InteractiveStdin(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(sys, "stdin", InteractiveStdin(""))
    answers = iter(("", "", "", "openai", "", "", ""))
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))

    main(["init"])

    config = read_configuration(tmp_path / "texoryn.yaml")
    assert config is not None
    assert config.app.environment == "development"
    assert config.llm.provider == "openai"
    assert config.parser.executable is None
    assert config.parser.pdfium_dir is None


def test_non_interactive_init_supports_validated_postgresql(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)

    main(["init", "--non-interactive", "--database-provider", "postgresql"])

    config_path = tmp_path / "texoryn.yaml"
    config = read_configuration(config_path)
    assert config is not None
    assert config.database.provider == "postgresql"
    assert config.search.provider == "postgresql_fts"
    assert "TEXORYN_DATABASE_URL" in capsys.readouterr().out
    assert "placeholder" not in config_path.read_text(encoding="utf-8")


def test_interactive_invalid_choice_is_reported_without_creating_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)

    class InteractiveStdin(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(sys, "stdin", InteractiveStdin(""))
    answers = iter(("unsupported",))
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))

    with pytest.raises(SystemExit, match="2"):
        main(["init"])

    assert "choose one of" in capsys.readouterr().err
    assert not (tmp_path / "texoryn.yaml").exists()


def test_interactive_mode_does_not_wait_without_a_terminal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))

    with pytest.raises(SystemExit, match="2"):
        main(["init"])

    assert not (tmp_path / "texoryn.yaml").exists()


def test_init_refuses_to_overwrite_existing_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    existing = tmp_path / "texoryn.yaml"
    existing.write_text("existing configuration\n", encoding="utf-8")

    with pytest.raises(SystemExit, match="2"):
        main(["init", "--non-interactive"])

    assert existing.read_text(encoding="utf-8") == "existing configuration\n"
    assert "already exists" in capsys.readouterr().err


def test_non_interactive_production_init_fails_without_parser_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)

    with pytest.raises(SystemExit, match="2"):
        main(["init", "--non-interactive", "--environment", "production"])

    assert not (tmp_path / "texoryn.yaml").exists()


def test_non_interactive_init_rejects_invalid_overrides_without_writing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)

    with pytest.raises(SystemExit, match="2"):
        main(["init", "--non-interactive", "--port", "0"])

    assert "port" in capsys.readouterr().err
    assert not (tmp_path / "texoryn.yaml").exists()


def test_api_cli_flags_override_environment_and_yaml(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path = tmp_path / "texoryn.yaml"
    config_path.write_text(
        "version: 1\napp:\n  environment: test\n  host: 127.0.0.1\n  port: 8000\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("TEXORYN_HOST", "0.0.0.0")
    monkeypatch.setenv("TEXORYN_PORT", "8100")
    calls: list[dict[str, object]] = []

    def fake_uvicorn(*_args: object, **kwargs: object) -> None:
        calls.append(kwargs)
        settings = get_settings()
        assert settings.host == "localhost"
        assert settings.port == 8200

    monkeypatch.setattr("app.__main__.uvicorn.run", fake_uvicorn)

    main(["api", "--config", str(config_path), "--host", "localhost", "--port", "8200"])

    assert calls == [{"host": "localhost", "port": 8200, "reload": False}]
    assert load_settings(config_path).host == "0.0.0.0"
    assert load_settings(config_path).port == 8100


def test_explicit_config_path_must_exist(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)

    with pytest.raises(SystemExit, match="2"):
        main(["api", "--config", "missing.yaml"])
    assert "configuration file does not exist" in capsys.readouterr().err
