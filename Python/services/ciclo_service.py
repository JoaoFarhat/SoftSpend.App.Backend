from dataclasses import dataclass

import models
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from dtos.ciclo import CicloResponse, CicloRequest
from dtos.tipos import MOEDA_PADRAO
from repositories import ciclo_repository
from services import acesso_ciclo, assinatura_service
from fastapi import HTTPException


@dataclass(frozen=True)
class PaginaResumoCiclos:
    ciclos: list[models.Ciclo]
    proximo_antes_de: int | None


def montar_ciclo(ciclo: CicloRequest) -> models.Ciclo:
    return models.Ciclo(
        client_id=ciclo.client_id,
        valor_total=ciclo.valor_total,
        titulo=ciclo.titulo,
        periodo=ciclo.periodo,
        diaria=ciclo.diaria,
        gasto_total=0,
        moeda=ciclo.moeda or MOEDA_PADRAO,
    )


def criar_ciclo(db: Session, ciclo: CicloRequest, user_id: str):
    if ciclo.client_id:
        existente = ciclo_repository.find_by_client_id(db, ciclo.client_id, user_id)
        if existente:
            # Reenvio (resposta perdida ou o T7 recuperando o id): devolve o
            # que já existe mesmo sem assinatura (`docs/assinatura.md` §3.3).
            return existente

    # Só ciclo novo exige assinatura: 403 aqui significa "não está no servidor".
    if not assinatura_service.tem_acesso(db, user_id):
        raise assinatura_service.AssinaturaNecessaria()

    novo_ciclo = montar_ciclo(ciclo)
    novo_ciclo.id_usuario = user_id
    try:
        # Reenvio enquanto o primeiro pedido ainda grava esbarra no unique
        # `uix_ciclo_client_id_usuario`: desfaz só o savepoint e devolve o
        # ciclo do primeiro pedido, em vez de 500 (que custaria o backoff no app).
        with db.begin_nested():
            return ciclo_repository.criar_ciclo(db, novo_ciclo)
    except IntegrityError:
        existente = (
            ciclo_repository.find_by_client_id(
                db, ciclo.client_id, user_id, para_atualizar=True
            )
            if ciclo.client_id
            else None
        )
        if existente is None:
            raise
        return existente


def get_ciclos_resumo(db: Session, user_id: str, antes_de: int | None = None, skip: int = 0, limit: int = 1000):
    ciclos = ciclo_repository.get_ciclos_resumo(db, user_id, antes_de=antes_de, skip=skip, limit=limit)
    proximo_antes_de = None
    if len(ciclos) == limit and ciclos:
        ultimo_id = ciclos[-1].id
        if ciclo_repository.existe_ciclo_antes_de(db, user_id, ultimo_id):
            proximo_antes_de = ultimo_id
    return PaginaResumoCiclos(ciclos=ciclos, proximo_antes_de=proximo_antes_de)


def get_user_ciclo_by_id(db: Session, ciclo_id: int, user_id: str):
    # Dono ou convidado (leitura e export).
    return ciclo_repository.get_user_ciclo_by_id(db, ciclo_id, user_id)


def update_ciclo(db: Session, ciclo_id: int, user_id: str, ciclo_request: CicloRequest):
    # Verba e diária são da viagem: convidado 403 antes de travar a linha.
    acesso_ciclo.exigir_dono(db, ciclo_id, user_id)
    ciclo = ciclo_repository.get_user_ciclo_by_id(
        db, ciclo_id, user_id, para_atualizar=True
    )
    if not ciclo:
        raise HTTPException(status_code=404, detail="Ciclo não encontrado")
    return ciclo_repository.update_ciclo(db, ciclo, ciclo_request)


def delete_ciclo(db: Session, ciclo_id: int, user_id: str):
    # Trava o ciclo antes da cascata do ORM (que apaga gastos e depois dias):
    # mesma ordem do resto do servidor (ciclo → dia(s) → gasto), então não
    # cruza com um `DELETE /dias` ou um gasto lançado ao mesmo tempo.
    # Só o dono apaga; a cascata do banco leva os participantes junto.
    acesso_ciclo.exigir_dono(db, ciclo_id, user_id)
    ciclo = ciclo_repository.get_user_ciclo_by_id(
        db, ciclo_id, user_id, para_atualizar=True
    )
    if not ciclo:
        raise HTTPException(status_code=404, detail="Ciclo não encontrado")
    return ciclo_repository.delete_ciclo(db, ciclo)
