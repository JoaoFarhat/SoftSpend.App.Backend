"""Convite e participantes da viagem (`docs/viagem-compartilhada.md` §8, regras 5 a 8).

- Código: 8 caracteres sorteados (`secrets`) de um alfabeto sem 0/O/1/I,
  vale 7 dias e uma entrada. O banco guarda só o HMAC-SHA256 dele
  (`ciclo_convites.codigo_hmac`, único); o texto só sai na resposta do `POST`
  e nunca vai para log.
- Gerar outro cancela o anterior (todos os abertos da viagem) e apaga os
  vencidos ou cancelados há mais de 30 dias; o usado fica para reconhecer o
  reenvio de quem já entrou.
- Errado, vencido, usado e cancelado: o mesmo `400 invalid_invite_code`.
- Reenvio de quem já entrou com este código (resposta perdida) devolve a
  viagem; quem já é dono ou convidado também recebe a viagem, sem gastar o
  código. O dono nunca vira participante.
- Viagem com 5 convidados: `409 trip_full`, sem gastar o código.

Travas: o aceite lê o convite sem trava, confere o que dá, e só então trava a
viagem (`travar_ciclo_por_id`) e relê o convite com `FOR UPDATE` — viagem
primeiro, como no resto do servidor. Dois aceites da mesma viagem passam um de
cada vez: o teto e o uso único são conferidos com a viagem travada, e o único
`uix_ciclo_participante` segura o que sobrar.
"""

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import models
from database import transacional
from repositories import ciclo_repository, participante_repository
from services import acesso_ciclo, assinatura_service, auth_service, ciclo_service

ALFABETO = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
TAMANHO_CODIGO = 8
VALIDADE = timedelta(days=7)
RETENCAO_ENCERRADOS = timedelta(days=30)
MAX_CONVIDADOS = 5

ERRO_CODIGO = "invalid_invite_code"
ERRO_VIAGEM_CHEIA = "trip_full"
ERRO_DONO_NAO_SAI = "owner_cannot_leave"


def _agora() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _codigo_invalido() -> HTTPException:
    return HTTPException(status_code=400, detail=ERRO_CODIGO)


def _sortear_codigo() -> str:
    return "".join(secrets.choice(ALFABETO) for _ in range(TAMANHO_CODIGO))


def normalizar(codigo: str) -> str | None:
    """Maiúsculas, sem espaço nem hífen; `None` fora do formato."""
    limpo = "".join(c for c in codigo.upper() if c not in " -\t")
    if len(limpo) != TAMANHO_CODIGO or any(c not in ALFABETO for c in limpo):
        return None
    return limpo


