"""Deployment configuration is tested with synthetic fixtures, never live vars."""

import json
import runpy
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "scripts" / "derive_member_names.py"
derive_member_names = runpy.run_path(str(SCRIPT))["derive_member_names"]
FIXTURES = Path(__file__).parent / "fixtures" / "member-names"


def test_valid_mapping_ignores_color_and_does_not_print(capsys):
    raw = (FIXTURES / "valid.json").read_text()
    assert derive_member_names(raw) == {
        "a@example.test": "合成甲",
        "b@example.test": "lionheart",
    }
    assert derive_member_names("{}") == {}
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(
    "raw",
    [
        '{"a@example.test":"private-synthetic-value",',
        (FIXTURES / "array.json").read_text(),
        (FIXTURES / "missing-name.json").read_text(),
        json.dumps({"not-an-email": {"name": "private-synthetic-value"}}),
        json.dumps({"a@example.test": "private-synthetic-value"}),
        json.dumps({"a@example.test": {"name": " "}}),
        json.dumps({"a@example.test": {"name": 7}}),
        json.dumps({"a@example.test": ["private-synthetic-value"]}),
        "null",
    ],
)
def test_invalid_configuration_fails_without_echoing_values(raw, capsys):
    with pytest.raises(ValueError, match="PUBLIC_EMAIL_NAME_MAPPING") as error:
        derive_member_names(raw)
    assert "a@example.test" not in str(error.value)
    assert "private-synthetic-value" not in str(error.value)
    assert raw not in str(error.value)
    assert capsys.readouterr() == ("", "")


def test_deploy_uses_single_source_and_shared_parser():
    workflow = (
        Path(__file__).parents[3] / ".github/workflows/semantic-entry-deploy.yml"
    ).read_text()
    assert "vars.PUBLIC_EMAIL_NAME_MAPPING" in workflow
    assert "vars.SEMANTIC_MEMBER_NAMES" not in workflow
    assert "derive_member_names.py" in workflow
    assert "derive_member_names(os.environ['PUBLIC_EMAIL_NAME_MAPPING'])" in workflow


def test_deploy_tracing_configuration():
    workflow = (
        Path(__file__).parents[3] / ".github/workflows/semantic-entry-deploy.yml"
    ).read_text()
    deploy = workflow.split("\n    deploy:\n", 1)[1]
    env, steps = deploy.split("\n        steps:\n", 1)
    mappings = env.split("\n        env:\n", 1)[1].splitlines()
    for name in (*TRACING, "SEMANTIC_TRACE_KEY_SECRET", "SEMANTIC_TRACE_RATES"):
        assert f"            {name}: ${{{{ vars.{name} }}}}" in mappings
    lines = {line.strip() for line in steps.splitlines()}
    assert "secrets: ${{ env.SEMANTIC_SECRET_BINDINGS }}" in lines
    assert "secrets_update_strategy: overwrite" in lines
    assert "--env-vars-file=${{ runner.temp }}/semantic-runtime.json" in lines


