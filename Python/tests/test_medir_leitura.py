"""Testes de `scripts/medir_leitura.py`.

O Claude é sempre falso: os leitores injetados devolvem respostas fixas e os
testes do adaptador de produção usam módulos falsos em `sys.modules`. Nenhum
teste chama a API nem precisa de imagem/PDF de verdade.
"""

import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import medir_leitura as ml


SENHA_SENTINELA = "senha-fatura-SENTINELA-nao-imprimir"
TITULO_SENTINELA = "Padaria Central SENTINELA"
DESCRICAO_SENTINELA = "Compra Secreta SENTINELA"


class ClaudeFalso:
    """Leitor determinístico pela identidade dos bytes do arquivo temporário."""

    def __init__(self):
        self.senhas_recebidas = []

    def comprovante(self, conteudo: bytes):
        if conteudo == b"nota-a":
            return (
                {
                    "titulo": "padaria central sentinelA",
                    "valor": 45.90,
                    "categoria": "ALIMENTACAO",
                },
                ml.Uso(tokens_entrada=1000, tokens_saida=100),
            )
        if conteudo == b"nota-b":
            return (
                {
                    "titulo": "Estabelecimento Divergente SENTINELA",
                    "valor": 30.10,
                    "categoria": "TRANSPORTE",
                },
                ml.Uso(tokens_entrada=2000, tokens_saida=100),
            )
        raise RuntimeError("Claude falso sem resposta")

    def fatura(self, conteudo: bytes, senha: str | None):
        assert conteudo == b"fatura"
        self.senhas_recebidas.append(senha)
        return (
            SimpleNamespace(
                soma_confere=True,
                total_fatura=Decimal("30.00"),
                compras=[
                    SimpleNamespace(valor=Decimal("10.00"), descricao=DESCRICAO_SENTINELA),
                    SimpleNamespace(valor=Decimal("20.00"), descricao=DESCRICAO_SENTINELA),
                ],
            ),
            ml.Uso(tokens_entrada=10000, tokens_saida=2000),
        )


def _pasta_medicao(tmp_path: Path) -> Path:
    (tmp_path / "nota-a.jpg").write_bytes(b"nota-a")
    (tmp_path / "nota-b.jpg").write_bytes(b"nota-b")
    (tmp_path / "nota-c.jpg").write_bytes(b"nota-c")
    (tmp_path / "fat.pdf").write_bytes(b"fatura")
    (tmp_path / "gabarito.csv").write_text(
        "tipo,arquivo,titulo,valor,categoria,compras,total,senha\n"
        f"comprovante,nota-a.jpg,{TITULO_SENTINELA},45.90,ALIMENTACAO,,,\n"
        "comprovante,nota-b.jpg,Uber Viagem SENTINELA,32.10,TRANSPORTE,,,\n"
        "comprovante,nota-c.jpg,Mercado Bom SENTINELA,10.00,COMPRAS,,,\n"
        f"fatura,fat.pdf,,10.00,,2,30.00,{SENHA_SENTINELA}\n"
        "fatura,fat.pdf,,20.00,,,,\n",
        encoding="utf-8",
    )
    return tmp_path


