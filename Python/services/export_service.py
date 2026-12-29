"""Geracao dos relatorios de gastos de um ciclo (CSV, PDF e pacote ZIP).

O PDF e montado em memoria e devolvido ao client; nada e persistido no bucket.
As miniaturas dos comprovantes sao baixadas em paralelo, porque o gargalo do
export e a latencia do S3, nao a CPU de montar o documento.

O pacote ZIP (`gerar_zip`, `docs/pacote-zip.md`) e montado num arquivo
temporario no disco, com as notas originais baixadas uma por vez direto para
arquivo: o tamanho das notas nunca passa pela memoria.
"""

import csv
import io
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import unicodedata
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from xml.sax.saxutils import escape, quoteattr

from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.platypus import (
    Image,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

import models
from dtos.tipos import (
    PAGO_POR_ADIANTAMENTO,
    PAGO_POR_EMPRESA,
    PAGO_POR_PROPRIO,
)
from services import acesso_ciclo, storage_service
from services.dia_calendario import data_do_dia

logger = logging.getLogger(__name__)

COMPROVANTE_IMAGEM = "imagem"
COMPROVANTE_LINK = "link"
COMPROVANTE_NENHUM = "nenhum"

MAX_DOWNLOADS_PARALELOS = 8

# Deslocamento fixo: o Brasil nao tem horario de verao desde 2019 e o
# `ZoneInfo` exigiria o pacote `tzdata` no Windows.
FUSO_BRASIL = timezone(timedelta(hours=-3))

# Altura maxima da miniatura na linha da tabela.
COMPROVANTE_ALTURA_MAX = 32 * mm
COMPROVANTE_LARGURA_MAX = 34 * mm

ROTULOS_CATEGORIA = {
    "ALIMENTACAO": "Alimentação",
    "TRANSPORTE": "Transporte",
    "LAZER": "Lazer",
    "COMPRAS": "Compras",
    "OUTROS": "Outros",
}

# Rótulos pt-BR da marca de quem pagou. O valor cru (`PROPRIO`…) fica no
# JSON da API; o relatório é para o financeiro ler.
ROTULOS_PAGO_POR = {
    PAGO_POR_PROPRIO: "Do próprio bolso",
    PAGO_POR_EMPRESA: "Cartão da empresa",
    PAGO_POR_ADIANTAMENTO: "Adiantamento",
}
ORDEM_PAGO_POR = (
    "Do próprio bolso",
    "Cartão da empresa",
    "Adiantamento",
    "Não informado",
)
ROTULO_NAO_INFORMADO = "Não informado"


def _agora_brasil() -> datetime:
    return datetime.now(timezone.utc).astimezone(FUSO_BRASIL)


def _rotulo_categoria(categoria) -> str:
    nome = getattr(categoria, "name", None) or str(categoria or "")
    return ROTULOS_CATEGORIA.get(nome, nome.title() if nome else "-")


def _rotulo_pago_por(pago_por: str | None) -> str | None:
    return ROTULOS_PAGO_POR.get(pago_por) if pago_por else None


def _gastos_da_viagem(ciclo: models.Ciclo):
    for dia in _dias_ordenados(ciclo):
        yield from _gastos_do_dia(dia)


def _tem_pago_por(ciclo: models.Ciclo) -> bool:
    return any(gasto.pago_por for gasto in _gastos_da_viagem(ciclo))


def _total_a_reembolsar(ciclo: models.Ciclo, quem_pediu: str | None = None) -> Decimal:
    dono = ciclo.id_usuario
    conta = quem_pediu or dono
    return sum(
        (
            Decimal(gasto.valor or 0)
            for gasto in _gastos_da_viagem(ciclo)
            if gasto.pago_por == PAGO_POR_PROPRIO
            and acesso_ciclo.conta_que_lancou(gasto.criado_por, dono) == conta
        ),
        Decimal("0.00"),
    )


SIMBOLOS_MOEDA = {
    "BRL": "R$",
    "USD": "US$",
    "EUR": "€",
    "GBP": "£",
    "JPY": "¥",
}


def _numero_ptbr(valor: Decimal | None, casas: int = 2, cortar_zeros: bool = False) -> str:
    """Formata em pt-BR sem depender de locale instalado no sistema."""
    numero = Decimal(valor or 0)
    texto = f"{numero:.{casas}f}"
    if cortar_zeros:
        texto = texto.rstrip("0").rstrip(".")
        if len(texto.partition(".")[2]) < 2:
            texto = f"{numero:.2f}"

    inteiro, _, fracao = texto.partition(".")
    negativo = inteiro.startswith("-")
    inteiro = inteiro.lstrip("-")

    grupos = []
    while len(inteiro) > 3:
        grupos.insert(0, inteiro[-3:])
        inteiro = inteiro[:-3]
    grupos.insert(0, inteiro)

    saida = f"{'-' if negativo else ''}{'.'.join(grupos)}"
    return f"{saida},{fracao}" if fracao else saida


def _moeda(valor: Decimal | None) -> str:
    numero = _numero_ptbr(valor)
    return "-R$ " + numero[1:] if numero.startswith("-") else "R$ " + numero


def _tem_moeda_original_completa(gasto: models.Gasto) -> bool:
    return bool(
        gasto.moeda_original
        and gasto.valor_original is not None
        and gasto.cotacao is not None
    )


def _texto_moeda_original(gasto: models.Gasto) -> str | None:
    if not _tem_moeda_original_completa(gasto):
        return None

    simbolo = SIMBOLOS_MOEDA.get(gasto.moeda_original, gasto.moeda_original)
    valor = _numero_ptbr(gasto.valor_original)
    cotacao = _numero_ptbr(gasto.cotacao, casas=6, cortar_zeros=True)
    return f"{simbolo} {valor} a {cotacao}"


def _data(valor: date | None) -> str:
    return valor.strftime("%d/%m/%Y") if valor else "-"


# Primeiro caractere que o Excel interpreta como formula ao abrir o CSV.
_INICIOS_FORMULA = ("=", "+", "-", "@", "\t", "\r", "\n")


def _celula_csv(valor: str | None) -> str:
    """Prefixa `'` em texto que o Excel leria como formula ao abrir o CSV."""
    if not valor:
        return "-"
    return "'" + valor if valor.startswith(_INICIOS_FORMULA) else valor


def _valor_csv(valor, casas: int = 2) -> str:
    """Dinheiro com virgula decimal e sem separador de milhar ("1500,50").

    O arquivo abre no Excel em pt-BR, onde "25.50" nao e numero: a coluna
    viraria texto e a soma daria zero.
    """
    return f"{Decimal(valor or 0):.{casas}f}".replace(".", ",")


def _campos_moeda_csv(gasto: models.Gasto) -> list[str]:
    if not _tem_moeda_original_completa(gasto):
        return ["", "", ""]
    return [
        _celula_csv(gasto.moeda_original),
        _valor_csv(gasto.valor_original),
        _valor_csv(gasto.cotacao, casas=6),
    ]


def _dias_ordenados(ciclo: models.Ciclo) -> list[models.Dia]:
    # Ordena pelo dia de calendário (`data_dia`, com o fallback do instante
    # para linha antiga); o `id` desempata dias com a mesma data.
    return sorted(
        ciclo.dias or [],
        key=lambda d: (
            data_do_dia(d) is None,
            data_do_dia(d) or date.min,
            d.id or 0,
        ),
    )


def _gastos_do_dia(dia: models.Dia) -> list[models.Gasto]:
    return sorted(dia.gastos or [], key=lambda g: g.id or 0)


def nome_arquivo(ciclo: models.Ciclo, formato: str) -> str:
    titulo = "".join(
        caractere if caractere.isalnum() or caractere in "-_" else "-"
        for caractere in (ciclo.titulo or "ciclo")
    ).strip("-") or "ciclo"
    return f"gastos-{titulo.lower()}-{ciclo.id}.{formato}"


def _gastos_numerados(ciclo: models.Ciclo):
    """(numero, dia, gasto) na ordem do PDF; o numero e o da coluna "#".

    O `gerar_pdf` numera so os gastos, dia a dia, na ordem de `_dias_ordenados`
    e `_gastos_do_dia` (dia sem gasto nao conta); aqui e a mesma conta.
    """
    numero = 0
    for dia in _dias_ordenados(ciclo):
        for gasto in _gastos_do_dia(dia):
            numero += 1
            yield numero, dia, gasto


# Texto do relatorio para a nota que nao entrou no pacote.
INDISPONIVEL = "(indisponível)"


def _arquivo_no_pacote(gasto: models.Gasto, arquivos_zip: dict[str, str | None]) -> str:
    """Caminho da nota dentro do ZIP, para a coluna do CSV."""
    if not gasto.comprovante_key:
        return ""
    nome = arquivos_zip.get(gasto.comprovante_key)
    return f"{PASTA_COMPROVANTES}{nome}" if nome else INDISPONIVEL


def gerar_csv(
    ciclo: models.Ciclo,
    arquivos_zip: dict[str, str | None] | None = None,
    quem_pediu: str | None = None,
) -> bytes:
    """Uma linha por gasto, com o dia repetido para facilitar filtro/pivot.

    Usa `;` e BOM porque o Excel em pt-BR abre CSV com virgula numa unica coluna
    e perde os acentos sem o BOM.

    `arquivos_zip` (so no pacote ZIP: `comprovante_key` -> nome do arquivo, ou
    `None` se a nota nao baixou) acrescenta a coluna "Arquivo do comprovante" no
    fim. Sem ele o CSV sai exatamente como antes do pacote.

    `quem_pediu` limita a linha "A reembolsar" aos gastos lancados por essa
    conta (vazio de quem lancou = dono); sem ele, vale o dono. As linhas de
    gastos continuam com a viagem inteira.
    """
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";", quoting=csv.QUOTE_MINIMAL)
    tem_marca = _tem_pago_por(ciclo)

    writer.writerow(["Ciclo", _celula_csv(ciclo.titulo)])
    writer.writerow(["Período", _celula_csv(ciclo.periodo)])
    writer.writerow(["Valor total", _valor_csv(ciclo.valor_total)])
    writer.writerow(["Gasto total", _valor_csv(ciclo.gasto_total)])
    if tem_marca:
        writer.writerow([
            "A reembolsar", _valor_csv(_total_a_reembolsar(ciclo, quem_pediu))
        ])
    writer.writerow(["Diária", _valor_csv(ciclo.diaria)])
    writer.writerow([])
    cabecalho = [
        "Data", "Saldo do dia", "Título", "Categoria", "Valor", "Tem comprovante",
        "Moeda", "Valor original", "Cotação",
    ]
    if tem_marca:
        cabecalho.append("Pago por")
    if arquivos_zip is not None:
        cabecalho.append("Arquivo do comprovante")
    writer.writerow(cabecalho)

    for dia in _dias_ordenados(ciclo):
        saldo = _valor_csv(dia.saldo)
        for gasto in _gastos_do_dia(dia):
            linha = [
                _data(data_do_dia(dia)),
                saldo,
                _celula_csv(gasto.titulo),
                _rotulo_categoria(gasto.categoria),
                _valor_csv(gasto.valor),
                "sim" if gasto.comprovante_key else "não",
            ] + _campos_moeda_csv(gasto)
            if tem_marca:
                linha.append(_rotulo_pago_por(gasto.pago_por) or "")
            if arquivos_zip is not None:
                linha.append(_arquivo_no_pacote(gasto, arquivos_zip))
            writer.writerow(linha)

    return buffer.getvalue().encode("utf-8-sig")


