"""Atalho multiplataforma para rodar o pytest com chaves falsas de teste.

As chaves não são segredos reais: só satisfazem o tamanho mínimo exigido na
importação do `auth_service`. Variáveis já presentes no ambiente são mantidas.
Qualquer argumento passado ao script vai para o pytest; sem argumentos, roda a
suíte inteira.
"""

import os
import subprocess
import sys
from pathlib import Path

os.environ.setdefault("SECRET_KEY", "teste-access-token-" + "a" * 32)
os.environ.setdefault("REFRESH_TOKEN_SECRET_KEY", "teste-refresh-token-" + "b" * 32)

if __name__ == "__main__":
    pasta_python = Path(__file__).resolve().parents[1]
    comando = [sys.executable, "-m", "pytest", "-q", *sys.argv[1:]]
    raise SystemExit(subprocess.call(comando, cwd=pasta_python))
