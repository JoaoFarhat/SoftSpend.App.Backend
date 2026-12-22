"""Toda migration do Alembic precisa aparecer na cadeia do `AGENTS.md`.

Lê diretamente `Python/alembic/versions/*.py`, sem abrir banco. Além da
presença de cada `revision`, compara a ordem relativa documentada com a
cadeia real de `down_revision`: quem cria a migration seguinte usa o último
item do `AGENTS.md` como cabeça, então uma ordem velha vira `down_revision`
errado. Também falha quando a documentação fica à frente do código e cita
uma revision sem arquivo na pasta.
"""

import re
from pathlib import Path

import pytest

_RAIZ = Path(__file__).resolve().parents[2]
_VERSOES = _RAIZ / "Python" / "alembic" / "versions"
_AGENTS = _RAIZ / "AGENTS.md"
_BASE = "663d2dcc98c8"

_REVISAO = re.compile(r"^revision\b[^=]*=\s*['\"]([^'\"]+)['\"]", re.MULTILINE)
_DOWN = re.compile(
    r"^down_revision\b[^=]*=\s*(?:['\"]([^'\"]+)['\"]|None)", re.MULTILINE
)
_ITEM_DOCUMENTADO = re.compile(r"^\s*\d+\.\s+`([^`]+)`", re.MULTILINE)


def _revisoes_dos_arquivos(
    pasta: Path = _VERSOES,
) -> dict[str, tuple[str | None, str]]:
    """`revision` → (`down_revision`, nome do arquivo), lida de cada `.py`."""
    revisoes = {}
    for arq in sorted(pasta.glob("*.py")):
        texto = arq.read_text(encoding="utf-8")
        revisao = _REVISAO.search(texto)
        down = _DOWN.search(texto)
        assert revisao and down, f"{arq.name} sem `revision`/`down_revision`"
        revisao_id = revisao.group(1)
        assert revisao_id not in revisoes, (
            f"revision duplicada {revisao_id}: "
            f"{revisoes[revisao_id][1]} e {arq.name}"
        )
        revisoes[revisao_id] = (down.group(1), arq.name)
    return revisoes


def _secao_cadeia() -> str:
    texto = _AGENTS.read_text(encoding="utf-8")
    marcador = "Cadeia de migrations:"
    inicio = texto.index(marcador)
    fim = texto.find("\n## ", inicio)
    assert fim != -1, "cadeia de migrations sem seção seguinte no AGENTS.md"
    return texto[inicio:fim]


def _itens_documentados() -> list[str]:
    return _ITEM_DOCUMENTADO.findall(_secao_cadeia())


def _cadeia_real() -> list[str]:
    revisoes = _revisoes_dos_arquivos()
    filhos: dict[str | None, list[str]] = {}
    for revisao, (down, _nome) in revisoes.items():
        filhos.setdefault(down, []).append(revisao)

    bases = filhos.get(None, [])
    assert len(bases) == 1, f"bases: {sorted(bases)}"
    cadeia = [bases[0]]
    while filhos.get(cadeia[-1]):
        proximas = filhos[cadeia[-1]]
        assert len(proximas) == 1, (
            f"{cadeia[-1]} tem {len(proximas)} filhos: {sorted(proximas)}"
        )
        seguinte = proximas[0]
        assert seguinte not in cadeia, f"ciclo passando por {seguinte}"
        cadeia.append(seguinte)

    soltas = set(revisoes) - set(cadeia)
    assert not soltas, f"revisões fora da cadeia: {sorted(soltas)}"
    return cadeia


def test_toda_revision_aparece_no_agents():
    secao = _secao_cadeia()
    faltando = sorted(
        f"{revisao} ({nome})"
        for revisao, (_down, nome) in _revisoes_dos_arquivos().items()
        if f"`{revisao}`" not in secao
    )
    assert not faltando, "Migration fora da cadeia do AGENTS.md:\n" + "\n".join(
        faltando
    )


def test_nenhuma_revision_documentada_esta_fora_dos_arquivos():
    existentes = set(_revisoes_dos_arquivos())
    sobrando = sorted(set(_itens_documentados()) - existentes)
    mensagem = "Revision documentada sem arquivo de migration:\n" + "\n".join(
        sobrando
    )
    assert not sobrando, mensagem


def test_ordem_documentada_segue_a_cadeia_real():
    cadeia = _cadeia_real()
    documentadas = _itens_documentados()
    documentadas_da_cadeia = [rev for rev in documentadas if rev in cadeia]
    assert documentadas_da_cadeia == cadeia, (
        "ordem no AGENTS.md difere da cadeia real\n"
        f"AGENTS: {' -> '.join(documentadas_da_cadeia)}\n"
        f"real:   {' -> '.join(cadeia)}"
    )


def test_revision_duplicada_nao_passa_em_silencio(tmp_path):
    texto = (
        "from typing import Union\n"
        "revision: str = 'aaaaaaaaaaaa'\n"
        "down_revision: Union[str, None] = None\n"
    )
    (tmp_path / "a.py").write_text(texto, encoding="utf-8")
    (tmp_path / "b.py").write_text(texto, encoding="utf-8")

    with pytest.raises(AssertionError, match="revision duplicada"):
        _revisoes_dos_arquivos(tmp_path)


def test_a_varredura_encontra_a_cadeia_conhecida():
    """Sem isto, um padrão que não casa nada passaria nos testes acima em falso."""
    assert _BASE in _revisoes_dos_arquivos()
    assert _BASE in _itens_documentados()
    assert len(_revisoes_dos_arquivos()) >= 15