def _baixar_thumbs(ciclo: models.Ciclo, so_estas: set[str] | None = None) -> dict[str, bytes]:
    """Baixa as miniaturas em paralelo, indexadas por comprovante_key.

    `so_estas` (pacote ZIP) limita as keys: a nota que nao entrou no pacote
    nao tem a miniatura pedida de novo.
    """
    keys = [
        gasto.comprovante_key
        for dia in _dias_ordenados(ciclo)
        for gasto in _gastos_do_dia(dia)
        if gasto.comprovante_key
        and (so_estas is None or gasto.comprovante_key in so_estas)
    ]

    if not keys or not storage_service.esta_configurado():
        return {}

    with ThreadPoolExecutor(max_workers=min(MAX_DOWNLOADS_PARALELOS, len(keys))) as pool:
        resultados = pool.map(storage_service.carregar_thumb, keys)

    return {key: dados for key, dados in zip(keys, resultados) if dados}


def _celula_categoria(
    gasto: models.Gasto, estilos, com_marca_na_viagem: bool = False
) -> Paragraph:
    rotulo = _rotulo_categoria(gasto.categoria)
    pago_por = _rotulo_pago_por(gasto.pago_por)
    if not pago_por:
        if not com_marca_na_viagem:
            return Paragraph(rotulo, estilos["celula"])
        pago_por = ROTULO_NAO_INFORMADO
    return Paragraph(
        f"{escape(rotulo)}<br/>"
        f'<font size="6" color="#666666">{escape(pago_por)}</font>',
        estilos["celula"],
    )


