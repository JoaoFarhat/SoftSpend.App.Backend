"""Leitura do comprovante (`POST /gastos/extrair`) pelo Claude.

`docs/leitura-por-claude.md` §2: a imagem é reduzida a `OCR_MAX_IMAGE_SIZE`
(JPEG `OCR_JPEG_QUALITY`) e vai como bloco `image` base64, com saída
estruturada no esquema do `GastoExtraido`. O cliente fica em
`services/claude_client.py`, com timeout de 12 s e uma nova tentativa.
Sem `ANTHROPIC_API_KEY`, ou quando o Claude não leu por um motivo que não é
da imagem (sem crédito, chave inválida, 429, fora do ar, rede), a rota
responde 422 "A leitura automática está indisponível agora; preencha o gasto
à mão" e a vaga do dia volta — o app cai na leitura do aparelho.

Saiu o `aquecer()` do Gemini: a API do Claude não tem "arranque a frio" a
esconder no deploy, e a chamada de aquecimento gastaria crédito a cada
reinício do serviço.
"""

import base64
import json
import logging
import os
import time
from io import BytesIO

from PIL import Image, ImageOps
from pydantic import BaseModel

from enums.categoria_enum import Categoria
from services import claude_client, storage_service

logger = logging.getLogger(__name__)

MAX_IMAGE_SIZE = int(os.getenv("OCR_MAX_IMAGE_SIZE", "1280"))

JPEG_QUALITY = int(os.getenv("OCR_JPEG_QUALITY", "80"))

# O raciocínio do Haiku 5.5 conta como saída: os 256 tokens do Gemini sobem
# para 1.024 (§2).
MAX_OUTPUT_TOKENS = 1024

TIMEOUT_SEGUNDOS = 12

INDISPONIVEL = "A leitura automática está indisponível agora; preencha o gasto à mão"

NAO_LEU = "Não foi possível ler este comprovante; preencha o gasto à mão"

_client = claude_client.criar_cliente(TIMEOUT_SEGUNDOS)


class SemRespostaClaude(ValueError):
    """A leitura não aconteceu por um motivo que não é a resposta do Claude
    (sem chave, sem crédito, chave inválida, 429, fora do ar, rede, ou a
    imagem nem pôde ser aberta): a cota do dia é devolvida.

    Subclasse do `ValueError` que o endpoint já traduz; `status_code` e
    `detail` guardam a resposta HTTP (sempre 422 hoje).
    """

    def __init__(self, detail: str, status_code: int = 422):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class GastoExtraido(BaseModel):
    titulo: str
    valor: float
    categoria: Categoria


# Esquema da saída estruturada, escrito à mão para caber nas regras do
# `output_config.format` (todo objeto com `additionalProperties: false`).
SCHEMA = {
    "type": "object",
    "properties": {
        "titulo": {"type": "string"},
        "valor": {"type": "number"},
        "categoria": {"type": "string", "enum": [c.value for c in Categoria]},
    },
    "required": ["titulo", "valor", "categoria"],
    "additionalProperties": False,
}


PROMPT = """Extraia dados de comprovantes/notas fiscais brasileiros.

titulo (max 40, Title Case): nome do estabelecimento. Apps de entrega: "iFood - Restaurante". Transporte: "Uber - Viagem".
valor: TOTAL pago apos descontos e taxas (rotulos TOTAL / VALOR PAGO / VLR PAGO). Nunca subtotal, troco ou item isolado. Ponto decimal (45.90).
categoria:
- ALIMENTACAO: restaurante, lanchonete, mercado, padaria, iFood, Rappi, acougue
- TRANSPORTE: Uber, 99, taxi, combustivel, posto, onibus, metro, estacionamento, pedagio, mecanica
- LAZER: cinema, show, parque, jogos, streaming, boate, bar
- COMPRAS: roupa, calcado, eletronico, livro, farmacia, perfumaria, movel, e-commerce
- OUTROS: contas, saude, educacao, demais casos

Imagem ilegivel ou nao-comprovante: titulo="Gasto", valor=0, categoria="OUTROS".
Responda apenas o JSON do schema.
"""


