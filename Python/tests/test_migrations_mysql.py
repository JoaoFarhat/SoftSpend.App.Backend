"""Migrations do Alembic num MySQL de verdade (job `migrations-mysql` do CI).

O resto da suíte usa SQLite, mas o merge na `main` aplica a migration direto
no MySQL da produção — o ramo MySQL do backfill de `dias.data_dia`
(`b8e4d2f6a1c3`, `IF(HOUR(data) >= 11, ...)`) nunca tinha rodado num MySQL
antes de ir para o ar. Sem `MYSQL_TESTE_URL` o teste pula inteiro, então
nada muda no Windows/dev local. O mesmo banco cobre as reservas e devoluções
dos tetos de IA e de e-mail: o `CLIENT_FOUND_ROWS` que escondia a recusa e as
filas de trava das rajadas concorrentes só aparecem num MySQL de verdade.

Cenário (mesma ideia do `test_migration_backfill_pela_hora_utc_e_downgrade_sem_perda`
em `test_data_do_dia.py`, agora pela cadeia inteira do Alembic): sobe o
schema atual com `Base.metadata.create_all`, carimba `head`, desce para
`a7c3e9f1b5d2` (a coluna `data_dia` some), insere dias com `data` em várias
horas UTC, sobe de volta para `head` e confere o `data_dia` calculado pelo
ramo MySQL. Por fim desce até `e8a2b5c7d9f1` e sobe de novo — cobre as
migrations recentes nos dois sentidos.
"""

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager
from datetime import date, datetime

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi import HTTPException
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import Session, sessionmaker

# Fixture `mysql` e a proteção de banco com "teste" no nome ficam no módulo
# comum, usado também pelos `test_travas_mysql_*.py`.
from mysql_teste import PASTA as _PASTA
from mysql_teste import _banco_e_de_teste, mysql  # noqa: F401 (fixture)

_INI = _PASTA / "alembic" / "alembic.ini"

# Os três prazos são curtos para uma trava presa aparecer como teste vermelho,
# não como um job de CI pendurado. O padrão do MySQL é esperar 50 s por trava.
ESPERA_TRAVA = 5
ESPERA_BARREIRA = 5
PRAZO_RAJADA = 15


