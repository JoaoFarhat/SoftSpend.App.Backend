# SoftSpend

Monorepo com dois projetos:

- `SoftexVamo/` — app iOS em SwiftUI (projeto Xcode `SoftSpend.xcodeproj`, scheme `SoftSpend`).
- `Python/` — API em FastAPI + SQLAlchemy + Alembic.

## Build e verificação

App iOS (o Xcode não está no `xcode-select` ativo, use o caminho completo):

```bash
cd SoftexVamo
/Applications/Xcode.app/Contents/Developer/usr/bin/xcodebuild \
  -project SoftSpend.xcodeproj -scheme SoftSpend \
  -destination 'generic/platform=iOS Simulator' \
  -configuration Debug build CODE_SIGNING_ALLOWED=NO
```

Backend:

```bash
cd Python && python3 -m pip install -r requirements-dev.txt
# REFRESH_TOKEN_SECRET_KEY precisa estar exportada para os testes passarem.
cd Python && SECRET_KEY="..." REFRESH_TOKEN_SECRET_KEY="..." pytest -q
cd Python && SECRET_KEY="..." REFRESH_TOKEN_SECRET_KEY="..." python3 -c "import main; print(len(main.app.routes))"
```

## Arquitetura iOS — SwiftData e offline-first

O app usa **SwiftData** como banco local (`CicloSoftex`, `DiaSoftex`, `GastosDia`, `UserModel`).

