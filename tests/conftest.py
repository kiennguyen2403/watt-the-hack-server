import pytest
from fastapi.testclient import TestClient

@pytest.fixture
def client():
    # Lazy import to avoid loading the app before test deps are ready
    from eval_platform.api.gateway import app
    return TestClient(app)
