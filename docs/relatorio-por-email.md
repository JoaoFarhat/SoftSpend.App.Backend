# Relatório da viagem por e-mail

O usuário manda o relatório da viagem (PDF ou CSV) direto do servidor para
um e-mail (o financeiro da empresa, por exemplo), sem baixar e anexar no
celular. Ideia aprovada pelo usuário em 14/12/2026.

## 1. Rota

`POST /ciclos/{ciclo_id}/export/email`, com login e `exigir_assinatura` (as
mesmas do export). Corpo:

```json
{"email": "financeiro@empresa.com.br", "formato": "pdf"}
```

- `formato`: `pdf` (padrão) ou `csv`. ZIP não vai por e-mail.
- Handler síncrono (ReportLab e boto3 são bloqueantes), `5/minute` no slowapi.

| Caso | Resposta |
| --- | --- |
| Enviado | `204` sem corpo |
| E-mail inválido, lista, dois endereços, campo extra, formato fora de `pdf`/`csv` | `422` |
| Sem assinatura (`BILLING_ENFORCEMENT=on`) | `403 {"detail": "subscription_required"}` |
| Viagem de outra pessoa ou inexistente | `404` |
| Anexo acima de 10 MB | `413 {"error": "anexo_grande_demais"}` |
| 6º envio da conta no dia (UTC) | `429 {"error": "daily_email_limit"}` |
| Teto do servidor no dia | `429 {"error": "global_email_limit"}` |
| Mais de 5 pedidos no minuto | `429` (slowapi) |
| Chave desligada ou sem `EMAIL_REMETENTE` | `503 {"error": "email_unavailable"}` |
| SES recusou ou não respondeu | `503 {"error": "email_send_failed"}` |

## 2. Regras

1. **Um destinatário só.** `EmailStr` (via `RelatorioEmailRequest`), só
   ASCII, sem o formato `Nome <endereço>`; vírgula, ponto e vírgula, espaço,
   lista e quebra de linha dão 422. Campo extra (`cc`, `bcc`) também. O SES
   recebe `Destination.ToAddresses` só com esse endereço.
2. **Dono e convidado enviam.** O envio é outra entrega do export, que os
   dois já podem fazer; o `Reply-To` é a conta que pediu. A viagem vem de
   `get_user_ciclo_by_id` (dono ou convidado); de outra conta é 404, sem
   chamar o SES nem gastar vaga.
3. **Mesma assinatura do export.** Sem acesso, 403 `subscription_required`.
4. **O anexo é o relatório do export.** CSV: `gerar_csv`, os mesmos bytes do
   `GET /ciclos/{id}/export?formato=csv`. PDF: `gerar_pdf(ciclo, links=False)`
   — a miniatura fica, o link "original" sai e nenhuma URL assinada é gerada
   (o link venceria em `S3_URL_EXPIRACAO` e daria acesso à nota a quem
   recebesse o e-mail encaminhado). Nome do anexo: `export_service.nome_arquivo`.
