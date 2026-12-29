# SoftSpend — servidor

API do SoftSpend em FastAPI + SQLAlchemy + Alembic (`Python/`), com o deploy na EC2 (`deploy/`, `.github/workflows/deploy.yml`).
Os apps ficam em repositórios próprios: o iOS em `JoaoFarhat/SoftSpend` (`SoftexVamo/`) e o Android em `JoaoFarhat/SoftSpend.App.Android`.
Mudança que muda o que o servidor recebe ou devolve: entra aqui primeiro e sem quebrar os apps que já estão nas lojas.
Separado do repositório do app iOS em 06/12/2026, com o histórico do `Python/`.

## Build e verificação

```bash
cd Python && python3 -m pip install -r requirements-dev.txt
# REFRESH_TOKEN_SECRET_KEY precisa estar exportada para os testes passarem.
cd Python && SECRET_KEY="..." REFRESH_TOKEN_SECRET_KEY="..." pytest -q
# Atalho multiplataforma com chaves falsas de teste; argumentos vão para o pytest.
cd Python && python scripts/rodar_testes.py
cd Python && SECRET_KEY="..." REFRESH_TOKEN_SECRET_KEY="..." python3 -c "import main; print(len(main.app.routes))"
```

## Bancos de dados

Existem dois: um **MySQL local** (para testes) e o **da AWS** (produção; é um MySQL rodando dentro da própria EC2, sem RDS). O
`.env` da raiz do repo — fora do versionamento — define qual está em uso:

```
DB_USER=softspend_user
DB_PASS=...
DB_HOST=localhost   # local; na AWS, use o IP ou o host da EC2 onde o MySQL roda
DB_NAME=softspend
```

Alternativamente, `DATABASE_URL` sobrescreve tudo isso.

O `alembic/env.py` monta a URL a partir do mesmo `database.py` da aplicação, de
modo que migration e API **nunca apontam para bancos diferentes**. Por isso o
`sqlalchemy.url` do `alembic.ini` está vazio de propósito: quando tinha uma URL
fixa, o alembic ia para um banco que não era o da aplicação. O `env.py` escapa
`%` na URL, porque o `alembic.ini` passa pelo configparser e senhas
url-encoded contêm `%`.

Migrations (aplica no banco apontado pelo `.env`):

```bash
cd Python && alembic -c alembic/alembic.ini upgrade head
```

Para rodar na AWS, ajuste `DB_HOST`/`DATABASE_URL` antes do comando. Migration
nova precisa ser aplicada nos **dois** bancos.

As tabelas foram criadas originalmente por `Base.metadata.create_all`, não por
migration, então um banco novo pode não ter `alembic_version`. Nesse caso
`alembic stamp 663d2dcc98c8` marca a baseline (cujo schema já existe) antes do
`upgrade head`; sem isso a migration inicial falha tentando recriar colunas de
`users`.

Cadeia de migrations:

1. `663d2dcc98c8` — baseline do schema criado por `create_all`: completa
   `users` com `username`, `email`, `senha_hash` e os índices únicos. Num
   banco existente sem `alembic_version`, sem o `stamp` explicado acima o
   `upgrade head` falha com `Duplicate column name 'username'` (ou outra
   coluna de `users`) porque a baseline tenta recriar o que já existe.
2. `a1f4c9b2d7e3` — adiciona `gastos_dia.comprovante_key`. Sem ela,
   listar gastos ou anexar nota falha com
   `Unknown column 'gastos_dia.comprovante_key'`.
3. `3e17707010d8` — adiciona `client_id` em `ciclos`, `dias` e `gastos_dia`
   com índices e unique constraints. Sem ela, qualquer rota que toque
   `client_id` falha com `Unknown column 'ciclos.client_id' in 'field
   list'` (erro 1054 do MySQL).
4. `b2c4d6e8f0a1` — muda `users.id` de Integer auto-increment para String(36)
   UUID. Gera UUIDs para usuários existentes e atualiza `ciclos.id_usuario`.
   Sem ela, o cadastro grava o UUID string num `users.id` inteiro e o MySQL
   responde `Incorrect integer value ... for column 'id'` (erro 1366).
   **Sem downgrade** — UUIDs não podem ser revertidos para inteiros sequenciais.
5. `335cdb5f77dd` — converte valores monetários para `DECIMAL(10, 2)`.
   Sem ela não há erro SQL imediato: as colunas ficam `FLOAT` e saldos,
   totais e relatórios voltam a ter erro de arredondamento binário.
6. `97ea189fc3da` — adiciona `refresh_tokens`. Sem ela, o login falha ao
   gravar a sessão com `Table 'softspend.refresh_tokens' doesn't exist`.
7. `c4d8f2a6b9e0` — adiciona as tabelas Open Finance: conexões Pluggy,
   cartões de crédito, faturas e transações. Sem ela, as rotas do Open
   Finance falham com `Table 'softspend.open_finance_connections' doesn't
   exist` (ou de uma das tabelas filhas) quando `OPEN_FINANCE_ENABLED=true`.
8. `d6f1a9c3b8e4` — adiciona `expense_transaction_matches`, o vínculo entre
   gastos do SoftSpend e transações da fatura. Sem ela, a conciliação e
   `GET /api/open-finance/matches` falham com
   `Table 'softspend.expense_transaction_matches' doesn't exist`.
9. `e8a2b5c7d9f1` — adiciona `refresh_tokens.session_id` (indexada, NOT NULL).
   Linhas antigas recebem o próprio `id`. Sem ela, login e qualquer rota
   autenticada falham com `Unknown column 'refresh_tokens.session_id'`.
10. `f2c4e6a8b0d2` — fatura importada por arquivo (§2.6): `credit_card_accounts`
    ganha `origem` (`PLUGGY`/`FATURA`, default `PLUGGY`) e `conexao_id` passa a
    aceitar NULL (cartão importado não tem conexão Pluggy). Sem ela, gravar
    uma fatura importada falha com
    `Unknown column 'credit_card_accounts.origem'`. O downgrade apaga
    as linhas `FATURA` com as filhas e devolve `conexao_id` a NOT NULL.
11. `a7c3e9f1b5d2` — assinatura AS1: tabelas `assinaturas` (uma por usuário,
    FK para `users` com `ON DELETE CASCADE`) e `apple_notificacoes`
    (`notification_uuid` único). Sem ela, `GET /api/assinatura` e as 4 rotas
    bloqueadas falham com `Table 'softspend.assinaturas' doesn't exist`. A
    AS2 não tem migration (o índice único de `original_transaction_id` já
    está nesta).
12. `b8e4d2f6a1c3` — adiciona `dias.data_dia` (`DATE` anulável, índice
    `(ciclo_id, data_dia)`) com backfill pela hora UTC do instante
    (`docs/data-do-dia.md` §4). Sem ela, `POST /dias` e `/dias/lote`
    falham com `Unknown column 'dias.data_dia'` e o `DiaResponse` devolve
    `data_local` só pelo fallback. O downgrade só derruba índice e coluna.
13. `b9d4f1a3c6e8` — "Esqueci minha senha": tabela `codigos_redefinicao_senha`
    (uma linha por usuário, só o HMAC do código, `expires_at`, `tentativas`;
    FK para `users` com `ON DELETE CASCADE`). Sem ela, `POST
    /auth/senha/esqueci` falha com `Table 'softspend.codigos_redefinicao_senha'
    doesn't exist`.
14. `c1e5a7b3d9f2` — moeda e cotação: `ciclos.moeda` (`String(3)` NOT NULL,
    `server_default 'BRL'`) e, em `gastos_dia`, `moeda_original`
    (`String(3)`), `valor_original` (`Numeric(12, 2)`) e `cotacao`
    (`Numeric(14, 6)`, reais por 1 unidade), anuláveis. Sem ela, qualquer
    rota de ciclo ou gasto falha com `Unknown column 'ciclos.moeda'`.
15. `d3f7b1c5e9a2` — assinatura do Google Play (App Android, fase 7):
    `assinaturas` ganha `loja` (`apple`/`google`, `server_default 'apple'`) e
    `google_purchase_token` (índice único), `google_order_id`,
    `google_produto`, `google_status` (default `none`), `google_expira_em`,
    `google_renovacao_automatica`, `google_atualizado_em`; tabela
    `google_notificacoes` (`message_id` único). Sem ela, qualquer rota
    autenticada que olhe a assinatura falha com `Unknown column
    'assinaturas.loja'`. O downgrade apaga só os dados do Google.
16. `e6a8c1d4b7f0` — teto diário de IA persistente: tabela `uso_ia` com uma
    linha por (`usuario_id`, `tipo`, `dia` UTC), chave primária composta e
    FK para `users` com `ON DELETE CASCADE`. Sem ela, a reserva de cota de
    `POST /gastos/extrair` e `POST /api/faturas/ler` com PDF falha antes da
    chamada à IA com `Table 'softspend.uso_ia' doesn't exist`. O downgrade
    derruba a tabela.
17. `e5b7c9d1f3a4` — tabela `pluggy_eventos` (eventos do webhook do Pluggy
    gravados antes da resposta; `event_id` único, índice
    `(status, proxima_tentativa)`). Sem ela, `POST /api/webhooks/pluggy`
    responde 500 com `Table 'softspend.pluggy_eventos' doesn't exist` (o
    Pluggy reenvia) e o worker só loga o erro. Só importa com
    `OPEN_FINANCE_ENABLED=true`. O downgrade apaga a tabela.
18. `f4a6c8e0b2d4` — tabela `uso_email` (teto diário do relatório por
    e-mail: uma linha por (`escopo`, `dia` UTC), escopo = id da conta ou
    `geral`, sem FK). Sem ela, `POST /ciclos/{id}/export/email` com a chave
    ligada falha com `Table 'softspend.uso_email' doesn't exist`. O
    downgrade apaga a tabela.
19. `f7a9c3e1b5d4` — adiciona `gastos_dia.pago_por` (`String(12)` anulável).
    Gastos antigos ficam `NULL` ("não informado"), sem backfill. Sem ela,
    rotas de gasto e resumo da viagem falham com `Unknown column
    'gastos_dia.pago_por'`. O downgrade só derruba a coluna.
