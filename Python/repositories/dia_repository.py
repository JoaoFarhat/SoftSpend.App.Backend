from decimal import Decimal
from sqlalchemy.orm import Session, selectinload
from sqlalchemy.orm.attributes import set_committed_value
import models

def find_dia(db: Session, dia_id: int, para_atualizar: bool = False):
    # `para_atualizar` bloqueia a linha do dia (SELECT ... FOR UPDATE): apagar
    # o dia, lançar um gasto nele ou mover um gasto para ele ficam em fila, e
    # um segundo DELETE do mesmo dia espera o primeiro e recebe 404. Ordem das
    # travas em todo o servidor: ciclo → dia(s) em ordem crescente de id →
    # gasto. Quem trava um dia lê o dia antes sem trava (para saber o ciclo e
    # o dono), trava o ciclo e só então o dia — o `PUT /ciclos` trava o ciclo
    # e depois faz UPDATE em todos os dias dele, e o UPDATE relativo do
    # `gasto_total` também trava o ciclo; travar o dia primeiro cruzava com
    # eles (deadlock, 500).
    # `populate_existing` na leitura com trava: o dia costuma já estar na
    # sessão (lido sem trava antes); sem isso o ORM manteria os campos velhos.
    query = db.query(models.Dia).filter(models.Dia.id == dia_id)
    if para_atualizar:
        query = query.with_for_update().populate_existing()
    return query.first()

def find_by_client_id(db: Session, client_id: str, ciclo_id: int, para_atualizar: bool = False):
    # `para_atualizar`: leitura com bloqueio, que vê a linha recém-gravada por
    # outro pedido mesmo em REPEATABLE READ (ver `ciclo_repository`).
    query = db.query(models.Dia).filter(
        models.Dia.client_id == client_id, models.Dia.ciclo_id == ciclo_id
    )
    if para_atualizar:
        query = query.with_for_update()
    return query.first()

def listar_por_client_ids(
    db: Session,
    ciclo_id: int,
    client_ids: list[str],
    para_atualizar: bool = False,
):
    query = (
        db.query(models.Dia)
        .filter(
            models.Dia.ciclo_id == ciclo_id,
            models.Dia.client_id.in_(client_ids),
        )
        .order_by(models.Dia.id)
        .options(
            selectinload(models.Dia.gastos)
            .selectinload(models.Gasto.open_finance_match)
            .selectinload(models.ExpenseTransactionMatch.transacao)
        )
    )
    if para_atualizar:
        query = query.with_for_update().populate_existing()
    return query.all()

def listar_dias_por_ciclo(db: Session, ciclo_id: int, skip: int, limit: int):
    return (
        db.query(models.Dia)
        .filter(models.Dia.ciclo_id == ciclo_id)
        .order_by(models.Dia.data, models.Dia.id)
        .offset(skip)
        .limit(limit)
        .options(
            selectinload(models.Dia.gastos)
            .selectinload(models.Gasto.open_finance_match)
            .selectinload(models.ExpenseTransactionMatch.transacao)
        )
        .all()
    )

def criar_dia(db: Session, dia: models.Dia):
    db.add(dia)
    db.flush()
    db.refresh(dia)
    return dia

def criar_dias_lote(db: Session, dias: list[models.Dia]):
    db.add_all(dias)
    db.flush()
    return dias

def incrementar_saldo(db: Session, dia_id: int, valor: Decimal):
    # "fetch" re-le o dia no banco depois do UPDATE: sem isso, um objeto que
    # continue vivo na sessao guardaria o saldo velho e o entregaria para
    # leituras posteriores na mesma sessao.
    db.query(models.Dia).filter(models.Dia.id == dia_id).update(
        {models.Dia.saldo: models.Dia.saldo + valor},
        synchronize_session="fetch",
    )

def listar_por_ciclo_para_atualizar(db: Session, ciclo_id: int):
    # Todos os dias da viagem com bloqueio, em ordem crescente de id (a ordem
    # das travas do servidor). A leitura com trava vê o dia que outro pedido
    # gravou depois da foto do REPEATABLE READ; `populate_existing` traz o
    # valor atual mesmo de dia já na sessão.
    return (
        db.query(models.Dia)
        .filter(models.Dia.ciclo_id == ciclo_id)
        .order_by(models.Dia.id)
        .with_for_update()
        .populate_existing()
        .all()
    )


def remover_dia(db: Session, dia: models.Dia, gastos: list):
    """Apaga o dia e exatamente os `gastos` dados (os lidos com trava).

    A cascata do ORM (`Dia.gastos`, delete-orphan) carregaria `dia.gastos`
    com leitura comum, que no REPEATABLE READ do MySQL ainda mostra um gasto
    que outro pedido já moveu para outro dia — e o apagaria lá, sem
    descontar nada. `set_committed_value` entrega à cascata a lista travada
    como se fosse o que está no banco: ela não lê nada e apaga só esses, um
    a um pelo ORM (limpeza do comprovante e vínculo com a fatura juntos).
    """
    set_committed_value(dia, "gastos", list(gastos))
    db.delete(dia)