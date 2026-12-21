"""Migrations do Alembic num MySQL de verdade (job `migrations-mysql` do CI).

O resto da suíte usa SQLite, mas o merge na `main` aplica a migration direto
no MySQL da produção — o ramo MySQL do backfill de `dias.data_dia`
(`b8e4d2f6a1c3`, `IF(HOUR(data) >= 11, ...)`) nunca tinha rodado num MySQL
antes de ir para o ar. Sem `MYSQL_TESTE_URL` o teste pula inteiro, então
nada muda no Windows/dev local. O mesmo banco cobre a reserva do teto de IA:
o `CLIENT_FOUND_ROWS` que escondia a recusa só aparece num MySQL de verdade.

Cenário (mesma ideia do `test_migration_backfill_pela_hora_utc_e_downgrade_sem_perda`
em `test_data_do_dia.py`, agora pela cadeia inteira do Alembic): sobe o
schema atual com `Base.metadata.create_all`, carimba `head`, desce para
`a7c3e9f1b5d2` (a coluna `data_dia` some), insere dias com `data` em várias
horas UTC, sobe de volta para `head` e confere o `data_dia` calculado pelo
ramo MySQL. Por fim desce até `e8a2b5c7d9f1` e sobe de novo — cobre as
migrations recentes nos dois sentidos.
"""

import os
from datetime import date
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi import HTTPException
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

_PASTA = Path(__file__).resolve().parents[1]
_INI = _PASTA / "alembic" / "alembic.ini"
_URL = os.getenv("MYSQL_TESTE_URL")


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
    """Banco MySQL vazio com o schema atual, já carimbado em `head`.

    O `alembic/env.py` lê a URL de `database.py`: `DATABASE_URL` no ambiente
    cobre o primeiro import, e o `setattr` cobre o módulo já importado por
    outro teste do mesmo processo (o env.py a lê de novo a cada comando).
    """
    if not _URL:
        pytest.skip("MYSQL_TESTE_URL não definida (só roda no CI)")
    if not _banco_e_de_teste(_URL):
        pytest.fail(
            "MYSQL_TESTE_URL aponta para um banco sem 'teste' no nome "
            f"({make_url(_URL).database!r}) — o teste apagaria as tabelas "
            "dele (create_all + downgrade)"
        )
    monkeypatch.syspath_prepend(str(_PASTA))
    monkeypatch.setenv("DATABASE_URL", _URL)
    import database
    # Sem importar os models o `Base.metadata` fica vazio (quando este teste
    # roda sozinho) e o `create_all` não cria tabela nenhuma.
    import models  # noqa: F401

    monkeypatch.setattr(database, "DATABASE_URL", _URL)

    engine = create_engine(_URL)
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
    command.downgrade(config, "e5b7c9d1f3a4")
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
