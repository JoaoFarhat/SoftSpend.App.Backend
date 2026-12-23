"""Pacote ZIP do export (`GET /ciclos/{id}/export?formato=zip`).

Regras em `docs/pacote-zip.md`. O bucket e trocado por um cliente S3 falso
(`_S3Falso`) no `storage_service._client`, entao o caminho real do
`baixar_original` roda sem rede. A pasta dos temporarios vai para o
`tmp_path` de cada teste, para conferir que nada sobra nela.

Mesmo padrao de `test_export.py`: SQLite em `tmp_path` e `dependency_overrides`
para `get_db` e `get_current_user_id`.
"""

import csv
import importlib
import importlib.util
import io
import os
import re
import sys
import tracemalloc
import zipfile
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

USER_A = "user-a"
USER_B = "user-b"

NOME_SEGURO = re.compile(r"^comprovantes/\d{3}_(\d{4}-\d{2}-\d{2}|sem-data)_[a-z0-9-]{1,60}\.(jpg|pdf)$")


def _miniatura_jpeg() -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (20, 30), "white").save(buffer, format="JPEG")
    return buffer.getvalue()


def _miniatura_jpeg_grande() -> bytes:
    """JPEG valido acima de 1 MiB, para o PDF passar da folga de 1 MiB."""
    import random

    from PIL import Image

    aleatorio = random.Random(123)
    imagem = Image.frombytes("RGB", (1000, 1000), aleatorio.randbytes(1000 * 1000 * 3))
    buffer = io.BytesIO()
    imagem.save(buffer, format="JPEG", quality=100)
    return buffer.getvalue()


class _CorpoFalso:
    """Corpo do `get_object` que gera os bytes sob demanda (nada guardado)."""

    def __init__(self, tamanho: int, conteudo: bytes | None = None):
        self._conteudo = io.BytesIO(conteudo) if conteudo is not None else None
        self._restante = tamanho

    def read(self, n: int = -1) -> bytes:
        if self._conteudo is not None:
            return self._conteudo.read(n)
        if self._restante <= 0:
            return b""
        quantos = self._restante if n is None or n < 0 else min(n, self._restante)
        self._restante -= quantos
        return b"N" * quantos

    def close(self):
        pass


class _S3Falso:
    def __init__(self):
        from services import storage_service

        self._thumb_key = storage_service.thumb_key
        self.conteudos: dict[str, bytes] = {}
        self.tamanhos: dict[str, int] = {}
        self.miniatura = _miniatura_jpeg()
        self.pedidos: list[str] = []
        self.gravados: list[str] = []

    def _existe(self, key: str) -> bool:
        return key in self.conteudos or key in self.tamanhos

    def get_object(self, Bucket, Key):
        self.pedidos.append(Key)
        if any(self._thumb_key(k) == Key for k in (*self.conteudos, *self.tamanhos)):
            return {"Body": io.BytesIO(self.miniatura), "ContentLength": len(self.miniatura)}
        if Key in self.conteudos:
            dados = self.conteudos[Key]
            return {"Body": _CorpoFalso(len(dados), dados), "ContentLength": len(dados)}
        if Key in self.tamanhos:
            return {"Body": _CorpoFalso(self.tamanhos[Key]), "ContentLength": self.tamanhos[Key]}
        raise RuntimeError("NoSuchKey")

    def generate_presigned_url(self, operacao, Params, ExpiresIn):
        return f"https://bucket.example/{Params['Key']}?X-Amz-A=1&X-Amz-B=2"

    def put_object(self, **kwargs):
        # Backfill de miniatura: o teste nunca deve gravar nada no bucket.
        self.gravados.append(kwargs.get("Key"))


