"""Ponte com o Google Play: compras de assinatura e avisos do Pub/Sub.

`docs/assinatura.md` §9. Tudo o que fala com o Google fica aqui, atrás de duas
funções que os testes substituem por fakes (nenhum teste chama a rede):

- `obter_cliente_google()` → objeto com `obter(purchase_token)` (a compra
  pela `purchases.subscriptionsv2.get`, ou `None` se o Google não a conhece)
  e `confirmar(produto, purchase_token)` (o `acknowledge`);
- `_claims_do_token(token)` → as claims do token OIDC do Pub/Sub, já com a
  assinatura conferida contra as chaves públicas do Google. Quem confere
  emissor, `aud` e e-mail é `verificar_pubsub`, fora da fábrica — por isso
  os testes cobrem essa regra mesmo com a assinatura trocada.

O resto do servidor só vê `CompraGoogle`. Sem `GOOGLE_PLAY_CREDENCIAIS` (o
caminho do JSON da conta de serviço, fora do repositório), a cobrança do
Google fica desligada: as rotas novas respondem 503 e nada é gravado.

Nunca vão para log: o conteúdo das credenciais, o access token e o
`purchase_token` inteiro (só `token_curto`). As chamadas usam `urllib` de
propósito: o `httpx` escreve a URL inteira — que leva o `purchase_token` —
no log em nível INFO.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

PACOTE_PADRAO = "br.com.softspend.app"
# Os mesmos ids da App Store: o app Android cadastra os produtos com o mesmo
# nome no Play Console (docs/assinatura.md §9.5).
PRODUTOS = (
    "br.com.softspend.app.assinatura.mensal",
    "br.com.softspend.app.assinatura.anual",
)

API_BASE = "https://androidpublisher.googleapis.com/androidpublisher/v3"
ESCOPO = "https://www.googleapis.com/auth/androidpublisher"
CERTS_OIDC = "https://www.googleapis.com/oauth2/v3/certs"
EMISSORES_GOOGLE = ("accounts.google.com", "https://accounts.google.com")
TIMEOUT_SEGUNDOS = 10
INTERVALO_BUSCA_JWKS_SEGUNDOS = 300
CACHE_JWKS_SEGUNDOS = 3600
# A chave vencida é só uma reserva para uma queda curta do Google. Sem este
# teto, uma chave que o Google tirou do JWKS continuaria aceita para sempre.
CACHE_JWKS_RESERVA_SEGUNDOS = 24 * 60 * 60

# `subscriptionState` da subscriptionsv2.
ESTADO_PENDENTE = "SUBSCRIPTION_STATE_PENDING"
ESTADO_ATIVA = "SUBSCRIPTION_STATE_ACTIVE"
ESTADO_PAUSADA = "SUBSCRIPTION_STATE_PAUSED"
ESTADO_CARENCIA = "SUBSCRIPTION_STATE_IN_GRACE_PERIOD"
ESTADO_SUSPENSA = "SUBSCRIPTION_STATE_ON_HOLD"
ESTADO_CANCELADA = "SUBSCRIPTION_STATE_CANCELED"
ESTADO_EXPIRADA = "SUBSCRIPTION_STATE_EXPIRED"
ESTADO_PENDENTE_CANCELADA = "SUBSCRIPTION_STATE_PENDING_PURCHASE_CANCELED"

CONFIRMACAO_PENDENTE = "ACKNOWLEDGEMENT_STATE_PENDING"

# `notificationType` das notificações em tempo real (RTDN).
NOTIFICACOES = {
    1: "SUBSCRIPTION_RECOVERED",
    2: "SUBSCRIPTION_RENEWED",
    3: "SUBSCRIPTION_CANCELED",
    4: "SUBSCRIPTION_PURCHASED",
    5: "SUBSCRIPTION_ON_HOLD",
    6: "SUBSCRIPTION_IN_GRACE_PERIOD",
    7: "SUBSCRIPTION_RESTARTED",
    8: "SUBSCRIPTION_PRICE_CHANGE_CONFIRMED",
    9: "SUBSCRIPTION_DEFERRED",
    10: "SUBSCRIPTION_PAUSED",
    11: "SUBSCRIPTION_PAUSE_SCHEDULE_CHANGED",
    12: "SUBSCRIPTION_REVOKED",
    13: "SUBSCRIPTION_EXPIRED",
    17: "SUBSCRIPTION_ITEMS_CHANGED",
    18: "SUBSCRIPTION_CANCELLATION_SCHEDULED",
    19: "SUBSCRIPTION_PRICE_CHANGE_UPDATED",
    20: "SUBSCRIPTION_PENDING_PURCHASE_CANCELED",
    22: "SUBSCRIPTION_PRICE_STEP_UP_CONSENT_UPDATED",
}
NOTIFICACAO_REVOGADA = 12


class GoogleNaoConfigurado(Exception):
    """Sem `GOOGLE_PLAY_CREDENCIAIS` (ou arquivo ilegível): rotas dão 503."""


class CompraInvalida(Exception):
    """Compra de outro app, de produto desconhecido ou que o Google não conhece: 400."""


class GoogleIndisponivel(Exception):
    """O Google não respondeu (rede, 5xx, credencial recusada): 503, nada gravado."""


class TokenPubSubInvalido(Exception):
    """Token OIDC do Pub/Sub ausente, mal assinado, vencido ou de outro `aud`: 401."""


class RemetentePubSubErrado(Exception):
    """Token válido, mas de outra conta de serviço (e-mail errado): 403."""


@dataclass
class CompraGoogle:
    """O que a `purchases.subscriptionsv2.get` diz sobre a compra."""

    purchase_token: str
    pacote: str | None = None
    produto: str | None = None
    estado: str | None = None
    expira_em: datetime | None = None
    order_id: str | None = None
    # `obfuscatedExternalAccountId` = `app_account_token` do usuário.
    conta_externa: str | None = None
    renovacao_automatica: bool | None = None
    fase_gratis: bool = False
    confirmacao_pendente: bool = False
    token_anterior: str | None = None  # `linkedPurchaseToken` (troca de plano)
    teste: bool = False


def token_curto(purchase_token: str | None) -> str:
    """Começo do token, para log. O token inteiro nunca vai para log."""
    if not purchase_token:
        return "-"
    return purchase_token[:8] + "…"


# ---------------------------------------------------------- configuração


def pacote() -> str:
    return (os.getenv("GOOGLE_PLAY_PACOTE") or PACOTE_PADRAO).strip() or PACOTE_PADRAO


def _caminho_credenciais() -> str:
    return (os.getenv("GOOGLE_PLAY_CREDENCIAIS") or "").strip()


def configurado() -> bool:
    """A cobrança do Google está ligada (variável definida; não lê o arquivo)."""
    return bool(_caminho_credenciais())


def exigir_configuracao() -> None:
    if not configurado():
        raise GoogleNaoConfigurado("GOOGLE_PLAY_CREDENCIAIS não definida")


def _ler_credenciais() -> dict:
    caminho = _caminho_credenciais()
    if not caminho:
        raise GoogleNaoConfigurado("GOOGLE_PLAY_CREDENCIAIS não definida")
    try:
        with open(caminho, encoding="utf-8") as arquivo:
            dados = json.load(arquivo)
    except (OSError, ValueError):
        # Sem a mensagem da exceção: um JSON quebrado poderia ecoar o conteúdo.
        raise GoogleNaoConfigurado("GOOGLE_PLAY_CREDENCIAIS ilegível") from None
    if not isinstance(dados, dict) or not all(
        dados.get(campo) for campo in ("client_email", "private_key")
    ):
        raise GoogleNaoConfigurado("GOOGLE_PLAY_CREDENCIAIS incompleta")
    return dados


# ------------------------------------------------- conversão da resposta


def _data_rfc3339(valor) -> datetime | None:
    """`2026-12-12T10:00:00.123Z` → UTC sem fuso (como o banco guarda)."""
    if not valor or not isinstance(valor, str):
        return None
    texto = valor.strip()
    if texto.endswith("Z"):
        texto = texto[:-1] + "+00:00"
    # `fromisoformat` só aceita até 6 casas na fração; o Google pode mandar 9.
    if "." in texto:
        inicio, resto = texto.split(".", 1)
        fim = next((i for i, c in enumerate(resto) if not c.isdigit()), len(resto))
        texto = f"{inicio}.{resto[:fim][:6].ljust(6, '0')}{resto[fim:]}"
    try:
        momento = datetime.fromisoformat(texto)
    except ValueError:
        return None
    if momento.tzinfo is not None:
        momento = momento.astimezone(timezone.utc).replace(tzinfo=None)
    return momento


def _preco_zero(dinheiro) -> bool:
    if not isinstance(dinheiro, dict):
        return False
    try:
        return int(dinheiro.get("units") or 0) == 0 and int(dinheiro.get("nanos") or 0) == 0
    except (TypeError, ValueError):
        return False


def _fase_gratis(item: dict) -> bool:
    """A fase atual do item é o teste grátis (preço zero).

    `offerPhase.freeTrial` marca a fase grátis; se o Google mandar o preço da
    fase (`offerPhaseDetails`), preço zero também vale como teste grátis.
    """
    fase = item.get("offerPhase")
    if isinstance(fase, dict) and "freeTrial" in fase:
        return True
    detalhes = item.get("offerPhaseDetails")
    if isinstance(detalhes, dict):
        if "freeTrialDetails" in detalhes:
            return True
        for valor in detalhes.values():
            if _preco_zero(valor):
                return True
            if isinstance(valor, dict) and any(_preco_zero(v) for v in valor.values()):
                return True
    return False


def compra_da_resposta(purchase_token: str, corpo: dict, pacote_pedido: str) -> CompraGoogle:
    """Corpo da `subscriptionsv2.get` → `CompraGoogle`.

    A assinatura do SoftSpend tem um produto só por compra; com mais de um
    item (troca de plano no meio), vale o que expira por último.
    """
    itens = [item for item in corpo.get("lineItems") or [] if isinstance(item, dict)]
    item = max(
        itens,
        key=lambda i: _data_rfc3339(i.get("expiryTime")) or datetime.min,
        default={},
    )
    plano = item.get("autoRenewingPlan")
    renovacao = None
    if isinstance(plano, dict) and "autoRenewEnabled" in plano:
        renovacao = bool(plano.get("autoRenewEnabled"))
    contas = corpo.get("externalAccountIdentifiers") or {}
    conta = contas.get("obfuscatedExternalAccountId") if isinstance(contas, dict) else None
    return CompraGoogle(
        purchase_token=purchase_token,
        pacote=pacote_pedido,
        produto=item.get("productId"),
        estado=corpo.get("subscriptionState"),
        expira_em=_data_rfc3339(item.get("expiryTime")),
        order_id=item.get("latestSuccessfulOrderId") or corpo.get("latestOrderId"),
        conta_externa=str(conta).lower() if conta else None,
        renovacao_automatica=renovacao,
        fase_gratis=_fase_gratis(item),
        confirmacao_pendente=corpo.get("acknowledgementState") == CONFIRMACAO_PENDENTE,
        token_anterior=corpo.get("linkedPurchaseToken"),
        teste="testPurchase" in corpo,
    )


# -------------------------------------------------- implementação real


def _http(metodo: str, url: str, corpo: bytes | None, cabecalhos: dict) -> tuple[int, bytes]:
    pedido = urllib.request.Request(url, data=corpo, headers=cabecalhos, method=metodo)
    try:
        with urllib.request.urlopen(pedido, timeout=TIMEOUT_SEGUNDOS) as resposta:
            return resposta.status, resposta.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read() if hasattr(exc, "read") else b""
    except Exception as exc:  # rede, timeout, TLS
        raise GoogleIndisponivel(type(exc).__name__) from None


class ClienteGoogle:
    """Google Play Developer API com a conta de serviço de `GOOGLE_PLAY_CREDENCIAIS`."""

    _trava = threading.Lock()
    _cache: dict[str, tuple[str, float]] = {}

    def __init__(self):
        self._credenciais = _ler_credenciais()
        self.pacote = pacote()

    def _access_token(self) -> str:
        import jwt

        email = self._credenciais["client_email"]
        with self._trava:
            guardado = self._cache.get(email)
            if guardado and guardado[1] - 60 > time.time():
                return guardado[0]
        token_uri = self._credenciais.get("token_uri") or "https://oauth2.googleapis.com/token"
        agora = int(time.time())
        try:
            assercao = jwt.encode(
                {
                    "iss": email,
                    "scope": ESCOPO,
                    "aud": token_uri,
                    "iat": agora,
                    "exp": agora + 3600,
                },
                self._credenciais["private_key"],
                algorithm="RS256",
                headers={"kid": self._credenciais.get("private_key_id")} if self._credenciais.get("private_key_id") else None,
            )
        except Exception:
            raise GoogleNaoConfigurado("chave da conta de serviço inválida") from None
        corpo = urllib.parse.urlencode(
            {
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": assercao,
            }
        ).encode()
        status, resposta = _http(
            "POST", token_uri, corpo, {"Content-Type": "application/x-www-form-urlencoded"}
        )
        if status != 200:
            logger.error("Google recusou a conta de serviço (HTTP %s)", status)
            raise GoogleIndisponivel(f"token HTTP {status}")
        try:
            dados = json.loads(resposta)
            token = dados["access_token"]
            validade = float(dados.get("expires_in") or 3600)
        except (ValueError, KeyError, TypeError):
            raise GoogleIndisponivel("resposta de token inválida") from None
        with self._trava:
            self._cache[email] = (token, time.time() + validade)
        return token

    def _cabecalhos(self) -> dict:
        return {"Authorization": f"Bearer {self._access_token()}", "Accept": "application/json"}

    def obter(self, purchase_token: str) -> CompraGoogle | None:
        url = (
            f"{API_BASE}/applications/{urllib.parse.quote(self.pacote, safe='')}"
            f"/purchases/subscriptionsv2/tokens/{urllib.parse.quote(purchase_token, safe='')}"
        )
        status, resposta = _http("GET", url, None, self._cabecalhos())
        if status in (400, 404, 410):
            return None
        if status != 200:
            # Sem o `token_curto`: o job diário (§9.6) passa por aqui e o log
            # dele não leva nada da compra.
            logger.warning("Google respondeu HTTP %s ao consultar uma compra", status)
            raise GoogleIndisponivel(f"HTTP {status}")
        try:
            corpo = json.loads(resposta)
        except ValueError:
            raise GoogleIndisponivel("resposta inválida") from None
        if not isinstance(corpo, dict):
            raise GoogleIndisponivel("resposta inválida")
        return compra_da_resposta(purchase_token, corpo, self.pacote)

    def confirmar(self, produto: str, purchase_token: str) -> None:
        url = (
            f"{API_BASE}/applications/{urllib.parse.quote(self.pacote, safe='')}"
            f"/purchases/subscriptions/{urllib.parse.quote(produto, safe='')}"
            f"/tokens/{urllib.parse.quote(purchase_token, safe='')}:acknowledge"
        )
        cabecalhos = {**self._cabecalhos(), "Content-Type": "application/json"}
        status, _ = _http("POST", url, b"{}", cabecalhos)
        if status not in (200, 204):
            raise GoogleIndisponivel(f"acknowledge HTTP {status}")


_jwks = None
_jwks_lock = threading.Lock()
_jwks_chaves: dict[str, object] = {}
_jwks_carregado_em: float | None = None
_jwks_ultima_busca: float | None = None


def _relogio_jwks() -> float:
    return time.monotonic()


def _reiniciar_cache_jwks() -> None:
    global _jwks_carregado_em, _jwks_ultima_busca
    with _jwks_lock:
        _jwks_chaves.clear()
        _jwks_carregado_em = None
        _jwks_ultima_busca = None


def _kid_do_token(token: str) -> str:
    import jwt

    try:
        cabecalho = jwt.get_unverified_header(token)
    except Exception as exc:
        raise TokenPubSubInvalido(type(exc).__name__) from None
    kid = cabecalho.get("kid") if isinstance(cabecalho, dict) else None
    if not isinstance(kid, str) or not kid:
        raise TokenPubSubInvalido("kid")
    return kid


def _chave_em_cache(kid: str, agora: float, aceitar_vencida: bool = False):
    with _jwks_lock:
        if _jwks_carregado_em is None:
            return None
        validade = (
            CACHE_JWKS_RESERVA_SEGUNDOS if aceitar_vencida else CACHE_JWKS_SEGUNDOS
        )
        if agora - _jwks_carregado_em >= validade:
            return None
        return _jwks_chaves.get(kid)


def _reservar_busca_jwks(agora: float) -> bool:
    global _jwks_ultima_busca
    with _jwks_lock:
        if (
            _jwks_ultima_busca is not None
            and agora - _jwks_ultima_busca < INTERVALO_BUSCA_JWKS_SEGUNDOS
        ):
            return False
        _jwks_ultima_busca = agora
        return True


def _guardar_chaves_jwks(chaves, agora: float) -> None:
    global _jwks_carregado_em
    with _jwks_lock:
        _jwks_chaves.clear()
        for chave in chaves:
            key_id = getattr(chave, "key_id", None)
            if isinstance(key_id, str) and key_id:
                _jwks_chaves[key_id] = chave
        _jwks_carregado_em = agora


def _chave_jwks_do_token(token: str):
    """Chave do `kid`; o JWKS só é buscado uma vez a cada 5 minutos.

    O cache fica aqui, e não no `get_signing_key_from_jwt` do `PyJWKClient`,
    porque esse método buscaria as chaves de novo para cada `kid` desconhecido.
    """
    import jwt

    kid = _kid_do_token(token)
    agora = _relogio_jwks()
    chave = _chave_em_cache(kid, agora)
    if chave is not None:
        return chave
    if not _reservar_busca_jwks(agora):
        chave = _chave_em_cache(kid, _relogio_jwks(), aceitar_vencida=True)
        if chave is not None:
            return chave
        raise TokenPubSubInvalido("kid")
    try:
        chaves = _cliente_jwks().get_signing_keys(refresh=True)
    except jwt.PyJWKClientConnectionError:
        chave = _chave_em_cache(kid, _relogio_jwks(), aceitar_vencida=True)
        if chave is not None:
            return chave
        raise
    _guardar_chaves_jwks(chaves, _relogio_jwks())
    with _jwks_lock:
        chave = _jwks_chaves.get(kid)
    if chave is None:
        raise TokenPubSubInvalido("kid")
    return chave


def _claims_do_token(token: str) -> dict:
    """Confere a assinatura do JWT com as chaves públicas do Google.

    Não confere `aud` aqui (isso é de `verificar_pubsub`). Os testes
    substituem esta função.
    """
    import jwt

    try:
        chave = _chave_jwks_do_token(token)
        return jwt.decode(
            token,
            chave.key,
            algorithms=["RS256"],
            options={"verify_aud": False, "require": ["exp", "iat", "iss"]},
        )
    except jwt.PyJWKClientConnectionError:
        raise GoogleIndisponivel("chaves do Google indisponíveis") from None
    except TokenPubSubInvalido:
        raise
    except Exception as exc:
        raise TokenPubSubInvalido(type(exc).__name__) from None


def _cliente_jwks():
    global _jwks
    if _jwks is None:
        import jwt

        _jwks = jwt.PyJWKClient(CERTS_OIDC, cache_keys=False, cache_jwk_set=False)
    return _jwks


# -------------------------------------------------------- fábricas (seam)


def obter_cliente_google():
    """Cliente da Play Developer API. Os testes substituem esta função."""
    exigir_configuracao()
    return ClienteGoogle()


def verificar_pubsub(authorization: str | None) -> dict:
    """Confere o `Authorization: Bearer <OIDC>` do push do Pub/Sub.

    Emissor do Google, `aud` = `GOOGLE_PUBSUB_AUDIENCE` e `email` (verificado)
    = `GOOGLE_PUBSUB_EMAIL`. Sem as duas variáveis, recusa tudo (503 na rota).
    """
    audiencia = (os.getenv("GOOGLE_PUBSUB_AUDIENCE") or "").strip()
    email = (os.getenv("GOOGLE_PUBSUB_EMAIL") or "").strip().lower()
    if not audiencia or not email:
        raise GoogleNaoConfigurado("GOOGLE_PUBSUB_AUDIENCE/GOOGLE_PUBSUB_EMAIL não definidas")
    if not authorization or not authorization.lower().startswith("bearer "):
        raise TokenPubSubInvalido("sem token")
    token = authorization.split(" ", 1)[1].strip()
    if not token:
        raise TokenPubSubInvalido("sem token")

    claims = _claims_do_token(token)
    if claims.get("iss") not in EMISSORES_GOOGLE:
        raise TokenPubSubInvalido("emissor")
    aud = claims.get("aud")
    auds = aud if isinstance(aud, list) else [aud]
    if audiencia not in auds:
        raise TokenPubSubInvalido("aud")
    exp = claims.get("exp")
    try:
        if exp is not None and float(exp) < time.time():
            raise TokenPubSubInvalido("vencido")
    except (TypeError, ValueError):
        raise TokenPubSubInvalido("exp") from None
    if str(claims.get("email") or "").lower() != email or claims.get("email_verified") is False:
        raise RemetentePubSubErrado("e-mail")
    return claims
