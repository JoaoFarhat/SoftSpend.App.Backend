from datetime import datetime

from pydantic import BaseModel, Field


class TransacaoRequest(BaseModel):
    # `jwsRepresentation` da transação no StoreKit 2.
    jws: str = Field(min_length=1, max_length=20000)


class CompraGoogleRequest(BaseModel):
    # `purchaseToken` e `productId` da compra no Google Play Billing.
    purchase_token: str = Field(min_length=1, max_length=512)
    produto: str = Field(min_length=1, max_length=100)


class AssinaturaResponse(BaseModel):
    status: str
    tem_acesso: bool
    expira_em: datetime | None = None
    produto: str | None = None
    app_account_token: str
    # Loja da assinatura que vale ("apple" ou "google"); null sem compra.
    loja: str | None = None
