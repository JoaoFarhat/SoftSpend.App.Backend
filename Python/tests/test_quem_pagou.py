"""Marca de quem pagou o gasto e total "a reembolsar".

Spec `docs/quem-pagou.md`: `pago_por` é opcional e vale `PROPRIO`,
`EMPRESA` ou `ADIANTAMENTO`. Só `PROPRIO` entra em `a_reembolsar`, sempre
pelo `valor` em reais. O app antigo não manda a chave no PUT e não pode
apagar a marca sem querer.

Mesmo padrão de `test_ciclos_resumo.py`: SQLite em `tmp_path`, sessão nova
por requisição e listener no engine para contar os SELECTs da serialização.
"""

import csv
import importlib
import importlib.util
import io
import re
import sys
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, inspect
from sqlalchemy.orm import Session

USER_A = "user-a"


class _Ambiente:
    def __init__(self, app, engine):
        self.app = app
        self.engine = engine
        self.selects = None

        def contar(conn, cursor, statement, parameters, context, executemany):
            if self.selects is not None and statement.lstrip().upper().startswith(
                "SELECT"
            ):
                self.selects.append(statement)

        self._contar = contar
        event.listen(engine, "before_cursor_execute", contar)

    def como(self, user_id: str, **kwargs) -> TestClient:
        from dependencies import get_current_user_id

        self.app.dependency_overrides[get_current_user_id] = lambda: user_id
        return TestClient(self.app, **kwargs)

    @contextmanager
    def medir_selects(self):
        self.selects = []
        try:
            yield self.selects
        finally:
            self.selects = None

    def fechar(self):
        event.remove(self.engine, "before_cursor_execute", self._contar)


@pytest.fixture
def ambiente(monkeypatch, tmp_path):
    from database import Base, get_db
    import limiter as limiter_module
    import models

    monkeypatch.setenv("SECRET_KEY", "access-secret-com-pelo-menos-32-chars!!")
    monkeypatch.setenv(
        "REFRESH_TOKEN_SECRET_KEY", "refresh-secret-com-pelo-menos-32-chars!"
    )
    monkeypatch.delenv("OPEN_FINANCE_ENABLED", raising=False)
    monkeypatch.delenv("BILLING_ENFORCEMENT", raising=False)
    sys.modules.pop("main", None)
    app = importlib.import_module("main").app
    monkeypatch.setattr(limiter_module.limiter, "enabled", False)

    engine = create_engine(f"sqlite:///{tmp_path}/quem-pagou.db")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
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
        db = Session(engine)
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    env = _Ambiente(app, engine)
    try:
        yield env
    finally:
        env.fechar()
        app.dependency_overrides.clear()
        engine.dispose()


def _ciclo_payload(indice: int = 1, **kwargs):
    payload = {
        "client_id": f"ciclo-{indice}",
        "valor_total": "700.00",
        "periodo": "01/11/2026 a 07/11/2026",
        "diaria": "100.00",
        "titulo": "Semana de teste",
    }
    payload.update(kwargs)
    return payload


def _gasto_payload(indice: int = 1, **kwargs):
    payload = {
        "client_id": f"gasto-{indice}",
        "titulo": f"Gasto {indice}",
        "valor": "25.50",
        "categoria": "ALIMENTACAO",
    }
    payload.update(kwargs)
    return payload


def _criar_ciclo(client, indice: int = 1, **kwargs) -> dict:
    resposta = client.post("/ciclos", json=_ciclo_payload(indice, **kwargs))
    assert resposta.status_code == 200, resposta.text
    return resposta.json()


def _criar_dia(client, ciclo_id: int, indice: int = 1, data: str | None = None) -> dict:
    resposta = client.post(
        f"/ciclos/{ciclo_id}/dias",
        json={
            "client_id": f"dia-{indice}",
            "data": data or f"2026-11-{indice:02d}T00:00:00Z",
        },
    )
    assert resposta.status_code == 200, resposta.text
    return resposta.json()


def _criar_gasto(client, dia_id: int, indice: int = 1, **kwargs) -> dict:
    resposta = client.post(
        f"/dias/{dia_id}/gastos", json=_gasto_payload(indice, **kwargs)
    )
    assert resposta.status_code == 200, resposta.text
    return resposta.json()


