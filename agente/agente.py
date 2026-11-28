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
`tools/call` MCP original -- com um id JSON-RPC novo, gerado pelo mesmo cliente
MCP que permanece aberto -- carregando o `inputResponses` e o `requestState`
selado, e conclui a Task.

O cliente MCP fica vivo durante o processo para o contador de id do SDK nao
recomecar. Cada solicitacao continua levando os metadados obrigatorios; a
ferramenta e escolhida com `tools/list` e a versao da politica sai da primeira
linha de `politica://uso`.

Nao ha LLM: o pedido vem em formato fixo e a decisao e por regra. Isso mantem a
correcao deterministica e prova a opacidade do A2A -- quem chama nao sabe se por
tras existe um modelo, um grafo ou um if.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import sys
from contextlib import AsyncExitStack, asynccontextmanager

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp_types import ElicitationCapability, FormElicitationCapability, Implementation, PaginatedRequestParams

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


def _restringir_elicitation_a_form(sessao: ClientSession) -> None:
    """Deixa o anuncio do SDK só com `{"elicitation": {"form": {}}}`.

    Com um callback registrado, `_build_capabilities` inclui `form` e `url`.
    O contrato pede somente `form`. `url=None` some no `model_dump(exclude_none=True)`
    que o SDK usa em `server/discover` e no carimbo de cada solicitação.
    O callback continua o mesmo: se o SDK tentar respondê-lo, ele falha.
    """
    original = sessao._build_capabilities

    def somente_form(version: str):
        caps = original(version)
        if caps.elicitation is not None:
            caps.elicitation = ElicitationCapability(form=FormElicitationCapability())
        return caps

    sessao._build_capabilities = somente_form  # type: ignore[method-assign]


URI_POLITICA = "politica://uso"
FERRAMENTA_RESERVA = "reservar_sala"


class DescobertaFalhou(RuntimeError):
    """tools/list nao rodou ou nao trouxe a ferramenta necessaria."""


class PoliticaIlegivel(RuntimeError):
    """politica://uso nao pode ser lida ou a primeira linha nao tem versao."""


def extrair_versao_politica(texto: str) -> str:
    """Extrai o valor de `versao: <valor>` da primeira linha do recurso.

    Nao ha versao fixa de reserva. Texto vazio ou fora do formato falha alto.
    """
    primeira = texto.splitlines()[0].strip() if texto and texto.strip() else ""
    prefixo = "versao:"
    if not primeira.startswith(prefixo):
        raise PoliticaIlegivel(
            "politica://uso ilegivel: a primeira linha deve ter o formato 'versao: <valor>'"
        )
    valor = primeira[len(prefixo):].strip()
    if not valor:
        raise PoliticaIlegivel("politica://uso ilegivel: versao vazia na primeira linha")
    return valor


def _texto_do_recurso(resultado) -> str:
    conteudos = getattr(resultado, "contents", None) or []
    pedacos = []
    for item in conteudos:
        texto = getattr(item, "text", None)
        if texto:
            pedacos.append(texto)
    return "\n".join(pedacos)