def test_medicao_com_claude_falso_confere_taxas_custo_e_privacidade(tmp_path, capsys):
    pasta = _pasta_medicao(tmp_path)
    claude = ClaudeFalso()

    assert ml.main(
        [str(pasta)],
        leitor_comprovante=claude.comprovante,
        leitor_fatura=claude.fatura,
    ) == 0

    saida = capsys.readouterr().out
    assert "comprovantes: 3" in saida
    assert "comprovante_valor_exato: 1/3 (33.3%)" in saida
    assert "comprovante_categoria_certa: 2/3 (66.7%)" in saida
    assert "comprovante_titulo_aceito: 1/3 (33.3%)" in saida
    assert "comprovante_erros: 1" in saida
    assert "comprovante_titulo_divergente: linha 3 do gabarito" in saida
    assert "comprovante_tokens_entrada_medio: 1500.0" in saida
    assert "comprovante_tokens_saida_medio: 100.0" in saida
    assert "comprovante_custo_medio_usd: 0.000200" in saida

    assert "faturas: 1" in saida
    assert "fatura_soma_confere: 1/1 (100.0%)" in saida
    assert "fatura_numero_compras_igual: 1/1 (100.0%)" in saida
    assert "fatura_total_certo: 1/1 (100.0%)" in saida
    assert "fatura_valor_por_compra_certo: 2/2 (100.0%)" in saida
    assert "fatura_custo_medio_usd: 0.002000" in saida
    assert "custo_medio_geral_usd: 0.000800" in saida

    proibidos = [
        TITULO_SENTINELA,
        "padaria central sentinelA",
        "Uber Viagem SENTINELA",
        "Mercado Bom SENTINELA",
        "Estabelecimento Divergente SENTINELA",
        DESCRICAO_SENTINELA,
        SENHA_SENTINELA,
        "45.90",
        "45,90",
        "32.10",
        "32,10",
        "30.10",
        "30,10",
        "10.00",
        "10,00",
        "20.00",
        "20,00",
        "30.00",
        "30,00",
        "nota-a.jpg",
        "nota-b.jpg",
        "nota-c.jpg",
        "fat.pdf",
    ]
    for texto in proibidos:
        assert texto not in saida
    assert claude.senhas_recebidas == [SENHA_SENTINELA]


def test_gabarito_sem_tipo_inferencia_agrupa_fatura_e_aceita_virgula(tmp_path):
    (tmp_path / "gabarito.csv").write_text(
        "arquivo,titulo,valor,categoria,compras,total\n"
        'nota.jpg,"Título qualquer","1.234,56",OUTROS,,\n'
        'fat.pdf,,"10,00",,2,"30,00"\n'
        'fat.pdf,,"20,00",,,\n',
        encoding="utf-8",
    )

    comprovantes, faturas = ml.carregar_gabarito(tmp_path / "gabarito.csv")

    assert len(comprovantes) == 1
    assert comprovantes[0].valor == Decimal("1234.56")
    assert len(faturas) == 1
    assert faturas[0].numero_compras == 2
    assert faturas[0].total == Decimal("30.00")
    assert faturas[0].valores == (Decimal("10.00"), Decimal("20.00"))


@pytest.mark.parametrize("valor", ["1.500", "1,500", "1,5"])
def test_valor_do_gabarito_sem_duas_casas_da_erro_com_a_linha(tmp_path, valor):
    (tmp_path / "gabarito.csv").write_text(
        "arquivo,titulo,valor,categoria\n"
        f'nota.jpg,Título qualquer,"{valor}",OUTROS\n',
        encoding="utf-8",
    )

    with pytest.raises(ml.ErroGabarito) as erro:
        ml.carregar_gabarito(tmp_path / "gabarito.csv")

    assert "linha 2" in str(erro.value)
    assert "valor inválido" in str(erro.value)


@pytest.mark.parametrize(
    "valor,esperado",
    [
        ("1.500,00", Decimal("1500.00")),
        ("1500,00", Decimal("1500.00")),
        ("1500.00", Decimal("1500.00")),
        ("12,34", Decimal("12.34")),
    ],
)
def test_valor_do_gabarito_com_duas_casas_e_milhar_opcional(tmp_path, valor, esperado):
    (tmp_path / "gabarito.csv").write_text(
        "arquivo,titulo,valor,categoria\n"
        f'nota.jpg,Título qualquer,"{valor}",OUTROS\n',
        encoding="utf-8",
    )

    comprovantes, _ = ml.carregar_gabarito(tmp_path / "gabarito.csv")

    assert comprovantes[0].valor == esperado


@pytest.mark.parametrize("tipo", ["invoice", "receipt"])
def test_tipo_do_gabarito_em_ingles_da_erro(tmp_path, tipo):
    (tmp_path / "gabarito.csv").write_text(
        "tipo,arquivo,titulo,valor,categoria\n"
        f'{tipo},nota.jpg,Título qualquer,"12,34",OUTROS\n',
        encoding="utf-8",
    )

    with pytest.raises(ml.ErroGabarito) as erro:
        ml.carregar_gabarito(tmp_path / "gabarito.csv")

    assert "linha 2" in str(erro.value)
    assert "tipo inválido" in str(erro.value)


