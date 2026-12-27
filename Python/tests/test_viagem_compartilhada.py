"""Base da viagem compartilhada (`docs/viagem-compartilhada.md`, regras 1 a 4, 10 e 11).

Aqui o participante é inserido direto em `ciclo_participantes`; a entrada
pelo código de convite está em `test_viagem_convite.py`. Três contas — DONO (criou a viagem), CONVIDADO
(participante) e ESTRANHO (nada a ver com a viagem).

Mesmo molde de `test_core_api.py` (SQLite em `tmp_path`, uma sessão por
requisição, `get_current_user_id` trocado), com `PRAGMA foreign_keys=ON`
como em `test_excluir_conta_fatura.py`: o `ON DELETE CASCADE` dos
participantes e o `SET NULL` de `gastos_dia.criado_por` são do banco, e sem
o pragma o SQLite os ignoraria.
"""

import importlib
import importlib.util
import sys
from contextlib import contextmanager
from datetime import date, datetime, time, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import Session, sessionmaker

DONO = "user-dono"
CONVIDADO = "user-convidado"
ESTRANHO = "user-estranho"

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64


# ------------------------------------------------------------------ ambiente


class _Ambiente:
    def __init__(self, app, engine):
        self.app = app
        self.engine = engine

    def como(self, user_id: str) -> TestClient:
        from dependencies import get_current_user_id

        self.app.dependency_overrides[get_current_user_id] = lambda: user_id
        return TestClient(self.app)

    def sessao(self) -> Session:
        return Session(self.engine)


