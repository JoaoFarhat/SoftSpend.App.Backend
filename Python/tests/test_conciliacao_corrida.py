"""Dois pedidos casando a mesma compra do cartão ao mesmo tempo.

Na corrida real (MySQL, REPEATABLE READ), a busca das compras sem vínculo é
leitura comum: usa a foto tirada antes da trava da viagem e não vê o vínculo
que o outro pedido acabou de gravar. O insert do vínculo esbarra no único
`uix_expense_match_transaction` e, antes, o `IntegrityError` desfazia a
transação inteira: o gasto (ou a fatura) não era gravado e a resposta era 500.

Aqui a corrida é simulada gravando o vínculo "do outro pedido" entre a busca
e a gravação: a busca devolve a compra ainda livre e, logo depois, a compra
passa a ter dono. O gasto do pedido fica `PENDENTE` nesta vez (a próxima
conciliação acerta) e o resto do pedido é gravado. O caso de verdade, com
dois pedidos em duas conexões, está em
`test_travas_mysql_assinatura_fatura_cadastro.py`.
"""

from datetime import datetime, timezone
from decimal import Decimal

import models
from test_core_api import (  # noqa: F401  (`ambiente` é o fixture do core)
    USER_A,
    _ciclo_payload,
    _dia_payload,
    ambiente,
)

DATA_COMPRA = "2026-11-01"


def _fatura(valor: str = "100.00") -> dict:
    return {
        "emissor": "Banco Teste",
        "final_cartao": "1234",
        "vencimento": "2026-11-20",
        "total_fatura": valor,
        "compras": [
            {
                "indice": 0,
                "data": DATA_COMPRA,
                "descricao": "SUPERMERCADO X",
                "valor": valor,
            }
        ],
    }


def _gasto(client, dia_id: int, valor: str, titulo: str, client_id: str) -> dict:
    resposta = client.post(
        f"/dias/{dia_id}/gastos",
        json={
            "client_id": client_id,
            "titulo": titulo,
            "valor": valor,
            "categoria": "ALIMENTACAO",
        },
    )
    assert resposta.status_code == 200, resposta.text
    return resposta.json()


def _viagem(client) -> tuple[dict, dict, dict]:
    """Viagem com um dia na data da compra e um gasto que não casa com ela.

    O gasto `outro` é quem fica com o vínculo gravado pelo "outro pedido".
    """
    ciclo = client.post("/ciclos", json=_ciclo_payload()).json()
    dia = client.post(
        f"/ciclos/{ciclo['id']}/dias",
        json=_dia_payload(data=f"{DATA_COMPRA}T03:00:00Z"),
    ).json()
    outro = _gasto(client, dia["id"], "1.00", "Água", "gasto-outro")
    return ciclo, dia, outro


def _gravar_vinculo_do_outro_pedido(db, gasto_id: int, transacao_id: int):
    """O vínculo que o outro pedido gravou depois da nossa busca."""
    agora = datetime.now(timezone.utc)
    db.execute(
        models.ExpenseTransactionMatch.__table__.insert().values(
            gasto_id=gasto_id,
            cartao_transacao_id=transacao_id,
            status="AUTO_MATCHED",
            score=100,
            method="RULES",
            confirmed_by_user=False,
            matched_at=agora,
            created_at=agora,
            updated_at=agora,
        )
    )


def _corrida_na_busca_do_gasto(monkeypatch, outro_gasto_id: int) -> list:
    """`_candidatos` acha a compra livre; o outro pedido a vincula em seguida."""
    from services import open_finance_reconciliation_service as servico

    original = servico._candidatos
    tomadas = []

    def candidatos(db, gasto, user_id):
        achados = original(db, gasto, user_id)
        if achados and not tomadas:
            _gravar_vinculo_do_outro_pedido(db, outro_gasto_id, achados[0].id)
            tomadas.append(achados[0].id)
        return achados

    monkeypatch.setattr(servico, "_candidatos", candidatos)
    return tomadas


def _vinculos(ambiente):  # noqa: F811
    ambiente.session.expire_all()
    return [
        (match.gasto_id, match.cartao_transacao_id)
        for match in ambiente.session.query(models.ExpenseTransactionMatch)
    ]


def _importar_fatura(client) -> dict:
    resposta = client.post("/api/faturas", json=_fatura())
    assert resposta.status_code == 200, resposta.text
    (transacao,) = resposta.json()["transacoes"]
    return transacao


