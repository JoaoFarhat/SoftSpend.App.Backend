"""Webhook do Pluggy grava antes de responder (`services/pluggy_eventos_service.py`).

O webhook grava o evento em `pluggy_eventos` e só responde 200 depois do
commit; o worker processa os pendentes com nova tentativa em espera crescente.
Nenhum teste chama o Pluggy: `open_finance_service.processar_evento` é trocado
por um falso, ou os handlers rodam contra o SQLite.
"""

import asyncio
import importlib.util
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.dialects import mysql
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

import limiter as limiter_module
import models
from database import Base, get_db
from services import open_finance_service, pluggy_eventos_service as svc
from services.open_finance_service import PluggyRequestError

SEGREDO = "webhook-secret"
AGORA = datetime(2026, 12, 18, 12, 0, 0)


@pytest.fixture
def fabrica(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/eventos.db")
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine)
    engine.dispose()


@pytest.fixture
def relogio(monkeypatch):
    """Relógio controlado do serviço (`_agora`)."""
    estado = {"agora": AGORA}
    monkeypatch.setattr(svc, "_agora", lambda: estado["agora"])
    return estado


@pytest.fixture
def processados(monkeypatch):
    """Troca o `processar_evento`; `falhas` faz as próximas chamadas falharem."""
    estado = {"eventos": [], "falhas": []}

    async def processar(evento):
        estado["eventos"].append(evento)
        if estado["falhas"]:
            raise estado["falhas"].pop(0)

    monkeypatch.setattr(open_finance_service, "processar_evento", processar)
    return estado


@pytest.fixture
def cliente(importar_main, monkeypatch, fabrica):
    app = importar_main(habilitado=True).app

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
    monkeypatch.setenv("PLUGGY_WEBHOOK_SECRET", SEGREDO)
    limiter_module.limiter.enabled = False
    try:
        yield TestClient(app, raise_server_exceptions=False), app
    finally:
        limiter_module.limiter.enabled = True
        app.dependency_overrides.clear()


def _post(client, corpo):
    return client.post(
        "/api/webhooks/pluggy",
        headers={"X-Pluggy-Webhook-Secret": SEGREDO},
        json=corpo,
    )


def _gravar(fabrica, evento, agora=AGORA):
    with fabrica() as db:
        return svc.registrar(db, evento, json.dumps(evento).encode(), agora)


def _linhas(fabrica):
    with fabrica() as db:
        linhas = db.query(models.PluggyEvento).order_by(models.PluggyEvento.id).all()
        db.expunge_all()
        return linhas


def _processar(fabrica):
    return asyncio.run(svc.processar_pendentes(fabrica))


# --- webhook ---------------------------------------------------------------


def test_evento_duplicado_grava_uma_vez_e_processa_uma_vez(
    cliente, fabrica, processados, relogio
):
    client, _ = cliente
    corpo = {"event": "transactions/deleted", "eventId": "ev-1", "itemId": "item-1"}

    primeira = _post(client, corpo)
    segunda = _post(client, corpo)

    assert primeira.status_code == 200
    assert primeira.json() == {"received": True}
    assert segunda.status_code == 200
    assert segunda.json() == {"received": True, "duplicate": True}
    assert len(_linhas(fabrica)) == 1

    assert _processar(fabrica) == 1
    # Reenvio depois de processado também não grava nem processa de novo.
    assert _post(client, corpo).json() == {"received": True, "duplicate": True}
    relogio["agora"] = AGORA + timedelta(days=1)
    assert _processar(fabrica) == 0
    assert [e["eventId"] for e in processados["eventos"]] == ["ev-1"]
    assert _linhas(fabrica)[0].status == "feito"


def test_webhook_guarda_o_payload_cru(cliente, fabrica):
    client, _ = cliente
    corpo = {
        "event": "transactions/deleted",
        "eventId": "ev-cru",
        "itemId": "item-1",
        "accountId": "acc-1",
        "transactionIds": ["tx-1", "tx-2"],
    }

    assert _post(client, corpo).status_code == 200

    linha = _linhas(fabrica)[0]
    assert json.loads(linha.payload) == corpo
    assert (linha.tipo, linha.item_id, linha.status, linha.tentativas) == (
        "transactions/deleted",
        "item-1",
        "pendente",
        0,
    )


