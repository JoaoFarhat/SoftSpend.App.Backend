# Viagem compartilhada (servidor)

Plano aprovado: nota "SoftSpend Backend — Viagem compartilhada" no Obsidian.
Este documento cobre a **base** (regras 1 a 4, 10 e 11), a conciliação por
quem lançou (regra 9) e o convite com os participantes (regras 5 a 8, §8),
entregues em 21/12/2026.

## 1. Papéis

| Papel | Quem é | O que pode |
| --- | --- | --- |
| `dono` | `ciclos.id_usuario` | Tudo |
| `convidado` | linha em `ciclo_participantes` | Ver a viagem e os dias; criar, editar, mover e apagar **qualquer** gasto; anexar e tirar nota; exportar (com a assinatura dele) |
| nenhum | qualquer outra conta | Nada: a viagem "não existe" (404, igual a um id inexistente) |

Só o dono: editar (`PUT /ciclos/{id}`) e apagar (`DELETE /ciclos/{id}`) a
viagem, criar dias (`POST /ciclos/{id}/dias` e `/dias/lote`) e apagar dia
(`DELETE /dias/{id}`), gerar e cancelar convite e remover outra pessoa
(§8). O convidado recebe `403` com
`"Só quem criou a viagem pode fazer isso"`; quem não tem acesso, `404`.

## 2. Uma função só decide (`Python/services/acesso_ciclo.py`)

- `papel(db, ciclo_id, user_id)` → `"dono"`, `"convidado"` ou `None`. Uma
  consulta sem trava, lida a cada pedido: participante apagado perde o acesso
  no pedido seguinte.
- `exigir_acesso(...)` (404) e `exigir_dono(...)` (404 ou 403) em cima dela.
- `condicao_acesso(user_id)` é a mesma regra em SQL ("dono ou participante",
  pela mesma subconsulta `_participa`). O
  `ciclo_repository.get_user_ciclo_by_id` filtra por ela, então a leitura da
  viagem e a trava (`SELECT ... FOR UPDATE`) nunca acham, nem travam, a viagem
  de quem não tem acesso.

Quem passa por ela: `ciclo_service` (ler, editar, apagar), `dia_service`
(listar, criar, criar em lote, `travar_dia_do_usuario`, apagar) e
`gasto_service` (`criar_gasto`, `_travar_gasto` — editar, mover e apagar —,
`buscar_gasto`, anexar e tirar nota). Nenhum desses arquivos compara mais
`id_usuario == user_id` para decidir acesso.

Ficam de fora, de propósito:

- `GET /usuario/ciclos/resumo` **sem** `compartilhadas=true` e o cursor dele:
  só as viagens **próprias** (regra 7). O app publicado trata tudo o que vem
  ali como dele. Esse resumo não ganhou consulta; a resposta só ganhou
  `papel: "dono"` e `membros: null` (§8.5). Com o parâmetro, o filtro é
  o `condicao_acesso`.
- A busca de viagem por `client_id` (`find_by_client_id`) e a criação de
  viagem: é a deduplicação do `uix_ciclo_client_id_usuario`, não acesso.

## 3. Banco (migration `f4b8d2a6c0e3`)

- `ciclo_participantes`: `id`, `ciclo_id` (FK `ciclos.id`, `ON DELETE
  CASCADE`), `user_id` (FK `users.id`, `ON DELETE CASCADE`, indexada),
  `entrou_em` (UTC sem fuso), único `uix_ciclo_participante (ciclo_id,
  user_id)` — que também atende a consulta de acesso. O dono nunca entra aqui.
- `gastos_dia.criado_por`: `String(36)` anulável, FK `users.id` `ON DELETE
  SET NULL` (`fk_gastos_dia_criado_por`), indexada. `criar_gasto` grava quem
  lançou; editar ou mover não muda. Vazio = gasto de antes da coluna (ou de
  conta apagada) e vale como do dono.
- Sem backfill. O downgrade apaga a tabela (os convidados perdem o acesso) e a
  coluna; os gastos ficam. No SQLite a coluna com FK entra e sai por
  `batch_alter_table`; no MySQL a FK entra depois do índice e sai antes dele.

As cascatas são do banco, sem relationship no ORM: em produção o MySQL as
aplica; nos testes, só com `PRAGMA foreign_keys=ON`.

## 4. Sair, ser removido, apagar a conta (regra 10)

