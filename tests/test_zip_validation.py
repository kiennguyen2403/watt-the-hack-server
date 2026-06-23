"""Unit tests for the submission ZIP validation gate (_validate_zip).

Pure function — no DB, queue, or K8s. Exercises the first throttle/validation
layer every team submission hits at POST /submissions.
"""
import io
import json
import zipfile

import pytest
from fastapi import HTTPException

from eval_platform.api.gateway import _validate_zip


def _zip(files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


GOOD_META = json.dumps({
    "strategy_name": "t",
    "entrypoint": "strategy.py",
    "scenario_id": "duck_curve",
    "function_name": "controller",
})


def test_valid_zip_returns_metadata():
    data = _zip({"strategy.py": "x", "requirements.txt": "", "metadata.json": GOOD_META})
    meta = _validate_zip(data)
    assert meta["scenario_id"] == "duck_curve"
    assert meta["function_name"] == "controller"


def test_class_name_accepted_instead_of_function_name():
    meta = json.dumps({
        "strategy_name": "t", "entrypoint": "strategy.py",
        "scenario_id": "duck_curve", "class_name": "Controller",
    })
    out = _validate_zip(_zip({"strategy.py": "x", "requirements.txt": "", "metadata.json": meta}))
    assert out["class_name"] == "Controller"


def test_missing_metadata_file_rejected():
    data = _zip({"strategy.py": "x", "requirements.txt": ""})
    with pytest.raises(HTTPException) as exc:
        _validate_zip(data)
    assert exc.value.status_code == 400


def test_not_a_zip_rejected():
    with pytest.raises(HTTPException) as exc:
        _validate_zip(b"this is not a zip archive")
    assert exc.value.status_code == 400


def test_malformed_metadata_json_rejected():
    data = _zip({"strategy.py": "x", "requirements.txt": "", "metadata.json": "{not valid json"})
    with pytest.raises(HTTPException) as exc:
        _validate_zip(data)
    assert exc.value.status_code == 400


def test_metadata_missing_required_keys_rejected():
    data = _zip({"strategy.py": "x", "requirements.txt": "", "metadata.json": json.dumps({"strategy_name": "t"})})
    with pytest.raises(HTTPException) as exc:
        _validate_zip(data)
    assert exc.value.status_code == 400


def test_metadata_without_class_or_function_rejected():
    meta = json.dumps({"strategy_name": "t", "entrypoint": "strategy.py", "scenario_id": "duck_curve"})
    data = _zip({"strategy.py": "x", "requirements.txt": "", "metadata.json": meta})
    with pytest.raises(HTTPException) as exc:
        _validate_zip(data)
    assert exc.value.status_code == 400


def test_oversized_requirements_rejected():
    big = "x" * (64 * 1024 + 1)
    data = _zip({"strategy.py": "x", "requirements.txt": big, "metadata.json": GOOD_META})
    with pytest.raises(HTTPException) as exc:
        _validate_zip(data)
    assert exc.value.status_code == 400