- O `ModelContainer` é criado uma vez em `BancoLocal.container`
  (`Models/BancoLocal.swift`) — container único usado pelo app e pelo App
  Intent "Registrar gasto" — com o schema versionado (ver "Schema versionado e
  quarentena" abaixo) e registrado via `.modelContainer(_:)`. O erro cosmético
  `Failed to create file; code = 2` do Core Data na primeira execução é
  esperado — o recovery automático cria o diretório e abre o store com
  sucesso.
- O `ModelContext` é acessado pelas views via `@Environment(\.modelContext)` e
  repassado para os ViewModels.
- Toda ação de escrita (criar, editar, excluir) altera o SwiftData primeiro e
  sincroniza com o backend em segundo plano.
- Cada model tem `syncStatus` (`pending`, `syncing`, `synced`, `failed`),
  `syncError`, `tentativas` e `proximaTentativaEm` para backoff.
- Deduplicação é feita pelo `clientId`, gerado no app e enviado nas requisições.

### Schema versionado e quarentena do banco local

Spec completa: `docs/migracao-banco-local-ios.md`.

- `Models/SoftSpendSchema.swift` define `SoftSpendSchemaV1` (1.0.0),
  `SoftSpendSchemaV2` (2.0.0) e `SoftSpendMigrationPlan` (`schemas = [V1, V2]`,
  um stage `.lightweight` V1 → V2), todos `nonisolated`. O `BancoLocal` abre
  com o V2.
- O V1 está **congelado** em 7 classes aninhadas (só propriedades armazenadas,
  nome de entidade curto, igual ao do banco). Não mexer nelas.
- O V2 aponta para as classes vivas e acrescenta a moeda:
  `CicloSoftex.moeda` (`"BRL"`) e `GastosDia.moedaOriginal`/`valorOriginal`/
  `cotacao` (opcionais). **Qualquer mudança em um `@Model` exige, antes,
  congelar o V2** em cópias aninhadas e criar o V3 (seção 5 da spec).
  Testes em `SoftSpendTests/MigracaoV2Tests.swift`.
- O store continua com o nome `"softspend"` e o arquivo `softspend_v1.sqlite`
  (renomear deixaria os dados atuais órfãos).
- Não existe mais fallback destrutivo. Se o container não abrir, o erro é logado
  completo (com `userInfo`) e `.sqlite`, `-wal` e `-shm` são **movidos** para
  `Application Support/softspend-backup-<yyyyMMdd-HHmmss>/`; depois um banco
  novo é criado. Nunca `removeItem`. Abertura normal não loga "backup" nem
  "quarentena".
- **Exceção à quarentena — falta de espaço no iPhone**: se o erro for
  `NSCocoaErrorDomain` 640 (`NSFileWriteOutOfSpaceError`),
  `NSSQLiteErrorDomain` 13 (`SQLITE_FULL`) ou `NSPOSIXErrorDomain` 28
  (`ENOSPC`), também via `NSUnderlyingErrorKey` — ver
  `BancoLocal.acaoAposFalhaDeAbertura` — **nenhum arquivo é movido**. O app
  abre um `ModelContainer` só em memória (`BancoLocal.semEspacoNoDisco`,
  nada é gravado) e uma faixa fixa no topo do `SoftexVamoApp.raiz` avisa
  "Sem espaço no iPhone; libere espaço e abra de novo"
  (`BancoLocal.avisoSemEspaco`). Reabrindo com espaço, o banco real volta
  com o que ainda não tinha subido. Testes em
  `SoftSpendTests/FaltaDeEspacoBancoTests.swift`.
- Nesse modo, a gravação é recusada em todas as entradas: o atalho do
  Apple Pay (`RegistrarGastoIntent.respostaSemEspaco`), o "Lançar" da fila
  de compras (`RegistroApplePay.lancar`, `ErroRegistro.semEspaco`) e as
  escritas manuais do `CiclosViewModel` (`createNewCiclo`, `editCiclo`,
  `createNewGasto`, `editGasto`, `anexarComprovante`; apagar gasto, viagem
  ou nota fica de fora — no pior caso o item reaparece, nada se perde).
  As manuais só recusam quando também não há internet — com
  internet o envio sobe o item e ele não se perde — e lançam
  `ErroSemEspaco` antes de mexer no `modelContext`; a tela mostra o
  `localizedDescription` sem fechar o formulário. O `semEspaco` entra pelo
  `init` do ViewModel, como o `estaConectado`. Testes em
  `SoftSpendTests/SemEspacoSemInternetTests.swift`.

### Isolamento de actor (Swift 6 / `SWIFT_DEFAULT_ACTOR_ISOLATION = MainActor`)

O projeto usa `SWIFT_DEFAULT_ACTOR_ISOLATION = MainActor`, que faz todo tipo
não-anotado ser implicitamente `@MainActor`. Como a sincronização roda em um
`actor` próprio (`SyncActor`), os modelos e o protocolo `Syncavel` precisam ser
**explicitamente `nonisolated`** para serem acessíveis de dentro do `SyncActor`:

```swift
@Model
nonisolated final class CicloSoftex { ... }

nonisolated protocol Syncavel: AnyObject { ... }
nonisolated extension CicloSoftex: Syncavel {}
```

`ComprovanteCrypto` também é `nonisolated` porque é acessado de propriedades
`@Transient` do `GastosDia` (que é `nonisolated`).

`NetworkManager` e `APIConfig` são `Sendable` com membros `nonisolated` para
que as chamadas de rede feitas a partir do `SyncActor` (background) não façam
hop para o MainActor e bloqueiem a UI. Sem isso, todo `await
NetworkManager.shared.postCiclo(...)` executado pelo `SyncActor` era
serializado no MainActor, congelando a UI durante a sincronização.

**`NetworkManager` testável**: o `init(session:uploadSession:tokens:aoDeslogar:)`
recebe as duas `URLSession`, o `CofreDeTokens` (protocolo `nonisolated` +
`Sendable` que lê/grava/apaga access e refresh token; o padrão
`CofreDeTokensKeychain` delega para o `KeychainManager`) e a closure
`aoDeslogar` (padrão: `AuthService.shared.logout(revogandoNoServidor: false)`
num `Task` no MainActor). O `TokenRefresher` usa esse cofre e o próprio
`NetworkManager` (recebido no `refresh(atravesDe:)`, não no `init`, porque o
refresher nasce junto com o manager). `shared` segue com os padrões de sempre.
O `execute` está coberto em `SoftSpendTests/NetworkManagerExecuteTests.swift`:
`URLSession` de `URLProtocol` falso (`URLProtocolDeTeste`, estado estático —
suíte `.serialized`) + cofre em memória (`CofreEmMemoria`), incluindo o 404
sem `request_id` que vira `requestId "-"` (o que protege o descarte por 404,
ver T4 abaixo). O `DELETE /auth/conta` vai pela `uploadSession` (90 s), não
pelos 8 s comuns — o pedido sai com `timeoutInterval` 90.

### Componentes

- `CiclosViewModel` — operações de ciclo/dia/gasto com persistência local.
  As leituras das listas (`fetchCicloResumo`, `fetchDias`) passam pelo
  protocolo injetável `ListasAPI` (`Network/ListasAPI.swift`, `nonisolated`),
  recebido no `init(api:)` com padrão `NetworkManager.shared` — como o
  `SyncAPI` do `SyncActor`. Nos testes, `SoftSpendTests/FakeListasAPI.swift`
  devolve as páginas configuradas e grava o `antes_de` de cada chamada
  (o cursor da lista de viagens é testado em `ExclusaoNoServidorTests`).
  A conectividade também é injetável (`init(estaConectado:)`, padrão
  `{ NetworkMonitor.shared.isConnected }`), para os testes não caírem no
  ramo offline quando o CI roda sem rede. Os dias da viagem aberta são
  pedidos com `limit` 100 (`diasLimit`, teto do `GET /ciclos/{id}/dias`):
  viagem de até 100 dias sobe em uma leitura só, sem a janela em que um
  dia apagado em outro aparelho entre páginas era tirado daqui pela
  limpeza (T5).
- `SyncManager` — sincronização sob demanda com backoff exponencial.

### Relacionamentos SwiftData

- `CicloSoftex.dias` → `@Relationship(deleteRule: .cascade, inverse: \DiaSoftex.ciclo)`
- `DiaSoftex.gastos` → `@Relationship(deleteRule: .cascade, inverse: \GastosDia.dia)`
- `GastosDia.diaId` é `@Transient` e deriva de `dia?.backendId` — **não é
  persistido**, eliminando a denormalização. O `syncGastos` resolve o `diaId`
  via relação `gasto.dia?.backendId`.
- Propriedades computadas (`syncStatus`, `comprovanteData`, `temComprovante`,
  `diaId`) são marcadas `@Transient` para não serem persistidas pelo SwiftData.

### Fluxo de sync

1. A operação atualiza o model local e marca `syncStatus = .pending`.
2. A UI reflete a mudança imediatamente.
3. Uma `Task` em background envia a requisição.
4. Em caso de sucesso, preenche `backendId`, `clientId` retornado e `syncStatus = .synced`.
5. Em caso de falha, `syncStatus = .failed`, mensagem em `syncError` e `proximaTentativaEm` calculado por backoff.
6. O `SyncManager` (chamado no `onAppear` do `MainView`) retenta itens pendentes/falhados que já podem ser sincronizados.

### SyncManager e SyncActor

O `SyncManager` é `@MainActor` apenas para publicar `isSyncing` e
`pendentesRestantes` na UI. O trabalho pesado roda no `SyncActor`, um
`@ModelActor` (background) com seu próprio `ModelContext`:

```
SyncManager (@MainActor, ObservableObject)
  └─ configure(container:) → SyncActor (@ModelActor, background)
       └─ sync(agora:) → até 5 passadas
            ├─ syncCiclos    (cria/edita ciclos)
            ├─ syncDias      (cria dias em lote por viagem, reconcilia saldo)
            ├─ syncGastos    (cria/edita gastos, respeita dependência dia)
            ├─ syncComprovantes (upload/delete de comprovantes)
            └─ syncDeletions (delete em cascata: gasto → dia → ciclo)
```

**Cascata automática**: O usuário pode criar ciclo → dias → gastos totalmente
offline (todos com `backendId == nil`). Quando a conexão restabelece, o loop de
passadas destrava cada etapa na mesma invocação de `sync()`:

1. `syncCiclos` sobe o ciclo → ciclo recebe `backendId`.
2. `syncDias` vê `dia.ciclo?.backendId` → sobe os dias → dias recebem `backendId`.
3. `syncGastos` vê `gasto.dia?.backendId` → sobe os gastos → gastos recebem `backendId`.
4. `syncComprovantes` vê `gasto.backendId` → sobe os comprovantes.

**Rede injetável (testes)**: o `SyncActor` não chama `NetworkManager.shared`
direto; usa o protocolo `SyncAPI` (`Network/SyncAPI.swift`, `nonisolated`),
recebido no `init(modelContainer:api:)` com padrão `NetworkManager.shared`. Por
isso a conformidade com `ModelActor` é escrita à mão (o `@ModelActor` não
deixa acrescentar parâmetro ao `init`). Nos testes, `SoftSpendTests/FakeSyncAPI.swift`
é um servidor em memória que pode segurar a resposta (`segurar` → `Portao`) e
falhar sob comando (`falhar`); ver `SyncActorTests.swift`.

A conectividade do `SyncManager` também é injetável
(`init(estaConectado:)`, padrão `{ NetworkMonitor.shared.isConnected }`),
como no `CiclosViewModel`. Sem conexão, `sync()` não roda nenhuma etapa nem
chama a API, mas publica `pendentesRestantes = await syncActor.pendentes(userId:)`
antes de sair — a faixa "N alterações aguardando envio" do `MainView` aparece
(e cresce) mesmo offline; `userId` vazio publica 0. `SyncActor.pendentes` só
expõe o `contarPendentes` que o `sync` já usa. Testes em
`SoftSpendTests/SyncManagerPedidoTests.swift`.

**Troca de conta no meio do envio**: o `NetworkManager` lê o token a cada
pedido, então um `sync` de A que seguisse depois de A sair e B entrar mandaria
os dados de A com o login de B (viagem de A criada na conta de B; 404 de B
descartando gasto de A). O `SyncActor` recebe no
`init(modelContainer:api:crypto:usuarioAtual:)` a consulta do usuário logado;
o `SyncManager.configure` passa `SyncActor.usuarioLogado`
(`AuthService.shared.currentUser?.id` no MainActor). O padrão `nil` não
confere nada (é o que os testes antigos usam). `mesmoUsuario()` roda
**antes** de cada chamada à `api` (todas as etapas, `recuperarBackendId`,
upload/DELETE de comprovante) e **depois** de cada `await` dela, com sucesso ou
erro: se o usuário não é mais o `userId` do `sync`, liga
`usuarioTrocouNesteSync` (zerado no começo do `sync`). Daí em diante nenhuma etapa
chama a API (`deveParar`, junto com o `limiteAtingidoNesteSync` e o
`tokenIndisponivelNesteSync` do iPhone trancado), as passadas
restantes não rodam e a resposta em voo é ignorada — nada é marcado (sem
`marcarFalha`, sem sucesso, sem descarte). O item fica como estava e sobe
quando A entrar de novo. O `SyncManager.sync` relê o usuário no começo de cada
volta do `repeat` (sai do laço sem ninguém logado) e só publica
`pendentesRestantes` da conta que está logada. Testes em
`SoftSpendTests/TrocaDeContaSyncTests.swift` (`UsuarioFalso`).

A mesma regra vale **dentro** da chamada, no `NetworkManager`: um pedido de
uma conta nunca é reenviado com o login de outra nem derruba o login dela.

- O `execute` guarda o token do `Authorization` enviado. No 401, compara com
  o access token do cofre (`decidirApos401`): igual → renova e reenvia como
  antes; diferente com o mesmo `sub` no JWT (`subDoJWT` lê só o payload
  base64url, sem conferir assinatura) → reenvia uma vez com o token atual,
  sem renovar; outro `sub`, ilegível ou sem token → `APIError.sessaoTrocada`
  ("Sua conta mudou durante o envio. Tente de novo."), sem renovar, sem
  reenviar e sem deslogar.
- O `TokenRefresher` recebe do `execute` o refresh token da sessão (lido
  junto com o access) e só grava a resposta se o cofre ainda tem esse
  refresh token; senão lança `.sessaoTrocada` sem gravar. Falha com o cofre
  trocado também vira `.sessaoTrocada`. Pedido de outra sessão não pega
  carona na renovação em voo (`.sessaoTrocada`).
- Grava o refresh token **antes** do access: app fechado entre as duas
  gravações deixaria o refresh antigo, já trocado, e reenviá-lo depois de
  1 minuto é reuso (derruba todas as sessões).
- `deveDeslogarAposFalhaDeRefresh(.sessaoTrocada)` é `false`. Nenhum caminho
  desloga se o refresh token do cofre não é mais o da sessão que falhou —
  nem o 401 do reenvio (`refreshDaSessao`; com o cofre trocado, lança
  `.sessaoTrocada`).
- Testes em `SoftSpendTests/SessaoTrocadaRedeTests.swift` (JWTs falsos com
  `sub` "A"/"B", `URLProtocol` e cofre próprios do arquivo).

Cada stage só processa itens cujo pai já tem `backendId`. Itens órfãos aguardam
na fila (`continue`) para a próxima passada.

**Dias em lote**: `syncDias` agrupa os dias pendentes por `ciclo.backendId` e
chama `postDiasLote` uma vez por viagem, em partes de
`SyncActor.maxDiasPorLote` (60) — antes cada dia era um pedido, e uma viagem de
30 dias criada sem internet subia em 30 pedidos seguidos. Cada dia da resposta
casa pelo `client_id` (não pela posição) e segue o mesmo caminho de antes
(`FotoDia`, `saldoEnviado`, mudança durante o envio); o dia que não volta na
resposta recebe `marcarFalha` sozinho ("Falha ao sincronizar dia"). 404
descarta os dias do lote; 429 marca o lote aguardando o limite e para o sync.
Testes em `SoftSpendTests/DiasEmLoteTests.swift`.

**Data do dia (`data_local`, spec `docs/data-do-dia.md`)**: o dia da viagem é
uma data de calendário, não o instante. `DiaLoteRequest.dataLocal` sai dos
componentes `ano/mês/dia` de `dia.data` no `Calendar.current` do aparelho
(`DiaDoCalendario.texto`, em `Services/DiaDoCalendario.swift`), e o servidor a
grava em `dias.data_dia` (lê-la em UTC errava um dia em todo fuso a leste de
Greenwich). Na resposta, `DiaSoftexResponse.dataLocal` (opcional — servidor
antigo não devolve) reconstrói `DiaSoftex.data` como o início daquele dia no
fuso do aparelho (`DiaDoCalendario.inicioDoDia`), então dois aparelhos em
fusos diferentes concordam sobre qual é o dia. No `enviarDiasEmLote`, a data
da resposta só substitui a local se o usuário não a mexeu durante o envio
(`atual.data == envio.foto.data`); quando difere, a foto marca mudança e a
passada seguinte converge. O `calendario` entra por parâmetro no helper e no
`init(from:)` para os testes não dependerem do fuso do CI. Sem `@Model`
alterado — o `Date` do `DiaSoftex` continua, sem V2 do `SoftSpendSchemaV1`.
Testes em `SoftSpendTests/DiaDoCalendarioTests.swift`.

**Backoff exponencial**: base 60s, teto 3600s (1h). `marcarFalha` incrementa
`tentativas` e seta `proximaTentativaEm`. `deveTentar` só retorna `true` se
`proximaTentativaEm <= agora`. Exceção: `429` do limite por minuto
(`isLimitePorMinuto`; o `429` `daily_ai_limit`, do teto diário de IA, segue
como falha) não é falha — `marcarAguardandoLimite` deixa `.pending`, sem
contar tentativa e com `syncError = nil`, e `proximaTentativaEm = agora + 60
s`. O primeiro 429 também liga `limiteAtingidoNesteSync` (zerado no começo de
`sync`): todas as etapas param de chamar a API e as passadas restantes não
rodam, mesmo com `forcar: true`. Testes em
`SoftSpendTests/LimitePorMinutoTests.swift`.

**Token trancado (iPhone bloqueado no meio do envio)**: os tokens ficam no
Keychain com `WhenUnlockedThisDeviceOnly`. Além do `lerAccessToken`/
`lerRefreshToken` (`String?`), o `CofreDeTokens` tem `buscarAccessToken`/
`buscarRefreshToken`, que devolvem `ResultadoLeituraToken`
(`Network/KeychainManager.swift`), no mesmo contrato do `ArmazemDeChave`:
`.achou`, `.naoExiste` (`errSecItemNotFound` ou bytes que não viram texto),
`.indisponivel(OSStatus)` (só os status que esperam o desbloqueio — a tabela
é `statusEsperaDesbloqueio`) e `.ilegivel(OSStatus)` (os demais, que o
desbloqueio não resolve). O padrão da extensão converte o `String?`
(`nil` = `.naoExiste`), então cofre de teste antigo não muda; o
`CofreDeTokensKeychain` lê o status de verdade e rebaixa `.indisponivel`
para `.ilegivel` quando o iPhone está claramente destrancado (closure
injetável `iPhoneProvavelmenteTrancado`).

**Keychain recusando gravação e leitura ilegível** (`docs/keychain-login.md`):
a gravação de token devolve `ResultadoGravacaoToken` (`.gravou`/
`.recusou(OSStatus)`). Na renovação, a recusa guarda o par novo num
`ParDeTokensPendente` em memória no `NetworkManager` — o pedido segue com o
token novo, as leituras olham o pendente antes do Keychain e a gravação é
retentada no começo de cada pedido, na volta ao primeiro plano e antes de
uma nova renovação (`gravarParRenovado` e `tentarGravarParPendente`, sob a
mesma trava `gravacaoDoPar`); renovação que grava os dois descarta o
pendente velho (senão o refresh dele, já trocado, voltaria por cima do novo:
reuso); logout/troca/`deleteAccount` o descartam — e a revogação
do logout lê o refresh do pendente (o atual) antes de descartar, nunca o
antigo já trocado do Keychain. Na entrada (`saveUser`), a recusa fecha o
acesso: apaga o que gravou, revoga a sessão nova em segundo plano e mostra a
mensagem própria. `.ilegivel` na leitura lança `APIError.loginIlegivel` e
chama `logoutPorLoginIlegivel` (logout local sem revogar + mensagem na tela
de entrada) uma vez só. Testes em `SoftSpendTests/FalhaDoKeychainLoginTests.swift`.

- Access token `.indisponivel`: o `makeRequest` (agora `throws`) lança
  `APIError.chaveIndisponivel` ("Desbloqueie o iPhone para continuar.") e o
  pedido não sai — sem rede, sem 401, sem logout. `.naoExiste` segue como
  antes (pedido sem token → 401 → refresh → logout).
- No 401: access ou refresh `.indisponivel` lança `.chaveIndisponivel` antes
  do `decidirApos401` e sem chamar `/auth/refresh`. No 401 do reenvio, o mesmo
  antes de comparar a sessão. Dentro do `TokenRefresher`, a conferência de
  sessão depois da rede (`conferirMesmaSessao`) lança `.chaveIndisponivel` se o
  cofre trancou no meio. O `deslogar` só roda se o `buscarRefreshToken` ainda
  é igual ao da sessão (`.indisponivel` nunca é).
  `deveDeslogarAposFalhaDeRefresh` devolve `false` para `.chaveIndisponivel`.
- Gravar token é `SecItemUpdate`; `SecItemAdd` só quando o update dá
  `errSecItemNotFound`. Nunca apagar antes de gravar (o add pode falhar com o
  iPhone trancado e o token sumia).
- No `SyncActor`, `.chaveIndisponivel` em qualquer etapa (inclusive
  `recuperarBackendId` e comprovantes) segue o caminho do 429 por minuto pelo
  mesmo `deveEsperarSemFalhar`: `marcarAguardandoLimite` (`.pending`, sem
  tentativa, sem `syncError`, `proximaTentativaEm = agora + 60 s`) e liga
  `tokenIndisponivelNesteSync` (zerado no começo do `sync`, entra no
  `deveParar`): nenhuma outra chamada à API e as passadas restantes não rodam.
- `AuthService.checkAuthentication` continua só lendo: sem token legível não
  entra, nunca apaga.

Testes em `SoftSpendTests/TokenComIPhoneTrancadoTests.swift`
(`CofreDeTokensFalso`; `ProtocoloFalso`, `URLProtocol` próprio do arquivo com
estado estático, por isso a suíte é `.serialized`).

**Logging**: `SyncActor` usa `os.Logger` (subsystem `br.com.softspend`,
category `SyncActor`) para logar falhas de save.
O helper `salvar(_:etapa:)` substitui `try? modelContext.save()` — erros de
save aparecem no Console.app em vez de serem silenciados.

**Mudança durante o envio (T2)**: o `SyncActor` não usa o próprio
`modelContext`. Cada etapa lista os itens num `ModelContext(modelContainer)`
novo, tira uma foto (`FotoCiclo`, `FotoDia`, `FotoGasto`) dos campos enviados e,
depois do `await`, `gravar(...)` relê o item (por `id`) em outro contexto novo:
grava sempre o que o servidor devolveu (`backendId`, URL), mas só chama
`marcarSucesso` se a releitura bate com a foto. Se o usuário mudou o item no
meio, `marcarMudancaDuranteEnvio` deixa `.pending` sem backoff e o `sync` roda
mais uma passada. Uma nota anexada durante o upload não é apagada. Testes em
`SoftSpendTests/MudancaDuranteEnvioTests.swift`.

**Delete em cascata e centralizado**: Em `syncDeletions`, filho apagado
(`deletadoEm`) debaixo de pai também apagado não manda `DELETE` próprio — o
servidor já o remove em cascata (`dia_service.remover_dia` apaga os gastos do
dia; o `DELETE` do ciclo remove tudo). Gasto cujo dia (ou cuja viagem) tem
`deletadoEm`, e dia cuja viagem tem `deletadoEm`, esperam o `DELETE` do pai:
quando ele dá certo ou volta 404 da API (ou o pai nunca existiu lá), os filhos
marcados concluem junto (`marcarSucesso`, no encerramento da etapa); se o
`DELETE` do pai falha, ficam como estão e saem junto na próxima vez. Sem a
cascata, encurtar uma viagem com 100 gastos nos dias removidos fazia mais de
100 pedidos e esbarrava no limite por minuto (429). Em sucesso ou 404 da API,
o item fica `.synced` com `deletadoEm` e sai do aparelho no
`limparDadosMortos` (7 dias). Em falha real, `marcarFalha` + `continue`.
Testes em `SoftSpendTests/ApagarEmCascataTests.swift`.

**Descarte por 404 (T4, decisão de 12/11)**: 404 no POST/PUT de `syncGastos`
ou no POST de `syncDias` (o pai ou o item foi apagado em outro aparelho)
descarta o item no aparelho, sem nenhuma requisição a mais — mas só o 404
**vindo da API**: `isNotFoundError` exige `APIError.serverError` com status
404 **e `requestId != "-"`**. Os "não encontrado" da API saem pelo handler de
`middlewares.py` (`build_error_response`), sempre com `request_id` no corpo;
o 404 de rota inexistente do FastAPI vem só com `{"detail": "Not Found"}` e o
`NetworkManager.execute` monta `serverError` com `requestId "-"`. Esse 404 sem
`request_id` (deploy quebrado, app novo contra servidor velho) não prova que
o item sumiu: segue a falha comum (`marcarFalha`, backoff), sem descarte e sem
apagar no `syncDeletions`. `descartarGasto`/
`descartarDia` releem por `id` num contexto novo (via `gravar`): o gasto sai
do `dia.ciclo.gasto_total` e é apagado; o dia tira do total os gastos vivos
dele (`deletadoEm == nil`) e é apagado (a cascata leva os gastos). Versões
anteriores guardavam esses itens com `syncError = SyncActor.erroApagadoEmOutroAparelho`;
o começo de `sync(agora:)` os descarta do mesmo jeito
(`descartarAntigosApagadosEmOutroAparelho`, gastos antes dos dias). A
constante existe só para isso (e para `EstadoEnvio`/`podeTerSidoCriadoNoServidor`
tratarem esses itens antigos até o descarte). Testes em
`SoftSpendTests/FalhaFinal404Tests.swift`.

**Apagar sem `backendId` (T7)**: item apagado sem `backendId`, mas com
`podeTerSidoCriadoNoServidor` (`tentativas > 0`, `.failed` ou `syncError`, exceto
a falha final do T4), pode existir no servidor (resposta do POST perdida). O
`deleteCiclo` o marca com `deletadoEm` em vez de apagar só no aparelho, e o
`syncDeletions` repete o POST com o mesmo `client_id` só para obter o id e mandar
o `DELETE`. Nunca enviado: nenhuma requisição. Testes em
`SoftSpendTests/ApagarSemBackendIdTests.swift` (`FakeSyncAPI.perderResposta`).

**Viagem nova sem assinatura (I2a, `docs/assinatura.md` §3.4)**: `403` com
`error == "subscription_required"` no `POST` de ciclo (`APIError.assinaturaNecessaria`,
lido no erro tipado) chama `marcarAguardandoAssinatura`: `.pending`,
`tentativas` inalterado, `proximaTentativaEm = nil`,
`syncError = SyncActor.erroAssinaturaNecessaria`, sem `mudouDuranteEnvio`, sem
descarte e sem logout (`deveRenovarToken` só aceita `401`). A viagem não é
reenviada nas outras passadas do mesmo `sync` (`aguardandoAssinaturaNesteSync`);
dias e gastos esperam o `backendId` e sobem juntos no `sync(forcar: true)` da
compra. Outro `403` segue para `marcarFalha`. Com o servidor corrigido (AS2), o
403 garante que o `client_id` não está lá: o marcador sai de
`podeTerSidoCriadoNoServidor` e `classificar` devolve `.naoExiste` (apagar a
viagem bloqueada não faz requisição). Na tela, `EstadoEnvio.aguardandoAssinatura`
("Assinatura necessária", cadeado, sem cor de falha). Testes em
`SoftSpendTests/AssinaturaSyncTests.swift`.

**Comprovantes**: `syncComprovantes` filtra por `syncStatusRaw != synced` no
predicado. Chama `marcarFalha` em falha (backoff) e `marcarSucesso` apenas se
`temComprovantePendente` é falso (`comprovanteParaRemover` ou qualquer nota
guardada contam como pendente, abra ela ou não; olhar o campo cifrado basta). `syncGastos` também só marca `.synced` se não
há comprovante pendente — o gasto permanece `.pending` até o comprovante ser
processado. Nota guardada que a chave atual não abre (`sincronizarComprovante`,
ramo sem bytes legíveis): `syncError = SyncActor.erroNotaNaoAbre` +
`marcarFalha` — a tela mostra o motivo e o backoff impede insistir a cada
passada, com os bytes preservados. A saída é o "Descartar nota" do
`DetalheGastoView` (mostrado quando `comprovanteDataCriptografado != nil`, a
nota não abre e a chave **não** está só indisponível): chama
`removerComprovante`, que limpa os bytes e sobe a remoção — o gasto destrava
na passada seguinte. Testes em `SoftSpendTests/DescartarNotaIlegivelTests.swift`.

**Chave indisponível ≠ nota que não abre**: o `SyncActor` recebe o crypto no
`init(modelContainer:api:crypto:)` (padrão `ComprovanteCrypto.shared`) e lê a
nota por `GastosDia.lerComprovante(crypto:)`. Ordem dos ramos de
`sincronizarComprovante` (não reordenar):

1. nota que abre: upload;
2. `comprovanteParaRemover`: DELETE — não precisa dos bytes nem da chave, sobe
   mesmo com o iPhone trancado;
3. `keyNotAvailable` (Keychain `WhenUnlockedThisDeviceOnly` com o iPhone
   trancado, típico do sync em segundo plano): `marcarAguardandoDesbloqueio` —
   `.pending`, sem contar tentativa, sem `syncError`,
   `proximaTentativaEm = agora + 60 s`, bytes intactos. Nunca `.synced` nem
   `erroNotaNaoAbre`;
4. `invalidKeySize` (chave guardada com tamanho errado, não volta sozinha):
   lança, e o `syncComprovantes` faz `marcarFalha` com o motivo;
5. bytes que a chave atual não abre: `erroNotaNaoAbre` + `marcarFalha`.

O `DetalheGastoView` separa do mesmo jeito: com `keyNotAvailable` não mostra
"não abre" nem "Descartar nota". Testes em `SoftSpendTests/ChaveInacessivelTests.swift`
(espera, desbloqueio e a remoção com bytes guardados e a chave fora) e
`ChaveIndisponivelSyncTests.swift` (gasto já enviado e chave inválida), com
`ArmazemDeChaveFalso`.

**Exclusão vinda do servidor (T5)**: no `CiclosViewModel`, com a lista completa
de dias (`listaCompleta`), `removerSumidos` apaga gasto `.synced` com `backendId`
que não veio em nenhum dia da lista e dia ausente cujos gastos todos saíram. Com
a lista de ciclos lida até a última página sem buraco (`LeituraDeCiclos`), sai o
ciclo `.synced` ausente sem nenhuma alteração local na viagem. Candidatos são
tirados antes da busca; nada `pending`/`failed`/`deletadoEm` sai. Testes em
`SoftSpendTests/ExclusaoNoServidorTests.swift`.

**Total da viagem**: a regra de alteração local mora em `CicloSoftex`
(`nonisolated`): `temAlteracaoLocal(_:deletadoEm:)`, `alteracoesNaoEnviadas`
(quantos dias/gastos têm alteração não enviada — a mesma conta do
`.pendencias(n)` do `exportarCiclo`) e `temAlteracaoNaViagem`
(`alteracoesNaoEnviadas > 0`). O `gasto_total` do servidor só
entra por `receberGastoTotalDoServidor(_:)`, que o ignora quando
`temAlteracaoNaViagem` — vale na leitura da lista (`salvarOuAtualizarCicloLocal`)
e na resposta do `PUT` da viagem (`sincronizarEdicaoCiclo`); o `POST` nunca
copia. Testes em `SoftSpendTests/TotalDaViagemTests.swift`.

### ComprovanteCrypto

`GastosDia.comprovanteData` é uma propriedade `@Transient` de só leitura que
decripta sob demanda usando `ComprovanteCrypto` (CryptoKit AES-GCM). Os bytes
criptografados ficam em `comprovanteDataCriptografado`. A chave simétrica de
256 bits é armazenada no Keychain com
`kSecAttrAccessibleWhenUnlockedThisDeviceOnly`.

A escrita passa por métodos, não por setter: `gravarComprovante(_:)` lança
`ComprovanteCryptoError` quando a chave não está acessível (quem chama avisa a
tela — o setter antigo apagava a nota guardada e só logava) e
`removerComprovante()` limpa o campo sem passar pela cifra.

`ComprovanteCrypto` é `nonisolated` porque é acessado de `GastosDia` (que é
`nonisolated`).

**A chave nunca é trocada por erro passageiro.** O acesso ao Keychain fica atrás
do protocolo `ArmazemDeChave` (`nonisolated`, `Sendable`): `buscar()` devolve
`.achou(Data)`, `.naoExiste` (`errSecItemNotFound`) ou `.indisponivel(OSStatus)`
(qualquer outro status, ex. `errSecInteractionNotAllowed` com o iPhone trancado),
e `adicionar(_:)` só faz `SecItemAdd`. `ComprovanteCrypto.init(armazem:)`;
`shared` usa `ArmazemDeChaveKeychain`.

- Chave nova só em `.naoExiste`. `.indisponivel` lança `keyNotAvailable` —
  criar outra deixaria todas as notas guardadas ilegíveis para sempre.
- Nunca `SecItemDelete`. `errSecDuplicateItem` no add (outra chamada criou
  antes) relê e usa a chave que está lá.
- `GastosDia.lerComprovante(crypto:)` lança só erro de chave
  (`keyNotAvailable`/`invalidKeySize`) e devolve `nil` (com log) quando os bytes
  não abrem com a chave atual. O getter `comprovanteData` continua devolvendo
  `nil` nos dois casos.
- O `concluirGasto` decide pelo campo cifrado
  (`comprovanteDataCriptografado != nil || comprovanteParaRemover` segura o
  gasto), sem decifrar.
- Testes em `SoftSpendTests/ComprovanteCryptoTests.swift`, com
  `ArmazemDeChaveFalso` (em memória; `indisponivel` simula o iPhone trancado).

### Apple Pay (atalho "Registrar gasto")

Spec: `docs/cartao-sem-open-finance.md` §1 (partes A e B implementadas).

- `Intents/RegistrarGastoIntent.swift` — App Intent com
  `openAppWhenRun = false`; roda `@MainActor` no `mainContext` do
  `BancoLocal.container` (o mesmo do app) e só chama a regra. Responde com um
  `IntentDialog` curto que o Atalhos mostra como confirmação.
- `Intents/SoftSpendAtalhos.swift` — `AppShortcutsProvider` com frases em
  português contendo `\(.applicationName)` (exigência da Apple).
- `Services/RegistroApplePay.swift` — regra pura (recebe `ModelContext`,
  `userId`, `agora`, `calendario`, fila, cartoes): filtro por cartão
  (`CartoesApplePay.registrarChegada` — todo nome que chega entra na lista,
  desligado devolve `.ignoradoCartaoDesligado` antes de gravar ou ir para a
  fila), parse do valor (`ValorDaCompra`), categoria por
  `InterpretadorComprovante.inferirCategoria`, dia de hoje da viagem aberta
  (em sobreposição, a que começou primeiro), duplicata em janela
  deslizante de 60 s (mesmo valor + estabelecimento normalizado, em gasto
  vivo **ou** item da fila). Sem viagem/dia de hoje, vai para a fila.
- `Services/UsuarioSalvo.swift` — `userId` lido do `user_data` do
  `UserDefaults` **sem Keychain**: a ação pode rodar com o iPhone trancado e o
  token é `WhenUnlockedThisDeviceOnly`. Sem `user_data`, recusa
  `.semUsuario`. Se o app acordou travado, o `AuthService` nasce sem token; o
  `SoftexVamoApp` repete `checkAuthentication()` quando a cena fica `.active`
  com `isAuthenticated == false` (só lê, nunca apaga).
- `Services/ComprasAguardandoViagem.swift` — fila "sem viagem" em JSON
  (`Application Support/compras-apple-pay.json`, escrita atômica, teto de 50
  por usuário, fora do SwiftData de propósito: nenhum `@Model` novo, sem V2).
  Ler+regravar é serializado por `NSLock`; arquivo corrompido vai para
  `.corrompido-<data>-<uuid>` (`QuarentenaArquivo`, nome único mesmo no
  mesmo segundo; a poda deixa só as 5 cópias mais novas) em vez de ser
  sobrescrito — e se o move falhar, lança para não gravar por cima. Arquivo
  que existe mas não lê (permissão, I/O) também lança: ler como vazio
  deixaria a próxima gravação apagar os itens de todos. `adicionar`
  **lança** quando a leitura ou a gravação falha (o `registrar` propaga e
  a ação responde "lance no app"), enquanto `remover` só loga e deixa o
  item.
- `Services/CartoesApplePay.swift` — cartões que já chegaram pela ação, em
  JSON (`Application Support/cartoes-apple-pay.json`, por usuário, mesmas
  regras de arquivo da fila: fora do SwiftData, escrita atômica, `NSLock`,
  corrompido para quarentena). O nome é o `cartao` do intent aparado; sem
  nome vira `"Cartão sem nome"` (`nomePadrao`). `registrarChegada` cria o
  cartão **ligado**, atualiza `vistoEm` e devolve `ligado`; **lança** em
  falha de leitura/gravação (sem a lista não dá para saber se está ligado).
  `definirLigado` só loga em falha. No Perfil, a seção "Cartões do Apple
  Pay" lista os cartões com uma chave cada (`recarregarCartoes` no
  `onAppear`); desligar não apaga gastos já lançados.
