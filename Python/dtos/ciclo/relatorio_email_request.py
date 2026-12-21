from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator


class RelatorioEmailRequest(BaseModel):
    """Corpo de `POST /ciclos/{id}/export/email` (`docs/relatorio-por-email.md`).

    Um destinatário só: `EmailStr` recusa lista, vírgula, ponto e vírgula e
    quebra de linha (422). Campo extra (`cc`, `bcc`...) também é 422.
    """

    model_config = ConfigDict(extra="forbid")

    email: EmailStr = Field(..., max_length=254)
    formato: Literal["pdf", "csv"] = "pdf"

    @field_validator("email", mode="before")
    @classmethod
    def email_simples(cls, v):
        if not isinstance(v, str):
            return v
        v = v.strip()
        # Só ASCII e sem o formato "Nome <endereço>", que o `EmailStr` aceitaria:
        # o endereço vai cru para o cabeçalho `To` e para o SES.
        if not v.isascii() or "<" in v or ">" in v:
            raise ValueError("E-mail inválido")
        return v
