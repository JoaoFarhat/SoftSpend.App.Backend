"""Fixture `mysql` comum aos testes que rodam num MySQL de verdade.

Usada por `test_migrations_mysql.py` e `test_travas_mysql.py` (job
`migrations-mysql` do CI). Sem `MYSQL_TESTE_URL` os testes que pedem a
fixture pulam, então nada muda no Windows/dev local. Só roda num banco com
"teste" no nome: a fixture faz `create_all` e os testes de migration fazem
`downgrade`, que apagariam as tabelas de um banco de verdade.
"""

import os
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

PASTA = Path(__file__).resolve().parents[1]
URL = os.getenv("MYSQL_TESTE_URL")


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
