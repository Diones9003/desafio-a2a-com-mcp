# A Ponte: agente A2A com MCP por dentro

## 1. Como rodar

Python 3.10 ou mais novo. Um único venv atende os dois processos. As versões estão travadas, com `==`, em `pyproject.toml` (na raiz) e em `requirements.txt`, com os mesmos pacotes. Não há `package.json` nem lockfile.

```bash
cd desafio-a2a-com-mcp
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

O mesmo conjunto pode ser instalado pelo `pyproject.toml`:

```bash
pip install .
```

Os dois comandos instalam só dependências. O servidor e o agente continuam sendo executados da raiz do clone.

Gere o segredo que sela o `requestState` e exporte-o no mesmo shell do servidor. O valor não entra no código nem no repositório.

```bash
export REQUEST_STATE_SECRET=$(python3 -c "import secrets; print(secrets.token_hex(32))")
```

Dois terminais, nesta ordem. O servidor MCP recusa subir se a variável estiver ausente ou tiver menos de 32 bytes.

```bash
# terminal A — porta 7301, POST /mcp
export REQUEST_STATE_SECRET=...   # o mesmo valor gerado acima
./subir-mcp.sh
```

```bash
# terminal B — porta 7300, GET /.well-known/agent-card.json e POST /a2a
./subir-agente.sh
```

Com os dois processos recém-iniciados (as reservas ficam em memória e alteram a execução seguinte):

```bash
python3 validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301
```

O resultado esperado é 36/36 e código de saída 0. O `trace-id` impresso na primeira linha deve aparecer no stderr do servidor MCP.

O roteiro manual, com ids reais de Task, está em `scripts/aceite.sh`. Ele usa `curl` e, se existir, `jq`; sem `jq`, lê o JSON com o Python 3 da biblioteca padrão. Rode-o também com os dois processos recém-iniciados.

## 2. Onde a ponte acontece

Arquivo `agente/agente.py`.

`input_required` vira `TASK_STATE_INPUT_REQUIRED` em `_aplicar_resultado_inicial`. O `requestState` fica só em `task["pendente"]`. `task_para_dict` não serializa esse campo, então a resposta A2A não contém a string `requestState`.

O mesmo valor volta ao servidor em `continuar_task`, nas chamadas `chamar_mcp(..., request_state=estado)`. Aceite reenvia `inputResponses` com a mesma chave e `action: accept`. Recusa reenvia `action: decline` e a Task vai para `TASK_STATE_CANCELED`.

O cliente MCP (`HostMcp`) permanece aberto durante a vida do processo. O contador de id JSON-RPC não recomeça entre o `tools/call` inicial e o retry, então os dois ids são diferentes. Cada reserva chama `tools/list` de novo, em `_selecionar_ferramenta`, antes do `tools/call`, e leva o `traceparent` daquela Task. O nome chamado é o que a lista devolveu (`reservar_sala`).

A versão da política não é constante. `ler_versao_politica` faz `resources/read` de `politica://uso`. `extrair_versao_politica` lê a primeira linha no formato `versao: <valor>`. `_concluir` grava esse valor no artifact `reserva`, no campo `politica`. Texto ilegível ou falha de leitura termina a Task em `TASK_STATE_FAILED`, sem versão inventada.

## 3. Decisões técnicas

O `requestState` é selado pelo SDK (`RequestStateSecurity` em `servidor-mcp/servidor.py`), com a chave lida de `REQUEST_STATE_SECRET`. O envelope é AES-256-GCM. O TTL de produção é o padrão do SDK, 600 segundos (10 minutos), dentro da faixa de 5 a 30 minutos. Estado adulterado ou expirado responde `-32602`. O mesmo segredo permite concluir o retry depois de reiniciar só o processo MCP. Não há segredo no código.

As Tasks ficam no dicionário `TASKS` de `agente/agente.py`, em memória, enquanto o processo do agente estiver no ar. As reservas feitas depois da carga de `dados/reservas.json` ficam na lista `RESERVAS` do processo MCP. Reiniciar cada processo esquece o que ele guardava.

O agente é um processo HTTP separado. Não importa funções do servidor. Não calcula conflito, alternativa nem política: repete o enum que o MCP devolveu e a primeira linha do recurso. Não há SDK de LLM. Cada solicitação MCP anuncia exatamente `{"elicitation": {"form": {}}}`. `_restringir_elicitation_a_form` tira o `url` que o SDK acrescentaria ao registrar o callback. O callback `_callback_proibido` não responde à pergunta: falha se for chamado. O `input_required` chega cru (`allow_input_required=True`) e a Task pausa.

## 4. Saída do validador

Execução com os dois processos recém-iniciados, depois da revisão deste README. Comando: `python3 validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301`. Código de saída 0. O texto abaixo é o de `logs/validador.txt`.

```
trace-id desta execucao: 38fdfccda1d3a0229900d0f25073a0d3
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

Trecho do stderr do MCP na mesma execução (`logs/mcp-stderr.log`). O `tools/list` do agente vem antes do primeiro `tools/call` dele, e os dois carregam o trace-id. O par da pausa de `sala-garagem` às 14:00 usa ids diferentes (inicial `7`, retomada `10`).

```
35:MCP <- metodo=resources/read id=2 nome=politica://uso ... traceparent=00-38fdfccda1d3a0229900d0f25073a0d3-...
36:MCP <- metodo=tools/list id=3 ... traceparent=00-38fdfccda1d3a0229900d0f25073a0d3-...
37:MCP <- metodo=tools/call id=4 ... fase=inicial sala=sala-porao ... traceparent=00-38fdfccda1d3a0229900d0f25073a0d3-...
40:MCP <- metodo=tools/call id=7 ... fase=inicial sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 traceparent=00-38fdfccda1d3a0229900d0f25073a0d3-...
43:MCP <- metodo=tools/call id=10 ... fase=retomada sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 traceparent=00-38fdfccda1d3a0229900d0f25073a0d3-...
```
