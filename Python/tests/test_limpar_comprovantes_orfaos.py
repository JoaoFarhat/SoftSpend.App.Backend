"""Testes de `scripts/limpar_comprovantes_orfaos.py`.

O bucket é um S3 falso paginado e o banco é SQLite em `tmp_path`. As keys e o
id de usuário usados aqui são sentinelas: além de conferir a limpeza, os
testes garantem que nenhum deles aparece na saída do script.
"""

from datetime import datetime, timedelta, timezone

import pytest
from botocore.exceptions import ClientError
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from database import Base
from scripts import limpar_comprovantes_orfaos as limpar
from services import storage_service

AGORA = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
VELHO = AGORA - timedelta(hours=24, seconds=1)
NOVO = AGORA - timedelta(hours=23, minutes=59)
NO_LIMITE = AGORA - timedelta(hours=24)

USUARIO_SIGILO = "usuario-sigilo-nao-imprimir"
KEY_EM_USO = f"comprovantes/{USUARIO_SIGILO}/nota-em-uso-sigilosa.jpg"
KEY_ORFA_VELHA = f"comprovantes/{USUARIO_SIGILO}/nota-orfa-velha-sigilosa.jpg"
KEY_ORFA_NOVA = f"comprovantes/{USUARIO_SIGILO}/nota-orfa-nova-sigilosa.jpg"
KEY_ORFA_NO_LIMITE = f"comprovantes/{USUARIO_SIGILO}/nota-orfa-no-limite.jpg"
KEY_ORFA_91_DIAS = f"comprovantes/{USUARIO_SIGILO}/nota-orfa-91-dias.jpg"


def _objeto(tamanho: int, modificado: datetime) -> dict:
    return {"Size": tamanho, "LastModified": modificado}


class _PaginadorFalso:
    def __init__(self, cliente):
        self.cliente = cliente

    def paginate(self, Bucket, Prefix):
        self.cliente.chamadas_listagem.append((Bucket, Prefix))
        self.cliente.listagens_iniciadas += 1
        if self.cliente.erro_listagem is not None:
            raise self.cliente.erro_listagem
        if (
            self.cliente.erro_segunda_listagem is not None
            and self.cliente.listagens_iniciadas == 2
        ):
            raise self.cliente.erro_segunda_listagem

        itens = sorted(
            (key, objeto)
            for key, objeto in self.cliente.objetos.items()
            if key.startswith(Prefix)
        )
        for inicio in range(0, len(itens), self.cliente.tamanho_pagina):
            self.cliente.paginas_lidas += 1
            yield {
                "Contents": [
                    {
                        "Key": key,
                        "Size": objeto["Size"],
                        "LastModified": objeto["LastModified"],
                    }
                    for key, objeto in itens[inicio : inicio + self.cliente.tamanho_pagina]
                ]
            }


class _S3Falso:
    def __init__(
        self,
        objetos=None,
        erro_listagem=None,
        tamanho_pagina=1000,
        erro_delete=None,
        erro_por_objeto=False,
        erro_segunda_listagem=None,
    ):
        self.objetos = dict(objetos or {})
        self.erro_listagem = erro_listagem
        self.tamanho_pagina = tamanho_pagina
        self.erro_delete = erro_delete
        self.erro_por_objeto = erro_por_objeto
        self.erro_segunda_listagem = erro_segunda_listagem
        self.listagens_iniciadas = 0
        self.paginas_lidas = 0
        self.chamadas_listagem = []
        self.deletes = []

    def get_paginator(self, nome):
        assert nome == "list_objects_v2"
        return _PaginadorFalso(self)

    def delete_objects(self, Bucket, Delete):
        keys = [objeto["Key"] for objeto in Delete["Objects"]]
        self.deletes.append(keys)
        if self.erro_delete is not None:
            raise self.erro_delete
        com_erro = set()
        if self.erro_por_objeto and keys:
            com_erro = {keys[0]}
        for key in keys:
            if key not in com_erro:
                self.objetos.pop(key, None)
        if com_erro:
            return {
                "Errors": [
                    {"Key": key, "Code": "AccessDenied", "Message": "x"}
                    for key in com_erro
                ]
            }
        return {}