class HostMcp:
    """Cliente MCP unico do processo.

    O SDK numera o JSON-RPC dentro do dispatcher da sessao (`_allocate_id`
    comeca em 0 a cada dispatcher novo). Abrir uma sessao por chamada fazia o
    tools/call inicial e o retry sairem os dois com o mesmo id. O objeto fica
    aberto para o contador seguir em frente.

    Isso nao cria sessao de protocolo: `discover` roda uma vez, e o SDK
    reescreve versao, clientInfo e clientCapabilities em toda solicitacao.
    O requestState da retomada continua indo explicito em cada tools/call.
    """

    def __init__(self) -> None:
        self._stack = AsyncExitStack()
        self._sessao: ClientSession | None = None
        self._nome_reserva: str | None = None
        self._lock = asyncio.Lock()

    async def conectar(self) -> None:
        """Abre o transporte, negocia com discover() e lista as ferramentas."""
        try:
            leitura, escrita, *_resto = await self._stack.enter_async_context(
                streamable_http_client(MCP_URL)
            )
            self._sessao = await self._stack.enter_async_context(
                ClientSession(
                    leitura,
                    escrita,
                    elicitation_callback=_callback_proibido,
                    client_info=CLIENTE,
                )
            )
            # Antes do discover: o SDK congela as capabilities nesse momento.
            _restringir_elicitation_a_form(self._sessao)
            # discover() negocia 2026-07-28. initialize() cairia no protocolo
            # em que o servidor tentaria abrir um canal de volta inexistente.
            # tools/list fica para a Task, para levar o traceparent dela.
            await self._sessao.discover()
        except Exception:
            await self.fechar()
            raise

    async def fechar(self) -> None:
        self._sessao = None
        self._nome_reserva = None
        await self._stack.aclose()

    async def _selecionar_ferramenta(self, traceparent: str | None = None) -> str:
        """Executa tools/list e escolhe reservar_sala a partir do resultado.

        Roda a cada reserva, antes do tools/call, com o traceparent da Task.
        O nome chamado e o que a lista devolveu nesta rodada.
        """
        if self._sessao is None:
            raise DescobertaFalhou("cliente MCP ainda nao conectado")
        params = PaginatedRequestParams(meta={"traceparent": traceparent}) if traceparent else None
        try:
            try:
                lista = await self._sessao.list_tools(params=params)
            except TypeError:
                lista = await self._sessao.list_tools()
        except Exception as exc:
            raise DescobertaFalhou(f"tools/list falhou: {exc}") from exc
        ferramentas = list(getattr(lista, "tools", None) or [])
        nomes = [getattr(tool, "name", "") for tool in ferramentas]
        escolhida = next((nome for nome in nomes if nome == FERRAMENTA_RESERVA), None)
        if not escolhida:
            recebidas = ", ".join(nome for nome in nomes if nome) or "(nenhuma)"
            raise DescobertaFalhou(
                f"tools/list nao inclui {FERRAMENTA_RESERVA}; ferramentas recebidas: {recebidas}"
            )
        self._nome_reserva = escolhida
        log.info("tools/list selecionou %s entre %s", escolhida, ", ".join(nomes))
        return escolhida

    async def reservar(
        self,
        argumentos: dict,
        *,
        input_responses: dict | None = None,
        request_state: str | None = None,
        traceparent: str | None = None,
    ):
        """tools/call de reservar_sala no cliente ja conectado.

        A ferramenta chamada e a que tools/list devolveu nesta rodada. Um retry
        leva a mesma chave de inputResponses e o mesmo requestState, com outro
        id JSON-RPC porque o dispatcher da sessao nao foi recriado.
        """
        async with self._lock:
            return await self._reservar_na_sessao(
                argumentos,
                input_responses=input_responses,
                request_state=request_state,
                traceparent=traceparent,
            )

    async def _reservar_na_sessao(
        self,
        argumentos: dict,
        *,
        input_responses: dict | None,
        request_state: str | None,
        traceparent: str | None,
    ):
        nome = await self._selecionar_ferramenta(traceparent)
        assert self._sessao is not None
        kwargs: dict = {"allow_input_required": True}
        if input_responses is not None:
            kwargs["input_responses"] = input_responses
        if request_state is not None:
            kwargs["request_state"] = request_state
        if traceparent:
            kwargs["meta"] = {"traceparent": traceparent}
        try:
            return await self._sessao.call_tool(nome, argumentos, **kwargs)
        except TypeError:
            # SDK sem suporte a meta=: repete sem propagar o traceparent.
            kwargs.pop("meta", None)
            return await self._sessao.call_tool(nome, argumentos, **kwargs)

    async def versao_politica(self, traceparent: str | None) -> str:
        """resources/read de politica://uso e a versao da primeira linha."""
        if self._sessao is None:
            raise PoliticaIlegivel("cliente MCP ainda nao conectado para ler politica://uso")
        kwargs: dict = {}
        if traceparent:
            kwargs["meta"] = {"traceparent": traceparent}
        try:
            try:
                resultado = await self._sessao.read_resource(URI_POLITICA, **kwargs)
            except TypeError:
                kwargs.pop("meta", None)
                resultado = await self._sessao.read_resource(URI_POLITICA, **kwargs)
        except PoliticaIlegivel:
            raise
        except Exception as exc:
            raise PoliticaIlegivel(f"Falha ao ler politica://uso: {exc}") from exc
        return extrair_versao_politica(_texto_do_recurso(resultado))


# Preenchido no ciclo de vida do processo. Testes podem substituir este objeto.
HOST: HostMcp | None = None


async def chamar_mcp(
    argumentos: dict,
    *,
    input_responses: dict | None = None,
    request_state: str | None = None,
    traceparent: str | None = None,
):
    """Chama reservar_sala no cliente MCP que permanece aberto."""
    if HOST is None:
        raise DescobertaFalhou("cliente MCP ainda nao conectado")
    return await HOST.reservar(
        argumentos,
        input_responses=input_responses,
        request_state=request_state,
        traceparent=traceparent,
    )


