"""Medição local do acerto da leitura por IA com notas reais.

Uso, com a pasta `notas_reais/` na raiz do repositório (ela fica no
`.gitignore`):

    cd Python && python -m scripts.medir_leitura ../notas_reais

A pasta precisa ter um `gabarito.csv`. Formato (uma linha por comprovante;
para fatura, uma linha por lançamento com `arquivo` repetido):

    tipo,arquivo,titulo,valor,categoria,compras,total,senha
    comprovante,nota-1.jpg,Padaria Central,45.90,ALIMENTACAO,,,
    fatura,fatura-1.pdf,,10.00,,2,30.00,senha-opcional
    fatura,fatura-1.pdf,,20.00,,,,

`tipo` é opcional: linha com `compras`/`total` entra como fatura e as demais
como comprovante. `senha` também é opcional e só serve para abrir PDF
protegido. A saída tem só taxas, médias de tokens/custo e as linhas do
gabarito cujo título precisa de revisão manual — nunca nome de arquivo,
título, valor, descrição, conteúdo lido ou senha.

Os preços padrão são os do Haiku 5.5 (US$ 0,10/0,50 por milhão de tokens de
entrada/saída). Para medir outro modelo, passe `--preco-entrada-milhao` e
`--preco-saida-milhao` (Sonnet 5.5: 2 e 10).
"""

import argparse
import csv
import importlib
import re
import sys
import unicodedata
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Callable, Mapping

from dotenv import load_dotenv

from enums.categoria_enum import Categoria

PRECO_ENTRADA_PADRAO = Decimal("0.10")
PRECO_SAIDA_PADRAO = Decimal("0.50")
CENTAVO = Decimal("0.01")
MILHAO = Decimal("1000000")

_RE_MILHAR_PONTO = re.compile(r"^-?[1-9]\d{0,2}(\.\d{3})+$")
_RE_MILHAR_VIRGULA = re.compile(r"^-?[1-9]\d{0,2}(,\d{3})+$")
_RE_NAO_ALFANUMERICO = re.compile(r"[^a-z0-9]+")

_ALIASES = {
    "arquivo": "arquivo",
    "file": "arquivo",
    "nome_arquivo": "arquivo",
    "tipo": "tipo",
    "titulo": "titulo",
    "valor": "valor",
    "categoria": "categoria",
    "compras": "compras",
    "numero_compras": "compras",
    "n_compras": "compras",
    "n_de_compras": "compras",
    "qtd_compras": "compras",
    "quantidade_compras": "compras",
    "total": "total",
    "total_fatura": "total",
    "valor_total": "total",
    "senha": "senha",
}


class ErroGabarito(ValueError):
    """Gabarito inválido; a mensagem nunca traz o conteúdo da linha."""


class ErroLeituraMedida(Exception):
    """Leitura falhou depois de uma chamada à IA; carrega o uso para o custo."""

    def __init__(self, uso: "Uso | None" = None):
        super().__init__("leitura falhou")
        self.uso = uso


@dataclass(frozen=True)
class Uso:
    tokens_entrada: int
    tokens_saida: int


@dataclass(frozen=True)
class ComprovanteEsperado:
    arquivo: str
    titulo: str
    valor: Decimal
    categoria: str
    linha: int


@dataclass(frozen=True)
class FaturaEsperada:
    arquivo: str
    total: Decimal
    numero_compras: int
    valores: tuple[Decimal, ...]
    senha: str | None
    linhas: tuple[int, ...]


@dataclass(frozen=True)
class DependenciasClaude:
    claude_client: Any
    ocr_service: Any
    fatura_ia_service: Any
    fatura_arquivo_service: Any


@dataclass
class MedicaoComprovantes:
    total: int = 0
    valor_exato: int = 0
    categoria_certa: int = 0
    titulo_aceito: int = 0
    erros: int = 0
    arquivos_ausentes: int = 0
    usos: list[Uso] = field(default_factory=list)
    titulos_divergentes: list[int] = field(default_factory=list)


@dataclass
class MedicaoFaturas:
    total: int = 0
    soma_confere: int = 0
    numero_compras_igual: int = 0
    total_certo: int = 0
    valores_certos: int = 0
    valores_esperados: int = 0
    erros: int = 0
    arquivos_ausentes: int = 0
    usos: list[Uso] = field(default_factory=list)


