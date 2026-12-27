"""Ordem das travas num MySQL de verdade (job `migrations-mysql` do CI).

O resto da suíte roda em SQLite, que ignora `SELECT ... FOR UPDATE`; a ordem
ciclo → dia(s) por id crescente → gasto (`AGENTS.md`, "Deduplicação e
`client_id`") só era exercida em produção, onde um erro de ordem vira
deadlock (MySQL 1213) e 500 para quem usa. Sem `MYSQL_TESTE_URL` tudo aqui
pula (fixture `mysql` de `mysql_teste.py`).

Cada caso dispara dois pedidos de verdade pela API, em duas threads, cada um
com a sua sessão e a sua conexão (o `get_db` real, com o `SessionLocal`
apontado para o MySQL). Os dois pedidos param numa barreira logo antes da
primeira trava da viagem — os dois já fizeram as leituras sem trava, e a
foto do REPEATABLE READ de cada um é de antes do commit do outro — e então
correm juntos para a trava; quem a pega segura um instante, para o outro
ficar de fato esperando na fila do InnoDB.

Para não pendurar o CI: `innodb_lock_wait_timeout` curto nas conexões da API,
barreira com prazo e um prazo para cada caso inteiro.

Conferido nos casos da viagem: nenhum 500 (o deadlock 1213 sairia como 500
pelo handler global) e as contas da viagem fecham — `gasto_total` igual à soma
dos gastos que sobraram e o `saldo` de cada dia igual à `diaria` menos os
gastos dele, pela mesma conta do `scripts/conferir_saldos.py`
(`_confere_contas`). Depois ficam os casos do "Esqueci minha senha": a
contagem atômica das tentativas e o uso único do código também só existem de
verdade com o InnoDB pondo os pedidos lado a lado, e os casos de
refresh/logout conferem a rotação do refresh token com dois pedidos realmente
simultâneos. Ao final ficam as primeiras gravações que dependem de
"insert, `IntegrityError` e releitura": primeira consulta da assinatura,
fatura importada, dois gastos iguais casando a mesma compra e cadastro.
"""

import importlib
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, wait
from decimal import Decimal

import pytest
from fastapi import Header
from fastapi.testclient import TestClient
from sqlalchemy import bindparam, create_engine, event, text
from sqlalchemy.orm import sessionmaker

from mysql_teste import mysql  # noqa: F401 (fixture)
from scripts import conferir_saldos

# Segundos que uma conexão da API espera por uma trava antes de desistir
# (padrão do MySQL: 50). Esperar mais que isso já é defeito.
ESPERA_TRAVA = 5
# Prazo da barreira: se um dos pedidos nunca chegar à trava, o outro segue.
ESPERA_BARREIRA = 5
# Prazo de cada caso inteiro (os dois pedidos).
PRAZO_CASO = 30
# Quanto quem pega a trava a segura antes de seguir.
SEGURA_TRAVA = 0.3


# ------------------------------------------------------------------ ambiente


class _Api:
    def __init__(self, app, engine):
        self.app = app
        self.engine = engine
        self.usuarios: list[str] = []

    def usuario(self, papel: str) -> str:
        user_id = f"trava-{uuid.uuid4().hex[:12]}-{papel}"
        with self.engine.begin() as conexao:
            conexao.execute(
                text(
                    "INSERT INTO users (id, nome, username, email, senha_hash) "
                    "VALUES (:id, :nome, :id, :email, 'hash')"
                ),
                {"id": user_id, "nome": papel, "email": f"{user_id}@example.com"},
            )
        self.usuarios.append(user_id)
        return user_id

    def como(self, user_id: str) -> TestClient:
        # Um cliente por pedido; a conta vai num cabeçalho (ver `_usuario`),
        # porque dois pedidos de contas diferentes correm ao mesmo tempo.
        return TestClient(
            self.app,
            raise_server_exceptions=False,
            headers={"X-Usuario-Teste": user_id},
        )

    def apagar_tudo(self):
        """Apaga o que os testes gravaram, para não sobrar nada no banco.

        `test_migrations_mysql.py` conta linhas de `dias`,
        `ciclo_participantes` e `ciclo_convites` do banco inteiro.
        """
        if not self.usuarios:
            return
        ids = {"ids": self.usuarios}
        comandos = [
            "DELETE g FROM gastos_dia g JOIN dias d ON g.dia_id = d.id "
            "JOIN ciclos c ON d.ciclo_id = c.id WHERE c.id_usuario IN :ids",
            "DELETE d FROM dias d JOIN ciclos c ON d.ciclo_id = c.id "
            "WHERE c.id_usuario IN :ids",
            # Convites e participantes saem pela cascata do banco.
            "DELETE FROM ciclos WHERE id_usuario IN :ids",
            "DELETE FROM users WHERE id IN :ids",
        ]
        with self.engine.begin() as conexao:
            for comando in comandos:
                conexao.execute(
                    text(comando).bindparams(bindparam("ids", expanding=True)), ids
                )


def _usuario(x_usuario_teste: str = Header()) -> str:
    return x_usuario_teste


@pytest.fixture
def api(mysql, monkeypatch):  # noqa: F811
    monkeypatch.setenv("SECRET_KEY", "access-secret-com-pelo-menos-32-chars!!")
    monkeypatch.setenv(
        "REFRESH_TOKEN_SECRET_KEY", "refresh-secret-com-pelo-menos-32-chars!"
    )
    monkeypatch.delenv("OPEN_FINANCE_ENABLED", raising=False)
    monkeypatch.delenv("BILLING_ENFORCEMENT", raising=False)
    sys.modules.pop("main", None)
    app = importlib.import_module("main").app

    import database
    import limiter as limiter_module
    from dependencies import get_current_user_id

    monkeypatch.setattr(limiter_module.limiter, "enabled", False)

    # Engine própria da API: o evento de conexão vale para toda conexão nova
    # (as do `mysql` já podem estar no pool sem ele).
    engine = create_engine(mysql.url, pool_size=10, pool_pre_ping=True)

    @event.listens_for(engine, "connect")
    def _espera_curta(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute(f"SET SESSION innodb_lock_wait_timeout = {ESPERA_TRAVA}")
        cursor.close()

    # O `get_db` de verdade (com a conferência da unidade de trabalho que o
    # `conftest` liga), só apontado para o MySQL.
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine))
    app.dependency_overrides[get_current_user_id] = _usuario

    ambiente = _Api(app, engine)
    try:
        yield ambiente
    finally:
        app.dependency_overrides.clear()
        try:
            ambiente.apagar_tudo()
        finally:
            engine.dispose()


# ------------------------------------------------------------- a corrida


class _Barreira:
    """Segura os dois primeiros pedidos na primeira trava da viagem.

    Troca `ciclo_repository.get_user_ciclo_by_id` (com `para_atualizar`) e
    `ciclo_repository.travar_ciclo_por_id`: as duas primeiras chamadas que
    travam esperam uma pela outra; quem pega a trava a segura um instante.
    As chamadas seguintes (inclusive as dos pedidos de preparo, antes de
    `ligar`) passam direto.

    Com `primeiro` (um `user_id`), a ordem deixa de ser sorte: o pedido
    dessa conta pega a trava, e só então o outro pede a dele (e fica na fila
    do InnoDB até o primeiro fazer commit). Por isso os casos com ordem fixa
    usam contas diferentes nos dois pedidos (dono e convidado).

    Com `rotulo`, a comparação com `primeiro` em `get_user_ciclo_by_id` usa
    o nome devolvido por ele em vez da conta. Serve para ordenar dois pedidos
    da mesma conta (o PUT da viagem e a criação de dias são só do dono): a
    função recebe `(user_id, kwargs)` da leitura com trava e devolve o nome
    da operação.

    `travar_ciclo_por_id` não recebe a conta; com ordem fixa, `conta_por_id`
    diz de quem é essa trava (a nota do convidado, `_travar_gasto_comprovante`).
    """

    def __init__(
        self,
        monkeypatch,
        primeiro: str | None = None,
        conta_por_id: str | None = None,
        rotulo=None,
    ):
        from repositories import ciclo_repository

        self.barreira = threading.Barrier(2, timeout=ESPERA_BARREIRA)
        self.primeiro = primeiro
        self.rotulo = rotulo
        self._primeiro_travou = threading.Event()
        self._lock = threading.Lock()
        self._restantes = 0
        self.chegaram = 0

        original_get = ciclo_repository.get_user_ciclo_by_id
        original_travar = ciclo_repository.travar_ciclo_por_id

        def get_user_ciclo_by_id(db, ciclo_id, user_id, para_atualizar=False, **kw):
            if not para_atualizar:
                return original_get(db, ciclo_id, user_id, **kw)
            quem = self.rotulo(user_id, kw) if self.rotulo is not None else user_id
            return self._na_vez(
                lambda: original_get(db, ciclo_id, user_id, para_atualizar=True, **kw),
                quem,
            )

        def travar_ciclo_por_id(db, ciclo_id):
            return self._na_vez(lambda: original_travar(db, ciclo_id), conta_por_id)

        monkeypatch.setattr(ciclo_repository, "get_user_ciclo_by_id", get_user_ciclo_by_id)
        monkeypatch.setattr(ciclo_repository, "travar_ciclo_por_id", travar_ciclo_por_id)

    def ligar(self):
        with self._lock:
            self._restantes = 2

    def _na_vez(self, travar, quem):
        with self._lock:
            segurar = self._restantes > 0
            if segurar:
                self._restantes -= 1
                self.chegaram += 1
        if not segurar:
            return travar()
        try:
            self.barreira.wait()
        except threading.BrokenBarrierError:
            pass
        if self.primeiro is not None and quem != self.primeiro:
            # Espera o primeiro estar com a trava; o pedido daqui fica na fila.
            self._primeiro_travou.wait(ESPERA_BARREIRA)
        resultado = travar()
        if quem == self.primeiro:
            self._primeiro_travou.set()
        time.sleep(SEGURA_TRAVA)
        return resultado


class _BarreiraDedupCiclo:
    """Alinha a busca por `client_id` de dois `POST /ciclos`.

    Criar a viagem não tem uma linha de ciclo para travar antes do insert.
    A barreira fica depois da leitura comum da deduplicação: quando os dois
    pedidos saem dela, as duas fotos do REPEATABLE READ já existem e nenhuma
    verá a viagem gravada pelo outro. As releituras com `FOR UPDATE` passam
    direto.
    """

    def __init__(self, monkeypatch):
        from repositories import ciclo_repository

        self.barreira = threading.Barrier(2, timeout=ESPERA_BARREIRA)
        self._lock = threading.Lock()
        self._restantes = 0
        self.chegaram = 0

        original = ciclo_repository.find_by_client_id

        def find_by_client_id(db, client_id, user_id, para_atualizar=False):
            with self._lock:
                segurar = self._restantes > 0 and not para_atualizar
                if segurar:
                    self._restantes -= 1
                    self.chegaram += 1
            if not segurar:
                return original(
                    db, client_id, user_id, para_atualizar=para_atualizar
                )
            resultado = original(
                db, client_id, user_id, para_atualizar=para_atualizar
            )
            try:
                self.barreira.wait()
            except threading.BrokenBarrierError:
                pass
            time.sleep(SEGURA_TRAVA)
            return resultado

        monkeypatch.setattr(ciclo_repository, "find_by_client_id", find_by_client_id)

    def ligar(self):
        with self._lock:
            self._restantes = 2


