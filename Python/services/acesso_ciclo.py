"""Quem pode o quê numa viagem (`docs/viagem-compartilhada.md`, regras 2 a 4).

Único lugar que decide o papel de uma conta numa viagem:

- `dono`: `ciclos.id_usuario` — faz tudo;
- `convidado`: tem linha em `ciclo_participantes` — vê a viagem e os dias,
  lança, edita, move e apaga qualquer gasto, anexa e tira nota, exporta;
- nada: a viagem "não existe" para ela (404, como sempre foi).

`papel` responde em Python; `condicao_acesso` é a mesma regra em SQL, para
as leituras que trazem (e travam) a viagem filtrando no banco — assim quem
não tem acesso nunca trava a linha de outra conta. As duas montam a
participação pela mesma `_participa`.

O que só o dono faz (editar e apagar a viagem, criar e apagar dias) passa
por `exigir_dono`: sem acesso 404, convidado 403.

`conta_que_lancou` guarda a regra única da conciliação: o gasto casa com os
cartões de quem o lançou (`criado_por`); vazio (gasto antigo ou conta
apagada), com os do dono da viagem.

Fora daqui de propósito: o resumo (`GET /usuario/ciclos/resumo`) e a busca
por `client_id` de viagem continuam só nas viagens próprias
(`ciclos.id_usuario`) — são "as minhas viagens", não conferência de acesso.
"""

from fastapi import HTTPException
from sqlalchemy import exists, or_
from sqlalchemy.orm import Session

import models

DONO = "dono"
CONVIDADO = "convidado"

# Mensagem do 403 de quem é convidado e tenta mexer na viagem em si.
SO_O_DONO = "Só quem criou a viagem pode fazer isso"


def conta_que_lancou(criado_por: str | None, dono_da_viagem: str) -> str:
    """Conta cujos cartões conciliam o gasto: quem lançou (vazio = dono)."""
    return criado_por or dono_da_viagem


def _participa(user_id: str):
    # Correlacionada com `ciclos` da consulta de fora: usa o único
    # `uix_ciclo_participante` (ciclo_id, user_id).
    return exists().where(
        models.CicloParticipante.ciclo_id == models.Ciclo.id,
        models.CicloParticipante.user_id == user_id,
    )


def condicao_acesso(user_id: str):
    """Filtro SQL de "dono ou convidado" sobre `ciclos` (mesma regra de `papel`)."""
    return or_(models.Ciclo.id_usuario == user_id, _participa(user_id))


def papel(db: Session, ciclo_id: int, user_id: str) -> str | None:
    """`DONO`, `CONVIDADO` ou `None` (sem acesso ou viagem inexistente).

    Uma consulta, sem trava. Lida a cada chamada: participante apagado perde
    o acesso no pedido seguinte.
    """
    linha = (
        db.query(models.Ciclo.id_usuario, _participa(user_id))
        .filter(models.Ciclo.id == ciclo_id)
        .first()
    )
    if linha is None:
        return None
    dono, participa = linha
    if dono == user_id:
        return DONO
    if participa:
        return CONVIDADO
    return None


def exigir_acesso(
    db: Session, ciclo_id: int, user_id: str, nao_encontrado: str = "Ciclo não encontrado"
) -> str:
    """Papel da conta na viagem; 404 com `nao_encontrado` se não tiver nenhum."""
    resultado = papel(db, ciclo_id, user_id)
    if resultado is None:
        raise HTTPException(status_code=404, detail=nao_encontrado)
    return resultado


def exigir_dono(
    db: Session, ciclo_id: int, user_id: str, nao_encontrado: str = "Ciclo não encontrado"
) -> None:
    """404 sem acesso; 403 para o convidado (regra 4)."""
    if exigir_acesso(db, ciclo_id, user_id, nao_encontrado) != DONO:
        raise HTTPException(status_code=403, detail=SO_O_DONO)