def _preprocessar_imagem(image_bytes: bytes) -> bytes:
    try:
        img = Image.open(BytesIO(image_bytes))
        # Image.open so le o cabecalho: o teto de pixels barra aqui a imagem
        # que explodiria a memoria ao decodificar.
        if img.width * img.height > storage_service.MAX_IMAGEM_PIXELS:
            raise SemRespostaClaude(
                "Imagem grande demais; tire outra foto ou anexe um PDF"
            )

        # O giro EXIF, a conversao e a reducao decodificam os pixels — na foto
        # de 48 Mpx sao centenas de MB. Ficam dentro do mesmo semaforo do
        # storage para o POST /gastos/extrair nao furar o teto de memoria.
        with storage_service._semaforo_decodificacao:
            img = ImageOps.exif_transpose(img)

            if img.mode != "RGB":
                img = img.convert("RGB")

            if max(img.size) > MAX_IMAGE_SIZE:
                img.thumbnail((MAX_IMAGE_SIZE, MAX_IMAGE_SIZE), Image.LANCZOS)

            buffer = BytesIO()
            img.save(buffer, format="JPEG", quality=JPEG_QUALITY, optimize=True)
        return buffer.getvalue()
    except SemRespostaClaude:
        raise
    except Exception as e:
        # A imagem nem chega ao Claude: não gasta a cota do dia.
        logger.warning("Imagem invalida no OCR: %s", type(e).__name__)
        raise SemRespostaClaude("Não foi possível abrir esta imagem; tente outra foto")


def extrair_gasto_da_imagem(image_bytes: bytes) -> dict:
    if not _client:
        logger.error("ANTHROPIC_API_KEY nao configurada")
        raise SemRespostaClaude(INDISPONIVEL)

    inicio_preproc = time.perf_counter()
    imagem_otimizada = _preprocessar_imagem(image_bytes)
    duracao_preproc = time.perf_counter() - inicio_preproc

    conteudo = [
        {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": "image/jpeg",
                "data": base64.standard_b64encode(imagem_otimizada).decode("ascii"),
            },
        },
        {"type": "text", "text": "Leia este comprovante."},
    ]

    inicio_ia = time.perf_counter()
    try:
        resposta = claude_client.ler_json(
            _client,
            system=PROMPT,
            conteudo=conteudo,
            schema=SCHEMA,
            max_tokens=MAX_OUTPUT_TOKENS,
        )
    except claude_client.ClaudeSemResposta:
        raise SemRespostaClaude(INDISPONIVEL) from None

    logger.info(
        "OCR %s: recebido %.0fKB -> enviado %.0fKB | preproc %.2fs | ia %.2fs | tokens entrada=%s saida=%s",
        claude_client.MODELO,
        len(image_bytes) / 1024,
        len(imagem_otimizada) / 1024,
        duracao_preproc,
        time.perf_counter() - inicio_ia,
        resposta.tokens_entrada,
        resposta.tokens_saida,
    )

    if resposta.stop_reason == "refusal" or not resposta.texto:
        # Recusa, corte por tokens ou resposta vazia: o Claude respondeu,
        # então a vaga fica gasta.
        logger.warning("OCR sem JSON utilizavel: stop_reason=%s", resposta.stop_reason)
        raise ValueError(NAO_LEU)
    try:
        dados = GastoExtraido(**json.loads(resposta.texto))
    except Exception as e:
        logger.warning("Resposta inesperada do modelo no OCR: %s", type(e).__name__)
        raise ValueError(NAO_LEU)

    return {
        "titulo": dados.titulo[:40],
        "valor": round(dados.valor, 2),
        "categoria": dados.categoria.value,
    }
