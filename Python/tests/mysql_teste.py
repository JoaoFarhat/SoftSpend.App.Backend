"""Infraestrutura comum dos testes que rodam num MySQL de verdade.

Usada por `test_migrations_mysql.py` e pelos `test_travas_mysql_*.py` (job
`migrations-mysql` do CI). Sem `MYSQL_TESTE_URL` os testes que pedem a
fixture pulam, então nada muda no Windows/dev local. Só roda num banco com
"teste" no nome: a fixture faz `create_all` e os testes de migration fazem
`downgrade`, que apagariam as tabelas de um banco de verdade.

Nos testes de corrida, cada caso dispara dois pedidos de verdade pela API,
em duas threads, cada um com a sua sessão e a sua conexão (o `get_db` real,
com o `SessionLocal` apontado para o MySQL). Os dois pedidos param numa
barreira logo antes da primeira trava da viagem — os dois já fizeram as
leituras sem trava, e a foto do REPEATABLE READ de cada um é de antes do
commit do outro — e então correm juntos para a trava; quem a pega segura um
instante, para o outro ficar de fato esperando na fila do InnoDB.

Para não pendurar o CI: `innodb_lock_wait_timeout` curto nas conexões da
API, barreira com prazo e um prazo para cada caso inteiro.
"""

import importlib
import os
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, wait
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi import Header
from fastapi.testclient import TestClient
from sqlalchemy import bindparam, create_engine, event, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from scripts import conferir_saldos

PASTA = Path(__file__).resolve().parents[1]
URL = os.getenv("MYSQL_TESTE_URL")

# Segundos que uma conexão da API espera por uma trava antes de desistir
# (padrão do MySQL: 50). Esperar mais que isso já é defeito.
ESPERA_TRAVA = 5
# Prazo da barreira: se um dos pedidos nunca chegar à trava, o outro segue.
ESPERA_BARREIRA = 5
# Prazo de cada caso inteiro (os dois pedidos).
PRAZO_CASO = 30
# Quanto quem pega a trava a segura antes de seguir.
SEGURA_TRAVA = 0.3
# Prazo dos casos de redefinição de senha, que usam `_em_paralelo` sem a
# barreira de trava da viagem.
PRAZO_REDEFINICAO = 15


def _banco_e_de_teste(url: str) -> bool:
    """Só deixa rodar num banco com "teste" no nome.

    O teste faz `create_all` e `downgrade`, que apagariam as tabelas de um
    banco de verdade se alguém apontar a `MYSQL_TESTE_URL` para ele por
    engano.
    """
    try:
        banco = make_url(url).database
    except Exception:
        return False
    return bool(banco) and "teste" in banco


@pytest.fixture
def mysql(monkeypatch):
    """Banco MySQL com o schema atual (`create_all`).

    O `alembic/env.py` lê a URL de `database.py`: `DATABASE_URL` no ambiente
    cobre o primeiro import, e o `setattr` cobre o módulo já importado por
    outro teste do mesmo processo (o env.py a lê de novo a cada comando).
    """
    if not URL:
        pytest.skip("MYSQL_TESTE_URL não definida (só roda no CI)")
    if not _banco_e_de_teste(URL):
        pytest.fail(
            "MYSQL_TESTE_URL aponta para um banco sem 'teste' no nome "
            f"({make_url(URL).database!r}) — o teste apagaria as tabelas "
            "dele (create_all + downgrade)"
        )
    monkeypatch.syspath_prepend(str(PASTA))
    monkeypatch.setenv("DATABASE_URL", URL)
    import database
    # Sem importar os models o `Base.metadata` fica vazio (quando este teste
    # roda sozinho) e o `create_all` não cria tabela nenhuma.
    import models  # noqa: F401

    monkeypatch.setattr(database, "DATABASE_URL", URL)

    engine = create_engine(URL)
    database.Base.metadata.create_all(engine)
    # Na produção a tabela `dias` nasceu antes do índice composto, então a FK
    # `ciclo_id` tem o índice próprio que o MySQL cria para ela. O `create_all`
    # já nasce com o índice composto e o MySQL o usa para a FK — sem este
    # índice o downgrade (que derruba o composto) falharia só aqui (1553).
    # Como a fixture roda mais de uma vez no mesmo MySQL, cria só se faltar.
    indices_dias = {i["name"] for i in inspect(engine).get_indexes("dias")}
    if "ciclo_id" not in indices_dias:
        with engine.begin() as conexao:
            conexao.execute(text("CREATE INDEX ciclo_id ON dias (ciclo_id)"))
    yield engine
    engine.dispose()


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


def _corpo_gasto(valor: str, dia_id: int | None = None) -> dict:
    corpo = {"titulo": "Almoço", "valor": valor, "categoria": "ALIMENTACAO"}
    if dia_id is not None:
        corpo["dia_id"] = dia_id
    return corpo


def _usuario_com_senha(api: _Api, papel: str, senha: str) -> tuple[str, str]:
    from services import auth_service

    user_id = api.usuario(papel)
    with api.engine.begin() as conexao:
        conexao.execute(
            text("UPDATE users SET senha_hash = :hash WHERE id = :id"),
            {"hash": auth_service._hash_senha(senha), "id": user_id},
        )
    return user_id, f"{user_id}@example.com"