class _Ambiente:
    def __init__(self, app, session, s3, pasta):
        self.app = app
        self.session = session
        self.s3 = s3
        self.pasta = pasta

    def como(self, user_id: str, **kwargs) -> TestClient:
        from dependencies import get_current_user_id

        self.app.dependency_overrides[get_current_user_id] = lambda: user_id
        return TestClient(self.app, **kwargs)

    def sobras(self) -> list[str]:
        return os.listdir(self.pasta) if os.path.isdir(self.pasta) else []

    def viagem(self, dias, titulo="Viagem", user_id=USER_A):
        """`dias`: lista de (date, [(titulo, key ou None), ...]). Devolve o id."""
        import models
        from enums.categoria_enum import Categoria

        ciclo = models.Ciclo(
            titulo=titulo,
            periodo="08/12/2026 a 10/12/2026",
            valor_total=Decimal("700.00"),
            gasto_total=Decimal("0.00"),
            diaria=Decimal("100.00"),
            id_usuario=user_id,
        )
        for dia_calendario, gastos in dias:
            dia = models.Dia(
                data=datetime(
                    dia_calendario.year, dia_calendario.month, dia_calendario.day, 3, tzinfo=timezone.utc
                ),
                data_dia=dia_calendario,
                saldo=Decimal("90.00"),
                ciclo=ciclo,
            )
            for titulo_gasto, key in gastos:
                models.Gasto(
                    titulo=titulo_gasto,
                    valor=Decimal("10.00"),
                    categoria=Categoria.ALIMENTACAO,
                    comprovante_key=key,
                    dia=dia,
                )
                ciclo.gasto_total += Decimal("10.00")
        # So agora: no SQLAlchemy 2.x o backref nao leva dia/gasto para a sessao;
        # o cascade parte do ciclo (ciclo.dias -> dia.gastos) ja com tudo ligado.
        self.session.add(ciclo)
        self.session.commit()
        return ciclo.id


@pytest.fixture
def ambiente(monkeypatch, tmp_path):
    from database import Base, get_db
    import limiter as limiter_module
    import models
    from services import export_service, storage_service

    monkeypatch.setenv("SECRET_KEY", "access-secret-com-pelo-menos-32-chars!!")
    monkeypatch.setenv("REFRESH_TOKEN_SECRET_KEY", "refresh-secret-com-pelo-menos-32-chars!")
    monkeypatch.delenv("OPEN_FINANCE_ENABLED", raising=False)
    monkeypatch.delenv("BILLING_ENFORCEMENT", raising=False)
    monkeypatch.delenv("ACESSO_LIBERADO_USUARIOS", raising=False)
    sys.modules.pop("main", None)
    app = importlib.import_module("main").app
    monkeypatch.setattr(limiter_module.limiter, "enabled", False)

    s3 = _S3Falso()
    pasta = str(tmp_path / "pacotes")
    monkeypatch.setattr(storage_service, "_client", s3)
    monkeypatch.setattr(storage_service, "S3_BUCKET", "bucket-teste")
    monkeypatch.setattr(export_service, "ZIP_PASTA", pasta)

    engine = create_engine(f"sqlite:///{tmp_path}/export_zip.db")
    Base.metadata.create_all(engine)
    session = Session(engine)
    for user_id in (USER_A, USER_B):
        session.add(
            models.User(
                id=user_id,
                nome=user_id,
                username=user_id.replace("-", "_"),
                email=f"{user_id}@example.com",
                senha_hash="hash",
            )
        )
    session.commit()

    def override_db():
        yield session

    app.dependency_overrides[get_db] = override_db
    try:
        yield _Ambiente(app, session, s3, pasta)
    finally:
        app.dependency_overrides.clear()
        session.close()
        engine.dispose()


def _pedir_zip(client, ciclo_id):
    return client.get(f"/ciclos/{ciclo_id}/export", params={"formato": "zip"})


def _abrir(resposta) -> zipfile.ZipFile:
    return zipfile.ZipFile(io.BytesIO(resposta.content))


def _texto_pdf(conteudo: bytes) -> str:
    import pypdfium2 as pdfium
    from services.pdfium_seguro import trava_pdfium

    with trava_pdfium:
        documento = pdfium.PdfDocument(conteudo)
        try:
            return "".join(
                documento[i].get_textpage().get_text_bounded() for i in range(len(documento))
            )
        finally:
            documento.close()


def _sem_espacos(texto: str) -> str:
    # O nome do arquivo quebra linha na celula estreita; o pdfium marca o hifen
    # de fim de linha como \x02.
    return re.sub(r"\s+", "", texto.replace("\x02", "-"))


def _linhas_csv(conteudo: bytes) -> list[list[str]]:
    return list(csv.reader(io.StringIO(conteudo.decode("utf-8-sig")), delimiter=";"))


def _key(n: int, extensao: str = "jpg") -> str:
    return f"comprovantes/{USER_A}/{n}-abcdef123456.{extensao}"


# --- conteudo do pacote ------------------------------------------------------