def _celula_valor(gasto: models.Gasto, estilos) -> Paragraph:
    texto = _moeda(gasto.valor)
    original = _texto_moeda_original(gasto)
    if original:
        texto += f'<br/><font size="6" color="#666666">{escape(original)}</font>'
    return Paragraph(texto, estilos["valor"])


def _imagem_da_miniatura(gasto: models.Gasto, thumbs: dict[str, bytes]) -> Image | None:
    """Miniatura pronta para a tabela; `None` se nao baixou ou nao abre."""
    dados = thumbs.get(gasto.comprovante_key)
    if not dados:
        return None

    try:
        leitor = ImageReader(io.BytesIO(dados))
        largura, altura = leitor.getSize()
        escala = min(COMPROVANTE_LARGURA_MAX / largura, COMPROVANTE_ALTURA_MAX / altura)
        return Image(io.BytesIO(dados), width=largura * escala, height=altura * escala)
    except Exception as erro:
        logger.warning(
            "Falha ao embutir comprovante %s: %s", gasto.comprovante_key, type(erro).__name__
        )
        return None


def _celula_comprovante_do_pacote(
    gasto: models.Gasto,
    thumbs: dict[str, bytes],
    arquivos_zip: dict[str, str | None],
    estilos,
):
    """Miniatura e o nome do arquivo da nota dentro do ZIP (no lugar do link,
    que vence em `S3_URL_EXPIRACAO`). Nota que nao baixou: "(indisponível)"."""
    if not gasto.comprovante_key:
        return Paragraph("-", estilos["celula"])

    nome = arquivos_zip.get(gasto.comprovante_key)
    if not nome:
        return Paragraph(INDISPONIVEL, estilos["celula"])

    rotulo = Paragraph(escape(f"{PASTA_COMPROVANTES}{nome}"), estilos["mini"])
    imagem = _imagem_da_miniatura(gasto, thumbs)
    return [imagem, rotulo] if imagem is not None else rotulo