def run_release(tmp_path, raw, **settings):
    import subprocess
    import sys

    root = Path(__file__).parents[3]
    workflow = (root / ".github/workflows/semantic-entry-deploy.yml").read_text()
    source = workflow.split("python3 - <<'PY'\n", 1)[1].split(
        "                  PY\n", 1
    )[0]
    source = "\n".join(
        line.removeprefix("                  ") for line in source.splitlines()
    )
    return subprocess.run(
        [sys.executable, "-c", source],
        cwd=root,
        env={
            "GCP_PROJECT_ID": "synthetic-project",
            "GCP_REGION": "asia-east1",
            "GCP_ARTIFACT_REPOSITORY": "synthetic",
            "GCP_CLOUD_RUN_SERVICE": "synthetic-service",
            "GCP_DEPLOY_SERVICE_ACCOUNT": "deploy@synthetic-project.iam.gserviceaccount.com",
            "GCP_RUNTIME_SERVICE_ACCOUNT": "runtime@synthetic-project.iam.gserviceaccount.com",
            "GCP_WORKLOAD_IDENTITY_PROVIDER": "projects/123/locations/global/workloadIdentityPools/synthetic/providers/synthetic",
            "SEMANTIC_MODEL": "gemini-3.5-flash-lite",
            "SEMANTIC_GEMINI_SECRET": "synthetic-model-key:1",
            "SEMANTIC_UPLOAD_BUCKET": "synthetic-receipts",
            "SEMANTIC_ALLOWED_ORIGINS": "https://frontend.example.test",
            "SUPABASE_URL": "https://supabase.example.test",
            "SUPABASE_PUBLISHABLE_KEY": "synthetic-publishable-key",
            "PUBLIC_EMAIL_NAME_MAPPING": raw,
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_ENV": str(tmp_path / "github-output"),
            "GITHUB_SHA": "a" * 40,
            **settings,
        },
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize("valid", [True, False])
def test_release_validation_writes_runtime_without_logging_mapping(tmp_path, valid):
    raw = (FIXTURES / ("valid.json" if valid else "missing-name.json")).read_text()
    result = run_release(tmp_path, raw)
    assert "a@example.test" not in result.stdout + result.stderr
    assert "lionheart" not in result.stdout + result.stderr
    assert raw not in result.stdout + result.stderr
    runtime_path = tmp_path / "semantic-runtime.json"
    if valid:
        assert result.returncode == 0, result.stderr
        runtime = json.loads(runtime_path.read_text())
        assert json.loads(runtime["SEMANTIC_MEMBER_NAMES"]) == {
            "a@example.test": "合成甲",
            "b@example.test": "lionheart",
        }
        assert "PUBLIC_EMAIL_NAME_MAPPING" not in runtime
        assert result.stdout == result.stderr == ""
    else:
        assert result.returncode != 0
        assert "PUBLIC_EMAIL_NAME_MAPPING" in result.stderr
        assert not runtime_path.exists()


TRACING = {
    "LANGFUSE_TRACING_ENABLED": "true",
    "LANGFUSE_BASE_URL": "https://traces.example.test",
    "LANGFUSE_PUBLIC_KEY": "pk-synthetic",
    "LANGFUSE_SECRET_KEY_SECRET": "private:2",
}


@pytest.mark.parametrize("enabled", ["", "false"])
def test_disabled_tracing_ignores_invalid_settings(tmp_path, enabled):
    raw = (FIXTURES / "valid.json").read_text()
    settings = dict.fromkeys(TRACING, "invalid setting")
    settings["LANGFUSE_TRACING_ENABLED"] = enabled
    settings["SEMANTIC_TRACE_KEY_SECRET"] = settings["SEMANTIC_TRACE_RATES"] = "bad"
    result = run_release(tmp_path, raw, **settings)
    assert result.returncode == 0, result.stderr
    for filename in ("semantic-runtime.json", "github-output"):
        output = (tmp_path / filename).read_text()
        assert "LANGFUSE" not in output and "SEMANTIC_TRACE" not in output


@pytest.mark.parametrize("optional", [True, False])
def test_release_tracing(tmp_path, optional):
    settings = TRACING.copy()
    if optional:
        settings["LANGFUSE_BASE_URL"] = "https://good.test/langfuse%20proxy/"
        settings["SEMANTIC_TRACE_KEY_SECRET"] = "correlation:3"
        settings["SEMANTIC_TRACE_RATES"] = '{"model": {"input": 1, "output": 2}}'
    result = run_release(tmp_path, (FIXTURES / "valid.json").read_text(), **settings)
    assert result.returncode == 0, result.stderr
    runtime = json.loads((tmp_path / "semantic-runtime.json").read_text())
    bindings = (tmp_path / "github-output").read_text().splitlines()
    assert not any(line.startswith("LANGFUSE_PUBLIC_KEY=") for line in bindings)
    for name, value in settings.items():
        if name.endswith("_SECRET"):
            key = name.removesuffix("_SECRET")
            assert f"{key}={value}" in bindings
            assert key not in runtime and name not in runtime
        else:
            assert runtime[name] == value
    if not optional:
        assert "SEMANTIC_TRACE_RATES" not in runtime
        assert not any(line.startswith("SEMANTIC_TRACE_KEY=") for line in bindings)


def test_multiline_rates_leave_github_env_unchanged(tmp_path):
    raw = (FIXTURES / "valid.json").read_text()
    rates = json.dumps({"model": {"input": 1}}, indent=2)
    output = tmp_path / "github-output"
    result = run_release(tmp_path, raw, **TRACING)
    assert result.returncode == 0, result.stderr
    baseline = output.read_bytes()
    output.unlink()
    result = run_release(tmp_path, raw, **TRACING, SEMANTIC_TRACE_RATES=rates)
    assert result.returncode == 0, result.stderr
    runtime = json.loads((tmp_path / "semantic-runtime.json").read_text())
    assert runtime["SEMANTIC_TRACE_RATES"] == rates
    assert output.read_bytes() == baseline


def test_tracing_preserves_existing_bindings(tmp_path):
    result = run_release(
        tmp_path,
        (FIXTURES / "valid.json").read_text(),
        **TRACING,
        SEMANTIC_AI_GATEWAY_URL=f"https://gateway.ai.cloudflare.com/v1/{'a' * 32}/test/google-ai-studio",
        SEMANTIC_AIG_TOKEN_SECRET="gateway:1",
        SEMANTIC_SYSTEM_ONE_MODE="shadow",
        SEMANTIC_WORKERS_AI_TOKEN_SECRET="workers:2",
        SEMANTIC_RESUME_HMAC_SECRET="resume:3",
    )
    assert result.returncode == 0, result.stderr
    assert {
        "GEMINI_API_KEY=synthetic-model-key:1",
        "CF_AIG_TOKEN=gateway:1",
        "CF_WORKERS_AI_TOKEN=workers:2",
        "SEMANTIC_RESUME_HMAC_KEY=resume:3",
    } <= set((tmp_path / "github-output").read_text().splitlines())


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("LANGFUSE_TRACING_ENABLED", "TRUE"),
        ("LANGFUSE_BASE_URL", ""),
        ("LANGFUSE_BASE_URL", "http://example.test"),
        ("LANGFUSE_BASE_URL", "https://user:pass@example.test"),
        ("LANGFUSE_BASE_URL", "https://example.test/ a"),
        ("LANGFUSE_BASE_URL", "https://example.test\n"),
        ("LANGFUSE_BASE_URL", "https:///path"),
        ("LANGFUSE_BASE_URL", "https://bad..host"),
        ("LANGFUSE_BASE_URL", "https://[broken"),
        ("LANGFUSE_BASE_URL", "https://example.test:99999"),
        ("LANGFUSE_BASE_URL", "https://good.test/%zz"),
        ("LANGFUSE_BASE_URL", "https://good.test/%a"),
        ("LANGFUSE_BASE_URL", "https://good.test/<bad>"),
        *(("LANGFUSE_BASE_URL", f"https://good.test/{char}") for char in '<>"{}|^`\\'),
        ("LANGFUSE_PUBLIC_KEY", "public:1\nSEMANTIC_SECRET_BINDINGS"),
        ("LANGFUSE_PUBLIC_KEY", "public:1\n"),
        ("LANGFUSE_PUBLIC_KEY", ""),
        ("LANGFUSE_SECRET_KEY_SECRET", ""),
        ("LANGFUSE_PUBLIC_KEY", "pk synthetic"),
        ("LANGFUSE_PUBLIC_KEY", "pk\x7fsynthetic"),
        ("LANGFUSE_PUBLIC_KEY", "pk\x9fsynthetic"),
        ("LANGFUSE_SECRET_KEY_SECRET", "private:latest"),
        ("SEMANTIC_TRACE_KEY_SECRET", "bad:0"),
        ("SEMANTIC_TRACE_RATES", "bad"),
        ("SEMANTIC_TRACE_RATES", "[]"),
        ("SEMANTIC_TRACE_RATES", '{"m":{"input":NaN}}'),
        ("SEMANTIC_TRACE_RATES", '{"m":{"input":Infinity}}'),
        ("SEMANTIC_TRACE_RATES", '{"m":{"input":true}}'),
        ("SEMANTIC_TRACE_RATES", '{"m":{"input":-1}}'),
    ],
)
def test_invalid_tracing_settings(tmp_path, name, value):
    settings = {**TRACING, name: value}
    result = run_release(tmp_path, (FIXTURES / "valid.json").read_text(), **settings)
    assert result.returncode != 0
    if name == "LANGFUSE_PUBLIC_KEY":
        assert (
            result.stderr == "Missing or invalid configuration: LANGFUSE_PUBLIC_KEY\n"
        )
    assert name in result.stderr
    assert not value or value not in result.stdout + result.stderr
    assert not (tmp_path / "semantic-runtime.json").exists()


