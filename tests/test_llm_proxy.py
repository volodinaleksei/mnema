"""Sidecar llm-proxy (ChatGPT/Codex OAuth) в docker-compose и конфиге."""
import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

_IMAGE_RE = re.compile(r"^\s*image:\s*eceasy/cli-proxy-api:\S+@sha256:([0-9a-f]{64})$",
                       re.MULTILINE)


def _compose() -> str:
    return (ROOT / "docker-compose.yml").read_text(encoding="utf-8")


def _service_block(name: str) -> str:
    text = _compose()
    m = re.search(rf"^  {re.escape(name)}:\n(.*?)(?=^  [a-z0-9-]+:|\Z)",
                  text, flags=re.MULTILINE | re.DOTALL)
    assert m, f"сервис {name} не найден в docker-compose.yml"
    return m.group(0)


def test_llm_proxy_is_optional_profile():
    block = _service_block("llm-proxy")
    assert 'profiles: ["llm-oauth"]' in block


def test_llm_proxy_image_is_digest_pinned():
    m = _IMAGE_RE.search(_service_block("llm-proxy"))
    assert m, "образ llm-proxy должен быть закреплён по digest"


def test_llm_proxy_mounts_config_and_auth_volume():
    block = _service_block("llm-proxy")
    assert "./config/llm-proxy.yaml:/CLIProxyAPI/config.template.yaml:ro" in block
    assert "llm-proxy-auth:/tmp" in block
    assert "llm-proxy-auth:" in _compose()


def test_llm_proxy_uses_registry_defaults():
    block = _service_block("llm-proxy")
    assert "${LLM_PROXY_PUBLISH_BIND:-127.0.0.1:}8317:8317" in block
    assert "${LLM_PROXY_MEM_LIMIT:-512m}" in block
    assert "${LLM_PROXY_CPUS:-1}" in block


def test_template_has_key_placeholder_and_auth_dir():
    tpl = (ROOT / "config" / "llm-proxy.yaml").read_text(encoding="utf-8")
    assert '"__LLM_API_KEY__"' in tpl
    assert 'auth-dir: "/tmp/.cli-proxy-api"' in tpl
    assert "port: 8317" in tpl


def test_entrypoint_renders_config_with_default_key(tmp_path):
    out = tmp_path / "config.yaml"
    env = dict(os.environ, LLM_PROXY_OUT=str(out), LLM_API_KEY="")
    env["LLM_PROXY_TEMPLATE"] = str(ROOT / "config" / "llm-proxy.yaml")
    r = subprocess.run(["sh", str(ROOT / "scripts" / "llm-proxy-entrypoint.sh"),
                        "true"], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    text = out.read_text(encoding="utf-8")
    assert "__LLM_API_KEY__" not in text
    assert '    - "mnema-local"' in text


def test_entrypoint_replaces_key_with_special_chars(tmp_path):
    out = tmp_path / "config.yaml"
    key = "a/b&c|d%e f"
    env = dict(os.environ, LLM_PROXY_OUT=str(out), LLM_API_KEY=key)
    env["LLM_PROXY_TEMPLATE"] = str(ROOT / "config" / "llm-proxy.yaml")
    r = subprocess.run(["sh", str(ROOT / "scripts" / "llm-proxy-entrypoint.sh"),
                        "true"], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert f'    - "{key}"' in out.read_text(encoding="utf-8")


def test_docs_describe_llm_proxy_setup():
    for rel in ("README.md", "docs/DEV-NOTES.md"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "llm-proxy" in text and "llm-oauth" in text, rel
