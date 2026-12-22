"""Envio de e-mail transacional: o codigo do "Esqueci minha senha" e o
relatorio da viagem (`docs/relatorio-por-email.md`).

Sai pelo AWS SES (API v2). Fica desligado ate `EMAIL_REMETENTE` existir: sem
ele, `esta_configurado()` e falso e a rota de pedir codigo responde 503. O
relatorio ainda depende de `EMAIL_RELATORIO_ENABLED=true`
(`relatorio_habilitado()`).

Variaveis (lidas a cada envio, para os testes poderem trocar):

- `EMAIL_REMETENTE` — obrigatoria; ex.: `SoftSpend <nao-responda@softspend.com.br>`.
  O dominio (ou o endereco) precisa estar verificado no SES.
- `SES_REGION` — regiao do SES (default `us-east-1`).
- `SES_ACCESS_KEY_ID` / `SES_SECRET_ACCESS_KEY` — opcionais; sem elas vale a
  cadeia padrao do boto3 (role da EC2, `~/.aws`).

O codigo de senha roda em background (BackgroundTasks) e nunca lanca: falha so
vai para o log, sem o e-mail do destinatario nem o codigo. O relatorio e
sincrono e **lanca** `FalhaEnvioEmail`, para a rota devolver a vaga do dia e
responder 503. Quando o SES recusa, o log traz o `Error.Code` do `ClientError`
(ex.: `MessageRejected`, `AccessDeniedException`) para distinguir sandbox,
dominio nao verificado e falta de permissao — nunca a mensagem do erro, que
pode repetir dados do envio.
"""
import email.policy
import logging
import re
from email.message import EmailMessage
from html import escape as html_escape
import os

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

logger = logging.getLogger(__name__)


def esta_configurado() -> bool:
    return bool(os.getenv("EMAIL_REMETENTE", "").strip())


def _config_ses() -> Config:
    return Config(
        connect_timeout=5,
        read_timeout=30,
        retries={"max_attempts": 3, "mode": "standard"},
    )


def _cliente():
    chave = os.getenv("SES_ACCESS_KEY_ID")
    segredo = os.getenv("SES_SECRET_ACCESS_KEY")
    credenciais = (
        {"aws_access_key_id": chave, "aws_secret_access_key": segredo}
        if chave and segredo
        else {}
    )
    return boto3.client(
        "sesv2",
        region_name=os.getenv("SES_REGION", "us-east-1"),
        config=_config_ses(),
        **credenciais,
    )


def _corpo_codigo(nome: str, codigo: str, minutos: int) -> tuple[str, str]:
    primeiro_nome = (nome or "").strip().split(" ")[0]
    saudacao = f"Olá, {primeiro_nome}" if primeiro_nome else "Olá"
    texto = (
        f"{saudacao}!\n\n"
        f"Seu código para criar uma senha nova no SoftSpend é: {codigo}\n\n"
        f"Ele vale por {minutos} minutos. Se não foi você que pediu, ignore este "
        "e-mail: sua senha continua a mesma.\n"
    )
    html = (
        f"<p>{html_escape(saudacao)}!</p>"
        "<p>Seu código para criar uma senha nova no SoftSpend é:</p>"
        f'<p style="font-size:28px;font-weight:bold;letter-spacing:6px">{codigo}</p>'
        f"<p>Ele vale por {minutos} minutos. Se não foi você que pediu, ignore este "
        "e-mail: sua senha continua a mesma.</p>"
    )
    return texto, html


def enviar_codigo_redefinicao(para: str, nome: str, codigo: str, minutos: int) -> None:
    remetente = os.getenv("EMAIL_REMETENTE", "").strip()
    if not remetente:
        logger.warning("E-mail de redefinicao nao enviado: EMAIL_REMETENTE ausente")
        return
    texto, html = _corpo_codigo(nome, codigo, minutos)
    try:
        _cliente().send_email(
            FromEmailAddress=remetente,
            Destination={"ToAddresses": [para]},
            Content={
                "Simple": {
                    "Subject": {"Data": "Seu código do SoftSpend", "Charset": "UTF-8"},
                    "Body": {
                        "Text": {"Data": texto, "Charset": "UTF-8"},
                        "Html": {"Data": html, "Charset": "UTF-8"},
                    },
                }
            },
        )
    except ClientError as exc:
        logger.error(
            "Falha ao enviar e-mail de redefinicao: %s, codigo SES %s",
            type(exc).__name__,
            exc.response.get("Error", {}).get("Code", "-"),
        )
    except Exception as exc:  # noqa: BLE001 — background: so registra.
        logger.error("Falha ao enviar e-mail de redefinicao: %s", type(exc).__name__)


# ---------------------------------------------------------------------------
# Relatorio da viagem por e-mail (docs/relatorio-por-email.md)
# ---------------------------------------------------------------------------

# Teto do anexo. O SES aceita mensagens de ate 40 MB, mas o base64 cresce
# um terco e muitos servidores de destino recusam acima de 10-25 MB.
RELATORIO_MAX_BYTES = 10 * 1024 * 1024

TITULO_ASSUNTO_MAX = 80
NOME_MAX = 100

# Controle C0/C1, DEL e os separadores de linha/paragrafo do Unicode: tudo o
# que poderia quebrar a linha de um cabecalho vira espaco.
_QUEBRAS = re.compile(r"[\x00-\x1f\x7f-\x9f  ]+")


