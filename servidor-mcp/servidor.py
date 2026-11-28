#!/usr/bin/env python3
"""Servidor MCP da Central de Salas (Hill Valley Tech).

Expoe as capacidades do dominio de salas por Streamable HTTP (porta 7301,
endpoint /mcp), usando o SDK oficial `mcp` (v2). O ciclo MRTR (input_required
+ requestState selado) e implementado via resolvers (`Resolve` + `Elicit`): o
servidor NAO abre canal de volta para o cliente, ele termina a resposta pedindo
informacao e retoma quando o cliente reenvia o request com um id novo.

Rode como `python servidor.py` (modulo __main__) para que a chave do resolver
fique `__main__:escolha_de_sala`, igual aos exemplos de wire do starter.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, create_model

from mcp.server.context import ServerMiddleware
from mcp.server.mcpserver import (
    AcceptedElicitation,
    Context,
    DeclinedElicitation,
    CancelledElicitation,
    Elicit,
    ElicitationResult,
    MCPServer,
    RequestStateSecurity,
    Resolve,
)
from mcp.server.mcpserver.exceptions import ToolError

# --------------------------------------------------------------------------- #
# Dados do dominio (entregues prontos no starter; nunca sao modificados)
# --------------------------------------------------------------------------- #
RAIZ = Path(__file__).resolve().parent.parent
DADOS = RAIZ / "dados"

SALAS: list[dict[str, Any]] = json.loads((DADOS / "salas.json").read_text(encoding="utf-8"))
SALAS_POR_ID = {s["id"]: s for s in SALAS}
POLITICA_TEXTO = (DADOS / "politica-de-uso.md").read_text(encoding="utf-8")

# Estado em memoria, vivo por toda a execucao do processo. As reservas criadas
# por um cliente valem para os proximos (o servidor MCP e compartilhado).
RESERVAS: list[dict[str, str]] = json.loads((DADOS / "reservas.json").read_text(encoding="utf-8"))

JANELA_INICIO = 8 * 60      # 08:00 em minutos
JANELA_FIM = 20 * 60        # 20:00 em minutos
DURACAO_MAX = timedelta(hours=2)

ERRO_SALA = "Sala inexistente: {sala}"
ERRO_JANELA = "Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00"
ERRO_DURACAO = "Duracao acima do limite: a politica permite no maximo 2 horas"
ERRO_INTERVALO = "Intervalo invalido: fim deve ser posterior a inicio"
ERRO_SEM_ALTERNATIVA = "Sem alternativas disponiveis no intervalo"

log = logging.getLogger("central-de-salas")


# --------------------------------------------------------------------------- #
# Regras de negocio puras
# --------------------------------------------------------------------------- #
def _parse(iso: str) -> datetime:
    return datetime.fromisoformat(iso)


def _minutos_locais(dt: datetime) -> int:
    return dt.hour * 60 + dt.minute


def validar_pedido(sala: str, inicio: str, fim: str) -> tuple[datetime, datetime]:
    """Ordem: sala existe -> intervalo valido -> janela -> duracao.

    Levanta ToolError com a mensagem exata da politica; o SDK a devolve como
    resultado isError (resultType complete, isError true).
    """
    if sala not in SALAS_POR_ID:
        raise ToolError(ERRO_SALA.format(sala=sala))
    ini, f = _parse(inicio), _parse(fim)
    if f <= ini:
        raise ToolError(ERRO_INTERVALO)
    if _minutos_locais(ini) < JANELA_INICIO or _minutos_locais(f) > JANELA_FIM:
        raise ToolError(ERRO_JANELA)
    if f - ini > DURACAO_MAX:
        raise ToolError(ERRO_DURACAO)
    return ini, f


def _sobrepoe(a_ini: datetime, a_fim: datetime, b_ini: str, b_fim: str) -> bool:
    return a_ini < _parse(b_fim) and _parse(b_ini) < a_fim


def conflitos_de(sala: str, ini: datetime, fim: datetime) -> list[dict[str, str]]:
    return [r for r in RESERVAS if r["sala"] == sala and _sobrepoe(ini, fim, r["inicio"], r["fim"])]


def alternativas_de(sala: str, ini: datetime, fim: datetime) -> list[str]:
    """Salas livres no intervalo com capacidade >= a da sala pedida.

    Ordenadas por capacidade crescente, empate por id em ordem alfabetica,
    no maximo 3. A sala pedida fica naturalmente de fora (esta ocupada).
    """
    cap_min = SALAS_POR_ID[sala]["capacidade"]
    candidatas = [
        s for s in SALAS
        if s["id"] != sala
        and s["capacidade"] >= cap_min
        and not conflitos_de(s["id"], ini, fim)
    ]
    candidatas.sort(key=lambda s: (s["capacidade"], s["id"]))
    return [s["id"] for s in candidatas[:3]]


def _proximo_id() -> str:
    numeros = [int(r["id"].split("-")[1]) for r in RESERVAS if r["id"].startswith("res-")]
    return f"res-{(max(numeros) + 1 if numeros else 1):04d}"


def versao_declarada_na_politica(texto: str) -> str:
    """Le `versao: <valor>` da primeira linha do texto de politica://uso.

    O valor nao fica fixo no codigo. Se a primeira linha nao tiver esse
    formato, a reserva falha com ToolError em vez de inventar uma versao.
    """
    primeira = texto.splitlines()[0].strip() if texto and texto.strip() else ""
    prefixo = "versao:"
    if not primeira.startswith(prefixo):
        raise ToolError(
            "politica://uso ilegivel: a primeira linha deve ter o formato 'versao: <valor>'"
        )
    valor = primeira[len(prefixo):].strip()
    if not valor:
        raise ToolError("politica://uso ilegivel: versao vazia na primeira linha")
    return valor


# --------------------------------------------------------------------------- #
# Esquemas de saida (outputSchema). A ordem dos campos e preservada no texto.
# --------------------------------------------------------------------------- #
class SalaOut(BaseModel):
    id: str
    nome: str
    capacidade: int
    recursos: list[str]


class ListaDeSalas(BaseModel):
    salas: list[SalaOut]


class ConflitoOut(BaseModel):
    id: str
    inicio: str
    fim: str
    responsavel: str


class Disponibilidade(BaseModel):
    sala: str
    livre: bool
    conflitos: list[ConflitoOut]


class ReservaOut(BaseModel):
    reserva: str | None = None
    reservado: bool = True
    sala: str | None = None
    inicio: str | None = None
    fim: str | None = None
    responsavel: str | None = None
    politica: str | None = None
    motivo: str | None = None


# Sentinela: o resolver decidiu que a sala pedida esta livre, basta reservar
# o pedido original sem perguntar nada.
_RESERVAR_ORIGINAL = object()


def _schema_escolha(alternativas: list[str]) -> type[BaseModel]:
    """Modelo pydantic dinamico cujo unico campo `sala` e um enum com as
    alternativas calculadas. Rende em requestedSchema com properties.sala.enum.
    """
    return create_model(
        "EscolhaDeSala",
        sala=(
            Literal[tuple(alternativas)],  # type: ignore[valid-type]
            Field(description="Sala alternativa escolhida"),
        ),
    )


# --------------------------------------------------------------------------- #
# Servidor MCP
# --------------------------------------------------------------------------- #
def _segredo_request_state() -> bytes:
    segredo = os.environ.get("REQUEST_STATE_SECRET")
    if not segredo:
        raise SystemExit(
            "REQUEST_STATE_SECRET nao definido. Gere um com:\n"
            '  python -c "import secrets; print(secrets.token_hex(32))"\n'
            "e exporte antes de subir o servidor."
        )
    bruto = segredo.encode("utf-8")
    if len(bruto) < 32:
        raise SystemExit("REQUEST_STATE_SECRET precisa de no minimo 32 bytes de aleatoriedade.")
    return bruto


class LogTraceparent:
    """Middleware de contexto: loga metodo, id e traceparent no stderr.

    E o instrumento de depuracao do desafio: o trace-id impresso pelo validador
    aparece aqui, provando a propagacao do traceparent pelo agente.
    """

    async def __call__(self, ctx, call_next):  # type: ignore[no-untyped-def]
        meta = getattr(ctx, "meta", None)
        traceparent = None
        if meta is not None:
            dump = meta.model_dump(by_alias=True) if hasattr(meta, "model_dump") else dict(meta)
            traceparent = dump.get("traceparent")
        params = ctx.params if isinstance(getattr(ctx, "params", None), Mapping) else {}
        argumentos = params.get("arguments") if isinstance(params.get("arguments"), Mapping) else {}
        nome = params.get("name") or params.get("uri") or "-"
        if ctx.method == "tools/call":
            # A retomada MRTR reenvia inputResponses. O id JSON-RPC desta linha
            # tem de ser outro, diferente do tools/call inicial da mesma sala.
            fase = "retomada" if params.get("inputResponses") else "inicial"
        else:
            fase = "-"
        sala = argumentos.get("sala") or "-"
        inicio = argumentos.get("inicio") or "-"
        # Nao registra requestState: ele e opaco e segue protegido pelo segredo.
        log.info(
            "MCP <- metodo=%s id=%s nome=%s fase=%s sala=%s inicio=%s traceparent=%s",
            ctx.method,
            ctx.request_id,
            nome,
            fase,
            sala,
            inicio,
            traceparent,
        )
        return await call_next(ctx)


server: MCPServer = MCPServer(
    name="central-de-salas",
    version="1.0.0",
    request_state_security=RequestStateSecurity(keys=[_segredo_request_state()]),
    middleware=[LogTraceparent()],
)


@server.tool(description="Lista todas as salas com capacidade e recursos.")
def listar_salas() -> ListaDeSalas:
    return ListaDeSalas(salas=[SalaOut(**s) for s in SALAS])


@server.tool(description="Diz se uma sala esta livre no intervalo, e quais reservas conflitam.")
def consultar_disponibilidade(sala: str, inicio: str, fim: str) -> Disponibilidade:
    ini, f = validar_pedido(sala, inicio, fim)
    conflitos = conflitos_de(sala, ini, f)
    return Disponibilidade(
        sala=sala,
        livre=not conflitos,
        conflitos=[
            ConflitoOut(id=c["id"], inicio=c["inicio"], fim=c["fim"], responsavel=c["responsavel"])
            for c in conflitos
        ],
    )


def escolha_de_sala(sala: str, inicio: str, fim: str, ctx: Context) -> Any:
    """Resolver do MRTR. Roda antes do corpo da tool em cada rodada.

    - valida o pedido (mensagens exatas da politica);
    - se a sala esta livre, devolve a sentinela (reservar o original);
    - se ha conflito sem alternativa, levanta ToolError;
    - se ha conflito com alternativas, devolve Elicit -> o framework encerra a
      resposta com input_required e o requestState selado. No retry, o framework
      restaura a resposta do cliente a partir do requestState e injeta aqui.
    """
    ini, f = validar_pedido(sala, inicio, fim)
    if not conflitos_de(sala, ini, f):
        return _RESERVAR_ORIGINAL
    alternativas = alternativas_de(sala, ini, f)
    if not alternativas:
        raise ToolError(ERRO_SEM_ALTERNATIVA)
    return Elicit(
        "A sala pedida esta ocupada nesse intervalo. Escolha uma alternativa.",
        _schema_escolha(alternativas),
    )


@server.tool(description="Reserva uma sala. Se o intervalo estiver ocupado, pergunta qual alternativa usar.")
def reservar_sala(
    sala: str,
    inicio: str,
    fim: str,
    responsavel: str,
    escolha: Annotated[ElicitationResult[Any], Resolve(escolha_de_sala)],
) -> ReservaOut:
    # Recusa (decline/cancel) do cliente: conclui sem reservar, sem isError.
    if isinstance(escolha, (DeclinedElicitation, CancelledElicitation)):
        return ReservaOut(reservado=False, motivo="recusado")

    # Aceite. data e a sentinela (sala livre) ou o modelo com a sala escolhida.
    dados = escolha.data
    if dados is _RESERVAR_ORIGINAL:
        sala_final = sala
    else:
        sala_final = dados.sala

    # A versao sai da primeira linha do recurso, antes de gravar a reserva.
    versao = versao_declarada_na_politica(POLITICA_TEXTO)
    reserva = {
        "id": _proximo_id(),
        "sala": sala_final,
        "inicio": inicio,
        "fim": fim,
        "responsavel": responsavel,
    }
    RESERVAS.append(reserva)
    return ReservaOut(
        reserva=reserva["id"],
        reservado=True,
        sala=sala_final,
        inicio=inicio,
        fim=fim,
        responsavel=responsavel,
        politica=versao,
        motivo=None,
    )


@server.resource("politica://uso", mime_type="text/markdown")
def politica_de_uso() -> str:
    return POLITICA_TEXTO


def main() -> None:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(name)s %(message)s")
    host = os.environ.get("MCP_HOST", "127.0.0.1")
    port = int(os.environ.get("MCP_PORT", "7301"))
    log.info("subindo servidor MCP em http://%s:%d/mcp", host, port)
    server.run(
        transport="streamable-http",
        host=host,
        port=port,
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
    )


if __name__ == "__main__":
    main()
