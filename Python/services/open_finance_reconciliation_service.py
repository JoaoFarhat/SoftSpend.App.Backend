import logging
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from difflib import SequenceMatcher

from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import models
from database import transacional
from dtos.open_finance import ExpenseTransactionMatchResponse
from repositories import open_finance_repository
from services.dia_calendario import data_do_dia

logger = logging.getLogger(__name__)

STATUS_AUTO_MATCHED = "AUTO_MATCHED"
STATUS_REVIEW = "REVIEW"


def _normalizar_texto(valor: str | None) -> str:
    if not valor:
        return ""
    texto = unicodedata.normalize("NFD", valor)
    texto = texto.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", " ", texto.lower()).strip()


def _pontuacao_texto(gasto: models.Gasto, transacao) -> int:
    titulo = _normalizar_texto(gasto.titulo)
    # `transacao` não precisa ser o ORM: basta expor os campos de texto.
    descricao = _normalizar_texto(
        getattr(transacao, "merchant_name", None)
        or getattr(transacao, "description", None)
        or getattr(transacao, "description_raw", None)
    )
    if not titulo or not descricao:
        return 0
    if titulo in descricao or descricao in titulo:
        return 20
    return int(SequenceMatcher(None, titulo, descricao).ratio() * 20)


def _data_gasto(gasto: models.Gasto):
    # O dia de calendário é o `data_dia` (a data que o aparelho mandou); o
    # instante `data` em UTC leria o dia errado em fuso a leste de Greenwich.
    return data_do_dia(gasto.dia)


def _data_transacao(transacao):
    data = getattr(transacao, "date", None)
    # A coluna do ORM é DateTime; a compra da prévia da fatura é `date`.
    if isinstance(data, datetime):
        return data.date()
    return data


def _valor_decimal(valor) -> Decimal | None:
    if valor is None:
        return None
    return Decimal(str(valor))


class _TransacoesSemMatch:
    """Compras sem vínculo indexadas por valor e dia para a conciliação em lote.

    A entrada vem ordenada por data e id, como a consulta individual; a janela
    é percorrida em dias crescentes, então essa ordem decide os empates.
    Estornos e compras sem valor ou data nunca são candidatos e ficam fora
    do índice.
    """

    def __init__(self, transacoes):
        self._por_valor = {}
        self._total = 0
        for transacao in transacoes:
            if transacao.type is not None and transacao.type != "DEBIT":
                continue
            valor = _valor_decimal(transacao.amount)
            data = _data_transacao(transacao)
            if valor is None or data is None:
                continue
            por_data = self._por_valor.setdefault(valor, {})
            por_data.setdefault(data, []).append(transacao)
            self._total += 1

    def __bool__(self) -> bool:
        return self._total > 0

    def para_gasto(self, gasto: models.Gasto):
        data_gasto = _data_gasto(gasto)
        valor = _valor_decimal(gasto.valor)
        if not data_gasto or valor is None:
            return []
        por_data = self._por_valor.get(valor)
        if not por_data:
            return []

        achados = []
        for deslocamento in range(-1, 6):
            achados.extend(
                por_data.get(data_gasto + timedelta(days=deslocamento), ())
            )
        return achados

    def remover(self, transacao) -> None:
        valor = _valor_decimal(transacao.amount)
        data = _data_transacao(transacao)
        por_data = self._por_valor.get(valor) if valor is not None else None
        if not por_data or data is None:
            return
        lista = por_data.get(data, [])
        for indice, atual in enumerate(lista):
            if atual is transacao:
                del lista[indice]
                self._total -= 1
                return


def _pontuacao(gasto: models.Gasto, transacao) -> int | None:
    if gasto.valor is None or transacao.amount is None:
        return None
    if _valor_decimal(gasto.valor) != _valor_decimal(transacao.amount):
        return None

    data_gasto = _data_gasto(gasto)
    data_transacao = _data_transacao(transacao)
    if not data_gasto or not data_transacao:
        return None

    diferenca_dias = (data_transacao - data_gasto).days
    if diferenca_dias < -1 or diferenca_dias > 5:
        return None

    pontos = 60
    if diferenca_dias == 0:
        pontos += 20
    elif abs(diferenca_dias) == 1:
        pontos += 15
    elif abs(diferenca_dias) == 2:
        pontos += 10
    else:
        pontos += 5

    pontos += _pontuacao_texto(gasto, transacao)
    return min(pontos, 100)