- Aviso da fila no `InicioView` (`AlertaPendencia` com `textoComprasApplePay`,
  lido por `recarregarFila` no `task(id: hoje)`) e folha
  `Scenes/ComprasSemViagemView.swift`: cada item mostra estabelecimento,
  valor, cartão e data, com "Lançar em …" (destino por
  `RegistroApplePay.viagemEDia` — a folha puxa os ciclos num fetch só por
  render, via `ciclosVivos`, e filtra em memória — `allCiclos` pode ainda
  não ter carregado) e "Descartar" (pede `.confirmationDialog` com
  `presenting:` — a compra some para sempre). Sem viagem para a data,
  só "Descartar" e o texto "Crie a viagem desta data para lançar". `lancar`
  só grava se o `id` ainda estiver na fila (toque duplo vira no-op), tira o
  item da fila depois do `save` e grava `criadoEm = recebidaEm`.
- `Scenes/ComoLigarApplePayView.swift` — tela de ajuda na seção Preferências
  de `PerfilView` (linha "Apple Pay (atalho)"); a automação é criada pelo
  usuário no app Atalhos (a Apple não permite criar pelo app). O passo a
  passo ensina a marcar, em **Cartões**, só os cartões que devem entrar —
  com "Qualquer cartão", todas as compras entram.

