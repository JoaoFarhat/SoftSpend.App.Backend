"""Regra do "Esqueci minha senha" (rotas em `controllers/auth_controller.py`).

1. `pedir_codigo` gera um codigo de 6 digitos para o e-mail, se houver conta, e
   devolve o que o e-mail precisa; a rota responde igual exista a conta ou nao
   (nao revela quem tem conta). Pedido de novo antes de `REENVIO_SEGUNDOS` nao
   gera outro codigo.
2. `redefinir` confere e-mail + codigo, troca a senha e revoga todas as sessoes.
   Qualquer falha (sem conta, sem pedido, expirado, errado, tentativas
   esgotadas) e o mesmo `CodigoInvalido`.

As tentativas sao da CONTA, nao do codigo: um codigo novo herda as erradas
das ultimas `JANELA_TENTATIVAS` (pedir outro a cada minuto nao zera a conta), e
com `MAX_TENTATIVAS` erradas nao sai codigo novo ate a janela passar. A
tentativa e contada num UPDATE atomico antes de comparar, entao pedidos em
paralelo nao passam do limite.

Guarda so o HMAC do codigo, uma linha por usuario; a linha so some quando a
senha e trocada (ou o codigo vence sem nenhuma tentativa errada).
"""
import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import ObjectDeletedError, StaleDataError

import models
from database import sessao_separada, transacional, unidade_de_trabalho
from repositories import auth_repository
from services import auth_service

VALIDADE_MINUTOS = 15
REENVIO_SEGUNDOS = 60
MAX_TENTATIVAS = 5
JANELA_TENTATIVAS = timedelta(hours=1)

ERRO_CODIGO_INVALIDO = "invalid_reset_code"


class CodigoInvalido(ValueError):
    def __init__(self):
        super().__init__(ERRO_CODIGO_INVALIDO)


@dataclass(frozen=True)
class EnvioCodigo:
    """O que o e-mail precisa; so existe quando ha conta e um codigo novo."""

    email: str
    nome: str
    codigo: str