20. `f4b8d2a6c0e3` — viagem compartilhada (base): tabela
    `ciclo_participantes` (FKs para `ciclos` e `users` com `ON DELETE
    CASCADE`, único `uix_ciclo_participante (ciclo_id, user_id)`) e
    `gastos_dia.criado_por` (`String(36)` anulável, FK `ON DELETE SET NULL`,
    indexada). Sem ela, qualquer rota de viagem, dia ou gasto falha com
    `Table 'softspend.ciclo_participantes' doesn't exist`. O downgrade apaga a
    tabela e a coluna; os gastos ficam.
21. `a3c5e7b9d1f4` — convite da viagem compartilhada: tabela
    `ciclo_convites` (só o HMAC do código, único
    `uix_ciclo_convite_codigo_hmac`; `expires_at`, `usado_por` com FK `ON
    DELETE SET NULL`, `usado_em`, `cancelado_em`; `ciclo_id` com `ON DELETE
    CASCADE`). Sem ela, as rotas de convite falham com `Table
    'softspend.ciclo_convites' doesn't exist`. O downgrade apaga a tabela;
    quem já entrou continua participante.
22. `e5b9d3a7c1f4` — tabela `cotacoes_dia` (fechamento PTAX por dia: `data`,
    `moeda`, `venda` `Numeric(18, 8)` anulável, `criado_em`; único
    `uix_cotacao_dia_data_moeda`). Sem ela, `GET /cotacao/{moeda}` falha
    com `Table 'softspend.cotacoes_dia' doesn't exist`. O downgrade só
    apaga a tabela (é cache).
23. `a8d2f4c6e0b3` — hora do lançamento: `gastos_dia.criado_em` e
    `ciclos.criado_em` (`DateTime` anulável, sem default do banco), **sem
    backfill** (antigos ficam `NULL`). Sem ela, qualquer rota de viagem ou
    gasto falha com `Unknown column 'ciclos.criado_em'`. O downgrade só
    derruba as duas colunas.

## Relatório por e-mail (servidor)

Spec: `docs/relatorio-por-email.md`. `POST /ciclos/{id}/export/email`
(`{"email", "formato": "pdf"|"csv"}`; login, `exigir_assinatura`,
`5/minute`, handler síncrono) manda o relatório como anexo pelo SES.

- `RelatorioEmailRequest`: `EmailStr` só ASCII, sem `Nome <...>`, um
  destinatário, `extra="forbid"`; senão 422. Sem acesso à viagem (nem
  dono nem convidado): 404.
- Anexo: CSV = `gerar_csv` (bytes do export); PDF = `gerar_pdf(ciclo,
  links=False)` — miniatura sem o link "original" e sem assinar URL.
  Acima de 10 MB (`email_service.RELATORIO_MAX_BYTES`): `413
  anexo_grande_demais`, sem SES e sem gastar vaga.
- `email_service.enviar_relatorio`: `EmailMessage` (política SMTP) com
  `text/plain` e o anexo, enviado como `Content.Raw` (precisa de
  `ses:SendRawEmail`), `Reply-To` = e-mail da conta, assunto "Relatório da
  viagem <título>". Nome/título/período em uma linha (`_linha_unica`).
  **Lança** `FalhaEnvioEmail`: a rota devolve a vaga e responde `503
  email_send_failed`.
- `services/limite_email.py` (molde do `limite_ia.py`, tabela `uso_email`):
  `EMAIL_RELATORIO_LIMITE_DIARIO` (5, por conta) e
  `EMAIL_RELATORIO_LIMITE_GERAL` (200, servidor), `0` desliga; `429
  daily_email_limit` / `global_email_limit`. Depois de achar a viagem e a
  conta e antes de montar o anexo, `conferir_vaga` lê o `n` de hoje dos dois
  escopos com SELECT simples — sem trava, sem `commit`/`rollback`, teto `0`
  ignorado — e recusa quando `n >= teto`. Essa conferência não reserva: o
  `contar` segue depois do anexo pronto como a reserva de verdade, com a
  conta travada antes do `geral` e a recusa do `geral` desfazendo as duas.
  Excluir a conta apaga as linhas dela (`auth_repository.excluir_usuario_por_id`).
- `EMAIL_RELATORIO_ENABLED` (lida a cada pedido, só `true`) mais
  `EMAIL_REMETENTE`: senão `503 email_unavailable`. `GET /api/features`
  devolve `email_relatorio` com o mesmo valor.
- Log só com id do ciclo, formato, bytes e tempo (ou o `Error.Code` do
  SES); nunca o destinatário. Testes em `tests/test_export_email.py`.

## Moeda da viagem e cotação do gasto (servidor)

- `MOEDAS_ACEITAS` (`dtos/tipos.py`): BRL, USD, EUR, GBP, JPY, ARS, UYU,
  PYG, CLP, COP, MXN, CAD, AUD, CHF, CNY. Fora da lista: 422.
- `CicloRequest.moeda` opcional: ausente no `POST` vira "BRL"; no `PUT`,
  ausente mantém a gravada e `null` volta a "BRL".
- `GastoRequest`: `moeda_original`, `valor_original` e `cotacao` juntos ou
  nenhum; `moeda_original` nunca "BRL"; `valor` tem de bater com
  `valor_original × cotacao` (2 casas, `ROUND_HALF_UP`, tolerância R$ 0,01).
  Senão 422. No `PUT`, qualquer uma das três chaves presente regrava as três
  (`null` limpa). Sem nenhuma (o app antigo não as manda), o gravado fica só
  se o `valor` novo ainda bater com `valor_original × cotacao` pela mesma
  regra; se não bater, o servidor limpa os três — o gasto passa a ser em
  reais — e loga só o id do gasto.
- `valor` segue em reais e é o único que soma em saldo, `gasto_total`,
  diária e relatório. `GastoResponse.cotacao` sai como texto com 6 casas.
- Testes em `tests/test_moeda_cotacao.py`.

## Hora do gasto e da viagem (servidor)

Spec: `docs/hora-do-gasto.md` (cópia da §2 a §4 e da tabela da §6 da spec do
repositório do iPhone).

- `GastoRequest.criado_em` e `CicloRequest.criado_em` (`datetime` opcional)
  só valem no `POST`. `services/hora_do_lancamento.resolver_criado_em(enviado,
  agora)` grava UTC sem fuso e sem fração: sem valor, mais de `FOLGA_FUTURO`
  (5 min) depois de `agora` ou mais de `LIMITE_PASSADO` (400 dias) antes →
  `agora`; senão o enviado em UTC (sem fuso vale UTC). Limites inclusivos.
- Nunca `422` por causa da hora: valor ilegível vira ausente
  (`dtos.tipos.validador_hora_tolerante`), porque um 422 deixaria o gasto
  parado na fila do app.
- A regra roda depois da busca por `client_id` (`criar_gasto`,
  `ciclo_service.montar_ciclo`): reenvio devolve o existente sem trocar a
  hora. O `PUT` não lê a chave.
- `GastoResponse.criado_em` e `CicloResponse.criado_em` saem com `Z`
  (`dtos.tipos.validador_utc`) em toda rota de viagem ou gasto; `null` nos
  antigos (sem backfill). Dias, lote de dias e relatórios não mudaram.
- O relógio é `hora_do_lancamento._agora_utc` (trocado nos testes). Testes em
  `tests/test_hora_do_gasto.py`.

## Quem pagou e a reembolsar (servidor)

Spec: `docs/quem-pagou.md`. `gastos_dia.pago_por` é opcional e aceita só
`PROPRIO`, `EMPRESA` ou `ADIANTAMENTO` (`PAGO_POR_ACEITOS` em
`dtos/tipos.py`); outro valor é 422 e `NULL`/ausência é "não informado".
`POST` sem o campo grava vazio e reenvio por `client_id` não muda a marca.
No `PUT`, sem a chave `pago_por` o servidor mantém a gravada (app antigo);
`null` limpa e valor aceito troca.

`CicloResponse.a_reembolsar` soma o `valor` em reais dos gastos `PROPRIO`
lançados pela conta que pediu, já carregados na resposta — nunca é contador
gravado nem custa SELECT novo. `ciclo_service.anotar` guarda na instância
quem pediu e o dono; o `CicloResponse` lê esses dois em campos com
`exclude=True` (nunca saem no JSON) e compara `lancado_por or dono` com quem
pediu. `lancado_por` vazio vale como dono (gasto antigo ou conta apagada);
sem quem pediu, vale o dono, então viagem sem convidado sai exatamente como
antes. Gasto em moeda estrangeira entra pelo valor convertido. A marca não
altera `saldo`, `gasto_total`, diária, teto da viagem nem conciliação.
Relatório de viagem sem nenhuma marca sai como antes (CSV byte a byte); com
alguma marca, o CSV ganha "A reembolsar" e "Pago por", e o PDF ganha o quadro
do topo, a marca sob a categoria e "Total por quem pagou" com "Não informado"
quando houver. No CSV, no PDF, no ZIP e no anexo por e-mail, "A reembolsar" é
o total de quem exportou; a listagem, "Pago por" e "Total por quem pagou"
seguem com a viagem inteira. Testes em `tests/test_quem_pagou.py` e
`tests/test_reembolsar_por_pessoa.py`.

## Cotação do dia (servidor)

Spec: `docs/cotacao-do-dia.md` (regras 1 a 8).

- `GET /cotacao/{moeda}?data=AAAA-MM-DD` exige login (401) e tem
  `30/minute`, mas fica fora da assinatura. Devolve `moeda`, `cotacao`
  (texto, 6 casas), `data_cotacao` (dia do boletim), `data_pedida`, `data`
  (= `data_cotacao`, nome antigo) e `fonte` `"PTAX"`.
- 422 `moeda_invalida` (`BRL` ou fora de `MOEDAS_ACEITAS`) e
  `data_invalida` (futura ou mais de 5 anos atrás); 404
  `cotacao_indisponivel` (moeda fora do arquivo do dia, ou nada em 7 dias);
  503 `banco_central_indisponivel`.
- Fonte única: `https://www4.bcb.gov.br/Download/fechamento/AAAAMMDD.csv`
  (sem cabeçalho, `;`, 8 colunas, vírgula decimal; coluna 6 = venda; HTTP
  404 = dia sem boletim). Linha fora do formato recusa o arquivo (503).
