"""Dublê do cliente do Claude para os testes: nenhuma chamada real.

`ClienteClaudeFalso` imita `anthropic.Anthropic().messages.create`: devolve a
próxima resposta configurada ou lança o erro configurado, e guarda os
`kwargs` de cada chamada em `chamadas`. `resposta_json` monta o objeto que o
`claude_client.ler_json` lê (`content`, `stop_reason`, `usage`).

`erro_api(status, mensagem)` fabrica os erros reais do SDK (`BadRequestError`,
`AuthenticationError`, `RateLimitError`, `InternalServerError`...) a partir
de uma resposta HTTP falsa, para o teste exercitar a classificação de verdade.
"""

import json
from types import SimpleNamespace

import anthropic

try:  # o SDK 1.x+ roda sobre o `httpx2`; versões antigas, sobre o `httpx`
    import httpx2
except ImportError:  # pragma: no cover
    import httpx as httpx2

_URL = "https://api.anthropic.com/v1/messages"

_CLASSES = {
    400: anthropic.BadRequestError,
    401: anthropic.AuthenticationError,
    402: getattr(anthropic, "PaymentRequiredError", anthropic.APIStatusError),
    403: anthropic.PermissionDeniedError,
    404: anthropic.NotFoundError,
    413: getattr(anthropic, "ContentTooLargeError", anthropic.APIStatusError),
    429: anthropic.RateLimitError,
    529: getattr(anthropic, "OverloadedError", anthropic.InternalServerError),
}


def resposta_json(dados, stop_reason: str = "end_turn", texto: str | None = None):
    """Resposta com um bloco `thinking` vazio (como o Haiku 5.5 devolve) e o
    JSON no bloco `text`. `dados` pode ser um modelo Pydantic ou um dict."""
    if texto is None:
        if hasattr(dados, "model_dump"):
            dados = dados.model_dump(mode="json")
        texto = json.dumps(dados)
    return SimpleNamespace(
        content=[
            SimpleNamespace(type="thinking", thinking=""),
            SimpleNamespace(type="text", text=texto),
        ],
        stop_reason=stop_reason,
        usage=SimpleNamespace(input_tokens=1234, output_tokens=56),
    )


def resposta_vazia(stop_reason: str):
    return SimpleNamespace(
        content=[],
        stop_reason=stop_reason,
        usage=SimpleNamespace(input_tokens=10, output_tokens=0),
    )


def erro_api(status: int, mensagem: str = "erro", tipo: str = "api_error"):
    """Erro do SDK para o status, com o corpo no formato da API."""
    corpo = {"type": "error", "error": {"type": tipo, "message": mensagem}}
    resposta = httpx2.Response(
        status,
        json=corpo,
        request=httpx2.Request("POST", _URL),
        headers={"request-id": "req_teste"},
    )
    classe = _CLASSES.get(status)
    if classe is None:
        classe = anthropic.InternalServerError if status >= 500 else anthropic.APIStatusError
    return classe(mensagem, response=resposta, body=corpo)


def erro_rede():
    return anthropic.APIConnectionError(request=httpx2.Request("POST", _URL))


def erro_timeout():
    return anthropic.APITimeoutError(request=httpx2.Request("POST", _URL))


class _Mensagens:
    def __init__(self, dono):
        self._dono = dono

    def create(self, **kwargs):
        dono = self._dono
        dono.chamadas.append(kwargs)
        if dono.erro is not None:
            if dono.falhas is None:
                raise dono.erro
            if dono.falhas > 0:
                dono.falhas -= 1
                raise dono.erro
        return dono.resposta


class ClienteClaudeFalso:
    """`erro` com `falhas=None` derruba todas as chamadas; com `falhas=n`,
    só as `n` primeiras (as seguintes devolvem `resposta`)."""

    def __init__(
        self,
        resposta=None,
        erro: Exception | None = None,
        falhas: int | None = None,
    ):
        self.resposta = resposta
        self.erro = erro
        self.falhas = falhas
        self.chamadas: list[dict] = []
        self.messages = _Mensagens(self)
