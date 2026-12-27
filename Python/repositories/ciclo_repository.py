from decimal import Decimal
from sqlalchemy.orm import Session, selectinload
from sqlalchemy.orm.attributes import set_committed_value
import models
from dtos.tipos import MOEDA_PADRAO
from repositories import participante_repository
from services import acesso_ciclo


def criar_ciclo(db: Session, ciclo: models.Ciclo):
    db.add(ciclo)
    db.flush()
    db.refresh(ciclo)
    return ciclo

def _filtro_resumo(user_id: str, compartilhadas: bool):
    # Sem `compartilhadas`, só as viagens próprias, de propósito (regra 7 de
    # `docs/viagem-compartilhada.md`): o app publicado trata tudo o que vem
    # aqui como dele. Com ele (só o app novo manda), as próprias e as
    # compartilhadas, pela mesma regra de acesso de `acesso_ciclo`.
    if compartilhadas:
        return acesso_ciclo.condicao_acesso(user_id)
    return models.Ciclo.id_usuario == user_id


def get_ciclos_resumo(
    db: Session,
    user_id: str,
    antes_de: int | None = None,
    skip: int = 0,
    limit: int = 1000,
    compartilhadas: bool = False,
):
    query = (
        db.query(models.Ciclo)
        .options(
            selectinload(models.Ciclo.dias)
            .selectinload(models.Dia.gastos)
            .selectinload(models.Gasto.open_finance_match)
            .selectinload(models.ExpenseTransactionMatch.transacao)
        )
        .filter(_filtro_resumo(user_id, compartilhadas))
    )
    # Uma ordem só (`id` desc) para as duas listas: o cursor `antes_de` vale
    # igual com ou sem as compartilhadas.
    if antes_de is not None:
        query = query.filter(models.Ciclo.id < antes_de)
    return (
        query.order_by(models.Ciclo.id.desc())
        .offset(skip)
        .limit(limit)
        .all()
    )


def existe_ciclo_antes_de(
    db: Session, user_id: str, antes_de: int, compartilhadas: bool = False
) -> bool:
    return (
        db.query(models.Ciclo.id)
        .filter(_filtro_resumo(user_id, compartilhadas), models.Ciclo.id < antes_de)
        .first()
        is not None
    )

def get_ciclo_by_id(db: Session, ciclo_id: int):
    return (
        db.query(models.Ciclo)
        .options(
            selectinload(models.Ciclo.dias)
            .selectinload(models.Dia.gastos)
        )
        .filter(models.Ciclo.id == ciclo_id)
        .first()
    )

def get_user_ciclo_by_id(
    db: Session,
    ciclo_id: int,
    user_id: str,
    para_atualizar: bool = False,
    carregar_viagem: bool = True,
):
    # `para_atualizar` bloqueia a linha do ciclo (SELECT ... FOR UPDATE): duas
    # edições ao mesmo tempo não partem da mesma diária antiga. Toda escrita
    # numa viagem trava o ciclo primeiro (ordem: ciclo → dia(s) → gasto).
    # `carregar_viagem=False` só trava, sem trazer dias e gastos: lançar ou
    # apagar um gasto não precisa ler a viagem inteira.
    # Dono ou convidado (`acesso_ciclo.condicao_acesso`): quem não tem acesso
    # recebe `None` e não trava a linha. O que só o dono faz é barrado antes,
    # por `acesso_ciclo.exigir_dono`.
    query = db.query(models.Ciclo)
    if carregar_viagem:
        query = query.options(
            selectinload(models.Ciclo.dias)
            .selectinload(models.Dia.gastos)
            .selectinload(models.Gasto.open_finance_match)
            .selectinload(models.ExpenseTransactionMatch.transacao)
        )
    query = query.filter(
        models.Ciclo.id == ciclo_id, acesso_ciclo.condicao_acesso(user_id)
    )
    if not para_atualizar:
        return query.first()
    ciclo = query.with_for_update().populate_existing().first()
    # O `FOR UPDATE` daqui não vale para o `EXISTS` de `condicao_acesso`, que
    # no MySQL lê a foto do REPEATABLE READ (tirada antes da trava, pelo
    # `acesso_ciclo.papel`): um convidado removido enquanto este pedido
    # esperava a trava ainda pareceria participante. Com a viagem travada,
    # quem não é o dono tem a participação relida com trava; removido: `None`.
    if (
        ciclo is not None
        and ciclo.id_usuario != user_id
        and not participante_repository.participa(
            db, ciclo_id, user_id, para_atualizar=True
        )
    ):
        return None
    return ciclo


def travar_ciclo_por_id(db: Session, ciclo_id: int):
    """Trava a viagem pelo id, sem conferir acesso.

    Para o aceite do convite (`convite_service.aceitar`): quem entra ainda
    não tem acesso, e é o código válido, conferido antes, que o autoriza.
    Serializa os aceites da mesma viagem (teto de convidados e uso único do
    código) na ordem de sempre: viagem primeiro. E para a nota do convidado
    (`gasto_service._travar_gasto_comprovante`), que confere a participação
    logo depois com `participante_repository.participa(..., para_atualizar=True)`.
    """
    return (
        db.query(models.Ciclo)
        .filter(models.Ciclo.id == ciclo_id)
        .with_for_update()
        .populate_existing()
        .first()
    )


