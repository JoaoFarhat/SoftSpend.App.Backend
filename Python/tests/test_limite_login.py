"""Limite de erros de senha por conta no login.

Passa pela camada de auth real com SQLite em `tmp_path`, como
`test_auth_sessao.py`. O relógio do `services/limite_login.py` é trocado por
um valor controlado pelo teste; o limite por IP do slowapi fica desligado
para isolar o limite por conta. O wrapper ASGI troca o IP observado pela
aplicação a partir de `X-Test-IP`, provando que a contagem não depende do
endereço de origem.
"""

import hashlib
import importlib
import logging
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

SENHA = "Senha123!"
NOVA_SENHA = "Nova#Senha9"
EMAIL = "joao@example.com"
SENHA_ERRADA = "Errada123!"


def _app(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "access-secret-com-pelo-menos-32-chars!!")
    monkeypatch.setenv(
        "REFRESH_TOKEN_SECRET_KEY", "refresh-secret-com-pelo-menos-32-chars!"
    )
    monkeypatch.delenv("OPEN_FINANCE_ENABLED", raising=False)
    sys.modules.pop("main", None)
    return importlib.import_module("main").app


class _Relogio:
    def __init__(self):
        self.agora = 1_000.0

    def avancar(self, segundos: float) -> None:
        self.agora += segundos


def _com_ip_de_teste(app):
    async def asgi(scope, receive, send):
        if scope["type"] == "http":
            for nome, valor in scope.get("headers", []):
                if nome.lower() == b"x-test-ip":
                    scope = dict(scope)
                    scope["client"] = (valor.decode("ascii"), 12345)
                    break
        await app(scope, receive, send)

    return asgi


@pytest.fixture
def ambiente(monkeypatch, tmp_path):
    from database import Base, get_db
    import limiter as limiter_module
    from services import email_service, limite_login

    app = _app(monkeypatch)
    monkeypatch.setattr(limiter_module.limiter, "enabled", False)
    monkeypatch.setenv("EMAIL_REMETENTE", "SoftSpend <nao-responda@softspend.com.br>")

    relogio = _Relogio()
    monkeypatch.setattr(limite_login, "_agora", lambda: relogio.agora)
    limite_login.limpar()

    enviados = []
    monkeypatch.setattr(
        email_service,
        "enviar_codigo_redefinicao",
        lambda para, nome, codigo, minutos: enviados.append(
            (para, nome, codigo, minutos)
        ),
    )

    engine = create_engine(f"sqlite:///{tmp_path}/limite_login.db")
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)

    def override_db():
        db = SessionLocal()
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    try:
        with TestClient(_com_ip_de_teste(app)) as client:
            yield client, enviados, relogio, limite_login
    finally:
        limite_login.limpar()
        app.dependency_overrides.clear()
        engine.dispose()


def _cadastrar(client, email=EMAIL, username="joao_teste"):
    resposta = client.post(
        "/auth/register",
        json={
            "nome": "João",
            "username": username,
            "email": email,
            "senha": SENHA,
        },
    )
    assert resposta.status_code == 200, resposta.text
    return resposta.json()


def _login(client, email=EMAIL, senha=SENHA, ip="198.51.100.1"):
    return client.post(
        "/auth/login",
        json={"email": email, "senha": senha},
        headers={"X-Test-IP": ip},
    )


def _errar_senha(client, vezes=1, email=EMAIL, prefixo_ip=1):
    for indice in range(vezes):
        resposta = _login(
            client,
            email=email,
            senha=SENHA_ERRADA,
            ip=f"198.51.100.{prefixo_ip + indice}",
        )
        assert resposta.status_code == 401, resposta.text


def _pedir_redefinicao(client, email=EMAIL):
    return client.post("/auth/senha/esqueci", json={"email": email})


def _redefinir(client, codigo, email=EMAIL, senha=NOVA_SENHA):
    return client.post(
        "/auth/senha/redefinir",
        json={"email": email, "codigo": codigo, "nova_senha": senha},
    )


