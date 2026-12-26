"""Dois cadastros com o mesmo e-mail/usuário chegando ao mesmo tempo.

`auth_service.registrar` confere se o e-mail e o usuário já existem e depois
grava. Na corrida real, os dois pedidos passam juntos na conferência e o
segundo esbarra no `unique` de `users.email`/`users.username` só no `flush`
de `criar_usuario`. Aqui a corrida é simulada escondendo o cadastro já
gravado das leituras comuns, como na foto do REPEATABLE READ: colisão de
e-mail responde 409 `email_in_use`, colisão só de usuário segue 400, e a
sessão do banco segue usável.
"""

import importlib
import sys

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import models

SENHA = "Senha123!"
EMAIL_EXISTENTE = "teste@example.com"
USERNAME_EXISTENTE = "usuario_teste"
ERRO_USERNAME_REPETIDO = "Este e-mail ou nome de usuário já está cadastrado."


def _app(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "access-secret-com-pelo-menos-32-chars!!")
    monkeypatch.setenv(
        "REFRESH_TOKEN_SECRET_KEY", "refresh-secret-com-pelo-menos-32-chars!"
    )
    monkeypatch.delenv("OPEN_FINANCE_ENABLED", raising=False)
    monkeypatch.delenv("REFRESH_REUSE_GRACE_SECONDS", raising=False)
    sys.modules.pop("main", None)
    return importlib.import_module("main").app


@pytest.fixture
def client(monkeypatch, tmp_path):
    from database import Base, get_db
    import limiter as limiter_module

    app = _app(monkeypatch)
    monkeypatch.setattr(limiter_module.limiter, "enabled", False)

    engine = create_engine(f"sqlite:///{tmp_path}/auth.db")
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)

    def override_db():
        db = SessionLocal()
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    try:
        with TestClient(app) as c:
            c.SessionLocal = SessionLocal
            yield c
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def _auth_repository():
    # O mesmo modulo que o auth_service da app usa (outros testes reimportam
    # services.auth_service, entao `from services import auth_service` pode
    # apontar para outra copia).
    return sys.modules["dependencies"].auth_service.auth_repository


def _cadastrar(client, username, email, nome="Teste"):
    return client.post(
        "/auth/register",
        json={
            "nome": nome,
            "username": username,
            "email": email,
            "senha": SENHA,
        },
    )


def _simular_corrida(monkeypatch):
    auth_repository = _auth_repository()
    original_email = auth_repository.buscar_por_email
    original_username = auth_repository.buscar_por_username

    def email_invisivel_na_corrida(db, email, *args, **kwargs):
        com_trava = kwargs.get("para_atualizar", args[0] if args else False)
        if email == EMAIL_EXISTENTE and not com_trava:
            return None
        return original_email(db, email, *args, **kwargs)

    def username_invisivel_na_corrida(db, username, *args, **kwargs):
        if username == USERNAME_EXISTENTE:
            return None
        return original_username(db, username, *args, **kwargs)

    # A foto do REPEATABLE READ não vê o cadastro que o outro pedido gravou
    # depois dela; só a releitura com trava vê. Por isso o e-mail já gravado
    # some nas leituras comuns, mas aparece quando `para_atualizar` é passado.
    monkeypatch.setattr(
        auth_repository, "buscar_por_email", email_invisivel_na_corrida
    )
    monkeypatch.setattr(
        auth_repository, "buscar_por_username", username_invisivel_na_corrida
    )


def _contar_usuarios(client):
    db = client.SessionLocal()
    try:
        return db.query(models.User).count()
    finally:
        db.close()


def _conferir_corrida(
    client, monkeypatch, username, email, status_esperado, erro_esperado
):
    primeiro = _cadastrar(client, USERNAME_EXISTENTE, EMAIL_EXISTENTE)
    assert primeiro.status_code == 200, primeiro.text

    _simular_corrida(monkeypatch)
    repetido = _cadastrar(client, username, email)

    assert repetido.status_code == status_esperado, repetido.text
    corpo = repetido.json()
    assert corpo["error"] == erro_esperado
    assert corpo["request_id"]
    assert _contar_usuarios(client) == 1

    # A sessão do banco não ficou envenenada pelo IntegrityError: um
    # cadastro novo com outros dados funciona na sequência.
    outro = _cadastrar(
        client, "outro_usuario", "outro@example.com", nome="Outro"
    )
    assert outro.status_code == 200, outro.text
    assert _contar_usuarios(client) == 2


def test_corrida_com_email_e_username_repetidos_devolve_409_e_sessao_segue_usavel(
    client, monkeypatch
):
    _conferir_corrida(
        client,
        monkeypatch,
        username=USERNAME_EXISTENTE,
        email=EMAIL_EXISTENTE,
        status_esperado=409,
        erro_esperado="email_in_use",
    )


def test_corrida_com_email_repetido_devolve_409_e_sessao_segue_usavel(
    client, monkeypatch
):
    _conferir_corrida(
        client,
        monkeypatch,
        username="username_diferente",
        email=EMAIL_EXISTENTE,
        status_esperado=409,
        erro_esperado="email_in_use",
    )


def test_corrida_com_username_repetido_devolve_400_e_sessao_segue_usavel(
    client, monkeypatch
):
    _conferir_corrida(
        client,
        monkeypatch,
        username=USERNAME_EXISTENTE,
        email="diferente@example.com",
        status_esperado=400,
        erro_esperado=ERRO_USERNAME_REPETIDO,
    )
