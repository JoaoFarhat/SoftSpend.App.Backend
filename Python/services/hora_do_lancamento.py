"""Hora em que o gasto ou a viagem foi lançado (`docs/hora-do-gasto.md`).

O aparelho manda `criado_em` no `POST`; o servidor guarda em UTC sem fuso e
sem fração de segundo. A regra corrige e **nunca recusa**: um 422 por causa
da hora deixaria o gasto parado na fila do app. Sem valor (app antigo),
mais de `FOLGA_FUTURO` depois de `agora` ou mais de `LIMITE_PASSADO` antes
dele, vale a hora do servidor.
"""
from datetime import datetime, timedelta, timezone

# Relógio do aparelho um pouco adiantado ainda é aceito.
FOLGA_FUTURO = timedelta(minutes=5)
# Gasto lançado offline e sincronizado muito depois ainda guarda a hora dele.
LIMITE_PASSADO = timedelta(days=400)


def _agora_utc() -> datetime:
    """UTC sem fuso; trocado nos testes."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _utc_sem_fuso(valor: datetime) -> datetime:
    # Sem fuso na entrada vale UTC.
    if valor.tzinfo is not None:
        valor = valor.astimezone(timezone.utc).replace(tzinfo=None)
    return valor.replace(microsecond=0)


def resolver_criado_em(enviado: datetime | None, agora: datetime) -> datetime:
    """Hora a gravar: a enviada (em UTC) se plausível, senão `agora`.

    Os limites são inclusivos: exatamente 5 min no futuro ou exatamente 400
    dias no passado ainda valem. Quem chama passa `_agora_utc()` deste módulo
    (os testes o trocam).
    """
    agora = _utc_sem_fuso(agora)
    if enviado is None:
        return agora
    try:
        hora = _utc_sem_fuso(enviado)
    except OverflowError:
        # Ex.: 0001-01-01T00:00:00+01:00 não cabe em UTC; longe demais de
        # qualquer forma.
        return agora
    if hora > agora + FOLGA_FUTURO or hora < agora - LIMITE_PASSADO:
        return agora
    return hora