- `services/cotacao_service.py`: começa na data pedida (padrão hoje em
  Brasília), pula sábado/domingo e recua até 7 dias. Lê `cotacoes_dia`
  primeiro; só baixa o que falta, **depois de encerrar a transação**
  (commit), com `httpx`, 5 s por fase e sem redirecionamento. O pedido tem
  prazo total `PRAZO_TOTAL_SEGUNDOS` (12 s, relógio monotônico): antes de
  cada download o timeout é o menor entre 5 s e o restante; ao voltar, o
  relógio é conferido. Estourou: 503 e nada desta consulta é gravado.
  Grava o arquivo inteiro num savepoint (`IntegrityError` no único = outro
  pedido gravou antes; segue). Dia útil sem arquivo de 3+ dias atrás vira
  linha `moeda = '---'`; hoje e os 2 dias antes nunca são marcados (só 10
  min em memória, contra 404 passageiro ou boletim atrasado). A marca só é
  definitiva quando foi gravada com o dia tendo 7+ dias (`criado_em` −
  `data`); mais nova, é tentada de novo uma vez por pedido. Se o arquivo
  vier, apagar a marca e gravar as linhas ficam no mesmo savepoint; se o
  404 se repetir, o `criado_em` é renovado — mas só quando a consulta
  termina sem falha da fonte nem estouro de prazo.
- Testes em `tests/test_cotacao_do_dia.py`, com Banco Central e relógio
  falsos e a amostra real `tests/fechamento_20261217.csv`;
  `tests/test_cotacao.py` guarda o contrato legado que os apps publicados
  já leem.

## Data do dia (servidor)

Spec: `docs/data-do-dia.md` (tarefa D1). `dias.data` é um **instante** (a
meia-noite local do aparelho em UTC); `dias.data_dia` é a **data de
calendário** (`YYYY-MM-DD`) que o app manda em `data_local`. Ler o dia de
calendário do instante em UTC erra em um dia em todo fuso a leste de
Greenwich — por isso:

- `DiaRequest` aceita `data_local` (`date` opcional, ±5 anos). Vindo, ele
  manda em `data_dia`; sem ele (app antigo), `dia_de_calendario(data)` —
  hora UTC ≥ 11 → dia UTC seguinte (fuso a leste), senão o próprio dia UTC.
  O `data` continua gravado como veio. Reenvio por `client_id` devolve o
  existente sem recalcular `data_dia`.
- `DiaResponse.data_local` devolve `data_dia`, com o mesmo fallback para
  linha que sobrou nula.
- O helper único é `services/dia_calendario.py` (`dia_de_calendario`,
  `data_do_dia` — `data_dia` ou fallback). Toda conta de "dia" lê
  `data_do_dia`, nunca `dia.data` em UTC: `export_service` (relatório
  CSV/PDF, com ordenação por `data_dia` e desempate por `id`),
  `fatura_service.marcar_previa` (`dentro_da_viagem`, `dia_id`, pontuação)
  e `open_finance_reconciliation_service._data_gasto` (janela do match).
- Fora do escopo: `CreditCardBill.closing_date`/`due_date` e a `date` das
  transações da fatura — já são datas de calendário, consistentes entre si.
- Testes em `tests/test_data_do_dia.py`.

## Viagem compartilhada (servidor)

Spec: `docs/viagem-compartilhada.md` (base: regras 1 a 4, 10 e 11;
conciliação: regra 9; convite e participantes: regras 5 a 8, §8).

- `services/acesso_ciclo.py` é o **único** lugar que decide o papel numa
  viagem: `papel(db, ciclo_id, user_id)` → `dono` (`ciclos.id_usuario`),
  `convidado` (linha em `ciclo_participantes`) ou `None`; `exigir_acesso`
  (404) e `exigir_dono` (404, ou 403 `"Só quem criou a viagem pode fazer
  isso"` para o convidado). `condicao_acesso` é a mesma regra em SQL, usada
  pelo `ciclo_repository.get_user_ciclo_by_id` — quem não tem acesso não
  acha nem trava a viagem. Com `para_atualizar`, depois da trava da viagem,
  quem não é o dono tem a participação relida com `FOR UPDATE`
  (`participante_repository.participa(..., para_atualizar=True)`; o `EXISTS`
  lê a foto do REPEATABLE READ): convidado removido enquanto esperava a trava
  recebe 404 e não grava nada. Rota nova de viagem, dia, gasto ou comprovante
  passa por ela (o `test_lista_cobre_todas_as_rotas` cobra).
- Convidado: lê viagem e dias, cria/edita/move/apaga qualquer gasto, anexa
  e tira nota, exporta. Só o dono: `PUT`/`DELETE /ciclos/{id}`, criar dias
  (um e lote) e `DELETE /dias/{id}`. Terceira conta: 404 em tudo.
- Fora da função, de propósito: o resumo (`GET /usuario/ciclos/resumo`) sem
  `compartilhadas=true` e a deduplicação de viagem por `client_id` seguem só
  nas viagens próprias.
- Convite (`services/convite_service.py`, `controllers/convite_controller.py`):
  `POST /ciclos/{id}/convites` (dono, com assinatura; `201 {codigo,
  expira_em}`) sorteia 8 caracteres sem 0/O/1/I, válidos 7 dias e uma
  entrada, cancela os abertos e apaga os vencidos/cancelados sem uso há mais
  de 30 dias naquela viagem (o usado fica para o reenvio);
  `DELETE /ciclos/{id}/convites` (dono, sem
  exigir assinatura — desvio deliberado da tarefa, é proteção contra código
  vazado) cancela. O banco guarda só o HMAC
  (`REFRESH_TOKEN_SECRET_KEY`); o código nunca vai para log.
  `POST /convites/aceitar {codigo}` (assinatura de quem entra, `5/minute`):
  errado, vencido, usado e cancelado dão o mesmo `400 invalid_invite_code`;
  reenvio de quem já entrou, dono e quem já participa recebem a viagem (200)
  sem gastar o código; 5 convidados: `409 trip_full`. O aceite trava a
  viagem (`travar_ciclo_por_id`) e relê o convite com `FOR UPDATE`.
- `GET /ciclos/{id}/participantes` (dono ou convidado): dono primeiro, só
  `id`, `username`, `papel`, `entrou_em` — nunca e-mail.
  `DELETE /ciclos/{id}/participantes/{user_id}`: dono remove qualquer
  convidado, convidado só a si (403 para outro), dono sair é `400
  owner_cannot_leave`, quem não participa 404.
- `GET /usuario/ciclos/resumo?compartilhadas=true`: próprias e
  compartilhadas na mesma ordem (`id` desc), com o mesmo cursor `antes_de`.
  `CicloResponse` ganhou `papel` e `membros` (nulo no resumo sem o
  parâmetro, que não consulta participantes — `null` é "não carregado", não
  "sem participantes"). A chave `participantes` nunca sai no `CicloResponse`,
  porque o iPhone a usa como o grupo local do "Dividir com amigos".
  `GastoResponse` ganhou `lancado_por` (`criado_por`; nulo = gasto antigo ou
  conta apagada).
- `criar_gasto` grava `gastos_dia.criado_por`; a conciliação usa quem lançou
  (`acesso_ciclo.conta_que_lancou`: `criado_por`, vazio = dono), não quem
  editou — no gasto, na prévia da fatura e na volta em lote. A prévia com
  `ciclo_id` aceita convidado e olha só os gastos dele;
  confirmar e apagar vínculo seguem só do dono da transação. Nota do
  convidado vai para `comprovantes/<dono>/`.
- Participante apagado perde o acesso no pedido seguinte; conta do convidado
  apagada deixa os gastos com `criado_por` vazio; dono apagando a viagem ou a
  conta apaga tudo (cascata do banco — nos testes, `PRAGMA foreign_keys=ON`).
- Testes em `tests/test_viagem_compartilhada.py` e
  `tests/test_viagem_convite.py`.

## Resumo das viagens (servidor)

`GET /usuario/ciclos/resumo` devolve os ciclos do usuário em `id` desc,
com dias, gastos e vínculos, e aceita `limit` (1–1000, padrão 1000),
`skip` e o cursor `antes_de` (`id < antes_de`). O corpo continua uma
lista. Quando existe página seguinte, a resposta traz
`X-Proximo-Antes-De` com o id do último ciclo da página; o cliente manda
esse valor em `antes_de` (com `skip=0`) na próxima chamada. Sem o
cabeçalho, acabou — inclusive numa última página cheia, porque o servidor
faz uma consulta de existência em vez de inferir pelo tamanho. Quem quer
página menor manda `limit` (por exemplo, `limit=20`). Baixar o padrão
para 20 fica para depois da confirmação de que os apps publicados já
paginam. O CORS expõe `X-Proximo-Antes-De` para clientes web.
Testes em `tests/test_ciclos_resumo.py`.

## Paginação das listas de cartão e fatura (servidor)

`GET /api/faturas`, `GET /api/open-finance/cards`,
`GET /api/open-finance/cards/{cartao_id}/bills` e
`GET /api/open-finance/cards/{cartao_id}/transactions` aceitam `limit`
(1–1000, padrão 1000), `skip` e o cursor `antes_de`. O corpo continua
uma lista; quando existe página seguinte, a resposta traz
`X-Proximo-Antes-De` para ser devolvido sem alteração em `antes_de` (com
`skip=0`). Sem o cabeçalho, acabou — inclusive numa última página cheia,
porque a consulta lê `limit + 1` em vez de inferir pelo tamanho.

Diferente do resumo das viagens, a ordenação visível não mudou: cartões em
`created_at` desc, faturas em `due_date` desc e transações em `date` desc,
sempre com desempate por `id` desc. Como essa ordenação não acompanha o
`id` (uma fatura antiga pode ser importada depois da nova), o cursor é
**opaco**: `repositories/paginacao.py` codifica o valor de ordenação e o
`id` em base64url. Não compare com o id da linha nem monte o valor no
cliente. Por carregar data e id, o cursor continua válido se a linha que o
originou for apagada entre duas páginas. Cursor malformado responde 422.
Testes em `tests/test_fatura_s2.py` e
`tests/test_open_finance_paginacao.py`.

## Pacote ZIP do export (servidor)

