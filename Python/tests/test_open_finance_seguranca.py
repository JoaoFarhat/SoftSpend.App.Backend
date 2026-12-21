import logging

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


def _banco_com_conexoes(tmp_path, conexoes):
    from database import Base
    import models

    engine = create_engine(f"sqlite:///{tmp_path}/open_finance.db")
    Base.metadata.create_all(engine)
    SessionTest = sessionmaker(bind=engine)
    with SessionTest() as session:
        session.add_all(
            [
                models.User(
                    id="user-1",
                    nome="Um",
                    username="um",
                    email="um@example.com",
                    senha_hash="hash",
                ),
                models.User(
                    id="user-2",
                    nome="Dois",
                    username="dois",
                    email="dois@example.com",
                    senha_hash="hash",
                ),
            ]
        )
        session.flush()
        for user_id, item_id in conexoes:
            session.add(
                models.OpenFinanceConnection(
                    user_id=user_id,
                    provider="pluggy",
                    item_id=item_id,
                )
            )
        session.commit()
    return engine, SessionTest


def test_connect_token_com_item_proprio_recebe_token(
    importar_main, monkeypatch, tmp_path
):
    from dependencies import get_current_user_id
    from services import open_finance_service

    engine, SessionTest = _banco_com_conexoes(tmp_path, [("user-1", "item-1")])
    app = importar_main(habilitado=True).app
    chamadas = []

    class Response:
        status_code = 200

        def __init__(self, payload):
            self.payload = payload

        def json(self):
            return self.payload

    class FakeAsyncClient:
        def __init__(self, base_url, timeout):
            self.base_url = base_url

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, path, json=None, headers=None):
            chamadas.append({"path": path, "json": json})
            if path == "/auth":
                return Response({"apiKey": "api-key"})
            if path == "/connect_token":
                return Response({"accessToken": "connect-token"})
            raise AssertionError(f"Path inesperado: {path}")

    monkeypatch.setenv("PLUGGY_CLIENT_ID", "client-id")
    monkeypatch.setenv("PLUGGY_CLIENT_SECRET", "client-secret")
    monkeypatch.setattr(
        open_finance_service, "_api_key_cache", {"key": None, "expires_at": None}
    )
    monkeypatch.setattr(open_finance_service, "SessionLocal", SessionTest)
    monkeypatch.setattr(open_finance_service.httpx, "AsyncClient", FakeAsyncClient)
    app.dependency_overrides[get_current_user_id] = lambda: "user-1"
    try:
        response = TestClient(app).post(
            "/api/connect-token",
            json={"itemId": "item-1"},
        )
    finally:
        app.dependency_overrides.clear()
        engine.dispose()

    assert response.status_code == 200
    assert response.json() == {"accessToken": "connect-token"}
    connect_token = next(
        chamada for chamada in chamadas if chamada["path"] == "/connect_token"
    )
    assert connect_token["json"]["itemId"] == "item-1"
    assert connect_token["json"]["options"]["clientUserId"] == "user-1"


def test_connect_token_com_item_de_outro_usuario_responde_404_sem_chamar_pluggy(
    importar_main, monkeypatch, tmp_path
):
    from dependencies import get_current_user_id
    from services import open_finance_service

    engine, SessionTest = _banco_com_conexoes(tmp_path, [("user-2", "item-1")])
    app = importar_main(habilitado=True).app
    chamadas_pluggy = []

    def cliente_proibido(*args, **kwargs):
        chamadas_pluggy.append((args, kwargs))
        raise AssertionError("O Pluggy não deveria ser chamado")

    monkeypatch.setenv("PLUGGY_CLIENT_ID", "client-id")
    monkeypatch.setenv("PLUGGY_CLIENT_SECRET", "client-secret")
    monkeypatch.setattr(open_finance_service, "SessionLocal", SessionTest)
    monkeypatch.setattr(
        open_finance_service.httpx, "AsyncClient", cliente_proibido
    )
    app.dependency_overrides[get_current_user_id] = lambda: "user-1"
    try:
        response = TestClient(app).post(
            "/api/connect-token",
            json={"itemId": "item-1"},
        )
    finally:
        app.dependency_overrides.clear()
        engine.dispose()

    assert response.status_code == 404
    assert chamadas_pluggy == []


def test_importacao_com_client_user_id_divergente_nao_troca_o_dono(
    monkeypatch, tmp_path, caplog
):
    import models
    from services import open_finance_service

    engine, SessionTest = _banco_com_conexoes(tmp_path, [("user-2", "item-1")])
    monkeypatch.setattr(open_finance_service, "SessionLocal", SessionTest)
    dados = {
        "item_id": "item-1",
        "item": {
            "id": "item-1",
            "clientUserId": "user-1",
            "status": "UPDATED",
            "connector": {"name": "Banco Teste"},
        },
        "accounts": [],
    }

    with caplog.at_level(logging.WARNING):
        with pytest.raises(ValueError, match="outro usuário"):
            open_finance_service._persistir_importacao(dados)

    with SessionTest() as session:
        conexao = session.query(models.OpenFinanceConnection).one()
        assert conexao.user_id == "user-2"
    assert "Tentativa de trocar o dono" in caplog.text
    engine.dispose()
