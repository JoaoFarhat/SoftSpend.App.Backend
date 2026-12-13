"""Mensagens do OCR que chegam ao app (`services/ocr_service.py`).

O 422 do `POST /gastos/extrair` devolve `detail=str(e)`: nada de erro do
Pillow, da configuração do servidor, da API da Anthropic ou do conteúdo da
nota pode vazar para a tela. `_client` é trocado por um `ClienteClaudeFalso`
— nenhum teste chama o Claude de verdade.
"""

import base64
import io
import logging

import pytest
from PIL import Image

from claude_falso import ClienteClaudeFalso, erro_api, erro_rede, resposta_json
from enums.categoria_enum import Categoria
from services import claude_client, ocr_service

from test_core_api import (
    USER_A,
    ambiente,  # fixture reutilizada de test_core_api
)

MSG_IMAGEM = "Não foi possível abrir esta imagem; tente outra foto"
MSG_SEM_CHAVE = "A leitura automática está indisponível agora; preencha o gasto à mão"
MSG_LEITURA = "Não foi possível ler este comprovante; preencha o gasto à mão"


def _png_valido() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), "white").save(buffer, format="PNG")
    return buffer.getvalue()


def _instalar(monkeypatch, resposta=None, erro=None) -> ClienteClaudeFalso:
    falso = ClienteClaudeFalso(resposta, erro=erro)
    monkeypatch.setattr(ocr_service, "_client", falso)
    claude_client._ultimo_log.clear()
    return falso


def test_bytes_que_nao_sao_imagem(monkeypatch):
    falso = _instalar(monkeypatch)

    with pytest.raises(ocr_service.SemRespostaClaude) as exc:
        ocr_service.extrair_gasto_da_imagem(b"isto nao e imagem")

    assert exc.value.status_code == 422
    assert exc.value.detail == MSG_IMAGEM
    assert "cannot identify" not in str(exc.value)
    # A imagem nem chegou ao Claude.
    assert falso.chamadas == []


def test_sem_chave(monkeypatch):
    monkeypatch.setattr(ocr_service, "_client", None)

    with pytest.raises(ocr_service.SemRespostaClaude) as exc:
        ocr_service.extrair_gasto_da_imagem(_png_valido())

    assert exc.value.status_code == 422
    assert exc.value.detail == MSG_SEM_CHAVE
    assert "ANTHROPIC_API_KEY" not in str(exc.value)


@pytest.mark.parametrize(
    "erro",
    [
        erro_api(
            400,
            "Your credit balance is too low to access the Anthropic API.",
            "invalid_request_error",
        ),
        erro_api(401, "invalid x-api-key", "authentication_error"),
        erro_api(429, "rate limited", "rate_limit_error"),
        erro_api(503, "unavailable", "api_error"),
        erro_rede(),
    ],
    ids=["sem-credito", "401", "429", "5xx", "rede"],
)
def test_claude_sem_resposta_vira_a_mesma_mensagem_de_sem_chave(monkeypatch, erro):
    _instalar(monkeypatch, erro=erro)

    with pytest.raises(ocr_service.SemRespostaClaude) as exc:
        ocr_service.extrair_gasto_da_imagem(_png_valido())

    assert exc.value.status_code == 422
    assert exc.value.detail == MSG_SEM_CHAVE
    assert "credit" not in str(exc.value)
    assert "x-api-key" not in str(exc.value)


def test_400_do_pedido_sobe_cru(monkeypatch):
    """400 que não é falta de crédito: a chamada foi atendida (a vaga fica
    gasta) e o controller responde o 500 genérico."""
    _instalar(monkeypatch, erro=erro_api(400, "image too large", "invalid_request_error"))

    with pytest.raises(Exception) as exc:
        ocr_service.extrair_gasto_da_imagem(_png_valido())

    assert not isinstance(exc.value, ocr_service.SemRespostaClaude)
    assert not isinstance(exc.value, ValueError)


def test_resposta_com_json_invalido(monkeypatch):
    _instalar(
        monkeypatch,
        resposta_json(None, texto='{"titulo": "Padaria Central", "valor": "x"}'),
    )

    with pytest.raises(ValueError) as exc:
        ocr_service.extrair_gasto_da_imagem(_png_valido())

    assert str(exc.value) == MSG_LEITURA
    assert "Padaria" not in str(exc.value)
    assert "validation error" not in str(exc.value)