Spec: `docs/pacote-zip.md`. `GET /ciclos/{id}/export?formato=zip` (mesma rota,
login e assinatura do PDF/CSV) devolve `relatorio.pdf`, `relatorio.csv` e
`comprovantes/NNN_AAAA-MM-DD_titulo.ext`, com `NNN` igual à coluna "#" do PDF.

- `export_service.gerar_zip` monta num temporário em `ZIP_PASTA`
  (`EXPORT_ZIP_PASTA`, padrão `<tmp>/softspend-pacotes`), `ZIP_STORED`;
  `storage_service.baixar_original` copia cada nota em blocos de 1 MB para
  um arquivo parcial (nunca a nota inteira na memória).
- O PDF ganha miniatura + nome do arquivo e o CSV a coluna "Arquivo do
  comprovante" só dentro do ZIP (`arquivos_zip`); sem ele, `gerar_pdf` e
  `gerar_csv` saem com os bytes de antes.
- Nota que não baixou — inclusive key fora de `comprovantes/<id do dono>/`,
  que nunca é baixada e vira log só com o id do gasto: `FALTANDO.txt` e
  "(indisponível)", status 200.
- Mais de 400 notas ou 300 MB somando notas, PDF, CSV e `FALTANDO.txt`:
  `413 pacote_grande_demais`. Um pacote por vez (espera 30 s) e disco com
  300 MB + 100 MB livres, senão `503 tente_de_novo`. Sem bucket: 503.
  `5/hour` por usuário só para `formato=zip` (`exempt_when`).
- O ZIP é apagado no `finally` do envio (`_PacoteTemporarioResponse`), em
  erro e na subida da API (`lifespan` → `limpar_temporarios`); se o erro
  acontece depois da montagem mas antes do envio, o
  `PacoteTemporarioMiddleware` externo apaga o caminho de `request.state`.
  Nunca vai para o bucket. Log só com contagens, tamanho e tempo.
- Testes em `tests/test_export_zip.py` (S3 falso). A comparação de bytes do
  PDF/CSV usa a cópia congelada `tests/dados/export_service_antes.py`.

## Isolamento por usuário (UUID)

O `User.id` no backend é UUID string. Cada usuário tem identificador globalmente
único — impossível colidir entre ambientes (dev/prod).

## Variáveis de ambiente (backend)

Leitura de comprovante e de fatura com o Claude (`docs/leitura-por-claude.md`;
`services/claude_client.py`, usado por `ocr_service.py` e `fatura_ia_service.py`):

| Variável | Default | Descrição |
| --- | --- | --- |
| `ANTHROPIC_API_KEY` | — | Sem ela a leitura por IA fica desligada (comprovante 422, fatura em PDF 503) |
| `ANTHROPIC_MODEL_NAME` | `claude-haiku-5-5` | Modelo das duas leituras |
| `CLAUDE_EFFORT` | `low` | `low`, `medium` ou `high`; lida a cada chamada, valor inválido vira `low` |
| `OCR_MAX_IMAGE_SIZE` | `1280` | Maior lado da imagem enviada |
| `OCR_JPEG_QUALITY` | `80` | Qualidade do recompactamento |
| `IA_LIMITE_DIARIO_COMPROVANTE` | `60` | Teto diário de leituras de comprovante por usuário; `0` desliga |
| `IA_LIMITE_DIARIO_FATURA` | `10` | Teto diário de leituras de fatura em PDF por usuário; `0` desliga |

- Pedido: `messages.create` com saída estruturada (`output_config.format`,
  esquemas `SCHEMA` escritos à mão nos dois serviços) e `effort`; nunca
  `temperature`/`top_p`/`top_k` nem prefill (o Haiku 5.5 recusa com 400).
  Comprovante: imagem JPEG base64, 1.024 tokens de saída, timeout 12 s.
  Fatura: PDF como bloco `document` base64, 16.384 tokens, timeout 60 s.
  Os dois com `max_retries=1`.
- `claude_client.ler_json` traduz em `ClaudeSemResposta` sem crédito (402, ou
  400 "credit balance"), chave inválida (401/403), 429, 5xx/529 e rede/timeout.
  Aí a vaga do dia volta e a resposta é a mesma de "sem chave": comprovante
  `422` "A leitura automática está indisponível agora; preencha o gasto à mão"
  (`SemRespostaClaude`), fatura `503` (`ErroFaturaSemResposta`). O log sai uma
  vez por hora por motivo, só "Claude sem resposta: <motivo>".
- Outro 400 (pedido recusado) sobe cru: 500 genérico e a vaga fica gasta.
  `stop_reason` `refusal` ou JSON inválido: 422 "Não foi possível ler…", vaga
  gasta. Na fatura, `max_tokens`: 422 "Fatura grande demais; envie em OFX ou CSV".
- Saiu o `aquecer()` do Gemini no `lifespan`: a API não tem arranque a frio
  e a chamada gastaria crédito a cada reinício.
- Testes usam `tests/claude_falso.py` (`ClienteClaudeFalso`, `erro_api`);
  nenhum chama a Anthropic.

O teto diário (`services/limite_ia.py`, `docs/publicacao.md` §3) fica na
tabela `uso_ia`, uma linha por (usuário, tipo, data UTC). A reserva usa um
upsert dentro de uma transação curta, com commit imediato quando há vaga:
deploy/restart não zera a contagem, o mesmo teto vale para todos os
workers/processos e um rollback posterior da requisição não devolve uma
leitura que a IA respondeu.
No MySQL a decisão não sai do `rowcount`: o SQLAlchemy liga
`CLIENT_FOUND_ROWS`, que conta a linha encontrada mesmo quando o UPDATE não
muda valor. O upsert usa `teto + 1` como sentinela de recusa, o serviço relê
`n` enquanto a transação ainda segura o lock da linha e o rollback desfaz a
sentinela antes do 429; `n == teto` é reserva válida, não recusa. Como commit
e rollback encerram a transação em andamento, `contar`/`devolver` só podem ser
chamados antes de qualquer escrita de domínio pendente (as duas rotas atuais
são leituras até aí). O `contar` roda depois do login, da assinatura e da
validação do arquivo, e antes da chamada ao Claude — arquivo recusado na
validação não gasta cota. Em `POST /api/faturas/ler` só o PDF conta (OFX e CSV
não vão à IA). Estourado, a resposta é `429` com
`{"error": "daily_ai_limit"}` e `request_id`.

Leitura por IA num lugar só (`services/leitura_ia.py`, `docs/arquitetura.md`
§1): `leitura_ia.ler(db, user_id, tipo, entrada)` confere a assinatura
(`assinatura_service.exigir_acesso`; sem acesso, 403 sem reservar vaga),
reserva a vaga (`limite_ia.contar`), chama o leitor do tipo dentro de
`claude_client.acompanhar()` e, em **qualquer** exceção, devolve a vaga se o
Claude não atendeu. "Atendeu" = `ler_json` recebeu resposta ou a API recusou
o pedido (ex.: o 400 de arquivo, que segue gastando a vaga). Os controllers
só validam o arquivo e traduzem para HTTP; a dependência `exigir_assinatura`
continua nas rotas para o 403 vir antes da validação. Testes em
`tests/test_unidade_de_trabalho.py` e `tests/test_limite_ia.py`.

Armazenamento de notas fiscais (`services/storage_service.py`), compatível com
AWS S3, Cloudflare R2, Supabase Storage e MinIO:

| Variável | Default | Descrição |
| --- | --- | --- |
| `S3_BUCKET` | — | **Obrigatória** para habilitar o anexo de notas; sem ela as rotas de comprovante respondem 503 |
| `S3_ACCESS_KEY_ID` | — | Credencial |
| `S3_SECRET_ACCESS_KEY` | — | Credencial |
| `S3_ENDPOINT_URL` | — | Necessária para R2/Supabase/MinIO; omitir na AWS |
| `S3_REGION` | `auto` | Use a região real na AWS |
| `S3_PUBLIC_BASE_URL` | — | Se definida, a URL é `{base}/{key}`; senão gera URL assinada |
| `S3_URL_EXPIRACAO` | `3600` | Validade da URL assinada, em segundos. Recomenda-se 1h em produção |
| `S3_MAX_IMAGEM_PIXELS` | `70_000_000` | Teto de pixels (largura × altura) das imagens aceitas, conferido no cabeçalho antes de decodificar; acima dele o upload e o OCR respondem 422 |

Open Finance com Pluggy (`services/open_finance_service.py`):

| Variável | Default | Descrição |
| --- | --- | --- |
| `OPEN_FINANCE_ENABLED` | `false` | Com `false` as rotas `/api/open-finance/*`, `/api/connect-token` e `/api/webhooks/pluggy` não são registradas (404) e `GET /api/features` devolve `{"open_finance": false}`; nenhuma variável `PLUGGY_*` é necessária. Com `true` tudo funciona como antes |
| `PLUGGY_CLIENT_ID` | — | Credencial da aplicação no Pluggy; sem ela `/api/connect-token` responde 503 |
| `PLUGGY_CLIENT_SECRET` | — | Segredo da aplicação no Pluggy; somente no backend |
| `PLUGGY_API_URL` | `https://api.pluggy.ai` | Base URL da API |
| `PLUGGY_WEBHOOK_SECRET` | — | **Obrigatória** para habilitar o webhook; cadastre no Dashboard do Pluggy como valor do header `X-Pluggy-Webhook-Secret` |
| `PLUGGY_TIMEOUT_SECONDS` | `10` | Timeout das chamadas HTTP ao Pluggy |

O webhook precisa ser cadastrado no Dashboard do Pluggy com URL pública
`https://<domínio>/api/webhooks/pluggy` e o segredo no header
`X-Pluggy-Webhook-Secret`. O servidor aceita o segredo **somente nesse
cabeçalho**; `?token=` não é aceito porque query string vai para access logs.
Um `webhookUrl` em Item/Connect Token não envia headers customizados, então o
backend não envia mais `webhookUrl` no connect token e `PLUGGY_WEBHOOK_URL`
saiu de uso. Se algum ambiente já usou `?token=`, trate o valor como vazado e
gere um segredo novo ao cadastrar o header.

