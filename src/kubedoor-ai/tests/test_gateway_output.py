"""Read-only tool results are capped before they reach the model or the ledger."""
from unittest.mock import AsyncMock

import pytest

from fakes import FakeStore
from kubedoor_ai.domain import CredentialCipher, Identity
from kubedoor_ai.exporter import result_size
from kubedoor_ai.gateway import MAX_RESULT_CHARS, RESULT_TOO_LARGE_HINT, Gateway, RunContext, _cap_result


def context():
    return RunContext({"id": "run-1", "session_id": "session-1", "scope": {"env": "cluster-a", "namespace": "ops", "deployment": None, "pod": None}},
                      Identity("user", "rw"))


def test_large_dict_is_capped_and_original_is_untouched():
    result = {"success": True, "data": [{"id": index, "payload": "x" * 1000} for index in range(300)]}
    capped = _cap_result(result)
    assert capped["truncated"] is True
    assert capped["hint"] == RESULT_TOO_LARGE_HINT
    assert result_size(capped) <= MAX_RESULT_CHARS
    assert result["data"][0]["payload"] == "x" * 1000


def test_large_string_is_wrapped_in_a_dict():
    capped = _cap_result("y" * (MAX_RESULT_CHARS * 2))
    assert isinstance(capped, dict)
    assert capped["truncated"] is True
    assert capped["hint"] == RESULT_TOO_LARGE_HINT
    assert isinstance(capped["data"], str) and capped["data"]
    assert result_size(capped) <= MAX_RESULT_CHARS


def test_small_results_are_returned_unchanged():
    result = {"success": True, "data": [1, 2, 3]}
    assert _cap_result(result) is result
    assert _cap_result("small") == "small"


def test_more_specific_truncation_hint_is_preserved():
    result = {"success": True, "truncated": True, "hint": "更具体的提示", "data": ["x" * 50] * 10000}
    capped = _cap_result(result)
    assert capped["truncated"] is True
    assert capped["hint"] == "更具体的提示"
    assert result_size(capped) <= MAX_RESULT_CHARS


def test_error_results_are_never_capped():
    error = {"success": False, "error": {"code": "boom", "message": "z" * (MAX_RESULT_CHARS * 2)}}
    assert _cap_result(error) is error


@pytest.mark.asyncio
async def test_dispatch_caps_a_read_only_result():
    gateway = Gateway(FakeStore(), CredentialCipher("ab" * 32), "http://master", "internal")
    gateway.recheck = AsyncMock()
    gateway.execute_action = AsyncMock(return_value={"success": True, "data": ["x" * (MAX_RESULT_CHARS * 2)]})
    try:
        await gateway.invoke(context(), "logs", {"namespace": "ops", "pod": "app-1"}, call_id="cap-1", source="kubedoor")
        action = gateway.store.actions[next(iter(gateway.store.actions))]
        result = await gateway.dispatch(context(), action)
        assert result["truncated"] is True
        assert result["hint"] == RESULT_TOO_LARGE_HINT
        assert result_size(result) <= MAX_RESULT_CHARS
    finally:
        await gateway.close()