@pytest.mark.parametrize("enabled", ["true", "false"])
@pytest.mark.parametrize("value", ["", "false", "true", "TRUE", "1"])
def test_release_log_io(tmp_path, enabled, value):
    workflow = (
        Path(__file__).parents[3] / ".github/workflows/semantic-entry-deploy.yml"
    ).read_text()
    assert "LANGFUSE_LOG_IO: ${{ vars.LANGFUSE_LOG_IO }}" in workflow
    settings = {
        **TRACING,
        "LANGFUSE_TRACING_ENABLED": enabled,
        "LANGFUSE_LOG_IO": value,
    }
    result = run_release(tmp_path, (FIXTURES / "valid.json").read_text(), **settings)
    if value in ("TRUE", "1"):
        assert (
            result.returncode
            and "Invalid configuration: LANGFUSE_LOG_IO" in result.stderr
        )
        return
    assert result.returncode == 0, result.stderr
    runtime = json.loads((tmp_path / "semantic-runtime.json").read_text())
    if enabled == "true":
        assert runtime["LANGFUSE_LOG_IO"] == (value or "false")
    else:
        assert "LANGFUSE_LOG_IO" not in runtime


MCP_SETTINGS = {
    "MCP_ENABLED": "true",
    "MCP_PUBLIC_URL": "https://fake-service.example.test/mcp",
    "MCP_ALLOWED_ORIGINS": "https://fake-one.example.test,https://fake-two.example.test:8443",
    "MCP_RATE_LIMIT_PER_MINUTE": "30",
}