def _ao_mesmo_tempo(barreira: _Barreira, *pedidos):
    """Roda os pedidos em duas threads e devolve as respostas, na ordem."""
    barreira.ligar()
    executor = ThreadPoolExecutor(max_workers=len(pedidos))
    try:
        futuros = [executor.submit(pedido) for pedido in pedidos]
        _, pendentes = wait(futuros, timeout=PRAZO_CASO)
        if pendentes:
            pytest.fail(f"Pedido pendurado por mais de {PRAZO_CASO} s (trava presa?)")
        respostas = [futuro.result() for futuro in futuros]
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    # Os dois chegaram à trava juntos: sem isso o caso não testou corrida.
    assert barreira.chegaram == 2
    assert not barreira.barreira.broken, "um dos pedidos não chegou à trava"
    for resposta in respostas:
        assert resposta.status_code != 500, resposta.text
    return respostas


# ------------------------------------------------------------- conferência


def _confere_contas(api: _Api, ciclo_id: int):
    """`gasto_total` = soma dos gastos; `saldo` do dia = `diaria` - gastos dele.

    A conta é a de `scripts/conferir_saldos.py` (a mesma que roda na EC2),
    não uma cópia: o `conferir` olha o banco inteiro e aqui ficam só as
    divergências desta viagem e dos dias dela. Devolve `gasto_total` e o
    `saldo` de cada dia que sobrou, para os casos conferirem os valores.
    """
    with api.engine.connect() as conexao:
        gasto_total = conexao.execute(
            text("SELECT gasto_total FROM ciclos WHERE id = :id"), {"id": ciclo_id}
        ).scalar_one()
        saldos = {
            dia_id: Decimal(saldo)
            for dia_id, saldo in conexao.execute(
                text("SELECT id, saldo FROM dias WHERE ciclo_id = :id ORDER BY id"),
                {"id": ciclo_id},
            )
        }
    sessao = sessionmaker(bind=api.engine)()
    try:
        resumo = conferir_saldos.conferir(sessao)
    finally:
        sessao.close()
    divergencias = [
        conferir_saldos._linha_divergencia(d)
        for d in resumo.divergencias
        if (d.tipo == "viagem" and d.id == ciclo_id)
        or (d.tipo == "dia" and d.id in saldos)
    ]
    assert divergencias == []
    return Decimal(gasto_total), saldos


def _gastos(api: _Api, ciclo_id: int) -> list[tuple]:
    with api.engine.connect() as conexao:
        return [
            tuple(linha)
            for linha in conexao.execute(
                text(
                    "SELECT g.id, g.dia_id, g.client_id, g.valor FROM gastos_dia g "
                    "JOIN dias d ON g.dia_id = d.id WHERE d.ciclo_id = :id "
                    "ORDER BY g.id"
                ),
                {"id": ciclo_id},
            )
        ]


def _dias(api: _Api, ciclo_id: int) -> list[tuple]:
    with api.engine.connect() as conexao:
        return [
            tuple(linha)
            for linha in conexao.execute(
                text(
                    "SELECT id, client_id FROM dias "
                    "WHERE ciclo_id = :id ORDER BY id"
                ),
                {"id": ciclo_id},
            )
        ]


def _ciclos_do_dono(api: _Api, user_id: str) -> list[tuple]:
    with api.engine.connect() as conexao:
        return [
            tuple(linha)
            for linha in conexao.execute(
                text(
                    "SELECT id, client_id FROM ciclos "
                    "WHERE id_usuario = :id ORDER BY id"
                ),
                {"id": user_id},
            )
        ]


# ------------------------------------------------------------------ preparo


def _viagem(api: _Api, dono: str, dias: int = 2) -> dict:
    cliente = api.como(dono)
    ciclo = cliente.post(
        "/ciclos",
        json={
            "client_id": f"ciclo-{uuid.uuid4().hex[:12]}",
            "valor_total": "700.00",
            "periodo": "01/11/2026 a 07/11/2026",
            "diaria": "100.00",
            "titulo": "Viagem das travas",
        },
    )
    assert ciclo.status_code == 200, ciclo.text
    ciclo_id = ciclo.json()["id"]
    ids = []
    for n in range(dias):
        dia = cliente.post(
            f"/ciclos/{ciclo_id}/dias",
            json={
                "client_id": f"dia-{uuid.uuid4().hex[:12]}",
                "data": f"2026-11-0{n + 1}T03:00:00Z",
            },
        )
        assert dia.status_code == 200, dia.text
        ids.append(dia.json()["id"])
    return {"ciclo": ciclo_id, "dias": ids}


def _convidar(api: _Api, ciclo_id: int, user_id: str):
    """Participante direto na tabela (a entrada pelo código é o caso 3)."""
    with api.engine.begin() as conexao:
        conexao.execute(
            text(
                "INSERT INTO ciclo_participantes (ciclo_id, user_id, entrou_em) "
                "VALUES (:ciclo, :user, '2026-12-21 00:00:00')"
            ),
            {"ciclo": ciclo_id, "user": user_id},
        )


def _gasto(cliente: TestClient, dia_id: int, valor: str, client_id: str | None = None):
    resposta = cliente.post(
        f"/dias/{dia_id}/gastos",
        json={
            "client_id": client_id or f"gasto-{uuid.uuid4().hex[:12]}",
            "titulo": "Almoço",
            "valor": valor,
            "categoria": "ALIMENTACAO",
        },
    )
    assert resposta.status_code == 200, resposta.text
    return resposta.json()


# -------------------------------------------------------------------- casos


@pytest.mark.parametrize("primeiro", ["apagar", "mover"])
def test_mover_gasto_enquanto_o_dia_de_origem_e_apagado(api, monkeypatch, primeiro):
    """(1) `PUT /gastos/{id}` de A para B junto com `DELETE /dias/{A}`.

    O convidado move o gasto e o dono apaga o dia (contas diferentes para a
    ordem ser fixada, uma rodada em cada ordem). Se o DELETE pega a viagem
    primeiro, o gasto some com A e o PUT recebe 404; se o PUT, o gasto já
    está em B quando o DELETE apaga A, e fica. Nos dois, nada de deadlock e
    as contas fecham.

    Com o PUT primeiro, a foto do REPEATABLE READ do DELETE ainda mostra o
    gasto em A; a cascata de `Dia.gastos` lia essa foto e apagava o gasto de
    B sem descontar nada. Agora ela recebe só os gastos lidos com trava
    (`dia_repository.remover_dia`).
    """
    dono = api.usuario("dono")
    convidado = api.usuario("convidado")
    v = _viagem(api, dono)
    _convidar(api, v["ciclo"], convidado)
    dia_a, dia_b = v["dias"]
    cliente = api.como(dono)
    movido = _gasto(cliente, dia_a, "30.00")
    _gasto(cliente, dia_a, "10.00")
    fica = _gasto(cliente, dia_b, "5.00")
    barreira = _Barreira(
        monkeypatch, primeiro=convidado if primeiro == "mover" else dono
    )

    mover, apagar = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(convidado).put(
            f"/gastos/{movido['id']}",
            json={
                "titulo": "Almoço",
                "valor": "30.00",
                "categoria": "ALIMENTACAO",
                "dia_id": dia_b,
            },
        ),
        lambda: api.como(dono).delete(f"/dias/{dia_a}"),
    )

    assert apagar.status_code == 204, apagar.text
    gastos = {gasto_id: dia for gasto_id, dia, _, _ in _gastos(api, v["ciclo"])}
    gasto_total, saldos = _confere_contas(api, v["ciclo"])
    assert list(saldos) == [dia_b]
    if primeiro == "mover":
        assert mover.status_code == 200, mover.text
        assert gastos == {movido["id"]: dia_b, fica["id"]: dia_b}
        assert gasto_total == Decimal("35.00")
    else:
        assert mover.status_code == 404, mover.text
        assert gastos == {fica["id"]: dia_b}
        assert gasto_total == Decimal("5.00")