@pytest.mark.parametrize("stop_reason", ["end_turn", "max_tokens", "refusal"])
def test_resposta_sem_texto(monkeypatch, stop_reason):
    _instalar(monkeypatch, resposta_json(None, texto="", stop_reason=stop_reason))

    with pytest.raises(ValueError) as exc:
        ocr_service.extrair_gasto_da_imagem(_png_valido())

    assert str(exc.value) == MSG_LEITURA


def test_recusa_mesmo_com_texto_nao_le(monkeypatch):
    _instalar(
        monkeypatch,
        resposta_json(
            {"titulo": "X", "valor": 1, "categoria": "OUTROS"}, stop_reason="refusal"
        ),
    )

    with pytest.raises(ValueError) as exc:
        ocr_service.extrair_gasto_da_imagem(_png_valido())

    assert str(exc.value) == MSG_LEITURA


def test_resposta_valida(monkeypatch):
    _instalar(
        monkeypatch,
        resposta_json(
            ocr_service.GastoExtraido(
                titulo="Padaria Central",
                valor=45.9,
                categoria=Categoria.ALIMENTACAO,
            )
        ),
    )

    assert ocr_service.extrair_gasto_da_imagem(_png_valido()) == {
        "titulo": "Padaria Central",
        "valor": 45.9,
        "categoria": "ALIMENTACAO",
    }


def test_pedido_ao_claude(monkeypatch):
    """§2: imagem JPEG base64, modelo da variável, 1.024 tokens de saída,
    `effort` baixo, saída estruturada; nada de `temperature`/`top_p`/`top_k`."""
    monkeypatch.delenv("CLAUDE_EFFORT", raising=False)
    falso = _instalar(
        monkeypatch,
        resposta_json({"titulo": "Padaria", "valor": 10, "categoria": "ALIMENTACAO"}),
    )

    ocr_service.extrair_gasto_da_imagem(_png_valido())

    [pedido] = falso.chamadas
    assert pedido["model"] == claude_client.MODELO
    assert pedido["max_tokens"] == 1024
    assert pedido["system"] == ocr_service.PROMPT
    assert pedido["output_config"] == {
        "format": {"type": "json_schema", "schema": ocr_service.SCHEMA},
        "effort": "low",
    }
    for proibido in ("temperature", "top_p", "top_k"):
        assert proibido not in pedido
    [mensagem] = pedido["messages"]
    imagem = mensagem["content"][0]
    assert imagem["type"] == "image"
    assert imagem["source"]["type"] == "base64"
    assert imagem["source"]["media_type"] == "image/jpeg"
    # O que vai é o JPEG reduzido, não o PNG original.
    assert base64.standard_b64decode(imagem["source"]["data"])[:3] == b"\xff\xd8\xff"


def test_esquema_do_comprovante():
    assert ocr_service.SCHEMA["additionalProperties"] is False
    assert set(ocr_service.SCHEMA["required"]) == set(ocr_service.GastoExtraido.model_fields)
    assert ocr_service.SCHEMA["properties"]["categoria"]["enum"] == [
        c.value for c in Categoria
    ]


def test_modelo_padrao_e_o_haiku():
    """Sem `ANTHROPIC_MODEL_NAME` o modelo é o Haiku 5.5 (§2)."""
    import os

    if os.getenv("ANTHROPIC_MODEL_NAME"):
        pytest.skip("ANTHROPIC_MODEL_NAME definida no ambiente")
    assert claude_client.MODELO == "claude-haiku-5-5"


def test_erro_inesperado_do_ocr_vai_para_o_log(ambiente, monkeypatch, caplog):
    """Bug no meio da leitura: o app vê o 500 amigável e a causa fica no log.

    Sem o `logger.exception` do `except Exception`, o `app.log` só mostraria
    "status 500" e ninguém saberia o que quebrou.
    """

    def _quebrado(conteudo):
        raise RuntimeError("boom")

    monkeypatch.setattr(ocr_service, "extrair_gasto_da_imagem", _quebrado)
    client = ambiente.como(USER_A)

    with caplog.at_level(logging.ERROR, logger="controllers.gasto_controller"):
        resposta = client.post(
            "/gastos/extrair",
            files={"imagem": ("nota.png", _png_valido(), "image/png")},
        )

    assert resposta.status_code == 500
    assert resposta.json()["error"] == "Erro ao processar imagem"
    assert "boom" not in resposta.text

    registro = next(
        r for r in caplog.records if r.name == "controllers.gasto_controller"
    )
    assert registro.levelno == logging.ERROR
    assert registro.exc_info is not None
    assert registro.exc_info[0] is RuntimeError
