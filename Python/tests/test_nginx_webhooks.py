"""Teto de corpo dos webhooks no nginx."""

import re
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[2]
NGINX_CONF = RAIZ / "deploy" / "ec2" / "nginx-softspend.conf"


def _bloco_location(conf: str, inicio: str) -> str:
    posicao = conf.find(inicio)
    assert posicao >= 0, f"{inicio} ausente no bloco da porta 443"
    nivel = 0
    for indice in range(posicao, len(conf)):
        if conf[indice] == "{":
            nivel += 1
        elif conf[indice] == "}":
            nivel -= 1
            if nivel == 0:
                return conf[posicao:indice + 1]
    raise AssertionError(f"{inicio} sem fechamento")


def test_location_webhooks_limita_corpo_a_256k():
    conf = NGINX_CONF.read_text(encoding="utf-8")
    bloco_443 = conf.split("listen 443", 1)[1]
    bloco = _bloco_location(bloco_443, "location ^~ /api/webhooks/")
    assert re.search(r"client_max_body_size\s+256k\s*;", bloco)
    assert re.search(r"proxy_pass\s+http://127\.0\.0\.1:8000\s*;", bloco)