def test_zip_tem_pdf_csv_e_uma_nota_por_gasto_com_o_numero_do_pdf(ambiente):
    s3 = ambiente.s3
    s3.conteudos[_key(1)] = b"nota-do-almoco"
    s3.conteudos[_key(3, "pdf")] = b"%PDF-nota-do-hotel"
    ciclo_id = ambiente.viagem([
        (date(2026, 12, 8), [("Almoço no aeroporto", _key(1)), ("Taxi", None)]),
        (date(2026, 12, 9), [("Hotel", _key(3, "pdf"))]),
    ])

    resposta = _pedir_zip(ambiente.como(USER_A), ciclo_id)

    assert resposta.status_code == 200, resposta.text
    assert resposta.headers["Content-Type"] == "application/zip"
    assert resposta.headers["X-Accel-Buffering"] == "no"
    assert resposta.headers["Content-Disposition"].endswith(".zip")
    assert int(resposta.headers["Content-Length"]) == len(resposta.content)

    with _abrir(resposta) as zf:
        assert zf.testzip() is None
        assert all(info.compress_type == zipfile.ZIP_STORED for info in zf.infolist())
        nomes = sorted(zf.namelist())
        assert nomes == [
            "comprovantes/001_2026-12-08_almoco-no-aeroporto.jpg",
            "comprovantes/003_2026-12-09_hotel.pdf",
            "relatorio.csv",
            "relatorio.pdf",
        ]
        assert zf.read("comprovantes/001_2026-12-08_almoco-no-aeroporto.jpg") == b"nota-do-almoco"
        assert zf.read("comprovantes/003_2026-12-09_hotel.pdf") == b"%PDF-nota-do-hotel"
        pdf = zf.read("relatorio.pdf")
        linhas = _linhas_csv(zf.read("relatorio.csv"))

    # O numero do arquivo e o da coluna "#": os gastos aparecem no PDF na ordem
    # 1, 2, 3 e o nome de cada nota esta na celula da propria linha (entre o
    # titulo dela e o titulo seguinte). Sem hifens na comparacao: a celula e
    # estreita e o ReportLab pode quebrar o nome em qualquer ponto.
    assert pdf.startswith(b"%PDF")
    texto = _sem_espacos(_texto_pdf(pdf)).replace("-", "")
    nome_1 = "comprovantes/001_20261208_almoconoaeroporto.jpg"
    nome_3 = "comprovantes/003_20261209_hotel.pdf"
    posicoes = [
        texto.index("noaeroporto"),  # "Almoço no aeroporto", sem depender do "ç"
        texto.index(nome_1),
        texto.index("Taxi"),
        texto.index("Hotel"),
        texto.index(nome_3),
    ]
    assert posicoes == sorted(posicoes), posicoes
    assert "X-Amz" not in texto  # nenhum link que vence

    cabecalho = next(linha for linha in linhas if linha[:1] == ["Data"])
    assert cabecalho[-1] == "Arquivo do comprovante"
    por_titulo = {linha[2]: linha for linha in linhas if len(linha) == len(cabecalho) and linha[0] != "Data"}
    assert por_titulo["Almoço no aeroporto"][-1] == "comprovantes/001_2026-12-08_almoco-no-aeroporto.jpg"
    assert por_titulo["Taxi"][-1] == ""
    assert por_titulo["Hotel"][-1] == "comprovantes/003_2026-12-09_hotel.pdf"

    # Nada sobra no disco e nada foi gravado no bucket.
    assert ambiente.sobras() == []
    assert s3.gravados == []


def test_viagem_sem_nenhuma_nota_sai_so_com_os_relatorios(ambiente):
    ciclo_id = ambiente.viagem([(date(2026, 12, 8), [("Café", None)])])

    resposta = _pedir_zip(ambiente.como(USER_A), ciclo_id)

    assert resposta.status_code == 200
    with _abrir(resposta) as zf:
        assert sorted(zf.namelist()) == ["relatorio.csv", "relatorio.pdf"]
    assert ambiente.sobras() == []


def test_zip_com_range_continua_200_com_o_arquivo_inteiro(ambiente):
    ciclo_id = ambiente.viagem([(date(2026, 12, 8), [("Café", None)])])

    resposta = ambiente.como(USER_A).get(
        f"/ciclos/{ciclo_id}/export",
        params={"formato": "zip"},
        headers={"Range": "bytes=0-9"},
    )

    assert resposta.status_code == 200
    assert "accept-ranges" not in resposta.headers
    assert len(resposta.content) == int(resposta.headers["Content-Length"])
    with _abrir(resposta) as zf:
        assert sorted(zf.namelist()) == ["relatorio.csv", "relatorio.pdf"]


