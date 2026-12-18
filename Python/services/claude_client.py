"""Cliente do Claude (API da Anthropic) usado pela leitura de comprovante e de fatura.

`docs/leitura-por-claude.md` §2 e §4. Os dois serviços (`ocr_service` e
`fatura_ia_service`) criam o próprio cliente aqui — cada um com o seu timeout,
sempre com `max_retries=1` — e chamam `ler_json`, que:

- manda o pedido com saída estruturada (`output_config.format`, esquema JSON)
  e o `effort` de `CLAUDE_EFFORT` (padrão `low`). Nunca manda `temperature`,
  `top_p` nem `top_k` (o Haiku 5.5 recusa com 400) nem prefill;
- traduz em `ClaudeSemResposta` os erros em que a leitura não aconteceu por
  causa do nosso lado ou do serviço: sem crédito, chave inválida ou revogada,
  limite de uso (429), Anthropic fora do ar (5xx/529) e rede/timeout. A
  rota responde como "sem chave";
- deixa subir cru qualquer outro erro (ex.: 400 de arquivo recusado): a
  chamada foi atendida e a vaga fica gasta, senão uma recusa contornaria o
  teto diário;
- anota em `acompanhar()` se o Claude atendeu (resposta ou recusa do
  pedido). É por essa anotação que o `services/leitura_ia.py` decide entre
  gastar e devolver a vaga do dia, qualquer que seja a exceção.

O log da falha sai uma vez por hora por motivo, só com o motivo — nunca a
chave, a mensagem da API ou o conteúdo enviado.
"""

import logging
import os
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

import anthropic

logger = logging.getLogger(__name__)

ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY") or None

MODELO = os.getenv("ANTHROPIC_MODEL_NAME", "claude-haiku-5-5")

EFFORTS_ACEITOS = ("low", "medium", "high")

INTERVALO_LOG_SEGUNDOS = 3600

SEM_CREDITO = "sem crédito"
CHAVE_INVALIDA = "chave inválida"
LIMITE_DE_USO = "limite de uso"
FORA_DO_AR = "fora do ar"
REDE = "rede"

_lock_log = threading.Lock()
_ultimo_log: dict[str, float] = {}


class ClaudeSemResposta(Exception):
    """O Claude não leu o arquivo por um motivo que não é do arquivo.

    `motivo` é uma das constantes do módulo (`SEM_CREDITO`, `CHAVE_INVALIDA`,
    `LIMITE_DE_USO`, `FORA_DO_AR`, `REDE`). A mensagem nunca carrega o
    texto da API.
    """

    def __init__(self, motivo: str):
        super().__init__(f"Claude sem resposta: {motivo}")
        self.motivo = motivo


@dataclass
class RespostaClaude:
    texto: str | None
    stop_reason: str | None
    tokens_entrada: int | None
    tokens_saida: int | None


def effort() -> str:
    """`CLAUDE_EFFORT` lida a cada chamada; valor fora da lista vira `low`."""
    valor = (os.getenv("CLAUDE_EFFORT") or "low").strip().lower()
    return valor if valor in EFFORTS_ACEITOS else "low"


def criar_cliente(timeout_segundos: float):
    """Cliente com timeout próprio e uma nova tentativa; `None` sem chave.

    A chave vai explícita: sem `ANTHROPIC_API_KEY` a leitura por IA fica
    desligada, mesmo que a máquina tenha outra credencial da Anthropic.
    """
    if not ANTHROPIC_API_KEY:
        return None
    return anthropic.Anthropic(
        api_key=ANTHROPIC_API_KEY,
        timeout=timeout_segundos,
        max_retries=1,
    )


def _mensagem_da_api(erro: anthropic.APIStatusError) -> str:
    body = getattr(erro, "body", None)
    if isinstance(body, dict):
        detalhe = body.get("error")
        if isinstance(detalhe, dict) and isinstance(detalhe.get("message"), str):
            return detalhe["message"]
    return getattr(erro, "message", None) or str(erro)


