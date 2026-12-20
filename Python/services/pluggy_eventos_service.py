"""Fila dos eventos do webhook do Pluggy, gravada no banco.

Antes, o webhook respondia 200 e processava em `BackgroundTasks`: se o
processo reiniciasse (deploy) ou o MySQL falhasse no meio, o Pluggy já tinha
recebido 200 e não reenviava — um `transactions/deleted` perdido deixava a
compra apagada no app para sempre. Agora:

1. o webhook só grava o evento em `pluggy_eventos` (`registrar`; `event_id`
   único, reenvio vira no-op) e responde 200 depois do commit. Falha do banco
   dá 500 e o Pluggy reenvia;
2. um worker no mesmo processo (`executar_worker`, ligado no `lifespan` do
   `main.py` quando o Open Finance está ligado) pega um evento por vez
   (`reservar`: `SELECT ... FOR UPDATE SKIP LOCKED` + `UPDATE` condicional,
   de modo que dois workers nunca pegam o mesmo), processa com
   `open_finance_service.processar_evento` e marca `feito`, ou `falhou` com a
   próxima tentativa em espera crescente (`espera`) até `TETO_TENTATIVAS`
   (trava vencida no teto vira `falhou` sem nova tentativa, para um evento
   que derruba o processo não rodar para sempre);
3. ao subir, o worker roda na hora e pega os pendentes deixados pelo processo
   anterior. Evento que estava `processando` quando o processo morreu volta a
   ser elegível quando a `travado_ate` vence; num desligamento normal o
   worker devolve o evento a `pendente` na hora (`_soltar`).

O processamento de cada tipo é idempotente: a sincronização relê o item
inteiro no Pluggy e faz upsert; o `transactions/deleted` apaga por id (apagar
de novo não faz nada); os de status regravam o mesmo status.
"""

import asyncio
import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from fastapi.concurrency import run_in_threadpool
from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

import database
from models.pluggy_evento import PluggyEvento
from services import open_finance_service

logger = logging.getLogger(__name__)

PENDENTE = "pendente"
PROCESSANDO = "processando"
FEITO = "feito"
FALHOU = "falhou"

TETO_TENTATIVAS = 10
ESPERA_BASE = timedelta(seconds=30)
ESPERA_MAXIMA = timedelta(hours=1)
# Quanto tempo um worker tem para terminar um evento antes de outro poder
# pegá-lo (o processo pode ter morrido no meio). Folga larga: a sincronização
# de um item pagina contas, faturas e transações no Pluggy.
TRAVA = timedelta(minutes=10)
INTERVALO_SEGUNDOS = 5.0
LOTE = 20
GUARDAR_FEITOS = timedelta(days=30)
INTERVALO_LIMPEZA = timedelta(hours=1)

_EVENT_ID_MAX = 100

_acordar: asyncio.Event | None = None


@dataclass(frozen=True)
class Reserva:
    id: int
    event_id: str
    tipo: str
    payload: str
    tentativas: int


def _agora() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _sha256(dados: bytes) -> str:
    return hashlib.sha256(dados).hexdigest()


def event_id_de(evento: dict[str, Any], corpo: bytes) -> str:
    """`eventId` do Pluggy; sem ele, o hash do corpo (reenvio igual não duplica)."""
    bruto = evento.get("eventId")
    if isinstance(bruto, str) and bruto.strip():
        bruto = bruto.strip()
        if len(bruto) <= _EVENT_ID_MAX:
            return bruto
        return "sha256:" + _sha256(bruto.encode("utf-8"))
    return "corpo:" + _sha256(corpo)


def espera(tentativas: int) -> timedelta:
    """Espera antes da próxima tentativa: 30 s, 1 min, 2 min, ... até 1 h."""
    expoente = max(tentativas - 1, 0)
    if expoente > 20:
        return ESPERA_MAXIMA
    return min(ESPERA_BASE * (2**expoente), ESPERA_MAXIMA)


def registrar(
    db: Session, evento: dict[str, Any], corpo: bytes, agora: datetime | None = None
) -> bool:
    """Grava o evento como pendente e faz commit. Devolve False se já existia."""
    agora = agora or _agora()
    item_id = evento.get("itemId")
    linha = PluggyEvento(
        event_id=event_id_de(evento, corpo),
        tipo=str(evento.get("event") or "")[:60],
        item_id=item_id[:64] if isinstance(item_id, str) else None,
        payload=corpo.decode("utf-8", errors="replace"),
        status=PENDENTE,
        tentativas=0,
        proxima_tentativa=agora,
        recebido_em=agora,
    )
    try:
        with db.begin_nested():
            db.add(linha)
            db.flush()
    except IntegrityError:
        # Reenvio do Pluggy (ou dois pedidos iguais ao mesmo tempo): o
        # savepoint desfez só este insert; o evento já está gravado.
        db.commit()
        return False
    db.commit()
    return True