def test_coluna_file_do_gabarito_da_erro_de_coluna(tmp_path):
    (tmp_path / "gabarito.csv").write_text(
        "file,titulo,valor,categoria\n"
        'nota.jpg,Título qualquer,"12,34",OUTROS\n',
        encoding="utf-8",
    )

    with pytest.raises(ml.ErroGabarito) as erro:
        ml.carregar_gabarito(tmp_path / "gabarito.csv")

    mensagem = str(erro.value)
    assert "linha 1" in mensagem
    assert "coluna" in mensagem


def test_erro_do_gabarito_nao_repete_conteudo(tmp_path):
    (tmp_path / "gabarito.csv").write_text(
        "tipo,arquivo,titulo,valor,categoria\n"
        f"comprovante,nota.jpg,{TITULO_SENTINELA},45.90,CATEGORIA-SECRETA\n",
        encoding="utf-8",
    )

    with pytest.raises(ml.ErroGabarito) as erro:
        ml.carregar_gabarito(tmp_path / "gabarito.csv")

    mensagem = str(erro.value)
    assert TITULO_SENTINELA not in mensagem
    assert "45.90" not in mensagem
    assert "CATEGORIA-SECRETA" not in mensagem


def test_adaptadores_de_producao_espionam_tokens_do_claude_falso(monkeypatch):
    chamadas = []

    def ler_json(*args, **kwargs):
        chamadas.append((args, kwargs))
        return SimpleNamespace(tokens_entrada=100, tokens_saida=20)

    claude = SimpleNamespace(ler_json=ler_json)
    original = ler_json

    def extrair(conteudo):
        assert conteudo == b"imagem"
        claude.ler_json()
        return {"titulo": "x", "valor": 1, "categoria": "OUTROS"}

    def desproteger_pdf(conteudo, senha):
        assert conteudo == b"pdf protegido"
        assert senha == "senha local"
        return b"pdf aberto"

    def ler_fatura_pdf(conteudo):
        assert conteudo == b"pdf aberto"
        claude.ler_json()
        return "fatura bruta"

    def montar_fatura_lida(bruta):
        assert bruta == "fatura bruta"
        return SimpleNamespace(compras=[])

    modulos = {
        "services.claude_client": claude,
        "services.ocr_service": SimpleNamespace(extrair_gasto_da_imagem=extrair),
        "services.fatura_ia_service": SimpleNamespace(ler_fatura_pdf=ler_fatura_pdf),
        "services.fatura_arquivo_service": SimpleNamespace(
            desproteger_pdf=desproteger_pdf,
            montar_fatura_lida=montar_fatura_lida,
        ),
    }
    for nome, modulo in modulos.items():
        monkeypatch.setitem(sys.modules, nome, modulo)

    deps = ml._dependencias_claude()
    _, uso_comprovante = ml._ler_comprovante_producao(b"imagem", deps)
    assert uso_comprovante == ml.Uso(tokens_entrada=100, tokens_saida=20)
    assert claude.ler_json is original

    _, uso_fatura = ml._ler_fatura_producao(b"pdf protegido", "senha local", deps)
    assert uso_fatura == ml.Uso(tokens_entrada=100, tokens_saida=20)
    assert len(chamadas) == 2
    assert claude.ler_json is original


def test_erro_depois_da_resposta_da_ia_conserva_os_tokens(monkeypatch):
    def ler_json(*args, **kwargs):
        return SimpleNamespace(tokens_entrada=300, tokens_saida=40)

    claude = SimpleNamespace(ler_json=ler_json)

    def extrair_com_json_quebrado(conteudo):
        claude.ler_json()
        raise ValueError("resposta inesperada")

    deps = ml.DependenciasClaude(
        claude_client=claude,
        ocr_service=SimpleNamespace(extrair_gasto_da_imagem=extrair_com_json_quebrado),
        fatura_ia_service=SimpleNamespace(),
        fatura_arquivo_service=SimpleNamespace(),
    )

    with pytest.raises(ml.ErroLeituraMedida) as erro:
        ml._ler_comprovante_producao(b"imagem", deps)

    assert erro.value.uso == ml.Uso(tokens_entrada=300, tokens_saida=40)


def test_notas_reais_esta_no_gitignore():
    raiz = Path(__file__).resolve().parents[2]
    linhas = (raiz / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "notas_reais/" in linhas
