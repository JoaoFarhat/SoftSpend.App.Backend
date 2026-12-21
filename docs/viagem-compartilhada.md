# Viagem compartilhada (servidor)

Plano aprovado: nota "SoftSpend Backend — Viagem compartilhada" no Obsidian.
Este documento cobre a **base** (regras 1 a 4, 10 e 11) e a conciliação por
quem lançou (regra 9), entregues em 21/12/2026. Ainda **não existe rota de
convite**: fora dos testes, ninguém vira participante. O convite (regras 5 a 8)
é a próxima tarefa.

## 1. Papéis

| Papel | Quem é | O que pode |
| --- | --- | --- |
| `dono` | `ciclos.id_usuario` | Tudo |
| `convidado` | linha em `ciclo_participantes` | Ver a viagem e os dias; criar, editar, mover e apagar **qualquer** gasto; anexar e tirar nota; exportar (com a assinatura dele) |
| nenhum | qualquer outra conta | Nada: a viagem "não existe" (404, igual a um id inexistente) |

Só o dono: editar (`PUT /ciclos/{id}`) e apagar (`DELETE /ciclos/{id}`) a
viagem, criar dias (`POST /ciclos/{id}/dias` e `/dias/lote`) e apagar dia
(`DELETE /dias/{id}`). O convidado recebe `403` com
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

- `GET /usuario/ciclos/resumo` e o cursor dele: só as viagens **próprias**
  (regra 7). O app publicado trata tudo o que vem ali como dele. O resumo não
  ganhou consulta nem mudou a resposta.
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
- `gasto_service` concilia cada gasto com a conta de **quem lançou**
  (`criado_por`, ou o dono se vazio), não com a de quem editou: o convidado
  editando o gasto do dono não casa esse gasto com o cartão do convidado.
- `open_finance_repository.listar_gastos_sem_match` usa o mesmo critério na
  conciliação em lote: a fatura do dono não casa com gasto do convidado e a
  do convidado não casa com gasto do dono.
- `POST /api/faturas/ler` com `ciclo_id` aceita dono e convidado. O
  `fatura_service.marcar_previa` também olha só os gastos de quem pediu
  (`criado_por`, ou o dono se vazio); quem não participa recebe 404 antes da
  leitura do arquivo.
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
- o resumo sem parâmetro não mudou e não ganhou consulta;
- a migration desce e sobe no SQLite e gera o SQL esperado no MySQL;
  `test_migrations_mysql.py` a roda num MySQL de verdade no CI (com as FKs
  agindo).
