# Copia congelada de `services/export_service.py` como estava antes do pacote
# ZIP (main `df758b1`). Nao e importada pela API: so `test_export_zip.py` a
# carrega, para provar que `formato=pdf` e `formato=csv` devolvem os mesmos
# bytes de antes. Nao edite; se o PDF/CSV mudar de proposito, apague o teste
# de comparacao junto com esta copia.

"""Geracao dos relatorios de gastos de um ciclo (CSV e PDF).

O PDF e montado em memoria e devolvido ao client; nada e persistido no bucket.
As miniaturas dos comprovantes sao baixadas em paralelo, porque o gargalo do
export e a latencia do S3, nao a CPU de montar o documento.
"""

import csv
import io
import logging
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
from services import storage_service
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


def _agora_brasil() -> datetime:
    return datetime.now(timezone.utc).astimezone(FUSO_BRASIL)


def _rotulo_categoria(categoria) -> str:
    nome = getattr(categoria, "name", None) or str(categoria or "")
    return ROTULOS_CATEGORIA.get(nome, nome.title() if nome else "-")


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


def _texto_moeda_original(gasto: models.Gasto) -> str | None:
    if (
        not gasto.moeda_original
        or gasto.valor_original is None
        or gasto.cotacao is None
    ):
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
    if (
        not gasto.moeda_original
        or gasto.valor_original is None
        or gasto.cotacao is None
    ):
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


def gerar_csv(ciclo: models.Ciclo) -> bytes:
    """Uma linha por gasto, com o dia repetido para facilitar filtro/pivot.

    Usa `;` e BOM porque o Excel em pt-BR abre CSV com virgula numa unica coluna
    e perde os acentos sem o BOM.
    """
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";", quoting=csv.QUOTE_MINIMAL)

    writer.writerow(["Ciclo", _celula_csv(ciclo.titulo)])
    writer.writerow(["Período", _celula_csv(ciclo.periodo)])
    writer.writerow(["Valor total", _valor_csv(ciclo.valor_total)])
    writer.writerow(["Gasto total", _valor_csv(ciclo.gasto_total)])
    writer.writerow(["Diária", _valor_csv(ciclo.diaria)])
    writer.writerow([])
    writer.writerow([
        "Data", "Saldo do dia", "Título", "Categoria", "Valor", "Tem comprovante",
        "Moeda", "Valor original", "Cotação",
    ])

    for dia in _dias_ordenados(ciclo):
        saldo = _valor_csv(dia.saldo)
        for gasto in _gastos_do_dia(dia):
            writer.writerow([
                _data(data_do_dia(dia)),
                saldo,
                _celula_csv(gasto.titulo),
                _rotulo_categoria(gasto.categoria),
                _valor_csv(gasto.valor),
                "sim" if gasto.comprovante_key else "não",
            ] + _campos_moeda_csv(gasto))

    return buffer.getvalue().encode("utf-8-sig")


def _baixar_thumbs(ciclo: models.Ciclo) -> dict[str, bytes]:
    """Baixa as miniaturas em paralelo, indexadas por comprovante_key."""
    keys = [
        gasto.comprovante_key
        for dia in _dias_ordenados(ciclo)
        for gasto in _gastos_do_dia(dia)
        if gasto.comprovante_key
    ]

    if not keys or not storage_service.esta_configurado():
        return {}

    with ThreadPoolExecutor(max_workers=min(MAX_DOWNLOADS_PARALELOS, len(keys))) as pool:
        resultados = pool.map(storage_service.carregar_thumb, keys)

    return {key: dados for key, dados in zip(keys, resultados) if dados}


def _celula_valor(gasto: models.Gasto, estilos) -> Paragraph:
    texto = _moeda(gasto.valor)
    original = _texto_moeda_original(gasto)
    if original:
        texto += f'<br/><font size="6" color="#666666">{escape(original)}</font>'
    return Paragraph(texto, estilos["valor"])


def _celula_comprovante(gasto: models.Gasto, thumbs: dict[str, bytes], modo: str, estilos):
    if modo == COMPROVANTE_NENHUM or not gasto.comprovante_key:
        return Paragraph("-", estilos["celula"])

    if modo == COMPROVANTE_LINK:
        url = storage_service.url_do_comprovante(gasto.comprovante_key)
        if not url:
            return Paragraph("-", estilos["celula"])
        rotulo = "Ver PDF" if storage_service.e_pdf(gasto.comprovante_key) else "Ver imagem"
        return Paragraph(f'<link href={quoteattr(url)} color="blue">{rotulo}</link>', estilos["celula"])

    dados = thumbs.get(gasto.comprovante_key)
    if not dados:
        return Paragraph("(indisponível)", estilos["celula"])

    try:
        leitor = ImageReader(io.BytesIO(dados))
        largura, altura = leitor.getSize()
        escala = min(COMPROVANTE_LARGURA_MAX / largura, COMPROVANTE_ALTURA_MAX / altura)
        imagem = Image(io.BytesIO(dados), width=largura * escala, height=altura * escala)
    except Exception as erro:
        logger.warning(
            "Falha ao embutir comprovante %s: %s", gasto.comprovante_key, type(erro).__name__
        )
        return Paragraph("(indisponível)", estilos["celula"])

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


def _tabela_resumo(ciclo: models.Ciclo, total_gastos: int, estilos) -> Table:
    dados = [[
        Paragraph("<b>Total de gastos</b><br/>" + _moeda(ciclo.gasto_total), estilos["celula"]),
        Paragraph(f"<b>Quantidade</b><br/>{total_gastos}", estilos["celula"]),
        Paragraph("<b>Valor previsto</b><br/>" + _moeda(ciclo.valor_total), estilos["celula"]),
        Paragraph("<b>Diária</b><br/>" + _moeda(ciclo.diaria), estilos["celula"]),
    ]]
    tabela = Table(dados, colWidths=[45 * mm] * 4)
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
) -> bytes:
    estilos = _estilos()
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

    indice = 0
    totais_categoria: dict[str, Decimal] = {}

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
            totais_categoria[rotulo] = totais_categoria.get(rotulo, Decimal(0)) + Decimal(
                gasto.valor or 0
            )

            linhas.append([
                Paragraph(str(indice), estilos["celula"]),
                Paragraph(_data(data_do_dia(dia)), estilos["celula"]),
                Paragraph(escape(gasto.titulo or "-"), estilos["celulaNegrito"]),
                Paragraph(rotulo, estilos["celula"]),
                _celula_valor(gasto, estilos),
                _celula_comprovante(gasto, thumbs, comprovantes, estilos),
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
        _tabela_resumo(ciclo, indice, estilos),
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