class FalhaEnvioEmail(Exception):
    """O SES nao aceitou a mensagem (ou nao respondeu): vira 503."""


def relatorio_habilitado() -> bool:
    """Chave do envio do relatorio, lida a cada chamada; exige o remetente."""
    ligado = os.getenv("EMAIL_RELATORIO_ENABLED", "false").strip().lower() == "true"
    return ligado and esta_configurado()


def _linha_unica(texto: str | None, maximo: int) -> str:
    """Texto do usuario numa linha so, sem controle, com no maximo `maximo` letras."""
    limpo = " ".join(_QUEBRAS.sub(" ", texto or "").split())
    if len(limpo) > maximo:
        limpo = limpo[: maximo - 1].rstrip() + "…"
    return limpo


def assunto_relatorio(titulo: str | None) -> str:
    titulo_limpo = _linha_unica(titulo, TITULO_ASSUNTO_MAX)
    if not titulo_limpo:
        return "Relatório de viagem do SoftSpend"
    return f"Relatório da viagem {titulo_limpo}"


def _corpo_relatorio(nome: str | None, conta: str, titulo: str | None, periodo: str | None, arquivo: str) -> str:
    """So texto puro: nome e titulo nunca viram marcacao (nao ha parte HTML)."""
    quem = _linha_unica(nome, NOME_MAX) or "Um usuário do SoftSpend"
    viagem = _linha_unica(titulo, TITULO_ASSUNTO_MAX) or "sem título"
    periodo_limpo = _linha_unica(periodo, TITULO_ASSUNTO_MAX)
    detalhe = f" ({periodo_limpo})" if periodo_limpo else ""
    return (
        f"{quem} enviou a você pelo SoftSpend o relatório de gastos da viagem "
        f"\"{viagem}\"{detalhe}.\n\n"
        f"O relatório está no anexo {arquivo}.\n\n"
        f"Para falar com {quem}, responda este e-mail: a resposta vai para {conta}.\n\n"
        "Este e-mail foi enviado a pedido de quem usa o SoftSpend. Se você não "
        "esperava recebê-lo, pode ignorá-lo.\n"
    )


def montar_relatorio(
    remetente: str,
    para: str,
    responder_para: str,
    nome: str | None,
    titulo: str | None,
    periodo: str | None,
    anexo: bytes,
    nome_anexo: str,
    tipo_anexo: str,
) -> EmailMessage:
    """Mensagem MIME com o relatorio em anexo (`tipo_anexo`: `application/pdf`...).

    `EmailMessage` com a politica SMTP (CRLF): o pacote `email` recusa
    cabecalho com quebra de linha, e o texto do usuario ja chega aqui numa
    linha so. O corpo e `text/plain`, entao `<b>` no nome ou no titulo sai
    como texto.
    """
    mensagem = EmailMessage(policy=email.policy.SMTP)
    mensagem["From"] = remetente
    mensagem["To"] = para
    mensagem["Reply-To"] = responder_para
    mensagem["Subject"] = assunto_relatorio(titulo)
    mensagem.set_content(
        _corpo_relatorio(nome, responder_para, titulo, periodo, nome_anexo),
        subtype="plain",
        charset="utf-8",
    )
    principal, _, secundario = tipo_anexo.partition("/")
    mensagem.add_attachment(
        anexo,
        maintype=principal,
        subtype=secundario,
        filename=nome_anexo,
    )
    return mensagem


def enviar_relatorio(
    para: str,
    responder_para: str,
    nome: str | None,
    titulo: str | None,
    periodo: str | None,
    anexo: bytes,
    nome_anexo: str,
    tipo_anexo: str,
) -> None:
    """Envia o relatorio como mensagem `Raw` do SES v2 (permissao `ses:SendRawEmail`).

    Lanca `FalhaEnvioEmail` em qualquer falha. O log nunca leva o
    destinatario, o e-mail da conta, o nome nem o titulo.
    """
    remetente = os.getenv("EMAIL_REMETENTE", "").strip()
    if not remetente:
        raise FalhaEnvioEmail("EMAIL_REMETENTE ausente")
    if len(anexo) > RELATORIO_MAX_BYTES:
        # A rota confere antes; aqui e a ultima barreira antes do SES.
        raise ValueError("Anexo acima do teto do e-mail")

    mensagem = montar_relatorio(
        remetente, para, responder_para, nome, titulo, periodo, anexo, nome_anexo, tipo_anexo
    )
    try:
        _cliente().send_email(
            FromEmailAddress=remetente,
            # So o destinatario pedido: o SES nao tira outro endereco dos
            # cabecalhos da mensagem.
            Destination={"ToAddresses": [para]},
            Content={"Raw": {"Data": mensagem.as_bytes()}},
        )
    except ClientError as exc:
        codigo = exc.response.get("Error", {}).get("Code", "-")
        logger.error(
            "Falha ao enviar relatorio por e-mail: %s, codigo SES %s",
            type(exc).__name__,
            codigo,
        )
        raise FalhaEnvioEmail(codigo) from None
    except Exception as exc:  # noqa: BLE001 — rede, timeout, credencial.
        logger.error("Falha ao enviar relatorio por e-mail: %s", type(exc).__name__)
        raise FalhaEnvioEmail(type(exc).__name__) from None