def _ciclo_e_dia(client, indice: int = 1):
    ciclo = _criar_ciclo(client, indice)
    return ciclo, _criar_dia(client, ciclo["id"], indice)


def _coluna_pago_por(ambiente, gasto_id: int):
    from sqlalchemy import text

    with Session(ambiente.engine) as db:
        return db.execute(
            text("SELECT pago_por FROM gastos_dia WHERE id = :id"),
            {"id": gasto_id},
        ).scalar()


def _texto_pdf(conteudo: bytes) -> str:
    import pypdfium2 as pdfium
    from services.pdfium_seguro import trava_pdfium

    with trava_pdfium:
        documento = pdfium.PdfDocument(conteudo)
        try:
            return "".join(
                documento[i].get_textpage().get_text_bounded()
                for i in range(len(documento))
            )
        finally:
            documento.close()


def _texto_pdf_normalizado(conteudo: bytes) -> str:
    return re.sub(r"\s+", " ", _texto_pdf(conteudo))


def _linhas_csv(conteudo: bytes):
    return list(
        csv.reader(io.StringIO(conteudo.decode("utf-8-sig")), delimiter=";")
    )


def _viagem_com_as_quatro_marcas(client):
    """Viagem com PROPRIO, EMPRESA, ADIANTAMENTO e um gasto sem marca."""
    ciclo, dia = _ciclo_e_dia(client)
    gastos = {
        "proprio": _criar_gasto(
            client,
            dia["id"],
            1,
            titulo="Táxi",
            valor="10.00",
            pago_por="PROPRIO",
        ),
        "empresa": _criar_gasto(
            client,
            dia["id"],
            2,
            titulo="Hotel",
            valor="20.00",
            pago_por="EMPRESA",
        ),
        "adiantamento": _criar_gasto(
            client,
            dia["id"],
            3,
            titulo="Almoço",
            valor="30.00",
            pago_por="ADIANTAMENTO",
        ),
        "sem_marca": _criar_gasto(
            client,
            dia["id"],
            4,
            titulo="Café",
            valor="40.00",
        ),
    }
    return ciclo, dia, gastos


# ------------------------------------------------------------ entrada e saída


@pytest.mark.parametrize("pago_por", ["PROPRIO", "EMPRESA", "ADIANTAMENTO"])
def test_post_com_cada_valor_grava_e_devolve_pago_por(ambiente, pago_por):
    client = ambiente.como(USER_A)
    _, dia = _ciclo_e_dia(client)

    resposta = client.post(
        f"/dias/{dia['id']}/gastos",
        json=_gasto_payload(pago_por=pago_por),
    )

    assert resposta.status_code == 200, resposta.text
    gasto = resposta.json()
    assert gasto["pago_por"] == pago_por
    assert _coluna_pago_por(ambiente, gasto["id"]) == pago_por
    assert client.get(f"/gastos/{gasto['id']}").json()["pago_por"] == pago_por


@pytest.mark.parametrize("pago_por", ["OUTRO", "proprio", "", "PROPRIO "])
def test_post_com_valor_desconhecido_da_422(ambiente, pago_por):
    client = ambiente.como(USER_A)
    _, dia = _ciclo_e_dia(client)

    resposta = client.post(
        f"/dias/{dia['id']}/gastos",
        json=_gasto_payload(pago_por=pago_por),
    )

    assert resposta.status_code == 422


def test_post_sem_o_campo_devolve_null(ambiente):
    client = ambiente.como(USER_A)
    _, dia = _ciclo_e_dia(client)

    resposta = client.post(f"/dias/{dia['id']}/gastos", json=_gasto_payload())

    assert resposta.status_code == 200, resposta.text
    gasto = resposta.json()
    assert gasto["pago_por"] is None
    assert _coluna_pago_por(ambiente, gasto["id"]) is None