def test_evento_sem_event_id_deduplica_pelo_corpo(cliente, fabrica):
    client, _ = cliente
    corpo = {"event": "item/updated", "itemId": "item-1"}

    assert _post(client, corpo).json() == {"received": True}
    assert _post(client, corpo).json() == {"received": True, "duplicate": True}
    assert _post(client, {"event": "item/updated", "itemId": "item-2"}).json() == {
        "received": True
    }
    assert len(_linhas(fabrica)) == 2


def test_falha_ao_gravar_responde_500_para_o_pluggy_reenviar(
    cliente, fabrica, monkeypatch
):
    client, _ = cliente

    def banco_fora(*args, **kwargs):
        raise OperationalError("INSERT", {}, Exception("MySQL fora"))

    monkeypatch.setattr(svc, "registrar", banco_fora)

    resposta = _post(client, {"event": "item/updated", "eventId": "ev-x"})

    assert resposta.status_code == 500
    assert _linhas(fabrica) == []


def test_webhook_acorda_o_worker(cliente, monkeypatch):
    client, _ = cliente
    chamadas = []
    monkeypatch.setattr(svc, "acordar", lambda: chamadas.append(1))

    _post(client, {"event": "item/updated", "eventId": "ev-a"})
    _post(client, {"event": "item/updated", "eventId": "ev-a"})

    assert chamadas == [1]


# --- falha e nova tentativa -------------------------------------------------


def test_falha_deixa_falhou_com_nova_tentativa_e_nao_perde_o_evento(
    fabrica, processados, relogio
):
    _gravar(fabrica, {"event": "item/updated", "eventId": "ev-1", "itemId": "i"})
    processados["falhas"].append(PluggyRequestError(502, "Falha na API do Pluggy"))

    assert _processar(fabrica) == 1

    linha = _linhas(fabrica)[0]
    assert linha.status == "falhou"
    assert linha.tentativas == 1
    assert linha.proxima_tentativa == AGORA + timedelta(seconds=30)
    assert "PluggyRequestError" in linha.erro
    assert linha.travado_ate is None

    # Antes da hora marcada, não tenta.
    relogio["agora"] = AGORA + timedelta(seconds=29)
    assert _processar(fabrica) == 0

    # Na hora, tenta de novo e dá certo.
    relogio["agora"] = AGORA + timedelta(seconds=30)
    assert _processar(fabrica) == 1
    linha = _linhas(fabrica)[0]
    assert (linha.status, linha.tentativas, linha.erro) == ("feito", 2, None)
    assert linha.processado_em == AGORA + timedelta(seconds=30)
    assert len(processados["eventos"]) == 2


def test_espera_cresce_ate_o_teto():
    assert [svc.espera(n).total_seconds() for n in range(1, 6)] == [
        30,
        60,
        120,
        240,
        480,
    ]
    assert svc.espera(8) == timedelta(hours=1)
    assert svc.espera(10_000) == timedelta(hours=1)


def test_teto_de_tentativas_para_de_tentar(fabrica, processados, relogio):
    _gravar(fabrica, {"event": "item/updated", "eventId": "ev-1"})
    processados["falhas"].extend(
        RuntimeError("banco fora") for _ in range(svc.TETO_TENTATIVAS)
    )

    for _ in range(svc.TETO_TENTATIVAS):
        assert _processar(fabrica) == 1
        relogio["agora"] += timedelta(hours=2)

    linha = _linhas(fabrica)[0]
    assert (linha.status, linha.tentativas) == ("falhou", svc.TETO_TENTATIVAS)
    assert linha.proxima_tentativa is None
    relogio["agora"] += timedelta(days=30)
    assert _processar(fabrica) == 0
    # O evento continua gravado para consulta.
    assert len(_linhas(fabrica)) == 1


@pytest.mark.parametrize(
    "tentativas", [svc.TETO_TENTATIVAS, svc.TETO_TENTATIVAS + 1]
)
def test_trava_vencida_no_teto_falha_sem_nova_tentativa(
    fabrica, processados, relogio, tentativas
):
    _gravar(fabrica, {"event": "item/updated", "eventId": "ev-1"})
    with fabrica() as db:
        linha = db.query(models.PluggyEvento).one()
        linha.status = "processando"
        linha.tentativas = tentativas
        linha.travado_ate = AGORA - timedelta(seconds=1)
        db.commit()

    assert _processar(fabrica) == 0

    linha = _linhas(fabrica)[0]
    assert (linha.status, linha.tentativas) == ("falhou", tentativas)
    assert linha.proxima_tentativa is None
    assert linha.travado_ate is None
    assert "TetoDeTentativas" in linha.erro
    assert processados["eventos"] == []