@pytest.mark.parametrize("primeiro", ["apagar", "lancar"])
def test_lancar_gasto_enquanto_a_viagem_e_apagada(api, monkeypatch, primeiro):
    """(5) `POST /dias/{id}/gastos` junto com `DELETE /ciclos/{id}`.

    O convidado lança e o dono apaga a viagem (contas diferentes para fixar a
    ordem, uma rodada em cada). Se o DELETE pega a viagem primeiro, o
    lançamento acha a viagem apagada e recebe 404; se o lançamento, o gasto
    novo — fora da foto do REPEATABLE READ do DELETE — sai junto com a
    viagem: sem ele a cascata tentaria apagar o dia com um gasto dentro e o
    MySQL recusaria (FK sem `ON DELETE CASCADE`, 500).
    """
    dono = api.usuario("dono")
    convidado = api.usuario("convidado")
    v = _viagem(api, dono)
    _convidar(api, v["ciclo"], convidado)
    dia_a, dia_b = v["dias"]
    _gasto(api.como(dono), dia_a, "10.00")
    _gasto(api.como(dono), dia_b, "5.00")
    barreira = _Barreira(
        monkeypatch, primeiro=dono if primeiro == "apagar" else convidado
    )

    lancar, apagar = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(convidado).post(
            f"/dias/{dia_a}/gastos",
            json={
                "client_id": f"gasto-{uuid.uuid4().hex[:12]}",
                "titulo": "Táxi",
                "valor": "20.00",
                "categoria": "TRANSPORTE",
            },
        ),
        lambda: api.como(dono).delete(f"/ciclos/{v['ciclo']}"),
    )

    assert apagar.status_code == 204, apagar.text
    if primeiro == "lancar":
        assert lancar.status_code == 200, lancar.text
    else:
        assert lancar.status_code == 404, lancar.text
    with api.engine.connect() as conexao:
        ciclos = conexao.execute(
            text("SELECT COUNT(*) FROM ciclos WHERE id = :id"), {"id": v["ciclo"]}
        ).scalar_one()
        dias = conexao.execute(
            text("SELECT COUNT(*) FROM dias WHERE id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"ids": [dia_a, dia_b]},
        ).scalar_one()
        gastos = conexao.execute(
            text("SELECT COUNT(*) FROM gastos_dia WHERE dia_id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"ids": [dia_a, dia_b]},
        ).scalar_one()
    assert (ciclos, dias, gastos) == (0, 0, 0)


@pytest.mark.parametrize("primeiro", ["apagar", "lancar"])
def test_lancar_gasto_enquanto_o_dono_apaga_a_conta(api, monkeypatch, primeiro):
    """(6) `POST /dias/{id}/gastos` do convidado junto com `DELETE /auth/conta` do dono.

    Mesmo defeito do caso 5, pela cascata de `User.ciclos`: o gasto lançado
    fora da foto do REPEATABLE READ do DELETE sobraria e o MySQL recusaria
    apagar o dia (500). O dono tem duas viagens; o convidado lança na
    primeira, que é a primeira trava do DELETE. Se o DELETE pega a viagem
    primeiro, o lançamento recebe 404; se o lançamento, o gasto sai junto.
    Nos dois, a conta, as viagens, os dias e os gastos somem.
    """
    dono = api.usuario("dono")
    convidado = api.usuario("convidado")
    v1 = _viagem(api, dono)
    v2 = _viagem(api, dono, dias=1)
    _convidar(api, v1["ciclo"], convidado)
    dia_a, dia_b = v1["dias"]
    _gasto(api.como(dono), dia_a, "10.00")
    _gasto(api.como(dono), dia_b, "5.00")
    _gasto(api.como(dono), v2["dias"][0], "7.00")
    barreira = _Barreira(
        monkeypatch, primeiro=dono if primeiro == "apagar" else convidado
    )

    lancar, apagar = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(convidado).post(
            f"/dias/{dia_a}/gastos",
            json={
                "client_id": f"gasto-{uuid.uuid4().hex[:12]}",
                "titulo": "Táxi",
                "valor": "20.00",
                "categoria": "TRANSPORTE",
            },
        ),
        lambda: api.como(dono).delete("/auth/conta"),
    )

    assert apagar.status_code == 204, apagar.text
    if primeiro == "lancar":
        assert lancar.status_code == 200, lancar.text
    else:
        assert lancar.status_code == 404, lancar.text
    ciclo_ids = [v1["ciclo"], v2["ciclo"]]
    dia_ids = v1["dias"] + v2["dias"]
    with api.engine.connect() as conexao:
        contas = conexao.execute(
            text("SELECT COUNT(*) FROM users WHERE id = :id"), {"id": dono}
        ).scalar_one()
        ciclos = conexao.execute(
            text("SELECT COUNT(*) FROM ciclos WHERE id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"ids": ciclo_ids},
        ).scalar_one()
        dias = conexao.execute(
            text("SELECT COUNT(*) FROM dias WHERE id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"ids": dia_ids},
        ).scalar_one()
        gastos = conexao.execute(
            text("SELECT COUNT(*) FROM gastos_dia WHERE dia_id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"ids": dia_ids},
        ).scalar_one()
        participantes = conexao.execute(
            text("SELECT COUNT(*) FROM ciclo_participantes WHERE user_id = :id"),
            {"id": convidado},
        ).scalar_one()
        convidado_existe = conexao.execute(
            text("SELECT COUNT(*) FROM users WHERE id = :id"), {"id": convidado}
        ).scalar_one()
    assert (contas, ciclos, dias, gastos, participantes) == (0, 0, 0, 0, 0)
    assert convidado_existe == 1


def test_dois_gastos_com_o_mesmo_client_id_ao_mesmo_tempo(api, monkeypatch):
    """(2) Dois `POST /dias/{id}/gastos` com o mesmo `client_id`: um gasto só.

    O segundo pedido tirou a foto antes do commit do primeiro, então a busca
    por `client_id` não acha nada, o insert esbarra no unique e a releitura
    com `FOR UPDATE` devolve o gasto do primeiro.
    """
    dono = api.usuario("dono")
    v = _viagem(api, dono, dias=1)
    (dia,) = v["dias"]
    client_id = f"gasto-{uuid.uuid4().hex[:12]}"
    corpo = {
        "client_id": client_id,
        "titulo": "Jantar",
        "valor": "25.50",
        "categoria": "ALIMENTACAO",
    }
    barreira = _Barreira(monkeypatch)

    primeira, segunda = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(dono).post(f"/dias/{dia}/gastos", json=corpo),
        lambda: api.como(dono).post(f"/dias/{dia}/gastos", json=corpo),
    )

    assert primeira.status_code == 200, primeira.text
    assert segunda.status_code == 200, segunda.text
    assert primeira.json()["id"] == segunda.json()["id"]
    gastos = _gastos(api, v["ciclo"])
    assert [(cid, valor) for _, _, cid, valor in gastos] == [
        (client_id, Decimal("25.50"))
    ]
    gasto_total, saldos = _confere_contas(api, v["ciclo"])
    assert gasto_total == Decimal("25.50")
    assert saldos == {dia: Decimal("74.50")}


def test_dois_ciclos_com_o_mesmo_client_id_ao_mesmo_tempo(api, monkeypatch):
    """Dois `POST /ciclos` com o mesmo `client_id`: uma viagem só.

    Como a viagem ainda não existe, não há linha dela para a `_Barreira`
    travar. A `_BarreiraDedupCiclo` segura os dois pedidos depois da busca
    comum por `client_id`: as duas fotos do REPEATABLE READ já existem, o
    insert de um esbarra no unique do outro e a releitura com `FOR UPDATE`
    devolve a viagem do primeiro.
    """
    dono = api.usuario("dono")
    client_id = f"ciclo-{uuid.uuid4().hex[:12]}"
    corpo = {
        "client_id": client_id,
        "valor_total": "700.00",
        "periodo": "01/11/2026 a 07/11/2026",
        "diaria": "100.00",
        "titulo": "Viagem reenviada",
    }
    barreira = _BarreiraDedupCiclo(monkeypatch)

    primeira, segunda = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(dono).post("/ciclos", json=corpo),
        lambda: api.como(dono).post("/ciclos", json=corpo),
    )

    assert primeira.status_code == 200, primeira.text
    assert segunda.status_code == 200, segunda.text
    assert primeira.json()["id"] == segunda.json()["id"]
    assert _ciclos_do_dono(api, dono) == [(primeira.json()["id"], client_id)]


def test_dois_dias_com_o_mesmo_client_id_ao_mesmo_tempo(api, monkeypatch):
    """Dois `POST /ciclos/{id}/dias` com o mesmo `client_id`: um dia só.

    Os dois pedidos esperam a trava da viagem com a foto do REPEATABLE READ
    tirada antes do commit do vencedor. Quem entra depois não vê o dia na
    busca comum, esbarra no unique e relê com `FOR UPDATE`.
    """
    dono = api.usuario("dono")
    v = _viagem(api, dono, dias=0)
    client_id = f"dia-{uuid.uuid4().hex[:12]}"
    corpo = {"client_id": client_id, "data": "2026-11-01T03:00:00Z"}
    barreira = _Barreira(monkeypatch)

    primeira, segunda = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(dono).post(f"/ciclos/{v['ciclo']}/dias", json=corpo),
        lambda: api.como(dono).post(f"/ciclos/{v['ciclo']}/dias", json=corpo),
    )

    assert primeira.status_code == 200, primeira.text
    assert segunda.status_code == 200, segunda.text
    assert primeira.json()["id"] == segunda.json()["id"]
    assert _dias(api, v["ciclo"]) == [(primeira.json()["id"], client_id)]


def test_dois_lotes_de_dias_com_client_ids_cruzados_ao_mesmo_tempo(
    api, monkeypatch
):
    """Dois `POST /ciclos/{id}/dias/lote` com client_ids comuns e próprios.

    Cada pedido manda três dias: `comum-1` e `comum-2` nos dois, mais um
    `client_id` que só existe naquele pedido. No fim cada um dos quatro
    `client_id` tem uma linha só, e cada resposta traz os ids dos três dias
    pedidos, na ordem do corpo.
    """
    dono = api.usuario("dono")
    v = _viagem(api, dono, dias=0)
    sufixo = uuid.uuid4().hex[:8]
    comum_1 = f"dia-comum-1-{sufixo}"
    comum_2 = f"dia-comum-2-{sufixo}"
    unico_a = f"dia-so-a-{sufixo}"
    unico_b = f"dia-so-b-{sufixo}"

    def dia(client_id: str, data: str) -> dict:
        return {"client_id": client_id, "data": data}

    corpo_a = [
        dia(comum_1, "2026-11-01T03:00:00Z"),
        dia(comum_2, "2026-11-02T03:00:00Z"),
        dia(unico_a, "2026-11-03T03:00:00Z"),
    ]
    corpo_b = [
        dia(comum_1, "2026-11-01T03:00:00Z"),
        dia(comum_2, "2026-11-02T03:00:00Z"),
        dia(unico_b, "2026-11-04T03:00:00Z"),
    ]
    barreira = _Barreira(monkeypatch)

    primeira, segunda = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(dono).post(
            f"/ciclos/{v['ciclo']}/dias/lote", json=corpo_a
        ),
        lambda: api.como(dono).post(
            f"/ciclos/{v['ciclo']}/dias/lote", json=corpo_b
        ),
    )

    assert primeira.status_code == 200, primeira.text
    assert segunda.status_code == 200, segunda.text
    linhas = _dias(api, v["ciclo"])
    assert sorted(client_id for _, client_id in linhas) == sorted(
        [comum_1, comum_2, unico_a, unico_b]
    )
    ids = {client_id: dia_id for dia_id, client_id in linhas}
    assert [dia["id"] for dia in primeira.json()] == [
        ids[comum_1],
        ids[comum_2],
        ids[unico_a],
    ]
    assert [dia["id"] for dia in segunda.json()] == [
        ids[comum_1],
        ids[comum_2],
        ids[unico_b],
    ]


def test_dois_aceites_do_mesmo_convite_por_contas_diferentes(api, monkeypatch):
    """(3) Dois `POST /convites/aceitar` com o mesmo código: um entra.

    Os dois leram o convite ainda aberto; o segundo, ao travar a viagem e
    reler o convite com `FOR UPDATE`, o vê usado e recebe
    `400 invalid_invite_code`.
    """
    dono = api.usuario("dono")
    primeiro = api.usuario("convidado1")
    segundo = api.usuario("convidado2")
    v = _viagem(api, dono, dias=1)
    _gasto(api.como(dono), v["dias"][0], "12.00")
    gerado = api.como(dono).post(f"/ciclos/{v['ciclo']}/convites")
    assert gerado.status_code == 201, gerado.text
    codigo = gerado.json()["codigo"]
    barreira = _Barreira(monkeypatch)

    respostas = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(primeiro).post("/convites/aceitar", json={"codigo": codigo}),
        lambda: api.como(segundo).post("/convites/aceitar", json={"codigo": codigo}),
    )

    assert sorted(r.status_code for r in respostas) == [200, 400], [
        r.text for r in respostas
    ]
    entrou = primeiro if respostas[0].status_code == 200 else segundo
    recusada = next(r for r in respostas if r.status_code == 400)
    assert recusada.json()["error"] == "invalid_invite_code"
    with api.engine.connect() as conexao:
        participantes = conexao.execute(
            text("SELECT user_id FROM ciclo_participantes WHERE ciclo_id = :id"),
            {"id": v["ciclo"]},
        ).scalars().all()
        usado_por = conexao.execute(
            text("SELECT usado_por FROM ciclo_convites WHERE ciclo_id = :id"),
            {"id": v["ciclo"]},
        ).scalar_one()
    assert participantes == [entrou]
    assert usado_por == entrou
    gasto_total, _ = _confere_contas(api, v["ciclo"])
    assert gasto_total == Decimal("12.00")


@pytest.mark.parametrize("primeiro", ["editar", "lancar"])
def test_editar_a_viagem_enquanto_um_gasto_e_lancado(api, monkeypatch, primeiro):
    """(4) `PUT /ciclos/{id}` (diária 100 → 150) junto com um gasto novo.

    O dono edita e o convidado lança (contas diferentes para fixar a ordem,
    uma rodada em cada). O PUT ajusta o saldo de todos os dias com UPDATE
    relativo e o gasto desconta com `saldo - valor`: em qualquer ordem, o
    saldo final é a diária nova menos os gastos.
    """
    dono = api.usuario("dono")
    convidado = api.usuario("convidado")
    v = _viagem(api, dono)
    _convidar(api, v["ciclo"], convidado)
    dia_a, dia_b = v["dias"]
    _gasto(api.como(dono), dia_a, "10.00")
    barreira = _Barreira(
        monkeypatch, primeiro=dono if primeiro == "editar" else convidado
    )

    editar, lancar = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(dono).put(
            f"/ciclos/{v['ciclo']}",
            json={
                "valor_total": "1050.00",
                "periodo": "01/11/2026 a 07/11/2026",
                "diaria": "150.00",
                "titulo": "Viagem das travas",
            },
        ),
        lambda: api.como(convidado).post(
            f"/dias/{dia_a}/gastos",
            json={
                "client_id": f"gasto-{uuid.uuid4().hex[:12]}",
                "titulo": "Táxi",
                "valor": "20.00",
                "categoria": "TRANSPORTE",
            },
        ),
    )

    assert editar.status_code == 200, editar.text
    assert lancar.status_code == 200, lancar.text
    gasto_total, saldos = _confere_contas(api, v["ciclo"])
    assert gasto_total == Decimal("30.00")
    assert saldos == {dia_a: Decimal("120.00"), dia_b: Decimal("150.00")}


