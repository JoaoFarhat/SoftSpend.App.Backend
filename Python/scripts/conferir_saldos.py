"""Confere os saldos gravados sem corrigir nada.

Uso, de dentro de `Python/` (na EC2, com o `.env` do serviço):

    python -m scripts.conferir_saldos [--resumo]

O banco é o mesmo da API, montado pelo `database.py` a partir do `.env`. O
script faz só duas consultas agregadas (`GROUP BY`), sem `FOR UPDATE`, sem
gravar nada e sem `commit`:

1. `ciclos.gasto_total` precisa ser a soma de `gastos_dia.valor` dos dias da
   viagem (viagem sem gasto vale 0);
2. `dias.saldo` precisa ser `ciclos.diaria` menos a soma dos gastos daquele
   dia.

Sem `--resumo`, cada divergência vira uma linha
`viagem id=... gravado=... esperado=... diferenca=...` ou
`dia id=... gravado=... esperado=... diferenca=...`; `diferenca` é
`gravado - esperado`. Com `--resumo`, a linha da divergência é só
`viagem id=...` ou `dia id=...`, sem valores. Nos dois modos, a saída nunca
traz título, e-mail ou id de conta. Ao final imprime as contagens de viagens
e dias conferidos e divergentes. Sai 0 sem divergência e 1 com alguma. Não
corrige nada: correção, se aparecer caso, é outra tarefa.
"""

import argparse
import sys
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP

from dotenv import load_dotenv
from sqlalchemy import func

import models

CENTAVO = Decimal("0.01")
ZERO = Decimal("0.00")


@dataclass(frozen=True)
class Divergencia:
    tipo: str
    id: int
    gravado: Decimal | None
    esperado: Decimal
    diferenca: Decimal | None


@dataclass(frozen=True)
class Resumo:
    viagens_conferidas: int
    viagens_divergentes: int
    dias_conferidos: int
    dias_divergentes: int
    divergencias: tuple[Divergencia, ...]

    @property
    def tem_divergencia(self) -> bool:
        return bool(self.divergencias)


def _monetario(valor) -> Decimal | None:
    if valor is None:
        return None
    if not isinstance(valor, Decimal):
        valor = Decimal(str(valor))
    return valor.quantize(CENTAVO, rounding=ROUND_HALF_UP)


def _zero_se_nulo(valor) -> Decimal:
    monetario = _monetario(valor)
    return ZERO if monetario is None else monetario


def _divergencia(tipo: str, id_: int, gravado, esperado) -> Divergencia | None:
    gravado = _monetario(gravado)
    esperado = _monetario(esperado)
    if gravado == esperado:
        return None
    diferenca = None if gravado is None else gravado - esperado
    return Divergencia(tipo, id_, gravado, esperado, diferenca)


def _totais_das_viagens(sessao):
    """Uma linha por viagem: id, `gasto_total` gravado e soma dos gastos."""
    return (
        sessao.query(
            models.Ciclo.id,
            models.Ciclo.gasto_total,
            func.coalesce(func.sum(models.Gasto.valor), 0),
        )
        .outerjoin(models.Dia, models.Dia.ciclo_id == models.Ciclo.id)
        .outerjoin(models.Gasto, models.Gasto.dia_id == models.Dia.id)
        .group_by(models.Ciclo.id, models.Ciclo.gasto_total)
        .order_by(models.Ciclo.id)
        .all()
    )


def _saldos_dos_dias(sessao):
    """Uma linha por dia: id, `saldo` gravado, diária e soma dos gastos."""
    return (
        sessao.query(
            models.Dia.id,
            models.Dia.saldo,
            models.Ciclo.diaria,
            func.coalesce(func.sum(models.Gasto.valor), 0),
        )
        .join(models.Ciclo, models.Ciclo.id == models.Dia.ciclo_id)
        .outerjoin(models.Gasto, models.Gasto.dia_id == models.Dia.id)
        .group_by(models.Dia.id, models.Dia.saldo, models.Ciclo.diaria)
        .order_by(models.Dia.id)
        .all()
    )


def conferir(sessao) -> Resumo:
    """Roda as duas consultas agregadas e devolve o resumo das divergências."""
    divergencias = []

    linhas_viagens = _totais_das_viagens(sessao)
    for ciclo_id, gasto_total, soma in linhas_viagens:
        divergencia = _divergencia(
            "viagem", ciclo_id, gasto_total, _zero_se_nulo(soma)
        )
        if divergencia:
            divergencias.append(divergencia)

    linhas_dias = _saldos_dos_dias(sessao)
    for dia_id, saldo, diaria, soma in linhas_dias:
        esperado = _zero_se_nulo(diaria) - _zero_se_nulo(soma)
        divergencia = _divergencia("dia", dia_id, saldo, esperado)
        if divergencia:
            divergencias.append(divergencia)

    return Resumo(
        viagens_conferidas=len(linhas_viagens),
        viagens_divergentes=sum(1 for d in divergencias if d.tipo == "viagem"),
        dias_conferidos=len(linhas_dias),
        dias_divergentes=sum(1 for d in divergencias if d.tipo == "dia"),
        divergencias=tuple(divergencias),
    )


def _fmt(valor: Decimal | None) -> str:
    return "NULL" if valor is None else f"{valor:.2f}"


def _linha_divergencia(divergencia: Divergencia) -> str:
    return (
        f"{divergencia.tipo} id={divergencia.id} "
        f"gravado={_fmt(divergencia.gravado)} "
        f"esperado={_fmt(divergencia.esperado)} "
        f"diferenca={_fmt(divergencia.diferenca)}"
    )


def _linha_divergencia_resumida(divergencia: Divergencia) -> str:
    return f"{divergencia.tipo} id={divergencia.id}"


def linhas_do_resumo(resumo: Resumo, *, apenas_resumo: bool = False) -> list[str]:
    if apenas_resumo:
        linhas = [_linha_divergencia_resumida(d) for d in resumo.divergencias]
    else:
        linhas = [_linha_divergencia(d) for d in resumo.divergencias]
    linhas.append(
        "viagens "
        f"conferidas={resumo.viagens_conferidas} "
        f"divergentes={resumo.viagens_divergentes}"
    )
    linhas.append(
        "dias "
        f"conferidos={resumo.dias_conferidos} "
        f"divergentes={resumo.dias_divergentes}"
    )
    return linhas


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.conferir_saldos",
        description="Confere os saldos gravados sem corrigir nada.",
    )
    parser.add_argument(
        "--resumo",
        action="store_true",
        help="imprime só as contagens e, por divergência, o tipo e o id",
    )
    return parser


def main(argv=None, *, sessao=None) -> int:
    """Confere o banco e imprime o resumo.

    `sessao` existe para os testes; em uso real vem de `database.SessionLocal`,
    no banco apontado pelo `.env`.
    """
    args = _parser().parse_args(argv)
    load_dotenv()
    sessao_propria = sessao is None
    if sessao is None:
        from database import SessionLocal

        sessao = SessionLocal()
    try:
        resumo = conferir(sessao)
    finally:
        if sessao_propria:
            sessao.close()

    for linha in linhas_do_resumo(resumo, apenas_resumo=args.resumo):
        print(linha)
    return 1 if resumo.tem_divergencia else 0


if __name__ == "__main__":
    sys.exit(main())