LeitorComprovante = Callable[[bytes], tuple[Any, Uso | None]]
LeitorFatura = Callable[[bytes, str | None], tuple[Any, Uso | None]]


@dataclass(frozen=True)
class _LinhaGabarito:
    numero: int
    campos: dict[str, str]


def _sem_acentos(texto: str) -> str:
    decomposto = unicodedata.normalize("NFKD", texto)
    return "".join(c for c in decomposto if not unicodedata.combining(c))


def _chave(texto: str) -> str:
    return _RE_NAO_ALFANUMERICO.sub("_", _sem_acentos(texto).lower()).strip("_")


def _campo(linha: _LinhaGabarito, nome: str) -> str:
    return linha.campos.get(nome, "").strip()


def _decimal_do_texto(texto: str) -> Decimal | None:
    texto = texto.strip().replace("R$", "").replace(" ", "")
    if not texto:
        return None
    if _RE_MILHAR_PONTO.match(texto):
        texto = texto.replace(".", "")
    elif _RE_MILHAR_VIRGULA.match(texto):
        texto = texto.replace(",", "")
    elif "," in texto and "." in texto:
        if texto.rfind(",") > texto.rfind("."):
            texto = texto.replace(".", "").replace(",", ".")
        else:
            texto = texto.replace(",", "")
    elif "," in texto:
        texto = texto.replace(",", ".")
    try:
        numero = Decimal(texto)
    except InvalidOperation:
        return None
    if not numero.is_finite():
        return None
    return numero.quantize(CENTAVO, rounding=ROUND_HALF_UP)


def _decimal_obrigatorio(texto: str, linha: int, coluna: str) -> Decimal:
    numero = _decimal_do_texto(texto)
    if numero is None:
        raise ErroGabarito(f"linha {linha}: {coluna} inválido")
    return numero


def _inteiro_obrigatorio(texto: str, linha: int, coluna: str) -> int:
    try:
        numero = int(texto.strip())
    except ValueError:
        raise ErroGabarito(f"linha {linha}: {coluna} inválido") from None
    if numero <= 0:
        raise ErroGabarito(f"linha {linha}: {coluna} inválido")
    return numero


def _categoria(texto: str, linha: int) -> str:
    valor = texto.strip().upper()
    if valor not in {c.value for c in Categoria}:
        raise ErroGabarito(f"linha {linha}: categoria inválida")
    return valor


def _tipo_explicito(linha: _LinhaGabarito) -> str | None:
    bruto = _campo(linha, "tipo")
    if not bruto:
        return None
    tipo = _chave(bruto)
    if tipo in {"fatura", "invoice"}:
        return "fatura"
    if tipo in {"comprovante", "nota", "recibo", "receipt"}:
        return "comprovante"
    raise ErroGabarito(f"linha {linha.numero}: tipo inválido")