def test_titulos_perigosos_viram_nomes_seguros(ambiente, tmp_path):
    titulos = ["../../x", "C:\\x", "CON", "", "a" * 300, "/etc/passwd", "..", "nul.txt"]
    for n, _ in enumerate(titulos, start=1):
        ambiente.s3.conteudos[_key(n)] = f"nota-{n}".encode()
    ciclo_id = ambiente.viagem(
        [(date(2026, 12, 8), [(titulo, _key(n)) for n, titulo in enumerate(titulos, start=1)])]
    )

    resposta = _pedir_zip(ambiente.como(USER_A), ciclo_id)

    assert resposta.status_code == 200
    destino = tmp_path / "extraido"
    with _abrir(resposta) as zf:
        notas = sorted(n for n in zf.namelist() if n.startswith("comprovantes"))
        zf.extractall(destino)

    assert len(notas) == len(titulos)
    for nome in notas:
        assert NOME_SEGURO.match(nome), nome
        assert ".." not in nome and "\\" not in nome and ":" not in nome
    assert notas[:5] == [
        "comprovantes/001_2026-12-08_x.jpg",
        "comprovantes/002_2026-12-08_c-x.jpg",
        "comprovantes/003_2026-12-08_con.jpg",
        "comprovantes/004_2026-12-08_gasto.jpg",
        "comprovantes/005_2026-12-08_" + "a" * 60 + ".jpg",
    ]

    raiz = (destino / "comprovantes").resolve()
    extraidos = [p for p in destino.rglob("*") if p.is_file()]
    assert len(extraidos) == len(titulos) + 2
    for caminho in extraidos:
        if caminho.name.startswith("relatorio."):
            assert caminho.parent.resolve() == destino.resolve()
        else:
            assert caminho.resolve().parent == raiz


def test_dois_gastos_de_mesmo_titulo_nao_colidem(ambiente):
    ambiente.s3.conteudos[_key(1)] = b"primeiro"
    ambiente.s3.conteudos[_key(2)] = b"segundo"
    ciclo_id = ambiente.viagem([(date(2026, 12, 8), [("Café", _key(1)), ("Café", _key(2))])])

    resposta = _pedir_zip(ambiente.como(USER_A), ciclo_id)

    assert resposta.status_code == 200
    with _abrir(resposta) as zf:
        assert zf.read("comprovantes/001_2026-12-08_cafe.jpg") == b"primeiro"
        assert zf.read("comprovantes/002_2026-12-08_cafe.jpg") == b"segundo"


def test_nota_ausente_gera_faltando_e_status_200(ambiente):
    ambiente.s3.conteudos[_key(1)] = b"existe"
    # _key(2) nao existe no bucket.
    ciclo_id = ambiente.viagem([
        (date(2026, 12, 8), [("Jantar", _key(1))]),
        (date(2026, 12, 9), [("Museu", _key(2))]),
    ])

    resposta = _pedir_zip(ambiente.como(USER_A), ciclo_id)

    assert resposta.status_code == 200
    with _abrir(resposta) as zf:
        nomes = zf.namelist()
        faltando = zf.read("FALTANDO.txt").decode("utf-8-sig")
        linhas = _linhas_csv(zf.read("relatorio.csv"))
        pdf = zf.read("relatorio.pdf")

    assert "comprovantes/001_2026-12-08_jantar.jpg" in nomes
    assert not any("museu" in nome for nome in nomes)
    assert "002  09/12/2026  Museu" in faltando
    assert "Jantar" not in faltando

    museu = next(linha for linha in linhas if len(linha) > 2 and linha[2] == "Museu")
    assert museu[-1] == "(indisponível)"
    assert "(indisponível)" in _texto_pdf(pdf)
    assert ambiente.sobras() == []


def test_key_de_outro_usuario_vira_faltando_sem_chamar_armazenamento(ambiente, caplog):
    import logging

    import models

    key_outro = f"comprovantes/{USER_B}/77-abcdef123456.jpg"
    ciclo_id = ambiente.viagem([(date(2026, 12, 8), [("Museu", key_outro)])])
    gasto = ambiente.session.query(models.Gasto).filter_by(titulo="Museu").one()

    with caplog.at_level(logging.WARNING, logger="services.export_service"):
        resposta = _pedir_zip(ambiente.como(USER_A), ciclo_id)

    assert resposta.status_code == 200
    with _abrir(resposta) as zf:
        assert not any(nome.startswith("comprovantes/") for nome in zf.namelist())
        assert "001  08/12/2026  Museu" in zf.read("FALTANDO.txt").decode("utf-8-sig")
        assert "(indisponível)" in _texto_pdf(zf.read("relatorio.pdf"))
        museu = next(
            linha for linha in _linhas_csv(zf.read("relatorio.csv"))
            if len(linha) > 2 and linha[2] == "Museu"
        )
        assert museu[-1] == "(indisponível)"

    assert ambiente.s3.pedidos == []
    avisos = [registro.getMessage() for registro in caplog.records if registro.name == "services.export_service"]
    assert avisos == [f"Comprovante fora da pasta do dono ignorado no gasto {gasto.id}"]
    assert ambiente.sobras() == []


