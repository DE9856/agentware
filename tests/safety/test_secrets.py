"""Tests for secret detection/redaction.

Fake secrets are assembled at runtime (prefix + filler) so that the repo's
gitleaks scan never sees a token-shaped literal in this file.
"""
from dataclasses import dataclass

import pytest

from src.contracts import ToolResult
from src.safety.secrets import (
    find_secrets, is_secret_key, known_secrets_from_env, redact, redact_text,
)

GH = "gh" + "p_" + "A1b2C3d4" * 5                        # 40 chars after prefix
GH_PAT = "github" + "_pat_" + "11ABCDEFG0" + "x" * 30
GROQ = "gs" + "k_" + "Zq9" * 12
AWS = "AK" + "IA" + "Q7XW" * 4
SLACK = "xo" + "xb-" + "1234567890-abcdefghij"
JWT = "ey" + "J" + "hbGciOiJIUzI1" + ".ey" + "J" + "zdWIiOiIxMjM0" + "." + "SflKxwRJSMeKKF2QT4"
PEM = ("-----BEGIN " + "RSA PRIVATE KEY-----\nMIIEow" + "Q" * 40
       + "\n-----END " + "RSA PRIVATE KEY-----")


@pytest.mark.parametrize("secret,kind", [
    (GH, "github_token"), (GH_PAT, "github_pat"), (GROQ, "groq_key"),
    (AWS, "aws_access_key"), (SLACK, "slack_token"), (JWT, "jwt"), (PEM, "private_key"),
])
def test_known_formats_are_found_and_redacted(secret, kind):
    text = f"before {secret} after"
    assert (kind, secret) in find_secrets(text)
    out = redact_text(text)
    assert secret not in out
    assert f"[REDACTED:{kind}]" in out
    assert out.startswith("before ") and out.endswith(" after")


@pytest.mark.parametrize("wrap", ["run_{}", "{}_suffix", "x{}x", '"{}"', "/{}/"])
def test_tokens_glued_to_other_chars_are_still_redacted(wrap):
    for secret in (GH, GROQ):
        assert secret not in redact_text(wrap.format(secret))


def test_bearer_header_keeps_scheme():
    tok = "abc123" * 4
    out = redact_text(f"Authorization: Bearer {tok}")
    assert tok not in out
    assert "Bearer [REDACTED:bearer]" in out


def test_url_credentials():
    out = redact_text("git push https://bot:" + "s3cr3tvalue" + "@github.com/o/r.git")
    assert "s3cr3tvalue" not in out
    assert "https://bot:[REDACTED:url_credentials]@github.com/o/r.git" in out


@pytest.mark.parametrize("line", [
    'password = "hunter2hunter2"',
    "API_KEY=" + "abcdef123456",
    "client_secret: " + "zzzzzzzzzz",
])
def test_assignments_are_redacted(line):
    value = line.split("=")[-1].split(":")[-1].strip().strip('"')
    out = redact_text(line)
    assert value not in out
    assert "[REDACTED:assignment]" in out


@pytest.mark.parametrize("code", [
    "password = get_password()",
    'secret = os.environ["APP_SECRET"]',
    "password = os.getenv('X')",
])
def test_code_reading_secrets_is_not_redacted(code):
    # Diffs that *handle* secrets are common; don't mangle them.
    assert redact_text(code) == code


def test_plain_text_untouched():
    text = "Fix typo in README; tests pass (42 passed). Uses max_tokens=4096."
    assert redact_text(text) == text
    assert find_secrets(text) == []


def test_redaction_is_idempotent():
    once = redact_text(f"token {GH} and password=hunter2hunter2")
    assert redact_text(once) == once


def test_known_secret_values_from_env():
    value = "plain-looking-value-123"  # no recognisable format
    env = {"GROQ_API_KEY": value, "GROQ_MODEL": "llama-3.3-70b-versatile",
           "MOCK": "1", "SHORT_TOKEN": "abc"}
    known = known_secrets_from_env(env)
    assert known == [value]  # model name, MOCK and short values are not secrets
    out = redact_text(f"key was {value}!", known)
    assert out == "key was [REDACTED:known_secret]!"
    assert ("known_secret", value) in find_secrets(f"x {value}", known)


@pytest.mark.parametrize("key,expected", [
    ("token", True), ("github_token", True), ("Authorization", True),
    ("api_key", True), ("apiKey", True), ("APIKEY", True), ("x-api-key", True),
    ("password", True), ("max_tokens", False), ("tokens_used", False),
    ("body", False), ("path", False), ("author", False),
])
def test_secret_key_names(key, expected):
    assert is_secret_key(key) is expected


def test_redact_nested_structures_and_types():
    @dataclass
    class Thing:
        name: str
        secret_note: str

    data = {
        "headers": {"Authorization": "anything at all"},
        "args": {"body": f"leaked {GH}", "line": 3, "ok": True, "ratio": 0.5, "none": None},
        "list": [GROQ, ("tuple", AWS)],
        "result": ToolResult(ok=False, error=f"auth failed for {GH}"),
        "thing": Thing(name="n", secret_note="raw"),
        "max_tokens": 4096,
        1: "int key",
        "blob": b"bytes " + GH.encode(),
    }
    out = redact(data)
    flat = repr(out)
    for s in (GH, GROQ, AWS, "anything at all", "raw"):
        assert s not in flat
    assert out["headers"]["Authorization"] == "[REDACTED:key]"
    assert out["args"]["line"] == 3 and out["args"]["ok"] is True
    assert out["args"]["none"] is None and out["max_tokens"] == 4096
    assert out["result"] == {"ok": False, "data": None,
                             "error": "auth failed for [REDACTED:github_token]"}
    assert out["thing"]["secret_note"] == "[REDACTED:key]"
    assert out["list"][1] == ["tuple", "[REDACTED:aws_access_key]"]
    assert out["1"] == "int key"
    assert data["args"]["body"] == f"leaked {GH}"  # input not mutated


def test_redact_handles_cycles():
    a: dict = {}
    a["self"] = a
    out = redact(a)  # must terminate
    assert isinstance(out, dict)
