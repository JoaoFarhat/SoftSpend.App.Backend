"""Participantes e convites de viagem (`docs/viagem-compartilhada.md` §8).

Só consultas; quem decide acesso continua sendo `services/acesso_ciclo.py`.
"""

from datetime import datetime

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

import models
from services.acesso_ciclo import CONVIDADO, DONO


def listar_por_ciclos(db: Session, ciclos: list[models.Ciclo]) -> dict[int, list[dict]]:
    """Dono e convidados de cada viagem, em duas consultas para a página toda.

    Só id e `username` da conta (nunca e-mail). Dono primeiro; convidados por
    ordem de entrada.
    """
    if not ciclos:
        return {}
    donos = {c.id_usuario for c in ciclos if c.id_usuario}
    nomes = dict(
        db.query(models.User.id, models.User.username)
        .filter(models.User.id.in_(donos))
        .all()
    ) if donos else {}
    resultado: dict[int, list[dict]] = {}
    for ciclo in ciclos:
        resultado[ciclo.id] = (
            [{"id": ciclo.id_usuario, "username": nomes[ciclo.id_usuario], "papel": DONO, "entrou_em": None}]
            if ciclo.id_usuario in nomes
            else []
        )
    linhas = (
        db.query(
            models.CicloParticipante.ciclo_id,
            models.User.id,
            models.User.username,
            models.CicloParticipante.entrou_em,
        )
        .join(models.User, models.User.id == models.CicloParticipante.user_id)
        .filter(models.CicloParticipante.ciclo_id.in_(list(resultado)))
        .order_by(models.CicloParticipante.entrou_em, models.CicloParticipante.id)
        .all()
    )
    for ciclo_id, user_id, username, entrou_em in linhas:
        resultado[ciclo_id].append(
            {"id": user_id, "username": username, "papel": CONVIDADO, "entrou_em": entrou_em}
        )
    return resultado


def participa(
    db: Session, ciclo_id: int, user_id: str, para_atualizar: bool = False
) -> bool:
    # `para_atualizar` (SELECT ... FOR UPDATE) lê o banco de agora, não a foto
    # do REPEATABLE READ: vê a remoção que outro pedido acabou de gravar. Só
    # com a viagem já travada (ordem viagem → participante, a de `remover`).
    query = db.query(models.CicloParticipante.id).filter_by(
        ciclo_id=ciclo_id, user_id=user_id
    )
    if para_atualizar:
        query = query.with_for_update()
    return query.first() is not None


def contar_convidados(db: Session, ciclo_id: int) -> int:
    return db.query(models.CicloParticipante).filter_by(ciclo_id=ciclo_id).count()


def adicionar(db: Session, ciclo_id: int, user_id: str, agora: datetime) -> None:
    db.add(models.CicloParticipante(ciclo_id=ciclo_id, user_id=user_id, entrou_em=agora))
    db.flush()


def remover(db: Session, ciclo_id: int, user_id: str) -> bool:
    apagados = (
        db.query(models.CicloParticipante)
        .filter_by(ciclo_id=ciclo_id, user_id=user_id)
        .delete(synchronize_session=False)
    )
    return apagados > 0


# ------------------------------------------------------------------ convites


def buscar_convite(
    db: Session, codigo_hmac: str, para_atualizar: bool = False
) -> models.CicloConvite | None:
    query = db.query(models.CicloConvite).filter(
        models.CicloConvite.codigo_hmac == codigo_hmac
    )
    if para_atualizar:
        # Relê do banco (a primeira leitura, sem trava, já está no identity map).
        query = query.with_for_update().populate_existing()
    return query.first()


def cancelar_convites_abertos(db: Session, ciclo_id: int, agora: datetime) -> int:
    """Cancela os códigos da viagem ainda não usados nem cancelados."""
    return (
        db.query(models.CicloConvite)
        .filter(
            models.CicloConvite.ciclo_id == ciclo_id,
            models.CicloConvite.usado_em.is_(None),
            models.CicloConvite.cancelado_em.is_(None),
        )
        .update({models.CicloConvite.cancelado_em: agora}, synchronize_session=False)
    )


def apagar_convites_encerrados(db: Session, ciclo_id: int, antes_de: datetime) -> int:
    """Apaga os não usados da viagem, vencidos ou cancelados antes de `antes_de`.

    Para o cancelado vale a data do cancelamento, mesmo que o vencimento
    fosse mais antigo: é ela que marca há quanto tempo o convite encerrou.
    O usado fica — é ele que reconhece o reenvio de quem já entrou.
    """
    return (
        db.query(models.CicloConvite)
        .filter(
            models.CicloConvite.ciclo_id == ciclo_id,
            models.CicloConvite.usado_em.is_(None),
            or_(
                models.CicloConvite.cancelado_em < antes_de,
                and_(
                    models.CicloConvite.cancelado_em.is_(None),
                    models.CicloConvite.expires_at < antes_de,
                ),
            ),
        )
        .delete(synchronize_session=False)
    )


def criar_convite(
    db: Session, ciclo_id: int, codigo_hmac: str, agora: datetime, expires_at: datetime
) -> models.CicloConvite:
    convite = models.CicloConvite(
        ciclo_id=ciclo_id, codigo_hmac=codigo_hmac, criado_em=agora, expires_at=expires_at
    )
    db.add(convite)
    db.flush()
    return convite
