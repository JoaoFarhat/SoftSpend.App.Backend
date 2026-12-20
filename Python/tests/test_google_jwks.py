"""Atualização das chaves OIDC do Google sem amplificar tokens falsos."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from services import google_play_service as gp


class ClienteJwksFalso:
    def __init__(self):
        self.chaves = {}
        self.buscas = 0
        self.erro = None

    def get_signing_keys(self, refresh=False):
        assert refresh is True
        self.buscas += 1
        if self.erro is not None:
            raise self.erro
        return list(self.chaves.values())


@pytest.fixture
def jwks_falso(monkeypatch):
    cliente = ClienteJwksFalso()
    relogio = [10_000.0]
    gp._reiniciar_cache_jwks()
    monkeypatch.setattr(gp, "_cliente_jwks", lambda: cliente)
    monkeypatch.setattr(gp, "_relogio_jwks", lambda: relogio[0])
    try:
        yield SimpleNamespace(cliente=cliente, relogio=relogio)
    finally:
        gp._reiniciar_cache_jwks()


def _par_rsa(kid: str):
    privada = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    privada_pem = privada.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    jwk = RSAAlgorithm.to_jwk(privada.public_key(), as_dict=True)
    jwk.update({"kid": kid, "use": "sig", "alg": "RS256"})
    return privada_pem, jwt.PyJWK.from_dict(jwk)


def _token(privada_pem: bytes, kid: str, sub: str = "usuario") -> str:
    agora = int(time.time())
    return jwt.encode(
        {
            "iss": "https://accounts.google.com",
            "sub": sub,
            "iat": agora,
            "exp": agora + 3600,
        },
        privada_pem,
        algorithm="RS256",
        headers={"kid": kid},
    )


@pytest.fixture(scope="module")
def pares_rsa():
    return {"a": _par_rsa("kid-a"), "b": _par_rsa("kid-b")}


def test_cinquenta_tokens_com_kid_aleatorio_geram_no_maximo_uma_busca(
    jwks_falso, pares_rsa
):
    privada_falsa, _ = pares_rsa["a"]
    privada_oficial, chave_oficial = pares_rsa["b"]
    jwks_falso.cliente.chaves = {"kid-b": chave_oficial}
    assert gp._claims_do_token(_token(privada_oficial, "kid-b"))["sub"] == "usuario"
    assert jwks_falso.cliente.buscas == 1

    for indice in range(50):
        token = _token(privada_falsa, f"kid-aleatorio-{indice}")
        with pytest.raises(gp.TokenPubSubInvalido):
            gp._claims_do_token(token)

    assert jwks_falso.cliente.buscas == 1


def test_token_valido_com_kid_conhecido_passa_sem_busca(jwks_falso, pares_rsa):
    privada, chave = pares_rsa["a"]
    jwks_falso.cliente.chaves = {"kid-a": chave}
    token = _token(privada, "kid-a", sub="conta-google")

    assert gp._claims_do_token(token)["sub"] == "conta-google"
    assert jwks_falso.cliente.buscas == 1

    jwks_falso.cliente.buscas = 0
    claims = gp._claims_do_token(token)

    assert claims["sub"] == "conta-google"
    assert jwks_falso.cliente.buscas == 0


def test_cache_de_uma_hora_expira_e_busca_as_chaves_de_novo(jwks_falso, pares_rsa):
    privada, chave = pares_rsa["a"]
    jwks_falso.cliente.chaves = {"kid-a": chave}
    token = _token(privada, "kid-a")

    assert gp._claims_do_token(token)["sub"] == "usuario"
    assert jwks_falso.cliente.buscas == 1

    jwks_falso.relogio[0] += gp.CACHE_JWKS_SEGUNDOS + 1
    assert gp._claims_do_token(token)["sub"] == "usuario"
    assert jwks_falso.cliente.buscas == 2


def test_cache_vencido_com_busca_falhando_usa_chave_conhecida(
    jwks_falso, pares_rsa
):
    privada, chave = pares_rsa["a"]
    jwks_falso.cliente.chaves = {"kid-a": chave}
    token = _token(privada, "kid-a")

    assert gp._claims_do_token(token)["sub"] == "usuario"
    assert jwks_falso.cliente.buscas == 1

    jwks_falso.relogio[0] += gp.CACHE_JWKS_SEGUNDOS + 60
    jwks_falso.cliente.erro = jwt.PyJWKClientConnectionError("sem rede")

    assert gp._claims_do_token(token)["sub"] == "usuario"
    assert jwks_falso.cliente.buscas == 2


def test_chave_de_reserva_para_de_valer_depois_de_um_dia(
    jwks_falso, pares_rsa
):
    privada, chave = pares_rsa["a"]
    jwks_falso.cliente.chaves = {"kid-a": chave}
    token = _token(privada, "kid-a")

    assert gp._claims_do_token(token)["sub"] == "usuario"
    assert jwks_falso.cliente.buscas == 1

    jwks_falso.relogio[0] += gp.CACHE_JWKS_RESERVA_SEGUNDOS + 1
    jwks_falso.cliente.erro = jwt.PyJWKClientConnectionError("sem rede")

    with pytest.raises(gp.GoogleIndisponivel):
        gp._claims_do_token(token)
    assert jwks_falso.cliente.buscas == 2


def test_cache_vencido_com_busca_falhando_e_kid_desconhecido_da_503(
    jwks_falso, pares_rsa
):
    privada, chave = pares_rsa["a"]
    privada_desconhecida, _ = pares_rsa["b"]
    jwks_falso.cliente.chaves = {"kid-a": chave}

    assert gp._claims_do_token(_token(privada, "kid-a"))["sub"] == "usuario"
    assert jwks_falso.cliente.buscas == 1

    jwks_falso.relogio[0] += gp.CACHE_JWKS_SEGUNDOS + 60
    jwks_falso.cliente.erro = jwt.PyJWKClientConnectionError("sem rede")

    with pytest.raises(gp.GoogleIndisponivel):
        gp._claims_do_token(_token(privada_desconhecida, "kid-b"))
    assert jwks_falso.cliente.buscas == 2


def test_cache_vencido_com_busca_negada_usa_chave_conhecida_sem_nova_busca(
    jwks_falso, pares_rsa
):
    privada, chave = pares_rsa["a"]
    jwks_falso.cliente.chaves = {"kid-a": chave}
    token = _token(privada, "kid-a")

    assert gp._claims_do_token(token)["sub"] == "usuario"
    assert jwks_falso.cliente.buscas == 1

    jwks_falso.relogio[0] += gp.CACHE_JWKS_SEGUNDOS + 1
    jwks_falso.cliente.erro = jwt.PyJWKClientConnectionError("sem rede")
    assert gp._claims_do_token(token)["sub"] == "usuario"
    assert jwks_falso.cliente.buscas == 2

    jwks_falso.relogio[0] += 60
    buscas_ate_a_falha = jwks_falso.cliente.buscas

    assert gp._claims_do_token(token)["sub"] == "usuario"
    assert jwks_falso.cliente.buscas == buscas_ate_a_falha

    with pytest.raises(gp.TokenPubSubInvalido):
        gp._claims_do_token(_token(privada, "kid-aleatorio"))
    assert jwks_falso.cliente.buscas == buscas_ate_a_falha


def test_rotacao_real_de_chave_depois_de_cinco_minutos_e_aceita(
    jwks_falso, pares_rsa
):
    privada_antiga, chave_antiga = pares_rsa["a"]
    privada_nova, chave_nova = pares_rsa["b"]
    jwks_falso.cliente.chaves = {"kid-a": chave_antiga}

    token_antigo = _token(privada_antiga, "kid-a", sub="antes")
    assert gp._claims_do_token(token_antigo)["sub"] == "antes"
    assert jwks_falso.cliente.buscas == 1

    jwks_falso.cliente.chaves = {"kid-b": chave_nova}
    token_novo = _token(privada_nova, "kid-b", sub="depois")
    with pytest.raises(gp.TokenPubSubInvalido):
        gp._claims_do_token(token_novo)
    assert jwks_falso.cliente.buscas == 1

    jwks_falso.relogio[0] += gp.INTERVALO_BUSCA_JWKS_SEGUNDOS + 1
    claims = gp._claims_do_token(token_novo)

    assert claims["sub"] == "depois"
    assert jwks_falso.cliente.buscas == 2


def _invalido(token: str) -> bool:
    try:
        gp._claims_do_token(token)
    except gp.TokenPubSubInvalido:
        return True
    return False


def test_busca_em_andamento_nao_busca_de_novo_nem_prende_outra_thread(
    jwks_falso, pares_rsa, monkeypatch
):
    privada, _ = pares_rsa["a"]
    comecou = threading.Event()
    liberar = threading.Event()
    cliente = jwks_falso.cliente

    def busca_lenta(refresh=False):
        assert refresh is True
        cliente.buscas += 1
        comecou.set()
        liberar.wait(5)
        return []

    monkeypatch.setattr(cliente, "get_signing_keys", busca_lenta)
    primeiro_token = _token(privada, "kid-simultaneo-1")
    segundo_token = _token(privada, "kid-simultaneo-2")

    with ThreadPoolExecutor(max_workers=2) as pool:
        primeiro = pool.submit(_invalido, primeiro_token)
        assert comecou.wait(2)
        segundo = pool.submit(_invalido, segundo_token)
        try:
            assert segundo.result(timeout=2) is True
        finally:
            liberar.set()
        assert primeiro.result(timeout=2) is True

    assert cliente.buscas == 1