async def ler_versao_politica(traceparent: str | None) -> str:
    """Le a versao efetivamente declarada em politica://uso."""
    if HOST is None:
        raise PoliticaIlegivel("cliente MCP ainda nao conectado para ler politica://uso")
    return await HOST.versao_politica(traceparent)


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


def _concluir(task: dict, estruturado: dict, versao_politica: str) -> None:
    """Marca a Task como concluida e produz o artifact `reserva`.

    `politica` e a versao lida de politica://uso, nao o campo devolvido pela tool.
    """
    task["state"] = "TASK_STATE_COMPLETED"
    # Exatamente seis chaves, nesta ordem; sem reservado/motivo.
    reserva = {
        "reserva": estruturado.get("reserva"),
        "sala": estruturado.get("sala"),
        "inicio": estruturado.get("inicio"),
        "fim": estruturado.get("fim"),
        "responsavel": estruturado.get("responsavel"),
        "politica": versao_politica,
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


def _falhar(task: dict, texto: str) -> None:
    task["state"] = "TASK_STATE_FAILED"
    task["pendente"] = None
    _msg_do_agente(task, texto)


async def _versao_ou_falha(task: dict, traceparent: str | None) -> str | None:
    """Le politica://uso. Em falha, a Task termina sem versao de fallback."""
    try:
        return await ler_versao_politica(traceparent)
    except PoliticaIlegivel as exc:
        _falhar(task, str(exc))
        return None


def _aplicar_resultado_inicial(task: dict, resultado, argumentos: dict, versao_politica: str) -> None:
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
        _concluir(task, dados["estruturado"], versao_politica)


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
    # A leitura pertence a esta Task e carrega o traceparent dela. Se falhar,
    # nao ha tools/call e nao ha versao inventada.
    versao = await _versao_ou_falha(task, traceparent)
    if versao is None:
        return rpc_resultado(rpc_id, {"task": task_para_dict(task)})
    try:
        resultado = await chamar_mcp(argumentos, traceparent=traceparent)
    except DescobertaFalhou as exc:
        _falhar(task, str(exc))
        return rpc_resultado(rpc_id, {"task": task_para_dict(task)})
    _aplicar_resultado_inicial(task, resultado, argumentos, versao)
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
        # A ponte repassa a recusa ao MCP (decline), com o requestState selado
        # e um tools/call novo (outro id JSON-RPC no cliente que ficou aberto).
        try:
            await chamar_mcp(
                argumentos,
                input_responses={chave: {"action": "decline"}},
                request_state=estado,
                traceparent=traceparent,
            )
        except DescobertaFalhou as exc:
            _falhar(task, str(exc))
            return rpc_resultado(rpc_id, {"task": task_para_dict(task)})
        task["state"] = "TASK_STATE_CANCELED"
        task["pendente"] = None
        _msg_do_agente(task, "Reserva recusada; nada foi reservado.")
    elif escolha in pendente["enum"]:
        # Rele a politica nesta retomada, com o traceparent desta mensagem.
        # O artifact usa essa leitura, nao a versao que a tool tenha devolvido.
        versao = await _versao_ou_falha(task, traceparent)
        if versao is None:
            return rpc_resultado(rpc_id, {"task": task_para_dict(task)})
        try:
            resultado = await chamar_mcp(
                argumentos,
                input_responses={chave: {"action": "accept", "content": {"sala": escolha}}},
                request_state=estado,
                traceparent=traceparent,
            )
        except DescobertaFalhou as exc:
            _falhar(task, str(exc))
            return rpc_resultado(rpc_id, {"task": task_para_dict(task)})
        tipo, dados = classificar(resultado)
        if tipo == "completo":
            _concluir(task, dados["estruturado"], versao)
        elif tipo == "erro":
            _falhar(task, dados["texto"])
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


@asynccontextmanager
async def ciclo_de_vida(_app):
    """Sobe um unico cliente MCP antes de atender A2A e fecha ao encerrar."""
    global HOST
    host = HostMcp()
    await host.conectar()
    HOST = host
    try:
        yield
    finally:
        await host.fechar()
        if HOST is host:
            HOST = None


app = Starlette(
    routes=[
        Route("/.well-known/agent-card.json", agent_card, methods=["GET"]),
        Route("/a2a", a2a, methods=["POST"]),
    ],
    lifespan=ciclo_de_vida,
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