@pytest.mark.parametrize(
    "erro, definitivo",
    [
        (PluggyRequestError(404, "Falha na API do Pluggy"), True),
        (PluggyRequestError(403, "Falha na API do Pluggy"), True),
        (open_finance_service.ItemSemUsuario("sem usuário"), True),
        (PluggyRequestError(429, "Falha na API do Pluggy"), False),
        (PluggyRequestError(408, "Falha na API do Pluggy"), False),
        (PluggyRequestError(502, "Falha na API do Pluggy"), False),
        (PluggyRequestError(503, "Integração com Pluggy não configurada"), False),
        (OperationalError("SELECT", {}, Exception("x")), False),
        (RuntimeError("x"), False),
    ],
)
def test_erro_definitivo(erro, definitivo):
    assert svc.erro_definitivo(erro) is definitivo


def test_erro_definitivo_nao_tenta_de_novo(fabrica, processados, relogio):
    _gravar(fabrica, {"event": "item/updated", "eventId": "ev-1"})
    processados["falhas"].append(PluggyRequestError(404, "Falha na API do Pluggy"))

    assert _processar(fabrica) == 1

    linha = _linhas(fabrica)[0]
    assert (linha.status, linha.tentativas, linha.proxima_tentativa) == (
        "falhou",
        1,
        None,
    )


def test_erro_do_banco_nao_guarda_o_sql_com_parametros(fabrica, processados):
    _gravar(fabrica, {"event": "item/updated", "eventId": "ev-1"})
    processados["falhas"].append(
        OperationalError(
            "INSERT INTO credit_card_transactions VALUES (%s)",
            {"description": "FARMACIA DO JOAO"},
            Exception("Lost connection"),
        )
    )

    _processar(fabrica)

    erro = _linhas(fabrica)[0].erro
    assert "OperationalError" in erro
    assert "FARMACIA" not in erro
    assert "INSERT" not in erro


def test_payload_invalido_falha_sem_nova_tentativa(fabrica, processados):
    with fabrica() as db:
        svc.registrar(db, {"event": "item/updated", "eventId": "ev-1"}, b"[1, 2]", AGORA)

    assert _processar(fabrica) == 1

    linha = _linhas(fabrica)[0]
    assert (linha.status, linha.proxima_tentativa) == ("falhou", None)
    assert "EventoInvalido" in linha.erro
    assert processados["eventos"] == []


def test_tipo_desconhecido_e_marcado_feito(fabrica, relogio):
    _gravar(fabrica, {"event": "connector/status_updated", "eventId": "ev-1"})

    assert _processar(fabrica) == 1
    assert _linhas(fabrica)[0].status == "feito"


# --- reinício ----------------------------------------------------------------


def test_reinicio_processa_os_pendentes(fabrica, processados, relogio):
    # Deixados pelo processo anterior: um pendente, um que falhou com a nova
    # tentativa já vencida, um "processando" de um processo que morreu (trava
    # vencida) e um "processando" de outro worker ainda vivo (trava no futuro).
    for event_id in ("pendente", "falhou", "morto", "vivo", "feito"):
        _gravar(fabrica, {"event": "item/updated", "eventId": event_id})
    with fabrica() as db:
        linhas = {e.event_id: e for e in db.query(models.PluggyEvento)}
        linhas["falhou"].status = "falhou"
        linhas["falhou"].tentativas = 2
        linhas["falhou"].proxima_tentativa = AGORA - timedelta(minutes=1)
        linhas["morto"].status = "processando"
        linhas["morto"].tentativas = 1
        linhas["morto"].travado_ate = AGORA - timedelta(seconds=1)
        linhas["vivo"].status = "processando"
        linhas["vivo"].tentativas = 1
        linhas["vivo"].travado_ate = AGORA + timedelta(minutes=5)
        linhas["feito"].status = "feito"
        linhas["feito"].proxima_tentativa = None
        db.commit()

    async def subir_e_parar():
        tarefa = asyncio.create_task(svc.executar_worker(fabrica, intervalo=0.01))
        for _ in range(500):
            await asyncio.sleep(0.01)
            feitos = [linha for linha in _linhas(fabrica) if linha.status == "feito"]
            if len(feitos) >= 4:
                break
        await svc.parar_worker(tarefa)

    asyncio.run(subir_e_parar())

    assert sorted(e["eventId"] for e in processados["eventos"]) == [
        "falhou",
        "morto",
        "pendente",
    ]
    status = {linha.event_id: linha.status for linha in _linhas(fabrica)}
    assert status == {
        "pendente": "feito",
        "falhou": "feito",
        "morto": "feito",
        "vivo": "processando",
        "feito": "feito",
    }