def _id_da_compra(ambiente) -> int:  # noqa: F811
    ambiente.session.expire_all()
    (transacao,) = ambiente.session.query(models.CreditCardTransaction).all()
    return transacao.id


def test_lancar_gasto_quando_outro_pedido_vincula_a_compra(
    ambiente, monkeypatch  # noqa: F811
):
    client = ambiente.como(USER_A)
    ciclo, dia, outro = _viagem(client)
    _importar_fatura(client)
    compra_id = _id_da_compra(ambiente)
    tomadas = _corrida_na_busca_do_gasto(monkeypatch, outro["id"])

    resposta = client.post(
        f"/dias/{dia['id']}/gastos",
        json={
            "client_id": "gasto-corrida",
            "titulo": "Supermercado X",
            "valor": "100.00",
            "categoria": "ALIMENTACAO",
        },
    )

    assert resposta.status_code == 200, resposta.text
    gasto = resposta.json()
    assert gasto["open_finance_status"] == "PENDENTE"
    assert tomadas == [compra_id]
    lido = client.get(f"/ciclos/{ciclo['id']}").json()
    gastos = {g["id"]: g for g in lido["dias"][0]["gastos"]}
    assert gastos[gasto["id"]]["valor"] == 100.00
    assert gastos[gasto["id"]]["open_finance_status"] == "PENDENTE"
    assert lido["gasto_total"] == 101.00
    assert _vinculos(ambiente) == [(outro["id"], compra_id)]


def test_editar_gasto_quando_outro_pedido_vincula_a_compra(
    ambiente, monkeypatch  # noqa: F811
):
    client = ambiente.como(USER_A)
    ciclo, dia, outro = _viagem(client)
    _importar_fatura(client)
    compra_id = _id_da_compra(ambiente)
    gasto = _gasto(client, dia["id"], "50.00", "Supermercado X", "gasto-editado")
    assert gasto["open_finance_status"] == "PENDENTE"
    tomadas = _corrida_na_busca_do_gasto(monkeypatch, outro["id"])

    resposta = client.put(
        f"/gastos/{gasto['id']}",
        json={
            "titulo": "Supermercado X",
            "valor": "100.00",
            "categoria": "ALIMENTACAO",
        },
    )

    assert resposta.status_code == 200, resposta.text
    assert resposta.json()["valor"] == 100.00
    assert resposta.json()["open_finance_status"] == "PENDENTE"
    assert tomadas == [compra_id]
    lido = client.get(f"/ciclos/{ciclo['id']}").json()
    gastos = {g["id"]: g for g in lido["dias"][0]["gastos"]}
    assert gastos[gasto["id"]]["valor"] == 100.00
    assert lido["gasto_total"] == 101.00
    assert _vinculos(ambiente) == [(outro["id"], compra_id)]


def test_importar_fatura_quando_outro_pedido_vincula_a_compra(
    ambiente, monkeypatch  # noqa: F811
):
    """Na importação a busca é a leitura em lote de `conciliar_usuario`."""
    from repositories import open_finance_repository

    client = ambiente.como(USER_A)
    _, dia, outro = _viagem(client)
    gasto = _gasto(client, dia["id"], "100.00", "Supermercado X", "gasto-fatura")
    assert gasto["open_finance_status"] == "PENDENTE"

    original = open_finance_repository.listar_transacoes_sem_match
    tomadas = []

    def listar(db, user_id):
        achadas = list(original(db, user_id))
        if achadas and not tomadas:
            _gravar_vinculo_do_outro_pedido(db, outro["id"], achadas[0].id)
            tomadas.append(achadas[0].id)
        return achadas

    monkeypatch.setattr(open_finance_repository, "listar_transacoes_sem_match", listar)

    resposta = client.post("/api/faturas", json=_fatura())

    assert resposta.status_code == 200, resposta.text
    fatura = resposta.json()
    (transacao,) = fatura["transacoes"]
    compra_id = _id_da_compra(ambiente)
    assert tomadas == [compra_id]
    lista = client.get("/api/faturas").json()
    assert [f["id"] for f in lista] == [fatura["id"]]
    assert ambiente.session.query(models.CreditCardBill).count() == 1
    assert ambiente.session.get(models.Gasto, gasto["id"]).open_finance_status == (
        "PENDENTE"
    )
    assert _vinculos(ambiente) == [(outro["id"], compra_id)]
    assert Decimal(str(transacao["amount"])) == Decimal("100.00")