### Painel do widget "quanto posso gastar hoje"

- `Compartilhado/PainelHoje.swift` (só Foundation, tipos `nonisolated`,
  compila também no widget): resumo `Codable` gravado no `UserDefaults` do
  App Group `group.br.com.softspend.app` (chave `painelHoje`) — o banco
  SwiftData fica fora do grupo, por isso o resumo vai por defaults.
  `gravar` devolve `true` só na mudança; `situacao(em:)` acha hoje pelo
  texto `"yyyy-MM-dd"` gregoriano no fuso do aparelho.
- `Services/PainelHojeApp.swift` (só app): `montar` usa `cicloDoInicio` +
  `ResumoViagem`; `atualizar` grava (ou apaga, sem viagem) e chama
  `WidgetCenter.reloadTimelines(ofKind: "SoftSpendHoje")` só na mudança.
- `atualizar` é chamado depois do save em `CiclosViewModel.salvarLocal`, no
  fim da leitura do servidor em `loadCiclos`, ao gravar o gasto do atalho
  (`RegistroApplePay.registrar`) e no `scenePhase == .background` do
  `MainView`. `ApagarDadosLocais.apagar` limpa a chave na exclusão de conta.
- O App Group ainda não existe no provisioning — sem ele,
  `UserDefaults(suiteName:)` cai no `.standard` (fallback já embutido).
  Testes em `SoftSpendTests/PainelHojeTests.swift`.

### Assinatura no app (I1, StoreKit 2)

Spec: `docs/assinatura.md` §3.2. O servidor é a única autoridade sobre o
acesso (`tem_acesso` do `GET /api/assinatura`); o estado do StoreKit nunca
libera recurso.

- `Services/LojaAssinatura.swift` é o **único** arquivo que importa StoreKit.
  Define o `LojaAssinaturaProtocolo` (`@MainActor`) e os tipos simples
  (`PlanoLoja`, `OfertaGratis`, `TransacaoLoja`, `ResultadoCompraLoja`),
  `LojaAppStore` (implementação real) e `View.gerenciarAssinatura(isPresented:)`
  (folha da App Store, para as telas não importarem StoreKit). Produtos em
  `ProdutoAssinatura` (`br.com.softspend.app.assinatura.mensal`/`.anual`).
- `ViewModels/AssinaturaViewModel.swift` (`.shared`) tem a regra: compra com
  `appAccountToken` = `app_account_token` do servidor; `finish()` só depois de
  `POST /api/assinatura/transacoes` aceitar; servidor fora deixa a transação
  sem `finish()` ("confirmando com o servidor…"); `409` ou token de outra conta
  não finaliza nem repete na sessão. Depois de compra/restauração aceita:
  `GET /api/assinatura` de novo e `SyncManager.sync(forcar: true)`. Sem
  `isAuthenticated`, nada vai ao servidor.
- A cena raiz (`SoftexVamoApp`) chama `iniciar()` (ouve `Transaction.updates`
  e reenvia `Transaction.unfinished`), `trocouUsuario()` na troca de conta e
  `voltouAoPrimeiroPlano()` (estado + reenvio das compras pendentes) ao
  voltar para o primeiro plano.
- `Scenes/PlanosAssinaturaView.swift`: preço e duração do teste vêm da App
  Store (semanas viram dias: "2 semanas" aparece "14 dias"). Termos e
  Privacidade em `LinksLegais` (páginas servidas pelo nginx a partir de
  `deploy/site/`; `LinksLegaisTests` confere os caminhos). Entrada sempre
  disponível no Perfil (seção "Assinatura"), mesmo com o bloqueio desligado.
- `AssinaturaResponse.expira_em` tem decodificação própria (UTC sem fuso, com
  microssegundos, vira `nil` se ilegível).
- Testes: `SoftSpendTests/AssinaturaLojaTests.swift` com
  `FakeLojaAssinatura`/`FakeAssinaturaAPI`. Compra real só no Mac/TestFlight.

### Bloqueios da assinatura (I2b, §3.5)

Quatro ações pedem acesso: nova viagem, ler comprovante com IA, exportar e
importar fatura. Ver/editar gastos, lançar manual, editar viagem, sair e
excluir a conta ficam livres.

- A porta é `AssinaturaViewModel.exigirAcesso()`: `false` só com
  `tem_acesso == false` conhecido — abre os planos (`planosAbertos`) e a ação
  não roda. Estado desconhecido (sem internet, rota ainda fora) deixa passar:
  quem decide no envio é o servidor. `permiteAbrir(_ rota:)` aplica isso a
  `.novaViagem` no `MainView.abrir`; `tratarErroDeAcesso(_)` reconhece o 403
  `subscription_required` direto (`APIError.assinaturaNecessaria`) e abre os
  planos em vez de "Erro no servidor" — sem logout nem retry de token.
- Cada gatilho recebe o `AssinaturaViewModel` por parâmetro (padrão
  `.shared`), e a rede por costura injetável (`lerLocal`/`extrair` no
  `LeituraComprovante.ler`, `exportarRemoto` no `CiclosViewModel`,
  `api: FaturaAPI` no `ImportarFaturaViewModel`) — os testes provam que sem
  acesso nenhuma chamada sai.
- `exportarCiclo` devolve `ResultadoExportacao`: `.bloqueado` = planos
  abriram, não erro; `.pendencias(n)` = n dias/gastos ainda não enviados
  ficariam fora do relatório (montado pelo servidor) e a FecharViagemView
  pergunta "gerar assim mesmo" (`aceitarPendencias: true` exporta direto);
  `.arquivo(URL)` = gerado. Com alteração na viagem
  (`temAlteracaoNaViagem` ou `backendId == nil`), um sync forçado com teto
  roda antes (`sincronizarAntesDeExportar` + `tetoSyncExportacao`, 20 s).
  `ler()` da fatura bloqueada volta para `.escolhendo`.
- `MainView` mostra a faixa (`assinatura.textoFaixa`: "Seu pagamento falhou…"
  em `grace`/`billing_retry`, "Teste grátis até DD/MM" em `trial`) sobre a
  barra de abas e apresenta `PlanosAssinaturaView` em folha ligada a
  `planosAbertos` — abre por cima inclusive das capas de lançar gasto e de
  importar fatura.
- Testes: `SoftSpendTests/BloqueiosAssinaturaTests.swift` (`Fabrica` monta o
  VM com `FakeLojaAssinatura`/`FakeAssinaturaAPI`).

### Pegadinhas SwiftData / SwiftUI (crashes conhecidos)

Estas armadilhas já causaram crashes em produção e foram corrigidas. Mantenha
estas regras ao modificar o código:

1. **`@Transient` em `#Predicate` é fatal error em runtime.**
   `#Predicate` é traduzido em SQL pelo SwiftData e só pode referenciar
   propriedades persistidas (colunas reais da tabela). Usar uma propriedade
   `@Transient` (como `comprovanteData`, `syncStatus`, `diaId`, `temComprovante`)
   dentro de `FetchDescriptor(predicate:)` causa:

   ```
   Fatal error: Couldn't find \GastosDia.comprovanteData on GastosDia
   with fields [...]
   ```

   **Regra**: no `#Predicate`, use sempre a propriedade persistida
   (`comprovanteDataCriptografado`, `syncStatusRaw`). O filtro pela propriedade
   `@Transient` deve ser feito em memória, **depois** do `fetch`.

2. **Mutar `@Model` durante o body da view causa loop infinito de observação.**
   `@Model` é observado pelo SwiftUI. Se uma computed property chamada durante
   o `body` muta o modelo, o SwiftUI detecta a mudança → re-renderiza → chama a
   computed property de novo → muta de novo → crash/freeze.

   **Caso concreto** (visual antigo, já removido): um ViewModel fazia
   `diaFiltrado.gastos = gastosQueBatem` (mutava o `@Model` durante o body).
   Foi corrigido com um struct imutável que envolvia o dia e os gastos
   filtrados sem mutar o modelo.

   **Regra**: computed properties de ViewModel chamadas em `body` nunca devem
   mutar `@Model`. Se precisar de dados filtrados, retorne um struct value type.

