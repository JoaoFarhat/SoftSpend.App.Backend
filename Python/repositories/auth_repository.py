from datetime import datetime, timezone

from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
import models
from repositories import ciclo_repository, dia_repository, gasto_repository


ERRO_EMAIL_JA_CADASTRADO = "email_in_use"


class EmailJaCadastrado(ValueError):
    """O e-mail do cadastro ja tem conta: a rota responde `409 email_in_use`
    para o app oferecer "Entrar" em vez de um erro generico."""

    def __init__(self):
        super().__init__(ERRO_EMAIL_JA_CADASTRADO)


def buscar_por_email(
    db: Session, email: str, para_atualizar: bool = False
) -> models.User | None:
    query = db.query(models.User).filter(models.User.email == email)
    if para_atualizar:
        query = query.with_for_update()
    return query.first()


def buscar_por_username(db: Session, username: str) -> models.User | None:
    return db.query(models.User).filter(models.User.username == username).first()


def buscar_por_id(db: Session, user_id: str) -> models.User | None:
    return db.query(models.User).filter(models.User.id == user_id).first()


def criar_usuario(db: Session, usuario: models.User) -> models.User:
    try:
        # Corrida no cadastro: dois pedidos passam juntos na conferencia de
        # email/username e o segundo esbarra no unique so no flush. O savepoint
        # faz o erro desfazer apenas este insert, sem quebrar a sessao (sem
        # savepoint, a transacao toda ficaria em estado falho).
        with db.begin_nested():
            db.add(usuario)
            db.flush()
    except IntegrityError:
        # Em REPEATABLE READ a leitura comum segue na foto anterior ao outro
        # cadastro; a leitura com trava vê a linha já comitada e distingue a
        # colisão de e-mail (409) da de username (400).
        if buscar_por_email(db, usuario.email, para_atualizar=True):
            raise EmailJaCadastrado()
        raise ValueError("Este e-mail ou nome de usuário já está cadastrado.")
    db.refresh(usuario)
    return usuario


def _travar_viagens_do_dono(db: Session, user_id: str) -> list[models.Ciclo]:
    """Trava as viagens próprias da conta, em ordem crescente de id.

    Cada uma passa pela mesma trava do `DELETE /ciclos/{id}`. No fim, uma
    leitura com trava confere se entrou viagem nova depois da foto do
    REPEATABLE READ (ela também precisa sair, senão a FK `ciclos.id_usuario`
    recusa apagar a conta); se entrou, trava e confere de novo.
    """
    travadas: dict[int, models.Ciclo] = {}
    ids = ciclo_repository.listar_ids_do_dono(db, user_id)
    while True:
        for ciclo_id in ids:
            if ciclo_id in travadas:
                continue
            ciclo = ciclo_repository.get_user_ciclo_by_id(
                db, ciclo_id, user_id, para_atualizar=True, carregar_viagem=False
            )
            # Sumiu no meio (outro pedido apagou a viagem): nada a levar.
            if ciclo is not None and ciclo.id_usuario == user_id:
                travadas[ciclo_id] = ciclo
        ids = ciclo_repository.listar_ids_do_dono(db, user_id, para_atualizar=True)
        if all(ciclo_id in travadas for ciclo_id in ids):
            return [travadas[ciclo_id] for ciclo_id in ids]


def excluir_usuario_por_id(db: Session, user_id: str) -> None:
    """Apaga a conta com as mesmas travas de apagar a viagem.

    A cascata do ORM (`User.ciclos` → `Ciclo.dias` → `Dia.gastos`) leria
    viagens, dias e gastos da foto do REPEATABLE READ, sem trava: um gasto
    que um convidado lançou logo antes sobraria e o MySQL recusaria apagar o
    dia (FK `gastos_dia.dia_id` sem `ON DELETE CASCADE`, 500). Por isso cada
    viagem é travada (ciclo → dias por id crescente → gastos), e a cascata
    recebe exatamente as listas lidas com trava (`ciclo_repository.
    entregar_a_cascata`). Os gastos seguem saindo um a um pelo ORM: notas
    (`comprovante_cleanup`) e vínculo com a fatura juntos. Participantes,
    convites e o `criado_por` dos gastos lançados em viagens de outros saem
    pela FK do banco.
    """
    usuario = buscar_por_id(db, user_id)
    if not usuario:
        raise ValueError("Usuario nao encontrado")
    # Todas as viagens antes de qualquer dia: a ordem ciclo → dia → gasto do
    # resto do servidor vale também entre viagens.
    viagens = _travar_viagens_do_dono(db, user_id)
    for ciclo in viagens:
        dias = dia_repository.listar_por_ciclo_para_atualizar(db, ciclo.id)
        gastos = gasto_repository.listar_por_dias_para_atualizar(
            db, [dia.id for dia in dias]
        )
        ciclo_repository.entregar_a_cascata(ciclo, dias, gastos)
    set_committed_value(usuario, "ciclos", viagens)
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

