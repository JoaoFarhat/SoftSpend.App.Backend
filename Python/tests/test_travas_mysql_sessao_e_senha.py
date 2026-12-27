"""Corridas de redefinição de senha, refresh e logout num MySQL de verdade.

Na redefinição, a contagem atômica das tentativas e o uso único do código só
existem de verdade com o InnoDB pondo os pedidos lado a lado. Nas sessões,
os casos conferem a rotação do refresh token com dois pedidos realmente
simultâneos.
"""

import sys
import threading
import uuid
import time

import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from mysql_teste import (
    ESPERA_BARREIRA,
    SEGURA_TRAVA,
    _Api,
    _ao_mesmo_tempo,
    _em_paralelo,
    _usuario_com_senha,
    api,  # noqa: F401 (fixture)
    mysql,  # noqa: F401 (fixture)
)


# ---------------------------------------------------- esqueci minha senha


def _pedir_codigo(api: _Api, user_id: str, email: str, monkeypatch) -> str:
    from services import email_service

    monkeypatch.setenv("EMAIL_REMETENTE", "SoftSpend <nao-responda@softspend.com.br>")
    enviados = []
    monkeypatch.setattr(
        email_service,
        "enviar_codigo_redefinicao",
        lambda para, nome, codigo, minutos: enviados.append(
            (para, nome, codigo, minutos)
        ),
    )

    resposta = api.como(user_id).post("/auth/senha/esqueci", json={"email": email})
    assert resposta.status_code == 202, resposta.text
    assert len(enviados) == 1
    assert enviados[0][0] == email
    return enviados[0][2]


def _tentativas_do_codigo(api: _Api, user_id: str) -> int | None:
    with api.engine.connect() as conexao:
        return conexao.execute(
            text(
                "SELECT tentativas FROM codigos_redefinicao_senha "
                "WHERE user_id = :id"
            ),
            {"id": user_id},
        ).scalar()


def _redefinir(api: _Api, user_id: str, email: str, codigo: str, senha: str):
    return api.como(user_id).post(
        "/auth/senha/redefinir",
        json={"email": email, "codigo": codigo, "nova_senha": senha},
    )


def _barreira_em(monkeypatch, modulo, nome: str, total: int):
    """Alinha as `total` primeiras chamadas da função e deixa as demais passar."""
    original = getattr(modulo, nome)
    barreira = threading.Barrier(total, timeout=ESPERA_BARREIRA)
    trava = threading.Lock()
    chamadas = [0]

    def com_barreira(*args, **kwargs):
        with trava:
            chamadas[0] += 1
            segurar = chamadas[0] <= total
        if segurar:
            barreira.wait()
        return original(*args, **kwargs)

    monkeypatch.setattr(modulo, nome, com_barreira)
    return barreira, chamadas


# ---------------------------------------------------- sessões e refresh token
#
# `_Barreira` alinha as travas da viagem; aqui a trava que importa é a da
# linha do refresh token, tanto no refresh quanto no logout. A forma é a
# mesma: os dois pedidos esperam um pelo outro logo antes da trava, quem a
# pega primeiro a segura um instante e o outro fica de fato esperando na
# fila do InnoDB.