def test_download_que_cai_no_meio_vira_nota_faltando(ambiente, monkeypatch):
    class _CorpoQueCai(_CorpoFalso):
        def read(self, n=-1):
            raise ConnectionError("caiu")

    s3 = ambiente.s3
    s3.conteudos[_key(1)] = b"x"
    original = s3.get_object

    def get_object(Bucket, Key):
        resposta = original(Bucket, Key)
        if Key == _key(1):
            resposta["Body"] = _CorpoQueCai(10)
        return resposta

    monkeypatch.setattr(s3, "get_object", get_object)
    ciclo_id = ambiente.viagem([(date(2026, 12, 8), [("Bar", _key(1))])])

    resposta = _pedir_zip(ambiente.como(USER_A), ciclo_id)

    assert resposta.status_code == 200
    with _abrir(resposta) as zf:
        assert "FALTANDO.txt" in zf.namelist()
        assert not any(n.startswith("comprovantes/") for n in zf.namelist())
    assert ambiente.sobras() == []


# --- tetos, dono, assinatura e limpeza ----------------------------------------


def test_tetos_padrao_sao_300_mb_e_400_notas():
    from services import export_service

    assert export_service.ZIP_MAX_BYTES == 300 * 1024 * 1024
    assert export_service.ZIP_MAX_NOTAS == 400
    assert export_service.ZIP_FOLGA_DISCO_BYTES == 100 * 1024 * 1024


def test_mais_de_400_notas_da_413_sem_baixar_nada(ambiente):
    gastos = [(f"Gasto {n}", _key(n)) for n in range(1, 402)]
    ciclo_id = ambiente.viagem([(date(2026, 12, 8), gastos)])

    resposta = _pedir_zip(ambiente.como(USER_A), ciclo_id)

    assert resposta.status_code == 413
    assert resposta.json()["error"] == "pacote_grande_demais"
    assert ambiente.s3.pedidos == []
    assert ambiente.sobras() == []


def test_acima_do_teto_de_bytes_da_413_e_o_temporario_some(ambiente, monkeypatch):
    from services import export_service

    monkeypatch.setattr(export_service, "ZIP_MAX_BYTES", 5000)
    monkeypatch.setattr(export_service, "ZIP_FOLGA_DISCO_BYTES", 0)
    ambiente.s3.tamanhos[_key(1)] = 3000
    ambiente.s3.tamanhos[_key(2)] = 3000
    ciclo_id = ambiente.viagem([(date(2026, 12, 8), [("A", _key(1)), ("B", _key(2))])])

    resposta = _pedir_zip(ambiente.como(USER_A), ciclo_id)

    assert resposta.status_code == 413
    assert resposta.json()["error"] == "pacote_grande_demais"
    assert ambiente.sobras() == []


def test_notas_de_299mb_mais_o_pdf_passam_do_teto(ambiente, monkeypatch):
    """A soma do teto e do relatorio, sem gravar 299 MB de verdade no teste."""
    from services import export_service, storage_service

    mb = 1024 * 1024
    keys = [_key(1), _key(2)]
    for key in keys:
        ambiente.s3.conteudos[key] = b"nota"
    ambiente.s3.miniatura = _miniatura_jpeg_grande()
    assert len(ambiente.s3.miniatura) > mb

    tamanhos = {keys[0]: 100 * mb, keys[1]: 199 * mb}
    assert sum(tamanhos.values()) == 299 * mb
    assert sum(tamanhos.values()) < export_service.ZIP_MAX_BYTES

    def baixar_grande(key, destino, limite_bytes=None):
        # O contrato de `baixar_original` devolve os bytes escritos; aqui o
        # tamanho grande e so simulado para o teste nao gravar 299 MB no disco.
        assert limite_bytes is not None and tamanhos[key] <= limite_bytes
        destino.write(b"x")
        return tamanhos[key]

    monkeypatch.setattr(storage_service, "baixar_original", baixar_grande)
    ciclo_id = ambiente.viagem([(date(2026, 12, 8), [("A", keys[0]), ("B", keys[1])])])

    resposta = _pedir_zip(ambiente.como(USER_A), ciclo_id)

    assert resposta.status_code == 413
    assert resposta.json()["error"] == "pacote_grande_demais"
    assert ambiente.sobras() == []


