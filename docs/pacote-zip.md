# Pacote de prestação de contas em ZIP

Um arquivo só com o relatório da viagem em PDF e CSV e todas as notas em
tamanho cheio, para mandar ao financeiro. O PDF de hoje leva só a miniatura e
um link que vence em `S3_URL_EXPIRACAO` (1 h): quem abre no dia seguinte não
vê nenhuma nota. Plano aprovado em 13/12 (nota "SoftSpend Backend — Pacote de
prestação de contas em ZIP (plano)" no Obsidian).

## 1. Rota

`GET /ciclos/{ciclo_id}/export?formato=zip` — a mesma rota do PDF e do CSV,
com login e `exigir_assinatura`. `comprovantes` não vale para o ZIP.

| Caso | Resposta |
| --- | --- |
| Pacote montado (mesmo com nota faltando) | `200`, `application/zip`, `Content-Length`, `X-Accel-Buffering: no` |
| Viagem de outra pessoa ou inexistente | `404` |
| Sem assinatura (`BILLING_ENFORCEMENT=on`) | `403 {"detail": "subscription_required"}` |
| Mais de 400 notas ou mais de 300 MB somando notas, PDF, CSV e `FALTANDO.txt` | `413 {"error": "pacote_grande_demais"}` |
| Sem bucket (`S3_BUCKET`) | `503` "Armazenamento de comprovantes indisponível" |
| Outro pacote em montagem por mais de 30 s, ou disco sem 300 MB + 100 MB livres | `503 {"error": "tente_de_novo"}` |
| Mais de 5 pacotes na hora (por usuário) | `429` (slowapi, mesmo corpo dos outros limites) |

`formato=pdf` e `formato=csv` não mudam em nada (bytes iguais aos de antes,
provado em `Python/tests/test_export_zip.py` contra a cópia congelada em
`Python/tests/dados/export_service_antes.py`).

## 2. Conteúdo

```
relatorio.pdf
relatorio.csv
comprovantes/001_2026-12-08_almoco-no-aeroporto.jpg
comprovantes/003_2026-12-09_hotel.pdf
FALTANDO.txt            (só se alguma nota não baixou)
```

- Nome da nota: `NNN_AAAA-MM-DD_titulo.ext`.
  - `NNN` é o número da coluna "#" do PDF (`_gastos_numerados`, mesma ordem
    do `gerar_pdf`), com 3 dígitos; é único, então títulos iguais não colidem.
  - A data é a do dia de calendário (`data_do_dia`); sem data, `sem-data`.
  - O título vai sem acento, minúsculo, só `a-z`, `0-9` e hífen, até 60
    letras; vazio vira `gasto`. Barra, `..`, `:` e `\` viram hífen, então
    nenhum caminho sai de `comprovantes/`; como o nome começa pelo número,
    nunca é um nome reservado do Windows (`CON`, `NUL`…).
  - A extensão vem da key (`jpg` ou `pdf`; outra conhecida fica, o resto
    vira `bin`).
- `relatorio.pdf`: o mesmo relatório, mas a célula do comprovante leva a
  miniatura e o caminho do arquivo no pacote, no lugar do link que vence.
- `relatorio.csv`: o mesmo CSV com uma coluna a mais no fim, "Arquivo do
  comprovante" (`comprovantes/…`, vazio sem nota, `(indisponível)` se faltou).
- Nota que não baixou (sumiu do bucket ou a conexão caiu no meio): o pacote sai
  assim mesmo, com `FALTANDO.txt` (número, data e título) e "(indisponível)" no
  PDF e no CSV.
- Viagem sem nenhuma nota: o ZIP sai só com os dois relatórios.
- Tudo `ZIP_STORED` (JPEG e PDF já são comprimidos; comprimir de novo só gasta
  CPU).
- As notas vêm só dos gastos do ciclo, que já foi conferido como do usuário
  (`get_user_ciclo_by_id`); nenhuma key vem do pedido. Mesmo assim, uma key
  gravada fora de `comprovantes/<id do dono do ciclo>/` nunca é baixada: vira
  linha do `FALTANDO.txt` e o log leva só o id do gasto.

## 3. Como é montado (`services/export_service.gerar_zip`)

1. Sem bucket: `503`. Mais de `ZIP_MAX_NOTAS` (400) notas: `413`, sem baixar
   nada.
2. Pega a vaga única (`threading.BoundedSemaphore(1)`), esperando até
   `ZIP_ESPERA_VAGA_SEGUNDOS` (30 s); senão `503 tente_de_novo`. Confere se o
   disco tem 300 MB + 100 MB livres; senão também `503 tente_de_novo`. A folga
   maior cobre pacotes prontos que continuam ocupando disco durante envios
   lentos depois que a vaga é solta.
3. Cria o ZIP com `tempfile.mkstemp` na pasta própria (`ZIP_PASTA`).
4. Para cada nota cuja key começa com `comprovantes/<id do dono do ciclo>/`,
   na ordem do "#": `storage_service.baixar_original` copia o original do
   bucket para um arquivo parcial, em blocos de 1 MB (a nota nunca fica inteira
   na memória), e só então ele entra no ZIP; o parcial é apagado na hora.
   Download que falha — ou key fora da pasta do dono — vira linha do
   `FALTANDO.txt`, nunca uma entrada cortada no ZIP. O teto de bytes que resta
   vai como `limite_bytes`: passou (pelo `ContentLength` ou pelo que chegou),
   `413`.
5. Gera o PDF (miniaturas só das notas que entraram), o CSV e o `FALTANDO.txt`;
   os bytes deles entram na conta dos 300 MB antes de serem gravados. Depois
   de fechar, o tamanho final do ZIP é conferido de novo, porque os
   cabeçalhos e o diretório central também ocupam espaço.
6. Solta a vaga ao terminar a montagem (não espera o envio).

A vaga é solta antes do envio de propósito: segurar durante um download lento
pelo celular faria os outros esperarem minutos. O disco fica protegido pela
conferência de espaço livre do passo 2.

## 4. Envio e limpeza

- A rota devolve um `FileResponse` (subclasse `_PacoteTemporarioResponse`)
  com `Content-Length` e `X-Accel-Buffering: no` (o nginx repassa sem gravar
  outra cópia no disco dele).
- O ZIP é apagado no `finally` do envio — também quando o cliente desconecta
  no meio (o `background` do Starlette não roda nesse caso).
- Se a montagem termina mas um erro antes do envio impede a resposta de
  começar (por exemplo na finalização de uma dependência), o
  `PacoteTemporarioMiddleware`, por fora dos demais middlewares, apaga o
  caminho registrado em `request.state`.
- Qualquer erro durante a montagem apaga o ZIP e solta a vaga.
- Na subida da API (`lifespan` do `main.py`), `limpar_temporarios` apaga o que
  sobrou na pasta (queda no meio do envio). Com um processo só do uvicorn,
  nada ali está em uso nesse momento.
- O pacote nunca vai para o bucket.

## 5. Log

Só `Pacote ZIP montado: N nota(s), M faltando, X bytes, T s`. Nunca título,
valor, key ou nome de arquivo (`baixar_original` também não loga a key). No
aviso de key fora da pasta do dono, o único dado variável é o id do gasto.

## 6. Configuração

| Variável | Default | Descrição |
| --- | --- | --- |
| `EXPORT_ZIP_PASTA` | `<tmp do sistema>/softspend-pacotes` | Pasta dos temporários. Tudo nela é apagado na subida da API: não aponte para uma pasta com outros arquivos |

Os tetos (`ZIP_MAX_BYTES`, `ZIP_MAX_NOTAS`, `ZIP_ESPERA_VAGA_SEGUNDOS`,
`ZIP_FOLGA_DISCO_BYTES`) são constantes do `export_service.py`.

## 7. Limites conhecidos

- O nginx espera até 180 s pelo começo da resposta (`proxy_read_timeout` em
  `deploy/ec2/nginx-softspend.conf`): o pacote precisa ficar pronto nesse
  tempo. 400 notas de 3 MB no S3 da mesma região levam bem menos, mas vale
  conferir um pacote real na EC2 depois do merge.
- As miniaturas do PDF continuam em memória, como no PDF de hoje (até ~200 KB
  cada); elas não crescem com o tamanho da nota.
- Fora desta versão: pacote acima de 300 MB em segundo plano, envio por
  e-mail ou link, ZIP com senha, várias viagens juntas.