def carregar_gabarito(caminho: Path) -> tuple[list[ComprovanteEsperado], list[FaturaEsperada]]:
    """Lê o gabarito sem propagar conteúdo em mensagens de erro."""
    if not caminho.is_file():
        raise ErroGabarito("gabarito.csv não encontrado")

    try:
        with caminho.open("r", encoding="utf-8-sig", newline="") as arquivo:
            amostra = arquivo.read(4096)
            arquivo.seek(0)
            cabecalho = next((linha for linha in amostra.splitlines() if linha.strip()), "")
            delimitador = ";" if cabecalho.count(";") > cabecalho.count(",") else ","
            leitor = csv.DictReader(arquivo, delimiter=delimitador)
            linhas: list[_LinhaGabarito] = []
            for numero, bruta in enumerate(leitor, start=2):
                campos: dict[str, str] = {}
                for cabecalho, valor in bruta.items():
                    if cabecalho is None:
                        continue
                    canonico = _ALIASES.get(_chave(cabecalho))
                    if canonico and canonico not in campos:
                        campos[canonico] = (valor or "").strip()
                if not any(campos.values()):
                    continue
                if not campos.get("arquivo"):
                    raise ErroGabarito(f"linha {numero}: arquivo ausente")
                linhas.append(_LinhaGabarito(numero=numero, campos=campos))
    except UnicodeDecodeError:
        raise ErroGabarito("gabarito.csv não é UTF-8") from None
    except csv.Error:
        raise ErroGabarito("gabarito.csv inválido") from None

    if not linhas:
        raise ErroGabarito("gabarito.csv sem linhas")

    tipos_por_arquivo: dict[str, str] = {}
    for linha in linhas:
        tipo = _tipo_explicito(linha)
        if tipo is None and (_campo(linha, "compras") or _campo(linha, "total")):
            tipo = "fatura"
        if tipo is None:
            continue
        arquivo = _campo(linha, "arquivo")
        anterior = tipos_por_arquivo.setdefault(arquivo, tipo)
        if anterior != tipo:
            raise ErroGabarito(f"linha {linha.numero}: arquivo com tipos divergentes")

    comprovantes: list[ComprovanteEsperado] = []
    comprovantes_vistos: set[str] = set()
    grupos: dict[str, list[_LinhaGabarito]] = {}
    ordem_faturas: list[str] = []

    for linha in linhas:
        arquivo = _campo(linha, "arquivo")
        tipo = tipos_por_arquivo.get(arquivo)
        if tipo is None:
            tipo = "fatura" if _campo(linha, "compras") or _campo(linha, "total") else "comprovante"

        if tipo == "comprovante":
            if arquivo in comprovantes_vistos or arquivo in grupos:
                raise ErroGabarito(f"linha {linha.numero}: comprovante repetido")
            titulo = _campo(linha, "titulo")
            if not titulo:
                raise ErroGabarito(f"linha {linha.numero}: título ausente")
            comprovantes.append(
                ComprovanteEsperado(
                    arquivo=arquivo,
                    titulo=titulo,
                    valor=_decimal_obrigatorio(_campo(linha, "valor"), linha.numero, "valor"),
                    categoria=_categoria(_campo(linha, "categoria"), linha.numero),
                    linha=linha.numero,
                )
            )
            comprovantes_vistos.add(arquivo)
            continue

        if arquivo in comprovantes_vistos:
            raise ErroGabarito(f"linha {linha.numero}: arquivo com tipos divergentes")
        if arquivo not in grupos:
            grupos[arquivo] = []
            ordem_faturas.append(arquivo)
        grupos[arquivo].append(linha)

    faturas: list[FaturaEsperada] = []
    for arquivo in ordem_faturas:
        linhas_fatura = grupos[arquivo]
        numeros = tuple(linha.numero for linha in linhas_fatura)
        textos_total = [_campo(linha, "total") for linha in linhas_fatura if _campo(linha, "total")]
        if not textos_total:
            raise ErroGabarito(f"linha {numeros[0]}: total da fatura ausente")
        if len(set(textos_total)) > 1:
            raise ErroGabarito(f"linha {numeros[0]}: total divergente entre linhas da fatura")
        total = _decimal_obrigatorio(textos_total[0], numeros[0], "total")

        textos_compras = [
            _campo(linha, "compras") for linha in linhas_fatura if _campo(linha, "compras")
        ]
        if len(set(textos_compras)) > 1:
            raise ErroGabarito(f"linha {numeros[0]}: número de compras divergente")
        valores = tuple(
            _decimal_obrigatorio(_campo(linha, "valor"), linha.numero, "valor")
            for linha in linhas_fatura
            if _campo(linha, "valor")
        )
        if textos_compras:
            numero_compras = _inteiro_obrigatorio(textos_compras[0], numeros[0], "compras")
        elif valores:
            numero_compras = len(valores)
        else:
            raise ErroGabarito(f"linha {numeros[0]}: número de compras ausente")
        if valores and len(valores) != numero_compras:
            raise ErroGabarito(f"linha {numeros[0]}: valores não batem com o número de compras")

        senhas = {_campo(linha, "senha") for linha in linhas_fatura if _campo(linha, "senha")}
        if len(senhas) > 1:
            raise ErroGabarito(f"linha {numeros[0]}: senhas divergentes na fatura")
        faturas.append(
            FaturaEsperada(
                arquivo=arquivo,
                total=total,
                numero_compras=numero_compras,
                valores=valores,
                senha=next(iter(senhas), None),
                linhas=numeros,
            )
        )

    return comprovantes, faturas


def _arquivo_na_pasta(pasta: Path, nome: str) -> Path:
    base = pasta.resolve()
    destino = (base / nome).resolve()
    try:
        destino.relative_to(base)
    except ValueError:
        raise ErroGabarito("gabarito aponta para arquivo fora da pasta") from None
    return destino


