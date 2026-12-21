from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

USER_A = "user-a"


def _dt(dia: datetime) -> datetime:
    return dia.replace(tzinfo=timezone.utc)


@pytest.fixture
def ambiente(importar_main, monkeypatch, tmp_path):
    from database import Base, get_db
    import limiter as limiter_module
    import models

    monkeypatch.setenv("SECRET_KEY", "access-secret-com-pelo-menos-32-chars!!")
    monkeypatch.setenv(
        "REFRESH_TOKEN_SECRET_KEY", "refresh-secret-com-pelo-menos-32-chars!"
    )
    app = importar_main(habilitado=True).app
    monkeypatch.setattr(limiter_module.limiter, "enabled", False)

    engine = create_engine(f"sqlite:///{tmp_path}/open_finance_paginacao.db")
    Base.metadata.create_all(engine)
    session = Session(engine)
    session.add(
        models.User(
            id=USER_A,
            nome="A",
            username="user_a",
            email="a@example.com",
            senha_hash="hash",
        )
    )
    session.commit()

    def override_db():
        yield session

    from dependencies import get_current_user_id

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user_id] = lambda: USER_A
    try:
        yield app, session
    finally:
        app.dependency_overrides.clear()
        session.close()
        engine.dispose()


def _ids_em_ordem(registros):
    return [
        item_id
        for item_id, _ in sorted(
            registros, key=lambda par: (par[1], par[0]), reverse=True
        )
    ]


def _paginas(client, caminho, esperados, limit=3):
    lidos = []
    cursor = None
    paginas = 0
    while True:
        params = {"limit": limit}
        if cursor is not None:
            params["antes_de"] = cursor
        resposta = client.get(caminho, params=params)
        assert resposta.status_code == 200
        lidos.extend(item["id"] for item in resposta.json())
        cursor = resposta.headers.get("X-Proximo-Antes-De")
        paginas += 1
        if cursor is None:
            break
        assert paginas < 10
    assert lidos == esperados

    sem_parametros = client.get(caminho)
    assert sem_parametros.status_code == 200
    assert [item["id"] for item in sem_parametros.json()] == esperados
    assert "X-Proximo-Antes-De" not in sem_parametros.headers


def test_cartoes_paginam_com_cursor(ambiente):
    import models

    app, session = ambiente
    base = datetime(2026, 1, 10, 12)
    deslocamentos = [0, 4, 1, 4, 3, 2, 0]
    for i, deslocamento in enumerate(deslocamentos):
        session.add(
            models.CreditCardAccount(
                user_id=USER_A,
                account_id=f"acc-paginacao-{i}",
                created_at=_dt(base - timedelta(days=deslocamento)),
            )
        )
    session.flush()
    esperados = _ids_em_ordem(
        [
            (cartao.id, cartao.created_at)
            for cartao in session.query(models.CreditCardAccount)
        ]
    )
    session.commit()

    _paginas(TestClient(app), "/api/open-finance/cards", esperados)


def test_faturas_do_cartao_paginam_com_cursor(ambiente):
    import models

    app, session = ambiente
    cartao = models.CreditCardAccount(user_id=USER_A, account_id="acc-faturas")
    session.add(cartao)
    session.flush()
    base = datetime(2026, 1, 10, 12)
    deslocamentos = [0, 4, 1, 4, 3, 2, 0]
    for i, deslocamento in enumerate(deslocamentos):
        session.add(
            models.CreditCardBill(
                cartao_id=cartao.id,
                user_id=USER_A,
                bill_id=f"bill-paginacao-{i}",
                due_date=_dt(base - timedelta(days=deslocamento)),
            )
        )
    session.flush()
    esperados = _ids_em_ordem(
        [
            (fatura.id, fatura.due_date)
            for fatura in session.query(models.CreditCardBill)
        ]
    )
    session.commit()

    _paginas(
        TestClient(app),
        f"/api/open-finance/cards/{cartao.id}/bills",
        esperados,
    )


def test_transacoes_do_cartao_paginam_com_cursor(ambiente):
    import models

    app, session = ambiente
    cartao = models.CreditCardAccount(user_id=USER_A, account_id="acc-transacoes")
    session.add(cartao)
    session.flush()
    base = datetime(2026, 1, 10, 12)
    deslocamentos = [0, 4, 1, 4, 3, 2, 0]
    for i, deslocamento in enumerate(deslocamentos):
        session.add(
            models.CreditCardTransaction(
                cartao_id=cartao.id,
                user_id=USER_A,
                transaction_id=f"tx-paginacao-{i}",
                date=_dt(base - timedelta(days=deslocamento)),
            )
        )
    session.flush()
    esperados = _ids_em_ordem(
        [
            (transacao.id, transacao.date)
            for transacao in session.query(models.CreditCardTransaction)
        ]
    )
    session.commit()

    _paginas(
        TestClient(app),
        f"/api/open-finance/cards/{cartao.id}/transactions",
        esperados,
    )


def test_transacoes_sem_data_ficam_no_fim_e_paginam(ambiente):
    import models

    app, session = ambiente
    cartao = models.CreditCardAccount(user_id=USER_A, account_id="acc-sem-data")
    session.add(cartao)
    session.flush()
    base = _dt(datetime(2026, 1, 10, 12))
    datas = [
        None,
        base,
        None,
        base + timedelta(days=1),
        base - timedelta(days=1),
    ]
    for i, data in enumerate(datas):
        session.add(
            models.CreditCardTransaction(
                cartao_id=cartao.id,
                user_id=USER_A,
                transaction_id=f"tx-sem-data-{i}",
                date=data,
            )
        )
    session.flush()
    transacoes = session.query(models.CreditCardTransaction).all()
    com_data = sorted(
        ((t.id, t.date) for t in transacoes if t.date is not None),
        key=lambda par: (par[1], par[0]),
        reverse=True,
    )
    sem_data = sorted((t.id for t in transacoes if t.date is None), reverse=True)
    esperados = [item_id for item_id, _ in com_data] + sem_data
    session.commit()

    _paginas(
        TestClient(app),
        f"/api/open-finance/cards/{cartao.id}/transactions",
        esperados,
        limit=2,
    )