def _operacao_da_trava_da_viagem(_user_id, kwargs):
    """PUT da viagem = `editar`; criação de dias = `criar`."""
    return "criar" if kwargs.get("carregar_viagem") is False else "editar"


def _corpo_viagem_com_diaria_150() -> dict:
    return {
        "valor_total": "1050.00",
        "periodo": "01/11/2026 a 07/11/2026",
        "diaria": "150.00",
        "titulo": "Viagem das travas",
    }


@pytest.mark.parametrize("primeiro", ["editar", "criar"])
def test_editar_a_diaria_enquanto_um_dia_e_criado(api, monkeypatch, primeiro):
    """`PUT /ciclos/{id}` (diária 100 → 150) junto com `POST .../dias`.

    Os dois pedidos são só do dono, então a mesma conta faz os dois e a
    barreira distingue as operações pelo `carregar_viagem` da trava. Se o
    POST entra primeiro, o dia novo nasce com saldo 100 e o PUT o ajusta
    para 150; se o PUT entra primeiro, a leitura com trava já vê a diária
    nova e o dia nasce com 150. No fim, o dia antigo e o novo têm o saldo
    da diária nova.
    """
    dono = api.usuario("dono")
    v = _viagem(api, dono, dias=1)
    dia_velho = v["dias"][0]
    corpo_dia = {
        "client_id": f"dia-{uuid.uuid4().hex[:12]}",
        "data": "2026-11-02T03:00:00Z",
    }
    barreira = _Barreira(
        monkeypatch,
        primeiro=primeiro,
        rotulo=_operacao_da_trava_da_viagem,
    )

    editar, criar = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(dono).put(
            f"/ciclos/{v['ciclo']}", json=_corpo_viagem_com_diaria_150()
        ),
        lambda: api.como(dono).post(
            f"/ciclos/{v['ciclo']}/dias", json=corpo_dia
        ),
    )

    assert editar.status_code == 200, editar.text
    assert criar.status_code == 200, criar.text
    criado = criar.json()
    saldo_na_criacao = (
        Decimal("100.00") if primeiro == "criar" else Decimal("150.00")
    )
    assert Decimal(str(criado["saldo"])) == saldo_na_criacao
    gasto_total, saldos = _confere_contas(api, v["ciclo"])
    assert gasto_total == Decimal("0.00")
    assert saldos == {
        dia_velho: Decimal("150.00"),
        criado["id"]: Decimal("150.00"),
    }


@pytest.mark.parametrize("primeiro", ["editar", "criar"])
def test_editar_a_diaria_enquanto_dois_dias_sao_criados_em_lote(
    api, monkeypatch, primeiro
):
    """`PUT /ciclos/{id}` (diária 100 → 150) junto com `POST .../dias/lote`.

    Mesma corrida do dia único, com dois dias no lote. Cada um nasce com a
    diária que valia na criação (100 se o lote entra primeiro, 150 se vem
    depois do PUT) e é ajustado quando o PUT vem depois: no fim, os três
    dias têm o saldo da diária nova.
    """
    dono = api.usuario("dono")
    v = _viagem(api, dono, dias=1)
    dia_velho = v["dias"][0]
    corpo_lote = [
        {
            "client_id": f"dia-{uuid.uuid4().hex[:12]}",
            "data": "2026-11-02T03:00:00Z",
        },
        {
            "client_id": f"dia-{uuid.uuid4().hex[:12]}",
            "data": "2026-11-03T03:00:00Z",
        },
    ]
    barreira = _Barreira(
        monkeypatch,
        primeiro=primeiro,
        rotulo=_operacao_da_trava_da_viagem,
    )

    editar, criar = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(dono).put(
            f"/ciclos/{v['ciclo']}", json=_corpo_viagem_com_diaria_150()
        ),
        lambda: api.como(dono).post(
            f"/ciclos/{v['ciclo']}/dias/lote", json=corpo_lote
        ),
    )

    assert editar.status_code == 200, editar.text
    assert criar.status_code == 200, criar.text
    criados = criar.json()
    assert len(criados) == 2
    saldo_na_criacao = (
        Decimal("100.00") if primeiro == "criar" else Decimal("150.00")
    )
    assert [Decimal(str(dia["saldo"])) for dia in criados] == [
        saldo_na_criacao,
        saldo_na_criacao,
    ]
    gasto_total, saldos = _confere_contas(api, v["ciclo"])
    assert gasto_total == Decimal("0.00")
    assert saldos == {
        dia_velho: Decimal("150.00"),
        criados[0]["id"]: Decimal("150.00"),
        criados[1]["id"]: Decimal("150.00"),
    }


def _participantes(api: _Api, ciclo_id: int) -> list[str]:
    with api.engine.connect() as conexao:
        return conexao.execute(
            text("SELECT user_id FROM ciclo_participantes WHERE ciclo_id = :id"),
            {"id": ciclo_id},
        ).scalars().all()


def _convites(api: _Api, ciclo_id: int) -> list[tuple]:
    with api.engine.connect() as conexao:
        return [
            tuple(linha)
            for linha in conexao.execute(
                text(
                    "SELECT usado_por, usado_em, cancelado_em FROM ciclo_convites "
                    "WHERE ciclo_id = :id ORDER BY id"
                ),
                {"id": ciclo_id},
            )
        ]


@pytest.mark.parametrize("primeiro", ["cancelar", "aceitar"])
def test_cancelar_o_convite_enquanto_alguem_entra_com_ele(api, monkeypatch, primeiro):
    """`DELETE /ciclos/{id}/convites` junto com o aceite do código aberto.

    O dono cancela e o convidado entra pelo código (contas diferentes para
    fixar a ordem, uma rodada em cada). Os dois leem o que precisam antes da
    trava da viagem. Se o cancelamento a pega primeiro, o aceite relê o
    convite com `FOR UPDATE`, vê o cancelamento e recebe
    `400 invalid_invite_code`, sem linha em `ciclo_participantes`; se o
    aceite a pega primeiro, ele entra, o convite fica usado e o cancelamento
    passa sem mexer nesse uso. Nas duas ordens, nenhum 500 nem deadlock.
    """
    dono = api.usuario("dono")
    convidado = api.usuario("convidado")
    v = _viagem(api, dono, dias=0)
    gerado = api.como(dono).post(f"/ciclos/{v['ciclo']}/convites")
    assert gerado.status_code == 201, gerado.text
    codigo = gerado.json()["codigo"]
    barreira = _Barreira(
        monkeypatch,
        primeiro=dono if primeiro == "cancelar" else convidado,
        conta_por_id=convidado,
    )

    aceitar, cancelar = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(convidado).post("/convites/aceitar", json={"codigo": codigo}),
        lambda: api.como(dono).delete(f"/ciclos/{v['ciclo']}/convites"),
    )

    assert cancelar.status_code == 204, cancelar.text
    (usado_por, usado_em, cancelado_em), = _convites(api, v["ciclo"])
    if primeiro == "aceitar":
        assert aceitar.status_code == 200, aceitar.text
        assert _participantes(api, v["ciclo"]) == [convidado]
        assert usado_por == convidado
        assert usado_em is not None
        assert cancelado_em is None
    else:
        assert aceitar.status_code == 400, aceitar.text
        assert aceitar.json()["error"] == "invalid_invite_code"
        assert _participantes(api, v["ciclo"]) == []
        assert usado_por is None
        assert usado_em is None
        assert cancelado_em is not None


@pytest.mark.parametrize("primeiro", ["gerar", "aceitar"])
def test_gerar_um_convite_novo_enquanto_alguem_entra_com_o_anterior(
    api, monkeypatch, primeiro
):
    """`POST /ciclos/{id}/convites` junto com o aceite do código anterior.

    Gerar um código novo cancela os abertos. Se a geração pega a viagem
    primeiro, o aceite relê o código anterior já cancelado e recebe
    `400 invalid_invite_code`, sem linha em `ciclo_participantes`; se o
    aceite pega primeiro, ele entra, o código anterior fica usado e a geração
    passa. Nas duas ordens sobra o código novo aberto, sem 500 nem deadlock.
    """
    dono = api.usuario("dono")
    convidado = api.usuario("convidado")
    v = _viagem(api, dono, dias=0)
    gerado = api.como(dono).post(f"/ciclos/{v['ciclo']}/convites")
    assert gerado.status_code == 201, gerado.text
    codigo = gerado.json()["codigo"]
    barreira = _Barreira(
        monkeypatch,
        primeiro=dono if primeiro == "gerar" else convidado,
        conta_por_id=convidado,
    )

    aceitar, gerar_novo = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(convidado).post("/convites/aceitar", json={"codigo": codigo}),
        lambda: api.como(dono).post(f"/ciclos/{v['ciclo']}/convites"),
    )

    assert gerar_novo.status_code == 201, gerar_novo.text
    assert gerar_novo.json()["codigo"] != codigo
    (antigo_usado_por, antigo_usado_em, antigo_cancelado_em), (
        novo_usado_por,
        novo_usado_em,
        novo_cancelado_em,
    ) = _convites(api, v["ciclo"])
    assert novo_usado_por is None
    assert novo_usado_em is None
    assert novo_cancelado_em is None
    if primeiro == "aceitar":
        assert aceitar.status_code == 200, aceitar.text
        assert _participantes(api, v["ciclo"]) == [convidado]
        assert antigo_usado_por == convidado
        assert antigo_usado_em is not None
        assert antigo_cancelado_em is None
    else:
        assert aceitar.status_code == 400, aceitar.text
        assert aceitar.json()["error"] == "invalid_invite_code"
        assert _participantes(api, v["ciclo"]) == []
        assert antigo_usado_por is None
        assert antigo_usado_em is None
        assert antigo_cancelado_em is not None


