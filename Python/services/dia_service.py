from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from typing import List
import models
from database import transacional
from dtos.dia import DiaRequest
from repositories import dia_repository, ciclo_repository, gasto_repository
from services import acesso_ciclo
from services.dia_calendario import dia_de_calendario


def _data_dia(dia: DiaRequest):
    # `data_local` (a data de calendário do aparelho) manda quando vem; app
    # antigo manda só o instante e a heurística do UTC aproxima o dia.
    return dia.data_local or dia_de_calendario(dia.data)


def _listar_existentes(
    db: Session, ciclo_id: int, client_ids: list[str], para_atualizar: bool = False
):
    if not client_ids:
        return []
    return dia_repository.listar_por_client_ids(
        db, ciclo_id, client_ids, para_atualizar=para_atualizar
    )


def listar_dias_por_ciclo(db: Session, ciclo_id: int, user_id: str, skip: int, limit: int):
    ciclo = ciclo_repository.get_user_ciclo_by_id(
        db, ciclo_id, user_id, carregar_viagem=False
    )

    if not ciclo:
        raise HTTPException(status_code=404, detail="Ciclo não encontrado")

    return dia_repository.listar_dias_por_ciclo(db, ciclo_id, skip, limit)


@transacional
def criar_dia(db: Session, ciclo_id: int, dia: DiaRequest, user_id: str):
    # Trava a linha do ciclo: o saldo do dia novo nasce da `diaria` lida aqui,
    # e uma edição concorrente só ajusta os dias com UPDATE relativo — sem a
    # trava, um dia criado no mesmo instante ficaria com a diária antiga e
    # fora do ajuste.
    # Dias são da viagem: só o dono cria (convidado 403, antes da trava).
    acesso_ciclo.exigir_dono(db, ciclo_id, user_id)
    ciclo = ciclo_repository.get_user_ciclo_by_id(
        db, ciclo_id, user_id, para_atualizar=True, carregar_viagem=False
    )

    if not ciclo:
        raise HTTPException(status_code=404, detail="Ciclo não encontrado")

    if dia.client_id:
        existente = dia_repository.find_by_client_id(db, dia.client_id, ciclo_id)
        if existente:
            return existente

    novo_dia = models.Dia(
        client_id=dia.client_id,
        data=dia.data,
        data_dia=_data_dia(dia),
        saldo=ciclo.diaria,
        ciclo_id=ciclo_id
    )

    try:
        # Reenvio concorrente esbarra no unique `uix_dia_client_id_ciclo`:
        # desfaz só o savepoint e devolve o dia do primeiro pedido.
        with db.begin_nested():
            return dia_repository.criar_dia(db, novo_dia)
    except IntegrityError:
        existente = (
            dia_repository.find_by_client_id(
                db, dia.client_id, ciclo_id, para_atualizar=True
            )
            if dia.client_id
            else None
        )
        if existente is None:
            raise
        return existente


@transacional
def criar_dias_lote(db: Session, ciclo_id: int, dias: List[DiaRequest], user_id: str):
    # Mesma trava do `criar_dia`: a `diaria` lida aqui é o saldo dos dias
    # novos e precisa estar serializada com a edição do ciclo.
    acesso_ciclo.exigir_dono(db, ciclo_id, user_id)
    ciclo = ciclo_repository.get_user_ciclo_by_id(
        db, ciclo_id, user_id, para_atualizar=True, carregar_viagem=False
    )

    if not ciclo:
        raise HTTPException(status_code=404, detail="Ciclo não encontrado")

    client_ids = list(
        dict.fromkeys(dia.client_id for dia in dias if dia.client_id)
    )

    def montar_e_gravar():
        # Com a viagem já travada, a leitura com trava vê o banco de agora: no
        # MySQL (REPEATABLE READ) a leitura comum usaria a foto tirada antes da
        # trava (no `exigir_dono`) e não veria os dias que outro lote da mesma
        # viagem acabou de gravar. A ordem viagem → dias se mantém.
        existentes = _listar_existentes(
            db, ciclo_id, client_ids, para_atualizar=True
        )

        # `dias_existentes` também recebe os dias montados neste pedido: um
        # `client_id` repetido no mesmo corpo reusa o mesmo objeto (senão os
        # dois esbarram no unique `uix_dia_client_id_ciclo` na gravação e o
        # lote vira 500). A resposta mantém a ordem pedida, com o dia nas duas
        # posições.
        dias_existentes = {d.client_id: d for d in existentes}
        resposta: List[models.Dia] = []
        faltam: List[models.Dia] = []

        for dia in dias:
            if dia.client_id and dia.client_id in dias_existentes:
                resposta.append(dias_existentes[dia.client_id])
                continue
            novo = models.Dia(
                client_id=dia.client_id,
                data=dia.data,
                data_dia=_data_dia(dia),
                saldo=ciclo.diaria,
                ciclo_id=ciclo_id,
                gastos=[],
            )
            resposta.append(novo)
            faltam.append(novo)
            if dia.client_id:
                dias_existentes[dia.client_id] = novo

        if faltam:
            with db.begin_nested():
                dia_repository.criar_dias_lote(db, faltam)
        return resposta

    try:
        return montar_e_gravar()
    except IntegrityError:
        # Defesa: outro pedido gravou um dos `client_id` sem passar pela trava
        # da viagem. O savepoint desfez o lote inteiro — inclusive os dias que
        # só este pedido mandou —, então relê com trava e grava, num savepoint
        # novo e uma vez só, apenas o que ainda falta (objetos novos: os do
        # savepoint desfeito saíram da sessão). Falhou de novo: relança.
        return montar_e_gravar()


