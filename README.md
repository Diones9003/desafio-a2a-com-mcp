# A Ponte: um agente A2A com MCP por dentro

*Onde termina a profundidade e começa o alcance*

**Projeto:** MBA Engenharia de Software com IA — módulo *Desenvolvimento de Agentes com IA*
**Entrega:** Central de Salas da Hill Valley Tech (servidor MCP + agente A2A)

Dois processos independentes, conversando só por HTTP:

| Processo | Papel | Porta | Endpoint(s) |
| --- | --- | --- | --- |
| `servidor-mcp/servidor.py` | Servidor **MCP** (Streamable HTTP) — expõe o domínio de salas | `7301` | `POST /mcp` |
| `agente/agente.py` | **Host MCP** por dentro + **Servidor A2A** por fora | `7300` | `GET /.well-known/agent-card.json`, `POST /a2a` |

O agente **nunca importa** as funções do servidor: ele é um cliente MCP de verdade, falando Streamable HTTP com o processo da porta 7301. O domínio (5 salas, lista de reservas e 3 regras) vem pronto em `dados/` e não é modelado de novo — nada de ORM, banco ou camada de serviços. O agente **não usa LLM**: lê um pedido em formato fixo e decide por regra.

---

## 1. Como rodar

### Pré-requisitos

- Python 3.10+
- Um segredo para selar o `requestState` do MRTR (mínimo 32 bytes). **Nunca** versione o valor.

### Passo 1 — ambiente e dependências

```bash
cd desafio-a2a-com-mcp
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

> `requirements.txt` (na raiz) atende aos dois processos com um único venv e versões travadas
> (SDK oficial `mcp` v2). Há também `servidor-mcp/requirements.txt` e `agente/requirements.txt`
> com as dependências diretas de cada componente, caso prefira ambientes separados.

### Passo 2 — gerar e exportar o segredo do `requestState`

```bash
export REQUEST_STATE_SECRET=$(python -c "import secrets; print(secrets.token_hex(32))")
```

O segredo **não** fica no código nem no repositório: é lido de `REQUEST_STATE_SECRET` a cada
subida. Sem ele, o servidor MCP se recusa a iniciar e mostra exatamente este comando de geração.
O mesmo segredo mantém o `requestState` verificável **mesmo após reiniciar o servidor** (a chave é
derivada do segredo, não gerada em memória).

### Passo 3 — subir os dois processos (dois terminais)

**Terminal A — servidor MCP (porta 7301):**

```bash
export REQUEST_STATE_SECRET=...   # o mesmo do passo 2
./subir-mcp.sh
```

**Terminal B — agente A2A (porta 7300):**

```bash
./subir-agente.sh
```

Os scripts ativam o `.venv` (se existir), aplicam os padrões de host/porta e sobem o processo.
O agente lê `MCP_URL` (padrão `http://127.0.0.1:7301/mcp`) para encontrar o servidor MCP.

### Passo 4 — validar (sempre com os dois processos recém-iniciados)

```bash
python3 validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301
```

> **Importante:** reinicie os dois processos antes de uma validação completa. As reservas feitas
> em uma execução ficam vivas em memória e mudam o resultado da seguinte — o próprio validador
> avisa isso. O resultado esperado é **36/36** e saída `0` (ver seção 4).

### Conferindo a propagação do `traceparent`

O validador imprime um `trace-id` no início. Procure esse mesmo valor no **stderr do servidor MCP**:
ele aparece lá porque o agente repassa o header `traceparent` recebido no A2A para dentro das
chamadas MCP (via `_meta`). É a prova, em log, de que o rastro atravessa a ponte ponta a ponta.

---

## 2. Onde a ponte acontece

A ponte é o encontro de dois mecanismos de estado em protocolos **sem sessão**:

- **MCP** carrega o estado no `requestState` do MRTR: quando falta informação, o servidor **termina
  a resposta** com `input_required` e devolve um `requestState` selado; o cliente reenvia o pedido
  — com um **id novo** — carregando a resposta e o mesmo `requestState`.
- **A2A** carrega o estado na **Task**, que tem identidade, estado e produto.

No meio do agente, os dois se encontram em `agente/agente.py`:

1. **`novo_task` / `chamar_mcp`** — o agente chama `reservar_sala` no servidor MCP com
   `allow_input_required=True`. Se a sala está ocupada, o servidor responde `input_required`
   (não uma pergunta síncrona).
2. **A pausa** — em `_aplicar_resultado_inicial`, ao ver `input_required`, o agente **interrompe a
   Task** em `TASK_STATE_INPUT_REQUIRED`, guarda em `task["pendente"]` o `requestState` opaco, a
   chave do pedido, os argumentos originais e o enum de alternativas — tudo **ligado àquela Task** —
   e devolve ao cliente A2A só a pergunta (`"alternativas: sala-fusca, sala-mirante"`). Ele **não
   responde por conta própria** nem trava esperando.
3. **A retomada** — quando chega uma continuação referenciando a Task (`taskId` presente),
   `continuar_task` repete o `tools/call` MCP **com um id JSON-RPC novo** (o SDK gera a cada
   chamada), reenviando `inputResponses` + o `requestState` selado. A reserva conclui e vira o
   artifact `reserva` da Task (`TASK_STATE_COMPLETED`).

Detalhes que fazem a ponte ser honesta:

- **O agente nunca responde à elicitation sozinho.** Ele registra um `elicitation_callback` que
  apenas **falha alto** se for acionado (`_callback_proibido`). A capability `elicitation.form` é
  declarada só para o servidor aceitar devolver a elicitation; o `allow_input_required=True` garante
  que o `input_required` chega **cru** ao agente, para ser repassado ao A2A.
- **O `requestState` é opaco e nunca vaza.** Ele é guardado em campo interno da Task e **jamais** é
  serializado em resposta A2A (`task_para_dict` só expõe `id`, `contextId`, `status`, `history`,
  `artifacts`). É o que a verificação 34 exige.
- **A recusa também atravessa a ponte.** `escolha=recusar` vira um `decline` enviado ao MCP (com o
  `requestState` selado); o agente conclui a Task em `TASK_STATE_CANCELED`.

---

## 3. Decisões técnicas

- **SDK oficial MCP v2 (`mcp==2.3.0`), versões travadas.** Nada de implementar o protocolo na mão.
- **`discover()`, não `initialize()`, no cliente MCP.** O handshake legado (`initialize`) negocia o
  protocolo `2025-11-25`, no qual o servidor tentaria abrir um **canal de volta** no meio da tool —
  e no transporte stateless esse canal não existe (o erro diz exatamente isso). `discover()` negocia
  o `2026-07-28`, que expressa o MRTR **terminando a resposta** com `input_required`. Essa é a
  primeira fricção plantada no desafio, resolvida pela pista certa.
- **MRTR por `Resolve` + `Elicit` no servidor.** A tool `reservar_sala` declara um parâmetro
  resolvido (`Resolve(escolha_de_sala)`). O resolver valida o pedido, e: sala livre → reserva
  direto; conflito sem alternativa → `ToolError`; conflito com alternativas → `Elicit` com um schema
  `form` cujo campo `sala` é um enum das alternativas. O servidor **não inicia request**: termina a
  resposta pedindo informação.
- **`requestState` selado pelo SDK, a partir de `REQUEST_STATE_SECRET`.** Usando
  `RequestStateSecurity(keys=[segredo])`, o envelope liga `(alvo, digest dos argumentos, principal)`.
  Isso dá, **de graça**, as verificações 17 (bytes adulterados → `-32602`) e 18 (argumentos
  adulterados no retry não tomam efeito: valem os valores selados). O segredo vem do ambiente, com
  mínimo de 32 bytes — nunca do código.
- **Processo como `__main__`.** O servidor roda como `python servidor.py` para que a chave do
  resolver seja `__main__:escolha_de_sala`, igual aos exemplos de wire do starter.
- **Uma sessão MCP por chamada.** Como o servidor é `stateless_http` e todo o estado viaja no
  `requestState`, cada `tools/call` abre a própria sessão. Simples, sem estado compartilhado entre
  requisições concorrentes — o que deixa duas Tasks pausadas ao mesmo tempo (verificação 33) sem
  risco de interferência.
- **Agente determinístico, sem LLM.** Pedido em formato fixo (`parse_reservar` / `parse_escolha`) e
  decisão por regra. Escolha fora do enum mantém a Task pausada; o mesmo pedido produz sempre a mesma
  pausa (verificações 29 e 36). Prova prática da opacidade do A2A.