class _BarreiraAuth:
    """Alinha a primeira trava da linha do refresh token de cada pedido.

    Tanto o refresh quanto o logout começam por
    `buscar_refresh_token_por_hash(..., para_update=True)`. A barreira fica
    só nessa chamada: as duas primeiras esperam uma pela outra e quem pega a
    trava a segura um instante. Chamadas sem trava, ou uma segunda chamada do
    mesmo pedido, passam direto.

    `primeiro` é "refresh" ou "logout": esse pedido executa a trava antes; o
    outro só chama a dele quando o primeiro já está com a trava. Sem
    `primeiro` (dois refreshes), os dois saem juntos da barreira e quem o
    InnoDB escolher segura a linha por um instante.

    A operação não aparece nos argumentos do repositório. Para não embrulhar
    `refresh_access_token`/`logout` só para marcá-la, ela é lida da pilha de
    chamada: `_rotacionar` é o refresh e `logout` é o logout. Se esse caminho
    mudar, a chamada passa direto e o caso falha em `chegaram`, deixando
    claro que a corrida não foi montada.
    """

    def __init__(self, monkeypatch, primeiro: str | None = None):
        from repositories import auth_repository

        self.barreira = threading.Barrier(2, timeout=ESPERA_BARREIRA)
        self.primeiro = primeiro
        self._primeiro_travou = threading.Event()
        self._lock = threading.Lock()
        self._restantes = 0
        self.chegaram = 0
        entrou = object()

        original_buscar = auth_repository.buscar_refresh_token_por_hash

        def buscar_refresh_token_por_hash(db, token_hash, para_update=False):
            if not para_update or db.info.get(entrou):
                return original_buscar(db, token_hash, para_update=para_update)
            operacao = {
                "_rotacionar": "refresh",
                "logout": "logout",
            }.get(sys._getframe(1).f_code.co_name)
            if operacao is None:
                return original_buscar(db, token_hash, para_update=True)
            db.info[entrou] = True
            return self._na_vez(
                lambda: original_buscar(db, token_hash, para_update=True),
                operacao,
            )

        monkeypatch.setattr(
            auth_repository,
            "buscar_refresh_token_por_hash",
            buscar_refresh_token_por_hash,
        )

    def ligar(self):
        with self._lock:
            self._restantes = 2

    def _na_vez(self, travar, quem):
        with self._lock:
            segurar = self._restantes > 0
            if segurar:
                self._restantes -= 1
                self.chegaram += 1
        if not segurar:
            return travar()
        try:
            self.barreira.wait()
        except threading.BrokenBarrierError:
            pass
        if self.primeiro is not None and quem != self.primeiro:
            # O pedido daqui fica atrás até o primeiro estar com a trava.
            self._primeiro_travou.wait(ESPERA_BARREIRA)
        resultado = travar()
        if quem == self.primeiro:
            self._primeiro_travou.set()
        time.sleep(SEGURA_TRAVA)
        return resultado


def _login_de_verdade(api: _Api, user_id: str, email: str, senha: str) -> dict:
    resposta = api.como(user_id).post(
        "/auth/login", json={"email": email, "senha": senha}
    )
    assert resposta.status_code == 200, resposta.text
    return resposta.json()


def _refresh(api: _Api, user_id: str, refresh_token: str):
    return api.como(user_id).post(
        "/auth/refresh", json={"refresh_token": refresh_token}
    )


def _logout(api: _Api, user_id: str, refresh_token: str):
    return api.como(user_id).post(
        "/auth/logout", json={"refresh_token": refresh_token}
    )


def _linhas_refresh_tokens(api: _Api, user_id: str) -> list[dict]:
    with api.engine.connect() as conexao:
        return list(
            conexao.execute(
                text(
                    "SELECT token_hash, session_id, revoked_at, expires_at "
                    "FROM refresh_tokens WHERE user_id = :id"
                ),
                {"id": user_id},
            ).mappings()
        )


def _hash_refresh(refresh_token: str) -> str:
    from services import auth_service

    return auth_service._hash_token(refresh_token)


def _sessao_esta_ativa(api: _Api, session_id: str, user_id: str) -> bool:
    from repositories import auth_repository

    sessao = sessionmaker(bind=api.engine)()
    try:
        return auth_repository.sessao_ativa(sessao, session_id, user_id)
    finally:
        sessao.close()


def test_vinte_tentativas_erradas_juntas_nao_passam_de_cinco(api, monkeypatch):
    """20 `POST /auth/senha/redefinir` errados ao mesmo tempo: só 5 contam.

    A barreira fica na entrada de `_contar_tentativa`, depois de todos terem
    lido o código e antes do UPDATE `tentativas < 5`: a rajada chega de fato
    junta à trava do InnoDB. No fim a contagem vale 5 e nem o código certo
    entra mais.
    """
    from services import redefinicao_senha_service as srv

    user_id, email = _usuario_com_senha(api, "senha", "Senha123!")
    codigo = _pedir_codigo(api, user_id, email, monkeypatch)
    base = int(codigo)
    errados = [f"{(base + n) % 1_000_000:06d}" for n in range(1, 21)]
    barreira, chamadas = _barreira_em(
        monkeypatch, srv, "_contar_tentativa", len(errados)
    )

    respostas = _em_paralelo(
        [
            lambda errado=errado: _redefinir(
                api, user_id, email, errado, "Nova#Senha9"
            )
            for errado in errados
        ]
    )

    assert not barreira.broken, "algum pedido não chegou à contagem"
    assert chamadas[0] == len(errados)
    assert [resposta.status_code for resposta in respostas] == [400] * len(errados)
    for resposta in respostas:
        assert resposta.json()["error"] == "invalid_reset_code"
    assert _tentativas_do_codigo(api, user_id) == 5

    certo = _redefinir(api, user_id, email, codigo, "Nova#Senha9")
    assert certo.status_code == 400, certo.text
    assert certo.json()["error"] == "invalid_reset_code"
    assert _tentativas_do_codigo(api, user_id) == 5