def _celula_comprovante(
    gasto: models.Gasto, thumbs: dict[str, bytes], modo: str, estilos, links: bool = True
):
    if modo == COMPROVANTE_NENHUM or not gasto.comprovante_key:
        return Paragraph("-", estilos["celula"])

    if not links:
        # Relatorio por e-mail: nenhuma URL assinada e gerada. O link sairia
        # da conta para a caixa de outra pessoa e venceria em
        # `S3_URL_EXPIRACAO`; a miniatura e o que fica de prova.
        imagem = _imagem_da_miniatura(gasto, thumbs)
        return imagem if imagem is not None else Paragraph(INDISPONIVEL, estilos["celula"])

    if modo == COMPROVANTE_LINK:
        url = storage_service.url_do_comprovante(gasto.comprovante_key)
        if not url:
            return Paragraph("-", estilos["celula"])
        rotulo = "Ver PDF" if storage_service.e_pdf(gasto.comprovante_key) else "Ver imagem"
        return Paragraph(f'<link href={quoteattr(url)} color="blue">{rotulo}</link>', estilos["celula"])

    imagem = _imagem_da_miniatura(gasto, thumbs)
    if imagem is None:
        return Paragraph(INDISPONIVEL, estilos["celula"])

    url = storage_service.url_do_comprovante(gasto.comprovante_key)
    if not url:
        return imagem

    # A imagem garante o valor probatorio; o link e conveniencia e expira junto
    # com a URL pre-assinada.
    return [imagem, Paragraph(f'<link href={quoteattr(url)} color="blue">original</link>', estilos["mini"])]


def _estilos():
    base = getSampleStyleSheet()
    return {
        "titulo": ParagraphStyle("titulo", parent=base["Title"], fontSize=18, spaceAfter=2),
        "subtitulo": ParagraphStyle("subtitulo", parent=base["Normal"], fontSize=9, textColor=colors.HexColor("#666666")),
        "cabecalho": ParagraphStyle("cabecalho", parent=base["Normal"], fontSize=8, textColor=colors.white),
        "celula": ParagraphStyle("celula", parent=base["Normal"], fontSize=8, leading=10),
        "celulaNegrito": ParagraphStyle("celulaNegrito", parent=base["Normal"], fontSize=8, leading=10, fontName="Helvetica-Bold"),
        "valor": ParagraphStyle("valor", parent=base["Normal"], fontSize=8, alignment=TA_RIGHT),
        "mini": ParagraphStyle("mini", parent=base["Normal"], fontSize=6, textColor=colors.HexColor("#666666")),
    }


def _tabela_resumo(
    ciclo: models.Ciclo,
    total_gastos: int,
    estilos,
    a_reembolsar: Decimal | None = None,
) -> Table:
    quadros = [
        Paragraph("<b>Total de gastos</b><br/>" + _moeda(ciclo.gasto_total), estilos["celula"]),
        Paragraph(f"<b>Quantidade</b><br/>{total_gastos}", estilos["celula"]),
        Paragraph("<b>Valor previsto</b><br/>" + _moeda(ciclo.valor_total), estilos["celula"]),
        Paragraph("<b>Diária</b><br/>" + _moeda(ciclo.diaria), estilos["celula"]),
    ]
    if a_reembolsar is not None:
        quadros.append(
            Paragraph("<b>A reembolsar</b><br/>" + _moeda(a_reembolsar), estilos["celula"])
        )
    dados = [quadros]
    largura = 45 * mm if len(quadros) == 4 else 36 * mm
    tabela = Table(dados, colWidths=[largura] * len(quadros))
    tabela.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F4F6F5")),
        ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#DDDDDD")),
        ("INNERGRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#DDDDDD")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    return tabela


