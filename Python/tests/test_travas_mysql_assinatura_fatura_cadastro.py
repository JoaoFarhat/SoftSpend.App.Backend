"""Corridas de insert, `IntegrityError` e releitura num MySQL de verdade.

Assinatura, fatura importada e cadastro não têm uma linha pré-existente para
travar: a barreira fica depois da primeira leitura (que devolveu "não
existe"), com as duas fotos do REPEATABLE READ tiradas antes de qualquer
commit. O caso da conciliação usa a trava da viagem; o insert que corre é o
do vínculo entre gasto e compra da fatura.
"""

import threading
import uuid
from decimal import Decimal

from sqlalchemy import text

from mysql_teste import (
    ESPERA_BARREIRA,
    PRAZO_CASO,
    _Barreira,
    _ao_mesmo_tempo,
    _confere_contas,
    _corpo_gasto,
    _em_paralelo,
    _gastos,
    _viagem,
    api,  # noqa: F401 (fixture)
    mysql,  # noqa: F401 (fixture)
)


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