O webhook grava antes de responder (`services/pluggy_eventos_service.py`,
tabela `pluggy_eventos`): valida o segredo (só no header), grava o corpo cru com o
`eventId` (único; sem ele, o sha256 do corpo) e só responde 200 depois do
commit — reenvio responde `{"received": true, "duplicate": true}` sem gravar;
falha do banco dá 500 e o Pluggy reenvia. Um worker no mesmo processo
(ligado no `lifespan` do `main.py` só com `OPEN_FINANCE_ENABLED=true`) pega
um evento por vez (`SELECT ... FOR UPDATE SKIP LOCKED` + `UPDATE`
condicional para `processando` com `travado_ate` de 10 min: dois workers
nunca pegam o mesmo), chama `open_finance_service.processar_evento` e marca
`feito`; na falha, `falhou` com `proxima_tentativa` em 30 s, 1 min, 2 min…
até 1 h, no máximo 10 tentativas (`proxima_tentativa` nula = desistiu; 4xx
do Pluggy fora 408/429, `ItemSemUsuario` e payload inválido desistem na
hora). Trava vencida com 10+ tentativas vira `falhou` sem nova tentativa,
para um evento que derruba o processo não rodar para sempre. Ao subir, o
worker roda na hora e pega os pendentes; evento interrompido por
desligamento volta a `pendente`, e o de um processo que morreu volta quando
a trava vence. `feito` com mais de 30 dias é apagado.
`processar_evento` e `_sincronizar_item_com_log` relançam a falha (antes
engoliam). Evento antigo reprocessado depois de um novo pode regravar um
status de item velho (`item/error` depois de `item/updated`); a próxima
sincronização corrige. Testes em `tests/test_pluggy_eventos.py`.

A importação roda pelo worker nos eventos `item/created`, `item/updated`,
`transactions/created` e `transactions/updated`. Também existe sincronização
manual em `POST /api/open-finance/items/{item_id}/sync`, que valida o
`clientUserId` do Item contra o usuário autenticado.
`POST /api/connect-token` com `itemId` exige uma conexão gravada daquele
item para o usuário autenticado; item inexistente ou de outra conta recebe o
mesmo 404, sem chamar o Pluggy. O `upsert_conexao` nunca troca o dono de uma
conexão gravada: divergência de usuário interrompe a importação e sai em log.
O app pode consultar:

- `GET /api/open-finance/connections`
- `GET /api/open-finance/cards`
- `GET /api/open-finance/cards/{cartao_id}/bills`
- `GET /api/open-finance/cards/{cartao_id}/transactions`
- `GET /api/open-finance/bills/{fatura_id}` — fatura com suas transações e o
  vínculo de cada transação com um gasto do usuário
- `GET /api/open-finance/matches` — vínculos gasto/transação do usuário
- `POST /api/open-finance/matches/{match_id}/confirm` — confirma um match
  ambíguo, mudando o status para `CONFIRMED`
- `DELETE /api/open-finance/matches/{match_id}` — remove o vínculo para o
  gasto voltar a `PENDENTE`

Somente contas `type=CREDIT` e `subtype=CREDIT_CARD` são importadas. Transações
são buscadas por `GET /v2/transactions` e vinculadas à fatura por
`creditCardMetadata.billId` quando o Pluggy envia esse campo. Após a
importação, `services/open_finance_reconciliation_service.py` compara gastos
ainda não vinculados lançados pela mesma conta (`criado_por`, vazio = dono da
viagem) com transações do mesmo usuário usando valor exato, janela de data e
similaridade textual. Na volta em lote, `conciliar_usuario`
lê as transações sem vínculo uma única vez e as indexa em memória por valor e
dia; a criação/edição de um gasto individual segue consultando só a janela no
banco. `GastoResponse` expõe
`open_finance_status` (`PENDENTE`, `AUTO_MATCHED`, `REVIEW` ou `CONFIRMED`) e
o detalhe em `open_finance_match`. Testes em
`tests/test_open_finance_conciliacao.py`.

Importar fatura por arquivo (`docs/cartao-sem-open-finance.md` §2, tarefas S1
e S2). Todas as rotas ficam em `controllers/fatura_controller.py` sob
`/api/faturas`, sempre registradas — não dependem de `OPEN_FINANCE_ENABLED`
nem de `PLUGGY_*`:

- `POST /api/faturas/ler` (multipart `arquivo`, `senha?`, `ciclo_id?`) lê o
  arquivo e devolve a prévia **sem gravar nada** (nem banco, nem S3).
  `arquivo`: PDF até 10 MB e 20 páginas, OFX ou CSV até 2 MB; `senha?` para
  PDF protegido (regravado sem proteção em memória pelo `pypdfium2`; a senha
  nunca é guardada nem logada). Todo uso do `pypdfium2` fica dentro da
  trava `services/pdfium_seguro.trava_pdfium` — ele não é seguro entre
  threads e as leituras rodam em threads do FastAPI.
  `services/fatura_arquivo_service.py` detecta
  o tipo pelos bytes/cabeçalho, faz o parse de OFX e CSV por regex/`csv`
  (sem IA) e aplica a validação e o `soma_confere` compartilhados.
  `services/fatura_ia_service.py` manda o PDF nativo ao Claude (mesmas
  `ANTHROPIC_API_KEY`/`ANTHROPIC_MODEL_NAME` do comprovante, mas cliente
  próprio com timeout de 60 s e `MAX_OUTPUT_TOKENS` 16.384; sem a chave, sem
  crédito ou com o Claude fora do ar só o PDF dá `503` — OFX e CSV
  funcionam). O log leva só tamanho, tempo, nº de compras e tokens de
  entrada/saída — nunca descrição, valor ou senha. Com `ciclo_id`
  (sem acesso à viagem: `404`; convidado aceito),
  `services/fatura_service.marcar_previa` preenche `dentro_da_viagem`
  (data entre o primeiro e o último dia do ciclo), `dia_id` e `match` — a
  mesma `_pontuacao` da conciliação real, com atribuição gulosa pela maior
  pontuação (um gasto casa com uma compra só e vice-versa; `>= 80` sem
  empate `AUTO_MATCHED`, `65+` ou empate `REVIEW`) sobre os gastos do ciclo
  ainda sem vínculo lançados pela mesma conta (`criado_por`, vazio = dono).
  Estorno e encargo nunca casam.
- `POST /api/faturas` recebe a `FaturaLida` da prévia já sem as compras
  descartadas, grava tudo de forma idempotente e roda `conciliar_usuario`.
  `services/fatura_service.py` acha ou cria o cartão por (usuário, emissor,
  final) — `origem = 'FATURA'`, `conexao_id = NULL` — e a fatura por
  (cartão, vencimento), atualizando o total se mudou. Cartão e fatura novos
  têm id derivado da chave (`account_id` = `fatura:` + sha256 de usuário,
  emissor e final; `bill_id` = `fatura:` + sha256 de `account_id` e
  vencimento): dois `POST` simultâneos batem no único da coluna no `flush`
  e o refaz do `IntegrityError` acha os do outro pedido, sem nada em dobro
  (`tests/test_fatura_corrida.py`). A busca segue pelos campos, então
  cartões e faturas antigos, de id com uuid, continuam achados. O `transaction_id` é
  `fatura:` + sha256 de usuário, cartão, data, valor, descrição
  normalizada, parcela, tipo e ordem entre iguais (duas compras idênticas
  no mesmo dia continuam duas; reimportar não duplica).
- `POST /api/faturas/{id}/conciliar` roda a conciliação de novo (o app
  chama depois de sincronizar os gastos criados na conferência).
- `GET /api/faturas` e `GET /api/faturas/{id}` — histórico e detalhe, só do
  usuário e só `origem = FATURA`.
- `DELETE /api/faturas/{id}` — apaga a fatura, suas compras e os vínculos;
  os gastos ficam (voltam a `PENDENTE`).
- `POST /api/faturas/matches/{id}/confirm` e
  `DELETE /api/faturas/matches/{id}` — mesmo efeito das rotas do
  Open Finance, chamando as mesmas funções do `open_finance_repository`.

O `_pontuacao`/`_pontuacao_texto` de `open_finance_reconciliation_service.py`
aceitam qualquer objeto com `amount`, `date` (`date` ou `datetime`) e
`merchant_name`/`description`, sem mudar regra nenhuma — a prévia pontua
compras ainda não gravadas por um adaptador (`_CompraComoTransacao`).

`gasto_service.criar_gasto` chama `conciliar_gasto` ao gravar o gasto: um gasto
sincronizado depois da importação da fatura pode ganhar o vínculo sem uma
chamada extra a `/conciliar` (o endpoint continua disponível para reprocessar).

Assinatura AS1 (`docs/publicacao.md` §1.4; decisões de 13/11: 14 dias
grátis, sem assinatura bloqueia ciclo novo, IA, importar fatura e exportar).

- `models/assinatura.py`: `Assinatura` (tabela `assinaturas`, uma linha por
  usuário: `app_account_token` UUID gerado no servidor,
  `original_transaction_id` único, `produto`, `ambiente`, `status`,
  `expira_em`, `carencia_ate`, `renovacao_automatica`, `atualizado_em`,
  datas em UTC sem fuso) e `AppleNotificacao` (tabela `apple_notificacoes`,
  só usada na AS2). Excluir a conta apaga a linha (cascade no ORM e na FK).
- `services/assinatura_service.calcular_acesso(assinatura, agora)` é o
  **único** lugar que decide o acesso (função pura, teste de tabela em
  `tests/test_assinatura.py`). Devolve `(status, tem_acesso)` com os estados
  `none`, `trial`, `active`, `grace`, `billing_retry`, `expired`, `revoked`:
  sem linha ou sem compra é `none`; `expired`/`revoked` gravados valem como
  estão; antes de `expira_em` (estrito) é `trial`/`active`; depois, antes de
  `carencia_ate` (estrito), `grace`; depois disso `billing_retry` (se a
  cobrança vinha falhando) ou `expired`. Acesso só em `trial`, `active` e
  `grace`.
- `GET /api/assinatura` (autenticada) devolve `status`, `tem_acesso`,
  `expira_em`, `produto` e `app_account_token`. A primeira chamada cria a
  linha (`status = none`) e as seguintes devolvem o mesmo token; duas
  primeiras chamadas simultâneas não duplicam (savepoint + releitura com
  `FOR UPDATE`, que no REPEATABLE READ do MySQL vê a linha da outra).