def _candidatos(db: Session, gasto: models.Gasto, user_id: str):
    data_gasto = _data_gasto(gasto)
    if not data_gasto or gasto.valor is None:
        return []

    inicio = datetime.combine(
        data_gasto - timedelta(days=1), datetime.min.time(), timezone.utc
    )
    fim = datetime.combine(
        data_gasto + timedelta(days=6), datetime.min.time(), timezone.utc
    )
    return (
        db.query(models.CreditCardTransaction)
        .outerjoin(
            models.ExpenseTransactionMatch,
            models.ExpenseTransactionMatch.cartao_transacao_id
            == models.CreditCardTransaction.id,
        )
        .filter(
            models.CreditCardTransaction.user_id == user_id,
            models.CreditCardTransaction.amount == gasto.valor,
            models.CreditCardTransaction.date >= inicio,
            models.CreditCardTransaction.date < fim,
            or_(
                models.CreditCardTransaction.type.is_(None),
                models.CreditCardTransaction.type == "DEBIT",
            ),
            models.ExpenseTransactionMatch.id.is_(None),
        )
        .order_by(
            models.CreditCardTransaction.date,
            models.CreditCardTransaction.id,
        )
        .all()
    )


def _match_continua_valido(match: models.ExpenseTransactionMatch) -> bool:
    return _pontuacao(match.gasto, match.transacao) is not None


def conciliar_gasto(
    db: Session,
    gasto: models.Gasto,
    user_id: str,
    transacoes: _TransacoesSemMatch | None = None,
) -> models.ExpenseTransactionMatch | None:
    if gasto.open_finance_match:
        if _match_continua_valido(gasto.open_finance_match):
            return gasto.open_finance_match
        match = gasto.open_finance_match
        gasto.open_finance_match = None
        if match.transacao:
            match.transacao.open_finance_match = None
        open_finance_repository.remover_match(db, match)

    if transacoes is None:
        transacoes_candidatas = _candidatos(db, gasto, user_id)
    else:
        transacoes_candidatas = transacoes.para_gasto(gasto)

    candidatos = []
    for transacao in transacoes_candidatas:
        score = _pontuacao(gasto, transacao)
        if score is not None:
            candidatos.append((score, transacao))

    if not candidatos:
        return None

    candidatos.sort(key=lambda item: item[0], reverse=True)
    score, transacao = candidatos[0]
    empate = len(candidatos) > 1 and candidatos[1][0] == score

    if score >= 80 and not empate:
        status = STATUS_AUTO_MATCHED
    elif score >= 65:
        status = STATUS_REVIEW
    else:
        return None

    # A busca acima é leitura comum: no MySQL (REPEATABLE READ) ela usa a foto
    # tirada antes da trava da viagem e não vê o vínculo que outro pedido acabou
    # de gravar para a mesma compra (ou para este gasto). O savepoint isola o
    # insert: se ele esbarrar no único, só ele é desfeito — o gasto e a fatura
    # do pedido continuam — e o gasto fica `PENDENTE` nesta vez; a próxima
    # conciliação acerta.
    try:
        with db.begin_nested():
            match = open_finance_repository.criar_match(
                db, gasto, transacao, status=status, score=score
            )
    except IntegrityError:
        logger.info("vínculo já gravado por outro pedido (gasto %s)", gasto.id)
        if transacoes is not None:
            transacoes.remover(transacao)
        return None
    gasto.open_finance_match = match
    transacao.open_finance_match = match
    if transacoes is not None:
        transacoes.remover(transacao)
    return match


def conciliar_usuario(db: Session, user_id: str) -> int:
    for match in open_finance_repository.listar_matches_usuario(
        db, user_id, para_conciliacao=True
    ):
        if not _match_continua_valido(match):
            if match.gasto:
                match.gasto.open_finance_match = None
            if match.transacao:
                match.transacao.open_finance_match = None
            open_finance_repository.remover_match(db, match)

    # Uma leitura traz as compras aguardando vínculo; o índice em memória
    # responde por valor e janela de data no lugar de uma consulta por gasto.
    # Sem compra elegível nenhum gasto pode casar, então nem os gastos são
    # carregados.
    transacoes = _TransacoesSemMatch(
        open_finance_repository.listar_transacoes_sem_match(db, user_id)
    )
    if not transacoes:
        return 0

    total = 0
    for gasto in open_finance_repository.listar_gastos_sem_match(db, user_id):
        if conciliar_gasto(db, gasto, user_id, transacoes):
            total += 1
    return total


# Casos de uso das rotas `.../matches/{id}` (Open Finance e fatura importada):
# cada um é a sua unidade de trabalho; `None` quando o vínculo não é do usuário.


@transacional
def confirmar_match_do_usuario(
    db: Session, user_id: str, match_id: int
) -> models.ExpenseTransactionMatch | None:
    match = open_finance_repository.buscar_match(db, user_id, match_id)
    if not match:
        return None
    return open_finance_repository.confirmar_match(db, match)


@transacional
def remover_match_do_usuario(
    db: Session, user_id: str, match_id: int
) -> ExpenseTransactionMatchResponse | None:
    """Remove o vínculo (o gasto volta a `PENDENTE`); devolve como ele era."""
    match = open_finance_repository.buscar_match(db, user_id, match_id)
    if not match:
        return None
    resposta = ExpenseTransactionMatchResponse.model_validate(match)
    open_finance_repository.remover_match(db, match)
    return resposta