def gerar_pdf(
    ciclo: models.Ciclo,
    comprovantes: str = COMPROVANTE_IMAGEM,
    agora: datetime | None = None,
    arquivos_zip: dict[str, str | None] | None = None,
    links: bool = True,
    quem_pediu: str | None = None,
) -> bytes:
    """Relatorio em PDF.

    `arquivos_zip` (so no pacote ZIP; ver `gerar_csv`) troca a celula do
    comprovante por miniatura + nome do arquivo no pacote, e ignora
    `comprovantes`. Sem ele o PDF sai exatamente como antes do pacote.

    `links=False` (relatorio por e-mail, `docs/relatorio-por-email.md`) tira
    o link "original" de baixo da miniatura e nao assina URL nenhuma; com
    `comprovantes=link` a celula vira a miniatura. Com `True` (padrao) o PDF
    sai como antes.

    `quem_pediu` limita o quadro "A reembolsar" aos gastos lancados por essa
    conta (vazio de quem lancou = dono); sem ele, vale o dono. A listagem e o
    "Total por quem pagou" continuam com a viagem inteira.
    """
    estilos = _estilos()
    if arquivos_zip is not None:
        thumbs = _baixar_thumbs(ciclo, {key for key, nome in arquivos_zip.items() if nome})
    elif not links:
        thumbs = _baixar_thumbs(ciclo) if comprovantes != COMPROVANTE_NENHUM else {}
    else:
        thumbs = _baixar_thumbs(ciclo) if comprovantes == COMPROVANTE_IMAGEM else {}

    larguras = [10 * mm, 20 * mm, 55 * mm, 25 * mm, 25 * mm, 36 * mm]
    linhas = [[
        Paragraph("#", estilos["cabecalho"]),
        Paragraph("DATA", estilos["cabecalho"]),
        Paragraph("DESCRIÇÃO", estilos["cabecalho"]),
        Paragraph("CATEGORIA", estilos["cabecalho"]),
        Paragraph("VALOR", estilos["cabecalho"]),
        Paragraph("COMPROVANTE", estilos["cabecalho"]),
    ]]

    estilo_tabela = [
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F7A63")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (4, 0), (4, -1), "RIGHT"),
        ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#DDDDDD")),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]

    tem_marca = _tem_pago_por(ciclo)
    indice = 0
    totais_categoria: dict[str, Decimal] = {}
    totais_pago_por: dict[str, Decimal] = {}

    for dia in _dias_ordenados(ciclo):
        gastos = _gastos_do_dia(dia)
        if not gastos:
            continue

        # Cabecalho do agrupamento por dia, mesclado na largura da tabela.
        linha_dia = len(linhas)
        linhas.append([
            Paragraph(
                f"<b>{_data(data_do_dia(dia))}</b> &nbsp;·&nbsp; saldo do dia: {_moeda(dia.saldo)}",
                estilos["celula"],
            ),
            "", "", "", "", "",
        ])
        estilo_tabela += [
            ("SPAN", (0, linha_dia), (-1, linha_dia)),
            ("BACKGROUND", (0, linha_dia), (-1, linha_dia), colors.HexColor("#EDF3F1")),
        ]

        for gasto in gastos:
            indice += 1
            rotulo = _rotulo_categoria(gasto.categoria)
            valor = Decimal(gasto.valor or 0)
            totais_categoria[rotulo] = totais_categoria.get(rotulo, Decimal(0)) + valor
            if tem_marca:
                rotulo_pagamento = (
                    _rotulo_pago_por(gasto.pago_por) or ROTULO_NAO_INFORMADO
                )
                totais_pago_por[rotulo_pagamento] = (
                    totais_pago_por.get(rotulo_pagamento, Decimal(0)) + valor
                )

            linhas.append([
                Paragraph(str(indice), estilos["celula"]),
                Paragraph(_data(data_do_dia(dia)), estilos["celula"]),
                Paragraph(escape(gasto.titulo or "-"), estilos["celulaNegrito"]),
                _celula_categoria(gasto, estilos, tem_marca),
                _celula_valor(gasto, estilos),
                (
                    _celula_comprovante(gasto, thumbs, comprovantes, estilos, links=links)
                    if arquivos_zip is None
                    else _celula_comprovante_do_pacote(gasto, thumbs, arquivos_zip, estilos)
                ),
            ])

    if indice == 0:
        linhas.append([Paragraph("Nenhum gasto lançado neste ciclo.", estilos["celula"]), "", "", "", "", ""])
        estilo_tabela.append(("SPAN", (0, 1), (-1, 1)))

    tabela = Table(linhas, colWidths=larguras, repeatRows=1)
    tabela.setStyle(TableStyle(estilo_tabela))

    elementos = [
        Paragraph("RELATÓRIO DE GASTOS", estilos["titulo"]),
        Paragraph(
            f"{escape(ciclo.titulo or '-')} &nbsp;·&nbsp; {escape(ciclo.periodo or '-')} &nbsp;·&nbsp; "
            f"gerado em {(agora or _agora_brasil()).strftime('%d/%m/%Y %H:%M')}",
            estilos["subtitulo"],
        ),
        Spacer(1, 8 * mm),
        _tabela_resumo(
            ciclo,
            indice,
            estilos,
            _total_a_reembolsar(ciclo, quem_pediu) if tem_marca else None,
        ),
        Spacer(1, 6 * mm),
        tabela,
    ]

    if totais_categoria:
        resumo = [[
            Paragraph("<b>Categoria</b>", estilos["celula"]),
            Paragraph("<b>Total</b>", estilos["valor"]),
        ]]
        for rotulo, total in sorted(totais_categoria.items(), key=lambda item: -item[1]):
            resumo.append([
                Paragraph(rotulo, estilos["celula"]),
                Paragraph(_moeda(total), estilos["valor"]),
            ])

        tabela_resumo = Table(resumo, colWidths=[100 * mm, 40 * mm])
        tabela_resumo.setStyle(TableStyle([
            ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#DDDDDD")),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#EDF3F1")),
            ("ALIGN", (1, 0), (1, -1), "RIGHT"),
        ]))
        elementos += [Spacer(1, 6 * mm), Paragraph("<b>Total por categoria</b>", estilos["celula"]), Spacer(1, 2 * mm), tabela_resumo]

    if totais_pago_por:
        resumo = [[
            Paragraph("<b>Quem pagou</b>", estilos["celula"]),
            Paragraph("<b>Total</b>", estilos["valor"]),
        ]]
        for rotulo in ORDEM_PAGO_POR:
            if rotulo in totais_pago_por:
                resumo.append([
                    Paragraph(rotulo, estilos["celula"]),
                    Paragraph(_moeda(totais_pago_por[rotulo]), estilos["valor"]),
                ])

        tabela_pagamento = Table(resumo, colWidths=[100 * mm, 40 * mm])
        tabela_pagamento.setStyle(TableStyle([
            ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#DDDDDD")),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#EDF3F1")),
            ("ALIGN", (1, 0), (1, -1), "RIGHT"),
        ]))
        elementos += [
            Spacer(1, 6 * mm),
            Paragraph("<b>Total por quem pagou</b>", estilos["celula"]),
            Spacer(1, 2 * mm),
            tabela_pagamento,
        ]

    buffer = io.BytesIO()
    documento = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=12 * mm,
        rightMargin=12 * mm,
        topMargin=14 * mm,
        bottomMargin=14 * mm,
        title=f"Relatório de gastos - {ciclo.titulo or ciclo.id}",
    )
    documento.build(elementos, onLaterPages=_rodape, onFirstPage=_rodape)
    return buffer.getvalue()


