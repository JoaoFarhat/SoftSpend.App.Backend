import logging
import os
import threading
import uuid
from collections.abc import Iterable
from io import BytesIO
from typing import BinaryIO

import boto3
from botocore.config import Config
from PIL import Image, ImageOps

from services.pdfium_seguro import trava_pdfium

logger = logging.getLogger(__name__)

S3_BUCKET = os.getenv("S3_BUCKET")
S3_REGION = os.getenv("S3_REGION", "auto")
URL_EXPIRACAO_SEGUNDOS = int(os.getenv("S3_URL_EXPIRACAO", str(3600)))

MAX_IMAGEM_LARGURA = int(os.getenv("S3_MAX_IMAGEM_LARGURA", "5000"))
MAX_IMAGEM_ALTURA = int(os.getenv("S3_MAX_IMAGEM_ALTURA", "5000"))

# Teto de pixels (largura x altura) conferido logo apos o Image.open, que so
# le o cabecalho. Um PNG de 10 MB pode ter ~170 Mpx e ocupar ~700 MB ao
# decodificar; o padrao fica acima do panorama do iPhone.
MAX_IMAGEM_PIXELS = int(os.getenv("S3_MAX_IMAGEM_PIXELS", "70000000"))

# Lado maior da miniatura usada no relatorio. Grande o suficiente para uma nota
# ficar legivel ampliada, pequeno o suficiente para o download em paralelo.
THUMB_LADO_MAIOR = int(os.getenv("S3_THUMB_LADO_MAIOR", "1400"))
THUMB_QUALIDADE = int(os.getenv("S3_THUMB_QUALIDADE", "75"))

# Escala de renderizacao do PDF. 2.0 ~ 144 DPI, suficiente para leitura.
PDF_ESCALA_RENDER = float(os.getenv("S3_PDF_ESCALA_RENDER", "2.0"))

# Teto do lado maior do bitmap rasterizado. Uma pagina de PDF pode declarar
# um MediaBox de qualquer tamanho; sem o teto, o render alocaria um bitmap
# gigante na memoria antes mesmo do JPEG existir. O raster so alimenta a
# miniatura e o OCR, entao a pagina grande nao e recusada — a escala e
# reduzida para o bitmap caber no teto.
PDF_MAX_LADO_PX = int(os.getenv("S3_PDF_MAX_LADO_PX", "5000"))


def _int_do_env(nome: str, padrao: int) -> int:
    """Inteiro de ambiente com piso de 1: texto invalido cai no padrao.

    O `int(os.getenv(...))` direto na constante quebraria o `import` com um
    texto invalido (a API nem subiria) e um `0` criaria um `BoundedSemaphore`
    sem vaga — todo uso travaria na espera por uma liberacao que nunca vem.
    """
    try:
        valor = int(os.getenv(nome, str(padrao)))
    except ValueError:
        logger.warning("%s invalido; usando %d", nome, padrao)
        valor = padrao
    return max(1, valor)


# Uma foto de 48 Mpx (JPEG de ate 9 MB, a resolucao original que o app manda)
# ocupa ~150 MB decodificada e passa de 400 MB durante o giro EXIF e a
# reducao. Na t3.small (2 GB, que tambem roda o MySQL) poucas decodificacoes
# simultaneas — varias contas enviando comprovantes ao voltar da viagem sem
# internet — faziam o sistema matar o processo e derrubar a API. O semaforo
# limita quantas imagens sao decodificadas ao mesmo tempo; quem nao consegue
# a vaga espera a proxima em vez de disputar memoria.
MAX_DECODIFICACOES = _int_do_env("S3_MAX_DECODIFICACOES", 2)
_semaforo_decodificacao = threading.BoundedSemaphore(MAX_DECODIFICACOES)

SUFIXO_THUMB = "-thumb.jpg"

EXTENSOES_POR_CONTENT_TYPE = {
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/png": "png",
    "image/heic": "heic",
    "image/webp": "webp",
    "application/pdf": "pdf",
}


def _config_s3() -> Config:
    return Config(
        signature_version="s3v4",
        # O export baixa varias miniaturas em paralelo; com o default de 10 as
        # threads competiriam pelo pool e o paralelismo se perderia.
        max_pool_connections=16,
        connect_timeout=5,
        read_timeout=30,
        retries={"max_attempts": 3, "mode": "standard"},
    )


_client = (
    boto3.client(
        "s3",
        region_name=S3_REGION,
        aws_access_key_id=os.getenv("S3_ACCESS_KEY_ID"),
        aws_secret_access_key=os.getenv("S3_SECRET_ACCESS_KEY"),
        config=_config_s3(),
    )
    if S3_BUCKET
    else None
)