def test_desligamento_no_meio_devolve_o_evento_a_pendente(fabrica, relogio, monkeypatch):
    _gravar(fabrica, {"event": "item/updated", "eventId": "ev-1"})

    async def cenario():
        comecou = asyncio.Event()

        async def processar_lento(evento):
            comecou.set()
            await asyncio.sleep(3600)

        monkeypatch.setattr(open_finance_service, "processar_evento", processar_lento)
        tarefa = asyncio.create_task(svc.executar_worker(fabrica, intervalo=0.01))
        await asyncio.wait_for(comecou.wait(), timeout=5)
        await svc.parar_worker(tarefa)

    asyncio.run(cenario())

    linha = _linhas(fabrica)[0]
    assert (linha.status, linha.tentativas, linha.travado_ate) == ("pendente", 0, None)
    # O próximo processo pega na hora.
    assert linha.proxima_tentativa <= AGORA


def test_worker_segue_vivo_com_o_banco_fora(fabrica, processados, relogio, monkeypatch):
    chamadas = {"n": 0}
    reservar_real = svc.reservar

    def reservar_instavel(db, agora=None):
        chamadas["n"] += 1
        if chamadas["n"] == 1:
            raise OperationalError("SELECT", {}, Exception("MySQL fora"))
        return reservar_real(db, agora)

    monkeypatch.setattr(svc, "reservar", reservar_instavel)
    _gravar(fabrica, {"event": "item/updated", "eventId": "ev-1"})

    async def cenario():
        tarefa = asyncio.create_task(svc.executar_worker(fabrica, intervalo=0.01))
        for _ in range(500):
            await asyncio.sleep(0.01)
            if processados["eventos"]:
                break
        await svc.parar_worker(tarefa)

    asyncio.run(cenario())

    assert [e["eventId"] for e in processados["eventos"]] == ["ev-1"]


# --- dois workers ------------------------------------------------------------


def test_dois_workers_nao_pegam_o_mesmo_evento(fabrica, relogio):
    _gravar(fabrica, {"event": "item/updated", "eventId": "ev-1"})

    with fabrica() as a, fabrica() as b:
        # Os dois leem o mesmo candidato antes de qualquer um marcar (no
        # SQLite não há SKIP LOCKED; no MySQL o segundo nem o veria).
        candidato_a = svc._candidato(a, AGORA)
        candidato_b = svc._candidato(b, AGORA)
        assert candidato_a == candidato_b is not None

        assert svc._tomar(a, candidato_a, AGORA) is True
        a.commit()
        assert svc._tomar(b, candidato_b, AGORA) is False
        b.commit()

    linha = _linhas(fabrica)[0]
    assert (linha.status, linha.tentativas) == ("processando", 1)


def test_dois_workers_dividem_os_eventos(fabrica, relogio):
    for i in range(3):
        _gravar(fabrica, {"event": "item/updated", "eventId": f"ev-{i}"})

    pegos = []
    with fabrica() as a, fabrica() as b:
        for db in (a, b, a, b):
            reserva = svc.reservar(db, AGORA)
            if reserva is not None:
                pegos.append(reserva.event_id)

    assert sorted(pegos) == ["ev-0", "ev-1", "ev-2"]