def test_disco_cheio_da_503_e_nao_deixa_temporario(ambiente, monkeypatch):
    from types import SimpleNamespace

    from services import export_service

    mb = 1024 * 1024
    livre = export_service.ZIP_MAX_BYTES + 99 * mb
    uso = SimpleNamespace(total=livre, used=0, free=livre)
    monkeypatch.setattr(export_service.shutil, "disk_usage", lambda caminho: uso)
    ciclo_id = ambiente.viagem([(date(2026, 12, 8), [("Café", None)])])

    resposta = _pedir_zip(ambiente.como(USER_A), ciclo_id)

    assert resposta.status_code == 503
    assert resposta.json()["error"] == "tente_de_novo"
    assert ambiente.sobras() == []
    assert export_service._vaga_pacote.acquire(timeout=0)
    export_service._vaga_pacote.release()


def test_baixar_original_para_no_limite_mesmo_sem_tamanho_declarado(ambiente, monkeypatch):
    from services import storage_service

    s3 = ambiente.s3
    s3.tamanhos[_key(1)] = 5 * 1024 * 1024
    original = s3.get_object

    def sem_tamanho(Bucket, Key):
        resposta = original(Bucket, Key)
        resposta.pop("ContentLength")
        return resposta

    monkeypatch.setattr(s3, "get_object", sem_tamanho)

    with pytest.raises(storage_service.LimiteExcedido):
        storage_service.baixar_original(_key(1), io.BytesIO(), limite_bytes=2 * 1024 * 1024)

    destino = io.BytesIO()
    assert storage_service.baixar_original(_key(1), destino) == 5 * 1024 * 1024
    assert storage_service.baixar_original("comprovantes/nao/existe.jpg", io.BytesIO()) is None


def test_ciclo_de_outro_usuario_da_404(ambiente):
    ambiente.s3.conteudos[_key(1)] = b"da-pessoa-a"
    ciclo_id = ambiente.viagem([(date(2026, 12, 8), [("Café", _key(1))])])

    resposta = _pedir_zip(ambiente.como(USER_B), ciclo_id)

    assert resposta.status_code == 404
    assert ambiente.s3.pedidos == []
    assert ambiente.sobras() == []


def test_sem_assinatura_da_403(ambiente, monkeypatch):
    ciclo_id = ambiente.viagem([(date(2026, 12, 8), [("Café", _key(1))])])
    monkeypatch.setenv("BILLING_ENFORCEMENT", "on")

    resposta = _pedir_zip(ambiente.como(USER_A), ciclo_id)

    assert resposta.status_code == 403
    assert resposta.json()["detail"] == "subscription_required"
    assert ambiente.s3.pedidos == []
    assert ambiente.sobras() == []


def test_sem_armazenamento_da_503(ambiente, monkeypatch):
    from services import storage_service

    ciclo_id = ambiente.viagem([(date(2026, 12, 8), [("Café", None)])])
    monkeypatch.setattr(storage_service, "_client", None)

    resposta = _pedir_zip(ambiente.como(USER_A), ciclo_id)

    assert resposta.status_code == 503


def test_segundo_pacote_ao_mesmo_tempo_espera_e_recebe_503(ambiente, monkeypatch):
    from services import export_service

    monkeypatch.setattr(export_service, "ZIP_ESPERA_VAGA_SEGUNDOS", 0.05)
    ciclo_id = ambiente.viagem([(date(2026, 12, 8), [("Café", None)])])

    assert export_service._vaga_pacote.acquire(timeout=1)
    try:
        resposta = _pedir_zip(ambiente.como(USER_A), ciclo_id)
    finally:
        export_service._vaga_pacote.release()

    assert resposta.status_code == 503
    assert resposta.json()["error"] == "tente_de_novo"
    # A vaga foi devolvida: o pedido seguinte passa.
    assert _pedir_zip(ambiente.como(USER_A), ciclo_id).status_code == 200


def test_temporario_some_depois_de_erro_no_meio(ambiente, monkeypatch):
    from services import export_service

    ambiente.s3.conteudos[_key(1)] = b"nota"
    ciclo_id = ambiente.viagem([(date(2026, 12, 8), [("Café", _key(1))])])

    def quebra(*args, **kwargs):
        raise RuntimeError("falha no relatorio")

    monkeypatch.setattr(export_service, "gerar_pdf", quebra)

    resposta = _pedir_zip(ambiente.como(USER_A, raise_server_exceptions=False), ciclo_id)

    assert resposta.status_code == 500
    assert ambiente.sobras() == []
    # A vaga nao ficou presa.
    assert export_service._vaga_pacote.acquire(timeout=0)
    export_service._vaga_pacote.release()


