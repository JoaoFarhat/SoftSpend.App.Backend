"""Encontra e remove comprovantes órfãos do bucket.

Uso, de dentro de `Python/` (na EC2, com o `.env` do serviço):

    python -m scripts.limpar_comprovantes_orfaos [--apagar]

O script lista os objetos sob `comprovantes/`, compara com as keys gravadas em
`gastos_dia.comprovante_key` (incluindo as miniaturas derivadas por
`storage_service.keys_do_comprovante`) e considera órfão só o objeto fora
desse conjunto com `LastModified` de mais de 24 horas. A janela evita pegar
um envio que ainda está em andamento.

Sem `--apagar`, só conta. Com `--apagar`, a remoção é feita em lotes pelo
`storage_service.remover_comprovantes`, o mesmo caminho usado pela API. A
saída traz só contagens, bytes e faixas de idade — nunca uma key, id de
usuário ou nome de arquivo. Depois de apagar, uma segunda listagem confirma
que as órfãs sumiram: como `remover_comprovantes` só registra as falhas e
segue, essa conferência é o que faz uma remoção recusada pelo S3 sair com
código 1. Sai 0 quando termina sem erro, 1 em erro do S3 e 2 quando
`S3_BUCKET` não está configurado.

Atenção: o conjunto de keys em uso vem do banco apontado pelo `.env`. Se
esse `.env` estiver errado ou o banco estiver vazio, comprovantes verdadeiros
vão parecer órfãos. Rode primeiro sem `--apagar` e desconfie de
`comprovantes_em_uso=0` num servidor que já tem usuários.
"""

import argparse
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv
from sqlalchemy import select

import models

PREFIXO_COMPROVANTES = "comprovantes/"
IDADE_MINIMA_ORFA = timedelta(hours=24)
# Cada key entra no `remover_comprovantes` como original e miniatura; 500
# keys nunca passam do teto de 1000 objetos por `delete_objects` do S3.
MAX_KEYS_POR_LOTE = 500


@dataclass(frozen=True)
class ObjetoOrfao:
    key: str
    tamanho: int
    idade_dias: int


@dataclass(frozen=True)
class Varredura:
    objetos_lidos: int
    comprovantes_em_uso: int
    orfaos: tuple[ObjetoOrfao, ...]

    @property
    def total_orfaos(self) -> int:
        return len(self.orfaos)

    @property
    def bytes_orfaos(self) -> int:
        return sum(objeto.tamanho for objeto in self.orfaos)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.limpar_comprovantes_orfaos",
        description="Conta comprovantes órfãos do bucket e, com --apagar, remove.",
        epilog=(
            "Use só com o .env da API: se o banco estiver errado ou vazio, "
            "comprovantes verdadeiros parecem órfãos. Rode primeiro sem --apagar."
        ),
    )
    parser.add_argument(
        "--apagar",
        action="store_true",
        help="remove as órfãs encontradas; sem a flag, só conta",
    )
    return parser


def _keys_em_uso(sessao, storage_service) -> tuple[set[str], int]:
    """Keys do bucket a preservar e quantos comprovantes o banco referencia."""
    gravadas = {
        key
        for key in sessao.execute(
            select(models.Gasto.comprovante_key).where(
                models.Gasto.comprovante_key.is_not(None)
            )
        ).scalars()
        if key
    }
    em_uso = {
        objeto
        for key in gravadas
        for objeto in storage_service.keys_do_comprovante(key)
    }
    return em_uso, len(gravadas)


def _como_utc(instante: datetime) -> datetime:
    if instante.tzinfo is None:
        return instante.replace(tzinfo=timezone.utc)
    return instante.astimezone(timezone.utc)


def _paginas_comprovantes(cliente, bucket: str):
    paginador = cliente.get_paginator("list_objects_v2")
    yield from paginador.paginate(Bucket=bucket, Prefix=PREFIXO_COMPROVANTES)


def listar_orfaos(
    cliente, bucket: str, em_uso: set[str], agora: datetime
) -> tuple[int, list[ObjetoOrfao]]:
    """Percorre todas as páginas de `comprovantes/` e separa as órfãs velhas."""
    agora_utc = _como_utc(agora)
    limite = agora_utc - IDADE_MINIMA_ORFA

    objetos_lidos = 0
    orfaos = []
    for pagina in _paginas_comprovantes(cliente, bucket):
        for objeto in pagina.get("Contents", []):
            objetos_lidos += 1
            key = objeto.get("Key")
            if not key or key in em_uso:
                continue
            modificado = objeto.get("LastModified")
            if modificado is None:
                continue
            modificado_utc = _como_utc(modificado)
            if modificado_utc >= limite:
                continue
            orfaos.append(
                ObjetoOrfao(
                    key,
                    int(objeto.get("Size") or 0),
                    (agora_utc - modificado_utc).days,
                )
            )

    return objetos_lidos, orfaos