@pytest.mark.parametrize("primeiro", ["remover", "lancar"])
def test_lancar_gasto_enquanto_o_convidado_e_removido(api, monkeypatch, primeiro):
    """(6) `POST /dias/{id}/gastos` do convidado junto com a remoção dele.

    O dono remove o convidado (`DELETE /ciclos/{id}/participantes/{user_id}`)
    enquanto ele lança. Se a remoção pega a viagem primeiro, o convidado
    recebe 404 e nada é gravado; se o lançamento, o gasto fica (regra 10) e
    a remoção passa.

    A participação da trava (`condicao_acesso`) é um `EXISTS`: o `FOR UPDATE`
    de fora não vale para ele, que lê a foto do REPEATABLE READ — de antes da
    remoção. Sem a releitura com trava em `get_user_ciclo_by_id`, o gasto
    entrava depois da remoção.
    """
    dono = api.usuario("dono")
    convidado = api.usuario("convidado")
    v = _viagem(api, dono)
    _convidar(api, v["ciclo"], convidado)
    dia_a, _ = v["dias"]
    _gasto(api.como(dono), dia_a, "10.00")
    barreira = _Barreira(
        monkeypatch, primeiro=dono if primeiro == "remover" else convidado
    )

    lancar, remover = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(convidado).post(
            f"/dias/{dia_a}/gastos",
            json={
                "client_id": f"gasto-{uuid.uuid4().hex[:12]}",
                "titulo": "Táxi",
                "valor": "20.00",
                "categoria": "TRANSPORTE",
            },
        ),
        lambda: api.como(dono).delete(
            f"/ciclos/{v['ciclo']}/participantes/{convidado}"
        ),
    )

    assert remover.status_code == 204, remover.text
    assert _participantes(api, v["ciclo"]) == []
    gasto_total, saldos = _confere_contas(api, v["ciclo"])
    valores = [valor for _, _, _, valor in _gastos(api, v["ciclo"])]
    if primeiro == "lancar":
        assert lancar.status_code == 200, lancar.text
        assert valores == [Decimal("10.00"), Decimal("20.00")]
        assert gasto_total == Decimal("30.00")
        assert saldos[dia_a] == Decimal("70.00")
    else:
        assert lancar.status_code == 404, lancar.text
        assert valores == [Decimal("10.00")]
        assert gasto_total == Decimal("10.00")
        assert saldos[dia_a] == Decimal("90.00")


@pytest.mark.parametrize("primeiro", ["remover", "editar"])
def test_editar_gasto_enquanto_o_convidado_e_removido(api, monkeypatch, primeiro):
    """(7) `PUT /gastos/{id}` do convidado junto com a remoção dele.

    Mesmo caso do (6) na edição (30,00 → 45,00): remoção primeiro, 404 e o
    gasto continua como estava; edição primeiro, a edição fica e a remoção
    passa.
    """
    dono = api.usuario("dono")
    convidado = api.usuario("convidado")
    v = _viagem(api, dono)
    _convidar(api, v["ciclo"], convidado)
    dia_a, _ = v["dias"]
    gasto = _gasto(api.como(convidado), dia_a, "30.00")
    barreira = _Barreira(
        monkeypatch, primeiro=dono if primeiro == "remover" else convidado
    )

    editar, remover = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(convidado).put(
            f"/gastos/{gasto['id']}",
            json={"titulo": "Almoço", "valor": "45.00", "categoria": "ALIMENTACAO"},
        ),
        lambda: api.como(dono).delete(
            f"/ciclos/{v['ciclo']}/participantes/{convidado}"
        ),
    )

    assert remover.status_code == 204, remover.text
    assert _participantes(api, v["ciclo"]) == []
    gasto_total, saldos = _confere_contas(api, v["ciclo"])
    gastos = [(gasto_id, valor) for gasto_id, _, _, valor in _gastos(api, v["ciclo"])]
    if primeiro == "editar":
        assert editar.status_code == 200, editar.text
        assert gastos == [(gasto["id"], Decimal("45.00"))]
        assert gasto_total == Decimal("45.00")
        assert saldos[dia_a] == Decimal("55.00")
    else:
        assert editar.status_code == 404, editar.text
        assert gastos == [(gasto["id"], Decimal("30.00"))]
        assert gasto_total == Decimal("30.00")
        assert saldos[dia_a] == Decimal("70.00")


def _storage_falso(monkeypatch) -> list:
    """S3 falso: `salvar_comprovante` devolve uma key nova a cada subida.

    Devolve a lista das keys mandadas apagar (`remover_comprovantes`, chamado
    pelo `comprovante_cleanup` depois do commit ou do rollback).
    """
    from services import storage_service

    apagadas = []
    trava = threading.Lock()

    def _salvar(user_id, gasto_id, _conteudo, _content_type):
        return f"comprovantes/{user_id}/{gasto_id}-{uuid.uuid4().hex[:12]}.jpg"

    def _remover(keys):
        with trava:
            apagadas.extend(keys)

    monkeypatch.setattr(storage_service, "esta_configurado", lambda: True)
    monkeypatch.setattr(storage_service, "salvar_comprovante", _salvar)
    monkeypatch.setattr(storage_service, "remover_comprovantes", _remover)
    return apagadas


def _key_gravada(api: _Api, gasto_id: int, key: str | None = None) -> str | None:
    """Lê a `comprovante_key` do gasto; com `key`, grava antes direto no banco."""
    with api.engine.begin() as conexao:
        if key is not None:
            conexao.execute(
                text("UPDATE gastos_dia SET comprovante_key = :key WHERE id = :id"),
                {"key": key, "id": gasto_id},
            )
        return conexao.execute(
            text("SELECT comprovante_key FROM gastos_dia WHERE id = :id"),
            {"id": gasto_id},
        ).scalar_one()


def _jpeg() -> bytes:
    """JPEG pelos magic bytes: o `filetype` da rota só olha o começo."""
    return b"\xff\xd8\xff\xe0" + b"\x00" * 1020


@pytest.mark.parametrize("primeiro", ["remover", "anexar"])
def test_anexar_nota_enquanto_o_convidado_e_removido(api, monkeypatch, primeiro):
    """(7a) `POST /gastos/{id}/comprovante` do convidado junto com a remoção dele.

    A foto sobe (S3 falso) antes da trava; o convidado trava a viagem, relê a
    participação com trava e só então o gasto. Remoção primeiro: 404, a key
    gravada continua a antiga e a nota nova é mandada apagar (rollback).
    Nota primeiro: a nota nova fica, a antiga é mandada apagar e a remoção
    passa.
    """
    apagadas = _storage_falso(monkeypatch)
    dono = api.usuario("dono")
    convidado = api.usuario("convidado")
    v = _viagem(api, dono)
    _convidar(api, v["ciclo"], convidado)
    dia_a, _ = v["dias"]
    gasto = _gasto(api.como(dono), dia_a, "30.00")
    antiga = f"comprovantes/{dono}/{gasto['id']}-antiga.jpg"
    _key_gravada(api, gasto["id"], antiga)
    barreira = _Barreira(
        monkeypatch,
        primeiro=dono if primeiro == "remover" else convidado,
        conta_por_id=convidado,
    )

    anexar, remover = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(convidado).post(
            f"/gastos/{gasto['id']}/comprovante",
            files={"imagem": ("nota.jpg", _jpeg(), "image/jpeg")},
        ),
        lambda: api.como(dono).delete(
            f"/ciclos/{v['ciclo']}/participantes/{convidado}"
        ),
    )

    assert remover.status_code == 204, remover.text
    assert _participantes(api, v["ciclo"]) == []
    gravada = _key_gravada(api, gasto["id"])
    if primeiro == "anexar":
        assert anexar.status_code == 200, anexar.text
        assert anexar.json()["tem_comprovante"] is True
        assert gravada not in (None, antiga)
        assert gravada.startswith(f"comprovantes/{dono}/")
        assert apagadas == [antiga]
    else:
        assert anexar.status_code == 404, anexar.text
        assert gravada == antiga
        assert len(apagadas) == 1
        assert apagadas[0] != antiga
        assert apagadas[0].startswith(f"comprovantes/{dono}/{gasto['id']}-")
    _confere_contas(api, v["ciclo"])


@pytest.mark.parametrize("primeiro", ["remover", "tirar"])
def test_tirar_nota_enquanto_o_convidado_e_removido(api, monkeypatch, primeiro):
    """(7b) `DELETE /gastos/{id}/comprovante` do convidado junto com a remoção.

    Remoção primeiro: 404, a nota continua no gasto e nada é apagado do
    bucket. Nota primeiro: a nota sai (e é mandada apagar) e a remoção passa.
    """
    apagadas = _storage_falso(monkeypatch)
    dono = api.usuario("dono")
    convidado = api.usuario("convidado")
    v = _viagem(api, dono)
    _convidar(api, v["ciclo"], convidado)
    dia_a, _ = v["dias"]
    gasto = _gasto(api.como(dono), dia_a, "30.00")
    antiga = f"comprovantes/{dono}/{gasto['id']}-antiga.jpg"
    _key_gravada(api, gasto["id"], antiga)
    barreira = _Barreira(
        monkeypatch,
        primeiro=dono if primeiro == "remover" else convidado,
        conta_por_id=convidado,
    )

    tirar, remover = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(convidado).delete(f"/gastos/{gasto['id']}/comprovante"),
        lambda: api.como(dono).delete(
            f"/ciclos/{v['ciclo']}/participantes/{convidado}"
        ),
    )

    assert remover.status_code == 204, remover.text
    assert _participantes(api, v["ciclo"]) == []
    gravada = _key_gravada(api, gasto["id"])
    if primeiro == "tirar":
        assert tirar.status_code == 200, tirar.text
        assert tirar.json()["tem_comprovante"] is False
        assert gravada is None
        assert apagadas == [antiga]
    else:
        assert tirar.status_code == 404, tirar.text
        assert gravada == antiga
        assert apagadas == []
    _confere_contas(api, v["ciclo"])


# ------------------------------------------- dois pedidos no mesmo gasto
#
# Os casos abaixo passam pelo `gasto_service._travar_gasto` nos dois pedidos
# (ou num deles e no `remover_dia` no outro): o gasto é lido sem trava, a
# viagem é travada e o gasto relido com trava. Quem chega à trava depois
# relê um gasto que o primeiro já mudou (de dia, de valor) ou apagou — o
# caminho do "refaz uma vez, depois 409". Um erro ali deixa `saldo` ou
# `gasto_total` errados para sempre, então a conferência é a do
# `scripts/conferir_saldos.py` (ver `_confere_contas`).


def _corpo_gasto(valor: str, dia_id: int | None = None) -> dict:
    corpo = {"titulo": "Almoço", "valor": valor, "categoria": "ALIMENTACAO"}
    if dia_id is not None:
        corpo["dia_id"] = dia_id
    return corpo


def _gastos_por_id(api: _Api, ciclo_id: int) -> dict:
    return {
        gasto_id: (dia_id, valor)
        for gasto_id, dia_id, _, valor in _gastos(api, ciclo_id)
    }


@pytest.mark.parametrize("primeiro", ["para_b", "para_c"])
def test_dois_pedidos_movendo_o_mesmo_gasto(api, monkeypatch, primeiro):
    """(8) Dois `PUT /gastos/{id}` movendo o mesmo gasto: um para B, outro para C.

    O dono move de A para B (30,00 → 40,00) e o convidado de A para C
    (30,00 → 25,00) — contas diferentes para fixar a ordem, uma rodada em
    cada. Os dois leram o gasto em A; quem chega depois relê com trava, o
    acha no dia do primeiro e refaz a volta uma vez (agora saindo do dia do
    primeiro), gravando por cima: os dois 200 e o gasto no dia (e com o
    valor) do último. Um 409 no segundo também é aceito — aí vale o
    primeiro. Nos dois, cada dia desconta só o que tem.
    """
    dono = api.usuario("dono")
    convidado = api.usuario("convidado")
    v = _viagem(api, dono, dias=3)
    _convidar(api, v["ciclo"], convidado)
    dia_a, dia_b, dia_c = v["dias"]
    cliente = api.como(dono)
    movido = _gasto(cliente, dia_a, "30.00")
    fica_a = _gasto(cliente, dia_a, "10.00")
    fica_c = _gasto(cliente, dia_c, "5.00")
    barreira = _Barreira(
        monkeypatch, primeiro=dono if primeiro == "para_b" else convidado
    )

    para_b, para_c = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(dono).put(
            f"/gastos/{movido['id']}", json=_corpo_gasto("40.00", dia_b)
        ),
        lambda: api.como(convidado).put(
            f"/gastos/{movido['id']}", json=_corpo_gasto("25.00", dia_c)
        ),
    )

    if primeiro == "para_b":
        primeira, segunda = para_b, para_c
    else:
        primeira, segunda = para_c, para_b
    assert primeira.status_code == 200, primeira.text
    assert segunda.status_code in (200, 409), segunda.text
    vale = segunda if segunda.status_code == 200 else primeira
    if vale is para_b:
        dia_final, valor_final = dia_b, Decimal("40.00")
    else:
        dia_final, valor_final = dia_c, Decimal("25.00")
    assert Decimal(str(vale.json()["valor"])) == valor_final

    assert _gastos_por_id(api, v["ciclo"]) == {
        movido["id"]: (dia_final, valor_final),
        fica_a["id"]: (dia_a, Decimal("10.00")),
        fica_c["id"]: (dia_c, Decimal("5.00")),
    }
    gasto_total, saldos = _confere_contas(api, v["ciclo"])
    assert gasto_total == Decimal("15.00") + valor_final
    assert saldos[dia_a] == Decimal("90.00")