def _rodape(canvas, documento):
    canvas.saveState()
    canvas.setFont("Helvetica", 7)
    canvas.setFillColor(colors.HexColor("#888888"))
    canvas.drawString(12 * mm, 8 * mm, "SoftSpend")
    canvas.drawRightString(A4[0] - 12 * mm, 8 * mm, f"Página {documento.page}")
    canvas.restoreState()


# ---------------------------------------------------------------------------
# Pacote ZIP (docs/pacote-zip.md)
# ---------------------------------------------------------------------------

PASTA_COMPROVANTES = "comprovantes/"
NOME_PDF = "relatorio.pdf"
NOME_CSV = "relatorio.csv"
NOME_FALTANDO = "FALTANDO.txt"

# Tetos do pacote (regra 5). Lidos na chamada, para os testes poderem baixar.
ZIP_MAX_BYTES = 300 * 1024 * 1024
ZIP_MAX_NOTAS = 400

# Um pacote por vez no servidor (regra 6): o segundo espera ate isto e desiste.
ZIP_ESPERA_VAGA_SEGUNDOS = 30

# Folga de disco alem do teto do pacote: a vaga e solta antes do envio, entao
# varios pacotes prontos podem estar saindo ao mesmo tempo em conexoes lentas.
ZIP_FOLGA_DISCO_BYTES = 100 * 1024 * 1024

