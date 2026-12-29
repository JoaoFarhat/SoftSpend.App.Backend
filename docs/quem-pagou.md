# Quem pagou e "a reembolsar"

Cada gasto pode marcar quem pagou. A viagem passa a devolver o total que a
pessoa tem a receber de volta, e o relatório PDF/CSV mostra essa conta para o
financeiro.

## API

`GastoRequest` e `GastoResponse` têm o campo opcional `pago_por`, com exatamente
um destes valores:

| Valor | Significado | Entra em `a_reembolsar`? |
| --- | --- | --- |
| `PROPRIO` | pago do próprio bolso | sim, se lançado pela conta que pediu |
| `EMPRESA` | pago no cartão da empresa | não |
| `ADIANTAMENTO` | pago com adiantamento da empresa | não |

`null` ou a ausência do campo significa "não informado". Qualquer outro texto —
inclusive minúsculas, vazio ou com espaço — responde `422`. O campo não é um
meio de pagamento livre: Pix, dinheiro, vale e formas criadas pelo usuário ficam
fora desta versão.

- `POST /dias/{dia_id}/gastos` sem `pago_por` grava `NULL`. Reenvio com o mesmo
  `client_id` devolve o gasto já gravado e **não** troca a marca.
- `PUT /gastos/{gasto_id}` sem a chave `pago_por` mantém o valor gravado. É o
  caso do app antigo, que não conhece o campo e não pode apagá-lo ao editar um
  gasto. Com `"pago_por": null`, limpa; com um valor aceito, troca.
- `GastoResponse.pago_por` devolve o valor cru (`PROPRIO`, `EMPRESA`,
  `ADIANTAMENTO`) ou `null`.
- `CicloResponse.a_reembolsar` é calculado na montagem da resposta, dos gastos
  já carregados nela, sem nenhuma consulta nova: soma do `valor` **em reais**
  dos gastos com `pago_por = "PROPRIO"` lançados pela conta que pediu. A conta
  que lançou é `criado_por` (`lancado_por` na resposta); vazio — gasto antigo
  ou conta apagada — vale como o dono da viagem. Numa viagem sem convidado o
  resultado é exatamente o total de antes. Gasto em moeda estrangeira entra
  pelo `valor` convertido, nunca por `valor_original`. Como não é um contador
  gravado, editar valor ou marca, mover de dia e apagar gasto não exigem ajuste
  sob trava.
- Para essa conta, o `ciclo_service` anota na instância quem pediu e o dono.
  O `CicloResponse` lê essas anotações em campos com `exclude=True` e fora do
  schema: a chave `a_reembolsar` continua saindo no JSON e nenhuma chave nova
  aparece na resposta nem no OpenAPI.

A marca não muda `saldo`, `gasto_total`, diária, teto da viagem nem a
conciliação com a fatura: todo gasto continua contando no orçamento da viagem,
independentemente de quem pagou.

## Relatório

Uma viagem **sem nenhum gasto marcado** gera o CSV byte a byte igual ao de antes
e o PDF sem os elementos novos. Assim o relatório de uma viagem antiga não muda.

Com pelo menos um gasto marcado:

- o CSV ganha a linha `A reembolsar` no cabeçalho, depois de `Gasto total`, e a
  coluna `Pago por` depois de `Cotação`. No pacote ZIP, a coluna específica
  `Arquivo do comprovante` continua depois dela;
- os valores da coluna são `Do próprio bolso`, `Cartão da empresa` e
  `Adiantamento`. Gasto sem marca fica com a célula vazia;
- o PDF ganha o quadro `A reembolsar` no resumo do topo, quem pagou em letra
  pequena sob a categoria de cada gasto (`Não informado` quando não houver
  marca) e, no fim, a tabela `Total por quem pagou`, em ordem fixa: do próprio
  bolso, cartão da empresa, adiantamento e não informado — somente as linhas
  presentes na viagem;
- todos os totais usam o `valor` em reais. A linha/quadro `A reembolsar` é da
  conta que exportou, pela mesma regra da API (`criado_por`, vazio = dono). A
  listagem de gastos, a coluna `Pago por` e o `Total por quem pagou` seguem
  com a viagem inteira; numa viagem compartilhada, por isso, o `A reembolsar`
  pode ser menor que a soma de todas as linhas `PROPRIO` do relatório. Vale
  para CSV, PDF, o PDF/CSV embutidos no ZIP e o anexo enviado por e-mail.

## Banco

A migration `f7a9c3e1b5d4` adiciona `gastos_dia.pago_por` como `String(12)`
anulável. Não há backfill: gastos antigos ficam `NULL` ("não informado") e não
entram no reembolso. O `downgrade` só derruba a coluna. Como toda migration, é
preciso aplicá-la no MySQL local e no MySQL da EC2.

Os testes ficam em `Python/tests/test_quem_pagou.py` e a separação por pessoa
em `Python/tests/test_reembolsar_por_pessoa.py`.
