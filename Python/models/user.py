from sqlalchemy import *
from sqlalchemy.orm import relationship
from database import Base
import uuid

class User(Base):
    __tablename__ = "users"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    nome = Column(String(100), nullable=False)
    username = Column(String(50), unique=True, nullable=False, index=True)
    email = Column(String(255), unique=True, nullable=False, index=True)
    senha_hash = Column(String(255), nullable=False)

    ciclos = relationship("Ciclo", back_populates="usuario", cascade="all, delete-orphan")
    refresh_tokens = relationship(
        "RefreshToken", back_populates="user", cascade="all, delete-orphan"
    )
    # Excluir a conta apaga a linha da assinatura (só ids da Apple e datas).
    assinatura = relationship(
        "Assinatura",
        back_populates="usuario",
        uselist=False,
        cascade="all, delete-orphan",
    )
    codigos_redefinicao = relationship(
        "CodigoRedefinicaoSenha", back_populates="user", cascade="all, delete-orphan"
    )
    usos_ia = relationship(
        "UsoIA", back_populates="usuario", cascade="all, delete-orphan"
    )