# Pasta propria dos temporarios: na subida da API tudo o que estiver nela e
# sobra de queda e e apagado (`limpar_temporarios`).
ZIP_PASTA = os.getenv("EXPORT_ZIP_PASTA") or os.path.join(
    tempfile.gettempdir(), "softspend-pacotes"
)

# Chave em `request.state` com o caminho do pacote já montado. O middleware
# de limpeza usa essa rede de segurança se a resposta nem chegar a começar.
CHAVE_PACOTE_TEMPORARIO = "pacote_temporario"

TITULO_MAX_LETRAS = 60
_EXTENSOES_NOTA = {"jpg", "jpeg", "png", "pdf", "heic", "webp"}

_vaga_pacote = threading.BoundedSemaphore(1)


class PacoteGrandeDemais(Exception):
    """Mais notas ou mais bytes que os tetos: vira 413 `pacote_grande_demais`."""


class PacoteOcupado(Exception):
    """Outro pacote em montagem (ou disco sem folga): vira 503 `tente_de_novo`."""


class ArmazenamentoIndisponivel(Exception):
    """Sem bucket configurado: vira 503, como as rotas de comprovante."""


def _titulo_seguro(titulo: str | None) -> str:
    """So letras ASCII minusculas, numeros e hifen, ate 60 letras.

    Barras, `..`, `:` e `\\` viram hifen, entao nada no titulo vira pasta ou
    unidade de disco; o nome do arquivo sempre comeca pelo numero do gasto,
    entao nunca e um nome reservado do Windows (`CON`, `NUL`...).
    """
    sem_acento = (
        unicodedata.normalize("NFKD", titulo or "")
        .encode("ascii", "ignore")
        .decode("ascii")
    )
    texto = re.sub(r"[^a-z0-9]+", "-", sem_acento.lower()).strip("-")
    texto = texto[:TITULO_MAX_LETRAS].strip("-")
    return texto or "gasto"


def _extensao_da_nota(key: str) -> str:
    extensao = key.rpartition(".")[2].lower() if "." in key else ""
    if extensao == "jpeg":
        return "jpg"
    return extensao if extensao in _EXTENSOES_NOTA else "bin"


def nome_comprovante(numero: int, dia_calendario: date | None, titulo: str | None, key: str) -> str:
    """`003_2026-12-08_almoco-no-aeroporto.jpg` (sem a pasta `comprovantes/`).

    O numero e o da coluna "#" do PDF e e unico no pacote, entao dois gastos
    de mesmo titulo no mesmo dia nunca colidem.
    """
    data_texto = dia_calendario.isoformat() if dia_calendario else "sem-data"
    return f"{numero:03d}_{data_texto}_{_titulo_seguro(titulo)}.{_extensao_da_nota(key)}"


def _apagar(caminho: str | None) -> None:
    if not caminho:
        return
    try:
        os.remove(caminho)
    except FileNotFoundError:
        pass
    except OSError as erro:
        logger.warning("Falha ao apagar temporario do pacote: %s", type(erro).__name__)


def apagar_pacote(caminho: str | None) -> None:
    """Apaga o ZIP temporario depois do envio (ou do erro)."""
    _apagar(caminho)


def limpar_temporarios() -> int:
    """Apaga o que sobrou na pasta dos pacotes (queda no meio do envio).

    Chamada na subida da API: com um processo so do uvicorn, nada ali esta em
    uso nesse momento.
    """
    pasta = ZIP_PASTA
    if not os.path.isdir(pasta):
        return 0
    apagados = 0
    for nome in os.listdir(pasta):
        caminho = os.path.join(pasta, nome)
        if os.path.isfile(caminho):
            _apagar(caminho)
            apagados += 1
    if apagados:
        logger.info("Pacotes temporarios apagados na subida: %d", apagados)
    return apagados


def _texto_faltando(faltando: list[tuple[int, date | None, str | None]]) -> bytes:
    linhas = [
        "Notas que não puderam ser incluídas neste pacote",
        "(o número é o da coluna # do relatório):",
        "",
    ]
    for numero, dia_calendario, titulo in faltando:
        linhas.append(f"{numero:03d}  {_data(dia_calendario)}  {titulo or '-'}")
    return ("\r\n".join(linhas) + "\r\n").encode("utf-8-sig")


def _baixar_nota_para_o_pacote(zf: zipfile.ZipFile, pasta: str, key: str, nome: str, limite: int) -> int | None:
    """Baixa a nota para um arquivo proprio e so entao a poe no ZIP.

    Baixar direto na entrada do ZIP deixaria uma entrada cortada se o
    download falhasse no meio; com o arquivo parcial, a nota que falha so
    vira linha do `FALTANDO.txt`.
    """
    descritor, parcial = tempfile.mkstemp(dir=pasta, prefix="nota-", suffix=".part")
    try:
        with os.fdopen(descritor, "wb") as arquivo:
            tamanho = storage_service.baixar_original(key, arquivo, limite_bytes=limite)
        if tamanho is None:
            return None
        zf.write(parcial, PASTA_COMPROVANTES + nome)
        return tamanho
    finally:
        _apagar(parcial)