def esta_configurado() -> bool:
    return _client is not None


def _formato_imagem_permitido(img: Image.Image) -> bool:
    return img.format in ("JPEG", "JPG", "PNG", "WEBP") and img.mode in ("RGB", "RGBA", "L")


def _conteudo_para_jpeg(conteudo: bytes) -> tuple[bytes, str]:
    """Valida que os bytes sao uma imagem permitida, limita dimensoes e converte para JPEG."""
    try:
        img = Image.open(BytesIO(conteudo))
    except Exception as e:
        logger.warning("Falha ao abrir imagem de comprovante: %s", type(e).__name__)
        raise ValueError("Não foi possível abrir esta imagem; anexe outra foto")

    if img.width * img.height > MAX_IMAGEM_PIXELS:
        raise ValueError("Imagem grande demais; tire outra foto ou anexe um PDF")

    if not _formato_imagem_permitido(img):
        raise ValueError("Formato de imagem não suportado; use JPEG, PNG ou WEBP")

    # O Image.open so le o cabecalho: um JPEG com inicio bom e dados cortados
    # (upload interrompido) abre, mas falha na decodificacao dos pixels. Sem
    # este try o OSError vazava e a rota respondia 500 em vez de 422.
    #
    # A decodificacao fica dentro do semaforo: e o trecho que aloca os ~400 MB
    # da foto de 48 Mpx (ver `_semaforo_decodificacao`).
    with _semaforo_decodificacao:
        try:
            # A foto do app chega com a marca de orientacao (EXIF); girar os pixels
            # antes de medir evita a nota deitada no relatorio e no link.
            img = ImageOps.exif_transpose(img)

            # A camera atual tira fotos maiores que o teto (5712x4284 no iPhone 15/16):
            # reduzir mantendo a proporcao em vez de recusar — antes a foto nunca subia.
            if img.width > MAX_IMAGEM_LARGURA or img.height > MAX_IMAGEM_ALTURA:
                img.thumbnail((MAX_IMAGEM_LARGURA, MAX_IMAGEM_ALTURA), Image.LANCZOS)

            if img.mode != "RGB":
                img = img.convert("RGB")

            buffer = BytesIO()
            img.save(buffer, format="JPEG", quality=90)
        except Exception as e:
            logger.warning("Falha ao decodificar imagem de comprovante: %s", type(e).__name__)
            raise ValueError("Não foi possível abrir esta imagem; anexe outra foto")
    return buffer.getvalue(), "image/jpeg"


def _montar_key(user_id: str, gasto_id: int, extensao: str) -> str:
    return f"comprovantes/{user_id}/{gasto_id}-{uuid.uuid4().hex[:12]}.{extensao}"


def thumb_key(key: str) -> str:
    """Deriva a key da miniatura a partir da key do original.

    A convencao de nome evita coluna nova no banco: dado o comprovante_key,
    a miniatura e sempre `<raiz>-thumb.jpg`.
    """
    raiz, _, _ = key.rpartition(".")
    return f"{raiz or key}{SUFIXO_THUMB}"


def keys_do_comprovante(key: str) -> list[str]:
    """Todas as keys que compoem um comprovante (original + miniatura)."""
    return [key, thumb_key(key)]


def e_pdf(key: str | None) -> bool:
    return bool(key) and key.lower().endswith(".pdf")


def pdf_primeira_pagina_para_jpeg(conteudo: bytes) -> bytes:
    """Rasteriza a primeira pagina do PDF em JPEG.

    Usamos pypdfium2 porque distribui wheels self-contained (sem lib de
    sistema, diferente do poppler) e tem licenca permissiva, ao contrario do
    PyMuPDF (AGPL).
    """
    import pypdfium2 as pdfium

    # O pypdfium2 não e seguro entre threads e isto roda no threadpool do
    # FastAPI: todo o uso fica dentro da trava (ver `pdfium_seguro`).
    with trava_pdfium:
        try:
            documento = pdfium.PdfDocument(conteudo)
        except Exception as erro:
            logger.warning("Falha ao abrir PDF de comprovante: %s", type(erro).__name__)
            raise ValueError("Não foi possível abrir este PDF; anexe outro arquivo")

        try:
            try:
                if len(documento) == 0:
                    raise ValueError("PDF não tem páginas")

                pagina = documento[0]
                largura_pt, altura_pt = pagina.get_size()
                if largura_pt <= 0 or altura_pt <= 0:
                    raise ValueError("PDF tem página sem dimensões")
                escala = min(
                    PDF_ESCALA_RENDER,
                    PDF_MAX_LADO_PX / largura_pt,
                    PDF_MAX_LADO_PX / altura_pt,
                )
                imagem = pagina.render(scale=escala).to_pil()

                if imagem.mode != "RGB":
                    imagem = imagem.convert("RGB")

                buffer = BytesIO()
                imagem.save(buffer, format="JPEG", quality=90)
            except ValueError:
                raise
            except Exception as erro:
                # Abrir o PDF so valida a estrutura: um arquivo que abre pode
                # falhar no render/convert/save — vira 422 como o erro de
                # abertura, em vez de 500.
                logger.warning(
                    "Falha ao rasterizar PDF de comprovante: %s", type(erro).__name__
                )
                raise ValueError("Não foi possível abrir este PDF; anexe outro arquivo")
        finally:
            documento.close()

    return buffer.getvalue()