3. **Não fazer append manual em relacionamentos inversos.**
   `GastosDia(dia: dia)` já seta `novoGasto.dia = dia`. Após
   `modelContext.insert(novoGasto)`, SwiftData estabelece a relação inversa
   automaticamente — `dia.gastos` já contém o gasto. Fazer
   `dia.gastos.append(novoGasto)` manualmente cria uma **duplicata** na relação,
   que causa crash de integridade quando o `SyncActor` faz merge do contexto.

   **Regra**: para criar um gasto, faça apenas `GastosDia(dia: dia)` +
   `modelContext.insert(novoGasto)`. Nunca faça append manual na relação
   inversa. Atualize apenas campos derivados como `gasto_total`.

4. **Não acessar `@State` após `dismiss()`.**
   `defer { Task { @MainActor in isSalvando = false } }` executa **depois**
   do `dismiss()`. Quando o sheet é destruído, o `@State` é desalocado — a
   Task do `defer` acessa memória morta → crash.

   **Regra**: sempre reset `@State` **antes** de `dismiss()`, síncrono no
   MainActor. Nunca use `defer` com `Task` aninhada para resetar estado de UI.

5. **Delete de gastos via context menu (long press).**
   Os gastos estão em `ScrollView` + `VStack` (não em `List`), então
   `.swipeActions` não funciona. O delete é feito via `.contextMenu` na célula
   do gasto em `InicioView` (e pelo botão de apagar em `DetalheGastoView`),
   que chama `CiclosViewModel.deleteGasto(gastoID: UUID)` (soft delete + sync).

## Bancos de dados

Existem dois: um **MySQL local** (para testes) e o **da AWS** (produção; é um MySQL rodando dentro da própria EC2, sem RDS). O
`.env` da raiz do repo — fora do versionamento — define qual está em uso:

```
DB_USER=softspend_user
DB_PASS=...
DB_HOST=localhost   # local; na AWS, use o IP ou o host da EC2 onde o MySQL roda
DB_NAME=softspend
```

Alternativamente, `DATABASE_URL` sobrescreve tudo isso.

O `alembic/env.py` monta a URL a partir do mesmo `database.py` da aplicação, de
modo que migration e API **nunca apontam para bancos diferentes**. Por isso o
`sqlalchemy.url` do `alembic.ini` está vazio de propósito: quando tinha uma URL
fixa, o alembic ia para um banco que não era o da aplicação. O `env.py` escapa
`%` na URL, porque o `alembic.ini` passa pelo configparser e senhas
url-encoded contêm `%`.

Migrations (aplica no banco apontado pelo `.env`):

```bash
cd Python && alembic -c alembic/alembic.ini upgrade head
```

Para rodar na AWS, ajuste `DB_HOST`/`DATABASE_URL` antes do comando. Migration
nova precisa ser aplicada nos **dois** bancos.

As tabelas foram criadas originalmente por `Base.metadata.create_all`, não por
migration, então um banco novo pode não ter `alembic_version`. Nesse caso
`alembic stamp 663d2dcc98c8` marca a baseline (cujo schema já existe) antes do
`upgrade head`; sem isso a migration inicial falha tentando recriar colunas de
`users`.

Cadeia de migrations:

1. `663d2dcc98c8` — baseline (users, ciclos, dias, gastos_dia).
2. `a1f4c9b2d7e3` — adiciona `comprovante_key` em `gastos_dia`.
3. `3e17707010d8` — adiciona `client_id` em `ciclos`, `dias` e `gastos_dia`
   com índices e unique constraints. **Sem essa migration, qualquer rota que
   toque `client_id` falha com** `Unknown column 'ciclos.client_id' in 'field
   list'` (erro 1054 do MySQL).
4. `b2c4d6e8f0a1` — muda `users.id` de Integer auto-increment para String(36)
   UUID. Gera UUIDs para usuários existentes e atualiza `ciclos.id_usuario`.
   **Sem downgrade** — UUIDs não podem ser revertidos para inteiros sequenciais.
5. `335cdb5f77dd` — converte valores monetários para `DECIMAL(10, 2)`.
6. `97ea189fc3da` — adiciona `refresh_tokens`.
7. `c4d8f2a6b9e0` — adiciona as tabelas Open Finance: conexões Pluggy,
   cartões de crédito, faturas e transações.
8. `d6f1a9c3b8e4` — adiciona `expense_transaction_matches`, o vínculo entre
   gastos do SoftSpend e transações da fatura.
9. `e8a2b5c7d9f1` — adiciona `refresh_tokens.session_id` (indexada, NOT NULL).
   Linhas antigas recebem o próprio `id`. Sem ela, login e qualquer rota
   autenticada falham com `Unknown column 'refresh_tokens.session_id'`.
10. `f2c4e6a8b0d2` — fatura importada por arquivo (§2.6): `credit_card_accounts`
    ganha `origem` (`PLUGGY`/`FATURA`, default `PLUGGY`) e `conexao_id` passa a
    aceitar NULL (cartão importado não tem conexão Pluggy). O downgrade apaga
    as linhas `FATURA` com as filhas e devolve `conexao_id` a NOT NULL.
11. `a7c3e9f1b5d2` — assinatura AS1: tabelas `assinaturas` (uma por usuário,
    FK para `users` com `ON DELETE CASCADE`) e `apple_notificacoes`
    (`notification_uuid` único). Sem ela, `GET /api/assinatura` e as 4 rotas
    bloqueadas falham com `Table 'softspend.assinaturas' doesn't exist`. A
    AS2 não tem migration (o índice único de `original_transaction_id` já
    está nesta).
12. `b8e4d2f6a1c3` — adiciona `dias.data_dia` (`DATE` anulável, índice
    `(ciclo_id, data_dia)`) com backfill pela hora UTC do instante
    (`docs/data-do-dia.md` §4). Sem ela, `POST /dias` e `/dias/lote`
    falham com `Unknown column 'dias.data_dia'` e o `DiaResponse` devolve
    `data_local` só pelo fallback. O downgrade só derruba índice e coluna.
13. `b9d4f1a3c6e8` — "Esqueci minha senha": tabela `codigos_redefinicao_senha`
    (uma linha por usuário, só o HMAC do código, `expires_at`, `tentativas`;
    FK para `users` com `ON DELETE CASCADE`). Sem ela, `POST
    /auth/senha/esqueci` falha com `Table 'softspend.codigos_redefinicao_senha'
    doesn't exist`.
14. `c1e5a7b3d9f2` — moeda e cotação: `ciclos.moeda` (`String(3)` NOT NULL,
    `server_default 'BRL'`) e, em `gastos_dia`, `moeda_original`
    (`String(3)`), `valor_original` (`Numeric(12, 2)`) e `cotacao`
    (`Numeric(14, 6)`, reais por 1 unidade), anuláveis. Sem ela, qualquer
    rota de ciclo ou gasto falha com `Unknown column 'ciclos.moeda'`.

## Moeda da viagem e cotação do gasto (servidor)

- `MOEDAS_ACEITAS` (`dtos/tipos.py`): BRL, USD, EUR, GBP, JPY, ARS, UYU,
  PYG, CLP, COP, MXN, CAD, AUD, CHF, CNY. Fora da lista: 422.
- `CicloRequest.moeda` opcional: ausente no `POST` vira "BRL"; no `PUT`,
  ausente mantém a gravada e `null` volta a "BRL".
- `GastoRequest`: `moeda_original`, `valor_original` e `cotacao` juntos ou
  nenhum; `moeda_original` nunca "BRL"; `valor` tem de bater com
  `valor_original × cotacao` (2 casas, `ROUND_HALF_UP`, tolerância R$ 0,01).
  Senão 422. No `PUT`, nenhuma das três chaves mantém o gravado (o app antigo
  não as manda); qualquer uma presente regrava as três (`null` limpa).
- `valor` segue em reais e é o único que soma em saldo, `gasto_total`,
  diária e relatório. `GastoResponse.cotacao` sai como texto com 6 casas.
- Testes em `tests/test_moeda_cotacao.py`.

## Data do dia (servidor)

Spec: `docs/data-do-dia.md` (tarefa D1). `dias.data` é um **instante** (a
meia-noite local do aparelho em UTC); `dias.data_dia` é a **data de
calendário** (`YYYY-MM-DD`) que o app manda em `data_local`. Ler o dia de
calendário do instante em UTC erra em um dia em todo fuso a leste de
Greenwich — por isso:

- `DiaRequest` aceita `data_local` (`date` opcional, ±5 anos). Vindo, ele
  manda em `data_dia`; sem ele (app antigo), `dia_de_calendario(data)` —
  hora UTC ≥ 11 → dia UTC seguinte (fuso a leste), senão o próprio dia UTC.
  O `data` continua gravado como veio. Reenvio por `client_id` devolve o
  existente sem recalcular `data_dia`.
- `DiaResponse.data_local` devolve `data_dia`, com o mesmo fallback para
  linha que sobrou nula.
- O helper único é `services/dia_calendario.py` (`dia_de_calendario`,
  `data_do_dia` — `data_dia` ou fallback). Toda conta de "dia" lê
  `data_do_dia`, nunca `dia.data` em UTC: `export_service` (relatório
  CSV/PDF, com ordenação por `data_dia` e desempate por `id`),
  `fatura_service.marcar_previa` (`dentro_da_viagem`, `dia_id`, pontuação)
  e `open_finance_reconciliation_service._data_gasto` (janela do match).
- Fora do escopo: `CreditCardBill.closing_date`/`due_date` e a `date` das
  transações da fatura — já são datas de calendário, consistentes entre si.
- Testes em `tests/test_data_do_dia.py`.

## Isolamento por usuário (UUID)

O `User.id` no backend é UUID string. Cada usuário tem identificador globalmente
único — impossível colidir entre ambientes (dev/prod). No iOS, `CicloSoftex`
tem `userId: String` que é setado a partir do usuário autenticado. Todas as
queries SwiftData (fetch, sync, dedup) filtram por `userId`. Isso elimina o
vazamento de dados entre usuários no mesmo dispositivo **sem precisar deletar
dados no logout** — dados offline pendentes de sync são preservados.

## Variáveis de ambiente (backend)

OCR de comprovantes com Gemini (`services/ocr_service.py`):

| Variável | Default | Descrição |
| --- | --- | --- |
| `GEMINI_API_KEY` | — | Sem ela o OCR é desabilitado |
| `GEMINI_MODEL_NAME` | `gemini-3.5-flash-lite` | Modelo multimodal |
| `OCR_MAX_IMAGE_SIZE` | `1280` | Maior lado da imagem enviada |
| `OCR_JPEG_QUALITY` | `80` | Qualidade do recompactamento |
| `IA_LIMITE_DIARIO_COMPROVANTE` | `60` | Teto diário de leituras de comprovante por usuário; `0` desliga |
| `IA_LIMITE_DIARIO_FATURA` | `10` | Teto diário de leituras de fatura em PDF por usuário; `0` desliga |

O teto diário (`services/limite_ia.py`, `docs/publicacao.md` §3) é um
contador em memória por (usuário, tipo, data UTC) protegido por
`threading.Lock`; o uvicorn roda num processo só e reiniciar zera a
contagem. O `contar` roda depois do login, da assinatura e da validação do
arquivo, e antes da chamada ao Gemini — arquivo recusado na validação não
gasta cota. Em `POST /api/faturas/ler` só o PDF conta (OFX e CSV não vão à
IA). Estourado, a resposta é `429` com `{"error": "daily_ai_limit"}` e
`request_id`.

Armazenamento de notas fiscais (`services/storage_service.py`), compatível com
AWS S3, Cloudflare R2, Supabase Storage e MinIO:

| Variável | Default | Descrição |
| --- | --- | --- |
| `S3_BUCKET` | — | **Obrigatória** para habilitar o anexo de notas; sem ela as rotas de comprovante respondem 503 |
| `S3_ACCESS_KEY_ID` | — | Credencial |
| `S3_SECRET_ACCESS_KEY` | — | Credencial |
| `S3_ENDPOINT_URL` | — | Necessária para R2/Supabase/MinIO; omitir na AWS |
| `S3_REGION` | `auto` | Use a região real na AWS |
| `S3_PUBLIC_BASE_URL` | — | Se definida, a URL é `{base}/{key}`; senão gera URL assinada |
| `S3_URL_EXPIRACAO` | `3600` | Validade da URL assinada, em segundos. Recomenda-se 1h em produção |
| `S3_MAX_IMAGEM_PIXELS` | `70_000_000` | Teto de pixels (largura × altura) das imagens aceitas, conferido no cabeçalho antes de decodificar; acima dele o upload e o OCR respondem 422 |