def _decimal_lido(valor: Any) -> Decimal | None:
    if valor is None or isinstance(valor, bool):
        return None
    if isinstance(valor, Decimal):
        numero = valor
    else:
        try:
            numero = Decimal(str(valor))
        except (InvalidOperation, ValueError):
            return None
    if not numero.is_finite():
        return None
    return numero.quantize(CENTAVO, rounding=ROUND_HALF_UP)


def _valor_do_objeto(objeto: Any, nome: str) -> Any:
    if isinstance(objeto, Mapping):
        return objeto.get(nome)
    return getattr(objeto, nome, None)


def _normalizar_titulo(texto: Any) -> str:
    return " ".join(_RE_NAO_ALFANUMERICO.sub(" ", _sem_acentos(str(texto or "")).lower()).split())


def _registrar_uso(usos: list[Uso], uso: Uso | None) -> None:
    if uso is not None:
        usos.append(uso)


def medir_comprovantes(
    esperados: list[ComprovanteEsperado],
    pasta: Path,
    leitor: LeitorComprovante,
) -> MedicaoComprovantes:
    medicao = MedicaoComprovantes()
    for esperado in esperados:
        medicao.total += 1
        caminho = _arquivo_na_pasta(pasta, esperado.arquivo)
        try:
            conteudo = caminho.read_bytes()
        except FileNotFoundError:
            medicao.erros += 1
            medicao.arquivos_ausentes += 1
            continue
        except OSError:
            medicao.erros += 1
            continue

        try:
            lido, uso = leitor(conteudo)
        except ErroLeituraMedida as erro:
            medicao.erros += 1
            _registrar_uso(medicao.usos, erro.uso)
            continue
        except Exception:
            medicao.erros += 1
            continue
        _registrar_uso(medicao.usos, uso)

        if _decimal_lido(_valor_do_objeto(lido, "valor")) == esperado.valor:
            medicao.valor_exato += 1
        categoria_lida = _valor_do_objeto(lido, "categoria")
        if str(getattr(categoria_lida, "value", categoria_lida) or "").upper() == esperado.categoria:
            medicao.categoria_certa += 1
        if _normalizar_titulo(_valor_do_objeto(lido, "titulo")) == _normalizar_titulo(esperado.titulo):
            medicao.titulo_aceito += 1
        else:
            medicao.titulos_divergentes.append(esperado.linha)
    return medicao


def medir_faturas(
    esperadas: list[FaturaEsperada],
    pasta: Path,
    leitor: LeitorFatura,
) -> MedicaoFaturas:
    medicao = MedicaoFaturas()
    for esperada in esperadas:
        medicao.total += 1
        medicao.valores_esperados += len(esperada.valores)
        caminho = _arquivo_na_pasta(pasta, esperada.arquivo)
        try:
            conteudo = caminho.read_bytes()
        except FileNotFoundError:
            medicao.erros += 1
            medicao.arquivos_ausentes += 1
            continue
        except OSError:
            medicao.erros += 1
            continue

        try:
            lida, uso = leitor(conteudo, esperada.senha)
        except ErroLeituraMedida as erro:
            medicao.erros += 1
            _registrar_uso(medicao.usos, erro.uso)
            continue
        except Exception:
            medicao.erros += 1
            continue
        _registrar_uso(medicao.usos, uso)

        if _valor_do_objeto(lida, "soma_confere") is True:
            medicao.soma_confere += 1
        compras_objeto = _valor_do_objeto(lida, "compras") or []
        try:
            compras = list(compras_objeto)
        except TypeError:
            compras = []
        if len(compras) == esperada.numero_compras:
            medicao.numero_compras_igual += 1
        if _decimal_lido(_valor_do_objeto(lida, "total_fatura")) == esperada.total:
            medicao.total_certo += 1

        valores_lidos = [
            valor
            for valor in (_decimal_lido(_valor_do_objeto(compra, "valor")) for compra in compras)
            if valor is not None
        ]
        corretos = Counter(esperada.valores) & Counter(valores_lidos)
        medicao.valores_certos += sum(corretos.values())
    return medicao


def _taxa(nome: str, acertos: int, total: int) -> str:
    return f"{nome}: {acertos}/{total} ({100 * acertos / total:.1f}%)"