def remover_orfaos(orfaos: tuple[ObjetoOrfao, ...], storage_service) -> None:
    """Remove em lotes pelo serviço da API, que apaga original e miniatura."""
    keys = sorted(objeto.key for objeto in orfaos)
    for inicio in range(0, len(keys), MAX_KEYS_POR_LOTE):
        storage_service.remover_comprovantes(keys[inicio : inicio + MAX_KEYS_POR_LOTE])


def keys_presentes(cliente, bucket: str, keys: set[str]) -> set[str]:
    """Keys de `keys` ainda visíveis numa listagem nova do bucket."""
    if not keys:
        return set()
    presentes = set()
    for pagina in _paginas_comprovantes(cliente, bucket):
        for objeto in pagina.get("Contents", []):
            key = objeto.get("Key")
            if key in keys:
                presentes.add(key)
    return presentes


def linhas_da_varredura(varredura: Varredura, *, apagar: bool) -> list[str]:
    idades = [objeto.idade_dias for objeto in varredura.orfaos]
    linhas = [
        f"objetos_lidos={varredura.objetos_lidos}",
        f"comprovantes_em_uso={varredura.comprovantes_em_uso}",
        f"orfas={varredura.total_orfaos}",
        f"bytes_orfas={varredura.bytes_orfaos}",
        f"orfas_ate_30_dias={sum(1 for idade in idades if idade <= 30)}",
        f"orfas_31_a_90_dias={sum(1 for idade in idades if 31 <= idade <= 90)}",
        f"orfas_mais_de_90_dias={sum(1 for idade in idades if idade > 90)}",
        f"orfas_mais_nova_dias={min(idades) if idades else '-'}",
    ]
    if apagar:
        linhas.append(f"remocao_solicitada={varredura.total_orfaos}")
    return linhas


def main(argv=None, *, sessao=None, agora=None) -> int:
    """Roda a varredura; `sessao` e `agora` existem para os testes."""
    args = _parser().parse_args(argv)
    load_dotenv()

    from services import storage_service

    bucket = (storage_service.S3_BUCKET or "").strip()
    cliente = storage_service._client
    if not bucket or cliente is None:
        print(
            "S3_BUCKET não configurado; defina o bucket no .env "
            "antes de limpar comprovantes órfãos.",
            file=sys.stderr,
        )
        return 2

    sessao_propria = sessao is None
    if sessao is None:
        from database import SessionLocal

        sessao = SessionLocal()
    try:
        em_uso, comprovantes_em_uso = _keys_em_uso(sessao, storage_service)
        if args.apagar and comprovantes_em_uso == 0:
            print(
                "Aviso: nenhum comprovante em uso no banco; confira se o .env "
                "aponta para o banco da API antes de apagar.",
                file=sys.stderr,
            )
        try:
            objetos_lidos, orfaos = listar_orfaos(
                cliente,
                bucket,
                em_uso,
                agora or datetime.now(timezone.utc),
            )
        except Exception as erro:
            print(
                "Falha ao consultar o armazenamento "
                f"({type(erro).__name__}); nada foi apagado.",
                file=sys.stderr,
            )
            return 1
        varredura = Varredura(
            objetos_lidos=objetos_lidos,
            comprovantes_em_uso=comprovantes_em_uso,
            orfaos=tuple(orfaos),
        )

        if args.apagar:
            try:
                remover_orfaos(varredura.orfaos, storage_service)
            except Exception as erro:
                print(
                    "Falha ao remover comprovantes órfãos "
                    f"({type(erro).__name__}); a limpeza pode ter ficado parcial.",
                    file=sys.stderr,
                )
                return 1
            try:
                restantes = keys_presentes(
                    cliente,
                    bucket,
                    {objeto.key for objeto in varredura.orfaos},
                )
            except Exception as erro:
                print(
                    "Falha ao conferir a remoção no armazenamento "
                    f"({type(erro).__name__}); a limpeza pode ter ficado parcial.",
                    file=sys.stderr,
                )
                return 1
            if restantes:
                print(
                    "Falha do armazenamento ao remover comprovantes órfãos; "
                    "a limpeza ficou parcial.",
                    file=sys.stderr,
                )
                return 1
    finally:
        if sessao_propria:
            sessao.close()

    for linha in linhas_da_varredura(varredura, apagar=args.apagar):
        print(linha)
    return 0


if __name__ == "__main__":
    sys.exit(main())
