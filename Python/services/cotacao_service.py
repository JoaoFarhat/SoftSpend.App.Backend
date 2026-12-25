"""Cotação do dia pelo fechamento PTAX do Banco Central (`docs/cotacao-do-dia.md`).

Fonte única: o arquivo `https://www4.bcb.gov.br/Download/fechamento/AAAAMMDD.csv`
do dia do boletim (sem cabeçalho, `;`, 8 colunas, vírgula decimal). A coluna
usada é a de venda. Cada arquivo baixado fica gravado em `cotacoes_dia`
(todas as moedas dele), então um pedido repetido não volta ao Banco Central.

A busca no Banco Central roda sem transação aberta no banco (o que estiver
aberto é encerrado antes), tem teto de 5 segundos por fase do `httpx` e
prazo total de 12 segundos por pedido, sem seguir redirecionamento. Se ela
falhar ou o prazo estourar, nada desta consulta é gravado.
"""

import logging
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from dtos.cotacao import CotacaoResponse
from dtos.tipos import MOEDA_PADRAO, arredondar_cotacao, validar_moeda
from models.cotacao import MARCA_SEM_BOLETIM, CotacaoDia

logger = logging.getLogger(__name__)

URL_FECHAMENTO = "https://www4.bcb.gov.br/Download/fechamento/{:%Y%m%d}.csv"
TIMEOUT_SEGUNDOS = 5.0
# O recuo pode baixar 6 arquivos; sem um teto do pedido inteiro, 5 s por
# fase do httpx em cada um prenderia uma thread da API por meio minuto.
PRAZO_TOTAL_SEGUNDOS = 12.0
# Do dia pedido até o dia exatamente 7 dias antes (Carnaval com fim de
# semana são 4 dias seguidos sem boletim).
RECUO_MAXIMO_DIAS = 7
# A marca de dia sem boletim só é definitiva quando já foi gravada com o
# dia tendo 7 dias ou mais. Antes disso o 404 pode ter sido passageiro e o
# arquivo ainda pode aparecer.
IDADE_MARCA_DEFINITIVA = timedelta(days=7)
# Mesmo limite do `data_local` do dia (±5 anos).
ANTIGUIDADE_MAXIMA = timedelta(days=5 * 366)
# Dia recente sem boletim (hoje e os 2 dias antes) nunca vira marca no
# banco: o boletim pode sair mais tarde ou o 404 pode ser passageiro. Fica
# só lembrado em memória por este tempo, para cada pedido da manhã não ir
# ao Banco Central só para ouvir 404 de novo.
DIAS_SEM_MARCA = 2
HOJE_SEM_BOLETIM_VALIDADE = timedelta(minutes=10)
FUSO_BANCO_CENTRAL = ZoneInfo("America/Sao_Paulo")
CASAS_VENDA = Decimal("0.00000001")
FONTE = "PTAX"

ERRO_MOEDA_INVALIDA = "moeda_invalida"
ERRO_DATA_INVALIDA = "data_invalida"
ERRO_COTACAO_INDISPONIVEL = "cotacao_indisponivel"
ERRO_BANCO_CENTRAL_INDISPONIVEL = "banco_central_indisponivel"


class CotacaoInvalida(Exception):
    """Pedido inválido (422); `codigo` vai no corpo do erro."""

    def __init__(self, codigo: str):
        super().__init__(codigo)
        self.codigo = codigo


class CotacaoIndisponivel(Exception):
    pass


class BancoCentralIndisponivel(Exception):
    pass


@dataclass(frozen=True)
class _Achada:
    data: date
    venda: Decimal


_lock = threading.Lock()
_hoje_sem_boletim: dict[date, datetime] = {}


def _agora() -> datetime:
    return datetime.now(timezone.utc)


def _agora_banco() -> datetime:
    # `cotacoes_dia.criado_em` é UTC sem fuso, como no model.
    return _agora().replace(tzinfo=None)


def _relogio() -> float:
    """Separado para o teste avançar o relógio sem mexer no `time` global."""
    return time.monotonic()


def _hoje() -> date:
    # O boletim é do dia de Brasília, não do dia UTC.
    return _agora().astimezone(FUSO_BANCO_CENTRAL).date()


def limpar_cache() -> None:
    with _lock:
        _hoje_sem_boletim.clear()


def _lembrar_recente_sem_boletim(dia: date) -> None:
    with _lock:
        _hoje_sem_boletim[dia] = _agora()


def _recente_ainda_sem_boletim(dia: date) -> bool:
    with _lock:
        visto = _hoje_sem_boletim.get(dia)
    if visto is None:
        return False
    return timedelta(0) <= _agora() - visto < HOJE_SEM_BOLETIM_VALIDADE