@contextmanager
def _sessoes_para_rajada(mysql, total: int):
    """Uma sessão por thread, todas no banco da fixture `mysql`.

    O engine da fixture tem o pool padrão do SQLAlchemy (5 conexões + 10 de
    overflow), então numa rajada de 20 threads algumas nem chegariam juntas ao
    InnoDB. Este engine tem conexão suficiente para todas e espera curta por
    trava; o banco e o schema continuam sendo os da fixture.
    """
    engine = create_engine(
        mysql.url,
        pool_size=total,
        max_overflow=0,
        pool_timeout=ESPERA_BARREIRA,
        pool_pre_ping=True,
    )

    @event.listens_for(engine, "connect")
    def _espera_curta(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute(f"SET SESSION innodb_lock_wait_timeout = {ESPERA_TRAVA}")
        cursor.close()

    try:
        # Deixa as `total` conexões prontas no pool: a barreira das threads
        # não fica à mercê do tempo de abrir dezenas de conexões novas.
        with ExitStack() as pilha:
            for _ in range(total):
                conexao = pilha.enter_context(engine.connect())
                conexao.execute(text("SELECT 1"))
        yield sessionmaker(bind=engine)
    finally:
        engine.dispose()


def _em_rajada(total: int, sessoes, operacao):
    """Roda `operacao(db, indice)` em `total` threads soltas pela mesma barreira.

    Cada thread usa a própria sessão. `HTTPException` vira resultado porque
    429 é um desfecho esperado; qualquer outra falha sobe no `result()`, para
    deadlock ou erro de banco não passarem por recusa de cota.
    """
    portao = threading.Barrier(total)

    def trabalhar(indice):
        with sessoes() as db:
            # Abre a conexão antes da barreira: o que corre depois dela é o
            # upsert, não o tempo de chegar no pool e no MySQL.
            db.connection()
            portao.wait(timeout=ESPERA_BARREIRA)
            try:
                operacao(db, indice)
            except HTTPException as exc:
                return ("http", exc.status_code, exc.detail)
            return ("ok", None, None)

    executor = ThreadPoolExecutor(max_workers=total)
    futuros = [executor.submit(trabalhar, indice) for indice in range(total)]
    _, pendentes = wait(futuros, timeout=PRAZO_RAJADA)
    if pendentes:
        executor.shutdown(wait=False, cancel_futures=True)
        pytest.fail(
            f"Rajada pendurada por mais de {PRAZO_RAJADA} s "
            f"({len(pendentes)} de {total} threads)"
        )
    try:
        return [futuro.result() for futuro in futuros]
    finally:
        executor.shutdown(wait=True)


def _inserir_usuario(mysql, user_id: str):
    username = user_id.replace("-", "_")[:50]
    with mysql.begin() as conexao:
        conexao.execute(
            text(
                "INSERT INTO users (id, nome, username, email, senha_hash) "
                "VALUES (:id, 'R', :username, :email, 'hash')"
            ),
            {
                "id": user_id,
                "username": username,
                "email": f"{username}@example.com",
            },
        )


def _n_uso_ia(mysql, user_id: str, tipo: str, dia: date) -> int:
    with mysql.connect() as conexao:
        return conexao.execute(
            text(
                "SELECT n FROM uso_ia WHERE usuario_id = :usuario "
                "AND tipo = :tipo AND dia = :dia"
            ),
            {"usuario": user_id, "tipo": tipo, "dia": dia},
        ).scalar_one()


def _n_uso_email(mysql, escopo: str, dia: date) -> int:
    with mysql.connect() as conexao:
        return conexao.execute(
            text("SELECT n FROM uso_email WHERE escopo = :escopo AND dia = :dia"),
            {"escopo": escopo, "dia": dia},
        ).scalar() or 0


def _config() -> Config:
    return Config(str(_INI))


def _head_atual() -> str:
    """Última migration lida do próprio Alembic, sem constante fixa.

    Com o head fixo o assert do fim do teste ficava vermelho no CI de
    qualquer PR que acrescentasse uma migration (e, se entrasse assim,
    parava o deploy da `main`). Falha com mensagem clara se o grafo
    ramificar e houver mais de uma "última" — nesse caso falta um merge
    entre os ramos das migrations.
    """
    heads = ScriptDirectory.from_config(_config()).get_heads()
    if len(heads) != 1:
        pytest.fail(
            f"O Alembic tem {len(heads)} heads ({sorted(heads)}), não uma "
            "última migration só — falta um merge entre os ramos"
        )
    return heads[0]


def _data_dia_por_client_id(engine) -> dict:
    with engine.connect() as conexao:
        return {
            client_id: data_dia
            for client_id, data_dia in conexao.execute(
                text("SELECT client_id, data_dia FROM dias")
            )
        }


def test_reserva_ate_o_teto_e_429_na_seguinte_num_mysql_de_verdade(
    mysql, monkeypatch
):
    """A reserva que chega exatamente ao teto passa; a seguinte recebe 429.

    É o caso que o `rowcount` com CLIENT_FOUND_ROWS não distingue: a segunda
    reserva termina com `n == teto` e a terceira encontra a linha sem ter vaga.
    """
    monkeypatch.setenv("IA_LIMITE_DIARIO_COMPROVANTE", "2")
    from services import limite_ia

    hoje = date(2026, 12, 18)
    user_id = "user-limite-mysql"
    with mysql.begin() as conexao:
        conexao.execute(
            text(
                "INSERT INTO users (id, nome, username, email, senha_hash) "
                "VALUES ('user-limite-mysql', 'L', 'user_limite_mysql', "
                "'limite-mysql@example.com', 'hash')"
            )
        )

    with Session(mysql) as db:
        limite_ia.contar(db, user_id, limite_ia.COMPROVANTE, hoje=hoje)
        limite_ia.contar(db, user_id, limite_ia.COMPROVANTE, hoje=hoje)
        with pytest.raises(HTTPException) as erro:
            limite_ia.contar(db, user_id, limite_ia.COMPROVANTE, hoje=hoje)
        assert erro.value.status_code == 429

    with mysql.connect() as conexao:
        n = conexao.execute(
            text(
                "SELECT n FROM uso_ia WHERE usuario_id = 'user-limite-mysql' "
                "AND tipo = 'comprovante' AND dia = '2026-12-18'"
            )
        ).scalar_one()
    assert n == 2


def test_teto_de_email_por_conta_e_geral_num_mysql_de_verdade(mysql, monkeypatch):
    """`limite_email`: o caminho com sentinela `teto + 1` só existe no MySQL.

    Reserva que chega ao teto passa; a seguinte da conta é 429
    `daily_email_limit`. A recusa do `geral` desfaz a reserva da conta na
    mesma transação, e o `devolver` desce as duas linhas.
    """
    monkeypatch.setenv("EMAIL_RELATORIO_LIMITE_DIARIO", "2")
    monkeypatch.setenv("EMAIL_RELATORIO_LIMITE_GERAL", "3")
    from services import limite_email

    hoje = date(2026, 12, 21)
    with mysql.begin() as conexao:
        conexao.execute(text("DELETE FROM uso_email WHERE dia = '2026-12-21'"))

    def n(escopo: str) -> int:
        with mysql.connect() as conexao:
            return conexao.execute(
                text(
                    "SELECT n FROM uso_email WHERE escopo = :escopo "
                    "AND dia = '2026-12-21'"
                ),
                {"escopo": escopo},
            ).scalar() or 0

    with Session(mysql) as db:
        limite_email.contar(db, "conta-1", hoje=hoje)
        limite_email.contar(db, "conta-1", hoje=hoje)
        with pytest.raises(HTTPException) as erro:
            limite_email.contar(db, "conta-1", hoje=hoje)
        assert erro.value.detail == limite_email.ERRO_LIMITE_CONTA
        assert (n("conta-1"), n("geral")) == (2, 2)

        limite_email.contar(db, "conta-2", hoje=hoje)
        with pytest.raises(HTTPException) as erro:
            limite_email.contar(db, "conta-2", hoje=hoje)
        assert erro.value.detail == limite_email.ERRO_LIMITE_GERAL
        assert (n("conta-2"), n("geral")) == (1, 3)

        limite_email.devolver(db, "conta-2", hoje)
        assert (n("conta-2"), n("geral")) == (0, 2)


def test_rajada_de_20_reservas_de_ia_respeita_o_teto(mysql, monkeypatch):
    """20 pedidos ao mesmo tempo, teto 5: só 5 reservam; as outras 15 são 429."""
    monkeypatch.setenv("IA_LIMITE_DIARIO_COMPROVANTE", "5")
    from services import limite_ia

    hoje = date(2026, 12, 23)
    user_id = f"rajada-ia-{uuid.uuid4().hex[:12]}"
    _inserir_usuario(mysql, user_id)

    with _sessoes_para_rajada(mysql, 20) as sessoes:
        resultados = _em_rajada(
            20,
            sessoes,
            lambda db, _indice: limite_ia.contar(
                db, user_id, limite_ia.COMPROVANTE, hoje=hoje
            ),
        )

    passaram = [resultado for resultado in resultados if resultado[0] == "ok"]
    recusadas = [resultado for resultado in resultados if resultado[0] == "http"]
    assert len(passaram) == 5
    assert len(recusadas) == 15
    assert {(status, detalhe) for _, status, detalhe in recusadas} == {
        (429, "daily_ai_limit")
    }
    assert _n_uso_ia(mysql, user_id, limite_ia.COMPROVANTE, hoje) == 5


def test_rajada_de_10_emails_respeita_o_teto_geral(mysql, monkeypatch):
    """Cada conta tem vaga de sobra; o teto do servidor segura a rajada em 3.

    Como as 10 contas são diferentes e cada uma pede uma vez, o teto por
    conta (5) nunca é o limitador. As 7 recusas têm de ser do `geral`, sem
    deadlock, e a reserva parcial da conta dessas 7 precisa ter sido desfeita.
    """
    monkeypatch.setenv("EMAIL_RELATORIO_LIMITE_DIARIO", "5")
    monkeypatch.setenv("EMAIL_RELATORIO_LIMITE_GERAL", "3")
    from services import limite_email

    hoje = date(2026, 12, 24)
    with mysql.begin() as conexao:
        conexao.execute(text("DELETE FROM uso_email WHERE dia = :dia"), {"dia": hoje})
    sufixo = uuid.uuid4().hex[:8]
    contas = [f"rajada-email-{sufixo}-{indice}" for indice in range(10)]

    with _sessoes_para_rajada(mysql, 10) as sessoes:
        resultados = _em_rajada(
            10,
            sessoes,
            lambda db, indice: limite_email.contar(db, contas[indice], hoje=hoje),
        )

    passaram = [resultado for resultado in resultados if resultado[0] == "ok"]
    recusadas = [resultado for resultado in resultados if resultado[0] == "http"]
    assert len(passaram) == 3
    assert len(recusadas) == 7
    assert {(status, detalhe) for _, status, detalhe in recusadas} == {
        (429, limite_email.ERRO_LIMITE_GERAL)
    }

    with mysql.connect() as conexao:
        n_geral = conexao.execute(
            text("SELECT n FROM uso_email WHERE escopo = 'geral' AND dia = :dia"),
            {"dia": hoje},
        ).scalar_one()
        total_contas = conexao.execute(
            text(
                "SELECT COALESCE(SUM(n), 0) FROM uso_email "
                "WHERE dia = :dia AND escopo <> 'geral'"
            ),
            {"dia": hoje},
        ).scalar_one()
    assert (n_geral, total_contas) == (3, 3)


def test_cinco_devolucoes_simultaneas_de_ia_zeram_o_contador(mysql, monkeypatch):
    """Cinco `devolver` ao mesmo tempo depois de 5 reservas terminam com `n = 0`."""
    monkeypatch.setenv("IA_LIMITE_DIARIO_COMPROVANTE", "5")
    from services import limite_ia

    hoje = date(2026, 12, 25)
    user_id = f"devolucao-ia-{uuid.uuid4().hex[:12]}"
    _inserir_usuario(mysql, user_id)

    with _sessoes_para_rajada(mysql, 5) as sessoes:
        with sessoes() as db:
            for _ in range(5):
                limite_ia.contar(db, user_id, limite_ia.COMPROVANTE, hoje=hoje)
        assert _n_uso_ia(mysql, user_id, limite_ia.COMPROVANTE, hoje) == 5

        resultados = _em_rajada(
            5,
            sessoes,
            lambda db, _indice: limite_ia.devolver(
                db, user_id, limite_ia.COMPROVANTE, hoje=hoje
            ),
        )

        assert [resultado[0] for resultado in resultados] == ["ok"] * 5
        assert _n_uso_ia(mysql, user_id, limite_ia.COMPROVANTE, hoje) == 0

        # A cota não fica negativa se uma devolução a mais chega depois.
        with sessoes() as db:
            limite_ia.devolver(db, user_id, limite_ia.COMPROVANTE, hoje=hoje)

    assert _n_uso_ia(mysql, user_id, limite_ia.COMPROVANTE, hoje) == 0


def test_cinco_devolucoes_simultaneas_de_email_zeram_os_contadores(
    mysql, monkeypatch
):
    """Cinco `devolver` ao mesmo tempo zeram a conta e o `geral`, sem negativo."""
    monkeypatch.setenv("EMAIL_RELATORIO_LIMITE_DIARIO", "5")
    monkeypatch.setenv("EMAIL_RELATORIO_LIMITE_GERAL", "5")
    from services import limite_email

    hoje = date(2026, 12, 22)
    conta = f"devolucao-email-{uuid.uuid4().hex[:12]}"
    with mysql.begin() as conexao:
        conexao.execute(text("DELETE FROM uso_email WHERE dia = :dia"), {"dia": hoje})

    with _sessoes_para_rajada(mysql, 5) as sessoes:
        with sessoes() as db:
            for _ in range(5):
                limite_email.contar(db, conta, hoje=hoje)
        assert _n_uso_email(mysql, conta, hoje) == 5
        assert _n_uso_email(mysql, limite_email.ESCOPO_GERAL, hoje) == 5

        resultados = _em_rajada(
            5,
            sessoes,
            lambda db, _indice: limite_email.devolver(db, conta, hoje),
        )

        assert [resultado[0] for resultado in resultados] == ["ok"] * 5
        assert _n_uso_email(mysql, conta, hoje) == 0
        assert _n_uso_email(mysql, limite_email.ESCOPO_GERAL, hoje) == 0

        # A cota não fica negativa se uma devolução a mais chega depois.
        with sessoes() as db:
            limite_email.devolver(db, conta, hoje)

    assert _n_uso_email(mysql, conta, hoje) == 0
    assert _n_uso_email(mysql, limite_email.ESCOPO_GERAL, hoje) == 0


def test_migrations_num_mysql_de_verdade(mysql):
    config = _config()
    command.stamp(config, "head")
    command.downgrade(config, "a7c3e9f1b5d2")

    with mysql.begin() as conexao:
        conexao.execute(
            text(
                "INSERT INTO users (id, nome, username, email, senha_hash) "
                "VALUES ('user-m', 'M', 'user_m', 'm@example.com', 'hash')"
            )
        )
        conexao.execute(
            text(
                "INSERT INTO ciclos (id, client_id, valor_total, titulo, "
                "periodo, diaria, id_usuario) VALUES "
                "(1, 'ciclo-m', 700.00, 'Viagem', '21/07 a 25/07', 100.00, "
                "'user-m')"
            )
        )
        conexao.execute(
            text(
                "INSERT INTO dias (client_id, ciclo_id, data) VALUES "
                "('h00', 1, '2026-07-21 00:00:00'), "
                "('h03', 1, '2026-07-21 03:00:00'), "
                "('h10', 1, '2026-07-21 10:00:00'), "
                "('h11', 1, '2026-07-21 11:00:00'), "
                "('h22', 1, '2026-07-21 22:00:00')"
            )
        )
        colunas = {
            coluna["name"]: coluna
            for coluna in inspect(mysql).get_columns("dias")
        }
        if colunas["data"]["nullable"]:
            conexao.execute(
                text(
                    "INSERT INTO dias (client_id, ciclo_id, data) "
                    "VALUES ('sem-data', 1, NULL)"
                )
            )
        # Assinatura de antes da fase 7 (só Apple): sem `loja` nem `google_*`.
        conexao.execute(
            text(
                "INSERT INTO assinaturas (user_id, app_account_token, status, "
                "atualizado_em) VALUES ('user-m', 'token-m', 'active', "
                "'2026-12-01 00:00:00')"
            )
        )

    command.upgrade(config, "head")

    # d3f7b1c5e9a2: a linha antiga fica "apple", sem compra do Google.
    with mysql.connect() as conexao:
        loja, google_status = conexao.execute(
            text(
                "SELECT loja, google_status FROM assinaturas "
                "WHERE user_id = 'user-m'"
            )
        ).one()
    assert (loja, google_status) == ("apple", "none")
    indices = {i["name"]: i for i in inspect(mysql).get_indexes("assinaturas")}
    assert indices["uix_assinatura_google_purchase_token"]["unique"]
    tabelas = inspect(mysql).get_table_names()
    assert "google_notificacoes" in tabelas
    assert "uso_ia" in tabelas
    assert inspect(mysql).get_pk_constraint("uso_email")["constrained_columns"] == [
        "escopo",
        "dia",
    ]
    assert inspect(mysql).get_pk_constraint("uso_ia")["constrained_columns"] == [
        "usuario_id",
        "tipo",
        "dia",
    ]

    # e5b9d3a7c1f4: `cotacoes_dia` com o único (data, moeda); desce e sobe.
    assert "cotacoes_dia" in inspect(mysql).get_table_names()
    with mysql.begin() as conexao:
        conexao.execute(
            text(
                "INSERT INTO cotacoes_dia (data, moeda, venda, criado_em) "
                "VALUES ('2026-12-17', 'PYG', 0.00091830, '2026-12-17 13:00:00'), "
                "('2026-12-25', '---', NULL, '2026-12-28 10:00:00')"
            )
        )
    with mysql.connect() as conexao:
        assert str(
            conexao.execute(
                text("SELECT venda FROM cotacoes_dia WHERE moeda = 'PYG'")
            ).scalar()
        ) == "0.00091830"
    unicos = {
        u["name"]: u["column_names"]
        for u in inspect(mysql).get_unique_constraints("cotacoes_dia")
    }
    assert unicos["uix_cotacao_dia_data_moeda"] == ["data", "moeda"]
    command.downgrade(config, "a3c5e7b9d1f4")
    assert "cotacoes_dia" not in inspect(mysql).get_table_names()
    command.upgrade(config, "head")
    assert "cotacoes_dia" in inspect(mysql).get_table_names()

    # Desce a assinatura do Google e o uso de IA de uma vez: a linha da
    # Apple sobrevive quando as duas migrations sobem de novo.
    command.downgrade(config, "c1e5a7b3d9f2")
    colunas_assinatura = {
        coluna["name"] for coluna in inspect(mysql).get_columns("assinaturas")
    }
    assert "loja" not in colunas_assinatura
    tabelas = inspect(mysql).get_table_names()
    assert "google_notificacoes" not in tabelas
    assert "uso_ia" not in tabelas
    command.upgrade(config, "head")
    with mysql.connect() as conexao:
        assert conexao.execute(
            text("SELECT status FROM assinaturas WHERE user_id = 'user-m'")
        ).scalar() == "active"

    # O corte da heurística (hora UTC >= 11) fica entre h10 e h11.
    esperado = {
        "h00": date(2026, 7, 21),
        "h03": date(2026, 7, 21),
        "h10": date(2026, 7, 21),
        "h11": date(2026, 7, 22),
        "h22": date(2026, 7, 22),
    }
    if colunas["data"]["nullable"]:
        esperado["sem-data"] = None
    assert _data_dia_por_client_id(mysql) == esperado

    # Ida e volta das migrations depois de `e8a2b5c7d9f1` sem erro; o
    # backfill do data_dia se repete igual.
    command.downgrade(config, "e8a2b5c7d9f1")
    command.upgrade(config, "head")

    assert _data_dia_por_client_id(mysql) == esperado
    with mysql.connect() as conexao:
        # c1e5a7b3d9f2: viagem que já existia fica em reais.
        assert (
            conexao.execute(
                text("SELECT moeda FROM ciclos WHERE client_id = 'ciclo-m'")
            ).scalar()
            == "BRL"
        )
        colunas_gasto = {
            coluna["name"] for coluna in inspect(mysql).get_columns("gastos_dia")
        }
        assert {"moeda_original", "valor_original", "cotacao"} <= colunas_gasto
    with mysql.connect() as conexao:
        versao = conexao.execute(
            text("SELECT version_num FROM alembic_version")
        ).scalar()
    assert versao == _head_atual()

    _pluggy_eventos_com_skip_locked(mysql, config)
    _pago_por_vai_e_volta(mysql, config)
    _viagem_compartilhada(mysql, config)
    _ciclo_convites(mysql, config)
    _criado_em_vai_e_volta(mysql, config)


def _criado_em_vai_e_volta(mysql, config):
    """a8d2f4c6e0b3: as duas colunas descem e sobem, sem backfill.

    Gasto e viagem gravados antes da coluna ficam `NULL`; a coluna não tem
    default do servidor (o MySQL não preenche a hora sozinho).
    """
    command.downgrade(config, "e5b9d3a7c1f4")
    for tabela in ("gastos_dia", "ciclos"):
        assert "criado_em" not in {
            c["name"] for c in inspect(mysql).get_columns(tabela)
        }, tabela

    command.upgrade(config, "head")
    for tabela in ("gastos_dia", "ciclos"):
        coluna = next(
            c for c in inspect(mysql).get_columns(tabela) if c["name"] == "criado_em"
        )
        assert coluna["nullable"] is True, tabela
        assert coluna["default"] is None, tabela
        assert "DATETIME" in str(coluna["type"]).upper(), tabela
    with mysql.connect() as conexao:
        assert conexao.execute(
            text(
                "SELECT criado_em FROM gastos_dia WHERE client_id = 'gasto-migracao'"
            )
        ).scalar() is None
        assert conexao.execute(
            text("SELECT criado_em FROM ciclos WHERE client_id = 'ciclo-m'")
        ).scalar() is None

    # Gasto novo sem a hora (INSERT direto) também fica vazio: nada de
    # CURRENT_TIMESTAMP.
    with mysql.begin() as conexao:
        dia_id = conexao.execute(
            text("SELECT id FROM dias WHERE client_id = 'h00'")
        ).scalar_one()
        conexao.execute(
            text(
                "INSERT INTO gastos_dia (client_id, dia_id, titulo, valor, criado_em) "
                "VALUES ('g-hora', :dia, 'Táxi', 30.00, '2026-12-27 15:00:00'), "
                "('g-sem-hora', :dia, 'Táxi', 30.00, NULL)"
            ),
            {"dia": dia_id},
        )
    with mysql.connect() as conexao:
        horas = dict(
            conexao.execute(
                text(
                    "SELECT client_id, criado_em FROM gastos_dia "
                    "WHERE client_id IN ('g-hora', 'g-sem-hora')"
                )
            ).all()
        )
    assert horas == {"g-hora": datetime(2026, 12, 27, 15, 0, 0), "g-sem-hora": None}

    # Desce com a hora gravada: a coluna sai e o gasto fica.
    command.downgrade(config, "e5b9d3a7c1f4")
    with mysql.connect() as conexao:
        assert conexao.execute(
            text("SELECT titulo FROM gastos_dia WHERE client_id = 'g-hora'")
        ).scalar() == "Táxi"
    command.upgrade(config, "head")


def _ciclo_convites(mysql, config):
    """a3c5e7b9d1f4: a tabela vai e volta, e as FKs agem no MySQL.

    Apagar a conta de quem usou o código deixa `usado_por` vazio (`SET NULL`,
    o `usado_em` continua marcando o uso); apagar a viagem leva os convites
    (`CASCADE`).
    """
    command.downgrade(config, "f4b8d2a6c0e3")
    assert "ciclo_convites" not in inspect(mysql).get_table_names()
    assert "ciclo_participantes" in inspect(mysql).get_table_names()
    command.upgrade(config, "head")
    assert "ciclo_convites" in inspect(mysql).get_table_names()

    with mysql.begin() as conexao:
        for user_id in ("user-cd", "user-cc"):
            conexao.execute(
                text(
                    "INSERT INTO users (id, nome, username, email, senha_hash) "
                    "VALUES (:id, 'C', :id, :email, 'hash')"
                ),
                {"id": user_id, "email": f"{user_id}@example.com"},
            )
        conexao.execute(
            text(
                "INSERT INTO ciclos (id, titulo, moeda, id_usuario) "
                "VALUES (9001, 'Convite', 'BRL', 'user-cd')"
            )
        )
        conexao.execute(
            text(
                "INSERT INTO ciclo_convites (ciclo_id, codigo_hmac, criado_em, "
                "expires_at, usado_por, usado_em) VALUES (9001, :h, "
                "'2026-12-21 00:00:00', '2026-12-28 00:00:00', 'user-cc', "
                "'2026-12-21 01:00:00')"
            ),
            {"h": "a" * 64},
        )
        conexao.execute(text("DELETE FROM users WHERE id = 'user-cc'"))

    with mysql.connect() as conexao:
        assert conexao.execute(
            text("SELECT usado_por, usado_em IS NOT NULL FROM ciclo_convites")
        ).one() == (None, 1)

    with mysql.begin() as conexao:
        conexao.execute(text("DELETE FROM ciclos WHERE id = 9001"))
        conexao.execute(text("DELETE FROM users WHERE id = 'user-cd'"))
    with mysql.connect() as conexao:
        assert conexao.execute(text("SELECT COUNT(*) FROM ciclo_convites")).scalar() == 0


def _viagem_compartilhada(mysql, config):
    """f4b8d2a6c0e3: tabela e coluna vão e voltam, e as FKs agem no MySQL.

    Apagar a conta do convidado leva a linha de `ciclo_participantes`
    (`CASCADE`) e deixa o gasto dele com `criado_por` vazio (`SET NULL`).
    """
    command.downgrade(config, "f7a9c3e1b5d4")
    assert "ciclo_participantes" not in inspect(mysql).get_table_names()
    assert "criado_por" not in {
        coluna["name"] for coluna in inspect(mysql).get_columns("gastos_dia")
    }
    command.upgrade(config, "head")
    assert "ciclo_participantes" in inspect(mysql).get_table_names()

    with mysql.begin() as conexao:
        dia_id = conexao.execute(
            text("SELECT id FROM dias WHERE client_id = 'h00'")
        ).scalar_one()
        conexao.execute(
            text(
                "INSERT INTO users (id, nome, username, email, senha_hash) "
                "VALUES ('user-p', 'P', 'user_p', 'p@example.com', 'hash')"
            )
        )
        conexao.execute(
            text(
                "INSERT INTO ciclo_participantes (ciclo_id, user_id, entrou_em) "
                "VALUES (1, 'user-p', '2026-12-21 00:00:00')"
            )
        )
        conexao.execute(
            text(
                "INSERT INTO gastos_dia (client_id, dia_id, titulo, valor, "
                "criado_por) VALUES ('g-p', :dia, 'Café', 5.00, 'user-p')"
            ),
            {"dia": dia_id},
        )
        conexao.execute(text("DELETE FROM users WHERE id = 'user-p'"))

    with mysql.connect() as conexao:
        assert conexao.execute(
            text("SELECT COUNT(*) FROM ciclo_participantes")
        ).scalar() == 0
        assert conexao.execute(
            text("SELECT criado_por FROM gastos_dia WHERE client_id = 'g-p'")
        ).one() == (None,)

    # Desce de novo com o gasto gravado: a coluna sai e o gasto fica.
    command.downgrade(config, "f7a9c3e1b5d4")
    with mysql.connect() as conexao:
        assert conexao.execute(
            text("SELECT titulo FROM gastos_dia WHERE client_id = 'g-p'")
        ).scalar() == "Café"
    command.upgrade(config, "head")


def _pluggy_eventos_com_skip_locked(mysql, config):
    """e5b7c9d1f3a4: a tabela vai e volta, e o `SKIP LOCKED` pula o travado.

    Fica dentro do teste acima porque o fixture `mysql` não roda duas vezes
    no mesmo banco (o `CREATE INDEX ciclo_id` repetido dá 1061).
    """
    from datetime import datetime

    from sqlalchemy.orm import sessionmaker

    from services import pluggy_eventos_service as svc

    command.downgrade(config, "e6a8c1d4b7f0")
    assert "pluggy_eventos" not in inspect(mysql).get_table_names()
    command.upgrade(config, "head")
    assert "pluggy_eventos" in inspect(mysql).get_table_names()

    agora = datetime(2026, 12, 18, 12, 0, 0)
    fabrica = sessionmaker(bind=mysql)
    for event_id in ("ev-0", "ev-1"):
        with fabrica() as db:
            corpo = f'{{"event": "item/updated", "eventId": "{event_id}"}}'.encode()
            assert svc.registrar(
                db, {"event": "item/updated", "eventId": event_id}, corpo, agora
            )
    with fabrica() as db:
        assert not svc.registrar(
            db, {"event": "item/updated", "eventId": "ev-0"}, b"{}", agora
        )

    with fabrica() as a, fabrica() as b:
        # `a` trava o primeiro e não faz commit; `b` pula para o segundo.
        primeiro = svc._candidato(a, agora)
        segundo = svc._candidato(b, agora)
        assert primeiro is not None and segundo is not None
        assert primeiro != segundo
        a.rollback()
        b.rollback()


def _pago_por_vai_e_volta(mysql, config):
    """f7a9c3e1b5d4: a coluna desce e sobe; gasto anterior fica sem marca."""
    command.downgrade(config, "f4a6c8e0b2d4")
    colunas = {c["name"] for c in inspect(mysql).get_columns("gastos_dia")}
    assert "pago_por" not in colunas

    with mysql.begin() as conexao:
        dia_id = conexao.execute(
            text("SELECT id FROM dias WHERE client_id = 'h00'")
        ).scalar_one()
        conexao.execute(
            text(
                "INSERT INTO gastos_dia (client_id, dia_id, titulo, valor, categoria) "
                "VALUES ('gasto-migracao', :dia_id, 'Café', 1.00, 'ALIMENTACAO')"
            ),
            {"dia_id": dia_id},
        )

    command.upgrade(config, "head")
    coluna = next(
        c for c in inspect(mysql).get_columns("gastos_dia") if c["name"] == "pago_por"
    )
    assert coluna["nullable"] is True
    assert coluna["type"].length == 12
    with mysql.connect() as conexao:
        assert conexao.execute(
            text("SELECT pago_por FROM gastos_dia WHERE client_id = 'gasto-migracao'")
        ).scalar() is None


def test_head_atual_e_uma_so_e_nao_e_pai_de_ninguem():
    """Roda sem MySQL: o head é único e fecha a cadeia de versions/."""
    head = _head_atual()
    script = ScriptDirectory.from_config(_config())
    filhos = [
        rev.revision
        for rev in script.walk_revisions()
        if rev.down_revision is not None
        and head
        in (
            rev.down_revision
            if isinstance(rev.down_revision, tuple)
            else (rev.down_revision,)
        )
    ]
    assert not filhos, f"{head} é down_revision de {filhos}"


def test_banco_sem_teste_no_nome_e_recusado():
    assert not _banco_e_de_teste("mysql+pymysql://u:s@127.0.0.1:3306/softspend")


def test_banco_com_teste_no_nome_e_aceito():
    assert _banco_e_de_teste(
        "mysql+pymysql://u:s@127.0.0.1:3306/softspend_teste"
    )


def test_url_sem_banco_e_recusada():
    assert not _banco_e_de_teste("mysql+pymysql://u:s@127.0.0.1:3306")