- Linha apagada de `ciclo_participantes`: o próximo pedido já recebe 404. Se
  a linha some entre a conferência e a trava, a trava (que filtra pelo acesso)
  não acha a viagem e o pedido responde 404 sem gravar nada.
- Convidado apaga a conta: a linha de participante vai junto e os gastos dele
  **ficam** na viagem, com `criado_por` vazio (saldo e total não mudam).
- Dono apaga a viagem ou a conta: apaga tudo para todos, como antes (a cascata
  do banco leva os participantes).

## 5. Notas e conciliação

- A nota anexada pelo convidado vai para a pasta do **dono**
  (`comprovantes/<dono>/`): é da viagem, continua lá se o convidado sair ou
  apagar a conta, e é a única pasta que o pacote ZIP aceita
  (`docs/pacote-zip.md`).
- `gasto_service` concilia cada gasto com a conta de **quem lançou**, não
  com a de quem editou: o convidado editando o gasto do dono não casa esse
  gasto com o cartão do convidado. A regra `criado_por`, ou o dono se vazio,
  está no helper único `acesso_ciclo.conta_que_lancou`, usado também na
  prévia da fatura.
- `open_finance_repository.listar_gastos_sem_match` usa o mesmo critério na
  conciliação em lote: a fatura do dono não casa com gasto do convidado e a
  do convidado não casa com gasto do dono.
- `POST /api/faturas/ler` com `ciclo_id` aceita dono e convidado. O
  `fatura_service.marcar_previa` também olha só os gastos de quem pediu,
  pelo mesmo `acesso_ciclo.conta_que_lancou`; quem não participa recebe 404
  antes da leitura do arquivo.
- Confirmar e apagar vínculo seguem só para o dono da **transação** (o filtro
  de `buscar_match`), nas rotas de Open Finance e de fatura. Participar da
  viagem não dá acesso ao vínculo do cartão de outra pessoa.

## 6. Travas (regra 11)

Mesma ordem de sempre — viagem → dia(s) por id crescente → gasto — para o dono
e para o convidado. Saldo e total seguem com `UPDATE` relativo no banco, então
dois gastos lançados ao mesmo tempo por contas diferentes somam os dois. As
conferências de papel são sem trava e vêm antes de travar qualquer coisa (o
convidado barrado no 403 não chega a travar a viagem).

## 7. Testes

`Python/tests/test_viagem_compartilhada.py` (participante inserido direto no
banco, `PRAGMA foreign_keys=ON`):

- convidado lê viagem e dias, cria, edita, move e apaga gasto próprio e do
  dono, anexa e tira nota (na pasta do dono) e exporta;
- convidado recebe 403 nas 5 rotas só do dono, sem mudar nada;
- terceira conta recebe 404 em **todas** as rotas de viagem, dia, gasto e
  comprovante, igual a um id inexistente (lista conferida contra as rotas do
  app);
- participante removido perde o acesso no pedido seguinte (e no meio dele);
- a prévia aceita o convidado e, tanto nela quanto na conciliação em lote, a
  fatura de um não casa com o gasto do outro; gasto editado pelo outro
  concilia com quem lançou; gasto antigo sem `criado_por` concilia como do
  dono; confirmar e apagar vínculo exigem ser o dono da transação;
- dois gastos simultâneos, um de cada conta, deixam saldo e total certos;
  convidado trava na ordem viagem → dia → gasto;
- apagar a conta do convidado mantém os gastos com `criado_por` vazio; a do
  dono apaga tudo;
- `POST`, `PUT` e `GET` da viagem trazem `membros` e nunca a chave
  `participantes`;
- o resumo sem parâmetro não mudou e não ganhou consulta;
- a migration desce e sobe no SQLite e gera o SQL esperado no MySQL;
  `test_migrations_mysql.py` a roda num MySQL de verdade no CI (com as FKs
  agindo).

`Python/tests/test_viagem_convite.py` (todo convidado entra pelo código): ver
§8.7. `Python/tests/test_reembolsar_por_pessoa.py` cobre o "a reembolsar" de
cada conta nas cinco rotas que devolvem a viagem e nos exports.

## 8. Convite e participantes (regras 5 a 8)

### 8.1 Banco (migration `a3c5e7b9d1f4`)

