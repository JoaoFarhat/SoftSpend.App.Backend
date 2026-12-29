from dataclasses import dataclass

import models
from database import transacional
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from dtos.ciclo import CicloResponse, CicloRequest
from dtos.tipos import MOEDA_PADRAO
from repositories import (
    ciclo_repository,
    dia_repository,
    gasto_repository,
    participante_repository,
)
from services import acesso_ciclo, assinatura_service, hora_do_lancamento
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
        # Só é montado depois da busca por `client_id` em `_criar_ciclo`: o
        # reenvio devolve a viagem existente sem trocar a hora.
        criado_em=hora_do_lancamento.resolver_criado_em(
            ciclo.criado_em, hora_do_lancamento._agora_utc()
        ),
    )


@transacional
def criar_ciclo(db: Session, ciclo: CicloRequest, user_id: str):
    return _anotado(db, _criar_ciclo(db, ciclo, user_id), user_id)


def _criar_ciclo(db: Session, ciclo: CicloRequest, user_id: str):
    if ciclo.client_id:
        existente = ciclo_repository.find_by_client_id(db, ciclo.client_id, user_id)
        if existente:
            # Reenvio (resposta perdida ou o T7 recuperando o id): devolve o
            # que já existe mesmo sem assinatura (`docs/assinatura.md` §3.3).
            return existente

    # Só ciclo novo exige assinatura: 403 aqui significa "não está no servidor".
    # Por isso o portão fica aqui e não numa dependência da rota.
    assinatura_service.exigir_acesso(db, user_id)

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


def anotar(
    db: Session, ciclos: list[models.Ciclo], user_id: str, com_membros: bool = True
) -> list[models.Ciclo]:
    """Preenche `papel`, `membros` e as anotações internas do reembolso.

    Atributos comuns na instância (não mapeados), lidos pelo `from_attributes`.
    `quem_pediu` e `dono` alimentam campos com `exclude=True` do
    `CicloResponse`. `com_membros=False` deixa `membros` nulo sem consultar
    nada: o resumo sem `compartilhadas=true` segue como antes.
    """
    membros = (
        participante_repository.listar_por_ciclos(db, ciclos) if com_membros else {}
    )
    for ciclo in ciclos:
        ciclo.papel = acesso_ciclo.DONO if ciclo.id_usuario == user_id else acesso_ciclo.CONVIDADO
        ciclo.membros = membros.get(ciclo.id, []) if com_membros else None
        # O `CicloResponse` usa estes dois para calcular o "a reembolsar" da
        # conta que pediu; os campos têm `exclude=True` e nunca saem no JSON.
        ciclo.quem_pediu = user_id
        ciclo.dono = ciclo.id_usuario
    return ciclos


def _anotado(db: Session, ciclo: models.Ciclo, user_id: str) -> models.Ciclo:
    anotar(db, [ciclo], user_id)
    return ciclo


def get_ciclos_resumo(
    db: Session,
    user_id: str,
    antes_de: int | None = None,
    skip: int = 0,
    limit: int = 1000,
    compartilhadas: bool = False,
):
    ciclos = ciclo_repository.get_ciclos_resumo(
        db, user_id, antes_de=antes_de, skip=skip, limit=limit, compartilhadas=compartilhadas
    )
    proximo_antes_de = None
    if len(ciclos) == limit and ciclos:
        ultimo_id = ciclos[-1].id
        if ciclo_repository.existe_ciclo_antes_de(
            db, user_id, ultimo_id, compartilhadas=compartilhadas
        ):
            proximo_antes_de = ultimo_id
    anotar(db, ciclos, user_id, com_membros=compartilhadas)
    return PaginaResumoCiclos(ciclos=ciclos, proximo_antes_de=proximo_antes_de)


def get_user_ciclo_by_id(db: Session, ciclo_id: int, user_id: str):
    # Dono ou convidado (leitura e export).
    return ciclo_repository.get_user_ciclo_by_id(db, ciclo_id, user_id)


def ler_ciclo(db: Session, ciclo_id: int, user_id: str):
    """`GET /ciclos/{id}`: dono ou convidado, com `papel` e `membros`."""
    ciclo = ciclo_repository.get_user_ciclo_by_id(db, ciclo_id, user_id)
    if not ciclo:
        raise HTTPException(status_code=404, detail="Ciclo não encontrado")
    return _anotado(db, ciclo, user_id)


@transacional
def update_ciclo(db: Session, ciclo_id: int, user_id: str, ciclo_request: CicloRequest):
    # Verba e diária são da viagem: convidado 403 antes de travar a linha.
    acesso_ciclo.exigir_dono(db, ciclo_id, user_id)
    ciclo = ciclo_repository.get_user_ciclo_by_id(
        db, ciclo_id, user_id, para_atualizar=True
    )
    if not ciclo:
        raise HTTPException(status_code=404, detail="Ciclo não encontrado")
    return _anotado(db, ciclo_repository.update_ciclo(db, ciclo, ciclo_request), user_id)


@transacional
def delete_ciclo(db: Session, ciclo_id: int, user_id: str):
    # Trava o ciclo, depois os dias (id crescente) e os gastos — mesma ordem
    # do resto do servidor, então não cruza com um `DELETE /dias` ou um gasto
    # lançado ao mesmo tempo. Dias e gastos vêm de leitura com trava, não da
    # foto do REPEATABLE READ: um gasto lançado logo antes da trava do ciclo
    # entra na cascata (ver `ciclo_repository.delete_ciclo`).
    # Só o dono apaga; a cascata do banco leva os participantes junto.
    acesso_ciclo.exigir_dono(db, ciclo_id, user_id)
    ciclo = ciclo_repository.get_user_ciclo_by_id(
        db, ciclo_id, user_id, para_atualizar=True, carregar_viagem=False
    )
    if not ciclo:
        raise HTTPException(status_code=404, detail="Ciclo não encontrado")
    dias = dia_repository.listar_por_ciclo_para_atualizar(db, ciclo.id)
    gastos = gasto_repository.listar_por_dias_para_atualizar(
        db, [dia.id for dia in dias]
    )
    return ciclo_repository.delete_ciclo(db, ciclo, dias, gastos)