Open Finance com Pluggy (`services/open_finance_service.py`):

| Variável | Default | Descrição |
| --- | --- | --- |
| `OPEN_FINANCE_ENABLED` | `false` | Com `false` as rotas `/api/open-finance/*`, `/api/connect-token` e `/api/webhooks/pluggy` não são registradas (404) e `GET /api/features` devolve `{"open_finance": false}`; nenhuma variável `PLUGGY_*` é necessária. Com `true` tudo funciona como antes |
| `PLUGGY_CLIENT_ID` | — | Credencial da aplicação no Pluggy; sem ela `/api/connect-token` responde 503 |
| `PLUGGY_CLIENT_SECRET` | — | Segredo da aplicação no Pluggy; somente no backend |
| `PLUGGY_API_URL` | `https://api.pluggy.ai` | Base URL da API |
| `PLUGGY_WEBHOOK_URL` | — | URL pública HTTPS enviada no connect token; deve apontar para `/api/webhooks/pluggy` |
| `PLUGGY_WEBHOOK_SECRET` | — | **Obrigatória** para habilitar o webhook; use no header `X-Pluggy-Webhook-Secret` ao registrar o webhook pela API do Pluggy ou como `?token=` em `PLUGGY_WEBHOOK_URL` |
| `PLUGGY_TIMEOUT_SECONDS` | `10` | Timeout das chamadas HTTP ao Pluggy |

A importação roda em background nos eventos `item/created`, `item/updated`,
`transactions/created` e `transactions/updated`. Também existe sincronização
manual em `POST /api/open-finance/items/{item_id}/sync`, que valida o
`clientUserId` do Item contra o usuário autenticado. O app pode consultar:

- `GET /api/open-finance/connections`
- `GET /api/open-finance/cards`
- `GET /api/open-finance/cards/{cartao_id}/bills`
- `GET /api/open-finance/cards/{cartao_id}/transactions`
- `GET /api/open-finance/bills/{fatura_id}` — fatura com suas transações e o
  vínculo de cada transação com um gasto do usuário
- `GET /api/open-finance/matches` — vínculos gasto/transação do usuário
- `POST /api/open-finance/matches/{match_id}/confirm` — confirma um match
  ambíguo, mudando o status para `CONFIRMED`
- `DELETE /api/open-finance/matches/{match_id}` — remove o vínculo para o
  gasto voltar a `PENDENTE`

Somente contas `type=CREDIT` e `subtype=CREDIT_CARD` são importadas. Transações
são buscadas por `GET /v2/transactions` e vinculadas à fatura por
`creditCardMetadata.billId` quando o Pluggy envia esse campo. Após a
importação, `services/open_finance_reconciliation_service.py` compara gastos
ainda não vinculados com transações do mesmo usuário usando valor exato,
janela de data e similaridade textual. `GastoResponse` expõe
`open_finance_status` (`PENDENTE`, `AUTO_MATCHED`, `REVIEW` ou `CONFIRMED`) e
o detalhe em `open_finance_match`.

No iOS, `CartaoOpenFinance`, `FaturaCartao` e `TransacaoCartao` são models
SwiftData somente de leitura cacheados por `backendId`. `OpenFinanceViewModel`
faz upsert a partir dos DTOs, apaga registros que sumiram no backend e
reaplica os matches em `GastosDia`. A tela `OpenFinanceView` (hoje fora da
navegação do visual novo: volta quando o Open Finance estiver ligado, sem "em breve")
lista cartões, faturas e todas as transações do cartão; `FaturaDetalheView` e
`CartaoTransacoesView` permitem confirmar ou remover um vínculo em revisão.

Importar fatura por arquivo (`docs/cartao-sem-open-finance.md` §2, tarefas S1
e S2). Todas as rotas ficam em `controllers/fatura_controller.py` sob
`/api/faturas`, sempre registradas — não dependem de `OPEN_FINANCE_ENABLED`
nem de `PLUGGY_*`:

- `POST /api/faturas/ler` (multipart `arquivo`, `senha?`, `ciclo_id?`) lê o
  arquivo e devolve a prévia **sem gravar nada** (nem banco, nem S3).
  `arquivo`: PDF até 10 MB e 20 páginas, OFX ou CSV até 2 MB; `senha?` para
  PDF protegido (regravado sem proteção em memória pelo `pypdfium2`; a senha
  nunca é guardada nem logada). Todo uso do `pypdfium2` fica dentro da
  trava `services/pdfium_seguro.trava_pdfium` — ele não é seguro entre
  threads e as leituras rodam em threads do FastAPI.
  `services/fatura_arquivo_service.py` detecta
  o tipo pelos bytes/cabeçalho, faz o parse de OFX e CSV por regex/`csv`
  (sem IA) e aplica a validação e o `soma_confere` compartilhados.
  `services/fatura_ia_service.py` manda o PDF nativo ao Gemini (mesmas
  `GEMINI_API_KEY`/`GEMINI_MODEL_NAME` do OCR, mas cliente próprio com
  timeout de 60 s e `MAX_OUTPUT_TOKENS` 16.384; sem a chave só o PDF dá
  `503` — OFX e CSV funcionam). O log leva só tamanho, tempo, nº de compras
  e `usage_metadata` — nunca descrição, valor ou senha. Com `ciclo_id`
  (ciclo de outro usuário: `404`), `services/fatura_service.marcar_previa`
  preenche `dentro_da_viagem` (data entre o primeiro e o último dia do
  ciclo), `dia_id` e `match` — a mesma `_pontuacao` da conciliação real,
  com atribuição gulosa pela maior pontuação (um gasto casa com uma compra
  só e vice-versa; `>= 80` sem empate `AUTO_MATCHED`, `65+` ou empate
  `REVIEW`) sobre os gastos do ciclo ainda sem vínculo. Estorno e encargo
  nunca casam.
- `POST /api/faturas` recebe a `FaturaLida` da prévia já sem as compras
  descartadas, grava tudo de forma idempotente e roda `conciliar_usuario`.
  `services/fatura_service.py` acha ou cria o cartão por (usuário, emissor,
  final) — `origem = 'FATURA'`, `conexao_id = NULL` — e a fatura por
  (cartão, vencimento), atualizando o total se mudou. Cartão e fatura novos
  têm id derivado da chave (`account_id` = `fatura:` + sha256 de usuário,
  emissor e final; `bill_id` = `fatura:` + sha256 de `account_id` e
  vencimento): dois `POST` simultâneos batem no único da coluna no `flush`
  e o refaz do `IntegrityError` acha os do outro pedido, sem nada em dobro
  (`tests/test_fatura_corrida.py`). A busca segue pelos campos, então
  cartões e faturas antigos, de id com uuid, continuam achados. O `transaction_id` é
  `fatura:` + sha256 de usuário, cartão, data, valor, descrição
  normalizada, parcela, tipo e ordem entre iguais (duas compras idênticas
  no mesmo dia continuam duas; reimportar não duplica).
- `POST /api/faturas/{id}/conciliar` roda a conciliação de novo (o app
  chama depois de sincronizar os gastos criados na conferência).
- `GET /api/faturas` e `GET /api/faturas/{id}` — histórico e detalhe, só do
  usuário e só `origem = FATURA`.
- `DELETE /api/faturas/{id}` — apaga a fatura, suas compras e os vínculos;
  os gastos ficam (voltam a `PENDENTE`).
- `POST /api/faturas/matches/{id}/confirm` e
  `DELETE /api/faturas/matches/{id}` — mesmo efeito das rotas do
  Open Finance, chamando as mesmas funções do `open_finance_repository`.

O `_pontuacao`/`_pontuacao_texto` de `open_finance_reconciliation_service.py`
aceitam qualquer objeto com `amount`, `date` (`date` ou `datetime`) e
`merchant_name`/`description`, sem mudar regra nenhuma — a prévia pontua
compras ainda não gravadas por um adaptador (`_CompraComoTransacao`).

No iOS (tarefa A1, §2.1/§2.5/§2.8), o fluxo mora em
`ViewModels/ImportarFaturaViewModel.swift` (regra, testável sem tela) e
`Scenes/ImportarFaturaView.swift` (montagem), aberto pelo menu "⋯" da viagem
em `DetalheViagemView` ("Importar fatura do cartão", `.sheet`):

- DTOs em `Models/DTOs/FaturaDTO.swift` (`FaturaLida`, `CompraLida`,
  `MatchPreviaFatura`): a resposta do `ler` e o corpo do `POST /api/faturas`
  são a mesma estrutura. `date` do Python serializa "2026-07-21" (dia
  inteiro), que o `JSONDecoder` compartilhado não aceita — `data`,
  `fechamento` e `vencimento` têm Codable próprio como início do dia no fuso
  local, para casar com `DiaSoftex` por `isDate(_:inSameDayAs:)`.
- `Network/FaturaAPI.swift` é o protocolo injetável (como `SyncAPI`);
  `NetworkManager` implementa `lerFatura` (multipart `arquivo`/`senha?`/
  `ciclo_id`, `uploadSession` com teto de 300 s), `gravarFatura`, `conciliarFatura` e os
  confirm/remover de match. Testes usam `SoftSpendTests/FakeFaturaAPI.swift`.
- Consentimento (§2.8): `Consentimento.leituraAutomatica` vale para
  comprovante **e fatura** (texto da `ConsentimentoLeituraView` e do Perfil
  dizem "foto ou arquivo"); `Consentimento.avisoFatura` guarda se o aviso de
  uma tela da primeira importação já foi aceito. PDF sem `leituraAutomatica`
  não lê; OFX/CSV não passam pela IA e vão direto.