def _agora() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _hash_codigo(user_id: str, codigo: str) -> str:
    return hmac.new(
        auth_service.REFRESH_TOKEN_SECRET_KEY.encode("utf-8"),
        f"redefinicao:{user_id}:{codigo}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _registro(db: Session, user_id: str) -> models.CodigoRedefinicaoSenha | None:
    return (
        db.query(models.CodigoRedefinicaoSenha)
        .filter(models.CodigoRedefinicaoSenha.user_id == user_id)
        .first()
    )


@transacional
def pedir_codigo(db: Session, email: str, agora: datetime | None = None) -> EnvioCodigo | None:
    agora = agora or _agora()
    usuario = auth_repository.buscar_por_email(db, email)
    if usuario is None:
        return None

    herdadas = 0
    anterior = _registro(db, usuario.id)
    if anterior is not None:
        if anterior.created_at and agora - anterior.created_at < timedelta(seconds=REENVIO_SEGUNDOS):
            return None
        if anterior.created_at and agora - anterior.created_at < JANELA_TENTATIVAS:
            herdadas = anterior.tentativas or 0
        if herdadas >= MAX_TENTATIVAS:
            return None
        db.delete(anterior)
        db.flush()

    codigo = f"{secrets.randbelow(10**6):06d}"
    try:
        # Dois pedidos juntos para o mesmo e-mail passam pelo SELECT sem achar
        # linha e correm para o insert; o que perde esbarra no unique de
        # `user_id`. O savepoint desfaz so este insert e a resposta fica igual
        # a de um reenvio cedo demais (None = sem e-mail novo).
        with db.begin_nested():
            db.add(
                models.CodigoRedefinicaoSenha(
                    user_id=usuario.id,
                    codigo_hash=_hash_codigo(usuario.id, codigo),
                    expires_at=agora + timedelta(minutes=VALIDADE_MINUTOS),
                    tentativas=herdadas,
                    created_at=agora,
                )
            )
            db.flush()
    except IntegrityError:
        return None
    return EnvioCodigo(email=usuario.email, nome=usuario.nome, codigo=codigo)


def _apagar_vencido_sem_tentativas(db: Session, registro_id: int) -> None:
    """Some com a linha vencida sem nenhuma tentativa errada.

    Numa sessão separada: o caso de uso termina em `CodigoInvalido`, e a
    unidade de trabalho dele desfaz tudo o que fez — a limpeza não pode ir
    junto.
    """
    Codigo = models.CodigoRedefinicaoSenha
    with sessao_separada(db) as separada:
        separada.query(Codigo).filter(
            Codigo.id == registro_id, Codigo.tentativas == 0
        ).delete(synchronize_session=False)


def _contar_tentativa(db: Session, registro_id: int) -> bool:
    """Conta a tentativa ANTES de comparar o código; `False` se não coube.

    Um UPDATE só (`tentativas < MAX`): dois pedidos ao mesmo tempo não leem o
    mesmo `tentativas` e não passam do limite. Numa sessão separada, que
    confirma na hora: a tentativa errada precisa ficar contada mesmo que o
    caso de uso termine em erro e desfaça a transação principal. É chamada
    antes de a principal abrir transação (ver `redefinir`): nada a esperar.
    """
    Codigo = models.CodigoRedefinicaoSenha
    with sessao_separada(db) as separada:
        contou = (
            separada.query(Codigo)
            .filter(Codigo.id == registro_id, Codigo.tentativas < MAX_TENTATIVAS)
            .update(
                {Codigo.tentativas: Codigo.tentativas + 1},
                synchronize_session=False,
            )
        )
    return bool(contou)


def redefinir(
    db: Session, email: str, codigo: str, nova_senha: str, agora: datetime | None = None
) -> None:
    """Troca a senha com o código; qualquer falha é o mesmo `CodigoInvalido`.

    Em duas fases. Primeiro, ANTES de a sessão principal ler qualquer coisa,
    o que precisa sobreviver ao erro (a tentativa contada e a limpeza da
    linha vencida) grava e confirma em sessão separada. Depois, a troca
    (senha, linha do código, sessões) é uma unidade de trabalho só.

    A ordem importa: com a principal já em transação de leitura, a escrita
    da separada esperaria por ela no SQLite (trava do banco inteiro:
    "database is locked"), e a principal só segue quando a separada termina.
    """
    agora = agora or _agora()
    alvo = _conferir_e_contar(db, email, codigo, agora)
    if alvo is None:
        raise CodigoInvalido()
    user_id, registro_id, esperado = alvo
    try:
        with unidade_de_trabalho(db):
            _trocar_senha(db, user_id, registro_id, esperado, nova_senha)
    except (ObjectDeletedError, StaleDataError):
        # A conta ou a linha do código sumiu no meio (outra transação pediu
        # código novo, trocou a senha ou apagou a conta).
        raise CodigoInvalido() from None


def _conferir_e_contar(
    db: Session, email: str, codigo: str, agora: datetime
) -> tuple[str, int, str] | None:
    """Fase 1, fora da transação principal: acha conta e código, limpa a
    linha vencida sem erros, conta a tentativa e compara. `None` = inválido."""
    with sessao_separada(db) as leitura:
        usuario = auth_repository.buscar_por_email(leitura, email)
        if usuario is None:
            return None
        registro = _registro(leitura, usuario.id)
        if registro is None:
            return None
        user_id, registro_id = usuario.id, registro.id
        esperado, vencido = registro.codigo_hash, registro.expires_at <= agora
        sem_tentativas = not registro.tentativas

    if vencido:
        # Sem erro nenhum, a linha vencida some; com erros, fica para o proximo
        # codigo herdar a contagem.
        if sem_tentativas:
            _apagar_vencido_sem_tentativas(db, registro_id)
        return None

    if not _contar_tentativa(db, registro_id):
        return None

    if not hmac.compare_digest(esperado, _hash_codigo(user_id, codigo)):
        return None
    return user_id, registro_id, esperado


def _trocar_senha(
    db: Session, user_id: str, registro_id: int, esperado: str, nova_senha: str
) -> None:
    # Relê a linha com trava (a leitura com trava vê a versão mais nova, e
    # `populate_existing` a põe no objeto): se outro pedido apagou ou trocou
    # o código depois da fase 1, este código não vale mais.
    Codigo = models.CodigoRedefinicaoSenha
    travado = (
        db.query(Codigo)
        .filter(Codigo.id == registro_id)
        .with_for_update()
        .populate_existing()
        .first()
    )
    if travado is None or travado.codigo_hash != esperado:
        raise CodigoInvalido()

    usuario = db.get(models.User, user_id)
    if usuario is None:
        raise CodigoInvalido()
    usuario.senha_hash = auth_service._hash_senha(nova_senha)
    db.delete(travado)
    # Senha nova derruba todas as sessoes (e o access token delas, pelo `sid`).
    auth_repository.revogar_todos_refresh_tokens_por_usuario(db, usuario.id)
