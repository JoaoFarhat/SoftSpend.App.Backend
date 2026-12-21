# Cotação PTAX do dia

`GET /cotacao/{moeda}` devolve a cotação de venda PTAX mais recente para o
app sugerir no lançamento de um gasto em moeda estrangeira. A rota exige
login (`Authorization: Bearer …`), tem limite de **30 requisições por
minuto** e **não** exige assinatura.

## Resposta

```json
{
  "moeda": "USD",
  "cotacao": "5.768600",
  "data": "2026-12-14",
  "fonte": "PTAX"
}
```

- `cotacao` é texto com 6 casas decimais, em reais por 1 unidade da moeda.
- `data` é a data de calendário (`YYYY-MM-DD`) do boletim usado. Em uma
  resposta servida do fallback, é a data da cotação guardada, não a data da
  tentativa que falhou.
- `fonte` é sempre `"PTAX"` nesta versão.

## Validação e erros

- A moeda é normalizada para maiúsculas e precisa estar em
  `MOEDAS_ACEITAS`; `"BRL"` não é consultável porque já é a moeda dos
  totais. Fora da lista ou `"BRL"`: `422` com `{"error": "moeda_invalida"}`.
- Moeda aceita pelo app mas sem boletim PTAX: `404` com
  `{"error": "cotacao_indisponivel"}`, sem ir à rede.
- Banco Central fora do ar, rede esgotada, HTTP diferente de 200 ou corpo
  inválido: `503` com `{"error": "banco_central_indisponivel"}` — salvo se
  houver uma cotação da mesma moeda guardada em memória, caso em que ela é
  devolvida com a `data` original dela.

## Como a PTAX é buscada

1. O dia de referência é o calendário de Brasília (`America/Sao_Paulo`).
2. A busca começa no dia atual se for dia útil; sábado e domingo são
   pulados. Se o dia útil não tiver fechamento PTAX (feriado ou dia ainda
   sem fechamento), a data recua até o dia exatamente 7 dias antes.
3. Cada consulta usa `CotacaoMoedaDia` no host oficial
   `https://olinda.bcb.gov.br`, com timeout de no máximo 5 segundos e
   `follow_redirects=False`. O host não é configurável e redirecionamento
   não é seguido. A busca inteira tem teto de 15 segundos; estourado ele,
   a resposta é a mesma de Banco Central indisponível (com fallback para a
   cotação guardada, se houver).
4. Pela documentação do Olinda, `tipoBoletim` pode ser `"Abertura"`,
   `"Intermediário"`, `"Fechamento Interbancário"` ou `"Fechamento"`; só
   `"Fechamento"` é a PTAX. Como o recurso `CotacaoMoedaDia` também devolve
   esse boletim como `"Fechamento PTAX"` em respostas atuais, o servidor
   aceita os dois rótulos. `"Fechamento Interbancário"` nunca é usado, e
   boletim sem `tipoBoletim` também não é usado. O campo lido é
   `cotacaoVenda`.
5. A resposta fica 1 hora em memória por moeda — inclusive o resultado
   negativo de uma busca completa que não achou PTAX na janela. Dentro dessa
   hora a rota nem chama o Olinda. Depois dela a rota tenta renovar; se o
   Banco Central falhar, a última cotação guardada ainda serve de fallback.
   O negativo vencido não esconde a falha, porque não é uma cotação usável.
   Pedidos simultâneos da mesma moeda passam um de cada vez pela renovação e
   relêem o cache antes de tentar a fonte. Reiniciar o processo zera o cache.

## Quais moedas têm PTAX

O recurso `Moedas` da API PTAX, consultado em 14/12/2026, devolve AUD, CAD,
CHF, DKK, EUR, GBP, JPY, NOK, SEK e USD. Das **14 moedas estrangeiras** que
o SoftSpend aceita, estas têm PTAX:

| Moeda | Nome usual | Tem PTAX? |
| --- | --- | --- |
| USD | Dólar dos Estados Unidos | sim |
| EUR | Euro | sim |
| GBP | Libra esterlina | sim |
| JPY | Iene | sim |
| ARS | Peso argentino | não |
| UYU | Peso uruguaio | não |
| PYG | Guarani paraguaio | não |
| CLP | Peso chileno | não |
| COP | Peso colombiano | não |
| MXN | Peso mexicano | não |
| CAD | Dólar canadense | sim |
| AUD | Dólar australiano | sim |
| CHF | Franco suíço | sim |
| CNY | Renminbi/yuan chinês | não |

DKK, NOK e SEK também têm PTAX, mas não estão em `MOEDAS_ACEITAS`, então a
rota responde 422 para elas. Se o Banco Central incluir uma dessas 7 moedas
sem PTAX no futuro, a lista `MOEDAS_COM_PTAX` em
`services/cotacao_service.py` e esta tabela precisam ser revistas juntas.

Os testes ficam em `Python/tests/test_cotacao.py` e usam um `httpx` falso;
nenhum teste chama o Banco Central.