@pytest.fixture
def sessao(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/limpeza.db")
    Base.metadata.create_all(engine)
    session = Session(engine)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _gravar_comprovante_em_uso(sessao, key: str) -> None:
    sessao.execute(
        text("INSERT INTO gastos_dia (comprovante_key) VALUES (:key)"),
        {"key": key},
    )
    sessao.commit()


def _configurar_storage(monkeypatch, falso: _S3Falso, bucket="bucket-teste") -> None:
    monkeypatch.setattr(storage_service, "S3_BUCKET", bucket)
    monkeypatch.setattr(storage_service, "_client", falso if bucket else None)


def _rodar(sessao, argv=()) -> int:
    return limpar.main(list(argv), sessao=sessao, agora=AGORA)


def _objetos_basicos() -> dict:
    return {
        KEY_EM_USO: _objeto(100, VELHO),
        storage_service.thumb_key(KEY_EM_USO): _objeto(40, VELHO),
        KEY_ORFA_VELHA: _objeto(300, VELHO),
        KEY_ORFA_NOVA: _objeto(500, NOVO),
        KEY_ORFA_NO_LIMITE: _objeto(700, NO_LIMITE),
    }


def _sem_sigilo_na_saida(saida: str) -> None:
    for sigilo in (
        KEY_EM_USO,
        storage_service.thumb_key(KEY_EM_USO),
        KEY_ORFA_VELHA,
        KEY_ORFA_NOVA,
        KEY_ORFA_NO_LIMITE,
        KEY_ORFA_91_DIAS,
        USUARIO_SIGILO,
        "comprovantes/",
    ):
        assert sigilo not in saida


def test_sem_apagar_so_conta_orfa_velha_e_preserva_todos_os_objetos(
    sessao, monkeypatch, capsys
):
    falso = _S3Falso(_objetos_basicos())
    _configurar_storage(monkeypatch, falso)
    _gravar_comprovante_em_uso(sessao, KEY_EM_USO)

    assert _rodar(sessao) == 0

    assert set(falso.objetos) == set(_objetos_basicos())
    assert falso.deletes == []
    capturado = capsys.readouterr()
    assert capturado.err == ""
    assert capturado.out.splitlines() == [
        "objetos_lidos=5",
        "comprovantes_em_uso=1",
        "orfas=1",
        "bytes_orfas=300",
        "orfas_ate_30_dias=1",
        "orfas_31_a_90_dias=0",
        "orfas_mais_de_90_dias=0",
        "orfas_mais_nova_dias=1",
    ]
    _sem_sigilo_na_saida(capturado.out)


def test_faixas_de_idade_respeitam_os_limites_de_30_e_90_dias(
    sessao, monkeypatch, capsys
):
    falso = _S3Falso(
        {
            KEY_ORFA_VELHA: _objeto(1, AGORA - timedelta(days=30)),
            KEY_ORFA_NOVA: _objeto(1, AGORA - timedelta(days=31)),
            KEY_ORFA_NO_LIMITE: _objeto(1, AGORA - timedelta(days=90)),
            KEY_ORFA_91_DIAS: _objeto(1, AGORA - timedelta(days=91)),
        }
    )
    _configurar_storage(monkeypatch, falso)

    assert _rodar(sessao) == 0

    capturado = capsys.readouterr()
    assert capturado.err == ""
    assert capturado.out.splitlines() == [
        "objetos_lidos=4",
        "comprovantes_em_uso=0",
        "orfas=4",
        "bytes_orfas=4",
        "orfas_ate_30_dias=1",
        "orfas_31_a_90_dias=2",
        "orfas_mais_de_90_dias=1",
        "orfas_mais_nova_dias=30",
    ]
    _sem_sigilo_na_saida(capturado.out)


def test_orfa_mais_nova_dias_eh_a_idade_em_dias_inteiros(
    sessao, monkeypatch, capsys
):
    falso = _S3Falso(
        {
            KEY_ORFA_VELHA: _objeto(1, AGORA - timedelta(days=2, hours=23)),
            KEY_ORFA_NOVA: _objeto(1, AGORA - timedelta(days=10, hours=1)),
            KEY_ORFA_NO_LIMITE: _objeto(1, AGORA - timedelta(days=100)),
        }
    )
    _configurar_storage(monkeypatch, falso)

    assert _rodar(sessao) == 0

    saida = capsys.readouterr().out
    assert "orfas=3" in saida
    assert "orfas_ate_30_dias=2" in saida
    assert "orfas_31_a_90_dias=0" in saida
    assert "orfas_mais_de_90_dias=1" in saida
    assert "orfas_mais_nova_dias=2" in saida
    _sem_sigilo_na_saida(saida)


def test_sem_orfas_imprime_zero_nas_faixas_e_traco_na_mais_nova(
    sessao, monkeypatch, capsys
):
    falso = _S3Falso(
        {
            KEY_ORFA_NOVA: _objeto(500, NOVO),
            KEY_ORFA_NO_LIMITE: _objeto(700, NO_LIMITE),
        }
    )
    _configurar_storage(monkeypatch, falso)

    assert _rodar(sessao) == 0

    capturado = capsys.readouterr()
    assert capturado.err == ""
    assert capturado.out.splitlines() == [
        "objetos_lidos=2",
        "comprovantes_em_uso=0",
        "orfas=0",
        "bytes_orfas=0",
        "orfas_ate_30_dias=0",
        "orfas_31_a_90_dias=0",
        "orfas_mais_de_90_dias=0",
        "orfas_mais_nova_dias=-",
    ]
    _sem_sigilo_na_saida(capturado.out)


def test_com_apagar_remove_so_orfa_velha_e_preserva_uso_miniatura_e_recentes(
    sessao, monkeypatch, capsys
):
    falso = _S3Falso(_objetos_basicos())
    _configurar_storage(monkeypatch, falso)
    _gravar_comprovante_em_uso(sessao, KEY_EM_USO)

    assert _rodar(sessao, ["--apagar"]) == 0

    assert KEY_ORFA_VELHA not in falso.objetos
    assert KEY_EM_USO in falso.objetos
    assert storage_service.thumb_key(KEY_EM_USO) in falso.objetos
    assert KEY_ORFA_NOVA in falso.objetos
    assert KEY_ORFA_NO_LIMITE in falso.objetos

    removidas = {key for lote in falso.deletes for key in lote}
    assert KEY_ORFA_VELHA in removidas
    assert KEY_EM_USO not in removidas
    assert storage_service.thumb_key(KEY_EM_USO) not in removidas
    assert KEY_ORFA_NOVA not in removidas
    assert KEY_ORFA_NO_LIMITE not in removidas

    capturado = capsys.readouterr()
    assert "remocao_solicitada=1" in capturado.out
    _sem_sigilo_na_saida(capturado.out)


def test_mais_de_mil_objetos_sao_lidos_em_duas_paginas(sessao, monkeypatch, capsys):
    objetos = {
        f"comprovantes/outro-usuario/orfa-{i:04d}.jpg": _objeto(1, VELHO)
        for i in range(1001)
    }
    falso = _S3Falso(objetos)
    _configurar_storage(monkeypatch, falso)

    assert _rodar(sessao) == 0

    assert falso.paginas_lidas == 2
    assert falso.chamadas_listagem == [("bucket-teste", "comprovantes/")]
    saida = capsys.readouterr().out
    assert "objetos_lidos=1001" in saida
    assert "orfas=1001" in saida
    assert "bytes_orfas=1001" in saida
    assert "outro-usuario" not in saida
    assert "comprovantes/" not in saida


@pytest.mark.parametrize("modo_erro", ["client_error", "runtime_error"])
def test_erro_do_s3_sai_1_sem_repetir_a_mensagem_do_erro(
    sessao, monkeypatch, capsys, modo_erro
):
    if modo_erro == "client_error":
        erro = ClientError(
            {
                "Error": {
                    "Code": "AccessDenied",
                    "Message": f"sem acesso por causa de {KEY_ORFA_VELHA}",
                }
            },
            "ListObjectsV2",
        )
    else:
        erro = RuntimeError(f"S3 fora do ar perto de {KEY_ORFA_VELHA}")
    falso = _S3Falso(_objetos_basicos(), erro_listagem=erro)
    _configurar_storage(monkeypatch, falso)

    assert _rodar(sessao, ["--apagar"]) == 1

    assert falso.deletes == []
    capturado = capsys.readouterr()
    assert capturado.out == ""
    assert "Falha ao consultar o armazenamento" in capturado.err
    assert "nada foi apagado" in capturado.err
    _sem_sigilo_na_saida(capturado.err)
    assert "sem acesso por causa" not in capturado.err
    assert "S3 fora do ar" not in capturado.err


def test_sem_s3_bucket_sai_2_antes_de_listar(sessao, monkeypatch, capsys):
    falso = _S3Falso(_objetos_basicos())
    _configurar_storage(monkeypatch, falso, bucket=None)

    assert _rodar(sessao, ["--apagar"]) == 2

    assert falso.chamadas_listagem == []
    assert falso.deletes == []
    capturado = capsys.readouterr()
    assert capturado.out == ""
    assert "S3_BUCKET não configurado" in capturado.err
    _sem_sigilo_na_saida(capturado.err)


def test_com_apagar_remove_miniatura_orfa_e_o_par_de_um_original_orfao(
    sessao, monkeypatch, capsys
):
    original = f"comprovantes/{USUARIO_SIGILO}/par-orfao.pdf"
    miniatura = storage_service.thumb_key(original)
    miniatura_solto = f"comprovantes/{USUARIO_SIGILO}/sobrou-so-esta-thumb.jpg"
    falso = _S3Falso(
        {
            original: _objeto(900, VELHO),
            miniatura: _objeto(200, VELHO),
            miniatura_solto: _objeto(100, VELHO),
        }
    )
    _configurar_storage(monkeypatch, falso)

    assert _rodar(sessao, ["--apagar"]) == 0

    assert falso.objetos == {}
    capturado = capsys.readouterr()
    assert "orfas=3" in capturado.out
    assert "bytes_orfas=1200" in capturado.out
    _sem_sigilo_na_saida(capturado.out)


def test_remocao_de_muitas_orfas_respeita_lotes_de_mil_objetos(
    sessao, monkeypatch, capsys
):
    objetos = {
        f"comprovantes/lote/orfa-{i:04d}.jpg": _objeto(1, VELHO)
        for i in range(501)
    }
    falso = _S3Falso(objetos)
    _configurar_storage(monkeypatch, falso)

    assert _rodar(sessao, ["--apagar"]) == 0

    assert [len(lote) for lote in falso.deletes] == [1000, 2]
    assert falso.objetos == {}
    capsys.readouterr()


def test_excecao_do_s3_na_remocao_sai_1_sem_vazar_key(sessao, monkeypatch, capsys):
    erro = RuntimeError(f"delete falhou perto de {KEY_ORFA_VELHA}")
    falso = _S3Falso({KEY_ORFA_VELHA: _objeto(300, VELHO)}, erro_delete=erro)
    _configurar_storage(monkeypatch, falso)

    assert _rodar(sessao, ["--apagar"]) == 1

    assert KEY_ORFA_VELHA in falso.objetos
    capturado = capsys.readouterr()
    assert capturado.out == ""
    assert "Falha do armazenamento ao remover" in capturado.err
    assert "a limpeza ficou parcial" in capturado.err
    _sem_sigilo_na_saida(capturado.err)
    assert "delete falhou perto" not in capturado.err


def test_erro_por_objeto_do_s3_na_remocao_sai_1(sessao, monkeypatch, capsys):
    falso = _S3Falso(
        {KEY_ORFA_VELHA: _objeto(300, VELHO)},
        erro_por_objeto=True,
    )
    _configurar_storage(monkeypatch, falso)

    assert _rodar(sessao, ["--apagar"]) == 1

    assert KEY_ORFA_VELHA in falso.objetos
    capturado = capsys.readouterr()
    assert capturado.out == ""
    assert "Falha do armazenamento ao remover" in capturado.err
    _sem_sigilo_na_saida(capturado.err)


def test_falha_na_conferencia_depois_da_remocao_sai_1(sessao, monkeypatch, capsys):
    erro = RuntimeError(f"listagem falhou perto de {KEY_ORFA_VELHA}")
    falso = _S3Falso(
        {KEY_ORFA_VELHA: _objeto(300, VELHO)},
        erro_segunda_listagem=erro,
    )
    _configurar_storage(monkeypatch, falso)

    assert _rodar(sessao, ["--apagar"]) == 1

    assert KEY_ORFA_VELHA not in falso.objetos
    capturado = capsys.readouterr()
    assert capturado.out == ""
    assert "Falha ao conferir a remoção" in capturado.err
    assert "a limpeza pode ter ficado parcial" in capturado.err
    _sem_sigilo_na_saida(capturado.err)
    assert "listagem falhou perto" not in capturado.err


def test_banco_sem_comprovantes_avisa_antes_de_apagar_sem_bloquear(
    sessao, monkeypatch, capsys
):
    falso = _S3Falso({KEY_ORFA_VELHA: _objeto(300, VELHO)})
    _configurar_storage(monkeypatch, falso)

    assert _rodar(sessao, ["--apagar"]) == 0

    capturado = capsys.readouterr()
    assert "nenhum comprovante em uso no banco" in capturado.err
    assert "antes de apagar" in capturado.err
    assert "comprovantes_em_uso=0" in capturado.out
    assert "orfas=1" in capturado.out
    _sem_sigilo_na_saida(capturado.err)


def test_contagem_com_banco_vazio_nao_imprime_aviso(sessao, monkeypatch, capsys):
    falso = _S3Falso({KEY_ORFA_VELHA: _objeto(300, VELHO)})
    _configurar_storage(monkeypatch, falso)

    assert _rodar(sessao) == 0

    assert "nenhum comprovante em uso no banco" not in capsys.readouterr().err


def test_banco_com_comprovantes_nao_imprime_aviso(sessao, monkeypatch, capsys):
    falso = _S3Falso(_objetos_basicos())
    _configurar_storage(monkeypatch, falso)
    _gravar_comprovante_em_uso(sessao, KEY_EM_USO)

    assert _rodar(sessao) == 0

    assert "nenhum comprovante em uso no banco" not in capsys.readouterr().err


def test_aviso_de_banco_errado_ou_vazio_aparece_no_help():
    ajuda = limpar._parser().format_help()

    assert "banco estiver errado ou vazio" in ajuda
    assert "Rode primeiro sem --apagar" in ajuda