- Conferência em structs (`CompraConferencia`): "Já lançadas" (match, com
  "Confirmar"/"Desvincular"), "Faltam" (desmarcadas por padrão, "Marcar
  todas"), estornos/encargos (só leitura) e "Fora desta viagem" (recolhido).
  Os grupos são locais: `dia == nil` = fora — não depende do `dentro_da_viagem`
  do servidor, que pode estar vazio quando o ciclo ainda não subiu.
- Ordem do "Importar" (§2.1): `POST /api/faturas` com todas as compras com
  dia na viagem ("compras mantidas") → só então os gastos marcados são criados
  via `CiclosViewModel.createNewGasto` (`.pending`, dia local pela data) →
  `sync(forcar: true)` esperado com o mesmo teto (`tetoSync`): passado o teto
  a tela conclui e o envio segue em segundo plano — o servidor concilia cada
  gasto ao recebê-lo (`gasto_service.criar_gasto` chama `conciliar_gasto`),
  então os que subirem depois ganham o vínculo sozinhos e o resumo avisa →
  `/conciliar` → matches aplicados em `GastosDia` →
  "Desvincular"/"Confirmar" da conferência refeitos no servidor (o `match` da
  prévia não tem id; o vínculo é localizado pelo `gasto_id`). Falha na
  gravação → nenhum gasto criado.
- Sem `vencimento` no arquivo (CSV/OFX sem a data), a conferência mostra um
  `DatePicker` (`vencimentoInformado`, padrão = data da última compra) e a
  data vai no envio — sem ela o `POST /api/faturas` responde 422.
- O `sync(forcar:)` da fatura — antes da leitura e no "Importar" — tem teto
  (`tetoSync`, 20 s, helper `Services/EsperaComTeto.swift`, o mesmo da
  exportação): estourado, o fluxo segue e o sync continua em background —
  **não é cancelado**, senão os itens em voo ganhariam `.failed`+backoff
  no `SyncActor`. No "Importar", o fechamento do sync liga um marcador
  (`syncDoImportTerminou`); se a espera volta com ele desligado o
  `syncEmSegundoPlano` acende e o resumo acrescenta "os gastos novos
  terminam de ser enviados em segundo plano". A `Task` da leitura é
  cancelada no `onDisappear` da folha (`cancelarLeitura`).

Assinatura AS1 (`docs/publicacao.md` §1.4; decisões de 13/11: 14 dias
grátis, sem assinatura bloqueia ciclo novo, IA, importar fatura e exportar).

- `models/assinatura.py`: `Assinatura` (tabela `assinaturas`, uma linha por
  usuário: `app_account_token` UUID gerado no servidor,
  `original_transaction_id` único, `produto`, `ambiente`, `status`,
  `expira_em`, `carencia_ate`, `renovacao_automatica`, `atualizado_em`,
  datas em UTC sem fuso) e `AppleNotificacao` (tabela `apple_notificacoes`,
  só usada na AS2). Excluir a conta apaga a linha (cascade no ORM e na FK).
- `services/assinatura_service.calcular_acesso(assinatura, agora)` é o
  **único** lugar que decide o acesso (função pura, teste de tabela em
  `tests/test_assinatura.py`). Devolve `(status, tem_acesso)` com os estados
  `none`, `trial`, `active`, `grace`, `billing_retry`, `expired`, `revoked`:
  sem linha ou sem compra é `none`; `expired`/`revoked` gravados valem como
  estão; antes de `expira_em` (estrito) é `trial`/`active`; depois, antes de
  `carencia_ate` (estrito), `grace`; depois disso `billing_retry` (se a
  cobrança vinha falhando) ou `expired`. Acesso só em `trial`, `active` e
  `grace`.
- `GET /api/assinatura` (autenticada) devolve `status`, `tem_acesso`,
  `expira_em`, `produto` e `app_account_token`. A primeira chamada cria a
  linha (`status = none`) e as seguintes devolvem o mesmo token; duas
  primeiras chamadas simultâneas não duplicam (savepoint + releitura com
  `FOR UPDATE`, que no REPEATABLE READ do MySQL vê a linha da outra).
- O bloqueio responde `403` com `{"detail": "subscription_required"}` (mais
  `error` e `request_id`, como os outros erros; exceção própria
  `AssinaturaNecessaria`, porque o handler de `HTTPException` troca `detail`
  por `error`). `dependencies.exigir_assinatura` está em
  `POST /gastos/extrair`, `POST /api/faturas/ler` e
  `GET /ciclos/{ciclo_id}/export`. Em `POST /ciclos` a checagem fica
  **dentro** de `ciclo_service.criar_ciclo`, **depois** da busca por
  `client_id` (AS2, `docs/assinatura.md` §3.3): reenviar um ciclo que já
  existe devolve 200 com ele mesmo sem assinatura, então 403 ali quer dizer
  "não está no servidor". Dias, gastos à mão, sync, login e excluir conta
  nunca bloqueiam.

Assinatura AS2 (`docs/assinatura.md` §2): Apple no servidor.

- `services/apple_service.py` é o único arquivo que importa a
  `app-store-server-library` (fixada em `requirements.txt`), e só dentro das
  classes reais. O resto vê dataclasses (`Transacao`, `Renovacao`,
  `Notificacao`, `EstadoApple`). Duas fábricas, **substituídas nos testes**:
  `obter_verificador(ambiente)` e `obter_cliente_apple(ambiente)` (consulta
  `Get All Subscription Statuses` no ambiente pedido). A verificação tenta
  Production e, com erro de ambiente, Sandbox (`APPLE_ACEITA_SANDBOX`).
  Certificados raiz em `Python/certificados_apple/*.cer`, lidos do disco.
- `assinatura_service.reconciliar(db, assinatura, transacao, renovacao,
  agora, status_apple=None, ambiente=None)` é o único caminho que grava o
  estado da Apple: copia campos e traduz o status (`traduzir_status`: código
  da API 1–5, ou datas quando só há a notificação). Trial = `offerType = 1`
  com `FREE_TRIAL`. O acesso segue em `calcular_acesso`.
- `POST /api/assinatura/transacoes` (`{"jws"}`, autenticada, 20/min):
  `registrar_transacao` verifica, confere bundle, tipo e os dois produtos
  (400), `appAccountToken` diferente do usuário ou compra de outro usuário
  (409), consulta a Apple **antes** de gravar qualquer coisa (fora do ar:
  503 sem gravar) e devolve o corpo do GET. Sem `appAccountToken`: liga só
  se a compra estiver livre.
- `POST /api/webhooks/apple` (`{"signedPayload"}`, sempre registrada, sem
  login): `processar_notificacao`. Inválido 400 sem gravar; UUID repetido
  200; desconhecida 200 e registrada; `TEST` e os tipos de `SO_REGISTRA` só
  registram. O estado vem da API; com ela fora, a notificação só vale se o
  `signedDate` for mais novo que `atualizado_em`. O UUID é gravado no mesmo
  commit do resultado: falha interna dá 500 e a Apple repete.
- Job diário: `python -m services.assinatura_job` (timer
  `deploy/ec2/softspend-assinaturas.timer`, 07:30 UTC, ligado pelo
  `setup.sh` só com `APPLE_*` e certificados). Linhas com
  `original_transaction_id` e status fora de `expired`/`revoked`, ou que
  expiraram há até 7 dias, consultadas no ambiente da linha; falha de uma
  não para as outras; log só com contagens. Saída 0, 1 (alguma falhou) ou 2
  (sem configuração).
- Testes em `tests/test_assinatura_as2.py` (`FakeApple`; nenhum chama a
  Apple).

Conta de demonstração da revisão da Apple (`docs/publicacao.md` §2). Rode de
dentro de `Python/`:

```bash
DEMO_SENHA='...' python -m scripts.criar_conta_demo --email demo@softspend.com.br
```

`scripts/criar_conta_demo.py` cria o usuário pelo `auth_service.registrar`
(mesmo hash de senha e validações do cadastro; a senha só entra por
`DEMO_SENHA` e nunca é impressa) e uma viagem de 7 dias terminando hoje, com
2 a 4 gastos por dia em categorias variadas, sem comprovante. Imprime só o
`users.id` — é esse id que vai em `ACESSO_LIBERADO_USUARIOS`. Rodar de novo
com o mesmo e-mail não duplica nada: avisa no stderr e sai sem gravar.
Testes em `tests/test_conta_demo.py`.

Para conferir se o servidor está pronto para a loja (banco conecta,
`alembic_version` igual ao head, segredos e `APPLE_*` presentes,
`EMAIL_REMETENTE` e `SES_REGION` definidas para o "Esqueci minha senha",
`.cer` em `certificados_apple/`, conta de demonstração liberada, timers da
conferência das assinaturas e do backup ligados, nginx instalado igual ao
`deploy/ec2/nginx-softspend.conf` do repositório), rode na EC2, de
dentro de `Python/`: `python -m scripts.conferir_servidor`. Imprime uma
linha `OK`/`FALTA` por item — nunca o valor de segredos — e sai 1 se faltar
algo. Testes em `tests/test_conferir_servidor.py`.

| Variável | Default | Descrição |
| --- | --- | --- |
| `BILLING_ENFORCEMENT` | `off` | Lida a cada requisição. Só `on` liga o bloqueio; com qualquer outro valor `tem_acesso` é sempre `true` e nada responde `subscription_required` (o `status` real continua no `GET /api/assinatura`) |
| `ACESSO_LIBERADO_USUARIOS` | vazia | Lida a cada chamada. Ids de `users.id` separados por vírgula com acesso liberado mesmo com `BILLING_ENFORCEMENT=on` — a conta de demonstração da revisão da Apple (`scripts/criar_conta_demo.py`). Não muda `calcular_acesso` nem grava na tabela `assinaturas`: o `status` do `GET /api/assinatura` continua o real, só `tem_acesso` sobe |
| `APPLE_BUNDLE_ID` | — | `br.com.softspend.app` |
| `APPLE_APP_ID` | — | Número do app na App Store Connect (obrigatório em Production) |
| `APPLE_ISSUER_ID` / `APPLE_KEY_ID` | — | Da chave de In-App Purchase |
| `APPLE_PRIVATE_KEY` | — | Conteúdo do `.p8` (ou `APPLE_PRIVATE_KEY_PATH`, arquivo fora do repositório, permissão 600). Sem as `APPLE_*` (ou sem os certificados), `/transacoes` e o webhook dão 503 e o job sai com 2; `GET /api/assinatura` segue |
| `APPLE_ACEITA_SANDBOX` | `true` | `false` recusa comprovantes do Sandbox (400) |

| Variável | Default | Descrição |
| --- | --- | --- |
| `ALLOWED_ORIGINS` | `https://softspend.com.br` | Origens CORS permitidas, separadas por vírgula |
| `DOCS_ENABLED` | `false` | Se `true`, habilita `/docs`, `/redoc` e `/openapi.json` |
| `TRUST_PROXY` | `false` | Habilita o uso de `X-Forwarded-For` somente quando o peer pertence a uma rede confiável |
| `TRUSTED_PROXY_IPS` | `127.0.0.1,::1` | IPs ou redes CIDR dos proxies confiáveis, separados por vírgula |

Autenticação OAuth2 / refresh tokens (`services/auth_service.py`):

| Variável | Default | Descrição |
| --- | --- | --- |
| `SECRET_KEY` | — | Chave para assinar JWTs (>= 32 caracteres) |
| `REFRESH_TOKEN_SECRET_KEY` | — | **Obrigatória** — chave separada para HMAC dos refresh tokens; deve ser diferente de `SECRET_KEY` |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | `15` | Tempo de vida do access token |
| `REFRESH_TOKEN_EXPIRE_DAYS` | `7` | Tempo de vida do refresh token |
| `REVOKE_OLD_REFRESH_TOKENS_ON_LOGIN` | `false` | Se `true`, login invalida refresh tokens antigos (apenas uma sessão ativa) |
| `REFRESH_REUSE_GRACE_SECONDS` | `60` | Janela de tolerância (segundos) para reuso de refresh token recém-rotacionado com a sessão ainda ativa; `0` desliga. Lida a cada chamada |
| `HSTS_MAX_AGE` | `31536000` | Valor do header `Strict-Transport-Security` em segundos |

Sessões: cada login gera um `session_id` novo, gravado no refresh token e no
claim `sid` do access token; a rotação (`/auth/refresh`) herda o mesmo
`session_id`. O `get_current_user` só aceita um token com `sid` se ainda
existir refresh token dessa sessão, do mesmo usuário, não revogado e não
expirado. Assim:

- o logout revoga a sessão inteira e o access token dela cai na hora;
- o reuso de refresh token revoga todas as sessões do usuário — exceto dentro
  da janela de `REFRESH_REUSE_GRACE_SECONDS` com a sessão ainda ativa, caso em
  que um par novo é emitido na mesma sessão (tolera réplica legítima logo após
  a rotação);
- a rotação normal não derruba requisições em voo (o token antigo segue válido);
- tokens sem `sid` (emitidos antes dessa regra) seguem aceitos até expirar.

Custo: uma consulta indexada em `refresh_tokens.session_id` por requisição autenticada.

Cadastro com e-mail que já tem conta: `POST /auth/register` responde `409
email_in_use` (`auth_service.EmailJaCadastrado`); `username` repetido segue
`400`. No app, `APIError.emailJaCadastrado` → `AuthService.emailJaCadastrado`,
e a `RegisterView` mostra "Já existe uma conta com este e-mail." com "Entrar
com este e-mail" e "Esqueci minha senha". O `AuthService.errorMessage` é
compartilhado pelo login e pelo cadastro: a `LoginView` o limpa ao abrir e ao
fechar cada tela.

Esqueci minha senha (`services/redefinicao_senha_service.py`, código de 6
dígitos, mesmo contrato do Safeel):

- `POST /auth/senha/esqueci` `{email}` → `202 {expires_in_seconds: 900,
  resend_after_seconds: 60}` **igual com ou sem conta** (não revela quem tem
  conta); com conta, gera o código e o e-mail sai em background. Pedir de novo
  antes de 60 s não gera outro. `503 email_unavailable` sem `EMAIL_REMETENTE`.
- `POST /auth/senha/redefinir` `{email, codigo, nova_senha}` → `204`, troca a
  senha e revoga todas as sessões. Errado, expirado (15 min), já usado, sem
  pedido ou sem conta: o mesmo `400 invalid_reset_code`. 5 tentativas erradas
  apagam o código (gravadas com `commit` antes do erro, senão o `get_db`
  desfaria). `nova_senha` segue a regra do cadastro (`_validar_senha_forte`).
- Ambas com 5/min por IP. No app: link "Esqueceu a senha?" na `LoginView` →
  `RedefinirSenhaView` + `RedefinirSenhaViewModel` (API injetável
  `RedefinicaoSenhaAPI`, fake em `SoftSpendTests/FakeRedefinicaoSenhaAPI.swift`);
  depois da troca, entra direto com a senha nova. O ViewModel espelha a janela
  do servidor (`maxTentativas`/`horasBloqueio` acompanham `MAX_TENTATIVAS`/
  `JANELA_TENTATIVAS`): conta os `400 invalid_reset_code` por e-mail aparado e
  em minúsculas (o MySQL casa o e-mail sem caixa) — `reenviarCodigo()` não
  zera, porque o código novo herda as erradas no servidor — e na 5ª liga
  `bloqueado`: o erro vira "peça um novo código daqui a 24 horas" e a tela
  esconde o reenvio (senão o 202 do `esqueci` prometeria um e-mail que o
  servidor se recusa a mandar). `usarOutroEmail()` é a saída; a contagem do
  e-mail trocado recomeça e a do antigo fica guardada. O `pedir()` fecha e
  abre o `bloqueado` pela contagem do e-mail atual: pedir código de novo para
  o e-mail já no teto bloqueia sem chamar a API; um e-mail novo passa e
  desbloqueia.

E-mail (`services/email_service.py`, AWS SES v2 via boto3):

| Variável | Default | Descrição |
| --- | --- | --- |
| `EMAIL_REMETENTE` | — | **Obrigatória** para o "Esqueci minha senha"; ex. `SoftSpend <nao-responda@softspend.com.br>`. O domínio precisa estar verificado no SES (e a conta fora do sandbox para mandar a qualquer endereço) |
| `SES_REGION` | `us-east-1` | Região do SES |
| `SES_ACCESS_KEY_ID` / `SES_SECRET_ACCESS_KEY` | — | Opcionais; sem elas vale a cadeia padrão do boto3 (role da EC2) |

## TLS/HTTPS

O backend nao forca TLS no codigo; isso e responsabilidade da camada de proxy.
Foram adicionados dois mecanismos:

1. **Middleware `EnforceHTTPSMiddleware`** (`middlewares/enforce_https.py`):
   - Le `X-Forwarded-Proto` do proxy.
   - Se for `http`, redireciona `308` para `https://`.
   - Adiciona `Strict-Transport-Security` nas respostas HTTPS.
   - Requisicoes diretas (sem o header) nao sao redirecionadas, permitindo
     health checks locais HTTP.

O `GET /health` consulta o banco (`SELECT 1`), entao tem rate limit em duas
camadas. No nginx (`deploy/ec2/nginx-softspend.conf`), `limit_req_zone` +
`location = /health` seguram 30 r/m por IP real (burst 10, responde 429) e
funcionam mesmo com `TRUST_PROXY=false`. No codigo,
`@limiter.limit("30/minute")` (mesmo slowapi das rotas), com
`exempt_when=_healthcheck_local` — IP resolvido loopback (`127.0.0.1`/`::1`)
nao conta, porque o health check do `deploy.yml` vai direto ao uvicorn
(`curl 127.0.0.1:8000`, sem passar pelo nginx) e um 429 ali quebraria o
deploy.

Pegadinha de teste: os fixtures que fazem `sys.modules.pop("main")` +
`import_module("main")` acumulam uma copia do `Limit` em
`limiter._route_limits` a cada reimportacao — uma unica requisicao passa a
custar N hits no mesmo bucket. Por isso os testes de HSTS desligam o limiter
(`limiter.enabled = False`, padrao dos outros arquivos) e os testes do limite
de `/health` truncam `_route_limits["main.health_check"]` para uma copia via
`_uma_copia_do_limite_de_health` (a copia recente pertence ao `main` mais
novo; o `__globals__` do `exempt_when` dela e onde o patch de `get_real_ip`
faz efeito).

2. **Config nginx** (`deploy/ec2/nginx-softspend.conf`):
   - Escuta `80` e redireciona tudo para HTTPS.
   - Escuta `443` com SSL, repassa `X-Forwarded-Proto` e adiciona HSTS.
   - O uvicorn no `softspend.service` foi alterado para bind em `127.0.0.1:8000`
     (nao e mais exposto publicamente).

Para rodar o setup com certificado SSL na EC2:

```bash
export DOMAIN="softspend.com.br"
export CERTBOT_EMAIL="seu-email@example.com"
cd ~/SoftSpend/deploy/ec2 && ./setup.sh
```

O `certbot` e executado automaticamente quando `DOMAIN` e `CERTBOT_EMAIL` estao
exportados. Sem eles, o setup instala o nginx mas emite um aviso para voce
rodar o certbot manualmente.

## Deduplicação e `client_id`

Para evitar criação duplicada quando o app não recebe a resposta do `POST` (ex: timeout com a requisição já processada no backend), todos os models (`Ciclo`, `Dia`, `Gasto`) têm `client_id`.

- O iOS gera `clientId` (UUID) ao criar ciclo, dia ou gasto local.
- O `client_id` é enviado nas requisições de criação.
- O backend verifica se já existe um registro com o mesmo `client_id` e retorna o existente, em vez de criar um novo.
- Reenvio enquanto o primeiro pedido ainda grava (a busca não acha nada e o
  insert esbarra no unique): `criar_ciclo`, `criar_dia` e `criar_gasto` fazem o
  insert — e, no gasto, os incrementos de `saldo`/`gasto_total` — dentro de
  `db.begin_nested()`; no `IntegrityError` relêem pelo `find_by_client_id`
  com `para_atualizar=True` (`SELECT ... FOR UPDATE`: no MySQL, em
  `REPEATABLE READ`, a leitura comum não vê a linha do outro pedido) e
  devolvem o existente (o gasto passa pelo `conciliar_gasto`), ou relançam se
  não acharem. Os incrementos nunca ficam fora do savepoint (contaria o
  dinheiro duas vezes). Testes em `tests/test_client_id_corrida.py`.
- Ordem das travas em todo o servidor: ciclo → dia(s) por id crescente → gasto
  (o `PUT /ciclos` trava o ciclo e faz `UPDATE` em todos os dias; o `UPDATE`
  relativo do `gasto_total` também trava o ciclo — outra ordem dava deadlock).
  `DELETE /dias/{id}` e `POST /dias/{id}/gastos` passam por
  `dia_service.travar_dia_do_usuario`: lê o dia sem trava (dono e ciclo, 404),
  trava o ciclo (`get_user_ciclo_by_id(..., para_atualizar=True,
  carregar_viagem=False)`) e só então o dia (`find_dia(..., para_atualizar=True)`;
  sumiu no meio, 404). O `remover_dia` soma e apaga os gastos de uma leitura com
  `FOR UPDATE` de `gastos_dia` (`listar_por_dia_para_atualizar`), não de
  `dia.gastos`. `DELETE`/`PUT /gastos/{id}` (`gasto_service._travar_gasto`) leem
  o gasto sem trava, conferem o dono e, ao mover, o dia novo (404 se não existe
  ou é de outro usuário, 400 se é de outro ciclo) **antes** de travar qualquer
  coisa; então travam o ciclo, os dias (atual e novo) por id crescente e o
  gasto. Se o gasto mudou de dia no meio, refazem uma vez (o ciclo já travado
  não é travado de novo) e depois respondem 409. `DELETE /ciclos/{id}` trava o
  ciclo antes da cascata do ORM. Testes em `tests/test_remover_dia_corrida.py`.
- As tabelas têm unique constraints por `client_id` + entidade pai:
  - `uix_ciclo_client_id_usuario`
  - `uix_dia_client_id_ciclo`
  - `uix_gasto_client_id_dia`

Migrations relacionadas:
- `a1f4c9b2d7e3_add_comprovante_key_to_gasto`
- `3e17707010d8_add_client_id_to_ciclos_dias_gastos`

## Notas fiscais (comprovantes)

O banco guarda apenas `gastos_dia.comprovante_key`; os bytes ficam no bucket.
`GastoResponse.comprovante_url` é resolvida na serialização pela property
`Gasto.comprovante_url`.

O upload sempre acontece **depois** que o gasto existe (a key deriva do id do
gasto), o que evita objetos órfãos no bucket. Fluxos suportados no app:

1. Escanear com IA — preenche os campos e anexa a nota (removível antes de salvar).
2. Anexar manualmente durante a criação do gasto.
3. Anexar depois, reabrindo o gasto salvo para edição.

A nota arquivada mantém a **resolução original** quando cabe: é convertida para
JPEG e a qualidade cai até 0,4 se passar de 9MB; se ainda não couber, a
resolução desce em passos de 0,75 (`NotaFiscal.codificar` garante o teto). O
servidor aceita imagem de até 10 MB no `POST /gastos/{id}/comprovante` (o mesmo
teto do PDF; o `POST /gastos/extrair` segue com 5 MB). A redução para 1280px
existe só para a requisição do OCR. Ver `NotaFiscal.codificar` e
`NotaFiscal.comprimirParaOCR` em `Services/LancamentoGasto.swift`.

A limpeza do bucket fica em `services/comprovante_cleanup.py`, via listeners do
SQLAlchemy registrados no import feito pelo `main.py`. O `after_delete` anota as
keys na sessão e o `after_commit` as remove, de modo que um rollback não apaga
arquivos. Isso cobre também os deletes por cascade (ciclo e conta do usuário),
que não passam por `gasto_service.remover_gasto`.

## Deploy no EC2

Arquivos para rodar a API como serviço systemd e rotacionar logs:

- `deploy/ec2/softspend.service` — serviço systemd
- `deploy/ec2/logrotate-softspend` — rotação diária de logs
- `deploy/ec2/setup.sh` — instala tudo no servidor
- `deploy/ec2/backup-mysql.sh`, `backup_mysql.py`, `softspend-backup.service`/`.timer`
  e `backup.env.example` — backup diário do MySQL para o S3 (`docs/backup-mysql.md`;
  roteiro de instalação no §12). O `setup.sh` instala o timer desligado até existirem
  `/etc/softspend/backup.env` com o bucket e `/etc/softspend/backup.cnf`.
- `deploy/ec2/softspend-assinaturas.service`/`.timer` — conciliação diária das
  assinaturas com a Apple (`docs/assinatura.md` §2.7), log em
  `/var/log/softspend/assinaturas.log`. O `setup.sh` só liga o timer com as
  `APPLE_*` no `.env` e os certificados em `Python/certificados_apple/`.

Configure uma única vez no EC2:

```bash
cd ~/SoftSpend/deploy/ec2
chmod +x setup.sh
./setup.sh
```

O deploy roda pelo `.github/workflows/deploy.yml` (job `deploy`), só em push na
`main` depois dos testes. O job usa o environment `producao` do GitHub
(`url: https://softspend.com.br/health`): com revisor obrigatório configurado em
Settings > Environments, o deploy fica parado esperando a aprovação antes de
tocar no servidor.

No servidor, o script:

1. `git fetch` + `git reset --hard origin/main` em `~/SoftSpend` (o `.env` é
   gitignored e sobrevive).
2. Copia `deploy/site/*.html` para `/var/www/softspend` (páginas `/termos`,
   `/privacidade`, `/suporte` servidas direto pelo nginx).
3. Instala os pacotes apt do Pillow **só se faltar algum**
   (`dpkg -s <pacotes> || { apt-get update && apt-get install -y ...; }`) —
   deploy repetido não perde tempo com `apt-get update`.
4. Cria/recria a `.venv` com `--system-site-packages` (usa o `python3-pil` do
   sistema quando o Pillow não compila) e roda `pip install -r requirements.txt`.
5. Se `alembic current` difere de `heads` (há migration pendente) e o
   `softspend-backup.service` está instalado, roda
   `sudo systemctl start softspend-backup.service` — oneshot, o start espera
   terminar e, se falhar, o `set -e` para o deploy **antes** da migration. Sem
   o serviço instalado, só imprime "backup não instalado, migration sem cópia".
6. `alembic upgrade head`, `systemctl restart softspend` e health check em
   `http://127.0.0.1:8000/health` com retry (10 tentativas).

Logs ficam em `/var/log/softspend/app.log` e são rotacionados diariamente.

## Privacidade / OCR

O serviço de OCR (`services/ocr_service.py`) envia a imagem da nota fiscal para a
API do Google Gemini. Isso pode conter dados pessoais e financeiros. O app deve
obter **consentimento explícito do usuário** antes de usar o escaneamento com IA,
explicando que a imagem será processada por um serviço de terceiro.

Recomenda-se incluir nos termos de uso uma cláusula sobre:
- processamento de imagens por IA;
- armazenamento de comprovantes em bucket S3/R2;
- prazo de retenção e exclusão dos dados.