def test_temporario_some_se_a_dependencia_falhar_depois_da_montagem(ambiente):
    """Erro depois de montar o ZIP, mas antes do envio: a limpeza final apaga."""
    from database import get_db

    ciclo_id = ambiente.viagem([(date(2026, 12, 8), [("Café", None)])])
    session = ambiente.session

    def db_com_falha_no_fim():
        yield session
        raise RuntimeError("falha ao fechar a transação")

    ambiente.app.dependency_overrides[get_db] = db_com_falha_no_fim

    resposta = _pedir_zip(ambiente.como(USER_A, raise_server_exceptions=False), ciclo_id)

    assert resposta.status_code == 500
    assert ambiente.sobras() == []


def test_temporario_some_se_o_envio_cair(ambiente, monkeypatch):
    """Cliente que desconecta no meio: o `finally` da resposta apaga o ZIP."""
    import asyncio

    from controllers import ciclo_controller
    from services import export_service

    os.makedirs(ambiente.pasta, exist_ok=True)
    caminho = os.path.join(ambiente.pasta, "pacote-teste.zip")
    Path(caminho).write_bytes(b"PK" + b"x" * 200_000)

    resposta = ciclo_controller._PacoteTemporarioResponse(caminho, media_type="application/zip")

    async def receive():
        return {"type": "http.request"}

    async def send(mensagem):
        if mensagem["type"] == "http.response.body":
            raise OSError("cliente desconectou")

    escopo = {"type": "http", "method": "GET", "headers": [], "asgi": {"spec_version": "2.4"}}
    with pytest.raises(OSError):
        asyncio.run(resposta(escopo, receive, send))

    assert not os.path.exists(caminho)
    assert export_service.ZIP_PASTA == ambiente.pasta


def test_subida_da_api_apaga_sobras(ambiente):
    os.makedirs(ambiente.pasta, exist_ok=True)
    sobra = Path(ambiente.pasta) / "pacote-sobra.zip"
    sobra.write_bytes(b"sobra de queda")

    with ambiente.como(USER_A):
        pass

    assert not sobra.exists()


def test_limite_de_5_pacotes_por_hora_so_vale_para_o_zip(ambiente, monkeypatch):
    import limiter as limiter_module

    monkeypatch.setattr(limiter_module.limiter, "enabled", True)
    limiter_module.limiter.reset()
    ciclo_id = ambiente.viagem([(date(2026, 12, 8), [("Café", None)])])
    client = ambiente.como(USER_A)

    try:
        for _ in range(5):
            assert _pedir_zip(client, ciclo_id).status_code == 200
        assert _pedir_zip(client, ciclo_id).status_code == 429
        # PDF e CSV seguem so com o limite de 10 por minuto.
        assert client.get(f"/ciclos/{ciclo_id}/export", params={"formato": "csv"}).status_code == 200
    finally:
        limiter_module.limiter.reset()


# --- memoria ------------------------------------------------------------------


def _pico_do_pacote(ambiente, monkeypatch, tamanho_nota: int, prefixo: str) -> int:
    import models
    from services import export_service

    keys = [f"comprovantes/{USER_A}/{prefixo}{n}-abcdef123456.jpg" for n in range(4)]
    ambiente.s3.tamanhos.clear()
    for key in keys:
        ambiente.s3.tamanhos[key] = tamanho_nota
    ciclo_id = ambiente.viagem(
        [(date(2026, 12, 8), [(f"Nota {n}", key) for n, key in enumerate(keys)])],
        titulo=prefixo,
    )
    ciclo = ambiente.session.get(models.Ciclo, ciclo_id)

    tracemalloc.start()
    try:
        caminho = export_service.gerar_zip(ciclo)
        _, pico = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    try:
        with zipfile.ZipFile(caminho) as zf:
            tamanhos = [i.file_size for i in zf.infolist() if i.filename.startswith("comprovantes/")]
        assert tamanhos == [tamanho_nota] * 4
    finally:
        export_service.apagar_pacote(caminho)
    return pico