def test_put_sem_a_chave_mantem_e_com_null_limpa(ambiente):
    client = ambiente.como(USER_A)
    _, dia = _ciclo_e_dia(client)
    gasto = _criar_gasto(client, dia["id"], pago_por="PROPRIO")
    corpo_sem_marca = _gasto_payload(titulo="Editado", valor="30.00")

    mantido = client.put(f"/gastos/{gasto['id']}", json=corpo_sem_marca)
    assert mantido.status_code == 200, mantido.text
    assert mantido.json()["pago_por"] == "PROPRIO"

    limpo = client.put(
        f"/gastos/{gasto['id']}", json=corpo_sem_marca | {"pago_por": None}
    )
    assert limpo.status_code == 200, limpo.text
    assert limpo.json()["pago_por"] is None
    assert _coluna_pago_por(ambiente, gasto["id"]) is None

    trocado = client.put(
        f"/gastos/{gasto['id']}",
        json=corpo_sem_marca | {"pago_por": "ADIANTAMENTO"},
    )
    assert trocado.status_code == 200, trocado.text
    assert trocado.json()["pago_por"] == "ADIANTAMENTO"


def test_reenvio_por_client_id_nao_muda_a_marca(ambiente):
    client = ambiente.como(USER_A)
    _, dia = _ciclo_e_dia(client)

    primeiro = client.post(
        f"/dias/{dia['id']}/gastos",
        json=_gasto_payload(pago_por="PROPRIO"),
    )
    assert primeiro.status_code == 200, primeiro.text
    segundo = client.post(
        f"/dias/{dia['id']}/gastos",
        json=_gasto_payload(titulo="Outro título", pago_por="EMPRESA"),
    )

    assert segundo.status_code == 200, segundo.text
    assert segundo.json()["id"] == primeiro.json()["id"]
    assert segundo.json()["pago_por"] == "PROPRIO"
    assert _coluna_pago_por(ambiente, primeiro.json()["id"]) == "PROPRIO"


# ------------------------------------------------------------ a reembolsar


def _a_reembolsar_do_ciclo(client, ciclo_id: int) -> Decimal:
    corpo = client.get(f"/ciclos/{ciclo_id}")
    assert corpo.status_code == 200, corpo.text
    return Decimal(str(corpo.json()["a_reembolsar"]))


def test_a_reembolsar_soma_so_proprio_em_reais_e_acompanha_o_gasto(ambiente):
    client = ambiente.como(USER_A)
    ciclo = _criar_ciclo(client)
    dia_1 = _criar_dia(client, ciclo["id"], 1)
    dia_2 = _criar_dia(client, ciclo["id"], 2)

    proprio = _criar_gasto(
        client, dia_1["id"], 1, titulo="Táxi", valor="10.00", pago_por="PROPRIO"
    )
    empresa = _criar_gasto(
        client, dia_1["id"], 2, titulo="Hotel", valor="20.00", pago_por="EMPRESA"
    )
    _criar_gasto(
        client,
        dia_1["id"],
        3,
        titulo="Almoço",
        valor="30.00",
        pago_por="ADIANTAMENTO",
    )
    _criar_gasto(client, dia_2["id"], 4, titulo="Sem marca", valor="40.00")
    euro = _criar_gasto(
        client,
        dia_2["id"],
        5,
        titulo="Jantar em euro",
        valor="77.63",
        moeda_original="EUR",
        valor_original="12.50",
        cotacao="6.21",
        pago_por="PROPRIO",
    )

    # 10,00 + 77,63: entra o valor em reais, não os 12,50 euros.
    esperado = Decimal("87.63")
    assert _a_reembolsar_do_ciclo(client, ciclo["id"]) == esperado
    resumo = client.get("/usuario/ciclos/resumo")
    assert resumo.status_code == 200, resumo.text
    assert Decimal(str(resumo.json()[0]["a_reembolsar"])) == esperado

    # Editar o valor sem mandar a chave mantém a marca e muda a soma.
    editado = client.put(
        f"/gastos/{proprio['id']}",
        json={
            "titulo": "Táxi",
            "valor": "15.00",
            "categoria": "ALIMENTACAO",
        },
    )
    assert editado.status_code == 200, editado.text
    assert editado.json()["pago_por"] == "PROPRIO"
    assert _a_reembolsar_do_ciclo(client, ciclo["id"]) == Decimal("92.63")

    # Editar a marca de EMPRESA para PROPRIO faz o gasto entrar na soma.
    editado = client.put(
        f"/gastos/{empresa['id']}",
        json={
            "titulo": "Hotel",
            "valor": "20.00",
            "categoria": "ALIMENTACAO",
            "pago_por": "PROPRIO",
        },
    )
    assert editado.status_code == 200, editado.text
    assert _a_reembolsar_do_ciclo(client, ciclo["id"]) == Decimal("112.63")

    # Mover o gasto em euro para o outro dia não tira ele da viagem nem da soma.
    movido = client.put(
        f"/gastos/{euro['id']}",
        json={
            "titulo": "Jantar em euro",
            "valor": "77.63",
            "categoria": "ALIMENTACAO",
            "dia_id": dia_1["id"],
        },
    )
    assert movido.status_code == 200, movido.text
    assert movido.json()["pago_por"] == "PROPRIO"
    assert _a_reembolsar_do_ciclo(client, ciclo["id"]) == Decimal("112.63")

    # Apagar um gasto PROPRIO tira exatamente o valor dele da soma.
    assert client.delete(f"/gastos/{euro['id']}").status_code == 204
    assert _a_reembolsar_do_ciclo(client, ciclo["id"]) == Decimal("35.00")