@pytest.mark.parametrize("primeiro", ["editar", "apagar"])
def test_editar_o_valor_enquanto_o_gasto_e_apagado(api, monkeypatch, primeiro):
    """(9) `PUT /gastos/{id}` (30,00 → 45,00) junto com `DELETE /gastos/{id}`.

    O convidado edita e o dono apaga (contas diferentes para fixar a ordem,
    uma rodada em cada). Com o PUT primeiro, o DELETE relê o gasto com trava
    e devolve ao dia e à viagem o valor novo (45,00), não o da foto antiga
    (30,00); com o DELETE primeiro, o PUT não acha o gasto e recebe 404.
    Nos dois o gasto some e as contas fecham.
    """
    dono = api.usuario("dono")
    convidado = api.usuario("convidado")
    v = _viagem(api, dono)
    _convidar(api, v["ciclo"], convidado)
    dia_a, dia_b = v["dias"]
    gasto = _gasto(api.como(dono), dia_a, "30.00")
    fica_a = _gasto(api.como(dono), dia_a, "10.00")
    fica_b = _gasto(api.como(dono), dia_b, "5.00")
    barreira = _Barreira(
        monkeypatch, primeiro=convidado if primeiro == "editar" else dono
    )

    editar, apagar = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(convidado).put(
            f"/gastos/{gasto['id']}", json=_corpo_gasto("45.00")
        ),
        lambda: api.como(dono).delete(f"/gastos/{gasto['id']}"),
    )

    assert apagar.status_code == 204, apagar.text
    if primeiro == "editar":
        assert editar.status_code == 200, editar.text
        assert Decimal(str(editar.json()["valor"])) == Decimal("45.00")
    else:
        assert editar.status_code == 404, editar.text
    assert _gastos_por_id(api, v["ciclo"]) == {
        fica_a["id"]: (dia_a, Decimal("10.00")),
        fica_b["id"]: (dia_b, Decimal("5.00")),
    }
    gasto_total, saldos = _confere_contas(api, v["ciclo"])
    assert gasto_total == Decimal("15.00")
    assert saldos == {dia_a: Decimal("90.00"), dia_b: Decimal("95.00")}


@pytest.mark.parametrize("primeiro", ["gasto", "dia"])
def test_apagar_o_gasto_enquanto_o_dia_dele_e_apagado(api, monkeypatch, primeiro):
    """(10) `DELETE /gastos/{id}` junto com `DELETE /dias/{dia do gasto}`.

    O convidado apaga o gasto e o dono apaga o dia (só o dono apaga dia;
    contas diferentes fixam a ordem, uma rodada em cada). Com o gasto
    primeiro, o `remover_dia` lê com trava os gastos que sobraram e desconta
    só eles (o apagado já foi devolvido); com o dia primeiro, o DELETE do
    gasto não acha mais o gasto e recebe 404. Nos dois o valor sai da
    viagem uma vez só.
    """
    dono = api.usuario("dono")
    convidado = api.usuario("convidado")
    v = _viagem(api, dono)
    _convidar(api, v["ciclo"], convidado)
    dia_a, dia_b = v["dias"]
    gasto = _gasto(api.como(dono), dia_a, "30.00")
    _gasto(api.como(dono), dia_a, "10.00")
    fica_b = _gasto(api.como(dono), dia_b, "5.00")
    barreira = _Barreira(
        monkeypatch, primeiro=convidado if primeiro == "gasto" else dono
    )

    apagar_gasto, apagar_dia = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(convidado).delete(f"/gastos/{gasto['id']}"),
        lambda: api.como(dono).delete(f"/dias/{dia_a}"),
    )

    assert apagar_dia.status_code == 204, apagar_dia.text
    if primeiro == "gasto":
        assert apagar_gasto.status_code == 204, apagar_gasto.text
    else:
        assert apagar_gasto.status_code == 404, apagar_gasto.text
    assert _gastos_por_id(api, v["ciclo"]) == {fica_b["id"]: (dia_b, Decimal("5.00"))}
    gasto_total, saldos = _confere_contas(api, v["ciclo"])
    assert gasto_total == Decimal("5.00")
    assert saldos == {dia_b: Decimal("95.00")}


# ---------------------------------------------------- esqueci minha senha

PRAZO_REDEFINICAO = 15


def _usuario_com_senha(api: _Api, papel: str, senha: str) -> tuple[str, str]:
    from services import auth_service

    user_id = api.usuario(papel)
    with api.engine.begin() as conexao:
        conexao.execute(
            text("UPDATE users SET senha_hash = :hash WHERE id = :id"),
            {"hash": auth_service._hash_senha(senha), "id": user_id},
        )
    return user_id, f"{user_id}@example.com"


def _pedir_codigo(api: _Api, user_id: str, email: str, monkeypatch) -> str:
    from services import email_service

    monkeypatch.setenv("EMAIL_REMETENTE", "SoftSpend <nao-responda@softspend.com.br>")
    enviados = []
    monkeypatch.setattr(
        email_service,
        "enviar_codigo_redefinicao",
        lambda para, nome, codigo, minutos: enviados.append(
            (para, nome, codigo, minutos)
        ),
    )

    resposta = api.como(user_id).post("/auth/senha/esqueci", json={"email": email})
    assert resposta.status_code == 202, resposta.text
    assert len(enviados) == 1
    assert enviados[0][0] == email
    return enviados[0][2]


def _tentativas_do_codigo(api: _Api, user_id: str) -> int | None:
    with api.engine.connect() as conexao:
        return conexao.execute(
            text(
                "SELECT tentativas FROM codigos_redefinicao_senha "
                "WHERE user_id = :id"
            ),
            {"id": user_id},
        ).scalar()


def _redefinir(api: _Api, user_id: str, email: str, codigo: str, senha: str):
    return api.como(user_id).post(
        "/auth/senha/redefinir",
        json={"email": email, "codigo": codigo, "nova_senha": senha},
    )


def _em_paralelo(pedidos, prazo=PRAZO_REDEFINICAO):
    """Roda os pedidos em threads; um pedido preso além do prazo falha o caso."""
    executor = ThreadPoolExecutor(max_workers=len(pedidos))
    try:
        futuros = [executor.submit(pedido) for pedido in pedidos]
        _, pendentes = wait(futuros, timeout=prazo)
        if pendentes:
            pytest.fail(f"Pedido pendurado por mais de {prazo} s (trava presa?)")
        respostas = [futuro.result() for futuro in futuros]
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    for resposta in respostas:
        assert resposta.status_code != 500, resposta.text
    return respostas


def _barreira_em(monkeypatch, modulo, nome: str, total: int):
    """Alinha as `total` primeiras chamadas da função e deixa as demais passar."""
    original = getattr(modulo, nome)
    barreira = threading.Barrier(total, timeout=ESPERA_BARREIRA)
    trava = threading.Lock()
    chamadas = [0]

    def com_barreira(*args, **kwargs):
        with trava:
            chamadas[0] += 1
            segurar = chamadas[0] <= total
        if segurar:
            barreira.wait()
        return original(*args, **kwargs)

    monkeypatch.setattr(modulo, nome, com_barreira)
    return barreira, chamadas


def test_vinte_tentativas_erradas_juntas_nao_passam_de_cinco(api, monkeypatch):
    """20 `POST /auth/senha/redefinir` errados ao mesmo tempo: só 5 contam.

    A barreira fica na entrada de `_contar_tentativa`, depois de todos terem
    lido o código e antes do UPDATE `tentativas < 5`: a rajada chega de fato
    junta à trava do InnoDB. No fim a contagem vale 5 e nem o código certo
    entra mais.
    """
    from services import redefinicao_senha_service as srv

    user_id, email = _usuario_com_senha(api, "senha", "Senha123!")
    codigo = _pedir_codigo(api, user_id, email, monkeypatch)
    base = int(codigo)
    errados = [f"{(base + n) % 1_000_000:06d}" for n in range(1, 21)]
    barreira, chamadas = _barreira_em(
        monkeypatch, srv, "_contar_tentativa", len(errados)
    )

    respostas = _em_paralelo(
        [
            lambda errado=errado: _redefinir(
                api, user_id, email, errado, "Nova#Senha9"
            )
            for errado in errados
        ]
    )

    assert not barreira.broken, "algum pedido não chegou à contagem"
    assert chamadas[0] == len(errados)
    assert [resposta.status_code for resposta in respostas] == [400] * len(errados)
    for resposta in respostas:
        assert resposta.json()["error"] == "invalid_reset_code"
    assert _tentativas_do_codigo(api, user_id) == 5

    certo = _redefinir(api, user_id, email, codigo, "Nova#Senha9")
    assert certo.status_code == 400, certo.text
    assert certo.json()["error"] == "invalid_reset_code"
    assert _tentativas_do_codigo(api, user_id) == 5


def test_dois_pedidos_com_o_codigo_certo_ao_mesmo_tempo_so_um_troca(
    api, monkeypatch
):
    """Dois usos do código certo ao mesmo tempo: exatamente um troca a senha.

    A barreira fica na entrada de `_trocar_senha`, antes do `SELECT ... FOR
    UPDATE`: um pedido trava e apaga a linha; o outro, que já tinha conferido o
    mesmo código, relê com trava, não a acha mais e recebe o mesmo
    `invalid_reset_code` de um código já usado.
    """
    from services import redefinicao_senha_service as srv

    user_id, email = _usuario_com_senha(api, "senha", "Senha123!")
    codigo = _pedir_codigo(api, user_id, email, monkeypatch)
    senhas = ["Primeira#Senha9", "Segunda#Senha9"]
    barreira, chamadas = _barreira_em(monkeypatch, srv, "_trocar_senha", 2)

    respostas = _em_paralelo(
        [
            lambda senha=senha: _redefinir(api, user_id, email, codigo, senha)
            for senha in senhas
        ]
    )

    assert not barreira.broken, "algum pedido não chegou à troca da senha"
    assert chamadas[0] == 2
    assert sorted(resposta.status_code for resposta in respostas) == [204, 400], [
        resposta.text for resposta in respostas
    ]
    venceu = respostas[0].status_code == 204
    senha_vencedora = senhas[0] if venceu else senhas[1]
    recusada = respostas[1] if venceu else respostas[0]
    assert recusada.json()["error"] == "invalid_reset_code"
    assert _tentativas_do_codigo(api, user_id) is None

    login = api.como(user_id).post(
        "/auth/login", json={"email": email, "senha": senha_vencedora}
    )
    assert login.status_code == 200, login.text


