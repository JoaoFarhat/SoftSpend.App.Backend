"""Tempo maximo das chamadas ao S3/R2 e ao SES.

Sem `connect_timeout`/`read_timeout`, o botocore espera 60 s em cada etapa e
ainda tenta de novo: um bucket lento prende uma thread da API por minutos. O
S3 tambem precisa manter `s3v4` e o pool maior usado pelo export em paralelo.
"""

from services import email_service, storage_service


def test_config_s3_tem_timeouts_e_novas_tentativas():
    config = storage_service._config_s3()

    assert config.connect_timeout == 5
    assert config.read_timeout == 30
    assert config.retries == {"max_attempts": 3, "mode": "standard"}
    assert config.signature_version == "s3v4"
    assert config.max_pool_connections == 16


def test_cliente_ses_recebe_config_de_timeout(monkeypatch):
    chamadas = []

    def cliente_falso(*args, **kwargs):
        chamadas.append((args, kwargs))
        return object()

    monkeypatch.setattr(email_service.boto3, "client", cliente_falso)
    monkeypatch.setenv("SES_REGION", "us-east-1")
    monkeypatch.delenv("SES_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("SES_SECRET_ACCESS_KEY", raising=False)

    email_service._cliente()

    assert len(chamadas) == 1
    args, kwargs = chamadas[0]
    assert args == ("sesv2",)
    assert kwargs["region_name"] == "us-east-1"

    config = kwargs["config"]
    assert config.connect_timeout == 5
    assert config.read_timeout == 30
    assert config.retries == {"max_attempts": 3, "mode": "standard"}