def _custo(uso: Uso, preco_entrada: Decimal, preco_saida: Decimal) -> Decimal:
    return (
        Decimal(uso.tokens_entrada) * preco_entrada
        + Decimal(uso.tokens_saida) * preco_saida
    ) / MILHAO


def _media_custo(usos: list[Uso], preco_entrada: Decimal, preco_saida: Decimal) -> Decimal:
    return sum((_custo(uso, preco_entrada, preco_saida) for uso in usos), Decimal("0")) / len(usos)


def _fmt_custo(valor: Decimal) -> str:
    return f"{valor.quantize(Decimal('0.000001'), rounding=ROUND_HALF_UP):f}"


def _acrescentar_uso(
    linhas: list[str],
    prefixo: str,
    usos: list[Uso],
    preco_entrada: Decimal,
    preco_saida: Decimal,
) -> None:
    if not usos:
        linhas.append(f"{prefixo}_uso_medido: 0 chamadas")
        return
    linhas.append(f"{prefixo}_tokens_entrada_medio: {sum(u.tokens_entrada for u in usos) / len(usos):.1f}")
    linhas.append(f"{prefixo}_tokens_saida_medio: {sum(u.tokens_saida for u in usos) / len(usos):.1f}")
    linhas.append(f"{prefixo}_custo_medio_usd: {_fmt_custo(_media_custo(usos, preco_entrada, preco_saida))}")


def formatar_medicao(
    comprovantes: MedicaoComprovantes,
    faturas: MedicaoFaturas,
    preco_entrada: Decimal = PRECO_ENTRADA_PADRAO,
    preco_saida: Decimal = PRECO_SAIDA_PADRAO,
) -> str:
    """Resumo agregado; o único identificador é a linha do gabarito."""
    linhas: list[str] = []
    if comprovantes.total:
        linhas.append(f"comprovantes: {comprovantes.total}")
        linhas.append(_taxa("comprovante_valor_exato", comprovantes.valor_exato, comprovantes.total))
        linhas.append(_taxa("comprovante_categoria_certa", comprovantes.categoria_certa, comprovantes.total))
        linhas.append(_taxa("comprovante_titulo_aceito", comprovantes.titulo_aceito, comprovantes.total))
        linhas.append(f"comprovante_erros: {comprovantes.erros}")
        if comprovantes.arquivos_ausentes:
            linhas.append(f"comprovante_arquivos_ausentes: {comprovantes.arquivos_ausentes}")
        for linha in comprovantes.titulos_divergentes:
            linhas.append(f"comprovante_titulo_divergente: linha {linha} do gabarito")
        _acrescentar_uso(linhas, "comprovante", comprovantes.usos, preco_entrada, preco_saida)

    if faturas.total:
        linhas.append(f"faturas: {faturas.total}")
        linhas.append(_taxa("fatura_soma_confere", faturas.soma_confere, faturas.total))
        linhas.append(_taxa("fatura_numero_compras_igual", faturas.numero_compras_igual, faturas.total))
        linhas.append(_taxa("fatura_total_certo", faturas.total_certo, faturas.total))
        if faturas.valores_esperados:
            linhas.append(_taxa("fatura_valor_por_compra_certo", faturas.valores_certos, faturas.valores_esperados))
        else:
            linhas.append("fatura_valor_por_compra_certo: sem gabarito detalhado")
        linhas.append(f"fatura_erros: {faturas.erros}")
        if faturas.arquivos_ausentes:
            linhas.append(f"fatura_arquivos_ausentes: {faturas.arquivos_ausentes}")
        _acrescentar_uso(linhas, "fatura", faturas.usos, preco_entrada, preco_saida)

    usos = comprovantes.usos + faturas.usos
    if usos:
        linhas.append(f"custo_medio_geral_usd: {_fmt_custo(_media_custo(usos, preco_entrada, preco_saida))}")
    return "\n".join(linhas)


def _dependencias_claude() -> DependenciasClaude:
    load_dotenv()
    try:
        return DependenciasClaude(
            claude_client=importlib.import_module("services.claude_client"),
            ocr_service=importlib.import_module("services.ocr_service"),
            fatura_ia_service=importlib.import_module("services.fatura_ia_service"),
            fatura_arquivo_service=importlib.import_module("services.fatura_arquivo_service"),
        )
    except ModuleNotFoundError:
        raise RuntimeError(
            "a medição depende da troca da leitura para o Claude no servidor"
        ) from None