# ---------------------------------------------------- sessões e refresh token
#
# `_Barreira` alinha as travas da viagem; aqui a trava que importa é a da
# linha do refresh token, tanto no refresh quanto no logout. A forma é a
# mesma: os dois pedidos esperam um pelo outro logo antes da trava, quem a
# pega primeiro a segura um instante e o outro fica de fato esperando na
# fila do InnoDB.


class _BarreiraAuth:
    """Alinha a primeira trava da linha do refresh token de cada pedido.

    Tanto o refresh quanto o logout começam por
    `buscar_refresh_token_por_hash(..., para_update=True)`. A barreira fica
    só nessa chamada: as duas primeiras esperam uma pela outra e quem pega a
    trava a segura um instante. Chamadas sem trava, ou uma segunda chamada do
    mesmo pedido, passam direto.

    `primeiro` é "refresh" ou "logout": esse pedido executa a trava antes; o
    outro só chama a dele quando o primeiro já está com a trava. Sem
    `primeiro` (dois refreshes), os dois saem juntos da barreira e quem o
    InnoDB escolher segura a linha por um instante.

    A operação não aparece nos argumentos do repositório. Para não embrulhar
    `refresh_access_token`/`logout` só para marcá-la, ela é lida da pilha de
    chamada: `_rotacionar` é o refresh e `logout` é o logout. Se esse caminho
    mudar, a chamada passa direto e o caso falha em `chegaram`, deixando
    claro que a corrida não foi montada.
    """

    def __init__(self, monkeypatch, primeiro: str | None = None):
        from repositories import auth_repository

        self.barreira = threading.Barrier(2, timeout=ESPERA_BARREIRA)
        self.primeiro = primeiro
        self._primeiro_travou = threading.Event()
        self._lock = threading.Lock()
        self._restantes = 0
        self.chegaram = 0
        entrou = object()

        original_buscar = auth_repository.buscar_refresh_token_por_hash

        def buscar_refresh_token_por_hash(db, token_hash, para_update=False):
            if not para_update or db.info.get(entrou):
                return original_buscar(db, token_hash, para_update=para_update)
            operacao = {
                "_rotacionar": "refresh",
                "logout": "logout",
            }.get(sys._getframe(1).f_code.co_name)
            if operacao is None:
                return original_buscar(db, token_hash, para_update=True)
            db.info[entrou] = True
            return self._na_vez(
                lambda: original_buscar(db, token_hash, para_update=True),
                operacao,
            )

        monkeypatch.setattr(
            auth_repository,
            "buscar_refresh_token_por_hash",
            buscar_refresh_token_por_hash,
        )

    def ligar(self):
        with self._lock:
            self._restantes = 2

    def _na_vez(self, travar, quem):
        with self._lock:
            segurar = self._restantes > 0
            if segurar:
                self._restantes -= 1
                self.chegaram += 1
        if not segurar:
            return travar()
        try:
            self.barreira.wait()
        except threading.BrokenBarrierError:
            pass
        if self.primeiro is not None and quem != self.primeiro:
            # O pedido daqui fica atrás até o primeiro estar com a trava.
            self._primeiro_travou.wait(ESPERA_BARREIRA)
        resultado = travar()
        if quem == self.primeiro:
            self._primeiro_travou.set()
        time.sleep(SEGURA_TRAVA)
        return resultado


def _login_de_verdade(api: _Api, user_id: str, email: str, senha: str) -> dict:
    resposta = api.como(user_id).post(
        "/auth/login", json={"email": email, "senha": senha}
    )
    assert resposta.status_code == 200, resposta.text
    return resposta.json()


def _refresh(api: _Api, user_id: str, refresh_token: str):
    return api.como(user_id).post(
        "/auth/refresh", json={"refresh_token": refresh_token}
    )


def _logout(api: _Api, user_id: str, refresh_token: str):
    return api.como(user_id).post(
        "/auth/logout", json={"refresh_token": refresh_token}
    )


def _linhas_refresh_tokens(api: _Api, user_id: str) -> list[dict]:
    with api.engine.connect() as conexao:
        return list(
            conexao.execute(
                text(
                    "SELECT token_hash, session_id, revoked_at, expires_at "
                    "FROM refresh_tokens WHERE user_id = :id"
                ),
                {"id": user_id},
            ).mappings()
        )


def _hash_refresh(refresh_token: str) -> str:
    from services import auth_service

    return auth_service._hash_token(refresh_token)


def _sessao_esta_ativa(api: _Api, session_id: str, user_id: str) -> bool:
    from repositories import auth_repository

    sessao = sessionmaker(bind=api.engine)()
    try:
        return auth_repository.sessao_ativa(sessao, session_id, user_id)
    finally:
        sessao.close()


def test_dois_refresh_com_o_mesmo_token_dentro_da_janela(api, monkeypatch):
    """Dois `/auth/refresh` com o mesmo token: os dois entram na janela.

    Um pedido trava a linha e rotaciona; o outro espera no InnoDB, relê o
    `revoked_at` recém-gravado e cai na janela de tolerância. Os dois pares
    novos ficam na mesma sessão e só o token reapresentado fica revogado.
    """
    monkeypatch.delenv("REFRESH_REUSE_GRACE_SECONDS", raising=False)
    user_id, email = _usuario_com_senha(api, "refresh", "Senha123!")
    sessao = _login_de_verdade(api, user_id, email, "Senha123!")
    barreira = _BarreiraAuth(monkeypatch)

    primeiro, segundo = _ao_mesmo_tempo(
        barreira,
        lambda: _refresh(api, user_id, sessao["refresh_token"]),
        lambda: _refresh(api, user_id, sessao["refresh_token"]),
    )

    assert primeiro.status_code == 200, primeiro.text
    assert segundo.status_code == 200, segundo.text
    novos = [primeiro.json()["refresh_token"], segundo.json()["refresh_token"]]
    assert len(set(novos)) == 2
    assert sessao["refresh_token"] not in novos

    linhas = _linhas_refresh_tokens(api, user_id)
    por_hash = {linha["token_hash"]: linha for linha in linhas}
    hash_usado = _hash_refresh(sessao["refresh_token"])
    hashes_novos = [_hash_refresh(token) for token in novos]
    assert hash_usado in por_hash
    assert all(hash_novo in por_hash for hash_novo in hashes_novos)

    session_id = por_hash[hash_usado]["session_id"]
    assert {por_hash[hash_novo]["session_id"] for hash_novo in hashes_novos} == {
        session_id
    }
    assert _sessao_esta_ativa(api, session_id, user_id)
    revogados = [
        linha["token_hash"] for linha in linhas if linha["revoked_at"] is not None
    ]
    assert revogados == [hash_usado]


def test_dois_refresh_com_o_mesmo_token_sem_janela_revoga_tudo(api, monkeypatch):
    """Com a janela desligada, um refresh vence e o outro derruba a conta.

    A segunda apresentação do mesmo token é reuso fora da tolerância: exatamente
    um pedido recebe o par novo e o outro recebe 401, com todas as sessões da
    conta revogadas — inclusive uma segunda sessão aberta antes da corrida.
    """
    monkeypatch.setenv("REFRESH_REUSE_GRACE_SECONDS", "0")
    from services import auth_service

    # O segundo login tem de abrir outra sessão mesmo se a máquina/local de
    # desenvolvimento tiver a variável de revogar sessões antigas ligada.
    monkeypatch.setattr(
        auth_service, "REVOKE_OLD_REFRESH_TOKENS_ON_LOGIN", False
    )
    user_id, email = _usuario_com_senha(api, "refresh", "Senha123!")
    sessao = _login_de_verdade(api, user_id, email, "Senha123!")
    _login_de_verdade(api, user_id, email, "Senha123!")
    barreira = _BarreiraAuth(monkeypatch)

    respostas = _ao_mesmo_tempo(
        barreira,
        lambda: _refresh(api, user_id, sessao["refresh_token"]),
        lambda: _refresh(api, user_id, sessao["refresh_token"]),
    )

    assert sorted(resposta.status_code for resposta in respostas) == [200, 401], [
        resposta.text for resposta in respostas
    ]
    linhas = _linhas_refresh_tokens(api, user_id)
    # O login da sessão usada, o login da outra sessão e o refresh novo do
    # vencedor. O perdedor não grava par nenhum.
    assert len(linhas) == 3
    assert len({linha["session_id"] for linha in linhas}) == 2
    assert all(linha["revoked_at"] is not None for linha in linhas)
    for session_id in {linha["session_id"] for linha in linhas}:
        assert not _sessao_esta_ativa(api, session_id, user_id)


@pytest.mark.parametrize("primeiro", ["refresh", "logout"])
def test_logout_e_refresh_do_mesmo_token_ao_mesmo_tempo(
    api, monkeypatch, primeiro
):
    """`POST /auth/logout` correndo com `POST /auth/refresh` do mesmo token.

    Os dois começam pela mesma trava da linha do token. Quem chega depois
    espera o primeiro confirmar e relê o estado atual; só então o logout
    revoga a sessão. Em qualquer ordem, quando os dois terminam a sessão tem
    de estar morta — inclusive o refresh token novo emitido se o refresh
    venceu.

    Com o refresh primeiro, o token original é posto no UUID v4 máximo: no
    índice de `session_id`, qualquer UUID v4 novo entra no gap anterior ao
    original. Essa é uma ordenação possível em produção (os UUIDs são
    aleatórios) e foi a que expôs o deadlock; mantê-la recria a condição mais
    desfavorável se o logout voltar a disputar a sessão sem antes travar o
    token, em vez de depender do sorteio dos dois UUIDs.
    """
    monkeypatch.delenv("REFRESH_REUSE_GRACE_SECONDS", raising=False)
    user_id, email = _usuario_com_senha(api, "refresh", "Senha123!")
    sessao = _login_de_verdade(api, user_id, email, "Senha123!")
    if primeiro == "refresh":
        # Trocar o `id` deixa a entrada antiga marcada como apagada no índice
        # de `token_hash` até o purge do InnoDB. Com o mesmo hash, a busca
        # passaria por ela e travaria também o gap, um deadlock que a API nunca
        # tem (lá o `id` não muda). O hash novo tira a entrada do caminho.
        token_novo = f"refresh-{uuid.uuid4().hex}"
        with api.engine.begin() as conexao:
            atualizados = conexao.execute(
                text(
                    "UPDATE refresh_tokens "
                    "SET id = :id_alto, token_hash = :hash_novo "
                    "WHERE token_hash = :hash"
                ),
                {
                    "id_alto": "ffffffff-ffff-4fff-bfff-ffffffffffff",
                    "hash_novo": _hash_refresh(token_novo),
                    "hash": _hash_refresh(sessao["refresh_token"]),
                },
            ).rowcount
        assert atualizados == 1
        sessao["refresh_token"] = token_novo
    barreira = _BarreiraAuth(monkeypatch, primeiro=primeiro)

    refresh, logout = _ao_mesmo_tempo(
        barreira,
        lambda: _refresh(api, user_id, sessao["refresh_token"]),
        lambda: _logout(api, user_id, sessao["refresh_token"]),
    )

    assert logout.status_code == 204, logout.text
    if primeiro == "refresh":
        assert refresh.status_code == 200, refresh.text
    else:
        assert refresh.status_code == 401, refresh.text

    linhas = _linhas_refresh_tokens(api, user_id)
    por_hash = {linha["token_hash"]: linha for linha in linhas}
    hash_usado = _hash_refresh(sessao["refresh_token"])
    assert hash_usado in por_hash
    assert linhas
    assert all(linha["revoked_at"] is not None for linha in linhas)

    session_id = por_hash[hash_usado]["session_id"]
    assert not _sessao_esta_ativa(api, session_id, user_id)
    assert _refresh(api, user_id, sessao["refresh_token"]).status_code == 401
    if refresh.status_code == 200:
        assert (
            _refresh(api, user_id, refresh.json()["refresh_token"]).status_code
            == 401
        )


