"""Garantias do workflow de auditoria (.github/workflows/auditoria.yml), lido como texto."""

import re
from pathlib import Path

_TEXTO = (
    Path(__file__).resolve().parents[2] / ".github" / "workflows" / "auditoria.yml"
).read_text(encoding="utf-8")


def test_gatilho_semanal_segunda_as_9h_utc():
    assert re.search(r"^  schedule:\s*$", _TEXTO, re.MULTILINE)
    assert '- cron: "0 9 * * 1"' in _TEXTO


def test_gatilho_manual():
    assert re.search(r"^  workflow_dispatch:\s*$", _TEXTO, re.MULTILINE)


def test_pull_request_so_quando_muda_requirements():
    inicio = _TEXTO.index("\n  pull_request:")
    fim = _TEXTO.index("\n\npermissions:", inicio)
    trecho = _TEXTO[inicio:fim]
    assert re.search(r"^    paths:\s*$", trecho, re.MULTILINE)
    assert '- "Python/requirements*.txt"' in trecho
    assert "branches:" not in trecho


def test_permissoes_apenas_leitura_do_conteudo():
    assert re.search(
        r"^permissions:\s*\n  contents: read\s*$", _TEXTO, re.MULTILINE
    )


def test_job_auditoria_tem_timeout_de_15_minutos():
    inicio = _TEXTO.index("\n  auditoria:")
    fim = _TEXTO.index("\n    steps:", inicio)
    trecho = _TEXTO[inicio:fim]
    assert re.search(r"^    timeout-minutes: 15\s*$", trecho, re.MULTILINE)


def test_roda_no_python_312():
    assert 'python-version: "3.12"' in _TEXTO


def test_pip_audit_instalado_com_versao_fixa():
    assert re.search(
        r'python -m pip install "pip-audit==\d+\.\d+\.\d+"', _TEXTO
    )
    assert not re.search(r"pip-audit\s*(?:>=|~=)", _TEXTO)


def test_audita_o_requirements_do_servidor():
    assert "pip-audit -r Python/requirements.txt" in _TEXTO


def test_excecao_temporaria_e_so_do_cve_do_imagemath():
    assert _TEXTO.count("--ignore-vuln") == 1
    assert "--ignore-vuln CVE-2026-137940" in _TEXTO
    assert "ImageMath" in _TEXTO
    assert "Pillow>=13.1" in _TEXTO