def hash_codigo(codigo: str) -> str:
    return hmac.new(
        auth_service.REFRESH_TOKEN_SECRET_KEY.encode("utf-8"),
        f"convite:{codigo}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _aberto(convite: models.CicloConvite, agora: datetime) -> bool:
    return (
        convite.usado_em is None
        and convite.cancelado_em is None
        and convite.expires_at > agora
    )


def _travar_viagem(db: Session, ciclo_id: int, user_id: str) -> models.Ciclo:
    ciclo = ciclo_repository.get_user_ciclo_by_id(
        db, ciclo_id, user_id, para_atualizar=True, carregar_viagem=False
    )
    if not ciclo:
        raise HTTPException(status_code=404, detail="Ciclo não encontrado")
    return ciclo


# --------------------------------------------------------------- dono


@transacional
def gerar(
    db: Session, ciclo_id: int, user_id: str, agora: datetime | None = None
) -> tuple[str, datetime]:
    """Código novo da viagem; cancela os abertos. Só o dono, com assinatura."""
    agora = agora or _agora()
    # Papel antes da assinatura: quem não tem acesso recebe o 404 de sempre.
    acesso_ciclo.exigir_dono(db, ciclo_id, user_id)
    if not assinatura_service.tem_acesso(db, user_id):
        raise assinatura_service.AssinaturaNecessaria()
    # A viagem travada serializa dois "gerar" ao mesmo tempo: sobra um aberto.
    _travar_viagem(db, ciclo_id, user_id)
    # Antes de cancelar os abertos: o vencido antigo sai pelo vencimento, não
    # ganha mais 30 dias por ter sido cancelado neste pedido.
    participante_repository.apagar_convites_encerrados(
        db, ciclo_id, agora - RETENCAO_ENCERRADOS
    )
    participante_repository.cancelar_convites_abertos(db, ciclo_id, agora)
    expira_em = agora + VALIDADE
    for _ in range(5):
        codigo = _sortear_codigo()
        try:
            with db.begin_nested():
                participante_repository.criar_convite(
                    db, ciclo_id, hash_codigo(codigo), agora, expira_em
                )
        except IntegrityError:
            # HMAC repetido (código já sorteado antes, em qualquer viagem).
            continue
        return codigo, expira_em
    raise RuntimeError("Não foi possível sortear um código de convite livre")


@transacional
def cancelar(db: Session, ciclo_id: int, user_id: str, agora: datetime | None = None) -> None:
    """Cancela os códigos abertos. Só o dono; não exige assinatura (é proteção)."""
    agora = agora or _agora()
    acesso_ciclo.exigir_dono(db, ciclo_id, user_id)
    _travar_viagem(db, ciclo_id, user_id)
    participante_repository.cancelar_convites_abertos(db, ciclo_id, agora)


# -------------------------------------------------------------- aceite


@transacional
def aceitar(db: Session, codigo: str, user_id: str, agora: datetime | None = None):
    """Entra na viagem do código e devolve a viagem (com `papel`).

    A assinatura de quem entra é conferida na rota (`exigir_assinatura`).
    """
    agora = agora or _agora()
    normal = normalizar(codigo)
    if normal is None:
        raise _codigo_invalido()
    codigo_hmac = hash_codigo(normal)

    convite = participante_repository.buscar_convite(db, codigo_hmac)
    if convite is None:
        raise _codigo_invalido()
    ciclo_id = convite.ciclo_id
    papel = acesso_ciclo.papel(db, ciclo_id, user_id)

    if convite.usado_em is not None:
        # Reenvio de quem entrou com este código: devolve a viagem.
        if convite.usado_por == user_id and papel == acesso_ciclo.CONVIDADO:
            return ciclo_service.ler_ciclo(db, ciclo_id, user_id)
        raise _codigo_invalido()
    if not _aberto(convite, agora):
        raise _codigo_invalido()
    if papel is not None:
        # Dono (nunca vira participante) ou já convidado por outro código:
        # devolve a viagem sem gastar este código.
        return ciclo_service.ler_ciclo(db, ciclo_id, user_id)

    # Viagem primeiro; depois o convite, relido com trava.
    if ciclo_repository.travar_ciclo_por_id(db, ciclo_id) is None:
        raise _codigo_invalido()
    convite = participante_repository.buscar_convite(db, codigo_hmac, para_atualizar=True)
    if convite is None:
        raise _codigo_invalido()
    ja_participa = participante_repository.participa(db, ciclo_id, user_id)
    if convite.usado_em is not None:
        # Outro pedido desta mesma conta, com este código, entrou primeiro.
        if convite.usado_por == user_id and ja_participa:
            return ciclo_service.ler_ciclo(db, ciclo_id, user_id)
        raise _codigo_invalido()
    if not _aberto(convite, agora):
        raise _codigo_invalido()
    if ja_participa:
        return ciclo_service.ler_ciclo(db, ciclo_id, user_id)
    if participante_repository.contar_convidados(db, ciclo_id) >= MAX_CONVIDADOS:
        raise HTTPException(status_code=409, detail=ERRO_VIAGEM_CHEIA)

    try:
        with db.begin_nested():
            participante_repository.adicionar(db, ciclo_id, user_id, agora)
    except IntegrityError:
        # Entrou por outro pedido no meio (só sem a trava, como no SQLite).
        if participante_repository.participa(db, ciclo_id, user_id):
            return ciclo_service.ler_ciclo(db, ciclo_id, user_id)
        raise
    convite.usado_por = user_id
    convite.usado_em = agora
    db.flush()
    return ciclo_service.ler_ciclo(db, ciclo_id, user_id)


# -------------------------------------------------------- participantes


def listar(db: Session, ciclo_id: int, user_id: str) -> list[dict]:
    """Dono e convidados (id e `username`). Dono ou convidado."""
    acesso_ciclo.exigir_acesso(db, ciclo_id, user_id)
    ciclo = ciclo_repository.get_user_ciclo_by_id(
        db, ciclo_id, user_id, carregar_viagem=False
    )
    if not ciclo:
        raise HTTPException(status_code=404, detail="Ciclo não encontrado")
    return participante_repository.listar_por_ciclos(db, [ciclo])[ciclo.id]


@transacional
def remover(db: Session, ciclo_id: int, alvo: str, user_id: str) -> None:
    """Dono remove qualquer convidado; convidado só a si mesmo (sair).

    Os gastos de quem sai ficam na viagem (regra 10). O próximo pedido dele
    já recebe 404.
    """
    papel = acesso_ciclo.exigir_acesso(db, ciclo_id, user_id)
    if papel == acesso_ciclo.CONVIDADO and alvo != user_id:
        raise HTTPException(status_code=403, detail=acesso_ciclo.SO_O_DONO)
    if papel == acesso_ciclo.DONO and alvo == user_id:
        raise HTTPException(status_code=400, detail=ERRO_DONO_NAO_SAI)
    # Trava pela regra de acesso: se quem sai já foi removido no meio, 404.
    _travar_viagem(db, ciclo_id, user_id)
    if not participante_repository.remover(db, ciclo_id, alvo):
        raise HTTPException(status_code=404, detail="Participante não encontrado")