`ciclo_convites`: uma linha por código gerado — `ciclo_id` (FK `ON DELETE
CASCADE`, indexada), `codigo_hmac` (`String(64)`, único
`uix_ciclo_convite_codigo_hmac`), `criado_em`, `expires_at`, `usado_por` (FK
`users.id` `ON DELETE SET NULL`, indexada), `usado_em`, `cancelado_em`. Datas
em UTC sem fuso. A linha usada fica: é ela que reconhece o reenvio de quem já
entrou. A vencida ou cancelada sem uso é apagada depois de 30 dias na próxima
geração de código daquela viagem — para o cancelado vale a data do
cancelamento, mesmo que o vencimento seja mais antigo. O uso é marcado por
`usado_em` (não por `usado_por`, que vira NULL se a conta for apagada). O
downgrade apaga a tabela; quem já entrou continua em `ciclo_participantes`.

### 8.2 O código

- 8 caracteres sorteados com `secrets` de `ABCDEFGHJKLMNPQRSTUVWXYZ23456789`
  (sem 0/O/1/I): 32⁸ ≈ 10¹² combinações. O aceite tira espaço e hífen e põe
  em maiúsculas; fora do formato é o mesmo 400 de um código errado.
- O banco guarda só `HMAC-SHA256(REFRESH_TOKEN_SECRET_KEY, "convite:" +
  código)`. O texto só existe na resposta do `POST`; nenhuma linha de log o
  leva (os logs de erro levam só o `detail`, e o corpo do pedido nunca é
  logado).
- Vale 7 dias e uma entrada. Gerar outro cancela todos os abertos da viagem
  e, antes disso, apaga os vencidos ou cancelados sem uso há mais de 30 dias
  (a ordem impede que o vencido antigo ganhe mais 30 dias ao ser cancelado
  neste pedido).

### 8.3 Rotas

| Rota | Quem | Resposta |
| --- | --- | --- |
| `POST /ciclos/{id}/convites` | dono, com assinatura (10/min) | `201 {codigo, expira_em}` |
| `DELETE /ciclos/{id}/convites` | dono (20/min) | `204`; cancela os abertos |
| `POST /convites/aceitar` `{codigo}` | assinatura de quem entra (5/min) | `200` com a viagem (`CicloResponse`) |
| `GET /ciclos/{id}/participantes` | dono ou convidado (60/min) | lista de participantes |
| `DELETE /ciclos/{id}/participantes/{user_id}` | dono: qualquer convidado; convidado: só a si (20/min) | `204` |

- Sem acesso à viagem: 404 em todas as rotas `/ciclos/{id}/...`, como no
  resto (o `test_lista_cobre_todas_as_rotas` cobra). Convidado gerando ou
  cancelando convite, ou removendo outra pessoa: 403 `SO_O_DONO`.
- No `POST` de convite, o papel é conferido antes da assinatura (quem é de
  fora recebe o 404 de sempre, não o 403 da assinatura).
- **Cancelar não exige assinatura** — desvio deliberado da tarefa, que pedia
  assinatura no `POST` e no `DELETE` (decisão do arquiteto em 21/12/2026):
  invalidar um código vazado é ação de segurança do dono, não pode depender
  de a assinatura estar em dia e não gasta nada do servidor. **Gerar** (`POST`)
  continua exigindo assinatura; por isso o `POST`, que também cancela os
  abertos, não serve de cancelamento para quem não paga.
- Dono tentando sair: `400 owner_cannot_leave` (ele apaga a viagem). Remover
  quem não participa: 404 `"Participante não encontrado"`.

### 8.4 Aceite

Na ordem, com o mesmo `400 invalid_invite_code` para tudo o que não serve:

1. Formato inválido ou HMAC desconhecido: 400.
2. Já usado: se foi usado por esta conta e ela ainda participa, devolve a
   viagem (resposta perdida não trava); senão 400 — inclusive para quem foi
   removido e tenta voltar com o mesmo código.
3. Cancelado ou vencido: 400.
4. Quem pede já é dono ou convidado: devolve a viagem sem gastar o código.
   O dono nunca vira participante.
5. Trava a viagem (`ciclo_repository.travar_ciclo_por_id`, por id: quem entra
   ainda não tem acesso) e relê o convite com `FOR UPDATE`; repete 2–4 com o
   que leu travado.
6. 5 convidados: `409 trip_full`, sem gastar o código.
7. Grava o participante (savepoint; `IntegrityError` com a linha já lá
   devolve a viagem) e marca `usado_por`/`usado_em`.