def validar_moeda_cotacao(moeda: str) -> str:
    try:
        codigo = validar_moeda(moeda)
    except ValueError as exc:
        raise CotacaoInvalida(ERRO_MOEDA_INVALIDA) from exc
    if codigo is None or codigo == MOEDA_PADRAO:
        raise CotacaoInvalida(ERRO_MOEDA_INVALIDA)
    return codigo


def validar_data(data: date | None, hoje: date) -> date:
    if data is None:
        return hoje
    if data > hoje or data < hoje - ANTIGUIDADE_MAXIMA:
        raise CotacaoInvalida(ERRO_DATA_INVALIDA)
    return data


# ------------------------------------------------------------ Banco Central


def _decimal_brasileiro(texto: str) -> Decimal:
    valor = Decimal(texto.strip().replace(",", "."))
    if not valor.is_finite():
        raise InvalidOperation(texto)
    return valor


def ler_fechamento(conteudo: bytes, dia: date) -> dict[str, Decimal]:
    """Sigla → venda de um arquivo de fechamento; ValueError se não for um.

    Linha em branco é ignorada; qualquer outra coisa fora do formato (outra
    data, colunas a menos, número inválido, venda <= 0) recusa o arquivo
    inteiro — melhor 503 do que gravar uma taxa errada.
    """
    try:
        texto = conteudo.decode("latin-1")
    except UnicodeDecodeError as exc:  # pragma: no cover - latin-1 aceita tudo
        raise ValueError("arquivo ilegível") from exc
    data_esperada = dia.strftime("%d/%m/%Y")
    vendas: dict[str, Decimal] = {}
    for linha in texto.splitlines():
        if not linha.strip():
            continue
        colunas = [coluna.strip() for coluna in linha.split(";")]
        if len(colunas) != 8:
            raise ValueError("linha sem 8 colunas")
        data, _codigo, _tipo, sigla, _compra, venda_texto, _pc, _pv = colunas
        if data != data_esperada:
            raise ValueError("linha de outra data")
        if len(sigla) != 3 or not sigla.isalpha() or not sigla.isupper():
            raise ValueError("sigla inválida")
        try:
            venda = _decimal_brasileiro(venda_texto)
        except InvalidOperation as exc:
            raise ValueError("venda inválida") from exc
        if venda <= 0:
            raise ValueError("venda não positiva")
        vendas.setdefault(sigla, venda.quantize(CASAS_VENDA, rounding=ROUND_HALF_UP))
    if not vendas:
        raise ValueError("arquivo vazio")
    return vendas


def baixar_fechamento(
    dia: date, timeout: float = TIMEOUT_SEGUNDOS
) -> dict[str, Decimal] | None:
    """Arquivo de fechamento do dia; None se o Banco Central não tem (404)."""
    try:
        resposta = httpx.get(
            URL_FECHAMENTO.format(dia),
            timeout=timeout,
            follow_redirects=False,
        )
    except httpx.HTTPError as exc:
        logger.warning("Banco Central sem resposta: %s", type(exc).__name__)
        raise BancoCentralIndisponivel() from exc
    if resposta.status_code == 404:
        return None
    if resposta.status_code != 200:
        logger.warning("Banco Central respondeu HTTP %s", resposta.status_code)
        raise BancoCentralIndisponivel()
    try:
        return ler_fechamento(resposta.content, dia)
    except ValueError as exc:
        logger.warning("Arquivo de fechamento fora do formato: %s", exc)
        raise BancoCentralIndisponivel() from exc


# ------------------------------------------------------------ banco


def _linhas_do_dia(db: Session, dia: date, moeda: str) -> dict[str, CotacaoDia]:
    linhas = db.scalars(
        select(CotacaoDia).where(
            CotacaoDia.data == dia,
            CotacaoDia.moeda.in_((moeda, MARCA_SEM_BOLETIM)),
        )
    ).all()
    return {linha.moeda: linha for linha in linhas}


def _dia_com_arquivo(db: Session, dia: date) -> bool:
    return (
        db.execute(
            select(CotacaoDia.id)
            .where(
                CotacaoDia.data == dia,
                CotacaoDia.moeda != MARCA_SEM_BOLETIM,
            )
            .limit(1)
        ).first()
        is not None
    )


def _marca_definitiva(marca: CotacaoDia) -> bool:
    inicio_do_dia = datetime.combine(marca.data, datetime.min.time())
    return marca.criado_em - inicio_do_dia >= IDADE_MARCA_DEFINITIVA


def _gravar(
    db: Session, linhas: list[CotacaoDia], apagar_marca_de: date | None = None
) -> None:
    """Grava um grupo de linhas; se outro pedido já gravou, fica com o dele.

    A marca e as linhas do arquivo ficam no mesmo savepoint: se o índice
    único acusar que outro pedido gravou o arquivo antes, o rollback do
    savepoint também desfaz a remoção da marca.
    """
    try:
        with db.begin_nested():
            if apagar_marca_de is not None:
                db.execute(
                    delete(CotacaoDia).where(
                        CotacaoDia.data == apagar_marca_de,
                        CotacaoDia.moeda == MARCA_SEM_BOLETIM,
                    )
                )
            db.add_all(linhas)
            db.flush()
    except IntegrityError:
        # O mesmo arquivo (ou a mesma marca) chegou antes por outro pedido.
        pass
    db.commit()