def _gerar_thumb(conteudo_jpeg: bytes) -> bytes:
    """Reduz um JPEG para o tamanho da miniatura.

    `draft()` usa o escalonamento DCT do libjpeg para decodificar a imagem ja
    reduzida, em vez de decodificar em resolucao cheia e so depois redimensionar
    — bem mais rapido e com pico de memoria muito menor.
    """
    # Mesmo com o `draft` a decodificacao aloca dezenas de MB; fica dentro do
    # mesmo semaforo do `_conteudo_para_jpeg` para o pico total ficar no teto.
    with _semaforo_decodificacao:
        imagem = Image.open(BytesIO(conteudo_jpeg))
        imagem.draft("RGB", (THUMB_LADO_MAIOR, THUMB_LADO_MAIOR))
        imagem = imagem.convert("RGB")
        imagem.thumbnail((THUMB_LADO_MAIOR, THUMB_LADO_MAIOR), Image.LANCZOS)

        buffer = BytesIO()
        imagem.save(buffer, format="JPEG", quality=THUMB_QUALIDADE, optimize=True)
        return buffer.getvalue()


def salvar_comprovante(user_id: str, gasto_id: int, conteudo: bytes, content_type: str) -> str:
    """Grava o comprovante e sua miniatura, devolvendo a key do original.

    Sao sempre dois objetos: o original (`.pdf` ou `.jpg`) e a miniatura
    (`-thumb.jpg`) consumida pelo relatorio.
    """
    if not _client:
        raise RuntimeError("Storage de comprovantes nao configurado")

    if content_type == "application/pdf":
        # O original permanece PDF (o app abre o arquivo completo pelo link);
        # a miniatura sai da primeira pagina rasterizada.
        raster = pdf_primeira_pagina_para_jpeg(conteudo)
        key = _montar_key(user_id, gasto_id, "pdf")
        conteudo_original, tipo_original = conteudo, "application/pdf"
    else:
        raster, _ = _conteudo_para_jpeg(conteudo)
        key = _montar_key(user_id, gasto_id, "jpg")
        conteudo_original, tipo_original = raster, "image/jpeg"

    _client.put_object(
        Bucket=S3_BUCKET,
        Key=key,
        Body=conteudo_original,
        ContentType=tipo_original,
    )

    # A miniatura e um cache: se falhar, o export ainda a gera sob demanda a
    # partir do original, entao nao vale derrubar o upload do usuario.
    try:
        _client.put_object(
            Bucket=S3_BUCKET,
            Key=thumb_key(key),
            Body=_gerar_thumb(raster),
            ContentType="image/jpeg",
        )
    except Exception as erro:
        logger.warning("Falha ao gravar miniatura de %s: %s", key, type(erro).__name__)

    return key


# Teto do delete_objects da API do S3: ate 1000 objetos por chamada.
MAX_OBJETOS_POR_DELETE = 1000


def remover_comprovantes(keys: Iterable[str | None]) -> None:
    """Apaga os originais e as miniaturas de varias keys de uma vez.

    Uma chamada por nota, dentro do `db.commit()` do `get_db`, passava dos 8 s
    de tempo limite do app ao excluir uma viagem ou a conta com centenas de
    comprovantes. A falha de uma parte so e logada (nunca a key inteira) e nao
    impede as seguintes — um objeto orfao no bucket e menos grave que impedir
    o usuario de deletar.
    """
    if not _client:
        return

    objetos = list(
        dict.fromkeys(
            objeto
            for key in keys
            if key
            for objeto in keys_do_comprovante(key)
        )
    )

    for inicio in range(0, len(objetos), MAX_OBJETOS_POR_DELETE):
        lote = objetos[inicio : inicio + MAX_OBJETOS_POR_DELETE]
        try:
            resposta = _client.delete_objects(
                Bucket=S3_BUCKET,
                Delete={"Objects": [{"Key": k} for k in lote], "Quiet": True},
            )
        except Exception as erro:
            logger.warning(
                "Falha ao remover lote de %d comprovante(s): %s",
                len(lote),
                type(erro).__name__,
            )
            continue

        erros = resposta.get("Errors") or []
        if erros:
            logger.warning(
                "Remocao em lote devolveu erro em %d objeto(s)", len(erros)
            )