5. **Remetente, resposta e assunto.** `From` é o `EMAIL_REMETENTE`;
   `Reply-To` é o e-mail da conta (a resposta do financeiro vai para o
   usuário); assunto "Relatório da viagem <título>" (sem título, "Relatório
   de viagem do SoftSpend").
6. **Nada do usuário vira cabeçalho nem HTML.** Nome, título e período passam
   por `_linha_unica` (controle, CR/LF, U+2028/U+2029 viram espaço; título
   cortado em 80 letras, nome em 100). O corpo é só `text/plain`, então `<b>`
   chega como texto. A mensagem é montada com `email.message.EmailMessage`
   (política SMTP), que recusa cabeçalho com quebra de linha.
7. **Teto por conta e geral** (`services/limite_email.py`, tabela
   `uso_email`, no molde do `limite_ia.py`): 5 por conta e 200 no servidor
   por dia UTC (`EMAIL_RELATORIO_LIMITE_DIARIO`, `EMAIL_RELATORIO_LIMITE_GERAL`;
   `0` desliga). Antes de montar o anexo, `conferir_vaga` faz só um SELECT
   simples do `n` de hoje da conta e do `geral` — sem trava, sem
   `commit`/`rollback` e ignorando o escopo com teto `0` — e já responde o
   429 quando `n >= teto`. Essa leitura não reserva vaga: dois pedidos ao
   mesmo tempo podem passar por ela. Depois do anexo pronto e dentro do
   tamanho, `contar` continua sendo a reserva de verdade: um upsert atômico
   com commit imediato; a conta é travada antes do `geral`, e se o `geral`
   recusa o rollback desfaz as duas.
8. **Falha do SES devolve a vaga.** `email_service.enviar_relatorio` **lança**
   `FalhaEnvioEmail` (o código de senha continua engolindo o erro, porque
   roda em background); a rota chama `limite_email.devolver` e responde 503.
9. **Anexo acima de 10 MB: 413 sem chamar o SES** e sem gastar vaga
   (`email_service.RELATORIO_MAX_BYTES`, conferido antes da reserva).
10. **Chave desligada: 503.** `EMAIL_RELATORIO_ENABLED` (lida a cada pedido,
    só `true` liga) e `EMAIL_REMETENTE`. O mesmo valor sai em
    `GET /api/features` como `email_relatorio`; o app só mostra o botão com
    `true`.
11. **O log nunca tem o destinatário** (nem o e-mail da conta, o nome ou o
    título). Sucesso: id do ciclo, formato, bytes e tempo. Falha: só o tipo
    do erro e o `Error.Code` do SES. O handler de validação já não loga o
    `input`.

Excluir a conta apaga as linhas dela em `uso_email`
(`auth_repository.excluir_usuario_por_id`): a tabela não tem FK para `users`,
porque a linha `geral` não é de ninguém.

## 3. Configuração na AWS

Variáveis (no `.env` da EC2):

| Variável | Padrão | Descrição |
| --- | --- | --- |
| `EMAIL_RELATORIO_ENABLED` | `false` | Só `true` liga a rota |
| `EMAIL_REMETENTE` | — | O mesmo do "Esqueci minha senha"; domínio verificado no SES |
| `EMAIL_RELATORIO_LIMITE_DIARIO` | `5` | Envios por conta por dia UTC |
| `EMAIL_RELATORIO_LIMITE_GERAL` | `200` | Envios do servidor por dia UTC; mantenha abaixo da cota diária do SES |

A mensagem sai como `Content.Raw` no `SendEmail` do SES v2, e isso exige a
permissão **`ses:SendRawEmail`** além da `ses:SendEmail` que o código de senha
já usa. Na role da EC2 (ou no usuário de `SES_ACCESS_KEY_ID`):

```json
{
  "Effect": "Allow",
  "Action": ["ses:SendEmail", "ses:SendRawEmail"],
  "Resource": "arn:aws:ses:<região>:<conta>:identity/softspend.com.br"
}
```

Sem ela o SES responde `AccessDeniedException`: o usuário recebe 503
`email_send_failed`, a vaga volta e o log mostra o código. A conta do SES
precisa estar fora do sandbox para mandar a qualquer endereço.

Migration: `f4a6c8e0b2d4` cria `uso_email`. Sem ela a rota falha com
`Table 'softspend.uso_email' doesn't exist` (a chave desligada não toca a
tabela).

## 4. Testes

`Python/tests/test_export_email.py`, com o SES trocado por `_SESFalso` e o
bucket por `_S3Falso`: anexo igual ao do export (CSV byte a byte; PDF abre no
pdfium e não tem `/URI`), destinatário, `Reply-To` e assunto, nome e título
com quebra de linha e `<b>`, 404, 403, 422, os dois 429 sem montar o anexo,
reserva no caminho normal, teto `0` mesmo com contador antigo, devolução da
vaga, 503 do SES, 413 sem gastar vaga, chave desligada, `/api/features` e o
log sem o destinatário.