- **A2A v1.0 no Agent Card.** `supportedInterfaces[]` com `protocolBinding: "JSONRPC"` e
  `protocolVersion: "1.0"` (não os campos `interfaces`/`preferredTransport` da v0.x). Respostas no
  formato `result.task` com `history` e `artifacts`, espelhando os exemplos de wire.
- **`dados/`, `validador/` e `exemplos/` não são tocados.** A entrega preenche apenas
  `servidor-mcp/` e `agente/`, mais os scripts e o README na raiz.

### Estrutura da entrega

```
desafio-a2a-com-mcp/
├── servidor-mcp/servidor.py      # servidor MCP (Streamable HTTP, porta 7301)
├── agente/agente.py              # host MCP por dentro + servidor A2A por fora (porta 7300)
├── subir-mcp.sh                  # sobe o servidor MCP (exige REQUEST_STATE_SECRET)
├── subir-agente.sh               # sobe o agente A2A
├── requirements.txt              # dependências travadas (venv único)
├── dados/  validador/  exemplos/ # entregues prontos no starter (intactos)
└── README.md
```

---

## 4. Saída do validador

Execução com os **dois processos recém-iniciados** (`python3 validador/validar.py --agente
http://localhost:7300 --mcp http://localhost:7301`), **36/36** verdes, saída `0`:

```
trace-id desta execucao: 60dd96fe9bdd55889cc048b6bed0ff78
procure esse valor no stderr do servidor MCP para conferir a propagacao do traceparent.

PASS 01 tools/list traz as tres tools
PASS 02 toda tool tem inputSchema de objeto
PASS 03 listar_salas devolve structuredContent e o mesmo JSON em texto
PASS 04 _meta sem protocolVersion devolve -32602 e HTTP 400
PASS 05 _meta sem clientCapabilities devolve -32602 e HTTP 400
PASS 06 tool inexistente e recusada, por -32602 ou por isError
PASS 07 resources/read de politica://uso devolve a politica
PASS 08 resources/read de URI inexistente devolve -32602
PASS 09 sala inexistente devolve isError com a mensagem exata
PASS 10 fora da janela devolve isError com a mensagem exata
PASS 11 duracao acima de 2h devolve isError com a mensagem exata
PASS 12 intervalo invertido devolve isError com a mensagem exata
PASS 13 conflito devolve input_required com inputRequests e requestState
PASS 14 a elicitation e form mode e oferece as alternativas na ordem certa
PASS 15 conflito sem a capability elicitation devolve -32021 e HTTP 400
PASS 16 retry com inputResponses e requestState conclui a reserva
PASS 17 requestState adulterado e rejeitado com -32602
PASS 18 argumentos adulterados no retry nao tomam efeito
PASS 19 recusa conclui sem reservar e sem isError
PASS 20 conflito sem alternativa possivel devolve isError com a mensagem exata

PASS 21 agent card responde 200 no well-known com JSON
PASS 22 o card declara a interface JSON-RPC com url e versao 1.0
PASS 23 o card declara a skill reservar-sala
PASS 24 SendMessage com sala livre conclui a Task
PASS 25 o artifact chama reserva e traz a versao da politica
PASS 26 GetTask devolve id, contextId e estado corrente
PASS 27 SendMessage com sala ocupada pausa a Task
PASS 28 a Task pausada lista as alternativas na ordem certa
PASS 29 escolha fora do enum mantem a Task pausada
PASS 30 a continuacao conclui a Task na sala escolhida
PASS 31 SendMessage em Task terminal e recusado
PASS 32 a recusa termina a Task em CANCELED
PASS 33 duas Tasks pausadas ao mesmo tempo concluem cada uma com a sua reserva
PASS 34 nenhuma resposta A2A carrega o requestState
PASS 35 sala inexistente termina a Task em FAILED com a mensagem da tool
PASS 36 o agente e deterministico: o mesmo pedido produz a mesma pausa

resumo: 36 passaram, 0 falharam, de 36 verificacoes
```

O `trace-id` acima aparece no stderr do servidor MCP, confirmando a propagação do `traceparent`
do cliente A2A até as chamadas MCP.