@pytest.mark.parametrize(
    "settings",
    [
        {},
        dict.fromkeys(MCP_SETTINGS, ""),
        {"MCP_ENABLED": "false"},
        MCP_SETTINGS,
        {
            "MCP_ENABLED": "true",
            "MCP_PUBLIC_URL": "https://fake-service.example.test:8443/prefix/mcp",
        },
        {**MCP_SETTINGS, "MCP_ENABLED": "false"},
        {
            "MCP_ENABLED": "true",
            "MCP_PUBLIC_URL": "https://fake-service.example.test/team+one/%20x/mcp",
        },
    ],
)
def test_deploy_mcp_configuration(tmp_path, settings):
    workflow = (
        Path(__file__).parents[3] / ".github/workflows/semantic-entry-deploy.yml"
    ).read_text()
    env = workflow.split("\n    deploy:\n", 1)[1].split("\n        steps:\n", 1)[0]
    mappings = env.split("\n        env:\n", 1)[1].splitlines()
    for name in MCP_SETTINGS:
        expected_mapping = "            " + name + ": $" + "{{ vars." + name + " }}"
        assert expected_mapping in mappings
    result = run_release(tmp_path, (FIXTURES / "valid.json").read_text(), **settings)
    assert result.returncode == 0, result.stderr
    runtime = json.loads((tmp_path / "semantic-runtime.json").read_text())
    expected = {name: value for name, value in settings.items() if value}
    expected["MCP_ENABLED"] = settings.get("MCP_ENABLED") or "false"
    assert {
        name: value for name, value in runtime.items() if name.startswith("MCP_")
    } == expected
    assert result.stdout == result.stderr == ""


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("MCP_ENABLED", "FAKE_INVALID"),
        ("MCP_ENABLED", "1"),
        ("MCP_ENABLED", "TRUE"),
        ("MCP_PUBLIC_URL", ""),
        ("MCP_PUBLIC_URL", "http://fake-service.example.test/mcp"),
        ("MCP_PUBLIC_URL", "https:///mcp"),
        ("MCP_PUBLIC_URL", "https://fake-service.example.test/notmcp"),
        ("MCP_PUBLIC_URL", "https://fake-service.example.test/mcp/"),
        ("MCP_PUBLIC_URL", "https://fake-service.example.test/%zz/mcp"),
        ("MCP_PUBLIC_URL", "https://fake-service.example.test/../mcp"),
        ("MCP_PUBLIC_URL", "https://fake-service.example.test/mcp?fake=1"),
        ("MCP_PUBLIC_URL", "https://fake-user@fake-service.example.test/mcp"),
        ("MCP_ALLOWED_ORIGINS", "https://fake.example.test/"),
        ("MCP_ALLOWED_ORIGINS", "https://fake.example.test/path"),
        ("MCP_ALLOWED_ORIGINS", "https://fake.example.test?"),
        ("MCP_ALLOWED_ORIGINS", "http://fake.example.test"),
        ("MCP_ALLOWED_ORIGINS", "https://fake.example.test,"),
        (
            "MCP_ALLOWED_ORIGINS",
            "https://fake.example.test, https://other.example.test",
        ),
        ("MCP_ALLOWED_ORIGINS", "https://*"),
        ("MCP_ALLOWED_ORIGINS", "https://fake.example.test:0"),
        ("MCP_ALLOWED_ORIGINS", "https://fake.example.test:65536"),
        ("MCP_ALLOWED_ORIGINS", "https://fake.example.test:"),
        ("MCP_ALLOWED_ORIGINS", "https://[fake.example.test"),
        ("MCP_RATE_LIMIT_PER_MINUTE", "0"),
        ("MCP_RATE_LIMIT_PER_MINUTE", "-987"),
        ("MCP_RATE_LIMIT_PER_MINUTE", "1.5"),
        ("MCP_RATE_LIMIT_PER_MINUTE", "FAKE_RATE"),
        ("MCP_RATE_LIMIT_PER_MINUTE", "9" * 5000),
    ],
)
def test_invalid_deploy_mcp_configuration(tmp_path, name, value):
    result = run_release(
        tmp_path,
        (FIXTURES / "valid.json").read_text(),
        **{**MCP_SETTINGS, name: value},
    )
    assert result.returncode != 0
    assert result.stderr == f"Invalid configuration: {name}\n"
    assert result.stdout == ""
    assert not (tmp_path / "semantic-runtime.json").exists()
