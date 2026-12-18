"""Conexão com o banco e a unidade de trabalho dos casos de uso.

Quem é dono da transação é o caso de uso (a função de serviço que a rota
chama), não a requisição: o serviço abre `unidade_de_trabalho(db)` (ou é
decorado com `@transacional`), e o commit acontece ao fim dele, antes de a
rota montar a resposta. Nenhum serviço chama `db.commit()` no meio; o que
precisa sobreviver a um erro do próprio caso de uso (o contador de
tentativas do "Esqueci minha senha") grava numa `sessao_separada`.

O `get_db` só abre e fecha a sessão. Se uma rota terminar com escrita fora
de unidade de trabalho, é defeito: o `get_db` registra o erro e ainda grava
(rede de segurança para não perder o dado do usuário); com
`EXIGIR_UNIDADE_DE_TRABALHO` ligado (os testes ligam) ele recusa.
"""

import functools
import inspect
import logging
import os
from contextlib import contextmanager
from urllib.parse import quote_plus

from dotenv import load_dotenv
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, declarative_base, sessionmaker

load_dotenv()

logger = logging.getLogger(__name__)

DATABASE_URL = os.getenv("DATABASE_URL")

if not DATABASE_URL:
    DB_USER = os.getenv("DB_USER", "softspend_user")
    DB_PASS = os.getenv("DB_PASS", "")
    DB_HOST = os.getenv("DB_HOST", "localhost")
    DB_NAME = os.getenv("DB_NAME", "softspend")
    DATABASE_URL = f"mysql+pymysql://{DB_USER}:{quote_plus(DB_PASS)}@{DB_HOST}/{DB_NAME}"

engine = create_engine(
    DATABASE_URL,
    pool_pre_ping=True,
    pool_recycle=300,
    pool_size=5,
    max_overflow=10,
    connect_args={"connect_timeout": 30}
)

SessionLocal = sessionmaker(bind=engine)

Base = declarative_base()

# Ligado pelos testes: escrita deixada fora de unidade de trabalho vira erro
# no fim da requisição, em vez de só log.
EXIGIR_UNIDADE_DE_TRABALHO = False

_NIVEL = "unidade_de_trabalho_nivel"
_ESCREVEU = "escrita_sem_commit"


class EscritaForaDaUnidadeDeTrabalho(RuntimeError):
    pass


# Marca na sessão que houve escrita ainda não confirmada: o `flush` manda o
# INSERT/UPDATE/DELETE ao banco, mas só o commit o torna definitivo.
@event.listens_for(Session, "after_flush")
def _anotar_escrita(session, _flush_context):
    session.info[_ESCREVEU] = True


@event.listens_for(Session, "after_commit")
def _limpar_escrita_no_commit(session):
    session.info.pop(_ESCREVEU, None)


@event.listens_for(Session, "after_rollback")
def _limpar_escrita_no_rollback(session):
    session.info.pop(_ESCREVEU, None)


def tem_escrita_pendente(db: Session) -> bool:
    # `db.dirty` inclui objeto que só recebeu atribuição sem mudar valor
    # nenhum; `is_modified` olha a mudança de verdade.
    return bool(
        db.info.get(_ESCREVEU)
        or db.new
        or db.deleted
        or any(db.is_modified(objeto) for objeto in db.dirty)
    )


@contextmanager
def unidade_de_trabalho(db: Session):
    """Transação do caso de uso: commit ao sair, rollback em qualquer exceção.

    Reentrante: um serviço que chama outro serviço transacional entra na
    mesma unidade, e só a de fora confirma ou desfaz. Assim uma rota que
    passa por dois serviços grava os dois ou nenhum.

    Não é `db.begin()` porque a sessão já chega com transação aberta (o
    `get_current_user` leu o usuário e a sessão do token): a unidade de fora
    assume essa transação e a encerra. Pelo mesmo motivo ela tolera um
    `rollback` interno seguido de nova tentativa (o `gravar_fatura` faz
    isso para enxergar a linha de outra gravação concorrente): o commit do
    fim vale para a transação que estiver aberta.
    """
    nivel = db.info.get(_NIVEL, 0)
    db.info[_NIVEL] = nivel + 1
    try:
        yield db
        if nivel == 0:
            db.commit()
    except BaseException:
        if nivel == 0:
            db.rollback()
        raise
    finally:
        db.info[_NIVEL] = nivel


def _sessao_do_chamado(funcao, args, kwargs) -> Session:
    if "db" in kwargs:
        return kwargs["db"]
    if "session" in kwargs:
        return kwargs["session"]
    if args and isinstance(args[0], Session):
        return args[0]
    raise TypeError(f"{funcao.__qualname__}: sem sessão para a unidade de trabalho")


def transacional(funcao):
    """Roda a função de serviço numa `unidade_de_trabalho` da sessão dela.

    A sessão é o argumento `db`/`session` (ou o primeiro posicional).
    """
    if inspect.iscoroutinefunction(funcao):
        raise TypeError("transacional é só para serviços síncronos")

    @functools.wraps(funcao)
    def envolvida(*args, **kwargs):
        with unidade_de_trabalho(_sessao_do_chamado(funcao, args, kwargs)):
            return funcao(*args, **kwargs)

    return envolvida


@contextmanager
def sessao_separada(db: Session):
    """Sessão própria, no mesmo banco, que confirma ao sair do bloco.

    Para o que precisa ficar gravado mesmo que o caso de uso termine em
    erro e desfaça a transação principal. Cuidado com travas: a sessão
    separada não pode esperar uma linha que a principal já travou (a
    principal só segue depois que esta termina; seria um impasse consigo
    mesma).
    """
    separada = Session(bind=db.get_bind())
    try:
        yield separada
        separada.commit()
    except BaseException:
        separada.rollback()
        raise
    finally:
        separada.close()


def encerrar_sessao_da_requisicao(db: Session) -> None:
    """Fim da requisição sem exceção: nada deveria ter ficado sem commit."""
    if not tem_escrita_pendente(db):
        return
    if EXIGIR_UNIDADE_DE_TRABALHO:
        db.rollback()
        raise EscritaForaDaUnidadeDeTrabalho(
            "Escrita fora de unidade de trabalho: o serviço da rota precisa "
            "de @transacional ou `with unidade_de_trabalho(db)`"
        )
    logger.error(
        "Escrita fora de unidade de trabalho no fim da requisição; "
        "gravando para não perder o dado (corrija o serviço da rota)"
    )
    db.commit()


def get_db():
    # `expire_on_commit=False`: o caso de uso confirma antes de a rota
    # serializar a resposta; sem isso cada objeto devolvido seria relido do
    # banco, um SELECT por linha (antes o commit vinha depois da resposta).
    db = SessionLocal()
    db.expire_on_commit = False
    try:
        yield db
        encerrar_sessao_da_requisicao(db)
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