def test_saldo_e_gasto_total_sao_iguais_com_e_sem_marca(ambiente):
    client = ambiente.como(USER_A)
    lidos = []
    for indice, pago_por in enumerate([None, "PROPRIO", "EMPRESA", "ADIANTAMENTO"], 1):
        ciclo, dia = _ciclo_e_dia(client, indice)
        corpo = _gasto_payload(indice)
        if pago_por is not None:
            corpo["pago_por"] = pago_por
        resposta = client.post(f"/dias/{dia['id']}/gastos", json=corpo)
        assert resposta.status_code == 200, resposta.text
        lidos.append(client.get(f"/ciclos/{ciclo['id']}").json())

    assert [c["gasto_total"] for c in lidos] == [25.50] * 4
    assert [c["dias"][0]["saldo"] for c in lidos] == [74.50] * 4
    assert [c["a_reembolsar"] for c in lidos] == [0.0, 25.50, 0.0, 0.0]


def test_resumo_nao_ganha_select_com_a_marca(ambiente):
    client = ambiente.como(USER_A)
    ciclo, dia = _ciclo_e_dia(client)
    for indice in range(1, 4):
        _criar_gasto(client, dia["id"], indice)

    with ambiente.medir_selects() as selects_sem_marca:
        resposta_sem_marca = client.get("/usuario/ciclos/resumo")
    assert resposta_sem_marca.status_code == 200, resposta_sem_marca.text

    from sqlalchemy import text

    with Session(ambiente.engine) as db:
        db.execute(
            text(
                "UPDATE gastos_dia SET pago_por = CASE id % 3 "
                "WHEN 0 THEN 'PROPRIO' WHEN 1 THEN 'EMPRESA' "
                "ELSE 'ADIANTAMENTO' END"
            )
        )
        db.commit()

    with ambiente.medir_selects() as selects_com_marca:
        resposta_com_marca = client.get("/usuario/ciclos/resumo")
    assert resposta_com_marca.status_code == 200, resposta_com_marca.text
    assert resposta_com_marca.json()[0]["id"] == ciclo["id"]
    assert len(selects_com_marca) == len(selects_sem_marca)


# ------------------------------------------------------------ CSV e PDF


def _carregar_export_de_antes():
    caminho = Path(__file__).parent / "dados" / "export_service_antes.py"
    spec = importlib.util.spec_from_file_location("export_service_antes", caminho)
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    return modulo


def test_csv_de_viagem_sem_marca_sai_byte_a_byte_como_antes(ambiente):
    import models

    client = ambiente.como(USER_A)
    ciclo, dia = _ciclo_e_dia(client)
    _criar_gasto(client, dia["id"], 1, titulo="Café", valor="10.00")
    _criar_gasto(
        client,
        dia["id"],
        2,
        titulo="Jantar",
        valor="77.63",
        moeda_original="EUR",
        valor_original="12.50",
        cotacao="6.21",
    )

    resposta = client.get(f"/ciclos/{ciclo['id']}/export", params={"formato": "csv"})
    assert resposta.status_code == 200, resposta.text

    antes = _carregar_export_de_antes()
    with Session(ambiente.engine) as db:
        ciclo_db = db.get(models.Ciclo, ciclo["id"])
        esperado = antes.gerar_csv(ciclo_db)

    assert resposta.content == esperado