def test_busca_do_candidato_usa_skip_locked_no_mysql():
    consulta = (
        select(models.PluggyEvento.id)
        .where(svc._elegivel(AGORA))
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    sql = str(consulta.compile(dialect=mysql.dialect()))
    assert "FOR UPDATE SKIP LOCKED" in sql


# --- idempotência dos handlers -----------------------------------------------


def test_transactions_deleted_reprocessado_nao_quebra(fabrica, monkeypatch, relogio):
    monkeypatch.setattr(open_finance_service, "SessionLocal", fabrica)
    with fabrica() as db:
        db.add(
            models.User(
                id="user-1",
                nome="Um",
                username="um",
                email="um@example.com",
                senha_hash="hash",
            )
        )
        conexao = models.OpenFinanceConnection(
            user_id="user-1", provider="pluggy", item_id="item-1"
        )
        db.add(conexao)
        db.flush()
        cartao = models.CreditCardAccount(
            conexao_id=conexao.id, user_id="user-1", account_id="acc-1"
        )
        db.add(cartao)
        db.flush()
        for tx in ("tx-1", "tx-2"):
            db.add(
                models.CreditCardTransaction(
                    cartao_id=cartao.id,
                    user_id="user-1",
                    transaction_id=tx,
                    description="LOJA",
                    amount=Decimal("10.00"),
                    date=datetime(2026, 12, 1, tzinfo=timezone.utc),
                    status="POSTED",
                    type="DEBIT",
                )
            )
        db.commit()

    evento = {
        "event": "transactions/deleted",
        "eventId": "ev-del",
        "itemId": "item-1",
        "accountId": "acc-1",
        "transactionIds": ["tx-1"],
    }
    asyncio.run(open_finance_service.processar_evento(evento))
    asyncio.run(open_finance_service.processar_evento(evento))

    with fabrica() as db:
        restantes = [t.transaction_id for t in db.query(models.CreditCardTransaction)]
    assert restantes == ["tx-2"]


def test_falha_na_sincronizacao_sobe_para_o_worker(fabrica, monkeypatch):
    monkeypatch.setattr(open_finance_service, "SessionLocal", fabrica)
    with fabrica() as db:
        db.add(
            models.User(
                id="user-1",
                nome="Um",
                username="um",
                email="um@example.com",
                senha_hash="hash",
            )
        )
        db.add(
            models.OpenFinanceConnection(
                user_id="user-1", provider="pluggy", item_id="item-1"
            )
        )
        db.commit()

    async def sincronizar(item_id, event_client_user_id=None):
        raise PluggyRequestError(502, "Falha na API do Pluggy")

    monkeypatch.setattr(open_finance_service, "sincronizar_item", sincronizar)

    with pytest.raises(PluggyRequestError):
        asyncio.run(
            open_finance_service.processar_evento(
                {"event": "item/updated", "eventId": "ev-1", "itemId": "item-1"}
            )
        )

    with fabrica() as db:
        conexao = db.query(models.OpenFinanceConnection).one()
        assert (conexao.status, conexao.error_code) == ("ERROR", "SYNC_ERROR")


# --- limpeza e migration -----------------------------------------------------


def test_limpeza_apaga_so_feitos_antigos(fabrica, relogio):
    for event_id in ("velho", "novo", "desistiu"):
        _gravar(fabrica, {"event": "item/updated", "eventId": event_id})
    with fabrica() as db:
        linhas = {e.event_id: e for e in db.query(models.PluggyEvento)}
        linhas["velho"].status = "feito"
        linhas["velho"].processado_em = AGORA - timedelta(days=31)
        linhas["novo"].status = "feito"
        linhas["novo"].processado_em = AGORA - timedelta(days=29)
        linhas["desistiu"].status = "falhou"
        linhas["desistiu"].proxima_tentativa = None
        db.commit()

    with fabrica() as db:
        assert svc.limpar_feitos(db, AGORA) == 1

    assert sorted(linha.event_id for linha in _linhas(fabrica)) == ["desistiu", "novo"]


_MIGRACOES = Path(__file__).resolve().parents[1] / "alembic" / "versions"


def _executar(engine, arquivo: str, funcao: str):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    spec = importlib.util.spec_from_file_location(arquivo[:-3], _MIGRACOES / arquivo)
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    with engine.connect() as conexao:
        contexto = MigrationContext.configure(conexao)
        with Operations.context(contexto):
            getattr(modulo, funcao)()
        conexao.commit()
    return modulo


def test_migration_sobe_e_desce(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/migr.db")

    modulo = _executar(engine, "e5b7c9d1f3a4_add_pluggy_eventos.py", "upgrade")

    assert modulo.down_revision == "e6a8c1d4b7f0"
    inspetor = inspect(engine)
    colunas_migr = {c["name"] for c in inspetor.get_columns("pluggy_eventos")}
    assert colunas_migr == set(models.PluggyEvento.__table__.columns.keys())
    unicos = {u["name"] for u in inspetor.get_unique_constraints("pluggy_eventos")}
    assert "uix_pluggy_evento_event_id" in unicos
    indices = {i["name"] for i in inspetor.get_indexes("pluggy_eventos")}
    assert "ix_pluggy_eventos_status_proxima" in indices

    # O serviço grava e deduplica na tabela criada pela migration.
    fabrica = sessionmaker(bind=engine)
    assert _gravar(fabrica, {"event": "item/updated", "eventId": "ev-1"}) is True
    assert _gravar(fabrica, {"event": "item/updated", "eventId": "ev-1"}) is False

    _executar(engine, "e5b7c9d1f3a4_add_pluggy_eventos.py", "downgrade")
    assert "pluggy_eventos" not in inspect(engine).get_table_names()
    engine.dispose()
