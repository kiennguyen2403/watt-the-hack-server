"""Tests for eval result extraction/parsing from pod logs.

Regression for the deploy that failed ~80% of evals: the parser ran
`.replace('\\n','')` on the result payload (corrupting JSON with escaped
newlines) and crashed on any stray prefix/suffix in the captured log slice.
"""
import json

import pytest

from eval_platform.workers.eval_worker import (
    _extract_last_marker_payload,
    _parse_result_json,
)

B = "---EVAL_RESULT_BEGIN---"
E = "---EVAL_RESULT_END---"


def test_parses_compact_json():
    out = _parse_result_json('{"final_score": 1959200.68, "error": null}')
    assert out["final_score"] == 1959200.68
    assert out["error"] is None


def test_preserves_escaped_newlines_in_strings():
    # The old .replace('\\n','') corrupted/destroyed results whose error field
    # contained a traceback. json.dumps emits the newlines as \n escapes.
    payload = json.dumps({"error": "Traceback\n  File x\n  Boom", "final_score": 0.0})
    out = _parse_result_json(payload)
    assert out["error"] == "Traceback\n  File x\n  Boom"


def test_tolerates_leading_junk():
    # A stray literal backslash-n (or any prefix) before the object.
    out = _parse_result_json('\\n{"final_score": 5}')
    assert out["final_score"] == 5


def test_tolerates_trailing_log_lines():
    out = _parse_result_json('{"final_score": 7}\nstray participant log\nmore noise')
    assert out["final_score"] == 7


def test_rejects_non_json():
    with pytest.raises((ValueError, json.JSONDecodeError)):
        _parse_result_json("not json at all")


def test_extract_returns_last_marker_payload():
    # Anti-spoof: a participant printing earlier markers must not win.
    logs = f"noise\n{B}\nSPOOF\n{E}\nmid\n{B}\n{{\"final_score\": 1}}\n{E}\ntrailing"
    payload = _extract_last_marker_payload(logs, B, E)
    assert payload == '{"final_score": 1}'


def test_extract_missing_marker_returns_none():
    assert _extract_last_marker_payload("no markers here", B, E) is None
    assert _extract_last_marker_payload(f"{B}\nno end marker", B, E) is None
