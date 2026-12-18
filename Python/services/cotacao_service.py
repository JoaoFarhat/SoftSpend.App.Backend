"""Cotação PTAX de venda do Banco Central (`docs/cotacao.md`).

Busca só no host oficial do Olinda, sem seguir redirecionamento e com no
máximo 5 segundos por chamada. A última cotação lida fica 1 hora em
memória por moeda: dentro da validade ela nem vai à rede; vencida, ela
ainda é o fallback se o Banco Central não responder. A busca inteira tem
teto de 15 segundos para não prender uma thread da API.
"""

import logging
import threading
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx

from dtos.cotacao import CotacaoResponse
from dtos.tipos import MOEDA_PADRAO, arredondar_cotacao, validar_moeda

logger = logging.getLogger(__name__)

HOST_BANCO_CENTRAL = "https://olinda.bcb.gov.br"
URL_COTACAO_MOEDA_DIA = (
    f"{HOST_BANCO_CENTRAL}/olinda/servico/PTAX/versao/v1/odata/CotacaoMoedaDia"
)
TIMEOUT_SEGUNDOS = 5.0
TIMEOUT_TOTAL_SEGUNDOS = 15.0
CACHE_VALIDADE = timedelta(hours=1)
RECUO_MAXIMO_DIAS = 7
FUSO_BANCO_CENTRAL = ZoneInfo("America/Sao_Paulo")

# Recurso `Moedas` da PTAX em 14/12/2026. Das moedas que o app aceita,
# ficam de fora ARS, UYU, PYG, CLP, COP, MXN e CNY (`docs/cotacao.md`).
MOEDAS_COM_PTAX = frozenset({"AUD", "CAD", "CHF", "EUR", "GBP", "JPY", "USD"})
TIPOS_FECHAMENTO_PTAX = frozenset({"fechamento", "fechamento ptax"})

ERRO_MOEDA_INVALIDA = "moeda_invalida"
ERRO_COTACAO_INDISPONIVEL = "cotacao_indisponivel"
ERRO_BANCO_CENTRAL_INDISPONIVEL = "banco_central_indisponivel"


class CotacaoInvalida(Exception):
    pass


class CotacaoIndisponivel(Exception):
    pass


class BancoCentralIndisponivel(Exception):
    pass


_lock = threading.Lock()
_cache: dict[str, tuple[datetime, CotacaoResponse]] = {}


def _agora() -> datetime:
    return datetime.now(timezone.utc)


def _monotonico() -> float:
    return time.monotonic()


def _hoje() -> date:
    # Dia útil da PTAX é o dia do calendário de Brasília, não o dia UTC.
    return _agora().astimezone(FUSO_BANCO_CENTRAL).date()


def limpar_cache() -> None:
    with _lock:
        _cache.clear()


def _ler_cache(moeda: str) -> tuple[datetime, CotacaoResponse] | None:
    with _lock:
        return _cache.get(moeda)


def _guardar_cache(resposta: CotacaoResponse, agora: datetime) -> None:
    with _lock:
        _cache[resposta.moeda] = (agora, resposta)


def validar_moeda_cotacao(moeda: str) -> str:
    try:
        codigo = validar_moeda(moeda)
    except ValueError as exc:
        raise CotacaoInvalida() from exc
    if codigo is None or codigo == MOEDA_PADRAO:
        raise CotacaoInvalida()
    return codigo


def _url_cotacao(moeda: str, dia: date) -> str:
    data = dia.strftime("%m-%d-%Y")
    return (
        f"{URL_COTACAO_MOEDA_DIA}(moeda=@moeda,dataCotacao=@dataCotacao)"
        f"?@moeda='{moeda}'&@dataCotacao='{data}'&$top=100&$format=json"
    )