def travar_dia_do_usuario(
    db: Session, dia_id: int, user_id: str, so_dono: bool = False
) -> models.Dia:
    """Trava ciclo → dia, na ordem do servidor; 404 se a conta não tem acesso.

    Lê o dia sem trava só para saber o ciclo, confere o papel
    (`acesso_ciclo`; com `so_dono`, convidado recebe 403), trava o ciclo e
    então o dia (ver `dia_repository.find_dia`). Se o dia sumiu entre as duas
    leituras (outro pedido o apagou), ou o acesso caiu antes da trava, 404.
    """
    dia = dia_repository.find_dia(db, dia_id)

    if not dia:
        raise HTTPException(status_code=404, detail="Dia não encontrado")

    if so_dono:
        acesso_ciclo.exigir_dono(db, dia.ciclo_id, user_id, "Dia não encontrado")
    else:
        acesso_ciclo.exigir_acesso(db, dia.ciclo_id, user_id, "Dia não encontrado")

    ciclo = ciclo_repository.get_user_ciclo_by_id(
        db, dia.ciclo_id, user_id, para_atualizar=True, carregar_viagem=False
    )
    if not ciclo:
        raise HTTPException(status_code=404, detail="Dia não encontrado")

    dia = dia_repository.find_dia(db, dia_id, para_atualizar=True)

    if not dia:
        raise HTTPException(status_code=404, detail="Dia não encontrado")

    return dia


@transacional
def remover_dia(db: Session, dia_id: int, user_id: str):
    # Trava o ciclo e o dia: dois DELETE ao mesmo tempo (o app repete quando
    # perde a resposta) descontariam o total da viagem duas vezes; com a trava
    # o segundo espera e, com o dia já apagado, recebe 404.
    # Apagar dia é só do dono (convidado 403).
    dia = travar_dia_do_usuario(db, dia_id, user_id, so_dono=True)

    # Soma e apaga a partir da tabela, com bloqueio, e não de `dia.gastos`: um
    # gasto gravado por outro pedido depois da foto da transação ficaria fora
    # da soma (total errado para sempre) e sobraria no banco.
    gastos = gasto_repository.listar_por_dia_para_atualizar(db, dia.id)
    gasto_total_dia = sum((gasto.valor for gasto in gastos), Decimal("0"))
    ciclo_repository.incrementar_gasto_total(db, dia.ciclo_id, -gasto_total_dia)
    # O UPDATE vai direto ao banco e nao toca o objeto em sessao; sem expirar,
    # um ciclo que continue vivo (o delete mexe em `ciclo.dias`) entregaria o
    # `gasto_total` velho para leituras posteriores na mesma sessao.
    db.expire(dia.ciclo, ["gasto_total"])

    # Apaga só os gastos travados, um a um pelo ORM (limpeza dos comprovantes
    # no `after_delete` e cascata do vínculo com a fatura). A cascata de
    # `Dia.gastos` não lê nada por conta própria (ver `dia_repository`).
    dia_repository.remover_dia(db, dia, gastos)

    return None
