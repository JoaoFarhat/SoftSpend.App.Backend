from datetime import datetime, timezone

from sqlalchemy.orm import Session
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
import models


def buscar_por_email(db: Session, email: str) -> models.User | None:
    return db.query(models.User).filter(models.User.email == email).first()


def buscar_por_username(db: Session, username: str) -> models.User | None:
    return db.query(models.User).filter(models.User.username == username).first()


def buscar_por_id(db: Session, user_id: str) -> models.User | None:
    return db.query(models.User).filter(models.User.id == user_id).first()


def criar_usuario(db: Session, usuario: models.User) -> models.User:
    try:
        # Corrida no cadastro: dois pedidos iguais passam juntos na conferencia
        # de email/username e o segundo esbarra no unique so no flush. O
        # savepoint faz o erro desfazer apenas este insert, sem quebrar a
        # sessao (sem savepoint, a transacao toda ficaria em estado falho).
        with db.begin_nested():
            db.add(usuario)
            db.flush()
    except IntegrityError:
        raise ValueError("Este e-mail ou nome de usuário já está cadastrado.")
    db.refresh(usuario)
    return usuario


def excluir_usuario_por_id(db: Session, user_id: str) -> None:
    usuario = buscar_por_id(db, user_id)
    if not usuario:
        raise ValueError("Usuario nao encontrado")
    # `uso_email` não tem FK para `users` (a linha `geral` não é de ninguém),
    # então o cascade não alcança: as linhas da conta saem aqui.
    db.query(models.UsoEmail).filter(models.UsoEmail.escopo == user_id).delete(
        synchronize_session=False
    )
    db.delete(usuario)


def _agora_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def buscar_refresh_token_por_hash(
    db: Session, token_hash: str, para_update: bool = False
) -> models.RefreshToken | None:
    query = db.query(models.RefreshToken).filter(
        models.RefreshToken.token_hash == token_hash
    )
    if para_update:
        query = query.with_for_update()
    return query.first()


def revogar_sessao(db: Session, session_id: str) -> None:
    db.query(models.RefreshToken).filter(
        models.RefreshToken.session_id == session_id,
        models.RefreshToken.revoked_at.is_(None),
    ).update({"revoked_at": _agora_naive()}, synchronize_session=False)


def sessao_ativa(db: Session, session_id: str, user_id: str) -> bool:
    """True se a sessao ainda tem refresh token nao revogado e nao expirado."""
    return (
        db.query(models.RefreshToken.id)
        .filter(
            models.RefreshToken.session_id == session_id,
            models.RefreshToken.user_id == user_id,
            models.RefreshToken.revoked_at.is_(None),
            models.RefreshToken.expires_at > _agora_naive(),
        )
        .first()
        is not None
    )


def apagar_refresh_tokens_expirados(
    db: Session, user_id: str, agora: datetime
) -> None:
    """Remove os refresh tokens expirados do usuario.

    Linhas revogadas ainda nao expiradas sao mantidas de proposito: a
    deteccao de reuso em refresh_access_token depende do revoked_at delas.
    """
    db.query(models.RefreshToken).filter(
        models.RefreshToken.user_id == user_id,
        models.RefreshToken.expires_at < agora,
    ).delete(synchronize_session=False)


def revogar_todos_refresh_tokens_por_usuario(db: Session, user_id: str) -> None:
    db.query(models.RefreshToken).filter(
        models.RefreshToken.user_id == user_id,
        models.RefreshToken.revoked_at.is_(None),
    ).update({"revoked_at": _agora_naive()}, synchronize_session=False)