def _elegivel(agora: datetime):
    return or_(
        and_(
            PluggyEvento.status.in_((PENDENTE, FALHOU)),
            PluggyEvento.proxima_tentativa.is_not(None),
            PluggyEvento.proxima_tentativa <= agora,
        ),
        and_(
            PluggyEvento.status == PROCESSANDO,
            PluggyEvento.travado_ate <= agora,
        ),
    )


def _candidato(db: Session, agora: datetime) -> int | None:
    """Id do próximo evento elegível, pulando os travados por outro worker."""
    return db.execute(
        select(PluggyEvento.id)
        .where(_elegivel(agora))
        .order_by(PluggyEvento.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    ).scalar()


def _desistir_trava_vencida_no_teto(
    db: Session, evento_id: int, agora: datetime
) -> bool:
    """Encerra um evento cuja trava venceu depois da última tentativa."""
    resultado = db.execute(
        update(PluggyEvento)
        .where(
            PluggyEvento.id == evento_id,
            PluggyEvento.status == PROCESSANDO,
            PluggyEvento.travado_ate <= agora,
            PluggyEvento.tentativas >= TETO_TENTATIVAS,
        )
        .values(
            status=FALHOU,
            proxima_tentativa=None,
            travado_ate=None,
            erro="TetoDeTentativas: trava vencida",
        )
        .execution_options(synchronize_session=False)
    )
    return resultado.rowcount == 1


def _tomar(db: Session, evento_id: int, agora: datetime) -> bool:
    """Marca `processando` só se o evento ainda estiver elegível.

    O `WHERE` repete a elegibilidade: mesmo num banco sem `SKIP LOCKED` (o
    SQLite dos testes), dois workers que leram o mesmo candidato não ficam
    os dois com ele — o segundo `UPDATE` não acha a linha.
    """
    resultado = db.execute(
        update(PluggyEvento)
        .where(PluggyEvento.id == evento_id, _elegivel(agora))
        .values(
            status=PROCESSANDO,
            travado_ate=agora + TRAVA,
            tentativas=PluggyEvento.tentativas + 1,
        )
        .execution_options(synchronize_session=False)
    )
    return resultado.rowcount == 1


def reservar(db: Session, agora: datetime | None = None) -> Reserva | None:
    """Pega o próximo evento elegível para este worker (com commit)."""
    agora = agora or _agora()
    for _ in range(5):
        evento_id = _candidato(db, agora)
        if evento_id is None:
            db.commit()
            return None
        if _desistir_trava_vencida_no_teto(db, evento_id, agora):
            db.commit()
            continue
        tomou = _tomar(db, evento_id, agora)
        db.commit()
        if not tomou:
            continue
        linha = db.execute(
            select(
                PluggyEvento.event_id,
                PluggyEvento.tipo,
                PluggyEvento.payload,
                PluggyEvento.tentativas,
            ).where(PluggyEvento.id == evento_id)
        ).one()
        db.commit()
        return Reserva(
            id=evento_id,
            event_id=linha.event_id,
            tipo=linha.tipo,
            payload=linha.payload,
            tentativas=linha.tentativas,
        )
    return None


def concluir(db: Session, evento_id: int, agora: datetime | None = None) -> None:
    agora = agora or _agora()
    db.execute(
        update(PluggyEvento)
        .where(PluggyEvento.id == evento_id, PluggyEvento.status == PROCESSANDO)
        .values(
            status=FEITO,
            processado_em=agora,
            proxima_tentativa=None,
            travado_ate=None,
            erro=None,
        )
        .execution_options(synchronize_session=False)
    )
    db.commit()


def erro_definitivo(exc: BaseException) -> bool:
    """Erro que não melhora tentando de novo (não gasta as tentativas)."""
    if isinstance(exc, (EventoInvalido, open_finance_service.ItemSemUsuario)):
        return True
    if isinstance(exc, open_finance_service.PluggyRequestError):
        return 400 <= exc.status_code < 500 and exc.status_code not in (408, 429)
    return False


def _texto_erro(exc: BaseException) -> str:
    # Erro do SQLAlchemy traz o SQL com os parâmetros (descrição e valor das
    # compras): guarda só o tipo.
    if isinstance(exc, SQLAlchemyError):
        origem = getattr(exc, "orig", None)
        nome = type(origem).__name__ if origem is not None else ""
        return f"{type(exc).__name__} {nome}".strip()[:500]
    return f"{type(exc).__name__}: {exc}"[:500]


def registrar_falha(
    db: Session,
    evento_id: int,
    tentativas: int,
    exc: BaseException,
    agora: datetime | None = None,
) -> datetime | None:
    """Marca `falhou`; devolve quando tenta de novo (None: desistiu)."""
    agora = agora or _agora()
    if erro_definitivo(exc) or tentativas >= TETO_TENTATIVAS:
        proxima = None
    else:
        proxima = agora + espera(tentativas)
    db.execute(
        update(PluggyEvento)
        .where(PluggyEvento.id == evento_id, PluggyEvento.status == PROCESSANDO)
        .values(
            status=FALHOU,
            proxima_tentativa=proxima,
            travado_ate=None,
            erro=_texto_erro(exc),
        )
        .execution_options(synchronize_session=False)
    )
    db.commit()
    return proxima


def _soltar(db: Session, evento_id: int, agora: datetime | None = None) -> None:
    """Devolve a `pendente` um evento interrompido no desligamento.

    A tentativa interrompida não conta: o evento não chegou a falhar.
    """
    agora = agora or _agora()
    db.execute(
        update(PluggyEvento)
        .where(PluggyEvento.id == evento_id, PluggyEvento.status == PROCESSANDO)
        .values(
            status=PENDENTE,
            proxima_tentativa=agora,
            travado_ate=None,
            tentativas=PluggyEvento.tentativas - 1,
        )
        .execution_options(synchronize_session=False)
    )
    db.commit()


def limpar_feitos(db: Session, agora: datetime | None = None) -> int:
    """Apaga os eventos `feito` há mais de 30 dias (a tabela não cresce sem fim)."""
    agora = agora or _agora()
    resultado = db.execute(
        delete(PluggyEvento)
        .where(
            PluggyEvento.status == FEITO,
            PluggyEvento.processado_em < agora - GUARDAR_FEITOS,
        )
        .execution_options(synchronize_session=False)
    )
    db.commit()
    return resultado.rowcount or 0


class EventoInvalido(Exception):
    """Payload gravado que não é um objeto JSON (não melhora tentando de novo)."""


FabricaSessao = Callable[[], Session]


def _com_sessao(fabrica: FabricaSessao | None, funcao, *args):
    db = (fabrica or database.SessionLocal)()
    try:
        return funcao(db, *args)
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def _evento_do_payload(payload: str) -> dict[str, Any]:
    try:
        evento = json.loads(payload)
    except ValueError as exc:
        raise EventoInvalido("payload não é JSON") from exc
    if not isinstance(evento, dict):
        raise EventoInvalido("payload não é um objeto JSON")
    return evento


async def _processar_reserva(reserva: Reserva, fabrica: FabricaSessao | None) -> bool:
    try:
        evento = _evento_do_payload(reserva.payload)
        await open_finance_service.processar_evento(evento)
    except asyncio.CancelledError:
        # Desligamento: devolve o evento para o próximo processo pegar na
        # hora (síncrono de propósito; a tarefa já está sendo cancelada).
        try:
            _com_sessao(fabrica, _soltar, reserva.id)
        except Exception:
            logger.warning(
                "Não foi possível devolver o evento Pluggy interrompido",
                extra={"event_id": reserva.event_id},
            )
        raise
    except Exception as exc:
        proxima = await run_in_threadpool(
            _com_sessao, fabrica, registrar_falha, reserva.id, reserva.tentativas, exc
        )
        logger.warning(
            "Falha ao processar evento Pluggy",
            extra={
                "event": reserva.tipo,
                "event_id": reserva.event_id,
                "tentativa": reserva.tentativas,
                "erro": type(exc).__name__,
                "desistiu": proxima is None,
            },
        )
        return False

    await run_in_threadpool(_com_sessao, fabrica, concluir, reserva.id)
    return True


async def processar_pendentes(
    fabrica: FabricaSessao | None = None, limite: int = LOTE
) -> int:
    """Processa até `limite` eventos elegíveis, um por vez. Devolve quantos pegou."""
    pegos = 0
    while pegos < limite:
        reserva = await run_in_threadpool(_com_sessao, fabrica, reservar)
        if reserva is None:
            break
        pegos += 1
        await _processar_reserva(reserva, fabrica)
    return pegos


def acordar() -> None:
    """Chamado pelo webhook depois de gravar: o worker não espera o intervalo."""
    if _acordar is not None:
        _acordar.set()


async def executar_worker(
    fabrica: FabricaSessao | None = None, intervalo: float = INTERVALO_SEGUNDOS
) -> None:
    """Laço do worker: roda até ser cancelado (desligamento do `lifespan`)."""
    global _acordar
    _acordar = asyncio.Event()
    ultima_limpeza: datetime | None = None
    logger.info("Worker de eventos do Pluggy iniciado")
    while True:
        _acordar.clear()
        pegos = 0
        try:
            pegos = await processar_pendentes(fabrica)
            agora = _agora()
            if ultima_limpeza is None or agora - ultima_limpeza >= INTERVALO_LIMPEZA:
                ultima_limpeza = agora
                await run_in_threadpool(_com_sessao, fabrica, limpar_feitos)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Banco fora do ar, por exemplo: o evento continua gravado e o
            # laço tenta de novo no próximo ciclo.
            logger.exception("Worker de eventos do Pluggy falhou; tenta de novo")
        if pegos >= LOTE:
            continue
        try:
            await asyncio.wait_for(_acordar.wait(), timeout=intervalo)
        except asyncio.TimeoutError:
            pass


def iniciar_worker() -> asyncio.Task:
    return asyncio.create_task(executar_worker(), name="pluggy-eventos")


async def parar_worker(tarefa: asyncio.Task) -> None:
    global _acordar
    tarefa.cancel()
    try:
        await tarefa
    except asyncio.CancelledError:
        pass
    _acordar = None