- O bloqueio responde `403` com `{"detail": "subscription_required"}` (mais
  `error` e `request_id`, como os outros erros; exceção própria
  `AssinaturaNecessaria`, porque o handler de `HTTPException` troca `detail`
  por `error`). `dependencies.exigir_assinatura` está em
  `POST /gastos/extrair`, `POST /api/faturas/ler` e
  `GET /ciclos/{ciclo_id}/export`. Em `POST /ciclos` a checagem fica
  **dentro** de `ciclo_service.criar_ciclo`, **depois** da busca por
  `client_id` (AS2, `docs/assinatura.md` §3.3): reenviar um ciclo que já
  existe devolve 200 com ele mesmo sem assinatura, então 403 ali quer dizer
  "não está no servidor". Dias, gastos à mão, sync, login e excluir conta
  nunca bloqueiam.

Assinatura AS2 (`docs/assinatura.md` §2): Apple no servidor.

- `services/apple_service.py` é o único arquivo que importa a
  `app-store-server-library` (fixada em `requirements.txt`), e só dentro das
  classes reais. O resto vê dataclasses (`Transacao`, `Renovacao`,
  `Notificacao`, `EstadoApple`). Duas fábricas, **substituídas nos testes**:
  `obter_verificador(ambiente)` e `obter_cliente_apple(ambiente)` (consulta
  `Get All Subscription Statuses` no ambiente pedido). A verificação tenta
  Production e, com erro de ambiente, Sandbox (`APPLE_ACEITA_SANDBOX`).
  Certificados raiz em `Python/certificados_apple/*.cer`, lidos do disco.
- `assinatura_service.reconciliar(db, assinatura, transacao, renovacao,
  agora, status_apple=None, ambiente=None)` é o único caminho que grava o
  estado da Apple: copia campos e traduz o status (`traduzir_status`: código
  da API 1–5, ou datas quando só há a notificação). Trial = `offerType = 1`
  com `FREE_TRIAL`. O acesso segue em `calcular_acesso`.
- `POST /api/assinatura/transacoes` (`{"jws"}`, autenticada, 20/min):
  `registrar_transacao` verifica, confere bundle, tipo e os dois produtos
  (400), `appAccountToken` de outra conta que existe ou compra de outro
  usuário (409), consulta a Apple **antes** de gravar qualquer coisa (fora
  do ar: 503 sem gravar) e devolve o corpo do GET. Sem `appAccountToken`, ou
  com o token de uma conta apagada (nenhuma linha com ele): liga só se a
  compra estiver livre (`docs/assinatura.md` §2.3.1; o log nunca leva o
  token).
- `POST /api/webhooks/apple` (`{"signedPayload"}`, sempre registrada, sem
  login): `processar_notificacao`. Inválido 400 sem gravar; UUID repetido
  200; desconhecida 200 e registrada; `TEST` e os tipos de `SO_REGISTRA` só
  registram. O estado vem da API; com ela fora, a notificação só vale se o
  `signedDate` for mais novo que `atualizado_em`. O UUID é gravado no mesmo
  commit do resultado: falha interna dá 500 e a Apple repete.
- Job diário: `python -m services.assinatura_job` (timer
  `deploy/ec2/softspend-assinaturas.timer`, 07:30 UTC, ligado pelo
  `setup.sh` com `APPLE_*` completas e certificados **ou** com
  `GOOGLE_PLAY_CREDENCIAIS`; roda só a loja configurada).
  - Apple (`executar_apple`): linhas com `original_transaction_id` e status
    fora de `expired`/`revoked`, ou que expiraram há até 7 dias, consultadas
    no ambiente da linha.
  - Google (`executar_google`, depois da Apple; `docs/assinatura.md` §9.6):
    linhas com `google_purchase_token` e `google_status` fora de
    `expired`/`revoked`, ou `expired` com `google_expira_em` há até 7 dias
    (`revoked` nunca volta: o estorno não aparece no `subscriptionsv2.get`).
    `obter` + `reconciliar_google`, commit por linha, depois
    `_confirmar_se_pendente`; `obter` devolvendo `None` = "sem estado", linha
    intocada.
  - Falha de uma linha não para as outras; log só com contagens por loja,
    nunca token (nem `token_curto`) ou id. Saída 0; 1 se alguma linha ou
    `acknowledge` falhou, ou se uma loja configurada não tinha como rodar; 2
    se nem Apple nem Google estão configurados.
- Testes em `tests/test_assinatura_as2.py` (`FakeApple`; nenhum chama a
  Apple).

Assinatura no Google Play (`docs/assinatura.md` §9, App Android fase 7). A
assinatura é da conta e vale nas duas lojas, na **mesma linha** de
`assinaturas` (colunas `google_*`; o `app_account_token` é um só e vai como
`obfuscatedExternalAccountId`).

- `assinatura_service.calcular_melhor` roda `calcular_acesso` na Apple e no
  Google (`visao_google`) e fica com a melhor; `tem_acesso` e o `GET` usam
  ela. O `GET /api/assinatura` ganha `loja` (`apple`, `google` ou `null`).
- `services/google_play_service.py` é o único que fala com o Google
  (`subscriptionsv2.get`, `acknowledge`, token OIDC do Pub/Sub), por `urllib`
  (o `httpx` loga a URL com o token). Fábricas trocadas nos testes:
  `obter_cliente_google()` e `_claims_do_token(token)`. Nunca loga o
  `purchase_token` inteiro (`token_curto`) nem as credenciais. As chaves
  públicas do OIDC valem 1 h em memória; a cópia vencida é reserva por no
  máximo 24 h numa queda do Google.
- `POST /api/assinatura/google` (`purchase_token`, `produto`; 20/min): 400
  produto/compra inválidos, 403 `obfuscatedExternalAccountId` ausente ou de
  outra conta que existe (o de uma conta apagada é aceito com a compra
  livre, §2.3.1), 409 token de outra conta, 503 sem configuração ou Google
  fora.
- Uma loja por vez: com acesso pela Apple, a rota do Google recusa token novo
  (409 "Sua assinatura é do iPhone: gerencie por lá."); com o Google ativo,
  `/transacoes` recusa compra nova da Apple (409 "…do Android…"). Webhooks
  nunca bloqueiam.
- `POST /api/webhooks/google` (Pub/Sub push, 300/min por IP): token OIDC com
  `aud` = `GOOGLE_PUBSUB_AUDIENCE` (senão 401) e e-mail =
  `GOOGLE_PUBSUB_EMAIL` (senão 403); `messageId` repetido 200 sem efeito;
  sempre busca a compra de novo no Google.
- Variáveis: `GOOGLE_PLAY_CREDENCIAIS` (caminho do JSON da conta de serviço;
  sem ela as duas rotas dão 503), `GOOGLE_PLAY_PACOTE`,
  `GOOGLE_PUBSUB_AUDIENCE`, `GOOGLE_PUBSUB_EMAIL`.
- Testes em `tests/test_assinatura_google.py`.

Conta de demonstração da revisão da Apple (`docs/publicacao.md` §2). Rode de
dentro de `Python/`:

```bash
DEMO_SENHA='...' python -m scripts.criar_conta_demo --email demo@softspend.com.br
```

`scripts/criar_conta_demo.py` cria o usuário pelo `auth_service.registrar`
(mesmo hash de senha e validações do cadastro; a senha só entra por
`DEMO_SENHA` e nunca é impressa) e uma viagem de 7 dias terminando hoje, com
2 a 4 gastos por dia em categorias variadas, sem comprovante. Imprime só o
`users.id` — é esse id que vai em `ACESSO_LIBERADO_USUARIOS`. Rodar de novo
com o mesmo e-mail não duplica nada: avisa no stderr e sai sem gravar.
Testes em `tests/test_conta_demo.py`.

Para conferir se o servidor está pronto para a loja (banco conecta,
`alembic_version` igual ao head, segredos, `APPLE_*` e `GOOGLE_*` presentes
(o JSON do Google Play com permissão 600),
`EMAIL_REMETENTE` e `SES_REGION` definidas para o "Esqueci minha senha",
`.cer` em `certificados_apple/`, conta de demonstração liberada, timers da
conferência das assinaturas e do backup ligados, nginx instalado igual ao
`deploy/ec2/nginx-softspend.conf` do repositório), rode na EC2, de
dentro de `Python/`: `python -m scripts.conferir_servidor`. Imprime uma
linha `OK`/`FALTA` por item — nunca o valor de segredos — e sai 1 se faltar
algo. Testes em `tests/test_conferir_servidor.py`.

| Variável | Default | Descrição |
| --- | --- | --- |
| `BILLING_ENFORCEMENT` | `off` | Lida a cada requisição. Só `on` liga o bloqueio; com qualquer outro valor `tem_acesso` é sempre `true` e nada responde `subscription_required` (o `status` real continua no `GET /api/assinatura`) |
| `ACESSO_LIBERADO_USUARIOS` | vazia | Lida a cada chamada. Ids de `users.id` separados por vírgula com acesso liberado mesmo com `BILLING_ENFORCEMENT=on` — a conta de demonstração da revisão da Apple (`scripts/criar_conta_demo.py`). Não muda `calcular_acesso` nem grava na tabela `assinaturas`: o `status` do `GET /api/assinatura` continua o real, só `tem_acesso` sobe |
| `APPLE_BUNDLE_ID` | — | `br.com.softspend.app` |
| `APPLE_APP_ID` | — | Número do app na App Store Connect (obrigatório em Production) |
| `APPLE_ISSUER_ID` / `APPLE_KEY_ID` | — | Da chave de In-App Purchase |
| `APPLE_PRIVATE_KEY` | — | Conteúdo do `.p8` (ou `APPLE_PRIVATE_KEY_PATH`, arquivo fora do repositório, permissão 600). Sem as `APPLE_*` (ou sem os certificados), `/transacoes` e o webhook dão 503 e o job sai com 2; `GET /api/assinatura` segue |
| `APPLE_ACEITA_SANDBOX` | `true` | `false` recusa comprovantes do Sandbox (400) |
| `GOOGLE_PLAY_CREDENCIAIS` | — | Caminho do JSON da conta de serviço do Google Play, fora do repositório e com permissão 600. Sem ela (ou com arquivo ilegível/incompleto), `/api/assinatura/google` e `/api/webhooks/google` respondem 503 |
| `GOOGLE_PLAY_PACOTE` | `br.com.softspend.app` | Pacote Android conferido na compra |
| `GOOGLE_PUBSUB_AUDIENCE` | — | `aud` exigido no token OIDC do Pub/Sub; sem ela o webhook responde 503 |
| `GOOGLE_PUBSUB_EMAIL` | — | E-mail da conta de serviço exigido no token OIDC do Pub/Sub; sem ela o webhook responde 503 |

