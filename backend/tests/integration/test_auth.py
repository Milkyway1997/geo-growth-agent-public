"""访问控制（规格 12.10）：配置 GEO_API_TOKEN 后，工作台/接管通道必须校验令牌；未配置时仅本机可用。"""

from fastapi.testclient import TestClient

from geo.api.app import app


def test_token_required_when_configured(monkeypatch):
    monkeypatch.setenv("GEO_START_WORKER", "0")
    monkeypatch.setenv("GEO_API_TOKEN", "s3cret-token")
    with TestClient(app) as c:
        assert c.get("/api/subjects").status_code == 401
        assert c.get("/api/subjects", headers={"X-Token": "wrong"}).status_code == 401
        assert c.get("/api/subjects", headers={"X-Token": "s3cret-token"}).status_code == 200
        # 接管通道同样受保护（依赖先于业务执行）
        assert c.get("/api/session").status_code == 401
        assert c.get("/api/targets").status_code == 401


def test_local_allowed_without_token(monkeypatch):
    monkeypatch.delenv("GEO_API_TOKEN", raising=False)
    monkeypatch.setenv("GEO_START_WORKER", "0")
    with TestClient(app) as c:
        assert c.get("/api/subjects").status_code == 200