# -------------------------------------- insert, IntegrityError e releitura
#
# Os três casos abaixo não têm uma linha pré-existente para travar. A corrida
# depende de as duas transações tirarem a foto do REPEATABLE READ antes de
# qualquer commit: a barreira fica depois da primeira leitura (que devolveu
# "não existe"), segurando o pedido ali até o outro também ter lido. Só então
# os dois partem para o insert.


def _barreira_depois_da_leitura(monkeypatch, modulo, nome: str, total: int = 2):
    """Alinha as `total` primeiras chamadas depois da leitura original.

    Diferente de `_barreira_em` (que espera antes de chamar a função), aqui a
    consulta já rodou quando os pedidos se esperam: as duas fotos do
    REPEATABLE READ foram tiradas antes de qualquer insert. As chamadas
    seguintes — a releitura com `FOR UPDATE` depois do `IntegrityError`, por
    exemplo — passam direto.
    """
    original = getattr(modulo, nome)
    barreira = threading.Barrier(total, timeout=ESPERA_BARREIRA)
    trava = threading.Lock()
    alinhadas = [0]

    def com_barreira(*args, **kwargs):
        resultado = original(*args, **kwargs)
        with trava:
            segurar = alinhadas[0] < total
            if segurar:
                alinhadas[0] += 1
        if segurar:
            barreira.wait()
        return resultado

    monkeypatch.setattr(modulo, nome, com_barreira)
    return barreira, alinhadas


def test_primeiras_consultas_da_assinatura_ao_mesmo_tempo(api, monkeypatch):
    """Dois `GET /api/assinatura` de uma conta sem linha: um token só.

    As duas primeiras buscas devolvem vazio na foto antiga do REPEATABLE
    READ. Uma gravação vence o unique de `user_id`; a outra recebe
    `IntegrityError` e releê com trava, devolvendo o mesmo
    `app_account_token` em vez de criar outro.
    """
    from services import assinatura_service

    user_id = api.usuario("assinatura")
    barreira, alinhadas = _barreira_depois_da_leitura(
        monkeypatch, assinatura_service, "buscar"
    )

    respostas = _em_paralelo(
        [
            lambda: api.como(user_id).get("/api/assinatura"),
            lambda: api.como(user_id).get("/api/assinatura"),
        ],
        prazo=PRAZO_CASO,
    )

    assert not barreira.broken, "um dos pedidos não fez a primeira busca"
    assert alinhadas[0] == 2
    assert [resposta.status_code for resposta in respostas] == [200, 200], [
        resposta.text for resposta in respostas
    ]
    tokens = [resposta.json()["app_account_token"] for resposta in respostas]
    assert tokens[0] == tokens[1]

    with api.engine.connect() as conexao:
        gravados = list(
            conexao.execute(
                text(
                    "SELECT app_account_token FROM assinaturas "
                    "WHERE user_id = :id"
                ),
                {"id": user_id},
            ).scalars()
        )
    assert gravados == [tokens[0]]


def test_mesma_fatura_importada_gravada_ao_mesmo_tempo(api, monkeypatch):
    """Dois `POST /api/faturas` iguais: um cartão, uma fatura e 3 compras.

    A fatura tem 3 compras, duas idênticas no mesmo dia (a ordem entre
    iguais entra no `transaction_id`). As duas buscas pelo cartão acontecem
    antes de qualquer commit; quem perde o unique refaz a gravação uma vez e
    enxerga o que o vencedor gravou. Uma resposta 409 com "tente de novo"
    também é aceita: ela é o conflito previsto quando a refaz esbarra de
    novo, e a gravação pode ser repetida pelo cliente.
    """
    from services import fatura_service

    user_id = api.usuario("fatura")
    corpo = {
        "emissor": "Banco Teste",
        "final_cartao": "1234",
        "vencimento": "2026-10-20",
        "total_fatura": "200.00",
        "compras": [
            {
                "indice": 0,
                "data": "2026-10-02",
                "descricao": "SUPERMERCADO X",
                "valor": "100.00",
            },
            {
                "indice": 1,
                "data": "2026-10-03",
                "descricao": "PADARIA Y",
                "valor": "50.00",
            },
            {
                "indice": 2,
                "data": "2026-10-03",
                "descricao": "PADARIA Y",
                "valor": "50.00",
            },
        ],
    }
    barreira, alinhadas = _barreira_depois_da_leitura(
        monkeypatch, fatura_service, "_buscar_cartao"
    )

    respostas = _em_paralelo(
        [
            lambda: api.como(user_id).post("/api/faturas", json=corpo),
            lambda: api.como(user_id).post("/api/faturas", json=corpo),
        ],
        prazo=PRAZO_CASO,
    )

    assert not barreira.broken, "um dos pedidos não buscou o cartão"
    assert alinhadas[0] == 2
    assert sorted(resposta.status_code for resposta in respostas) in (
        [200, 200],
        [200, 409],
    ), [resposta.text for resposta in respostas]
    for resposta in respostas:
        if resposta.status_code == 409:
            assert "tente de novo" in resposta.json()["error"]

    boas = [resposta.json() for resposta in respostas if resposta.status_code == 200]
    assert boas
    assert len({corpo_resposta["id"] for corpo_resposta in boas}) == 1
    for corpo_resposta in boas:
        assert len(corpo_resposta["transacoes"]) == 3

    with api.engine.connect() as conexao:
        contagens = conexao.execute(
            text(
                "SELECT "
                "(SELECT COUNT(*) FROM credit_card_accounts "
                " WHERE user_id = :id AND origem = 'FATURA'), "
                "(SELECT COUNT(*) FROM credit_card_bills WHERE user_id = :id), "
                "(SELECT COUNT(*) FROM credit_card_transactions WHERE user_id = :id), "
                "(SELECT COUNT(DISTINCT transaction_id) FROM credit_card_transactions "
                " WHERE user_id = :id)"
            ),
            {"id": user_id},
        ).one()
    assert tuple(contagens) == (1, 1, 3, 3)


def test_dois_gastos_iguais_casando_a_mesma_compra_ao_mesmo_tempo(api, monkeypatch):
    """Dois `POST /dias/{id}/gastos` do mesmo valor e dia, uma compra na fatura.

    É o app sincronizando duas compras iguais. Os dois pedidos param na
    `_Barreira` depois da leitura sem trava do dia: as duas fotos do
    REPEATABLE READ são de antes de qualquer vínculo. Quem pega a trava da
    viagem primeiro casa o gasto com a compra; o outro, ao receber a trava,
    ainda vê a compra livre na foto antiga, e o insert do vínculo esbarra no
    único `uix_expense_match_transaction`. Antes isso desfazia o pedido
    inteiro (500 e gasto perdido); agora só o vínculo é desfeito e o segundo
    gasto fica `PENDENTE`.
    """
    dono = api.usuario("dono")
    v = _viagem(api, dono, dias=1)
    (dia,) = v["dias"]
    fatura = api.como(dono).post(
        "/api/faturas",
        json={
            "emissor": "Banco Teste",
            "final_cartao": "4321",
            "vencimento": "2026-11-20",
            "total_fatura": "42.00",
            "compras": [
                {
                    "indice": 0,
                    "data": "2026-11-01",
                    "descricao": "ALMOCO",
                    "valor": "42.00",
                }
            ],
        },
    )
    assert fatura.status_code == 200, fatura.text
    barreira = _Barreira(monkeypatch)

    primeira, segunda = _ao_mesmo_tempo(
        barreira,
        lambda: api.como(dono).post(
            f"/dias/{dia}/gastos", json=_corpo_gasto("42.00") | {"client_id": "g-a"}
        ),
        lambda: api.como(dono).post(
            f"/dias/{dia}/gastos", json=_corpo_gasto("42.00") | {"client_id": "g-b"}
        ),
    )

    assert primeira.status_code == 200, primeira.text
    assert segunda.status_code == 200, segunda.text
    assert primeira.json()["id"] != segunda.json()["id"]
    assert sorted(
        resposta.json()["open_finance_status"] for resposta in (primeira, segunda)
    ) == ["AUTO_MATCHED", "PENDENTE"]
    gastos = _gastos(api, v["ciclo"])
    assert sorted(cid for _, _, cid, _ in gastos) == ["g-a", "g-b"]
    gasto_total, saldos = _confere_contas(api, v["ciclo"])
    assert gasto_total == Decimal("84.00")
    assert saldos == {dia: Decimal("16.00")}

    with api.engine.connect() as conexao:
        vinculos = list(
            conexao.execute(
                text(
                    "SELECT m.gasto_id FROM expense_transaction_matches m "
                    "JOIN credit_card_transactions t "
                    "ON m.cartao_transacao_id = t.id WHERE t.user_id = :id"
                ),
                {"id": dono},
            ).scalars()
        )
    vinculado = next(
        resposta.json()["id"]
        for resposta in (primeira, segunda)
        if resposta.json()["open_finance_status"] == "AUTO_MATCHED"
    )
    assert vinculos == [vinculado]


def test_dois_cadastros_com_o_mesmo_email_ao_mesmo_tempo(api, monkeypatch):
    """Dois `POST /auth/register` com o mesmo e-mail: um 200 e um 409.

    Os usuários são diferentes de propósito: o único conflito possível é o
    e-mail, então o perdedor da corrida precisa responder `409 email_in_use`
    (não o 400 genérico de "e-mail ou nome de usuário").
    """
    from repositories import auth_repository

    marca = uuid.uuid4().hex[:10]
    email = f"cadastro-corrida-{marca}@example.com"
    usernames = [f"cad_a_{marca}", f"cad_b_{marca}"]

    def cadastrar(username: str):
        return api.como("cadastro").post(
            "/auth/register",
            json={
                "nome": "Cadastro",
                "username": username,
                "email": email,
                "senha": "Senha123!",
            },
        )

    try:
        barreira, alinhadas = _barreira_depois_da_leitura(
            monkeypatch, auth_repository, "buscar_por_email"
        )

        respostas = _em_paralelo(
            [lambda: cadastrar(usernames[0]), lambda: cadastrar(usernames[1])],
            prazo=PRAZO_CASO,
        )

        assert not barreira.broken, "um dos pedidos não buscou o e-mail"
        assert alinhadas[0] == 2
        assert sorted(resposta.status_code for resposta in respostas) == [200, 409], [
            resposta.text for resposta in respostas
        ]
        recusado = next(
            resposta for resposta in respostas if resposta.status_code == 409
        )
        assert recusado.json()["error"] == "email_in_use"

        with api.engine.connect() as conexao:
            contas = conexao.execute(
                text("SELECT COUNT(*) FROM users WHERE email = :email"),
                {"email": email},
            ).scalar_one()
        assert contas == 1
    finally:
        # O cadastro nasceu neste caso e não é rastreado por `api.usuario`;
        # apagar a conta leva os refresh tokens dela pela cascata da FK.
        with api.engine.begin() as conexao:
            conexao.execute(
                text("DELETE FROM users WHERE email = :email"), {"email": email}
            )
