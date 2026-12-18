"""A URL assinada da nota fiscal só sai no detalhe do gasto.

Ciclo, dia, resumo e as respostas de escrita convivem com dezenas de gastos;
assinar uma URL do S3 em cada serialização multiplicava o custo da requisição
mesmo quando o app só abriria a nota depois, uma por vez.
"""

import models
from services import storage_service

from test_core_api import (
    USER_A,
    USER_B,
    _criar_ciclo_dia_gasto,
    _gasto_payload,
    ambiente,  # fixture reutilizada de test_core_api
)

KEY = "comprovantes/user-a/1-abcdef123456.jpg"


def _assinatura_falsa(monkeypatch) -> list[str]:
    chamadas = []

    def _url(key):
        chamadas.append(key)
        return f"https://bucket.example/{key}?assinatura=1"

    monkeypatch.setattr(storage_service, "url_do_comprovante", _url)
    return chamadas


def _gasto_com_comprovante(ambiente, client):
    ciclo, dia, gasto = _criar_ciclo_dia_gasto(client)
    ambiente.session.get(models.Gasto, gasto["id"]).comprovante_key = KEY
    ambiente.session.commit()
    return ciclo, dia, gasto


def test_listagens_nao_assinam_url_de_comprovante(ambiente, monkeypatch):
    chamadas = _assinatura_falsa(monkeypatch)
    client = ambiente.como(USER_A)
    ciclo, _, _ = _gasto_com_comprovante(ambiente, client)

    consultas = [
        (
            "/usuario/ciclos/resumo",
            lambda corpo: corpo[0]["dias"][0]["gastos"],
        ),
        (
            f"/ciclos/{ciclo['id']}",
            lambda corpo: corpo["dias"][0]["gastos"],
        ),
        (
            f"/ciclos/{ciclo['id']}/dias",
            lambda corpo: corpo[0]["gastos"],
        ),
    ]

    for caminho, extrair_gastos in consultas:
        chamadas.clear()
        resposta = client.get(caminho)

        assert resposta.status_code == 200
        gastos = extrair_gastos(resposta.json())
        assert len(gastos) == 1
        assert gastos[0]["tem_comprovante"] is True
        assert "comprovante_url" not in gastos[0]
        assert chamadas == []


def test_escrita_de_gasto_nao_assina_url_de_comprovante(ambiente, monkeypatch):
    chamadas = _assinatura_falsa(monkeypatch)
    client = ambiente.como(USER_A)
    _, _, gasto = _gasto_com_comprovante(ambiente, client)

    resposta = client.put(
        f"/gastos/{gasto['id']}",
        json=_gasto_payload(titulo="Jantar"),
    )

    assert resposta.status_code == 200
    assert resposta.json()["tem_comprovante"] is True
    assert "comprovante_url" not in resposta.json()
    assert chamadas == []


def test_detalhe_do_gasto_assina_url_de_comprovante(ambiente, monkeypatch):
    chamadas = _assinatura_falsa(monkeypatch)
    client = ambiente.como(USER_A)
    _, _, gasto = _gasto_com_comprovante(ambiente, client)

    resposta = client.get(f"/gastos/{gasto['id']}")

    assert resposta.status_code == 200
    assert resposta.json()["tem_comprovante"] is True
    assert resposta.json()["comprovante_url"] == (
        f"https://bucket.example/{KEY}?assinatura=1"
    )
    assert chamadas == [KEY]


def test_detalhe_do_gasto_de_outro_usuario_da_404(ambiente):
    client_a = ambiente.como(USER_A)
    _, _, gasto = _gasto_com_comprovante(ambiente, client_a)

    resposta = ambiente.como(USER_B).get(f"/gastos/{gasto['id']}")

    assert resposta.status_code == 404
