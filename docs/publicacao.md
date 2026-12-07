# Plano de publicação e cobrança do SoftSpend

Estado: 12/11/2026. Decisão do usuário (12/11): o SoftSpend vai para a **App Store** e vai ser **cobrado**. Este documento é só plano, sem código.

> **Recorte do servidor.** O documento completo ficou no repositório do app
> iOS na separação de 06/12/2026:
> [`JoaoFarhat/SoftSpend` → `docs/publicacao.md`](https://github.com/JoaoFarhat/SoftSpend/blob/main/docs/publicacao.md).
> Aqui ficam só as partes que falam do servidor, **com a numeração original
> mantida** para as referências `docs/publicacao.md §X` do código continuarem
> valendo. As seções do app (preço, loja, interface) não foram copiadas:
> siga o link acima. Referências a `docs/roteiro-envio.md` e outros documentos
> do app apontam para o mesmo repositório.

## 1. Como cobrar

§§1.1–1.3 (custos por usuário, as quatro opções e a recomendação de preço),
§1.5 (o que muda no app) e §1.6 (empresas) ficaram no original.

### 1.4 O que muda no servidor (reaproveitando o contrato do Safeel)

O `Safeel.App.Backend/docs/assinatura.md` é o modelo; o princípio é o mesmo: **o servidor é a única autoridade sobre o acesso**, o app só compra e repassa o comprovante assinado pela Apple (JWS).

- Tabelas novas (migration nova, número depois de `e8a2b5c7d9f1`): `assinaturas` (uma linha por usuário: `app_account_token` UUID, `original_transaction_id`, produto, ambiente, status, vencimento, carência, renovação automática) e `apple_notificacoes` (id da notificação, tipo, transação, data).
- Rotas: `GET /api/assinatura` (estado e `appAccountToken`), `POST /api/assinatura/transacoes` (recebe o JWS e reconcilia), `POST /api/webhooks/apple` (notificações da App Store v2; a única autenticação é a assinatura do JWS).
- Verificação: biblioteca oficial da Apple para Python (`app-store-server-library-python`; o Devin confere se está mantida antes de usar) e consulta à App Store Server API (`Get All Subscription Statuses`). **Um único caminho de cálculo do estado ("reconciliar")**, função pura com teste de tabela.
- Estados: `none`, `trial`, `active`, `grace`, `billing_retry`, `expired`, `revoked`. Conciliação diária em segundo plano. O servidor aceita comprovantes do **Sandbox** em produção (a revisão da Apple compra no Sandbox).
- Bloqueio no servidor: `POST /api/ciclos` (ciclo novo) e `POST /api/gastos/extrair` (IA) respondem `403 subscription_required` sem acesso. Os outros caminhos não bloqueiam (§1.3).
  - Feito na AS1 (13/11), já com as decisões do usuário: o bloqueio vale para `POST /ciclos`, `POST /gastos/extrair`, `POST /api/faturas/ler` e `GET /ciclos/{ciclo_id}/export` (exportar entrou no bloqueio). Detalhes no `AGENTS.md`.
- **Interruptor** `BILLING_ENFORCEMENT` (`off` por padrão): com `off`, todo mundo tem acesso. Sem isso, o teste e a revisão travam antes da conta paga existir.
- **Exclusão de conta:** a linha da assinatura guarda só ids da Apple e datas; o que reter por obrigação fiscal vai para a pergunta U9 (não decidir no código).
- Segredos novos no `.env` da EC2 (nunca no repositório): `APPLE_BUNDLE_ID`, `APPLE_ISSUER_ID`, `APPLE_KEY_ID`, `APPLE_PRIVATE_KEY`.

## 2. O que a Apple exige e o app ainda não tem

A tabela completa de exigências (conta de desenvolvedor, Política de
Privacidade, restaurar compras, ícone, manifesto de privacidade, ficha da
loja…) ficou no original. A linha que toca o servidor:

| Item | Estado hoje | O que falta |
|---|---|---|
| **Conta de demonstração para a revisão** | Não existe. `DemoInicio.swift` é só `#if DEBUG` e não vai para a loja | Criar uma conta na **produção** com ciclos e gastos de exemplo (script de seed), com assinatura liberada (`BILLING_ENFORCEMENT=off` ou concessão manual) e senha só nas "Notas para a revisão". O servidor precisa estar no ar e com a chave do Gemini durante a revisão |

### 2.1 Gemini no plano pago (comprovantes de clientes)

**O risco.** A `GEMINI_API_KEY` do servidor (`Python/services/ocr_service.py`) é uma chave comum da API do Gemini. Se o projeto do Google dessa chave **não tem faturamento ligado**, ela está no **plano gratuito**, e nele os termos do Google permitem usar o que é enviado (as fotos das notas e o texto lido) para **melhorar os modelos** e permitem revisão humana. Isso é aceitável para teste, **não** para um app pago com comprovantes de clientes. Do **lado de fora** não dá para saber qual é o plano da chave; o código só lê a variável.

**O que fazer.**

- **Conferir (você):** em https://aistudio.google.com/apikey, ver o projeto da chave em uso na EC2 e se ele aparece como **plano pago** ou com **faturamento** ligado.
- **Ligar o faturamento (você):** vincular uma conta de faturamento do Google Cloud ao projeto da chave (cartão de crédito). Não precisa trocar de modelo nem mexer no código.
- **Configuração:** nada muda no código nem nas variáveis (`GEMINI_API_KEY`, `GEMINI_MODEL_NAME`). Só garantir que a chave em produção é a do **projeto com faturamento**; se for preciso criar outra, gerar a chave nesse projeto e trocá-la no `.env` da EC2 (`systemctl restart softspend`). A chave de teste e a de produção devem ser de projetos diferentes.
- **Custo:** o §1.1 já usa o **preço do plano pago** (US$ 0,30 por milhão de tokens de entrada e US$ 2,50 por milhão de saída), ou seja, menos de 1 centavo de real por leitura; o plano gratuito não cobra, então o número não muda. Em vez disso, **o faturamento passa a ser real**: definir um orçamento e alerta de gasto no Google Cloud (por exemplo, R$ 50 por mês) para não ser surpreendido por abuso.
- **Limite do plano gratuito:** além do uso dos dados, ele tem cota baixa de requisições por dia e por minuto; com usuários reais a leitura falharia. O plano pago também resolve isso.

**A Política de Privacidade precisa citar isso?** Sim, com o que for verdade nos termos vigentes do Google (o Claude confere no momento de escrever o rascunho): a imagem e o texto da nota são enviados à API do Gemini (Google), **no plano pago, sem uso para treinar os modelos do Google**, com a retenção que os termos do Google descreverem (por exemplo, para detecção de abuso), com envio ao exterior. Não prometer mais do que os termos do Google dizem. O texto da tela de consentimento (`ConsentimentoLeituraView`) deve dizer o mesmo.

**Tarefa:** **[Você]** G1 (fase 0 da §4, no original). Antes da loja.

## 3. Servidor em produção: a AWS de hoje serve?

**Serve para começar, com ajustes antes da loja.** O que existe: uma EC2 com o uvicorn atrás do nginx (HTTPS com certbot, HSTS, redirecionamento), o MySQL na própria EC2, S3 para as notas, logs com rotação, `GET /health`. O que **falta** para cobrar de gente real:

| Tema | Hoje | Risco | O que fazer |
|---|---|---|---|
| **Deploy** | Todo merge na `main` roda testes e **publica direto na EC2** (`git reset --hard`, `pip install`, `alembic upgrade head`, restart) | Um merge ruim derruba o app dos usuários pagantes; a migration roda sem backup; o restart corta requisições em andamento; `apt-get update` a cada deploy | Produção **só por aprovação manual**: GitHub Environment `producao` com revisor obrigatório (como no plano do Safeel); a `main` continua publicando só em teste. Mexer em publicação é decisão do usuário (merge dele) |
| **Teste x produção** | Existe um MySQL local para testes e o da EC2; **a EC2 atual é a única do app** | O app de loja e a conta de demonstração ficam no mesmo lugar dos testes | Ambiente de teste separado: uma segunda EC2 pequena (ou o mesmo servidor com **outra porta e outro schema**, mais barato) com banco, chaves JWT e bucket próprios. **Nunca** apontar o teste para o banco de produção. Se o dinheiro for curto: manter um só servidor, mas com o deploy manual acima |
| **Banco** | MySQL na própria EC2 | Perder o banco é perder o cadastro e as assinaturas | Dump diário para um bucket S3 só de backup, teste mensal de restauração e dump antes de cada migration — roteiro em `docs/backup-mysql.md` |
| **Notas (S3)** | Bucket com URL assinada de 1h | Apagar sem querer | Versionamento do bucket e regra de limpeza; chaves só em variável de ambiente |
| **HTTPS** | nginx + certbot, `EnforceHTTPSMiddleware`, HSTS | Renovação do certificado falhar sem ninguém notar | Conferir `certbot renew` agendado e um alerta de vencimento. O app já recusa HTTP para `softspend.com.br` |
| **Disponibilidade** | Uma instância, restart no deploy, `Restart=on-failure` | Queda sem ninguém saber | Alarme simples (CloudWatch ou monitor gratuito batendo em `/health`) avisando por e-mail; IP fixo (Elastic IP); disco e banco com alarme de espaço |
| **Segredos** | `.env` na EC2, segredos do GitHub | Chave da Apple e do Gemini são dinheiro | Chaves novas só na produção, nunca as de teste; guardar a `.p8` da Apple com cuidado (download único) |
| **Limites** | `slowapi` por rota; `TRUST_PROXY` atrás do nginx | A IA é a rota que custa | Já limitada a 20 por minuto por IP; adicionar teto diário por usuário (barato de fazer, protege de abuso, mesmo que a leitura custe centavos) |
| **Domínio** | `softspend.com.br` aponta para a API | O site de Termos e Privacidade precisa viver em algum lugar | Servir as duas páginas estáticas pelo próprio nginx (`/privacidade`, `/termos`, `/suporte`); sem custo extra |
| **Dimensionamento** | Desconhecido | — | Conferir o uso de CPU e memória da EC2 e do MySQL com o `/health` e o CloudWatch; para algumas centenas de usuários o porte pequeno costuma bastar. Só subir de porte com dado |

## 4. Ordem das tarefas até a loja

Fases 0 a 3, misturando decisões do usuário, backend, app iOS e envio: ver o
original no repositório do app.

## 5. Riscos que mais derrubam envios

Lista dos riscos de revisão da App Store: ver o original.

## 6. Roteiro do dia de ligar a cobrança

Escrito pelo Claude em 24/11/2026, depois de revisar as PRs #149 (conferidor do servidor), #150 (status da Apple ausente ou em texto) e #151 (freio do 429 no app). Complementa `docs/assinatura.md` §4 e `docs/roteiro-envio.md` passos 18 e 19. **[Você]** faz tudo na EC2; o app não muda nesse dia.

**Antes do dia (não ligue sem isso):**

- Responder as decisões de `docs/assinatura.md` §6 (contas antigas, carência de cobrança, até quando aceitar Sandbox).
- A notificação de teste da Apple já recebeu 200 do webhook, e a compra Sandbox já foi testada no iPhone com `BILLING_ENFORCEMENT=off` (`docs/roteiro-envio.md` passo 17).
- Escolher um horário calmo e ficar 2 horas por perto.

### 6.1 Ordem

Na EC2, dentro de `~/SoftSpend/Python`, como o usuário `ubuntu` (o mesmo do serviço).

1. **Conferidor.** `python -m scripts.conferir_servidor`. Cada linha sai `OK` ou `FALTA` (nunca mostra segredo).
   - Neste ponto o único `FALTA` aceitável é "conta de demonstração" (ainda não criada). Qualquer outro: pare e resolva.
   - Ele não confere: `APPLE_ACEITA_SANDBOX` (deve ser `true`), faturamento do Gemini (G1), nginx e páginas legais abrindo, nem se a Apple recebeu 200 no webhook. Esses itens estão em "Antes do dia" e em `docs/roteiro-envio.md`.
2. **Conta de demonstração.** `DEMO_SENHA='...' python -m scripts.criar_conta_demo --email demo@softspend.com.br` imprime o `users.id`.
   - Pôr o id em `ACESSO_LIBERADO_USUARIOS` no `.env` (vários ids separados por vírgula; maiúsculas não importam).
   - Reiniciar: `sudo systemctl restart softspend`. O systemd só lê o `.env` ao iniciar; sem o restart, o id não vale.
3. **Conferidor de novo.** Tem que sair **tudo `OK` e código 0** (`echo $?`). A linha da conta de demonstração mostra `BILLING_ENFORCEMENT=off`: é só informação.
4. **Ponto de comparação.** `curl -s https://softspend.com.br/health` responde OK. Anote o horário: é daqui que se compara o log.
5. **Ligar.** Editar o `.env`: `BILLING_ENFORCEMENT=on`. Depois `sudo systemctl restart softspend` e `sudo systemctl status softspend --no-pager` (tem que estar `active (running)`).
6. **Conferir no iPhone, na hora** (`docs/roteiro-envio.md` passo 19):
   - Conta de demonstração: nova viagem, ler comprovante com IA, exportar e importar fatura funcionam, sem abrir os planos.
   - Conta sem assinatura (crie uma nova): as mesmas quatro ações abrem a tela de planos; ver, editar e lançar gasto à mão continuam livres.
   - Sua conta antiga também fica "sem assinatura" até comprar ou iniciar o teste (decisão em `docs/assinatura.md` §6). Se for assinar com Sandbox, faça agora e veja a faixa "Teste grátis até DD/MM".
7. **Se a conta de demonstração foi bloqueada:** o id não está em `ACESSO_LIBERADO_USUARIOS` ou faltou o restart. Corrija; se não resolver em poucos minutos, volte a `off` (§6.3).

### 6.2 O que olhar no log nas primeiras horas

O log é `/var/log/softspend/app.log`, uma linha JSON por evento (`message`, `status_code`, `path`, `request_id`). Acompanhe com `tail -f /var/log/softspend/app.log`; para contar, `grep -c`.

| Procure | O que significa | O que fazer |
|---|---|---|
| `"message": "subscription_required"` (403) em `/ciclos`, `/gastos/extrair`, `/api/faturas/ler` ou `/ciclos/.../export` | O bloqueio está funcionando. **Esperado** para conta sem assinatura | Se vier da conta de demonstração: o id está errado (§6.1 passo 7) |
| Esse mesmo 403 para alguém que **pagou** | O servidor ainda não registrou a compra (o app envia a transação e o servidor só grava depois de consultar a Apple) | Procurar as linhas abaixo; o `GET /api/assinatura` da pessoa mostra o `status` real |
| `Apple indisponível em /transacoes` | A Apple estava fora; quem pagou fica "confirmando com o servidor…" e o app repete sozinho | Se durar mais de 30 minutos, ver o status da Apple; não desligue por isso |
| `POST /api/assinatura/transacoes sem configuração da Apple` ou `Webhook da Apple sem configuração` | `APPLE_*` ou certificados faltando: ninguém consegue assinar | Voltar a `off` e rodar o conferidor |
| `Transação recusada` (400) ou `Transação de outra conta recusada` (409) | Comprovante inválido, bundle errado ou compra ligada a outro usuário | Um caso isolado é normal; uma sequência indica ambiente errado (Sandbox x produção) |
| `Webhook da Apple falhou ao reconciliar` (500) | Erro interno ao gravar. A Apple repete por dias, então nada se perde, mas é bug | Guardar o `request_id` e a linha com o traceback e chamar o Claude |
| `Webhook da Apple com assinatura inválida` | Certificado raiz faltando ou notificação que não veio da Apple | Conferir `certificados_apple/`; ignorar se for uma vez só |
| `Status da Apple ausente ou não numérico` ou `Status da Apple desconhecido` | A Apple mandou um status fora do padrão; o servidor segue pelas datas (PRs #148 e #150) | Um aviso por evento é normal; muitos seguidos, avisar o Claude |
| `"status_code": 500` ou `Request failed` | Erro do servidor em qualquer rota | Mais de 2 em uma hora: investigar pelo `request_id` |
| `429` | Limite por minuto ou teto diário da IA (`daily_ai_limit`); não é a cobrança | Normal em pico; o app espera sozinho |

No dia seguinte, olhar `/var/log/softspend/assinaturas.log` (o job roda às 07:30 UTC). A linha "Conciliação diária: N linhas, … falhas" deve ter `0 falhas`; saída 2 do job quer dizer "Apple não configurada". O `GET /api/assinatura` da sua conta deve mostrar o `status` esperado (`trial` ou `active`).

### 6.3 Como desligar se der errado

1. Editar o `.env`: `BILLING_ENFORCEMENT=off`.
2. `sudo systemctl restart softspend`. **Precisa reiniciar**: o valor vem do ambiente do processo, e o systemd só relê o `.env` ao iniciar. Leva alguns segundos.
3. Conferir: `curl -s https://softspend.com.br/health` e uma nova viagem em conta sem assinatura (deve passar).

O que isso **não** faz: não apaga nada. As linhas de `assinaturas` ficam, quem já pagou continua com o `status` correto, e o webhook e o `POST /transacoes` nunca dependem do interruptor.

Quem tentou criar uma viagem no meio: ela fica no aparelho como "Assinatura necessária" (pendente, sem perder gastos) e **sobe sozinha** na próxima sincronização depois que o acesso volta, seja por `off` ou por compra.

Para tirar só a conta de demonstração do bloqueio, ou parar de liberá-la: editar `ACESSO_LIBERADO_USUARIOS` e reiniciar.

### 6.4 Observações da revisão (24/11)

- O `conferir_servidor` compara o id liberado sem diferenciar maiúsculas, **igual** ao servidor (`usuarios_liberados` põe tudo em minúsculas), então não dá "OK" para um id que não libera.
- `docs/assinatura.md` §4 e `docs/roteiro-envio.md` passo 18 diziam que voltar a `off` é "instantâneo"; exige o restart (corrigido nos dois).
