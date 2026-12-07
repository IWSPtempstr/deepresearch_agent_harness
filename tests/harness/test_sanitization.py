import pytest

from deepresearch_agent.harness.sanitization import sanitize_error, sanitize_payload


@pytest.mark.parametrize("value", [
    "api_key=sk-abcdefghijklmnop",
    "Bearer abcdefghijklmnop",
    "postgresql://user:pass@host/db",
    "password=hunter2",
    "/home/alice/private/config.yaml",
])
def test_sanitizer_removes_sensitive_error_sentinels(value):
    safe = sanitize_error(value)
    assert value not in safe
    assert "[REDACTED" in safe or "[REDACTED]" in safe


def test_sanitizer_recurses_through_public_failure_payloads():
    payload = {"error_code": "VERIFICATION_FAILED", "error_message": "token=private123",
               "verification_failure": {"error_message": "Bearer abcdefghijklmnop", "failures": ["min_evidence"]}}
    safe = sanitize_payload(payload)
    assert safe["error_code"] == "VERIFICATION_FAILED"
    assert safe["verification_failure"]["failures"] == ["min_evidence"]
    assert "private123" not in str(safe) and "abcdefghijklmnop" not in str(safe)
