# Cotação do dia

`GET /cotacao/{moeda}?data=AAAA-MM-DD` devolve a taxa de venda do
fechamento PTAX do Banco Central, para o app sugerir a cotação ao lançar um
gasto em moeda estrangeira. Substitui a versão que consultava o Olinda
(`olinda.bcb.gov.br`).

## Resposta

```json
{
  "moeda": "USD",
  "cotacao": "5.725600",
  "data_cotacao": "2026-12-17",
  "data_pedida": "2026-12-19",
  "data": "2026-12-17",
  "fonte": "PTAX"
}
```

- `cotacao`: texto com 6 casas, em reais por 1 unidade da moeda (a coluna
  de venda do arquivo, arredondada `ROUND_HALF_UP`).
- `data_cotacao`: data do boletim usado.
- `data_pedida`: o `?data=` recebido, ou hoje em Brasília quando não veio.
- `data`: igual a `data_cotacao`; é o nome que a primeira versão da rota
  usava, mantido para o app que já o lê.

## Regras

1. **Login.** Sem token válido: `401`, sem ir ao Banco Central. Não exige
   assinatura e tem limite de 30 pedidos por minuto.
2. **Moeda.** Normalizada para maiúsculas e dentro de `MOEDAS_ACEITAS`
   (`dtos/tipos.py`). Fora da lista ou `BRL`: `422`
   `{"error": "moeda_invalida"}`.
3. **Data.** Opcional; ausente vale hoje no calendário de Brasília
   (`America/Sao_Paulo`). Depois de hoje ou mais de 5 anos atrás: `422`
   `{"error": "data_invalida"}`.
4. **Dia sem boletim.** A busca começa na data pedida e recua até o dia
   exatamente 7 dias antes. Sábado e domingo são pulados sem consulta;
   dia útil sem arquivo (feriado, ou hoje antes do fechamento) também
   recua. `data_cotacao` diz de que dia é a taxa.
5. **Guardado no banco.** Cada arquivo baixado vai inteiro para
   `cotacoes_dia` (uma linha por moeda), então o segundo pedido do mesmo
   dia — da mesma moeda ou de outra — não chama o Banco Central. Um dia útil
   de 3 ou mais dias atrás que não teve arquivo vira uma linha de marca
   (`moeda = '---'`, `venda` nula). A marca só é definitiva quando foi
   gravada com o dia já tendo 7 dias ou mais (`criado_em` − `data` ≥
   7 dias); aí sim ela não é consultada de novo. Mais nova que isso, cada
   pedido tenta o arquivo daquele dia de novo uma vez: se ele vier, a marca
   é apagada e as linhas do arquivo são gravadas; se o 404 se repetir, a
   marca é regravada com `criado_em` novo.
6. **Hoje (e os 2 dias antes) nunca são marcados como vazios.** O boletim
   pode sair mais tarde, ou o 404 pode ser passageiro. Sem ele, a rota
   devolve o último dia útil anterior e só lembra por 10 minutos, em
   memória, que aquele dia ainda não tinha arquivo.
7. **Moeda que falta no arquivo.** Se o arquivo do dia encontrado não traz
   a moeda (ou se não há arquivo nenhum nos 7 dias): `404`
   `{"error": "cotacao_indisponivel"}`. A taxa que arredondada a 6 casas
   daria zero também é `404`.
8. **Fonte fora do ar.** Erro de rede, mais de 5 segundos numa fase do
   `httpx`, HTTP diferente de 200/404, redirecionamento, arquivo fora do
   formato ou prazo total de 12 segundos do pedido estourado: `503`
   `{"error": "banco_central_indisponivel"}`, e **nada** desta consulta é
   gravado (nem a marca de um feriado visto antes da falha, nem a renovação
   do `criado_em` de uma marca já existente).

## Fonte

Única: `https://www4.bcb.gov.br/Download/fechamento/AAAAMMDD.csv`, o
fechamento PTAX de todas as moedas do dia. O arquivo não tem cabeçalho, usa
`;` e vírgula decimal, e tem 8 colunas:

| # | Conteúdo | Exemplo |
| --- | --- | --- |
| 1 | data `dd/mm/aaaa` | `17/12/2026` |
| 2 | código da moeda | `220` |
| 3 | tipo (`A` ou `B`) | `A` |
| 4 | sigla | `USD` |
| 5 | taxa de compra | `5,72500000` |
| 6 | **taxa de venda** (a usada) | `5,72560000` |
| 7 | paridade de compra | `1,00000000` |
| 8 | paridade de venda | `1,00000000` |

As colunas 5 e 6 já vêm em reais por unidade, também para as moedas do
tipo B (EUR, GBP, AUD). Qualquer linha fora do formato (outra data, colunas
a menos, número inválido, venda que não é positiva) recusa o arquivo
inteiro, com `503`: melhor não sugerir nada do que gravar uma taxa errada.
Dia sem arquivo responde HTTP 404.

As 14 moedas estrangeiras aceitas pelo app estão no arquivo (inclusive ARS,
UYU, PYG, CLP, COP, MXN e CNY, que o Olinda não tinha). As de valor pequeno
saem com 6 casas sem virar zero: em 17/12/2026, PYG `0.000918` e JPY
`0.035440`.

## Como a consulta roda

- `services/cotacao_service.py` lê o banco, encerra a transação aberta
  (commit) e só então chama o Banco Central com `httpx`, timeout de 5 s por
  fase e `follow_redirects=False` — a espera nunca segura transação nem
  trava no MySQL. O pedido tem prazo total de 12 s
  (`PRAZO_TOTAL_SEGUNDOS`), medido em relógio monotônico: antes de cada
  chamada o timeout passado é o menor entre 5 s e o tempo restante, e o
  relógio é conferido de novo quando ela volta; estourado o prazo, a
  resposta é 503 e nada desta consulta é gravado.
- A gravação usa o único `(data, moeda)` (`uix_cotacao_dia_data_moeda`)
  dentro de um savepoint: se dois pedidos iguais baixam o mesmo arquivo ao
  mesmo tempo, o segundo esbarra no índice, desfaz o savepoint e segue com a
  taxa lida; fica uma linha só por moeda. Quando o arquivo veio para um dia
  que tinha marca, apagar a marca entra no mesmo savepoint — se outro pedido
  gravou o arquivo antes, a remoção também é desfeita. O 404 repetido de
  uma marca ainda não definitiva só renova o `criado_em` depois de a
  consulta terminar sem falha da fonte.
- Migration `e5b9d3a7c1f4` (tabela `cotacoes_dia`); o downgrade só apaga a
  tabela, que é um cache refeito pelos pedidos seguintes.

## Testes

`Python/tests/test_cotacao_do_dia.py`, com o Banco Central e o relógio
monotônico trocados por falsos (sem rede e sem espera real). A amostra
`Python/tests/fechamento_20261217.csv` é o arquivo real de 17/12/2026; os
outros dias dos testes são ela com a data trocada.
`Python/tests/test_cotacao.py` guarda o contrato legado que os apps
publicados já leem.