Dois aceites ao mesmo tempo da mesma viagem passam um de cada vez pela trava
da viagem: da mesma conta, o segundo cai no passo 2 e devolve 200 sem
duplicar; de contas diferentes, o segundo recebe 400. Ordem das travas: viagem
→ convite, a mesma de gerar e cancelar (viagem → convites).

### 8.5 Respostas (regra 8)

- `CicloResponse.papel`: `"dono"` ou `"convidado"`, de quem pediu.
- `CicloResponse.membros`: dono primeiro, depois os convidados por ordem de
  entrada; cada um com `id`, `username`, `papel` e `entrou_em` (`null` para
  o dono). Nunca e-mail. Vem em `POST /ciclos`, `GET`/`PUT /ciclos/{id}`, no
  aceite e no resumo com `compartilhadas=true` (duas consultas para a página
  inteira). No resumo **sem** o parâmetro vem `null` e nada é consultado —
  ele segue igual ao de antes. **`null` quer dizer "não carregado aqui", não
  "sem participantes"**: o app que precisar da lista manda
  `compartilhadas=true`, lê a viagem ou chama `GET /ciclos/{id}/participantes`.
  Quando a lista é carregada, uma viagem sem convidados vem só com o dono.
- A chave `participantes` nunca sai no `CicloResponse`: no iPhone esse nome já
  é o grupo local do "Dividir com amigos" (`[{id, nome}]`), e recebê-la como
  `null` apagaria esse grupo; chave ausente é "manter o grupo que tem". As
  rotas `/ciclos/{id}/participantes` mantêm o nome — a mudança é só da chave
  embutida na viagem.
- `GastoResponse.lancado_por`: `criado_por` (id da conta). `null` = gasto
  antigo ou de conta apagada, que vale como do dono. Quem saiu continua com o
  id no gasto, mas some de `membros`.
- `CicloResponse.a_reembolsar` é por pessoa: soma só os gastos `PROPRIO` cuja
  conta que lançou é a de quem pediu (`lancado_por`, vazio = dono), em reais e
  sem consulta nova. Assim dono e convidado não veem o reembolso um do outro;
  numa viagem sem convidado o número é o mesmo de antes. No relatório, a linha
  do CSV e o quadro do PDF usam a conta de quem exportou, enquanto a listagem,
  a coluna `Pago por` e o `Total por quem pagou` continuam com a viagem inteira
  (`docs/quem-pagou.md`).

### 8.6 Resumo com `compartilhadas=true` (regra 7)

`GET /usuario/ciclos/resumo?compartilhadas=true` filtra por
`acesso_ciclo.condicao_acesso` (próprias e compartilhadas) na mesma ordem
(`id` desc) e com o mesmo cursor: `X-Proximo-Antes-De` / `antes_de` valem
para as duas listas, e a consulta de existência da página seguinte usa o
mesmo filtro. Sem o parâmetro, nada mudou.

### 8.7 Testes (`Python/tests/test_viagem_convite.py`)

- código certo entra (minúsculas e hífen também) e devolve a viagem com
  `papel`, `membros` e `lancado_por`, sem a chave `participantes`;
- errado, fora do formato, vencido, usado, cancelado e o anterior a um novo
  dão o mesmo 400, sem participante novo;
- gerar apaga só os vencidos/cancelados sem uso há mais de 30 dias daquela
  viagem, mantendo os recentes, os usados e os de outra viagem;
- aceitar duas vezes e dois aceites simultâneos da mesma conta: 200 sem
  duplicar; de contas diferentes, só um entra;
- sexto convidado 409 sem gastar o código (vale depois que alguém sai);
- `BILLING_ENFORCEMENT=on`: dono sem assinatura não gera, convidado sem
  assinatura não entra (403 `subscription_required`), cancelar não exige;
- dono aceitando o próprio código não vira participante nem gasta o código;
- o código não aparece em nenhum log nem em nenhuma tabela;
- resumo sem o parâmetro só traz as próprias (`membros: null`, sem a chave
  `participantes`); com ele, as duas (`membros` carregado), paginadas de 1 em
  1 pelo cursor na mesma ordem;
- nenhuma resposta traz e-mail;
- removido (ou quem sai) recebe 404 em seguida, os gastos dele ficam e o
  código usado não o traz de volta; convidado só remove a si; dono não sai;
- apagar a viagem leva os convites; conta apagada deixa o código usado;
- a migration desce e sobe no SQLite, gera o SQL esperado no MySQL e roda no
  MySQL de verdade do CI (`test_migrations_mysql.py`, com as FKs agindo).