def _auth_service_da_rota():
    from controllers import auth_controller

    return auth_controller.auth_service


def _mensagem_limite_conta(retry_after: int) -> str:
    minutos = max(1, (retry_after + 59) // 60)
    unidade = "minuto" if minutos == 1 else "minutos"
    return (
        "Muitas tentativas de senha para este e-mail. "
        f'Tente de novo em {minutos} {unidade} ou use "Esqueci minha senha".'
    )


def _assert_429_de_conta(resposta):
    assert resposta.status_code == 429, resposta.text
    corpo = resposta.json()
    espera = int(resposta.headers["Retry-After"])
    assert 0 < espera <= 15 * 60
    assert corpo["error"] == _mensagem_limite_conta(espera)
    assert corpo["request_id"]
    assert corpo["request_id"] == resposta.headers["x-request-id"]


def test_decima_primeira_tentativa_com_senha_certa_de_outro_ip_da_429(ambiente):
    client, _, _, _ = ambiente
    _cadastrar(client)

    _errar_senha(client, vezes=10)
    resposta = _login(client, senha=SENHA, ip="203.0.113.20")

    _assert_429_de_conta(resposta)
    assert "access_token" not in resposta.text


def test_outro_email_segue_normal_com_o_primeiro_bloqueado(ambiente):
    client, _, _, _ = ambiente
    _cadastrar(client)
    outro_email = "maria@example.com"
    _cadastrar(client, email=outro_email, username="maria_teste")

    _errar_senha(client, vezes=10)

    assert _login(client, senha=SENHA, ip="203.0.113.21").status_code == 429
    resposta = _login(client, email=outro_email, senha=SENHA, ip="203.0.113.21")
    assert resposta.status_code == 200, resposta.text
    assert resposta.json()["access_token"]


def test_depois_de_quinze_minutos_o_login_passa(ambiente):
    client, _, relogio, _ = ambiente
    _cadastrar(client)
    _errar_senha(client, vezes=10)

    bloqueada = _login(client, senha=SENHA, ip="203.0.113.22")
    _assert_429_de_conta(bloqueada)
    assert int(bloqueada.headers["Retry-After"]) == 15 * 60
    assert "em 15 minutos" in bloqueada.json()["error"]

    relogio.avancar(15 * 60 - 10)
    ainda_bloqueada = _login(client, senha=SENHA, ip="203.0.113.22")
    assert ainda_bloqueada.status_code == 429
    assert int(ainda_bloqueada.headers["Retry-After"]) == 10
    assert ainda_bloqueada.json()["error"] == (
        "Muitas tentativas de senha para este e-mail. "
        'Tente de novo em 1 minuto ou use "Esqueci minha senha".'
    )

    relogio.avancar(10)
    resposta = _login(client, senha=SENHA, ip="203.0.113.22")
    assert resposta.status_code == 200, resposta.text


def test_login_certo_zera_a_contagem(ambiente):
    client, _, _, _ = ambiente
    _cadastrar(client)

    _errar_senha(client, vezes=9, prefixo_ip=30)
    assert _login(client, senha=SENHA, ip="203.0.113.30").status_code == 200

    _errar_senha(client, vezes=9, prefixo_ip=40)
    resposta = _login(client, senha=SENHA, ip="203.0.113.40")
    assert resposta.status_code == 200, resposta.text


def test_email_sem_conta_conta_igual_e_da_o_mesmo_429(ambiente):
    client, _, _, _ = ambiente
    sem_conta = "ninguem@example.com"

    _errar_senha(client, vezes=10, email=sem_conta, prefixo_ip=50)
    resposta = _login(client, email=sem_conta, senha=SENHA, ip="203.0.113.50")

    _assert_429_de_conta(resposta)


def test_redefinicao_de_senha_com_sucesso_zera_a_contagem(ambiente):
    client, enviados, _, _ = ambiente
    _cadastrar(client)
    _errar_senha(client, vezes=10, prefixo_ip=60)
    assert _login(client, senha=SENHA, ip="203.0.113.60").status_code == 429

    assert _pedir_redefinicao(client).status_code == 202
    assert len(enviados) == 1
    assert _redefinir(client, enviados[0][2]).status_code == 204

    resposta = _login(client, senha=NOVA_SENHA, ip="203.0.113.61")
    assert resposta.status_code == 200, resposta.text


def test_espacos_e_dominio_usam_a_mesma_contagem(ambiente):
    client, _, _, _ = ambiente
    email_misto = "Joao@example.com"
    _cadastrar(client, email=email_misto, username="joao_misto")

    for indice in range(10):
        digitado = (
            " Joao@EXAMPLE.COM " if indice % 2 == 0 else "\tJoao@example.com\n"
        )
        resposta = _login(
            client,
            email=digitado,
            senha=SENHA_ERRADA,
            ip=f"198.51.100.{70 + indice}",
        )
        assert resposta.status_code == 401, resposta.text

    resposta = _login(
        client,
        email=" Joao@EXAMPLE.COM ",
        senha=SENHA,
        ip="203.0.113.70",
    )
    assert resposta.status_code == 429, resposta.text


def test_maiusculas_na_parte_local_compartilham_a_contagem(ambiente):
    client, _, _, _ = ambiente
    email_cadastrado = "Foo@X.com"
    _cadastrar(client, email=email_cadastrado, username="foo_maiusculo")

    _errar_senha(client, vezes=10, email=email_cadastrado, prefixo_ip=90)

    minusculas = _login(
        client, email="foo@x.com", senha=SENHA, ip="203.0.113.90"
    )
    _assert_429_de_conta(minusculas)
    maiusculas = _login(
        client, email="FOO@x.com", senha=SENHA, ip="203.0.113.91"
    )
    _assert_429_de_conta(maiusculas)


def test_nenhum_log_tem_o_email(ambiente, caplog):
    client, _, _, _ = ambiente
    _cadastrar(client)
    caplog.set_level(logging.INFO)
    caplog.clear()

    _errar_senha(client, vezes=10, prefixo_ip=80)
    assert _login(client, senha=SENHA, ip="203.0.113.80").status_code == 429

    textos = [registro.getMessage() for registro in caplog.records]
    assert textos
    assert not [texto for texto in textos if EMAIL in texto]


def test_rajada_simultanea_so_deixa_dez_conferirem_a_senha(ambiente, monkeypatch):
    client, _, _, limite_login = ambiente
    _cadastrar(client)
    auth_service = _auth_service_da_rota()

    total = 30
    portao = threading.Barrier(total)
    conferencias_senha = 0
    trava_contagem = threading.Lock()

    def login_falso_lento(_db, _dados):
        nonlocal conferencias_senha
        with trava_contagem:
            conferencias_senha += 1
        time.sleep(0.2)
        raise ValueError("E-mail ou senha incorretos.")

    monkeypatch.setattr(auth_service, "login", login_falso_lento)

    def tentar(indice):
        portao.wait(timeout=10)
        return _login(
            client,
            senha=SENHA_ERRADA,
            ip=f"198.51.100.{101 + indice}",
        )

    with ThreadPoolExecutor(max_workers=total) as executor:
        futuros = [executor.submit(tentar, indice) for indice in range(total)]
        respostas = [futuro.result(timeout=15) for futuro in futuros]

    assert conferencias_senha == limite_login.MAX_ERROS
    assert len([r for r in respostas if r.status_code == 401]) == limite_login.MAX_ERROS
    bloqueadas = [r for r in respostas if r.status_code == 429]
    assert len(bloqueadas) == total - limite_login.MAX_ERROS
    for resposta in bloqueadas:
        _assert_429_de_conta(resposta)


def test_erro_interno_no_login_desfaz_a_tentativa_reservada(ambiente, monkeypatch):
    client, _, _, limite_login = ambiente
    _cadastrar(client)
    auth_service = _auth_service_da_rota()

    quebrar = limite_login.MAX_ERROS

    def login_instavel(_db, _dados):
        nonlocal quebrar
        if quebrar:
            quebrar -= 1
            raise RuntimeError("falha interna de teste")
        raise ValueError("E-mail ou senha incorretos.")

    monkeypatch.setattr(auth_service, "login", login_instavel)

    for _ in range(limite_login.MAX_ERROS):
        with pytest.raises(RuntimeError, match="falha interna de teste"):
            _login(client, senha=SENHA_ERRADA)

    resposta = _login(client, senha=SENHA_ERRADA)
    assert resposta.status_code == 401, resposta.text


def test_chave_e_sha256_do_email_normalizado():
    from services import limite_login

    limite_login.limpar()
    try:
        limite_login.registrar_erro(" Joao@EXAMPLE.COM ")
        esperado = hashlib.sha256("joao@example.com".encode("utf-8")).hexdigest()
        assert list(limite_login._tentativas) == [esperado]
    finally:
        limite_login.limpar()


def test_espera_cobre_erros_contados_antes_do_bloqueio(monkeypatch):
    from services import limite_login

    relogio = _Relogio()
    monkeypatch.setattr(limite_login, "_agora", lambda: relogio.agora)
    limite_login.limpar()
    try:
        limite_login.registrar_erro("corrida@example.com")
        relogio.avancar(10)
        for _ in range(limite_login.MAX_ERROS):
            limite_login.registrar_erro("corrida@example.com")

        assert limite_login.espera_bloqueio("corrida@example.com") == 15 * 60
        relogio.avancar(15 * 60 - 10)
        assert limite_login.espera_bloqueio("corrida@example.com") == 10
        relogio.avancar(10)
        assert limite_login.espera_bloqueio("corrida@example.com") is None
    finally:
        limite_login.limpar()


def test_descarta_as_chaves_menos_recentemente_usadas_no_teto(monkeypatch):
    from services import limite_login

    monkeypatch.setattr(limite_login, "MAX_CHAVES", 3)
    relogio = _Relogio()
    monkeypatch.setattr(limite_login, "_agora", lambda: relogio.agora)
    limite_login.limpar()
    try:
        for _ in range(limite_login.MAX_ERROS):
            limite_login.registrar_erro("antigo@example.com")
        assert limite_login.espera_bloqueio("antigo@example.com") is not None

        for indice, email in enumerate(
            ("b@example.com", "c@example.com", "d@example.com")
        ):
            limite_login.registrar_erro(email)
            relogio.avancar(indice + 1)

        assert limite_login.espera_bloqueio("antigo@example.com") is None
    finally:
        limite_login.limpar()


def test_conta_atacada_que_tenta_no_meio_nao_e_expulsa_por_emails_novos(monkeypatch):
    from services import limite_login

    monkeypatch.setattr(limite_login, "MAX_CHAVES", 3)
    relogio = _Relogio()
    monkeypatch.setattr(limite_login, "_agora", lambda: relogio.agora)
    limite_login.limpar()
    try:
        atacada = "atacada@example.com"
        for _ in range(limite_login.MAX_ERROS):
            assert limite_login.reservar_tentativa(atacada) is None
        assert limite_login.reservar_tentativa(atacada) is not None

        assert limite_login.reservar_tentativa("enche-um@example.com") is None
        assert limite_login.reservar_tentativa(atacada) is not None
        assert limite_login.reservar_tentativa("enche-dois@example.com") is None
        assert limite_login.reservar_tentativa("enche-tres@example.com") is None

        assert limite_login.reservar_tentativa(atacada) is not None
    finally:
        limite_login.limpar()