def _regravar_marca(db: Session, dia: date) -> None:
    """Renova o `criado_em` de uma marca que o Banco Central voltou a negar."""
    db.execute(
        update(CotacaoDia)
        .where(
            CotacaoDia.data == dia,
            CotacaoDia.moeda == MARCA_SEM_BOLETIM,
        )
        .values(criado_em=_agora_banco())
    )
    db.commit()


def _encerrar_transacao(db: Session) -> None:
    # A espera do Banco Central não pode segurar transação (nem travas)
    # aberta no MySQL.
    if db.in_transaction():
        db.commit()


def _buscar(db: Session, moeda: str, pedida: date, hoje: date) -> _Achada:
    inicio = _relogio()
    # (dia, renovar): marca nova ou uma marca ainda não definitiva cujo 404
    # se repetiu. Como nas outras falhas da fonte, nada disso é gravado se um
    # download seguinte falhar ou o prazo total estourar.
    marcas_pendentes: list[tuple[date, bool]] = []

    def prazo_restante() -> float:
        restante = PRAZO_TOTAL_SEGUNDOS - (_relogio() - inicio)
        if restante <= 0:
            logger.warning(
                "Banco Central passou do prazo total de %s s",
                PRAZO_TOTAL_SEGUNDOS,
            )
            raise BancoCentralIndisponivel()
        return restante

    def gravar_marcas():
        # Uma por vez: a marca que outro pedido já gravou não leva as outras.
        for dia_sem_boletim, renovar in marcas_pendentes:
            if renovar:
                _regravar_marca(db, dia_sem_boletim)
            else:
                _gravar(
                    db,
                    [
                        CotacaoDia(
                            data=dia_sem_boletim,
                            moeda=MARCA_SEM_BOLETIM,
                            venda=None,
                            criado_em=_agora_banco(),
                        )
                    ],
                )
        marcas_pendentes.clear()

    for passo in range(RECUO_MAXIMO_DIAS + 1):
        prazo_restante()
        dia = pedida - timedelta(days=passo)
        if dia.weekday() >= 5:
            continue

        gravadas = _linhas_do_dia(db, dia, moeda)
        if moeda in gravadas:
            gravar_marcas()
            return _Achada(dia, gravadas[moeda].venda)

        marca = gravadas.get(MARCA_SEM_BOLETIM)
        if _dia_com_arquivo(db, dia):
            # O arquivo do dia já está aqui e não tem a moeda.
            gravar_marcas()
            raise CotacaoIndisponivel()
        if marca is not None and _marca_definitiva(marca):
            continue

        recente = dia >= hoje - timedelta(days=DIAS_SEM_MARCA)
        if marca is None and recente and _recente_ainda_sem_boletim(dia):
            continue

        restante = prazo_restante()
        _encerrar_transacao(db)
        if restante < TIMEOUT_SEGUNDOS:
            vendas = baixar_fechamento(dia, timeout=restante)
        else:
            vendas = baixar_fechamento(dia)
        prazo_restante()
        if vendas is None:
            if marca is not None:
                marcas_pendentes.append((dia, True))
            elif recente:
                _lembrar_recente_sem_boletim(dia)
            else:
                marcas_pendentes.append((dia, False))
            continue

        gravar_marcas()
        _gravar(
            db,
            [
                CotacaoDia(data=dia, moeda=sigla, venda=venda)
                for sigla, venda in vendas.items()
            ],
            apagar_marca_de=dia,
        )
        if moeda not in vendas:
            raise CotacaoIndisponivel()
        return _Achada(dia, vendas[moeda])

    gravar_marcas()
    raise CotacaoIndisponivel()


def buscar_cotacao(
    db: Session, moeda: str, data: date | None = None
) -> CotacaoResponse:
    """Venda do fechamento PTAX do último dia útil com boletim até `data`.

    Erros: `CotacaoInvalida` (422), `CotacaoIndisponivel` (404) e
    `BancoCentralIndisponivel` (503, sem gravar nada).
    """
    codigo = validar_moeda_cotacao(moeda)
    hoje = _hoje()
    pedida = validar_data(data, hoje)

    achada = _buscar(db, codigo, pedida, hoje)
    cotacao = arredondar_cotacao(achada.venda)
    if cotacao <= 0:
        # Venda menor que 0,0000005 sumiria nas 6 casas.
        raise CotacaoIndisponivel()
    return CotacaoResponse(
        moeda=codigo,
        cotacao=cotacao,
        data_cotacao=achada.data,
        data_pedida=pedida,
        data=achada.data,
        fonte=FONTE,
    )