def _montar_zip(
    ciclo: models.Ciclo, caminho: str, pasta: str, quem_pediu: str | None = None
) -> tuple[int, int]:
    arquivos_zip: dict[str, str | None] = {}
    faltando: list[tuple[int, date | None, str | None]] = []
    total_notas = 0
    teto = ZIP_MAX_BYTES
    prefixo_dono = f"comprovantes/{ciclo.id_usuario}/"

    with zipfile.ZipFile(caminho, "w", compression=zipfile.ZIP_STORED) as zf:
        for numero, dia, gasto in _gastos_numerados(ciclo):
            key = gasto.comprovante_key
            if not key:
                continue
            dia_calendario = data_do_dia(dia)
            if not key.startswith(prefixo_dono):
                arquivos_zip[key] = None
                faltando.append((numero, dia_calendario, gasto.titulo))
                # A key leva o id do usuario e nunca vai para o log.
                logger.warning("Comprovante fora da pasta do dono ignorado no gasto %s", gasto.id)
                continue

            nome = nome_comprovante(numero, dia_calendario, gasto.titulo, key)
            try:
                tamanho = _baixar_nota_para_o_pacote(zf, pasta, key, nome, teto - total_notas)
            except storage_service.LimiteExcedido:
                raise PacoteGrandeDemais()
            if tamanho is None:
                arquivos_zip[key] = None
                faltando.append((numero, dia_calendario, gasto.titulo))
            else:
                arquivos_zip[key] = nome
                total_notas += tamanho

        pdf_bytes = gerar_pdf(ciclo, arquivos_zip=arquivos_zip, quem_pediu=quem_pediu)
        csv_bytes = gerar_csv(ciclo, arquivos_zip=arquivos_zip, quem_pediu=quem_pediu)
        faltando_bytes = _texto_faltando(faltando) if faltando else b""
        if total_notas + len(pdf_bytes) + len(csv_bytes) + len(faltando_bytes) > teto:
            raise PacoteGrandeDemais()

        zf.writestr(NOME_PDF, pdf_bytes)
        zf.writestr(NOME_CSV, csv_bytes)
        if faltando_bytes:
            zf.writestr(NOME_FALTANDO, faltando_bytes)

    # Os cabecalhos locais e o diretorio central tambem entram no teto.
    if os.path.getsize(caminho) > teto:
        raise PacoteGrandeDemais()

    return len(arquivos_zip) - len(faltando), len(faltando)


def gerar_zip(ciclo: models.Ciclo, quem_pediu: str | None = None) -> str:
    """Monta o pacote num arquivo temporario e devolve o caminho.

    Quem chama apaga o arquivo depois de enviar (`apagar_pacote`); em
    qualquer erro daqui o arquivo ja sai apagado. Nunca vai para o bucket.
    `quem_pediu` segue para o "A reembolsar" do PDF e do CSV embutidos.
    """
    if not storage_service.esta_configurado():
        raise ArmazenamentoIndisponivel()

    notas = sum(1 for _, _, gasto in _gastos_numerados(ciclo) if gasto.comprovante_key)
    if notas > ZIP_MAX_NOTAS:
        raise PacoteGrandeDemais()

    if not _vaga_pacote.acquire(timeout=ZIP_ESPERA_VAGA_SEGUNDOS):
        raise PacoteOcupado()

    caminho = None
    inicio = time.monotonic()
    try:
        pasta = ZIP_PASTA
        os.makedirs(pasta, exist_ok=True)
        if shutil.disk_usage(pasta).free < ZIP_MAX_BYTES + ZIP_FOLGA_DISCO_BYTES:
            logger.warning("Pacote ZIP recusado: disco sem folga")
            raise PacoteOcupado()

        descritor, caminho = tempfile.mkstemp(dir=pasta, prefix="pacote-", suffix=".zip")
        os.close(descritor)
        incluidas, ausentes = _montar_zip(ciclo, caminho, pasta, quem_pediu)
    except BaseException:
        _apagar(caminho)
        raise
    finally:
        _vaga_pacote.release()

    # Regra 9: so contagens, tamanho e tempo; nunca titulo, valor ou nome.
    logger.info(
        "Pacote ZIP montado: %d nota(s), %d faltando, %d bytes, %.1f s",
        incluidas,
        ausentes,
        os.path.getsize(caminho),
        time.monotonic() - inicio,
    )
    return caminho
