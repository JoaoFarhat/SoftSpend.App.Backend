"""Toda referência `docs/<nome>.md` no código precisa existir em `docs/`.

Varre `Python/` e `deploy/` (menos `tests/`) atrás de `docs/arquivo.md` e
falha se o arquivo não existir na pasta `docs/` do repositório. Nasceu da
separação de 06/12/2026, quando `docs/publicacao.md` ficou no repositório do
app iOS e o código daqui continuou citando-o.
"""

import re
from pathlib import Path

_RAIZ = Path(__file__).resolve().parents[2]
_DOCS = _RAIZ / "docs"
_PADRAO = re.compile(r"docs/([A-Za-z0-9_-]+\.md)")
_PASTAS_IGNORADAS = {"tests", "__pycache__", ".venv", ".git", "node_modules"}


def _referencias():
    """Pares (arquivo, doc citado) para cada `docs/arquivo.md` em `Python/` e `deploy/`."""
    for pasta in ("Python", "deploy"):
        for caminho in sorted((_RAIZ / pasta).rglob("*")):
            if not caminho.is_file():
                continue
            if _PASTAS_IGNORADAS & set(caminho.relative_to(_RAIZ).parts):
                continue
            try:
                texto = caminho.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            for nome in set(_PADRAO.findall(texto)):
                yield caminho.relative_to(_RAIZ), nome


def test_toda_referencia_a_docs_existe():
    faltando = {
        f"{arquivo}: docs/{nome}"
        for arquivo, nome in _referencias()
        if not (_DOCS / nome).is_file()
    }
    assert not faltando, "Referência a doc que não existe em docs/:\n" + "\n".join(
        sorted(faltando)
    )


def test_a_varredura_encontra_as_referencias_conhecidas():
    """Sem isto, um padrão que não casa nada passaria o teste acima em falso."""
    encontrados = {nome for _, nome in _referencias()}
    assert {
        "assinatura.md",
        "backup-mysql.md",
        "cartao-sem-open-finance.md",
        "data-do-dia.md",
        "publicacao.md",
    } <= encontrados
