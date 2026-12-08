from __future__ import annotations

import io
import json

from rezerv_agents.logs import REDACTED, configure_logging, get_logger, redact


def _capture() -> io.StringIO:
    stream = io.StringIO()
    configure_logging("DEBUG", stream=stream)
    return stream


def test_log_lines_are_json_with_bound_context() -> None:
    stream = _capture()
    log = get_logger("rezerv_agents.test", run_id="R-0001", stage="planning")
    log.bind(attempt=2).info("hello", extra={"steps": 3})

    line = json.loads(stream.getvalue().strip())
    assert line["message"] == "hello"
    assert line["level"] == "INFO"
    assert line["run_id"] == "R-0001"
    assert line["stage"] == "planning"
    assert line["attempt"] == 2
    assert line["steps"] == 3


def test_secrets_are_redacted_in_message_and_fields() -> None:
    stream = _capture()
    key = "sk-ant-api03-" + "a" * 40
    token = "ghp_" + "b" * 36
    get_logger("rezerv_agents.test").info(
        f"calling with {key}", extra={"headers": {"auth": f"Bearer {token}"}}
    )

    out = stream.getvalue()
    assert key not in out
    assert token not in out
    assert REDACTED in out


def test_redact_private_key_block() -> None:
    pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEow\n-----END RSA PRIVATE KEY-----"
    assert redact(f"key: {pem}") == f"key: {REDACTED}"


def test_plain_text_is_untouched() -> None:
    assert redact("dotnet test passed: 4 tests") == "dotnet test passed: 4 tests"


def test_asana_personal_access_tokens_are_redacted() -> None:
    from rezerv_agents.logs import redact

    # Fake tokens, assembled at run time so no token-shaped literal sits in the source (secret scanners).
    user, app, key = "1203456789012345", "1206789012345678", "0123456789abcdef" * 2
    for token in (
        "/".join(("2", user, app)) + ":" + key,  # current format
        "/".join(("1", user)) + ":" + key,  # older format
    ):
        assert token not in redact(f"Authorization: Bearer {token}")
        assert token not in redact(f"token={token} failed")