@pytest.fixture
def ambiente(monkeypatch, tmp_path):
    from database import Base, get_db
    import limiter as limiter_module
    import models
    from services import storage_service

    monkeypatch.setenv("SECRET_KEY", "access-secret-com-pelo-menos-32-chars!!")
    monkeypatch.setenv(
        "REFRESH_TOKEN_SECRET_KEY", "refresh-secret-com-pelo-menos-32-chars!"
    )
    monkeypatch.delenv("OPEN_FINANCE_ENABLED", raising=False)
    monkeypatch.delenv("BILLING_ENFORCEMENT", raising=False)
    monkeypatch.setenv("EMAIL_RELATORIO_ENABLED", "true")
    monkeypatch.setenv("EMAIL_REMETENTE", "SoftSpend <nao-responda@example.com>")
    sys.modules.pop("main", None)
    app = importlib.import_module("main").app
    monkeypatch.setattr(limiter_module.limiter, "enabled", False)

    engine = create_engine(f"sqlite:///{tmp_path}/compartilhada.db")

    @event.listens_for(engine, "connect")
    def _liga_foreign_keys(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(engine)
    with Session(engine) as session:
        for user_id in (DONO, CONVIDADO, ESTRANHO):
            session.add(
                models.User(
                    id=user_id,
                    nome=user_id,
                    username=user_id.replace("-", "_"),
                    email=f"{user_id}@example.com",
                    senha_hash="hash",
                )
            )
        session.commit()

    fabrica = sessionmaker(bind=engine)

    def override_db():
        db = fabrica()
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db

    # Bucket falso: registra para qual pasta (dono) a nota iria.
    enviados = []

    def _salvar(user_id, gasto_id, conteudo, content_type):
        key = f"comprovantes/{user_id}/{gasto_id}-{len(enviados)}.jpg"
        enviados.append((user_id, gasto_id, key))
        return key

    monkeypatch.setattr(storage_service, "esta_configurado", lambda: True)
    monkeypatch.setattr(storage_service, "salvar_comprovante", _salvar)
    monkeypatch.setattr(storage_service, "remover_comprovantes", lambda keys: None)

    env = _Ambiente(app, engine)
    env.enviados = enviados
    try:
        yield env
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


# ------------------------------------------------------------------- helpers


def _ciclo_payload(**kwargs):
    payload = {
        "client_id": "viagem-1",
        "valor_total": "700.00",
        "periodo": "01/11/2026 a 07/11/2026",
        "diaria": "100.00",
        "titulo": "Viagem em dupla",
    }
    payload.update(kwargs)
    return payload


def _gasto_payload(client_id, valor, **kwargs):
    payload = {
        "client_id": client_id,
        "titulo": "Almoço",
        "valor": valor,
        "categoria": "ALIMENTACAO",
    }
    payload.update(kwargs)
    return payload


def _assert_contrato_membros(corpo: dict):
    """`CicloResponse` nunca expõe `participantes`; a lista é `membros`."""
    assert "participantes" not in corpo
    assert "membros" in corpo


def _viagem(ambiente, user_id=DONO, client_id="viagem-1") -> dict:
    """Viagem de dois dias com um gasto de 30 no primeiro, lançada por `user_id`."""
    client = ambiente.como(user_id)
    ciclo = client.post("/ciclos", json=_ciclo_payload(client_id=client_id)).json()
    dias = client.post(
        f"/ciclos/{ciclo['id']}/dias/lote",
        json=[
            {"client_id": f"{client_id}-d1", "data": "2026-11-01T03:00:00Z"},
            {"client_id": f"{client_id}-d2", "data": "2026-11-02T03:00:00Z"},
        ],
    ).json()
    gasto = client.post(
        f"/dias/{dias[0]['id']}/gastos", json=_gasto_payload(f"{client_id}-g1", "30.00")
    ).json()
    return {"ciclo": ciclo["id"], "d1": dias[0]["id"], "d2": dias[1]["id"], "gasto": gasto["id"]}


def _participar(ambiente, ciclo_id, user_id=CONVIDADO):
    import models

    with ambiente.sessao() as s:
        s.add(models.CicloParticipante(ciclo_id=ciclo_id, user_id=user_id))
        s.commit()


def _sair(ambiente, ciclo_id, user_id=CONVIDADO):
    import models

    with ambiente.sessao() as s:
        s.query(models.CicloParticipante).filter_by(
            ciclo_id=ciclo_id, user_id=user_id
        ).delete()
        s.commit()


def _totais(ambiente, v) -> tuple:
    import models

    with ambiente.sessao() as s:
        ciclo = s.get(models.Ciclo, v["ciclo"])
        return (
            ciclo.gasto_total,
            s.get(models.Dia, v["d1"]).saldo,
            s.get(models.Dia, v["d2"]).saldo,
        )


def _gasto_no_banco(ambiente, gasto_id):
    import models

    with ambiente.sessao() as s:
        return s.get(models.Gasto, gasto_id)


def _ler_previa_csv(client, ciclo_id, valor):
    csv = f"Data;Descrição;Valor\n01/11/2026;Almoço;{valor}\n"
    return client.post(
        "/api/faturas/ler",
        files={"arquivo": ("fatura.csv", csv.encode("utf-8"), "text/csv")},
        data={"ciclo_id": str(ciclo_id)},
    )


def _transacao_fatura(ambiente, user_id, transaction_id, valor):
    import models

    with ambiente.sessao() as s:
        cartao = models.CreditCardAccount(
            user_id=user_id,
            origem="FATURA",
            account_id=f"cartao:{transaction_id}",
        )
        s.add(cartao)
        s.flush()
        transacao = models.CreditCardTransaction(
            cartao_id=cartao.id,
            user_id=user_id,
            transaction_id=transaction_id,
            description="Almoço",
            merchant_name="Almoço",
            amount=Decimal(str(valor)),
            date=datetime.combine(
                date(2026, 11, 1), time.min, tzinfo=timezone.utc
            ),
            type="DEBIT",
        )
        s.add(transacao)
        s.flush()
        transacao_id = transacao.id
        s.commit()
        return transacao_id


def _vinculo(ambiente, gasto_id):
    import models

    with ambiente.sessao() as s:
        match = (
            s.query(models.ExpenseTransactionMatch)
            .filter_by(gasto_id=gasto_id)
            .one_or_none()
        )
        if match is None:
            return None
        return match.id, match.cartao_transacao_id, match.status


@pytest.fixture
def compartilhada(ambiente):
    v = _viagem(ambiente)
    _participar(ambiente, v["ciclo"])
    return v


# ----------------------------------------------------- contrato da resposta


def test_resposta_da_viagem_tem_membros_e_nunca_participantes(ambiente, compartilhada):
    v = compartilhada
    dono = ambiente.como(DONO)

    criada = dono.post("/ciclos", json=_ciclo_payload(client_id="contrato-membros"))
    assert criada.status_code == 200, criada.text
    _assert_contrato_membros(criada.json())
    assert [m["id"] for m in criada.json()["membros"]] == [DONO]

    editada = dono.put(
        f"/ciclos/{v['ciclo']}", json=_ciclo_payload(diaria="150.00")
    )
    assert editada.status_code == 200, editada.text
    lida = dono.get(f"/ciclos/{v['ciclo']}")
    assert lida.status_code == 200, lida.text

    for corpo in (editada.json(), lida.json()):
        _assert_contrato_membros(corpo)
        assert [(m["id"], m["papel"]) for m in corpo["membros"]] == [
            (DONO, "dono"),
            (CONVIDADO, "convidado"),
        ]


# ---------------------------------------------------------- função de papel


def test_papel_dono_convidado_e_nada(ambiente, compartilhada):
    from services import acesso_ciclo

    with ambiente.sessao() as s:
        assert acesso_ciclo.papel(s, compartilhada["ciclo"], DONO) == acesso_ciclo.DONO
        assert (
            acesso_ciclo.papel(s, compartilhada["ciclo"], CONVIDADO)
            == acesso_ciclo.CONVIDADO
        )
        assert acesso_ciclo.papel(s, compartilhada["ciclo"], ESTRANHO) is None
        assert acesso_ciclo.papel(s, 999999, DONO) is None


def test_participante_de_outra_viagem_nao_ganha_acesso_a_esta(ambiente):
    """A participação vale só para a viagem da linha, não para as do dono."""
    v1 = _viagem(ambiente, client_id="viagem-1")
    v2 = _viagem(ambiente, client_id="viagem-2")
    _participar(ambiente, v1["ciclo"])

    convidado = ambiente.como(CONVIDADO)
    assert convidado.get(f"/ciclos/{v1['ciclo']}").status_code == 200
    assert convidado.get(f"/ciclos/{v2['ciclo']}").status_code == 404
    assert convidado.get(f"/gastos/{v2['gasto']}").status_code == 404


# ------------------------------------------------ o que o convidado pode fazer


def test_convidado_le_lanca_edita_move_anexa_exporta_e_apaga(ambiente, compartilhada):
    v = compartilhada
    convidado = ambiente.como(CONVIDADO)

    # Lê a viagem e os dias (com o gasto do dono).
    lida = convidado.get(f"/ciclos/{v['ciclo']}")
    assert lida.status_code == 200
    assert {d["id"] for d in lida.json()["dias"]} == {v["d1"], v["d2"]}
    dias = convidado.get(f"/ciclos/{v['ciclo']}/dias")
    assert dias.status_code == 200
    assert [g["id"] for d in dias.json() for g in d["gastos"]] == [v["gasto"]]

    # Lança um gasto: `criado_por` é ele.
    resposta = convidado.post(
        f"/dias/{v['d1']}/gastos", json=_gasto_payload("do-convidado", "20.00")
    )
    assert resposta.status_code == 200, resposta.text
    proprio = resposta.json()["id"]
    assert _gasto_no_banco(ambiente, proprio).criado_por == CONVIDADO
    assert _gasto_no_banco(ambiente, v["gasto"]).criado_por == DONO
    assert _totais(ambiente, v) == (Decimal("50.00"), Decimal("50.00"), Decimal("100.00"))

    # Edita o próprio.
    resposta = convidado.put(
        f"/gastos/{proprio}", json=_gasto_payload("do-convidado", "25.00")
    )
    assert resposta.status_code == 200, resposta.text
    assert _totais(ambiente, v) == (Decimal("55.00"), Decimal("45.00"), Decimal("100.00"))

    # Edita e move o do dono; quem lançou continua o dono.
    resposta = convidado.put(
        f"/gastos/{v['gasto']}",
        json=_gasto_payload("x", "35.00", dia_id=v["d2"]),
    )
    assert resposta.status_code == 200, resposta.text
    gasto_dono = _gasto_no_banco(ambiente, v["gasto"])
    assert (gasto_dono.dia_id, gasto_dono.criado_por) == (v["d2"], DONO)
    assert _totais(ambiente, v) == (Decimal("60.00"), Decimal("75.00"), Decimal("65.00"))

    # Anexa nota no gasto do dono: vai para a pasta do dono (é da viagem).
    resposta = convidado.post(
        f"/gastos/{v['gasto']}/comprovante",
        files={"imagem": ("nota.jpg", JPEG, "image/jpeg")},
    )
    assert resposta.status_code == 200, resposta.text
    assert resposta.json()["tem_comprovante"] is True
    assert [(u, g) for u, g, _ in ambiente.enviados] == [(DONO, v["gasto"])]
    assert _gasto_no_banco(ambiente, v["gasto"]).comprovante_key.startswith(
        f"comprovantes/{DONO}/"
    )
    detalhe = convidado.get(f"/gastos/{v['gasto']}")
    assert detalhe.status_code == 200
    assert detalhe.json()["tem_comprovante"] is True

    # Exporta (a assinatura que conta é a dele; aqui o bloqueio está desligado).
    for formato in ("csv", "pdf"):
        resposta = convidado.get(
            f"/ciclos/{v['ciclo']}/export",
            params={"formato": formato, "comprovantes": "nenhum"},
        )
        assert resposta.status_code == 200, (formato, resposta.text)
    csv = convidado.get(
        f"/ciclos/{v['ciclo']}/export", params={"formato": "csv"}
    ).content.decode("utf-8-sig")
    assert "Almoço" in csv

    # Tira a nota.
    resposta = convidado.delete(f"/gastos/{v['gasto']}/comprovante")
    assert resposta.status_code == 200
    assert _gasto_no_banco(ambiente, v["gasto"]).comprovante_key is None

    # Apaga o próprio e o do dono: tudo volta a zero.
    assert convidado.delete(f"/gastos/{proprio}").status_code == 204
    assert convidado.delete(f"/gastos/{v['gasto']}").status_code == 204
    assert _totais(ambiente, v) == (Decimal("0.00"), Decimal("100.00"), Decimal("100.00"))


def test_convidado_envia_relatorio_por_email(ambiente, compartilhada, monkeypatch):
    """O envio é outra entrega do export, que o convidado já pode fazer."""
    from services import email_service

    v = compartilhada
    envios = []
    monkeypatch.setattr(
        email_service, "enviar_relatorio", lambda **dados: envios.append(dados)
    )

    resposta = ambiente.como(CONVIDADO).post(
        f"/ciclos/{v['ciclo']}/export/email",
        json={"email": "financeiro@example.com"},
    )

    assert resposta.status_code == 204, resposta.text
    assert len(envios) == 1
    assert envios[0]["responder_para"] == f"{CONVIDADO}@example.com"
    assert envios[0]["nome_anexo"].endswith(".pdf")


def test_dono_edita_gasto_do_convidado(ambiente, compartilhada):
    v = compartilhada
    proprio = ambiente.como(CONVIDADO).post(
        f"/dias/{v['d2']}/gastos", json=_gasto_payload("do-convidado", "10.00")
    ).json()["id"]

    dono = ambiente.como(DONO)
    resposta = dono.put(f"/gastos/{proprio}", json=_gasto_payload("x", "12.00"))
    assert resposta.status_code == 200
    assert _gasto_no_banco(ambiente, proprio).criado_por == CONVIDADO
    assert dono.delete(f"/gastos/{proprio}").status_code == 204


def test_conciliacao_usa_quem_lancou_e_nao_quem_editou(ambiente, compartilhada, monkeypatch):
    from services import open_finance_reconciliation_service

    v = compartilhada
    contas = []
    original = open_finance_reconciliation_service.conciliar_gasto
    monkeypatch.setattr(
        open_finance_reconciliation_service,
        "conciliar_gasto",
        lambda db, g, user_id: (contas.append((g.id, user_id)), original(db, g, user_id))[1],
    )

    convidado = ambiente.como(CONVIDADO)
    proprio = convidado.post(
        f"/dias/{v['d1']}/gastos", json=_gasto_payload("do-convidado", "10.00")
    ).json()["id"]
    convidado.put(f"/gastos/{v['gasto']}", json=_gasto_payload("x", "31.00"))
    ambiente.como(DONO).put(f"/gastos/{proprio}", json=_gasto_payload("x", "11.00"))

    assert contas == [(proprio, CONVIDADO), (v["gasto"], DONO), (proprio, CONVIDADO)]


# ------------------------------------------------------ conciliação (regra 9)


def test_previa_do_dono_nao_casa_com_gasto_do_convidado(ambiente, compartilhada):
    v = compartilhada
    convidado = ambiente.como(CONVIDADO)
    convidado.post(
        f"/dias/{v['d1']}/gastos", json=_gasto_payload("do-convidado", "20.00")
    )

    resposta = _ler_previa_csv(ambiente.como(DONO), v["ciclo"], "20,00")

    assert resposta.status_code == 200, resposta.text
    compra = resposta.json()["compras"][0]
    assert compra["dentro_da_viagem"] is True
    assert compra["dia_id"] == v["d1"]
    assert compra["match"] is None


def test_previa_do_convidado_aceita_e_so_olha_os_gastos_dele(ambiente, compartilhada):
    v = compartilhada
    convidado = ambiente.como(CONVIDADO)

    resposta = _ler_previa_csv(convidado, v["ciclo"], "30,00")
    assert resposta.status_code == 200, resposta.text
    assert resposta.json()["compras"][0]["match"] is None

    proprio = convidado.post(
        f"/dias/{v['d1']}/gastos", json=_gasto_payload("do-convidado", "20.00")
    ).json()["id"]
    resposta = _ler_previa_csv(convidado, v["ciclo"], "20,00")

    assert resposta.status_code == 200, resposta.text
    compra = resposta.json()["compras"][0]
    assert compra["match"] == {
        "gasto_id": proprio,
        "score": 100,
        "status": "AUTO_MATCHED",
    }
    assert (
        _ler_previa_csv(ambiente.como(ESTRANHO), v["ciclo"], "20,00").status_code
        == 404
    )


def test_conciliacao_em_lote_do_dono_ignora_gasto_do_convidado(ambiente, compartilhada):
    from services import open_finance_reconciliation_service

    v = compartilhada
    proprio = ambiente.como(CONVIDADO).post(
        f"/dias/{v['d1']}/gastos", json=_gasto_payload("do-convidado", "20.00")
    ).json()["id"]
    _transacao_fatura(ambiente, DONO, "tx-dono-20", "20.00")

    with ambiente.sessao() as s:
        total = open_finance_reconciliation_service.conciliar_usuario(s, DONO)
        s.commit()

    assert total == 0
    assert _vinculo(ambiente, proprio) is None
    assert _vinculo(ambiente, v["gasto"]) is None


def test_conciliacao_em_lote_do_convidado_so_casa_gasto_dele(ambiente, compartilhada):
    from services import open_finance_reconciliation_service

    v = compartilhada
    _transacao_fatura(ambiente, CONVIDADO, "tx-convidado-30", "30.00")

    with ambiente.sessao() as s:
        assert open_finance_reconciliation_service.conciliar_usuario(s, CONVIDADO) == 0
        s.commit()
    assert _vinculo(ambiente, v["gasto"]) is None

    proprio = ambiente.como(CONVIDADO).post(
        f"/dias/{v['d1']}/gastos", json=_gasto_payload("do-convidado", "20.00")
    ).json()["id"]
    transacao20 = _transacao_fatura(ambiente, CONVIDADO, "tx-convidado-20", "20.00")

    with ambiente.sessao() as s:
        total = open_finance_reconciliation_service.conciliar_usuario(s, CONVIDADO)
        s.commit()

    assert total == 1
    match = _vinculo(ambiente, proprio)
    assert match is not None
    assert match[1:] == (transacao20, "AUTO_MATCHED")


def test_gasto_editado_pelo_outro_concilia_com_quem_lancou(ambiente, compartilhada):
    v = compartilhada
    convidado = ambiente.como(CONVIDADO)
    proprio = convidado.post(
        f"/dias/{v['d1']}/gastos", json=_gasto_payload("do-convidado", "20.00")
    ).json()["id"]
    tx_dono_30 = _transacao_fatura(ambiente, DONO, "tx-dono-30", "30.00")
    _transacao_fatura(ambiente, CONVIDADO, "tx-convidado-30", "30.00")
    _transacao_fatura(ambiente, DONO, "tx-dono-20", "20.00")
    tx_convidado_20 = _transacao_fatura(ambiente, CONVIDADO, "tx-convidado-20", "20.00")

    resposta = convidado.put(
        f"/gastos/{v['gasto']}", json=_gasto_payload("edicao", "30.00")
    )
    assert resposta.status_code == 200, resposta.text
    match = _vinculo(ambiente, v["gasto"])
    assert match is not None
    assert match[1:] == (tx_dono_30, "AUTO_MATCHED")

    resposta = ambiente.como(DONO).put(
        f"/gastos/{proprio}", json=_gasto_payload("edicao", "20.00")
    )
    assert resposta.status_code == 200, resposta.text
    match = _vinculo(ambiente, proprio)
    assert match is not None
    assert match[1:] == (tx_convidado_20, "AUTO_MATCHED")


def test_gasto_antigo_sem_criado_por_concilia_como_do_dono(ambiente, compartilhada):
    import models
    from services import open_finance_reconciliation_service

    v = compartilhada
    with ambiente.sessao() as s:
        s.get(models.Gasto, v["gasto"]).criado_por = None
        s.commit()

    resposta = _ler_previa_csv(ambiente.como(DONO), v["ciclo"], "30,00")
    assert resposta.status_code == 200, resposta.text
    assert resposta.json()["compras"][0]["match"]["gasto_id"] == v["gasto"]

    tx_dono = _transacao_fatura(ambiente, DONO, "tx-dono-antigo", "30.00")
    _transacao_fatura(ambiente, CONVIDADO, "tx-convidado-antigo", "30.00")
    with ambiente.sessao() as s:
        total = open_finance_reconciliation_service.conciliar_usuario(s, DONO)
        s.commit()

    assert total == 1
    match = _vinculo(ambiente, v["gasto"])
    assert match is not None
    assert match[1:] == (tx_dono, "AUTO_MATCHED")


def test_confirmar_e_apagar_vinculo_e_so_do_dono_da_transacao(ambiente, compartilhada):
    import models

    v = compartilhada
    proprio = ambiente.como(CONVIDADO).post(
        f"/dias/{v['d1']}/gastos", json=_gasto_payload("do-convidado", "20.00")
    ).json()["id"]
    tx_dono = _transacao_fatura(ambiente, DONO, "tx-match-dono", "30.00")
    tx_convidado = _transacao_fatura(ambiente, CONVIDADO, "tx-match-convidado", "20.00")
    with ambiente.sessao() as s:
        match_dono = models.ExpenseTransactionMatch(
            gasto_id=v["gasto"],
            cartao_transacao_id=tx_dono,
            status="REVIEW",
            score=70,
            method="RULES",
        )
        match_convidado = models.ExpenseTransactionMatch(
            gasto_id=proprio,
            cartao_transacao_id=tx_convidado,
            status="REVIEW",
            score=70,
            method="RULES",
        )
        s.add_all([match_dono, match_convidado])
        s.flush()
        id_dono = match_dono.id
        id_convidado = match_convidado.id
        s.commit()

    assert ambiente.como(CONVIDADO).post(
        f"/api/faturas/matches/{id_dono}/confirm"
    ).status_code == 404
    assert ambiente.como(CONVIDADO).delete(
        f"/api/faturas/matches/{id_dono}"
    ).status_code == 404
    assert ambiente.como(DONO).post(
        f"/api/faturas/matches/{id_convidado}/confirm"
    ).status_code == 404
    assert ambiente.como(DONO).delete(
        f"/api/faturas/matches/{id_convidado}"
    ).status_code == 404

    confirmar = ambiente.como(DONO).post(f"/api/faturas/matches/{id_dono}/confirm")
    assert confirmar.status_code == 200
    assert confirmar.json()["status"] == "CONFIRMED"
    assert ambiente.como(DONO).delete(
        f"/api/faturas/matches/{id_dono}"
    ).status_code == 200
    confirmar = ambiente.como(CONVIDADO).post(
        f"/api/faturas/matches/{id_convidado}/confirm"
    )
    assert confirmar.status_code == 200
    assert confirmar.json()["status"] == "CONFIRMED"
    assert ambiente.como(CONVIDADO).delete(
        f"/api/faturas/matches/{id_convidado}"
    ).status_code == 200

    with ambiente.sessao() as s:
        assert s.query(models.ExpenseTransactionMatch).count() == 0


# ------------------------------------------------ o que só o dono pode fazer


@pytest.mark.parametrize(
    "metodo, caminho, corpo",
    [
        ("PUT", "/ciclos/{ciclo}", _ciclo_payload(diaria="200.00")),
        ("DELETE", "/ciclos/{ciclo}", None),
        ("POST", "/ciclos/{ciclo}/dias", {"client_id": "novo", "data": "2026-11-03T03:00:00Z"}),
        (
            "POST",
            "/ciclos/{ciclo}/dias/lote",
            [{"client_id": "novo", "data": "2026-11-03T03:00:00Z"}],
        ),
        ("DELETE", "/dias/{d1}", None),
    ],
)
def test_convidado_recebe_403_no_que_e_so_do_dono(
    ambiente, compartilhada, metodo, caminho, corpo
):
    import models

    v = compartilhada
    antes = _totais(ambiente, v)

    resposta = ambiente.como(CONVIDADO).request(
        metodo, caminho.format(**v), json=corpo
    )

    assert resposta.status_code == 403, resposta.text
    assert resposta.json()["error"] == "Só quem criou a viagem pode fazer isso"
    assert _totais(ambiente, v) == antes
    with ambiente.sessao() as s:
        ciclo = s.get(models.Ciclo, v["ciclo"])
        assert ciclo.diaria == Decimal("100.00")
        assert s.query(models.Dia).filter_by(ciclo_id=v["ciclo"]).count() == 2


# ------------------------------------------------- terceira conta: sempre 404

# Toda rota de viagem, dia, gasto e comprovante. `test_lista_cobre_todas_as_rotas`
# garante que uma rota nova nessas famílias entra aqui.
ROTAS = [
    ("GET", "/ciclos/{ciclo_id}", None, "ciclo"),
    ("PUT", "/ciclos/{ciclo_id}", _ciclo_payload(diaria="1.00"), "ciclo"),
    ("DELETE", "/ciclos/{ciclo_id}", None, "ciclo"),
    ("GET", "/ciclos/{ciclo_id}/export?formato=pdf", None, "ciclo"),
    ("GET", "/ciclos/{ciclo_id}/export?formato=csv", None, "ciclo"),
    ("GET", "/ciclos/{ciclo_id}/export?formato=zip", None, "ciclo"),
    ("POST", "/ciclos/{ciclo_id}/export/email", {"email": "financeiro@example.com"}, "ciclo"),
    ("GET", "/ciclos/{ciclo_id}/dias", None, "ciclo"),
    ("POST", "/ciclos/{ciclo_id}/dias", {"client_id": "x", "data": "2026-11-05T03:00:00Z"}, "ciclo"),
    ("POST", "/ciclos/{ciclo_id}/dias/lote", [{"client_id": "x", "data": "2026-11-05T03:00:00Z"}], "ciclo"),
    ("DELETE", "/dias/{dia_id}", None, "dia"),
    ("POST", "/dias/{dia_id}/gastos", _gasto_payload("x", "1.00"), "dia"),
    ("GET", "/gastos/{gasto_id}", None, "gasto"),
    ("PUT", "/gastos/{gasto_id}", _gasto_payload("x", "1.00"), "gasto"),
    ("DELETE", "/gastos/{gasto_id}", None, "gasto"),
    ("POST", "/gastos/{gasto_id}/comprovante", "arquivo", "gasto"),
    ("DELETE", "/gastos/{gasto_id}/comprovante", None, "gasto"),
    # Convite e participantes (§8): quem é de fora também recebe 404.
    ("POST", "/ciclos/{ciclo_id}/convites", None, "ciclo"),
    ("DELETE", "/ciclos/{ciclo_id}/convites", None, "ciclo"),
    ("GET", "/ciclos/{ciclo_id}/participantes", None, "ciclo"),
    ("DELETE", "/ciclos/{ciclo_id}/participantes/{participante_id}", None, "ciclo"),
]


def _chamar(client, metodo, caminho, corpo, ids):
    url = caminho.format(**ids)
    if corpo == "arquivo":
        return client.request(
            metodo, url, files={"imagem": ("nota.jpg", JPEG, "image/jpeg")}
        )
    return client.request(metodo, url, json=corpo)


def test_lista_cobre_todas_as_rotas(ambiente):
    familias = ("/ciclos/{ciclo_id}", "/dias/{dia_id}", "/gastos/{gasto_id}")
    no_app = {
        (metodo, rota.path)
        for rota in ambiente.app.routes
        if getattr(rota, "path", "").startswith(familias)
        for metodo in getattr(rota, "methods", ()) or ()
        if metodo not in ("HEAD", "OPTIONS")
    }
    na_lista = {(m, c.split("?")[0]) for m, c, _, _ in ROTAS}
    assert no_app == na_lista


@pytest.mark.parametrize(
    "metodo, caminho, corpo, alvo", ROTAS, ids=[f"{m} {c}" for m, c, _, _ in ROTAS]
)
def test_terceira_conta_recebe_404_igual_a_inexistente(
    ambiente, compartilhada, metodo, caminho, corpo, alvo
):
    import models

    v = compartilhada
    # O gasto tem nota, para o DELETE do comprovante ter o que apagar.
    with ambiente.sessao() as s:
        s.get(models.Gasto, v["gasto"]).comprovante_key = f"comprovantes/{DONO}/nota.jpg"
        s.commit()
    antes = _totais(ambiente, v)

    estranho = ambiente.como(ESTRANHO)
    resposta = _chamar(
        estranho, metodo, caminho, corpo,
        {
            "ciclo_id": v["ciclo"], "dia_id": v["d1"], "gasto_id": v["gasto"],
            "participante_id": CONVIDADO,
        },
    )
    inexistente = _chamar(
        estranho, metodo, caminho, corpo,
        {
            "ciclo_id": 999999, "dia_id": 999999, "gasto_id": 999999,
            "participante_id": CONVIDADO,
        },
    )

    assert resposta.status_code == 404, resposta.text
    # Mesma resposta de um id que não existe: não revela que a viagem existe.
    assert resposta.json()["error"] == inexistente.json()["error"]
    assert _totais(ambiente, v) == antes
    assert ambiente.enviados == []
    with ambiente.sessao() as s:
        gasto = s.get(models.Gasto, v["gasto"])
        assert gasto is not None
        assert gasto.comprovante_key == f"comprovantes/{DONO}/nota.jpg"
        assert s.query(models.Dia).filter_by(ciclo_id=v["ciclo"]).count() == 2
        assert s.query(models.CicloConvite).count() == 0
        assert s.query(models.CicloParticipante).filter_by(ciclo_id=v["ciclo"]).count() == 1


def test_terceira_conta_nao_move_gasto_proprio_para_dia_da_viagem(ambiente, compartilhada):
    v = compartilhada
    dele = _viagem(ambiente, ESTRANHO, client_id="viagem-estranho")
    estranho = ambiente.como(ESTRANHO)

    resposta = estranho.put(
        f"/gastos/{dele['gasto']}", json=_gasto_payload("x", "30.00", dia_id=v["d1"])
    )

    assert resposta.status_code == 404
    assert resposta.json()["error"] == "Dia não encontrado"
    assert _gasto_no_banco(ambiente, dele["gasto"]).dia_id == dele["d1"]


def test_convidado_nao_move_gasto_para_outra_viagem_acessivel(ambiente, compartilhada):
    """Entre viagens que ele acessa, a regra de sempre: 400."""
    v = compartilhada
    dele = _viagem(ambiente, CONVIDADO, client_id="viagem-convidado")

    resposta = ambiente.como(CONVIDADO).put(
        f"/gastos/{dele['gasto']}", json=_gasto_payload("x", "30.00", dia_id=v["d1"])
    )

    assert resposta.status_code == 400


# ------------------------------------------- participante removido (regra 10)


def test_participante_removido_perde_o_acesso_no_pedido_seguinte(ambiente, compartilhada):
    v = compartilhada
    convidado = ambiente.como(CONVIDADO)
    proprio = convidado.post(
        f"/dias/{v['d1']}/gastos", json=_gasto_payload("do-convidado", "10.00")
    ).json()["id"]
    assert convidado.get(f"/ciclos/{v['ciclo']}").status_code == 200

    _sair(ambiente, v["ciclo"])

    assert convidado.get(f"/ciclos/{v['ciclo']}").status_code == 404
    assert convidado.get(f"/gastos/{proprio}").status_code == 404
    assert convidado.put(
        f"/gastos/{proprio}", json=_gasto_payload("x", "1.00")
    ).status_code == 404
    assert convidado.post(
        f"/dias/{v['d1']}/gastos", json=_gasto_payload("outro", "1.00")
    ).status_code == 404
    # O gasto que ele lançou fica na viagem.
    assert _gasto_no_banco(ambiente, proprio).criado_por == CONVIDADO
    assert ambiente.como(DONO).get(f"/gastos/{proprio}").status_code == 200


def test_acesso_que_cai_entre_a_conferencia_e_a_trava_responde_404(
    ambiente, compartilhada, monkeypatch
):
    """Removido depois da conferência sem trava: a trava (que filtra pelo
    acesso) não acha a viagem e nada é gravado."""
    from repositories import ciclo_repository

    v = compartilhada
    original = ciclo_repository.get_user_ciclo_by_id

    def removido_no_meio(db, ciclo_id, user_id, *args, **kwargs):
        if kwargs.get("para_atualizar"):
            _sair(ambiente, ciclo_id)
        return original(db, ciclo_id, user_id, *args, **kwargs)

    monkeypatch.setattr(ciclo_repository, "get_user_ciclo_by_id", removido_no_meio)
    antes = _totais(ambiente, v)

    convidado = ambiente.como(CONVIDADO)
    assert convidado.post(
        f"/dias/{v['d1']}/gastos", json=_gasto_payload("x", "5.00")
    ).status_code == 404
    _participar(ambiente, v["ciclo"])
    assert convidado.put(
        f"/gastos/{v['gasto']}", json=_gasto_payload("x", "5.00")
    ).status_code == 404
    assert _totais(ambiente, v) == antes


# ------------------------------------------------- travas e corrida (regra 11)


def _espiar_travas(monkeypatch) -> list:
    from repositories import ciclo_repository, dia_repository, gasto_repository

    get_ciclo = ciclo_repository.get_user_ciclo_by_id
    find_dia = dia_repository.find_dia
    find_gasto = gasto_repository.find_gasto_for_update
    travas = []

    def espia_ciclo(db, ciclo_id, *args, **kwargs):
        if kwargs.get("para_atualizar"):
            travas.append(("ciclo", ciclo_id))
        return get_ciclo(db, ciclo_id, *args, **kwargs)

    def espia_dia(db, dia_id, *args, **kwargs):
        if kwargs.get("para_atualizar"):
            travas.append(("dia", dia_id))
        return find_dia(db, dia_id, *args, **kwargs)

    def espia_gasto(db, gasto_id):
        travas.append(("gasto", gasto_id))
        return find_gasto(db, gasto_id)

    monkeypatch.setattr(ciclo_repository, "get_user_ciclo_by_id", espia_ciclo)
    monkeypatch.setattr(dia_repository, "find_dia", espia_dia)
    monkeypatch.setattr(gasto_repository, "find_gasto_for_update", espia_gasto)
    return travas


def test_convidado_trava_na_ordem_viagem_dia_gasto(ambiente, compartilhada, monkeypatch):
    v = compartilhada
    travas = _espiar_travas(monkeypatch)
    convidado = ambiente.como(CONVIDADO)

    novo = convidado.post(
        f"/dias/{v['d2']}/gastos", json=_gasto_payload("do-convidado", "10.00")
    ).json()["id"]
    assert travas == [("ciclo", v["ciclo"]), ("dia", v["d2"])]

    travas.clear()
    convidado.put(f"/gastos/{v['gasto']}", json=_gasto_payload("x", "30.00", dia_id=v["d2"]))
    assert travas == [
        ("ciclo", v["ciclo"]),
        ("dia", v["d1"]),
        ("dia", v["d2"]),
        ("gasto", v["gasto"]),
    ]

    travas.clear()
    convidado.delete(f"/gastos/{novo}")
    assert travas == [("ciclo", v["ciclo"]), ("dia", v["d2"]), ("gasto", novo)]


@pytest.mark.parametrize("primeiro, segundo", [(DONO, CONVIDADO), (CONVIDADO, DONO)])
def test_dois_gastos_ao_mesmo_tempo_um_de_cada_conta(
    ambiente, compartilhada, monkeypatch, primeiro, segundo
):
    """Molde de `test_client_id_corrida.py`/`test_remover_dia_corrida.py`.

    O pedido de `primeiro` já leu o dia (saldo 70) quando o de `segundo`
    grava e faz commit por outra sessão. Os incrementos relativos no banco
    deixam saldo e total com os dois gastos, sem um apagar o outro.
    """
    from dtos.gasto import GastoRequest
    from repositories import dia_repository
    from services import gasto_service

    v = compartilhada
    original = dia_repository.find_dia
    corrida = {"feita": False}

    def com_corrida(db, dia_id, *args, **kwargs):
        dia = original(db, dia_id, *args, **kwargs)
        if kwargs.get("para_atualizar") and not corrida["feita"]:
            corrida["feita"] = True
            assert dia.saldo == Decimal("70.00")
            with ambiente.sessao() as outra:
                gasto_service.criar_gasto(
                    outra,
                    v["d1"],
                    GastoRequest(**_gasto_payload(f"de-{segundo}", "40.00")),
                    segundo,
                )
                outra.commit()
        return dia

    monkeypatch.setattr(dia_repository, "find_dia", com_corrida)

    resposta = ambiente.como(primeiro).post(
        f"/dias/{v['d1']}/gastos", json=_gasto_payload(f"de-{primeiro}", "25.00")
    )

    assert resposta.status_code == 200, resposta.text
    assert corrida["feita"]
    # 30 do dono antes + 25 + 40.
    assert _totais(ambiente, v) == (Decimal("95.00"), Decimal("5.00"), Decimal("100.00"))
    import models

    with ambiente.sessao() as s:
        quem = {
            g.client_id: g.criado_por
            for g in s.query(models.Gasto).filter_by(dia_id=v["d1"])
        }
    assert quem == {"viagem-1-g1": DONO, f"de-{primeiro}": primeiro, f"de-{segundo}": segundo}


# ---------------------------------------------- apagar conta (regras 1 e 10)


def test_apagar_conta_do_convidado_mantem_os_gastos_sem_criado_por(ambiente, compartilhada):
    import models

    v = compartilhada
    proprio = ambiente.como(CONVIDADO).post(
        f"/dias/{v['d1']}/gastos", json=_gasto_payload("do-convidado", "20.00")
    ).json()["id"]
    antes = _totais(ambiente, v)

    assert ambiente.como(CONVIDADO).delete("/auth/conta").status_code == 204

    with ambiente.sessao() as s:
        assert s.execute(text("PRAGMA foreign_keys")).scalar() == 1
        assert s.get(models.User, CONVIDADO) is None
        assert s.query(models.CicloParticipante).count() == 0
        gasto = s.get(models.Gasto, proprio)
        assert gasto is not None and gasto.criado_por is None
        assert s.get(models.Gasto, v["gasto"]).criado_por == DONO
    assert _totais(ambiente, v) == antes
    assert ambiente.como(DONO).get(f"/gastos/{proprio}").status_code == 200


def test_apagar_conta_do_dono_apaga_a_viagem_para_todos(ambiente, compartilhada):
    import models

    v = compartilhada
    ambiente.como(CONVIDADO).post(
        f"/dias/{v['d1']}/gastos", json=_gasto_payload("do-convidado", "20.00")
    )

    assert ambiente.como(DONO).delete("/auth/conta").status_code == 204

    with ambiente.sessao() as s:
        assert s.get(models.User, DONO) is None
        assert s.get(models.User, CONVIDADO) is not None
        for modelo in (models.Ciclo, models.Dia, models.Gasto, models.CicloParticipante):
            assert s.query(modelo).count() == 0, modelo.__tablename__
    assert ambiente.como(CONVIDADO).get(f"/ciclos/{v['ciclo']}").status_code == 404


def test_dono_apaga_a_viagem_e_os_participantes_vao_junto(ambiente, compartilhada):
    import models

    v = compartilhada
    assert ambiente.como(DONO).delete(f"/ciclos/{v['ciclo']}").status_code == 204
    with ambiente.sessao() as s:
        assert s.query(models.CicloParticipante).count() == 0
    assert ambiente.como(CONVIDADO).get(f"/ciclos/{v['ciclo']}").status_code == 404


def _foto_antiga_da_participacao(monkeypatch):
    """Imita o MySQL quando a remoção entra enquanto o pedido espera a trava.

    No REPEATABLE READ, o `papel` (sem trava) e o `EXISTS` de
    `condicao_acesso` (o `FOR UPDATE` de fora não vale para ele) leem a foto
    de antes da remoção: o convidado ainda parece participante. Só a
    releitura com trava (`participante_repository.participa(...,
    para_atualizar=True)`) vê o banco de agora. O caso real, com dois
    pedidos, está em `test_travas_mysql_viagem_compartilhada.py`.
    """
    import models
    from services import acesso_ciclo

    monkeypatch.setattr(
        acesso_ciclo,
        "papel",
        lambda db, ciclo_id, user_id: (
            acesso_ciclo.DONO if user_id == DONO else acesso_ciclo.CONVIDADO
        ),
    )
    monkeypatch.setattr(
        acesso_ciclo, "condicao_acesso", lambda user_id: models.Ciclo.id.isnot(None)
    )


def test_convidado_removido_antes_da_trava_nao_lanca_nem_edita(
    ambiente, compartilhada, monkeypatch
):
    v = compartilhada
    convidado = ambiente.como(CONVIDADO)
    gasto = convidado.post(
        f"/dias/{v['d1']}/gastos", json=_gasto_payload("g-convidado", "10.00")
    ).json()
    antes = _totais(ambiente, v)
    _sair(ambiente, v["ciclo"])
    _foto_antiga_da_participacao(monkeypatch)

    lancar = convidado.post(
        f"/dias/{v['d1']}/gastos", json=_gasto_payload("g-depois", "20.00")
    )
    editar = convidado.put(
        f"/gastos/{gasto['id']}", json=_gasto_payload("g-convidado", "45.00")
    )

    assert lancar.status_code == 404, lancar.text
    assert editar.status_code == 404, editar.text
    assert _totais(ambiente, v) == antes
    assert _gasto_no_banco(ambiente, gasto["id"]).valor == Decimal("10.00")
    # O dono segue sem a releitura (não é participante) e lança normalmente.
    dono = ambiente.como(DONO).post(
        f"/dias/{v['d1']}/gastos", json=_gasto_payload("g-dono", "5.00")
    )
    assert dono.status_code == 200, dono.text


# ------------------------------------------------------- resumo (regra 7)


@contextmanager
def _medir_selects(engine):
    selects = []

    def contar(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            selects.append(statement)

    event.listen(engine, "before_cursor_execute", contar)
    try:
        yield selects
    finally:
        event.remove(engine, "before_cursor_execute", contar)


def test_resumo_sem_parametro_nao_mudou_e_nao_ganhou_consulta(ambiente):
    v = _viagem(ambiente)
    dono = ambiente.como(DONO)

    with _medir_selects(ambiente.engine) as antes_selects:
        antes = dono.get("/usuario/ciclos/resumo")
    _participar(ambiente, v["ciclo"])
    with _medir_selects(ambiente.engine) as depois_selects:
        depois = dono.get("/usuario/ciclos/resumo")

    assert antes.status_code == depois.status_code == 200
    assert depois.json() == antes.json()
    assert [c["id"] for c in depois.json()] == [v["ciclo"]]
    assert len(depois_selects) == len(antes_selects)
    assert not any("ciclo_participantes" in s for s in depois_selects)

    # O convidado não recebe a viagem compartilhada no resumo de sempre.
    convidado = ambiente.como(CONVIDADO)
    assert convidado.get("/usuario/ciclos/resumo").json() == []


# ------------------------------------------------------------- migration


_VERSOES = Path(__file__).resolve().parents[1] / "alembic" / "versions"
_ARQUIVO = "f4b8d2a6c0e3_viagem_compartilhada_base.py"


def _executar(engine, funcao: str):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    spec = importlib.util.spec_from_file_location(_ARQUIVO[:-3], _VERSOES / _ARQUIVO)
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    with engine.connect() as conexao:
        contexto = MigrationContext.configure(conexao)
        with Operations.context(contexto):
            getattr(modulo, funcao)()
        conexao.commit()
    return modulo


def _sql_mysql(funcao: str) -> str:
    import io

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    spec = importlib.util.spec_from_file_location(_ARQUIVO[:-3], _VERSOES / _ARQUIVO)
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    buffer = io.StringIO()
    contexto = MigrationContext.configure(
        dialect_name="mysql", opts={"as_sql": True, "output_buffer": buffer}
    )
    with Operations.context(contexto):
        getattr(modulo, funcao)()
    return buffer.getvalue()


def test_migration_gera_sql_mysql_nos_dois_sentidos():
    """O ramo MySQL (o que roda na produção), renderizado offline.

    A FK entra depois do índice e sai antes dele: no MySQL o índice que uma
    FK usa não pode ser derrubado antes dela (1553).
    """
    sobe = _sql_mysql("upgrade")
    assert "CREATE TABLE ciclo_participantes" in sobe
    assert "FOREIGN KEY(ciclo_id) REFERENCES ciclos (id) ON DELETE CASCADE" in sobe
    assert "FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE" in sobe
    assert "CONSTRAINT uix_ciclo_participante UNIQUE (ciclo_id, user_id)" in sobe
    assert "ALTER TABLE gastos_dia ADD COLUMN criado_por VARCHAR(36)" in sobe
    assert (
        "ALTER TABLE gastos_dia ADD CONSTRAINT fk_gastos_dia_criado_por "
        "FOREIGN KEY(criado_por) REFERENCES users (id) ON DELETE SET NULL"
    ) in sobe
    assert sobe.index("CREATE INDEX ix_gastos_dia_criado_por") < sobe.index(
        "ADD CONSTRAINT fk_gastos_dia_criado_por"
    )

    desce = _sql_mysql("downgrade")
    assert desce.index("DROP FOREIGN KEY fk_gastos_dia_criado_por") < desce.index(
        "DROP INDEX ix_gastos_dia_criado_por"
    )
    assert "ALTER TABLE gastos_dia DROP COLUMN criado_por" in desce
    assert "DROP TABLE ciclo_participantes" in desce


def test_migration_desce_e_sobe_sem_perder_gastos(tmp_path):
    import models
    from database import Base

    engine = create_engine(f"sqlite:///{tmp_path}/migr.db")
    Base.metadata.create_all(engine)
    with engine.begin() as conexao:
        conexao.execute(
            text(
                "INSERT INTO users (id, nome, username, email, senha_hash) "
                "VALUES ('u', 'U', 'u', 'u@e.com', 'h')"
            )
        )
        conexao.execute(
            text("INSERT INTO ciclos (id, titulo, moeda, id_usuario) VALUES (1, 'V', 'BRL', 'u')")
        )
        conexao.execute(text("INSERT INTO dias (id, ciclo_id) VALUES (1, 1)"))
        conexao.execute(
            text(
                "INSERT INTO gastos_dia (id, dia_id, titulo, valor, criado_por, client_id) "
                "VALUES (1, 1, 'Almoço', 10, 'u', 'g1')"
            )
        )

    modulo = _executar(engine, "downgrade")
    assert modulo.down_revision == "f7a9c3e1b5d4"
    inspetor = inspect(engine)
    assert "ciclo_participantes" not in inspetor.get_table_names()
    assert "criado_por" not in {c["name"] for c in inspetor.get_columns("gastos_dia")}
    # A tabela recriada pelo batch mantém o unique do `client_id`.
    unicos = {u["name"] for u in inspetor.get_unique_constraints("gastos_dia")}
    assert "uix_gasto_client_id_dia" in unicos

    _executar(engine, "upgrade")
    inspetor = inspect(engine)
    colunas = {c["name"] for c in inspetor.get_columns("ciclo_participantes")}
    assert colunas == set(models.CicloParticipante.__table__.columns.keys())
    unicos = {u["name"] for u in inspetor.get_unique_constraints("ciclo_participantes")}
    assert "uix_ciclo_participante" in unicos
    fks = {
        (fk["referred_table"], fk["options"].get("ondelete"))
        for fk in inspetor.get_foreign_keys("ciclo_participantes")
    }
    assert fks == {("ciclos", "CASCADE"), ("users", "CASCADE")}
    fk_gasto = [
        fk for fk in inspetor.get_foreign_keys("gastos_dia")
        if fk["constrained_columns"] == ["criado_por"]
    ]
    assert [(fk["referred_table"], fk["options"].get("ondelete")) for fk in fk_gasto] == [
        ("users", "SET NULL")
    ]
    assert "ix_gastos_dia_criado_por" in {i["name"] for i in inspetor.get_indexes("gastos_dia")}
    with engine.connect() as conexao:
        assert conexao.execute(
            text("SELECT titulo, criado_por FROM gastos_dia WHERE id = 1")
        ).one() == ("Almoço", None)
    engine.dispose()