def motivo_sem_resposta(erro: Exception) -> str | None:
    """Motivo da falha quando a leitura não aconteceu; `None` para erro do pedido."""
    if isinstance(erro, anthropic.APIConnectionError):
        # Inclui `APITimeoutError`.
        return REDE
    if not isinstance(erro, anthropic.APIStatusError):
        return None
    status = erro.status_code
    if status == 402:
        return SEM_CREDITO
    if status == 400 and "credit balance" in _mensagem_da_api(erro).lower():
        # "Your credit balance is too low to access the Anthropic API..."
        return SEM_CREDITO
    if status in (401, 403):
        return CHAVE_INVALIDA
    if status == 429:
        return LIMITE_DE_USO
    if status >= 500:
        return FORA_DO_AR
    return None


class Acompanhamento:
    """Se o Claude atendeu algum pedido dentro de `acompanhar()`."""

    def __init__(self):
        self.respondeu = False


_acompanhamento: ContextVar[Acompanhamento | None] = ContextVar(
    "claude_acompanhamento", default=None
)


@contextmanager
def acompanhar():
    """Anota, para quem cobra a vaga do dia (`services/leitura_ia.py`), se o
    Claude atendeu: devolveu resposta (mesmo inútil) ou recusou o pedido com
    um erro que não é "sem resposta". Por `ContextVar`, então vale na mesma
    thread/contexto de quem abriu o bloco.
    """
    estado = Acompanhamento()
    token = _acompanhamento.set(estado)
    try:
        yield estado
    finally:
        _acompanhamento.reset(token)


def _anotar_resposta() -> None:
    estado = _acompanhamento.get()
    if estado is not None:
        estado.respondeu = True


def _relogio() -> float:
    """Separado para o teste avançar o relógio sem mexer no `time` global."""
    return time.monotonic()


def _logar_uma_vez_por_hora(motivo: str) -> None:
    agora = _relogio()
    with _lock_log:
        ultimo = _ultimo_log.get(motivo)
        if ultimo is not None and agora - ultimo < INTERVALO_LOG_SEGUNDOS:
            return
        _ultimo_log[motivo] = agora
    logger.error("Claude sem resposta: %s", motivo)


def ler_json(
    cliente,
    *,
    system: str,
    conteudo: list[dict],
    schema: dict,
    max_tokens: int,
) -> RespostaClaude:
    """Uma leitura com saída JSON; `ClaudeSemResposta` quando não houve leitura."""
    try:
        resposta = cliente.messages.create(
            model=MODELO,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": conteudo}],
            output_config={
                "format": {"type": "json_schema", "schema": schema},
                "effort": effort(),
            },
        )
    except Exception as erro:
        motivo = motivo_sem_resposta(erro)
        if motivo is None:
            if isinstance(erro, anthropic.APIStatusError):
                # Pedido recusado pela API (ex.: 400 de arquivo): foi
                # atendido, a vaga do dia fica gasta.
                _anotar_resposta()
            raise
        _logar_uma_vez_por_hora(motivo)
        raise ClaudeSemResposta(motivo) from None
    _anotar_resposta()

    # Com o raciocínio ligado (padrão do Haiku 5.5) vem um bloco `thinking`
    # antes do texto; o JSON está no primeiro bloco `text`.
    texto = next(
        (
            getattr(bloco, "text", None)
            for bloco in (getattr(resposta, "content", None) or [])
            if getattr(bloco, "type", None) == "text"
        ),
        None,
    )
    usage = getattr(resposta, "usage", None)
    return RespostaClaude(
        texto=texto,
        stop_reason=getattr(resposta, "stop_reason", None),
        tokens_entrada=getattr(usage, "input_tokens", None),
        tokens_saida=getattr(usage, "output_tokens", None),
    )