def remover_comprovante(key: str | None) -> None:
    """Apaga o original e a miniatura do bucket (ver `remover_comprovantes`)."""
    remover_comprovantes([key])


def _baixar(key: str) -> bytes | None:
    try:
        resposta = _client.get_object(Bucket=S3_BUCKET, Key=key)
        return resposta["Body"].read()
    except Exception:
        return None


# Bloco de leitura do `baixar_original`: so isto da nota fica na memoria.
TAMANHO_BLOCO_DOWNLOAD = 1024 * 1024


class LimiteExcedido(Exception):
    """O original passou do `limite_bytes` pedido em `baixar_original`."""


def baixar_original(key: str | None, destino: BinaryIO, limite_bytes: int | None = None) -> int | None:
    """Copia o comprovante original do bucket para `destino`, em blocos.

    `destino` e um arquivo binario aberto para escrita; a nota nunca e
    carregada inteira na memoria (so um bloco de `TAMANHO_BLOCO_DOWNLOAD`).
    Devolve quantos bytes escreveu, ou `None` se a nota nao existe ou o
    download falhou — nesse caso o que ja foi escrito em `destino` deve ser
    descartado por quem chamou. Passou de `limite_bytes` (pelo tamanho
    declarado ou pelo que chegou): `LimiteExcedido`.

    O log nunca leva a key (tem o id do usuario e do gasto).
    """
    if not key or not _client:
        return None

    try:
        resposta = _client.get_object(Bucket=S3_BUCKET, Key=key)
    except Exception as erro:
        logger.warning("Comprovante original indisponivel: %s", type(erro).__name__)
        return None

    corpo = resposta["Body"]
    escritos = 0
    try:
        declarado = resposta.get("ContentLength")
        if limite_bytes is not None and declarado is not None and declarado > limite_bytes:
            raise LimiteExcedido()

        while True:
            try:
                bloco = corpo.read(TAMANHO_BLOCO_DOWNLOAD)
            except Exception as erro:
                # Falha do bucket/rede no meio: a nota fica de fora. Erro ao
                # escrever no `destino` (disco cheio) nao cai aqui: sobe.
                logger.warning("Falha ao baixar comprovante original: %s", type(erro).__name__)
                return None
            if not bloco:
                break
            escritos += len(bloco)
            if limite_bytes is not None and escritos > limite_bytes:
                raise LimiteExcedido()
            destino.write(bloco)
    finally:
        try:
            corpo.close()
        except Exception:
            pass

    return escritos


def carregar_thumb(key: str | None) -> bytes | None:
    """Devolve os bytes da miniatura para embutir no relatorio.

    Comprovantes gravados antes da miniatura existir caem no fallback: baixa o
    original, reduz em memoria e grava a miniatura para o proximo export nao
    pagar o mesmo custo (backfill preguicoso).
    """
    if not key or not _client:
        return None

    thumb = _baixar(thumb_key(key))
    if thumb is not None:
        return thumb

    original = _baixar(key)
    if original is None:
        logger.warning("Comprovante %s nao encontrado no bucket", key)
        return None

    try:
        if e_pdf(key):
            original = pdf_primeira_pagina_para_jpeg(original)
        thumb = _gerar_thumb(original)
    except Exception as erro:
        logger.warning("Falha ao gerar miniatura de %s: %s", key, type(erro).__name__)
        return None

    try:
        _client.put_object(
            Bucket=S3_BUCKET,
            Key=thumb_key(key),
            Body=thumb,
            ContentType="image/jpeg",
        )
    except Exception as erro:
        logger.warning("Falha no backfill da miniatura de %s: %s", key, type(erro).__name__)

    return thumb


def url_do_comprovante(key: str | None) -> str | None:
    if not key or not _client:
        return None

    try:
        return _client.generate_presigned_url(
            "get_object",
            Params={"Bucket": S3_BUCKET, "Key": key},
            ExpiresIn=URL_EXPIRACAO_SEGUNDOS,
        )
    except Exception as erro:
        logger.warning("Falha ao gerar URL do comprovante %s: %s", key, type(erro).__name__)
        return None
