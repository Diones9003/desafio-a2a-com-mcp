#!/usr/bin/env python3
"""Agente A2A da Central de Salas (Hill Valley Tech).

Este processo e as duas faces da fronteira do desafio:

  - Por DENTRO, e um *host MCP*: consome o servidor MCP da Central de Salas por
    Streamable HTTP, descobrindo as tools e completando o ciclo MRTR cru
    (input_required + requestState) sem nunca responder a elicitation por conta
    propria.

  - Por FORA, e um *servidor A2A*: publica um Agent Card no well-known URI e
    atende JSON-RPC (SendMessage, GetTask) no endpoint /a2a, modelando cada
    pedido como uma Task com identidade, estado e produto.

A ponte -- o que da nome ao desafio -- vive em `continuar_task`/`novo_task`:
quando o servidor MCP responde `input_required`, o agente NAO responde sozinho
nem trava esperando. Ele interrompe a Task (TASK_STATE_INPUT_REQUIRED), guarda o
`requestState` opaco ligado aquela Task e devolve a pergunta ao cliente A2A.
Quando a resposta chega (uma continuacao que referencia a Task), ele repete o
`tools/call` MCP original -- com um id JSON-RPC novo -- carregando o
`inputResponses` e o `requestState` selado, e conclui a Task.

Nao ha LLM: o pedido vem em formato fixo e a decisao e por regra. Isso mantem a
correcao deterministica e prova a opacidade do A2A -- quem chama nao sabe se por
tras existe um modelo, um grafo ou um if.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import sys

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp_types import Implementation

# --------------------------------------------------------------------------- #
# Configuracao
# --------------------------------------------------------------------------- #
MCP_URL = os.environ.get("MCP_URL", "http://127.0.0.1:7301/mcp")
AGENT_HOST = os.environ.get("AGENT_HOST", "127.0.0.1")
AGENT_PORT = int(os.environ.get("AGENT_PORT", "7300"))
# URL publica anunciada no Agent Card. Por padrao reflete host/porta locais.
PUBLIC_BASE = os.environ.get(
    "AGENT_PUBLIC_URL", f"http://{AGENT_HOST}:{AGENT_PORT}"
).rstrip("/")

CLIENTE = Implementation(name="agente-central-de-salas", version="1.0.0")

log = logging.getLogger("agente-central-de-salas")


# --------------------------------------------------------------------------- #
# Agent Card (publicado no well-known URI)
# --------------------------------------------------------------------------- #
AGENT_CARD = {
    "name": "Central de Salas",
    "description": "Reserva salas de reuniao da Hill Valley Tech.",
    "provider": {
        "organization": "Hill Valley Tech",
        "url": "https://hillvalley.example",
    },
    "version": "1.0.0",
    "supportedInterfaces": [
        {
            "url": f"{PUBLIC_BASE}/a2a",
            "protocolBinding": "JSONRPC",
            "protocolVersion": "1.0",
        }
    ],
    "capabilities": {
        "streaming": False,
        "pushNotifications": False,
        "extendedAgentCard": False,
    },
    "defaultInputModes": ["text/plain"],
    "defaultOutputModes": ["text/plain"],
    "skills": [
        {
            "id": "reservar-sala",
            "name": "Reservar sala",
            "description": (
                "Reserva uma sala em um intervalo. Se houver conflito, "
                "pergunta qual alternativa usar."
            ),
            "tags": ["salas", "agenda"],
            "inputModes": ["text/plain"],
            "outputModes": ["text/plain"],
            "examples": [
                "reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 "
                "fim=2026-11-03T15:00:00-03:00 responsavel=Marty"
            ],
        }
    ],
}


# --------------------------------------------------------------------------- #
# Estado das Tasks (em memoria, vivo por toda a execucao do processo).
# O A2A nao tem sessao: a identidade e o estado moram na Task.
# --------------------------------------------------------------------------- #
TASKS: dict[str, dict] = {}


# --------------------------------------------------------------------------- #
# Cliente MCP (host MCP por dentro)
# --------------------------------------------------------------------------- #
async def _callback_proibido(ctx, params):  # pragma: no cover - nunca deve rodar
    """Callback de elicitation que o agente jamais aciona.

    O agente declara a capability `elicitation.form` (para o servidor aceitar
    devolver a elicitation em vez de -32021), mas usa `allow_input_required=True`
    para receber o `input_required` *cru* e repassar a decisao ao cliente A2A.
    Se este callback rodasse, o agente estaria respondendo por conta propria --
    exatamente o que o desafio proibe. Entao ele falha alto.
    """
    raise RuntimeError(
        "o agente nunca responde a elicitation sozinho; o MRTR vai para o A2A"
    )


async def chamar_mcp(
    nome: str,
    argumentos: dict,
    *,
    input_responses: dict | None = None,
    request_state: str | None = None,
    traceparent: str | None = None,
):
    """Abre uma sessao MCP, descobre o protocolo moderno e chama uma tool.

    Usa `discover()` (nao `initialize()`): o handshake legado negociaria o
    protocolo 2025-11-25, no qual o servidor tentaria abrir um canal de volta no
    meio da tool -- e no transporte stateless nao existe canal de volta. O
    `discover()` negocia 2026-07-28, que expressa o MRTR terminando a resposta
    com `input_required`.

    Cada chamada abre a sua propria sessao: o servidor e stateless e todo o
    estado necessario viaja no `requestState`. `call_tool` gera um id JSON-RPC
    novo a cada chamada, satisfazendo o "repita o request com um id novo".
    """
    async with streamable_http_client(MCP_URL) as (leitura, escrita, *_):
        async with ClientSession(
            leitura,
            escrita,
            elicitation_callback=_callback_proibido,
            client_info=CLIENTE,
        ) as sessao:
            await sessao.discover()
            kwargs: dict = {"allow_input_required": True}
            if input_responses is not None:
                kwargs["input_responses"] = input_responses
            if request_state is not None:
                kwargs["request_state"] = request_state
            if traceparent:
                kwargs["meta"] = {"traceparent": traceparent}
            try:
                return await sessao.call_tool(nome, argumentos, **kwargs)
            except TypeError:
                # SDK sem suporte a meta=: repete sem propagar o traceparent.
                kwargs.pop("meta", None)
                return await sessao.call_tool(nome, argumentos, **kwargs)


def _texto_do_resultado(resultado) -> str:
    partes = getattr(resultado, "content", None) or []
    saida = []
    for p in partes:
        t = getattr(p, "text", None)
        if t:
            saida.append(t)
    return " ".join(saida)


def _enum_da_elicitation(params) -> list[str]:
    """Extrai, em ordem, as alternativas oferecidas na elicitation form."""
    schema = getattr(params, "requested_schema", None)
    if schema is None:
        dump = params.model_dump(by_alias=True) if hasattr(params, "model_dump") else {}
        schema = dump.get("requestedSchema") or dump.get("requested_schema") or {}
    if hasattr(schema, "model_dump"):
        schema = schema.model_dump(by_alias=True)
    campo = ((schema.get("properties") or {}).get("sala")) or {}
    if campo.get("enum"):
        return list(campo["enum"])
    if "const" in campo:
        return [campo["const"]]
    return []


def classificar(resultado) -> tuple[str, dict]:
    """Traduz o resultado MCP cru em uma das tres situacoes do dominio."""
    pedidos = getattr(resultado, "input_requests", None)
    if pedidos:
        chave = next(iter(pedidos))
        enum = _enum_da_elicitation(pedidos[chave].params)
        return "input_required", {
            "chave": chave,
            "enum": enum,
            "request_state": getattr(resultado, "request_state", None),
        }
    if getattr(resultado, "is_error", False):
        return "erro", {"texto": _texto_do_resultado(resultado)}
    estruturado = getattr(resultado, "structured_content", None) or {}
    return "completo", {"estruturado": estruturado}


# --------------------------------------------------------------------------- #
# Parsing do pedido em formato fixo (o agente decide por regra, sem LLM)
# --------------------------------------------------------------------------- #
def parse_reservar(texto: str) -> dict:
    """"reservar sala=X inicio=Y fim=Z responsavel=W" -> dict de argumentos."""
    argumentos: dict[str, str] = {}
    tokens = texto.strip().split()
    for tok in tokens:
        if tok == "reservar":
            continue
        chave, sep, valor = tok.partition("=")
        if sep:
            argumentos[chave] = valor
    return {
        "sala": argumentos.get("sala", ""),
        "inicio": argumentos.get("inicio", ""),
        "fim": argumentos.get("fim", ""),
        "responsavel": argumentos.get("responsavel", ""),
    }


def parse_escolha(texto: str) -> str:
    """"escolha=X" -> "X"."""
    for tok in texto.strip().split():
        chave, sep, valor = tok.partition("=")
        if sep and chave == "escolha":
            return valor
    return ""


# --------------------------------------------------------------------------- #
# Construcao da Task e das mensagens A2A
# --------------------------------------------------------------------------- #
def _nova_task() -> dict:
    return {
        "id": f"task-{secrets.token_hex(6)}",
        "contextId": f"ctx-{secrets.token_hex(6)}",
        "state": None,
        "history": [],
        "artifacts": [],
        "status_message": None,
        # interno; NUNCA e serializado em respostas A2A (o requestState e opaco
        # e nao pode vazar):
        "pendente": None,
    }


def _msg_do_agente(task: dict, texto: str) -> None:
    mensagem = {
        "messageId": f"msg-{secrets.token_hex(6)}",
        "role": "ROLE_AGENT",
        "parts": [{"text": texto}],
        "taskId": task["id"],
        "contextId": task["contextId"],
    }
    task["history"].append(mensagem)
    task["status_message"] = mensagem


def _concluir(task: dict, estruturado: dict) -> None:
    """Marca a Task como concluida e produz o artifact `reserva`."""
    task["state"] = "TASK_STATE_COMPLETED"
    # Exatamente seis chaves, nesta ordem; sem reservado/motivo.
    reserva = {
        "reserva": estruturado.get("reserva"),
        "sala": estruturado.get("sala"),
        "inicio": estruturado.get("inicio"),
        "fim": estruturado.get("fim"),
        "responsavel": estruturado.get("responsavel"),
        "politica": estruturado.get("politica"),
    }
    task["artifacts"] = [
        {
            "artifactId": f"art-{secrets.token_hex(6)}",
            "name": "reserva",
            "parts": [{"text": json.dumps(reserva)}],
        }
    ]
    task["pendente"] = None
    _msg_do_agente(
        task, f"Reserva {reserva['reserva']} confirmada na {reserva['sala']}."
    )


def _aplicar_resultado_inicial(task: dict, resultado, argumentos: dict) -> None:
    """Primeira rodada MCP: completo, input_required ou erro."""
    tipo, dados = classificar(resultado)
    if tipo == "input_required":
        task["state"] = "TASK_STATE_INPUT_REQUIRED"
        task["pendente"] = {
            "arguments": argumentos,
            "chave": dados["chave"],
            "request_state": dados["request_state"],
            "enum": dados["enum"],
        }
        _msg_do_agente(task, "alternativas: " + ", ".join(dados["enum"]))
    elif tipo == "erro":
        task["state"] = "TASK_STATE_FAILED"
        _msg_do_agente(task, dados["texto"])
    else:
        _concluir(task, dados["estruturado"])


def task_para_dict(task: dict) -> dict:
    """Serializa a Task na forma do contrato A2A (sem campos internos)."""
    return {
        "id": task["id"],
        "contextId": task["contextId"],
        "status": {
            "state": task["state"],
            "message": task["status_message"],
        },
        "history": task["history"],
        "artifacts": task["artifacts"],
    }


# --------------------------------------------------------------------------- #
# Respostas JSON-RPC
# --------------------------------------------------------------------------- #
def rpc_resultado(rpc_id, resultado: dict) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": rpc_id, "result": resultado})


def rpc_erro(rpc_id, codigo: int, mensagem: str) -> JSONResponse:
    return JSONResponse(
        {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": codigo, "message": mensagem}}
    )


# --------------------------------------------------------------------------- #
# Fluxos A2A
# --------------------------------------------------------------------------- #
async def novo_task(rpc_id, texto: str, user_msg_id: str, traceparent: str | None):
    argumentos = parse_reservar(texto)
    task = _nova_task()
    TASKS[task["id"]] = task
    # Mensagem do usuario que abre a Task (sem taskId, como nos exemplos de wire).
    task["history"].append(
        {"messageId": user_msg_id, "role": "ROLE_USER", "parts": [{"text": texto}]}
    )
    resultado = await chamar_mcp("reservar_sala", argumentos, traceparent=traceparent)
    _aplicar_resultado_inicial(task, resultado, argumentos)
    return rpc_resultado(rpc_id, {"task": task_para_dict(task)})


async def continuar_task(
    rpc_id, task_id: str, texto: str, user_msg_id: str, traceparent: str | None
):
    task = TASKS.get(task_id)
    if task is None:
        return rpc_erro(rpc_id, -32001, f"Task desconhecida: {task_id}")
    if task["state"] != "TASK_STATE_INPUT_REQUIRED":
        # Task em estado terminal nao aceita nova mensagem.
        return rpc_erro(
            rpc_id, -32002, "Task nao esta aguardando entrada; nao aceita continuacao"
        )

    # Mensagem de continuacao do usuario (com taskId, sem contextId).
    task["history"].append(
        {
            "messageId": user_msg_id,
            "role": "ROLE_USER",
            "parts": [{"text": texto}],
            "taskId": task_id,
        }
    )

    escolha = parse_escolha(texto)
    pendente = task["pendente"]
    argumentos = pendente["arguments"]
    chave = pendente["chave"]
    estado = pendente["request_state"]

    if escolha == "recusar":
        # A ponte repassa a recusa ao MCP (decline), com o requestState selado.
        await chamar_mcp(
            "reservar_sala",
            argumentos,
            input_responses={chave: {"action": "decline"}},
            request_state=estado,
            traceparent=traceparent,
        )
        task["state"] = "TASK_STATE_CANCELED"
        task["pendente"] = None
        _msg_do_agente(task, "Reserva recusada; nada foi reservado.")
    elif escolha in pendente["enum"]:
        # Retoma o tools/call original (id novo) com a escolha aceita.
        resultado = await chamar_mcp(
            "reservar_sala",
            argumentos,
            input_responses={chave: {"action": "accept", "content": {"sala": escolha}}},
            request_state=estado,
            traceparent=traceparent,
        )
        tipo, dados = classificar(resultado)
        if tipo == "completo":
            _concluir(task, dados["estruturado"])
        elif tipo == "erro":
            task["state"] = "TASK_STATE_FAILED"
            task["pendente"] = None
            _msg_do_agente(task, dados["texto"])
        else:
            # Re-pausa inesperada: mantem a Task aguardando com as alternativas.
            task["pendente"] = {
                "arguments": argumentos,
                "chave": dados["chave"],
                "request_state": dados["request_state"],
                "enum": dados["enum"],
            }
            _msg_do_agente(task, "alternativas: " + ", ".join(dados["enum"]))
    else:
        # Escolha fora do enum: a Task continua pausada, pergunta repetida.
        _msg_do_agente(task, "alternativas: " + ", ".join(pendente["enum"]))

    return rpc_resultado(rpc_id, {"task": task_para_dict(task)})


# --------------------------------------------------------------------------- #
# Endpoints HTTP
# --------------------------------------------------------------------------- #
async def agent_card(request: Request) -> JSONResponse:
    return JSONResponse(AGENT_CARD)


async def a2a(request: Request) -> JSONResponse:
    try:
        corpo = await request.json()
    except Exception:
        return rpc_erro(None, -32700, "JSON invalido")

    rpc_id = corpo.get("id")
    metodo = corpo.get("method")
    params = corpo.get("params") or {}
    traceparent = request.headers.get("traceparent")

    if metodo == "SendMessage":
        mensagem = params.get("message") or {}
        task_id = mensagem.get("taskId")
        partes = mensagem.get("parts") or []
        texto = " ".join(p.get("text", "") for p in partes)
        user_msg_id = mensagem.get("messageId") or f"msg-{secrets.token_hex(6)}"
        if task_id:
            return await continuar_task(rpc_id, task_id, texto, user_msg_id, traceparent)
        return await novo_task(rpc_id, texto, user_msg_id, traceparent)

    if metodo == "GetTask":
        task_id = params.get("id")
        task = TASKS.get(task_id)
        if task is None:
            return rpc_erro(rpc_id, -32001, f"Task desconhecida: {task_id}")
        return rpc_resultado(rpc_id, {"task": task_para_dict(task)})

    return rpc_erro(rpc_id, -32601, f"metodo desconhecido: {metodo}")


app = Starlette(
    routes=[
        Route("/.well-known/agent-card.json", agent_card, methods=["GET"]),
        Route("/a2a", a2a, methods=["POST"]),
    ]
)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(name)s %(message)s",
    )
    log.info(
        "subindo agente A2A em http://%s:%d (card em /.well-known/agent-card.json, "
        "JSON-RPC em /a2a); MCP host em %s",
        AGENT_HOST,
        AGENT_PORT,
        MCP_URL,
    )
    uvicorn.run(app, host=AGENT_HOST, port=AGENT_PORT, log_level="warning")


if __name__ == "__main__":
    main()