def _extrair_ptax_de_venda(boletins) -> Decimal | None:
    """Fechamento PTAX de uma lista de boletins, ou o último valor sem tipo.

    O Olinda devolve os boletins do dia em ordem (abertura, intermediários
    e fechamento). Quando `tipoBoletim` existe, a PTAX é o "Fechamento";
    o recurso do dia também usa o rótulo "Fechamento PTAX". "Fechamento
    Interbancário" não serve. Uma resposta sem esse campo (o formato mínimo
    usado em testes) vale pelo último boletim com `cotacaoVenda` válida.
    """
    validos = []
    for boletim in boletins:
        if not isinstance(boletim, dict):
            continue
        try:
            cotacao = arredondar_cotacao(boletim.get("cotacaoVenda"))
        except ValueError:
            continue
        if cotacao <= 0:
            continue
        validos.append((boletim, cotacao))

    if not validos:
        return None

    tipados = [
        (boletim, cotacao)
        for boletim, cotacao in validos
        if boletim.get("tipoBoletim") is not None
    ]
    if tipados:
        for boletim, cotacao in reversed(tipados):
            tipo = str(boletim.get("tipoBoletim", "")).strip().lower()
            if tipo in TIPOS_FECHAMENTO_PTAX:
                return cotacao
        return None

    return validos[-1][1]


def _consultar_dia(
    moeda: str, dia: date, timeout: float = TIMEOUT_SEGUNDOS
) -> CotacaoResponse | None:
    resposta_http = httpx.get(
        _url_cotacao(moeda, dia),
        timeout=timeout,
        follow_redirects=False,
    )
    if resposta_http.status_code != 200:
        raise BancoCentralIndisponivel()

    try:
        corpo = resposta_http.json()
    except ValueError as exc:
        raise BancoCentralIndisponivel() from exc
    boletins = corpo.get("value") if isinstance(corpo, dict) else None
    if not isinstance(boletins, list):
        raise BancoCentralIndisponivel()

    cotacao = _extrair_ptax_de_venda(boletins)
    if cotacao is None:
        return None
    return CotacaoResponse(
        moeda=moeda,
        cotacao=cotacao,
        data=dia,
        fonte="PTAX",
    )


def _buscar_na_fonte(moeda: str) -> CotacaoResponse | None:
    hoje = _hoje()
    inicio = _monotonico()
    # Inclui o dia inicial e o dia exatamente 7 dias antes, sem ultrapassar
    # o teto total: sem ele, várias respostas lentas de 5 s em fila prendiam
    # uma thread da API quando o Banco Central estava lento.
    for passo in range(RECUO_MAXIMO_DIAS + 1):
        dia = hoje - timedelta(days=passo)
        # PTAX só sai em dia útil. Feriado e dia ainda sem fechamento
        # voltam com `value` vazio e fazem a busca recuar dentro da janela.
        if dia.weekday() >= 5:
            continue
        restante = TIMEOUT_TOTAL_SEGUNDOS - (_monotonico() - inicio)
        if restante <= 0:
            raise BancoCentralIndisponivel()
        achada = _consultar_dia(
            moeda, dia, timeout=min(TIMEOUT_SEGUNDOS, restante)
        )
        if achada is not None:
            return achada
    return None


def _cache_fresco(
    entrada: tuple[datetime, CotacaoResponse], agora: datetime
) -> bool:
    obtida_em, _ = entrada
    idade = agora - obtida_em
    return timedelta(0) <= idade < CACHE_VALIDADE


def buscar_cotacao(moeda: str) -> CotacaoResponse:
    """PTAX de venda mais recente da moeda, com cache de 1 hora.

    Moeda aceita pelo app mas sem PTAX (`ARS`, `CNY`, etc.) é 404 na rota;
    falha de rede/HTTP do Banco Central é 503 quando não há nada guardado.
    """
    codigo = validar_moeda_cotacao(moeda)
    if codigo not in MOEDAS_COM_PTAX:
        raise CotacaoIndisponivel()

    agora = _agora()
    entrada = _ler_cache(codigo)
    if entrada is not None and _cache_fresco(entrada, agora):
        return entrada[1]

    try:
        resposta = _buscar_na_fonte(codigo)
    except (BancoCentralIndisponivel, httpx.HTTPError) as exc:
        if entrada is not None:
            logger.warning(
                "Banco Central sem resposta; usando PTAX guardada",
                extra={"moeda": codigo},
            )
            return entrada[1]
        logger.warning("Banco Central sem resposta para PTAX", extra={"moeda": codigo})
        raise BancoCentralIndisponivel() from exc

    if resposta is None:
        raise CotacaoIndisponivel()

    _guardar_cache(resposta, _agora())
    return resposta