def test_pico_de_memoria_nao_cresce_com_o_tamanho_das_notas(ambiente, monkeypatch):
    mb = 1024 * 1024
    _pico_do_pacote(ambiente, monkeypatch, 64 * 1024, "aquece")  # fontes e caches do ReportLab
    pico_pequenas = _pico_do_pacote(ambiente, monkeypatch, 512 * 1024, "pequenas")
    pico_grandes = _pico_do_pacote(ambiente, monkeypatch, 16 * mb, "grandes")

    # 4 notas de 16 MB (64 MB) contra 4 de 512 KB: se as notas passassem pela
    # memoria, a diferenca seria de dezenas de MB. Sobra so o bloco de 1 MB.
    assert pico_grandes - pico_pequenas < 4 * mb, (pico_pequenas, pico_grandes)
    assert pico_grandes < 16 * mb
    assert ambiente.sobras() == []


# --- PDF e CSV de antes ---------------------------------------------------------


def _carregar_export_de_antes():
    caminho = Path(__file__).parent / "dados" / "export_service_antes.py"
    spec = importlib.util.spec_from_file_location("export_service_antes", caminho)
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    return modulo


def _sem_carimbos(pdf: bytes) -> bytes:
    """Tira as datas e o /ID do PDF (mudam a cada geracao, mesmo sem mudar nada)."""
    pdf = re.sub(rb"/(CreationDate|ModDate) \(D:[^)]*\)", b"", pdf)
    return re.sub(rb"/ID\s*\[[^\]]*\]", b"", pdf)


@pytest.mark.parametrize("modo", ["imagem", "link", "nenhum"])
def test_pdf_sai_com_os_mesmos_bytes_de_antes(ambiente, monkeypatch, modo):
    import models
    from reportlab import rl_config
    from services import export_service

    antes = _carregar_export_de_antes()
    agora = datetime(2026, 12, 10, 18, 30, tzinfo=export_service.FUSO_BRASIL)
    monkeypatch.setattr(export_service, "_agora_brasil", lambda: agora)
    monkeypatch.setattr(antes, "_agora_brasil", lambda: agora)
    monkeypatch.setattr(rl_config, "invariant", 1)

    ambiente.s3.conteudos[_key(1)] = b"nota"
    ciclo_id = ambiente.viagem([
        (date(2026, 12, 8), [("Almoço <centro> & cia", _key(1)), ("Sem nota", None)]),
        (date(2026, 12, 9), [("Nota que sumiu", _key(2))]),
    ])
    gasto = ambiente.session.query(models.Gasto).filter_by(titulo="Sem nota").one()
    gasto.moeda_original, gasto.valor_original, gasto.cotacao = "EUR", Decimal("1.61"), Decimal("6.21")
    ambiente.session.commit()

    resposta = ambiente.como(USER_A).get(
        f"/ciclos/{ciclo_id}/export", params={"formato": "pdf", "comprovantes": modo}
    )
    esperado = antes.gerar_pdf(ambiente.session.get(models.Ciclo, ciclo_id), comprovantes=modo)

    assert resposta.status_code == 200
    assert resposta.headers["Content-Type"] == "application/pdf"
    assert _sem_carimbos(resposta.content) == _sem_carimbos(esperado)


def test_csv_sai_com_os_mesmos_bytes_de_antes(ambiente):
    import models

    antes = _carregar_export_de_antes()
    ambiente.s3.conteudos[_key(1)] = b"nota"
    ciclo_id = ambiente.viagem([
        (date(2026, 12, 8), [("=1+1", _key(1)), ("Café", None)]),
        (date(2026, 12, 9), [("Hotel", _key(2))]),
    ])

    resposta = ambiente.como(USER_A).get(f"/ciclos/{ciclo_id}/export", params={"formato": "csv"})
    esperado = antes.gerar_csv(ambiente.session.get(models.Ciclo, ciclo_id))

    assert resposta.status_code == 200
    assert resposta.content == esperado
    assert b"Arquivo do comprovante" not in resposta.content


def test_log_do_pacote_nao_tem_titulo_valor_nem_nome_de_arquivo(ambiente, caplog):
    import logging

    ambiente.s3.conteudos[_key(1)] = b"nota"
    ciclo_id = ambiente.viagem([
        (date(2026, 12, 8), [("Restaurante Secreto", _key(1)), ("Bar Escondido", _key(2))]),
    ])

    with caplog.at_level(logging.DEBUG):
        resposta = _pedir_zip(ambiente.como(USER_A), ciclo_id)

    assert resposta.status_code == 200
    log = "\n".join(r.getMessage() for r in caplog.records)
    assert "Pacote ZIP montado: 1 nota(s), 1 faltando" in log
    for proibido in ("Secreto", "Escondido", "restaurante", "10,00", "10.00", USER_A, ".jpg"):
        assert proibido not in log
