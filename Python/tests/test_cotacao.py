"""Contrato legado de `GET /cotacao/{moeda}`.

`test_cotacao_do_dia.py` cobre a fonte nova; estes testes garantem o que os
apps publicados já leem: `moeda`, `cotacao` em texto com 6 casas, `data` e
`fonte`, além do 404 `cotacao_indisponivel`.
"""

import importlib
import sys
from datetime import date
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from models.cotacao import CotacaoDia
from services import cotacao_service

USER_A = "user-a"


@pytest.fixture(autouse=True)
def cache_limpo():
    cotacao_service.limpar_cache()
    yield
    cotacao_service.limpar_cache()


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("SECRET_KEY", "access-secret-com-pelo-menos-32-chars!!")
    monkeypatch.setenv(
        "REFRESH_TOKEN_SECRET_KEY", "refresh-secret-com-pelo-menos-32-chars!"
    )
    monkeypatch.delenv("OPEN_FINANCE_ENABLED", raising=False)
    monkeypatch.setenv("BILLING_ENFORCEMENT", "on")
    sys.modules.pop("main", None)
    app = importlib.import_module("main").app

    engine = create_engine(f"sqlite:///{tmp_path}/cotacao.db")
    CotacaoDia.__table__.create(engine)
    Sessao = sessionmaker(bind=engine)

    import limiter as limiter_module
    from database import get_db
    from dependencies import get_current_user_id

    monkeypatch.setattr(limiter_module.limiter, "enabled", False)

    def override_db():
        db = Sessao()
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user_id] = lambda: USER_A
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def _hoje(monkeypatch, ano, mes, dia):
    monkeypatch.setattr(cotacao_service, "_hoje", lambda: date(ano, mes, dia))


def _arquivo_com(monkeypatch, vendas):
    monkeypatch.setattr(
        cotacao_service, "baixar_fechamento", lambda _dia: vendas
    )


def test_corpo_tem_os_campos_que_os_apps_ja_leem(client, monkeypatch):
    _hoje(monkeypatch, 2026, 12, 17)  # quinta-feira
    _arquivo_com(monkeypatch, {"USD": Decimal("5.72560000")})

    resposta = client.get("/cotacao/usd")

    assert resposta.status_code == 200, resposta.text
    corpo = resposta.json()
    assert corpo["moeda"] == "USD"
    assert corpo["cotacao"] == "5.725600"
    assert corpo["data"] == "2026-12-17"
    assert corpo["fonte"] == "PTAX"


def test_moeda_ausente_no_arquivo_da_404_com_o_codigo_legado(
    client, monkeypatch
):
    _hoje(monkeypatch, 2026, 12, 17)
    _arquivo_com(monkeypatch, {"USD": Decimal("5.72560000")})

    resposta = client.get("/cotacao/CNY")

    assert resposta.status_code == 404
    assert resposta.json()["error"] == "cotacao_indisponivel"