def test_pdf_de_viagem_sem_marca_nao_tem_os_quadros_novos(ambiente):
    client = ambiente.como(USER_A)
    ciclo, dia = _ciclo_e_dia(client)
    _criar_gasto(client, dia["id"], 1, titulo="Café", valor="10.00")

    resposta = client.get(f"/ciclos/{ciclo['id']}/export", params={"formato": "pdf"})

    assert resposta.status_code == 200, resposta.text
    texto = _texto_pdf_normalizado(resposta.content)
    assert "A reembolsar" not in texto
    assert "Total por quem pagou" not in texto


def test_csv_com_marca_tem_linha_coluna_no_fim_e_rotulos(ambiente):
    client = ambiente.como(USER_A)
    ciclo, _, _ = _viagem_com_as_quatro_marcas(client)

    resposta = client.get(f"/ciclos/{ciclo['id']}/export", params={"formato": "csv"})

    assert resposta.status_code == 200, resposta.text
    linhas = _linhas_csv(resposta.content)
    assert ["A reembolsar", "10,00"] in linhas

    cabecalho = next(linha for linha in linhas if linha[:1] == ["Data"])
    assert cabecalho[-4:] == ["Moeda", "Valor original", "Cotação", "Pago por"]
    por_titulo = {
        linha[2]: linha
        for linha in linhas
        if len(linha) == len(cabecalho) and linha[0] != "Data"
    }
    assert por_titulo["Táxi"][-1] == "Do próprio bolso"
    assert por_titulo["Hotel"][-1] == "Cartão da empresa"
    assert por_titulo["Almoço"][-1] == "Adiantamento"
    assert por_titulo["Café"][-1] == ""


def test_pdf_com_marca_tem_resumo_quem_pagou_e_total_inclusive_nao_informado(
    ambiente,
):
    client = ambiente.como(USER_A)
    ciclo, _, _ = _viagem_com_as_quatro_marcas(client)

    resposta = client.get(f"/ciclos/{ciclo['id']}/export", params={"formato": "pdf"})

    assert resposta.status_code == 200, resposta.text
    texto = _texto_pdf_normalizado(resposta.content)
    for trecho in (
        "A reembolsar",
        "Total por quem pagou",
        "Do próprio bolso",
        "Cartão da empresa",
        "Adiantamento",
        "Não informado",
        "R$ 10,00",
        "R$ 40,00",
    ):
        assert trecho in texto


# ------------------------------------------------------------ migration


_MIGRACAO = (
    Path(__file__).resolve().parents[1]
    / "alembic"
    / "versions"
    / "f7a9c3e1b5d4_add_pago_por_to_gastos.py"
)


def _executar_migracao(engine, funcao: str):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    spec = importlib.util.spec_from_file_location("migracao_pago_por", _MIGRACAO)
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    with engine.connect() as conexao:
        contexto = MigrationContext.configure(conexao)
        with Operations.context(contexto):
            getattr(modulo, funcao)()
        conexao.commit()
    return modulo


def test_migration_sobe_sem_preencher_e_desce(tmp_path):
    from sqlalchemy import Column, Integer, MetaData, String, Table, text

    engine = create_engine(f"sqlite:///{tmp_path}/migracao-pago-por.db")
    metadata = MetaData()
    Table(
        "gastos_dia",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("titulo", String(100)),
    )
    metadata.create_all(engine)
    with engine.begin() as conexao:
        conexao.execute(text("INSERT INTO gastos_dia (titulo) VALUES ('Café')"))

    modulo = _executar_migracao(engine, "upgrade")

    assert modulo.down_revision == "e5b7c9d1f3a4"
    coluna = next(
        c for c in inspect(engine).get_columns("gastos_dia") if c["name"] == "pago_por"
    )
    assert coluna["nullable"] is True
    with engine.connect() as conexao:
        assert conexao.execute(text("SELECT pago_por FROM gastos_dia")).scalar() is None

    _executar_migracao(engine, "downgrade")

    assert "pago_por" not in {
        c["name"] for c in inspect(engine).get_columns("gastos_dia")
    }
    engine.dispose()