def test_dois_pedidos_com_o_codigo_certo_ao_mesmo_tempo_so_um_troca(
    api, monkeypatch
):
    """Dois usos do código certo ao mesmo tempo: exatamente um troca a senha.

    A barreira fica na entrada de `_trocar_senha`, antes do `SELECT ... FOR
    UPDATE`: um pedido trava e apaga a linha; o outro, que já tinha conferido o
    mesmo código, relê com trava, não a acha mais e recebe o mesmo
    `invalid_reset_code` de um código já usado.
    """
    from services import redefinicao_senha_service as srv

    user_id, email = _usuario_com_senha(api, "senha", "Senha123!")
    codigo = _pedir_codigo(api, user_id, email, monkeypatch)
    senhas = ["Primeira#Senha9", "Segunda#Senha9"]
    barreira, chamadas = _barreira_em(monkeypatch, srv, "_trocar_senha", 2)

    respostas = _em_paralelo(
        [
            lambda senha=senha: _redefinir(api, user_id, email, codigo, senha)
            for senha in senhas
        ]
    )

    assert not barreira.broken, "algum pedido não chegou à troca da senha"
    assert chamadas[0] == 2
    assert sorted(resposta.status_code for resposta in respostas) == [204, 400], [
        resposta.text for resposta in respostas
    ]
    venceu = respostas[0].status_code == 204
    senha_vencedora = senhas[0] if venceu else senhas[1]
    recusada = respostas[1] if venceu else respostas[0]
    assert recusada.json()["error"] == "invalid_reset_code"
    assert _tentativas_do_codigo(api, user_id) is None

    login = api.como(user_id).post(
        "/auth/login", json={"email": email, "senha": senha_vencedora}
    )
    assert login.status_code == 200, login.text


def test_dois_refresh_com_o_mesmo_token_dentro_da_janela(api, monkeypatch):
    """Dois `/auth/refresh` com o mesmo token: os dois entram na janela.

    Um pedido trava a linha e rotaciona; o outro espera no InnoDB, relê o
    `revoked_at` recém-gravado e cai na janela de tolerância. Os dois pares
    novos ficam na mesma sessão e só o token reapresentado fica revogado.
    """
    monkeypatch.delenv("REFRESH_REUSE_GRACE_SECONDS", raising=False)
    user_id, email = _usuario_com_senha(api, "refresh", "Senha123!")
    sessao = _login_de_verdade(api, user_id, email, "Senha123!")
    barreira = _BarreiraAuth(monkeypatch)

    primeiro, segundo = _ao_mesmo_tempo(
        barreira,
        lambda: _refresh(api, user_id, sessao["refresh_token"]),
        lambda: _refresh(api, user_id, sessao["refresh_token"]),
    )

    assert primeiro.status_code == 200, primeiro.text
    assert segundo.status_code == 200, segundo.text
    novos = [primeiro.json()["refresh_token"], segundo.json()["refresh_token"]]
    assert len(set(novos)) == 2
    assert sessao["refresh_token"] not in novos

    linhas = _linhas_refresh_tokens(api, user_id)
    por_hash = {linha["token_hash"]: linha for linha in linhas}
    hash_usado = _hash_refresh(sessao["refresh_token"])
    hashes_novos = [_hash_refresh(token) for token in novos]
    assert hash_usado in por_hash
    assert all(hash_novo in por_hash for hash_novo in hashes_novos)

    session_id = por_hash[hash_usado]["session_id"]
    assert {por_hash[hash_novo]["session_id"] for hash_novo in hashes_novos} == {
        session_id
    }
    assert _sessao_esta_ativa(api, session_id, user_id)
    revogados = [
        linha["token_hash"] for linha in linhas if linha["revoked_at"] is not None
    ]
    assert revogados == [hash_usado]


