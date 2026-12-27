# Hora do gasto e da viagem (servidor)

Cópia da parte do servidor da spec `docs/hora-do-gasto.md` do repositório do
app iOS (`JoaoFarhat/SoftSpend.App.Front.IOS`). A numeração segue a original
(§2 a §4 e a tabela da §6); a parte dos apps (§5, §7 e §8) fica só lá.

> Nesta rodada o repositório do iPhone não estava legível, então o texto
> abaixo foi escrito a partir da tarefa e do registro da decisão (27/12). As
> regras são as mesmas; se a redação da original divergir, vale a original e
> esta cópia deve ser atualizada.

## 1. Problema

Até aqui o gasto e a viagem não tinham hora no servidor. Cada app gravava como
"hora do gasto" o momento em que leu o registro do servidor, então um gasto
lançado em outro aparelho (ou na viagem compartilhada) aparecia com a hora da
sincronização, não com a do lançamento.

## 2. Banco

- `gastos_dia.criado_em` e `ciclos.criado_em`: `DateTime` anulável, UTC sem
  fuso e sem fração de segundo (migration `a8d2f4c6e0b3`).
- **Sem backfill**: gasto e viagem de antes da coluna ficam `NULL` ("hora
  desconhecida"). Inventar uma hora seria pior que não ter.
- Sem default do banco (`CURRENT_TIMESTAMP` do MySQL): quem grava é o
  servidor no `POST`, pela regra da §3.
- O downgrade só derruba as duas colunas; gastos e viagens ficam.

## 3. Regra da hora (`services/hora_do_lancamento.py`)

`resolver_criado_em(enviado, agora)` devolve a hora a gravar:

- sem valor (app antigo, que não manda a chave) → `agora`;
- mais de `FOLGA_FUTURO` (5 min) depois de `agora` → `agora`;
- mais de `LIMITE_PASSADO` (400 dias) antes de `agora` → `agora`;
- senão, o enviado convertido para UTC; sem fuso na entrada vale UTC.

Os limites são inclusivos (exatamente 5 min ou 400 dias ainda valem). A regra
**corrige e nunca recusa**: um `422` levaria o gasto ao "parado" da fila do
app. Pelo mesmo motivo, `criado_em` ilegível no corpo (texto que não é data,
número fora de faixa) vale como ausente. `agora` é a hora do servidor
(`_agora_utc`, trocada nos testes).

## 4. API

- `POST /ciclos` e `POST /dias/{dia_id}/gastos` aceitam `criado_em` (ISO
  8601, opcional) em `CicloRequest` e `GastoRequest` e gravam o resultado da
  §3.
- Reenvio com o mesmo `client_id` devolve o registro existente **sem trocar a
  hora** (a regra só roda depois da busca por `client_id`). Um antigo, com
  `NULL`, continua `NULL`.
- `PUT /ciclos/{id}` e `PUT /gastos/{id}` ignoram a chave: a hora do
  lançamento não muda depois.
- `CicloResponse.criado_em` e `GastoResponse.criado_em` saem em ISO com `Z`
  (`2026-12-27T15:00:00Z`) em toda rota que devolve viagem ou gasto (`POST`,
  `PUT`, `GET /ciclos/{id}`, resumo, dias, detalhe do gasto); `null` nos
  antigos. O app antigo ignora o campo novo.
- Fora do escopo: dias (inclusive o lote) e relatórios (PDF, CSV, ZIP,
  e-mail) seguem sem hora.

## 6. Tabela de teste

`agora` fixo em `2026-12-27T15:00:00Z`; vale igual para o gasto e para a
viagem (`Python/tests/test_hora_do_gasto.py`).

| # | Enviado em `criado_em` | Gravado / devolvido |
| --- | --- | --- |
| 1 | (sem a chave) | `2026-12-27T15:00:00Z` |
| 2 | `2026-12-27T14:30:00.789Z` | `2026-12-27T14:30:00Z` |
| 3 | `2026-12-27T11:30:00-03:00` | `2026-12-27T14:30:00Z` |
| 4 | `2026-12-27T14:30:00` (sem fuso) | `2026-12-27T14:30:00Z` |
| 5 | `2026-12-27T15:05:00Z` (5 min no futuro) | `2026-12-27T15:05:00Z` |
| 6 | `2026-12-27T15:05:01Z` | `2026-12-27T15:00:00Z` |
| 7 | `2025-11-22T15:00:00Z` (400 dias antes) | `2025-11-22T15:00:00Z` |
| 8 | `2025-11-22T14:59:59Z` | `2026-12-27T15:00:00Z` |
