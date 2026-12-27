"""Corridas de deduplicação por `client_id` num MySQL de verdade.

Os reenvios chegam juntos à primeira trava possível; o perdedor esbarra no
unique e relê com `FOR UPDATE`. A infraestrutura da corrida fica em
`mysql_teste.py`.
"""

import threading
import time
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import text

from mysql_teste import (
    ESPERA_BARREIRA,
    SEGURA_TRAVA,
    _Api,
    _Barreira,
    _ao_mesmo_tempo,
    _confere_contas,
    _gastos,
    _viagem,
    api,  # noqa: F401 (fixture)
    mysql,  # noqa: F401 (fixture)
)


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


@pytest.mark.xfail(
    strict=True,
    reason=(
        "lote misto leva 500: o savepoint desfaz também o client_id "
        "exclusivo do pedido que perde a corrida"
    ),
)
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