def test_dois_refresh_com_o_mesmo_token_sem_janela_revoga_tudo(api, monkeypatch):
    """Com a janela desligada, um refresh vence e o outro derruba a conta.

    A segunda apresentação do mesmo token é reuso fora da tolerância: exatamente
    um pedido recebe o par novo e o outro recebe 401, com todas as sessões da
    conta revogadas — inclusive uma segunda sessão aberta antes da corrida.
    """
    monkeypatch.setenv("REFRESH_REUSE_GRACE_SECONDS", "0")
    from services import auth_service

    # O segundo login tem de abrir outra sessão mesmo se a máquina/local de
    # desenvolvimento tiver a variável de revogar sessões antigas ligada.
    monkeypatch.setattr(
        auth_service, "REVOKE_OLD_REFRESH_TOKENS_ON_LOGIN", False
    )
    user_id, email = _usuario_com_senha(api, "refresh", "Senha123!")
    sessao = _login_de_verdade(api, user_id, email, "Senha123!")
    _login_de_verdade(api, user_id, email, "Senha123!")
    barreira = _BarreiraAuth(monkeypatch)

    respostas = _ao_mesmo_tempo(
        barreira,
        lambda: _refresh(api, user_id, sessao["refresh_token"]),
        lambda: _refresh(api, user_id, sessao["refresh_token"]),
    )

    assert sorted(resposta.status_code for resposta in respostas) == [200, 401], [
        resposta.text for resposta in respostas
    ]
    linhas = _linhas_refresh_tokens(api, user_id)
    # O login da sessão usada, o login da outra sessão e o refresh novo do
    # vencedor. O perdedor não grava par nenhum.
    assert len(linhas) == 3
    assert len({linha["session_id"] for linha in linhas}) == 2
    assert all(linha["revoked_at"] is not None for linha in linhas)
    for session_id in {linha["session_id"] for linha in linhas}:
        assert not _sessao_esta_ativa(api, session_id, user_id)


@pytest.mark.parametrize("primeiro", ["refresh", "logout"])
def test_logout_e_refresh_do_mesmo_token_ao_mesmo_tempo(
    api, monkeypatch, primeiro
):
    """`POST /auth/logout` correndo com `POST /auth/refresh` do mesmo token.

    Os dois começam pela mesma trava da linha do token. Quem chega depois
    espera o primeiro confirmar e relê o estado atual; só então o logout
    revoga a sessão. Em qualquer ordem, quando os dois terminam a sessão tem
    de estar morta — inclusive o refresh token novo emitido se o refresh
    venceu.

    Com o refresh primeiro, o token original é posto no UUID v4 máximo: no
    índice de `session_id`, qualquer UUID v4 novo entra no gap anterior ao
    original. Essa é uma ordenação possível em produção (os UUIDs são
    aleatórios) e foi a que expôs o deadlock; mantê-la recria a condição mais
    desfavorável se o logout voltar a disputar a sessão sem antes travar o
    token, em vez de depender do sorteio dos dois UUIDs.
    """
    monkeypatch.delenv("REFRESH_REUSE_GRACE_SECONDS", raising=False)
    user_id, email = _usuario_com_senha(api, "refresh", "Senha123!")
    sessao = _login_de_verdade(api, user_id, email, "Senha123!")
    if primeiro == "refresh":
        # Trocar o `id` deixa a entrada antiga marcada como apagada no índice
        # de `token_hash` até o purge do InnoDB. Com o mesmo hash, a busca
        # passaria por ela e travaria também o gap, um deadlock que a API nunca
        # tem (lá o `id` não muda). O hash novo tira a entrada do caminho.
        token_novo = f"refresh-{uuid.uuid4().hex}"
        with api.engine.begin() as conexao:
            atualizados = conexao.execute(
                text(
                    "UPDATE refresh_tokens "
                    "SET id = :id_alto, token_hash = :hash_novo "
                    "WHERE token_hash = :hash"
                ),
                {
                    "id_alto": "ffffffff-ffff-4fff-bfff-ffffffffffff",
                    "hash_novo": _hash_refresh(token_novo),
                    "hash": _hash_refresh(sessao["refresh_token"]),
                },
            ).rowcount
        assert atualizados == 1
        sessao["refresh_token"] = token_novo
    barreira = _BarreiraAuth(monkeypatch, primeiro=primeiro)

    refresh, logout = _ao_mesmo_tempo(
        barreira,
        lambda: _refresh(api, user_id, sessao["refresh_token"]),
        lambda: _logout(api, user_id, sessao["refresh_token"]),
    )

    assert logout.status_code == 204, logout.text
    if primeiro == "refresh":
        assert refresh.status_code == 200, refresh.text
    else:
        assert refresh.status_code == 401, refresh.text

    linhas = _linhas_refresh_tokens(api, user_id)
    por_hash = {linha["token_hash"]: linha for linha in linhas}
    hash_usado = _hash_refresh(sessao["refresh_token"])
    assert hash_usado in por_hash
    assert linhas
    assert all(linha["revoked_at"] is not None for linha in linhas)

    session_id = por_hash[hash_usado]["session_id"]
    assert not _sessao_esta_ativa(api, session_id, user_id)
    assert _refresh(api, user_id, sessao["refresh_token"]).status_code == 401
    if refresh.status_code == 200:
        assert (
            _refresh(api, user_id, refresh.json()["refresh_token"]).status_code
            == 401
        )