@contextmanager
def _usos_claude(claude_client):
    original = claude_client.ler_json
    registros: list[Uso] = []

    def ler_json_espiando(*args, **kwargs):
        resposta = original(*args, **kwargs)
        registros.append(
            Uso(
                tokens_entrada=getattr(resposta, "tokens_entrada", None) or 0,
                tokens_saida=getattr(resposta, "tokens_saida", None) or 0,
            )
        )
        return resposta

    claude_client.ler_json = ler_json_espiando
    try:
        yield registros
    finally:
        claude_client.ler_json = original


def _somar_usos(registros: list[Uso]) -> Uso | None:
    if not registros:
        return None
    return Uso(
        tokens_entrada=sum(registro.tokens_entrada for registro in registros),
        tokens_saida=sum(registro.tokens_saida for registro in registros),
    )


def _ler_comprovante_producao(conteudo: bytes, deps: DependenciasClaude) -> tuple[Any, Uso | None]:
    with _usos_claude(deps.claude_client) as registros:
        try:
            lido = deps.ocr_service.extrair_gasto_da_imagem(conteudo)
        except Exception as erro:
            raise ErroLeituraMedida(_somar_usos(registros)) from erro
    return lido, _somar_usos(registros)


def _ler_fatura_producao(
    conteudo: bytes,
    senha: str | None,
    deps: DependenciasClaude,
) -> tuple[Any, Uso | None]:
    with _usos_claude(deps.claude_client) as registros:
        try:
            pdf = deps.fatura_arquivo_service.desproteger_pdf(conteudo, senha)
            bruta = deps.fatura_ia_service.ler_fatura_pdf(pdf)
            lida = deps.fatura_arquivo_service.montar_fatura_lida(bruta)
        except Exception as erro:
            raise ErroLeituraMedida(_somar_usos(registros)) from erro
    return lida, _somar_usos(registros)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Mede o acerto da leitura por IA sem imprimir conteúdo.")
    parser.add_argument("pasta", nargs="?", default="notas_reais", help="pasta com gabarito.csv e as notas")
    parser.add_argument("--gabarito", help="caminho do gabarito.csv (padrão: dentro da pasta)")
    parser.add_argument("--preco-entrada-milhao", type=Decimal, default=PRECO_ENTRADA_PADRAO)
    parser.add_argument("--preco-saida-milhao", type=Decimal, default=PRECO_SAIDA_PADRAO)
    return parser


def main(
    argv: list[str] | None = None,
    *,
    leitor_comprovante: LeitorComprovante | None = None,
    leitor_fatura: LeitorFatura | None = None,
) -> int:
    args = _parser().parse_args(argv)
    pasta = Path(args.pasta)
    if not pasta.is_dir():
        print("erro: pasta de notas não encontrada")
        return 2
    caminho_gabarito = Path(args.gabarito) if args.gabarito else pasta / "gabarito.csv"

    try:
        comprovantes, faturas = carregar_gabarito(caminho_gabarito)
    except ErroGabarito as erro:
        print(f"erro no gabarito: {erro}")
        return 2

    if leitor_comprovante is None or leitor_fatura is None:
        try:
            deps = _dependencias_claude()
        except RuntimeError as erro:
            print(f"erro: {erro}")
            return 2

        def _comprovante_padrao(conteudo: bytes) -> tuple[Any, Uso | None]:
            return _ler_comprovante_producao(conteudo, deps)

        def _fatura_padrao(conteudo: bytes, senha: str | None) -> tuple[Any, Uso | None]:
            return _ler_fatura_producao(conteudo, senha, deps)

        leitor_comprovante = leitor_comprovante or _comprovante_padrao
        leitor_fatura = leitor_fatura or _fatura_padrao

    try:
        medicao_comprovantes = medir_comprovantes(comprovantes, pasta, leitor_comprovante)
        medicao_faturas = medir_faturas(faturas, pasta, leitor_fatura)
    except ErroGabarito as erro:
        print(f"erro no gabarito: {erro}")
        return 2
    print(formatar_medicao(medicao_comprovantes, medicao_faturas, args.preco_entrada_milhao, args.preco_saida_milhao))
    return 0


if __name__ == "__main__":
    sys.exit(main())
