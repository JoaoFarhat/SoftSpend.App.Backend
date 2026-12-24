# Arquitetura do servidor

Desenho técnico das regras que atravessam várias rotas. As regras de cada
assunto (assinatura, fatura, data do dia...) ficam nos seus próprios docs.

## 1. Leitura por IA num lugar só

Revisão de 11/12/2026: a regra de cota e assinatura estava espalhada. O
`limite_ia.contar/devolver` ficava dentro de `gasto_controller.py` e
`fatura_controller.py`, cada um com a sua lista de exceções que devolviam a
vaga; uma exceção genérica depois do `contar` gastava a vaga sem leitura.

Agora `services/leitura_ia.py`:

```python
leitura_ia.ler(db, user_id, tipo, entrada)  # tipo: COMPROVANTE ou FATURA
```

1. `assinatura_service.exigir_acesso(db, user_id)` — sem acesso,
   `AssinaturaNecessaria` (403) antes de reservar vaga ou chamar o Claude.
2. `limite_ia.contar(user_id, tipo)` — estourado, 429 `daily_ai_limit`.
3. O leitor do tipo (`ocr_service.extrair_gasto_da_imagem` ou
   `fatura_ia_service.ler_fatura_pdf`) roda dentro de
   `claude_client.acompanhar()`.
4. Sucesso: a vaga fica gasta. **Qualquer** exceção: a vaga volta, a menos
   que o Claude tenha atendido — `ler_json` recebeu resposta (mesmo inútil:
   recusa, JSON inválido, `max_tokens`) ou a API recusou o pedido com um erro
   que não é "sem resposta" (o 400 de arquivo). Atendido, a vaga fica gasta;
   senão daria para contornar o teto.

A decisão "atendeu ou não" é a anotação do `claude_client`, não o tipo da
exceção: assim um erro nosso (bug no pré-processamento, `KeyError`,
`MemoryError`) também devolve a vaga.

O que fica na rota: validar o arquivo (arquivo recusado não gasta vaga),
rasterizar o PDF do recibo, conferir o ciclo da fatura e traduzir as
exceções em HTTP. A dependência `exigir_assinatura` continua nas rotas para
o 403 sair antes da validação do arquivo, como sempre saiu; a conferência
de novo dentro do `ler` garante que nenhum caminho chegue ao Claude sem
assinatura (com `BILLING_ENFORCEMENT` desligado ela nem consulta o banco).

O portão da assinatura é um só, `assinatura_service.exigir_acesso`, usado
pela dependência, pelo `ciclo_service.criar_ciclo` (depois da busca por
`client_id`, `docs/assinatura.md` §3.3) e pelo `leitura_ia`.

Quando o teto diário passar a ser persistente, só o `limite_ia` muda: o
`leitura_ia` é o único que chama `contar` e `devolver`.

## 2. A transação é do caso de uso

Antes, o `get_db` confirmava no fim da requisição e alguns serviços faziam
`db.commit()` no meio (`assinatura_service`, `auth_service`,
`redefinicao_senha_service`). Uma rota que passasse por dois serviços podia
ficar meio gravada: o commit do meio valia, a falha depois desfazia o resto.

Agora (`database.py`):

- **`unidade_de_trabalho(db)`** — commit ao sair, rollback em qualquer
  exceção. Reentrante: um serviço chamado por outro entra na mesma unidade e
  só a de fora confirma. `@transacional` faz o mesmo para uma função de
  serviço inteira.
- Não é `db.begin()`: a sessão já chega com transação aberta (o
  `get_current_user` leu o usuário), e a unidade de fora assume essa
  transação. Ela também tolera um `rollback` interno seguido de nova
  tentativa (o `fatura_service.gravar_fatura` faz isso na corrida), por isso
  a gravação da fatura vem antes de qualquer outra escrita do caso de uso.
- **Casos de uso compostos** ganham função própria em vez de o controller
  encadear serviços: `auth_service.cadastrar_e_entrar` (conta + sessão),
  `fatura_service.importar` (grava + concilia),
  `fatura_service.conciliar_importada`, `apagar_importada_do_usuario` e os
  `*_match_do_usuario` da conciliação.
- **Erro que grava**: o reuso de refresh token revoga todas as sessões e
  responde 401. A revogação é o resultado do caso de uso: a unidade confirma
  e o erro é lançado depois, fora dela.
- **O que sobrevive ao erro do próprio caso de uso** grava em
  `sessao_separada(db)`, explícita: a tentativa do "Esqueci minha senha"
  (contada antes de comparar o código) e a limpeza do código vencido. A
  sessão separada nunca pode esperar uma trava da principal (seria um
  impasse consigo mesma); por isso a principal só lê sem trava até ali, e
  relê a linha do código com `FOR UPDATE` depois de contar.
- **`get_db`** só abre e fecha a sessão, com `expire_on_commit=False` — a
  resposta é montada depois do commit, e sem isso cada objeto devolvido
  seria relido do banco. Se a requisição terminar com escrita fora de
  unidade de trabalho, é defeito: em produção ele loga o erro e ainda grava
  (para não perder o dado de quem usa o app); nos testes
  (`EXIGIR_UNIDADE_DE_TRABALHO`, ligado no `tests/conftest.py`) ele recusa e
  a rota responde 500.
- Preencher relação só para a resposta usa `set_committed_value`
  (`open_finance_repository.fatura_com_transacoes`); atribuir marcaria o
  objeto como alterado.
- Fora do escopo: o job das assinaturas e o background do Pluggy já abrem
  sessão própria e confirmam por item.

Testes: `tests/test_unidade_de_trabalho.py` (aninhamento, `get_db` estrito,
rotas de viagem/fatura/conta com o `get_db` de verdade, caso de uso que
falha no meio, vaga devolvida em qualquer exceção, sem assinatura não
reserva) e `tests/test_redefinicao_senha.py` (a tentativa contada sobrevive
ao erro).

## 3. Exceção temporária da auditoria de dependências

O workflow de auditoria ignora, por ora, somente `CVE-2026-137940` do
Pillow. O defeito fica no `ImageMath`, que o backend não usa — a leitura de
comprovantes usa só `Image`/`ImageOps` para validar, orientar, reduzir e
gerar miniatura. A correção já entrou no repositório do Pillow, mas a versão
corrigida `13.1.0` ainda não foi publicada no PyPI; a previsão upstream é
02/01/2027.

Quando o Pillow `13.1.0` sair, remover o `--ignore-vuln` do workflow e, no
mesmo PR, subir o piso para `Pillow>=13.1`. Qualquer outro aviso do
`pip-audit` continua falhando o job.