def find_by_client_id(db: Session, client_id: str, user_id: str, para_atualizar: bool = False):
    # `para_atualizar` faz leitura com bloqueio (SELECT ... FOR UPDATE), que no
    # MySQL (REPEATABLE READ) enxerga a linha que outro pedido acabou de
    # gravar; a leitura comum devolveria a foto tirada no início da transação.
    # Só a viagem própria: é a deduplicação do `uix_ciclo_client_id_usuario`,
    # não conferência de acesso.
    query = db.query(models.Ciclo).filter(
        models.Ciclo.client_id == client_id, models.Ciclo.id_usuario == user_id
    )
    if para_atualizar:
        query = query.with_for_update()
    return query.first()


def incrementar_gasto_total(db: Session, ciclo_id: int, valor: Decimal):
    db.query(models.Ciclo).filter(models.Ciclo.id == ciclo_id).update(
        {models.Ciclo.gasto_total: models.Ciclo.gasto_total + valor},
        synchronize_session=False,
    )

def update_ciclo(db: Session, ciclo: models.Ciclo, ciclo_request):
    diaria_mudou = ciclo.diaria != ciclo_request.diaria
    diferenca = ciclo_request.diaria - (ciclo.diaria or Decimal(0))
    ciclo.titulo = ciclo_request.titulo
    ciclo.periodo = ciclo_request.periodo
    ciclo.diaria = ciclo_request.diaria
    ciclo.valor_total = ciclo_request.valor_total
    # App sem a moeda não manda a chave: mantém a gravada. `null` explícito
    # volta para o padrão (a coluna é NOT NULL).
    if "moeda" in ciclo_request.model_fields_set:
        ciclo.moeda = ciclo_request.moeda or MOEDA_PADRAO
    if diaria_mudou:
        # O saldo do dia é a diária menos os gastos dele; diária nova sem
        # recalcular deixaria o relatório e o app com o saldo velho. O ajuste
        # é relativo e feito no banco: gravar `nova_diaria - gastos lidos`
        # apagaria o desconto de um gasto gravado por outro pedido depois da
        # leitura (o `criar_gasto` também desconta com `saldo - valor`).
        db.query(models.Dia).filter(models.Dia.ciclo_id == ciclo.id).update(
            {models.Dia.saldo: models.Dia.saldo + diferenca},
            synchronize_session=False,
        )
        # Os dias já carregados guardam o saldo antigo; a resposta do PUT
        # relê o valor do banco.
        for dia in ciclo.dias:
            db.expire(dia, ["saldo"])
    db.flush()
    db.refresh(ciclo)
    return ciclo

def delete_ciclo(db: Session, ciclo: models.Ciclo, dias: list, gastos: list):
    """Apaga a viagem com exatamente os `dias` e `gastos` lidos com trava.

    Sem isso a cascata do ORM leria `ciclo.dias` e `dia.gastos` sem trava, e
    a foto do REPEATABLE READ (tirada antes de o ciclo ser travado) não
    mostra um gasto lançado por outro pedido logo antes: ele sobraria e o
    MySQL recusaria apagar o dia (FK `gastos_dia.dia_id` sem `ON DELETE
    CASCADE`, 500). Os gastos saem um a um pelo ORM (comprovantes e vínculo
    com a fatura juntos); participantes e convites pela cascata do banco.
    """
    entregar_a_cascata(ciclo, dias, gastos)
    db.delete(ciclo)


def entregar_a_cascata(ciclo: models.Ciclo, dias: list, gastos: list) -> None:
    """Faz a cascata do ORM apagar exatamente os `dias` e `gastos` dados.

    Usado por `delete_ciclo` e por `auth_repository.excluir_usuario_por_id`
    (apagar a conta leva as viagens pela cascata de `User.ciclos`).
    """
    por_dia: dict[int, list] = {dia.id: [] for dia in dias}
    for gasto in gastos:
        por_dia[gasto.dia_id].append(gasto)
    set_committed_value(ciclo, "dias", list(dias))
    for dia in dias:
        set_committed_value(dia, "gastos", por_dia[dia.id])


def listar_ids_do_dono(db: Session, user_id: str, para_atualizar: bool = False) -> list[int]:
    """Ids das viagens próprias (não as compartilhadas), em ordem crescente.

    Com `para_atualizar`, a leitura trava as linhas e o intervalo do índice:
    vê uma viagem gravada depois da foto do REPEATABLE READ e impede outra de
    entrar até o commit.
    """
    query = (
        db.query(models.Ciclo.id)
        .filter(models.Ciclo.id_usuario == user_id)
        .order_by(models.Ciclo.id)
    )
    if para_atualizar:
        query = query.with_for_update()
    return [ciclo_id for (ciclo_id,) in query.all()]