| Variável | Default | Descrição |
| --- | --- | --- |
| `ALLOWED_ORIGINS` | `https://softspend.com.br` | Origens CORS permitidas, separadas por vírgula |
| `DOCS_ENABLED` | `false` | Se `true`, habilita `/docs`, `/redoc` e `/openapi.json` |
| `TRUST_PROXY` | `false` | Habilita o uso de `X-Forwarded-For` somente quando o peer pertence a uma rede confiável |
| `TRUSTED_PROXY_IPS` | `127.0.0.1,::1` | IPs ou redes CIDR dos proxies confiáveis, separados por vírgula |

Autenticação OAuth2 / refresh tokens (`services/auth_service.py`):

| Variável | Default | Descrição |
| --- | --- | --- |
| `SECRET_KEY` | — | Chave para assinar JWTs (>= 32 caracteres) |
| `REFRESH_TOKEN_SECRET_KEY` | — | **Obrigatória** — chave separada para HMAC dos refresh tokens; deve ser diferente de `SECRET_KEY` |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | `15` | Tempo de vida do access token |
| `REFRESH_TOKEN_EXPIRE_DAYS` | `7` | Tempo de vida do refresh token |
| `REVOKE_OLD_REFRESH_TOKENS_ON_LOGIN` | `false` | Se `true`, login invalida refresh tokens antigos (apenas uma sessão ativa) |
| `REFRESH_REUSE_GRACE_SECONDS` | `60` | Janela de tolerância (segundos) para reuso de refresh token recém-rotacionado com a sessão ainda ativa; `0` desliga. Lida a cada chamada |
| `HSTS_MAX_AGE` | `31536000` | Valor do header `Strict-Transport-Security` em segundos |

Sessões: cada login gera um `session_id` novo, gravado no refresh token e no
claim `sid` do access token; a rotação (`/auth/refresh`) herda o mesmo
`session_id`. O `get_current_user` só aceita um token com `sid` se ainda
existir refresh token dessa sessão, do mesmo usuário, não revogado e não
expirado. Assim:

- o logout revoga a sessão inteira e o access token dela cai na hora;
- o reuso de refresh token revoga todas as sessões do usuário — exceto dentro
  da janela de `REFRESH_REUSE_GRACE_SECONDS` com a sessão ainda ativa, caso em
  que um par novo é emitido na mesma sessão (tolera réplica legítima logo após
  a rotação);
- a rotação normal não derruba requisições em voo (o token antigo segue válido);
- tokens sem `sid` (emitidos antes dessa regra) seguem aceitos até expirar.

Refresh e logout travam primeiro a linha do token apresentado (`SELECT ... FOR
UPDATE`) e só depois mexem na sessão. A corrida dos dois serializa nessa linha;
sem a trava do logout, ele só travava ao varrer a sessão, na ordem contrária do
refresh, e o MySQL podia responder deadlock 1213.

Custo: uma consulta indexada em `refresh_tokens.session_id` por requisição autenticada.

Cadastro com e-mail que já tem conta: `POST /auth/register` responde `409
email_in_use` (`auth_service.EmailJaCadastrado`); `username` repetido segue
`400`.

Limite de senha por conta no login (`services/limite_login.py`): além do
5/min por IP, 10 erros de senha em 15 minutos para o mesmo e-mail — de
qualquer IP, exista conta ou não — fazem a tentativa seguinte responder 429
antes de conferir a senha, no corpo dos outros limites e com `Retry-After`.
A tentativa é reservada antes de conferir a senha, com consulta e gravação no
mesmo lock (`reservar_tentativa`), senão uma rajada concorrente passa inteira
antes do primeiro erro; senha errada deixa a reserva valendo, login certo zera
e erro interno desfaz. A tentativa bloqueada não conta nem renova a janela;
`POST /auth/senha/redefinir` com sucesso também zera. O contador fica em
memória porque a API roda num único processo (restart/deploy zera; mais de um
processo exigiria armazenamento comum), com `threading.Lock`, chave SHA-256
do e-mail validado e posto inteiro em minúsculas — nunca o e-mail — e no
máximo 50 mil chaves, descartando as menos recentemente consultadas ou
gravadas. Testes em `tests/test_limite_login.py`.

Esqueci minha senha (`services/redefinicao_senha_service.py`, código de 6
dígitos, mesmo contrato do Safeel):

- `POST /auth/senha/esqueci` `{email}` → `202 {expires_in_seconds: 900,
  resend_after_seconds: 60}` **igual com ou sem conta** (não revela quem tem
  conta); com conta, gera o código e o e-mail sai em background. Pedir de novo
  antes de 60 s não gera outro. `503 email_unavailable` sem `EMAIL_REMETENTE`.
- `POST /auth/senha/redefinir` `{email, codigo, nova_senha}` → `204`, troca a
  senha e revoga todas as sessões. Errado, expirado (15 min), já usado, sem
  pedido ou sem conta: o mesmo `400 invalid_reset_code`. 5 tentativas erradas
  apagam o código (gravadas com `commit` antes do erro, senão o `get_db`
  desfaria). `nova_senha` segue a regra do cadastro (`_validar_senha_forte`).
- Ambas com 5/min por IP.

E-mail (`services/email_service.py`, AWS SES v2 via boto3):

| Variável | Default | Descrição |
| --- | --- | --- |
| `EMAIL_REMETENTE` | — | **Obrigatória** para o "Esqueci minha senha"; ex. `SoftSpend <nao-responda@softspend.com.br>`. O domínio precisa estar verificado no SES (e a conta fora do sandbox para mandar a qualquer endereço) |
| `SES_REGION` | `us-east-1` | Região do SES |
| `SES_ACCESS_KEY_ID` / `SES_SECRET_ACCESS_KEY` | — | Opcionais; sem elas vale a cadeia padrão do boto3 (role da EC2) |
| `EMAIL_RELATORIO_ENABLED` | `false` | Só `true` liga o relatório por e-mail (`docs/relatorio-por-email.md`); a role precisa de `ses:SendRawEmail` |
| `EMAIL_RELATORIO_LIMITE_DIARIO` / `EMAIL_RELATORIO_LIMITE_GERAL` | `5` / `200` | Envios por conta e do servidor por dia UTC; `0` desliga |

## TLS/HTTPS

O backend nao forca TLS no codigo; isso e responsabilidade da camada de proxy.
Foram adicionados dois mecanismos:

1. **Middleware `EnforceHTTPSMiddleware`** (`middlewares.py`):
   - Le `X-Forwarded-Proto` do proxy.
   - Se for `http`, redireciona `308` para `https://`.
   - Adiciona `Strict-Transport-Security` nas respostas HTTPS.
   - Requisicoes diretas (sem o header) nao sao redirecionadas, permitindo
     health checks locais HTTP.

O `GET /health` consulta o banco (`SELECT 1`), entao tem rate limit em duas
camadas. No nginx (`deploy/ec2/nginx-softspend.conf`), `limit_req_zone` +
`location = /health` seguram 30 r/m por IP real (burst 10, responde 429) e
funcionam mesmo com `TRUST_PROXY=false`. No codigo,
`@limiter.limit("30/minute")` (mesmo slowapi das rotas), com
`exempt_when=_healthcheck_local` — IP resolvido loopback (`127.0.0.1`/`::1`)
nao conta, porque o health check do `deploy.yml` vai direto ao uvicorn
(`curl 127.0.0.1:8000`, sem passar pelo nginx) e um 429 ali quebraria o
deploy.

Pegadinha de teste: os fixtures que fazem `sys.modules.pop("main")` +
`import_module("main")` acumulam uma copia do `Limit` em
`limiter._route_limits` a cada reimportacao — uma unica requisicao passa a
custar N hits no mesmo bucket. Por isso os testes de HSTS desligam o limiter
(`limiter.enabled = False`, padrao dos outros arquivos) e os testes do limite
de `/health` truncam `_route_limits["main.health_check"]` para uma copia via
`_uma_copia_do_limite_de_health` (a copia recente pertence ao `main` mais
novo; o `__globals__` do `exempt_when` dela e onde o patch de `get_real_ip`
faz efeito).

2. **Config nginx** (`deploy/ec2/nginx-softspend.conf`):
   - Escuta `80` e redireciona tudo para HTTPS.
   - Escuta `443` com SSL, repassa `X-Forwarded-Proto` e adiciona HSTS.
   - O uvicorn no `softspend.service` foi alterado para bind em `127.0.0.1:8000`
     (nao e mais exposto publicamente).

Para rodar o setup com certificado SSL na EC2:

```bash
export DOMAIN="softspend.com.br"
export CERTBOT_EMAIL="seu-email@example.com"
cd ~/SoftSpend/deploy/ec2 && ./setup.sh
```

O `certbot` e executado automaticamente quando `DOMAIN` e `CERTBOT_EMAIL` estao
exportados. Sem eles, o setup instala o nginx mas emite um aviso para voce
rodar o certbot manualmente.

## Transação: a unidade de trabalho é do caso de uso

`docs/arquitetura.md` §2. Quem confirma é o serviço que a rota chama, não a
requisição:

- `database.unidade_de_trabalho(db)` (ou `@transacional` no serviço):
  commit ao sair, rollback em qualquer exceção. Reentrante — serviço dentro
  de serviço entra na mesma unidade e só a de fora confirma; uma rota que
  passa por dois serviços grava os dois ou nenhum. Caso de uso composto
  ganha função própria (`auth_service.cadastrar_e_entrar`,
  `fatura_service.importar`/`conciliar_importada`/`apagar_importada_do_usuario`,
  `open_finance_reconciliation_service.confirmar_match_do_usuario`/
  `remover_match_do_usuario`).
- Nenhum serviço chama `db.commit()` no meio. Erro que precisa gravar algo
  (reuso de refresh token revoga as sessões) confirma a unidade e lança
  depois, fora dela. O que precisa sobreviver ao erro do próprio caso de uso
  (tentativa do "Esqueci minha senha", limpeza do código vencido) grava em
  `database.sessao_separada(db)` — que nunca pode esperar trava da principal.
- `get_db` abre a sessão com `expire_on_commit=False` (a resposta é montada
  depois do commit, sem reler cada objeto) e não confirma nada. Escrita
  deixada fora de unidade de trabalho é defeito: em produção ele loga
  "Escrita fora de unidade de trabalho" e ainda grava; nos testes
  (`EXIGIR_UNIDADE_DE_TRABALHO`, ligado no `conftest`) responde 500.
- Para preencher relação só para a resposta, `set_committed_value` (ex.:
  `open_finance_repository.fatura_com_transacoes`), nunca atribuição.
- Jobs e o background do Pluggy seguem com sessão e commit próprios.

## Deduplicação e `client_id`

Para evitar criação duplicada quando o app não recebe a resposta do `POST` (ex: timeout com a requisição já processada no backend), todos os models (`Ciclo`, `Dia`, `Gasto`) têm `client_id`.

- O cliente gera um UUID ao criar ciclo, dia ou gasto local.
- O `client_id` é enviado nas requisições de criação.
- O backend verifica se já existe um registro com o mesmo `client_id` e retorna o existente, em vez de criar um novo.
- Reenvio enquanto o primeiro pedido ainda grava (a busca não acha nada e o
  insert esbarra no unique): `criar_ciclo`, `criar_dia` e `criar_gasto` fazem o
  insert — e, no gasto, os incrementos de `saldo`/`gasto_total` — dentro de
  `db.begin_nested()`; no `IntegrityError` relêem pelo `find_by_client_id`
  com `para_atualizar=True` (`SELECT ... FOR UPDATE`: no MySQL, em
  `REPEATABLE READ`, a leitura comum não vê a linha do outro pedido) e
  devolvem o existente (o gasto passa pelo `conciliar_gasto`), ou relançam se
  não acharem. Os incrementos nunca ficam fora do savepoint (contaria o
  dinheiro duas vezes). Testes em `tests/test_client_id_corrida.py`.
- Ordem das travas em todo o servidor: ciclo → dia(s) por id crescente → gasto
  (o `PUT /ciclos` trava o ciclo e faz `UPDATE` em todos os dias; o `UPDATE`
  relativo do `gasto_total` também trava o ciclo — outra ordem dava deadlock).
  `DELETE /dias/{id}` e `POST /dias/{id}/gastos` passam por
  `dia_service.travar_dia_do_usuario`: lê o dia sem trava (dono e ciclo, 404),
  trava o ciclo (`get_user_ciclo_by_id(..., para_atualizar=True,
  carregar_viagem=False)`) e só então o dia (`find_dia(..., para_atualizar=True)`;
  sumiu no meio, 404). O `remover_dia` soma e apaga os gastos de uma leitura com
  `FOR UPDATE` de `gastos_dia` (`listar_por_dia_para_atualizar`), não de
  `dia.gastos`, e entrega à cascata do ORM exatamente essa lista
  (`set_committed_value` em `dia_repository.remover_dia`): a cascata não lê
  `dia.gastos` sozinha, porque a leitura comum do REPEATABLE READ ainda
  mostraria um gasto que outro pedido já moveu e o apagaria do dia novo.
  `DELETE`/`PUT /gastos/{id}` (`gasto_service._travar_gasto`) leem
  o gasto sem trava, conferem o dono e, ao mover, o dia novo (404 se não existe
  ou é de outro usuário, 400 se é de outro ciclo) **antes** de travar qualquer
  coisa; então travam o ciclo, os dias (atual e novo) por id crescente e o
  gasto. Se o gasto mudou de dia no meio, refazem uma vez (o ciclo já travado
  não é travado de novo) e depois respondem 409. `DELETE /ciclos/{id}` trava o
  ciclo (sem carregar a viagem), depois os dias por id crescente
  (`dia_repository.listar_por_ciclo_para_atualizar`) e os gastos deles
  (`gasto_repository.listar_por_dias_para_atualizar`), e a cascata do ORM
  recebe só essas listas (`ciclo_repository.delete_ciclo`): um gasto lançado
  logo antes da trava do ciclo sai junto, em vez de sobrar e o MySQL recusar
  apagar o dia (500). `DELETE /auth/conta`
  (`auth_repository.excluir_usuario_por_id`) trava todas as viagens próprias
  por id crescente e depois os dias e os gastos de cada uma, como o
  `DELETE /ciclos/{id}`, e entrega essas listas à cascata
  (`ciclo_repository.entregar_a_cascata`). Nada de `passive_deletes`: a FK
  `gastos_dia.dia_id` não tem `ON DELETE CASCADE` e a limpeza dos
  comprovantes depende do
  `after_delete` do ORM. Testes em `tests/test_remover_dia_corrida.py`
  (SQLite) e, num MySQL de verdade, `tests/test_travas_mysql_*.py` (job
  `migrations-mysql`; dois pedidos reais em duas threads, fixture comum em
  `tests/mysql_teste.py`).
- As tabelas têm unique constraints por `client_id` + entidade pai:
  - `uix_ciclo_client_id_usuario`
  - `uix_dia_client_id_ciclo`
  - `uix_gasto_client_id_dia`

Migrations relacionadas:
- `a1f4c9b2d7e3_add_comprovante_key_to_gasto`
- `3e17707010d8_add_client_id_to_ciclos_dias_gastos`

## Notas fiscais (comprovantes)

O banco guarda apenas `gastos_dia.comprovante_key`; os bytes ficam no bucket.
`GastoResponse` expõe só `tem_comprovante`, para que ciclo, dia e resumo não
assinem uma URL por gasto. A URL assinada sai apenas em
`GET /gastos/{gasto_id}`, cujo `GastoDetalheResponse` resolve
`comprovante_url` pela property `Gasto.comprovante_url` uma única vez.

O upload sempre acontece **depois** que o gasto existe (a key deriva do id do
gasto), o que evita objetos órfãos no bucket. Fluxos suportados no app:

1. Escanear com IA — preenche os campos e anexa a nota (removível antes de salvar).
2. Anexar manualmente durante a criação do gasto.
3. Anexar depois, reabrindo o gasto salvo para edição.

O servidor aceita imagem de até 10 MB no `POST /gastos/{id}/comprovante` (o mesmo
teto do PDF; o `POST /gastos/extrair` segue com 5 MB). A redução para 1280px
existe só para a requisição do OCR.

A limpeza do bucket fica em `services/comprovante_cleanup.py`, via listeners do
SQLAlchemy registrados no import feito pelo `main.py`. O `after_delete` anota as
keys na sessão e o `after_commit` as remove, de modo que um rollback não apaga
arquivos. Isso cobre também os deletes por cascade (ciclo e conta do usuário),
que não passam por `gasto_service.remover_gasto`.

## Deploy no EC2

Arquivos para rodar a API como serviço systemd e rotacionar logs:

- `deploy/ec2/softspend.service` — serviço systemd
- `deploy/ec2/logrotate-softspend` — rotação diária de logs
- `deploy/ec2/setup.sh` — instala tudo no servidor
- `deploy/ec2/backup-mysql.sh`, `backup_mysql.py`, `softspend-backup.service`/`.timer`
  e `backup.env.example` — backup diário do MySQL para o S3 (`docs/backup-mysql.md`;
  roteiro de instalação no §12). O `setup.sh` instala o timer desligado até existirem
  `/etc/softspend/backup.env` com o bucket e `/etc/softspend/backup.cnf`.
- `deploy/ec2/softspend-assinaturas.service`/`.timer` — conciliação diária das
  assinaturas com a Apple (`docs/assinatura.md` §2.7), log em
  `/var/log/softspend/assinaturas.log`. O `setup.sh` só liga o timer com as
  `APPLE_*` no `.env` e os certificados em `Python/certificados_apple/`.

Configure uma única vez no EC2:

```bash
cd ~/SoftSpend/deploy/ec2
chmod +x setup.sh
./setup.sh
```

O deploy roda pelo `.github/workflows/deploy.yml` (job `deploy`), só em push na
`main` depois dos testes. O job usa o environment `producao` do GitHub
(`url: https://softspend.com.br/health`): com revisor obrigatório configurado em
Settings > Environments, o deploy fica parado esperando a aprovação antes de
tocar no servidor.

No servidor, o script:

1. `git fetch` + `git reset --hard origin/main` em `~/SoftSpend` (o `.env` é
   gitignored e sobrevive).
2. Copia `deploy/site/*.html` para `/var/www/softspend` (páginas `/termos`,
   `/privacidade`, `/suporte` servidas direto pelo nginx).
3. Instala os pacotes apt do Pillow **só se faltar algum**
   (`dpkg -s <pacotes> || { apt-get update && apt-get install -y ...; }`) —
   deploy repetido não perde tempo com `apt-get update`.
4. Cria/recria a `.venv` com `--system-site-packages` (usa o `python3-pil` do
   sistema quando o Pillow não compila) e roda `pip install -r requirements.txt`.
5. Se `alembic current` difere de `heads` (há migration pendente) e o
   `softspend-backup.service` está instalado, roda
   `sudo systemctl start softspend-backup.service` — oneshot, o start espera
   terminar e, se falhar, o `set -e` para o deploy **antes** da migration. Sem
   o serviço instalado, só imprime "backup não instalado, migration sem cópia".
6. `alembic upgrade head`, `systemctl restart softspend` e health check em
   `http://127.0.0.1:8000/health` com retry (10 tentativas).

Logs ficam em `/var/log/softspend/app.log` e são rotacionados diariamente.

## Privacidade / OCR

O serviço de OCR (`services/ocr_service.py`) envia a imagem da nota fiscal (e o
`fatura_ia_service.py`, o PDF da fatura) para a API da Anthropic (Claude). Isso pode conter dados pessoais e financeiros. O app deve
obter **consentimento explícito do usuário** antes de usar o escaneamento com IA,
explicando que a imagem será processada por um serviço de terceiro.

Recomenda-se incluir nos termos de uso uma cláusula sobre:
- processamento de imagens por IA;
- armazenamento de comprovantes em bucket S3/R2;
- prazo de retenção e exclusão dos dados.
