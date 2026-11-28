#!/usr/bin/env python3
"""Regressao dos tres pontos corrigidos.

Cobre, sem alterar dados/:
- tools/list antes do primeiro tools/call e selecao real da ferramenta;
- versao do artifact lida de politica://uso, inclusive com texto diferente do arquivo;
- ids distintos entre o tools/call inicial e o retry, no cliente e no stderr do MCP;
- duas Tasks pausadas, escolha invalida, recusa e requestState intacto.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
PYTHON = Path(sys.executable)
DIA = "2026-11-03"


def carregar_modulo(nome: str, caminho: Path):
    spec = importlib.util.spec_from_file_location(nome, caminho)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"nao consegui carregar {caminho}")
    modulo = importlib.util.module_from_spec(spec)
    sys.modules[nome] = modulo
    spec.loader.exec_module(modulo)
    return modulo


agente = carregar_modulo("agente_central", ROOT / "agente" / "agente.py")


def _versao_do_arquivo() -> str:
    texto = (ROOT / "dados" / "politica-de-uso.md").read_text(encoding="utf-8")
    return texto.splitlines()[0].split(":", 1)[1].strip()


class SessaoFalsa:
    """Sessao MCP em memoria. O id sobe a cada metodo, como o dispatcher real."""

    def __init__(self, texto: str = "versao: 2099-07-04\n\n- regra de teste\n") -> None:
        self.texto = texto
        self.ferramentas = ["listar_salas", "consultar_disponibilidade", "reservar_sala"]
        self.eventos: list[dict] = []
        self._seq = 0
        self.falha_leitura: str | None = None

    def _marcar(self, metodo: str, **extra) -> dict:
        self._seq += 1
        evento = {"metodo": metodo, "id": self._seq, **extra}
        self.eventos.append(evento)
        return evento

    async def list_tools(self):
        self._marcar("tools/list")
        return SimpleNamespace(tools=[SimpleNamespace(name=nome) for nome in self.ferramentas])

    async def read_resource(self, uri: str, **kwargs):
        self._marcar("resources/read", uri=uri, meta=kwargs.get("meta"))
        if self.falha_leitura:
            raise RuntimeError(self.falha_leitura)
        return SimpleNamespace(contents=[SimpleNamespace(text=self.texto, uri=uri)])

    async def call_tool(self, nome: str, argumentos: dict, **kwargs):
        evento = self._marcar(
            "tools/call",
            nome=nome,
            argumentos=dict(argumentos),
            input_responses=kwargs.get("input_responses"),
            request_state=kwargs.get("request_state"),
            meta=kwargs.get("meta"),
        )
        respostas = kwargs.get("input_responses")
        if respostas:
            acao = next(iter(respostas.values()))
            if acao.get("action") == "decline":
                return SimpleNamespace(
                    input_requests=None,
                    is_error=False,
                    structured_content={"reservado": False, "motivo": "recusado", "politica": "VERSAO-FIXA-DA-TOOL"},
                    content=[],
                )
            return SimpleNamespace(
                input_requests=None,
                is_error=False,
                structured_content={
                    "reserva": f"res-{evento['id']:04d}",
                    "sala": acao.get("content", {}).get("sala"),
                    "inicio": argumentos.get("inicio"),
                    "fim": argumentos.get("fim"),
                    "responsavel": argumentos.get("responsavel"),
                    "politica": "VERSAO-FIXA-DA-TOOL",
                },
                content=[],
            )
        if argumentos.get("sala") == "sala-livre":
            return SimpleNamespace(
                input_requests=None,
                is_error=False,
                structured_content={
                    "reserva": "res-livre",
                    "sala": "sala-livre",
                    "inicio": argumentos.get("inicio"),
                    "fim": argumentos.get("fim"),
                    "responsavel": argumentos.get("responsavel"),
                    "politica": "VERSAO-FIXA-DA-TOOL",
                },
                content=[],
            )
        if argumentos.get("sala") == "sala-delorean":
            return SimpleNamespace(
                input_requests=None,
                is_error=True,
                content=[SimpleNamespace(text="Sala inexistente: sala-delorean")],
            )
        params = SimpleNamespace(
            requested_schema={"properties": {"sala": {"enum": ["sala-fusca", "sala-mirante"]}}}
        )
        return SimpleNamespace(
            input_requests={"__main__:escolha_de_sala": SimpleNamespace(params=params)},
            request_state=f"estado-{evento['id']}",
            is_error=False,
            content=[],
        )


def corpo_de(resposta) -> dict:
    return json.loads(resposta.body)


def tarefa_de(resposta) -> dict:
    return corpo_de(resposta)["result"]["task"]


def estado_de(resposta) -> str:
    return tarefa_de(resposta)["status"]["state"]


def artifact_de(resposta) -> dict:
    partes = tarefa_de(resposta)["artifacts"][0]["parts"]
    return json.loads(partes[0]["text"])


class RegressaoDoAgente(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        agente.TASKS.clear()
        self.sessao = SessaoFalsa()
        self.host = agente.HostMcp()
        self.host._sessao = self.sessao
        agente.HOST = self.host

    def chamadas(self) -> list[dict]:
        return [evento for evento in self.sessao.eventos if evento["metodo"] == "tools/call"]

    async def test_tools_list_escolhe_a_ferramenta_antes_do_call(self) -> None:
        nome = await self.host._selecionar_ferramenta()
        self.assertEqual(nome, "reservar_sala")
        self.assertEqual(self.sessao.eventos[0]["metodo"], "tools/list")

        await agente.novo_task(
            1,
            "reservar sala=sala-livre inicio=2026-11-03T09:00:00-03:00 fim=2026-11-03T10:00:00-03:00 responsavel=Doc",
            "msg-1",
            "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-bbbbbbbbbbbbbbbb-01",
        )
        metodos = [evento["metodo"] for evento in self.sessao.eventos]
        self.assertLess(metodos.index("tools/list"), metodos.index("tools/call"))
        self.assertEqual(self.chamadas()[0]["nome"], "reservar_sala")
        self.assertEqual(
            self.chamadas()[0]["meta"],
            {"traceparent": "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-bbbbbbbbbbbbbbbb-01"},
        )

    async def test_tools_list_sem_a_ferramenta_falha_sem_sucesso_falso(self) -> None:
        self.sessao.ferramentas = ["listar_salas"]
        with self.assertRaises(agente.DescobertaFalhou) as ctx:
            await self.host._selecionar_ferramenta()
        self.assertIn("reservar_sala", str(ctx.exception))
        self.assertNotIn("tools/call", [evento["metodo"] for evento in self.sessao.eventos])

    async def test_fixture_9999_vai_para_o_artifact(self) -> None:
        self.sessao.texto = "versao: 9999-01-01\n\n- copia temporaria de teste\n"
        resposta = await agente.novo_task(
            1,
            "reservar sala=sala-livre inicio=2026-11-03T11:00:00-03:00 fim=2026-11-03T12:00:00-03:00 responsavel=Doc",
            "msg-9999",
            None,
        )
        self.assertEqual(artifact_de(resposta)["politica"], "9999-01-01")
        self.assertNotEqual(artifact_de(resposta)["politica"], "VERSAO-FIXA-DA-TOOL")

    async def test_artifact_usa_a_versao_lida_e_nao_a_da_tool(self) -> None:
        self.sessao.texto = "versao: 1985-10-26\n\n- outra politica\n"
        resposta = await agente.novo_task(
            1,
            "reservar sala=sala-livre inicio=2026-11-03T09:00:00-03:00 fim=2026-11-03T10:00:00-03:00 responsavel=Doc",
            "msg-1",
            "00-cccccccccccccccccccccccccccccccc-dddddddddddddddd-01",
        )
        reserva = artifact_de(resposta)
        self.assertEqual(reserva["politica"], "1985-10-26")
        self.assertNotEqual(reserva["politica"], "VERSAO-FIXA-DA-TOOL")
        self.assertEqual(tarefa_de(resposta)["artifacts"][0]["name"], "reserva")
        leitura = next(evento for evento in self.sessao.eventos if evento["metodo"] == "resources/read")
        self.assertEqual(leitura["uri"], "politica://uso")
        self.assertEqual(
            leitura["meta"],
            {"traceparent": "00-cccccccccccccccccccccccccccccccc-dddddddddddddddd-01"},
        )
        self.assertNotIn("requestState", resposta.body.decode())

    async def test_politica_ilegivel_falha_sem_fallback_e_sem_reservar(self) -> None:
        self.sessao.texto = "sem o formato esperado\n"
        resposta = await agente.novo_task(
            1,
            "reservar sala=sala-livre inicio=2026-11-03T09:00:00-03:00 fim=2026-11-03T10:00:00-03:00 responsavel=Doc",
            "msg-1",
            None,
        )
        self.assertEqual(estado_de(resposta), "TASK_STATE_FAILED")
        mensagem = tarefa_de(resposta)["status"]["message"]["parts"][0]["text"]
        self.assertIn("versao:", mensagem)
        self.assertEqual(self.chamadas(), [])
        self.assertEqual(tarefa_de(resposta)["artifacts"], [])

    async def test_falha_de_leitura_nao_inventa_versao(self) -> None:
        self.sessao.falha_leitura = "conexao recusada"
        resposta = await agente.novo_task(
            1,
            "reservar sala=sala-livre inicio=2026-11-03T09:00:00-03:00 fim=2026-11-03T10:00:00-03:00 responsavel=Doc",
            "msg-1",
            None,
        )
        self.assertEqual(estado_de(resposta), "TASK_STATE_FAILED")
        self.assertIn("Falha ao ler politica://uso", tarefa_de(resposta)["status"]["message"]["parts"][0]["text"])
        self.assertEqual(self.chamadas(), [])

    async def test_retomada_tem_id_novo_e_preserva_estado(self) -> None:
        abertura = await agente.novo_task(
            1,
            "reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 fim=2026-11-03T15:00:00-03:00 responsavel=Marty",
            "msg-1",
            "00-11111111111111111111111111111111-2222222222222222-01",
        )
        self.assertEqual(estado_de(abertura), "TASK_STATE_INPUT_REQUIRED")
        task_id = tarefa_de(abertura)["id"]
        inicial = self.chamadas()[-1]

        invalida = await agente.continuar_task(2, task_id, "escolha=sala-aquario", "msg-2", None)
        self.assertEqual(estado_de(invalida), "TASK_STATE_INPUT_REQUIRED")
        self.assertEqual(len(self.chamadas()), 1)

        self.sessao.texto = "versao: 1955-11-05\n\n- ainda outra\n"
        conclusao = await agente.continuar_task(
            3,
            task_id,
            "escolha=sala-fusca",
            "msg-3",
            "00-33333333333333333333333333333333-4444444444444444-01",
        )
        self.assertEqual(estado_de(conclusao), "TASK_STATE_COMPLETED")
        reserva = artifact_de(conclusao)
        self.assertEqual(reserva["politica"], "1955-11-05")
        self.assertEqual(reserva["sala"], "sala-fusca")
        retry = self.chamadas()[-1]
        self.assertNotEqual(inicial["id"], retry["id"])
        self.assertEqual(retry["request_state"], f"estado-{inicial['id']}")
        self.assertEqual(retry["request_state"], "estado-" + str(inicial["id"]))
        chave = next(iter(retry["input_responses"]))
        self.assertEqual(chave, "__main__:escolha_de_sala")
        self.assertEqual(retry["input_responses"][chave]["action"], "accept")
        self.assertEqual(retry["input_responses"][chave]["content"], {"sala": "sala-fusca"})
        self.assertEqual(
            retry["meta"],
            {"traceparent": "00-33333333333333333333333333333333-4444444444444444-01"},
        )
        self.assertNotIn(retry["request_state"], conclusao.body.decode())

    async def test_recusa_reenvia_o_mesmo_estado(self) -> None:
        abertura = await agente.novo_task(
            1,
            "reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 fim=2026-11-03T15:00:00-03:00 responsavel=Biff",
            "msg-1",
            None,
        )
        task_id = tarefa_de(abertura)["id"]
        inicial = self.chamadas()[-1]
        recusa = await agente.continuar_task(2, task_id, "escolha=recusar", "msg-2", None)
        self.assertEqual(estado_de(recusa), "TASK_STATE_CANCELED")
        retry = self.chamadas()[-1]
        self.assertNotEqual(inicial["id"], retry["id"])
        self.assertEqual(retry["request_state"], f"estado-{inicial['id']}")
        acao = next(iter(retry["input_responses"].values()))
        self.assertEqual(acao, {"action": "decline"})

    async def test_duas_tasks_pausadas_nao_misturam_estado_nem_id(self) -> None:
        primeira = await agente.novo_task(
            1,
            "reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 fim=2026-11-03T15:00:00-03:00 responsavel=Lorraine",
            "msg-1",
            "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa1-bbbbbbbbbbbbbbb1-01",
        )
        segunda = await agente.novo_task(
            2,
            "reservar sala=sala-fusca inicio=2026-11-03T16:00:00-03:00 fim=2026-11-03T17:00:00-03:00 responsavel=George",
            "msg-2",
            "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa2-bbbbbbbbbbbbbbb2-01",
        )
        self.assertEqual(estado_de(primeira), "TASK_STATE_INPUT_REQUIRED")
        self.assertEqual(estado_de(segunda), "TASK_STATE_INPUT_REQUIRED")
        id_a = tarefa_de(primeira)["id"]
        id_b = tarefa_de(segunda)["id"]
        call_a, call_b = self.chamadas()
        self.assertNotEqual(call_a["id"], call_b["id"])
        self.assertNotEqual(f"estado-{call_a['id']}", f"estado-{call_b['id']}")

        self.sessao.texto = "versao: 2015-10-21\n\n"
        resp_a = await agente.continuar_task(3, id_a, "escolha=sala-fusca", "msg-3", None)
        resp_b = await agente.continuar_task(4, id_b, "escolha=sala-mirante", "msg-4", None)
        art_a, art_b = artifact_de(resp_a), artifact_de(resp_b)
        self.assertEqual(art_a["sala"], "sala-fusca")
        self.assertEqual(art_a["inicio"], "2026-11-03T14:00:00-03:00")
        self.assertEqual(art_b["sala"], "sala-mirante")
        self.assertEqual(art_b["inicio"], "2026-11-03T16:00:00-03:00")
        self.assertNotEqual(art_a["reserva"], art_b["reserva"])
        self.assertEqual(art_a["politica"], "2015-10-21")
        self.assertEqual(art_b["politica"], "2015-10-21")
        retry_a, retry_b = self.chamadas()[-2:]
        self.assertEqual(retry_a["request_state"], f"estado-{call_a['id']}")
        self.assertEqual(retry_b["request_state"], f"estado-{call_b['id']}")
        ids = {call_a["id"], call_b["id"], retry_a["id"], retry_b["id"]}
        self.assertEqual(len(ids), 4)

    def test_extrair_versao_so_da_primeira_linha(self) -> None:
        self.assertEqual(
            agente.extrair_versao_politica("versao: 2099-01-02\nversao: 1999-01-01\n"),
            "2099-01-02",
        )
        with self.assertRaises(agente.PoliticaIlegivel):
            agente.extrair_versao_politica("versao:\n")
        with self.assertRaises(agente.PoliticaIlegivel):
            agente.extrair_versao_politica("")


class RegressaoDoServidor(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        os.environ["REQUEST_STATE_SECRET"] = secrets.token_hex(32)
        cls.servidor = carregar_modulo("servidor_central", ROOT / "servidor-mcp" / "servidor.py")

    def test_versao_sai_da_primeira_linha_e_nao_de_constante(self) -> None:
        self.assertFalse(hasattr(self.servidor, "POLITICA_VERSAO"))
        self.assertEqual(
            self.servidor.versao_declarada_na_politica("versao: 1885-09-02\n\n- texto\n"),
            "1885-09-02",
        )
        texto = (ROOT / "dados" / "politica-de-uso.md").read_text(encoding="utf-8")
        self.assertEqual(self.servidor.versao_declarada_na_politica(texto), _versao_do_arquivo())
        with self.assertRaises(self.servidor.ToolError):
            self.servidor.versao_declarada_na_politica("politica sem cabecalho\n")

    def test_ttl_de_producao_e_estado_expirado(self) -> None:
        from mcp.server.context import ServerRequestContext
        from mcp.server.request_state import RequestStateBoundary, RequestStateSecurity
        from mcp.shared.exceptions import MCPError

        fronteiras = [
            item for item in self.servidor.server._lowlevel_server.middleware
            if isinstance(item, RequestStateBoundary)
        ]
        self.assertEqual(len(fronteiras), 1)
        ttl_producao = fronteiras[0]._security.ttl
        self.assertGreaterEqual(ttl_producao, 5 * 60)
        self.assertLessEqual(ttl_producao, 30 * 60)
        self.assertEqual(ttl_producao, 600.0)

        curta = RequestStateSecurity(keys=[b"k" * 32], ttl=0.05, bind_principal=lambda _ctx: None, audience="central-de-salas")
        fronteira = RequestStateBoundary(curta, default_audience="central-de-salas")
        params = {
            "name": "reservar_sala",
            "arguments": {"sala": "sala-garagem", "inicio": "a", "fim": "b", "responsavel": "Doc"},
        }
        ctx = ServerRequestContext(
            session=None,
            lifespan_context={},
            protocol_version="2026-07-28",
            method="tools/call",
            params=params,
            request_id="ttl",
        )
        selado = fronteira._seal(ctx, "estado-opaco")
        time.sleep(0.08)
        ctx.params = {**params, "requestState": selado}
        with self.assertRaises(MCPError) as ctx_erro:
            fronteira._unseal(ctx)
        self.assertEqual(ctx_erro.exception.code, -32602)


def _porta_livre(porta: int) -> bool:
    with socket.socket() as sock:
        sock.settimeout(0.2)
        return sock.connect_ex(("127.0.0.1", porta)) != 0


def _esperar_url(url: str, proc: subprocess.Popen, timeout: float = 20) -> None:
    fim = time.time() + timeout
    ultimo = ""
    while time.time() < fim:
        if proc.poll() is not None:
            raise RuntimeError(f"processo encerrou com codigo {proc.returncode} antes de responder {url}")
        try:
            with urllib.request.urlopen(url, timeout=1) as resp:
                if resp.status == 200:
                    return
        except Exception as exc:  # noqa: BLE001 - a subida ainda nao terminou
            ultimo = str(exc)
            time.sleep(0.2)
    raise TimeoutError(f"sem resposta de {url}: {ultimo}")


def _drenar(stream, destino: list[str]) -> None:
    for linha in iter(stream.readline, ""):
        destino.append(linha)


def _encerrar(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    os.killpg(proc.pid, signal.SIGTERM)
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)
    if proc.stderr is not None:
        proc.stderr.close()


def _post(url: str, corpo: dict, traceparent: str | None = None) -> dict:
    cabecalhos = {"Content-Type": "application/json"}
    if traceparent:
        cabecalhos["traceparent"] = traceparent
    req = urllib.request.Request(url, data=json.dumps(corpo).encode(), headers=cabecalhos, method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode())


def _enviar(url: str, texto: str, task_id: str | None = None, traceparent: str | None = None) -> dict:
    mensagem: dict = {
        "messageId": f"msg-{secrets.token_hex(4)}",
        "role": "ROLE_USER",
        "parts": [{"text": texto}],
    }
    if task_id:
        mensagem["taskId"] = task_id
    return _post(url, {"jsonrpc": "2.0", "id": secrets.token_hex(4), "method": "SendMessage", "params": {"message": mensagem}}, traceparent)


def _estado(resposta: dict) -> str:
    return resposta["result"]["task"]["status"]["state"]


def _artifact(resposta: dict) -> dict:
    partes = resposta["result"]["task"]["artifacts"][0]["parts"]
    return json.loads(partes[0]["text"])


LINHA_MCP = re.compile(
    r"MCP <- metodo=(?P<metodo>\S+) id=(?P<id>\S+) nome=(?P<nome>\S+) "
    r"fase=(?P<fase>\S+) sala=(?P<sala>\S+) inicio=(?P<inicio>\S+) traceparent=(?P<trace>\S+)"
)


class RegressaoNoFio(unittest.TestCase):
    """Sobe os dois processos e confere os ids reais no stderr do servidor MCP."""

    porta_mcp = 17301
    porta_agente = 17300

    def test_ids_reais_descoberta_e_politica_no_stderr(self) -> None:
        if not _porta_livre(self.porta_mcp) or not _porta_livre(self.porta_agente):
            self.fail(f"portas {self.porta_mcp}/{self.porta_agente} ocupadas; libere antes de repetir")

        segredo = secrets.token_hex(32)
        trace_id = secrets.token_hex(16)
        traceparent = f"00-{trace_id}-{secrets.token_hex(8)}-01"
        env_mcp = os.environ.copy()
        env_mcp["REQUEST_STATE_SECRET"] = segredo
        env_mcp["MCP_HOST"] = "127.0.0.1"
        env_mcp["MCP_PORT"] = str(self.porta_mcp)
        env_agente = os.environ.copy()
        env_agente["AGENT_HOST"] = "127.0.0.1"
        env_agente["AGENT_PORT"] = str(self.porta_agente)
        env_agente["AGENT_PUBLIC_URL"] = f"http://127.0.0.1:{self.porta_agente}"
        env_agente["MCP_URL"] = f"http://127.0.0.1:{self.porta_mcp}/mcp"

        log_mcp: list[str] = []
        log_agente: list[str] = []
        mcp = agente_proc = None
        try:
            mcp = subprocess.Popen(
                [str(PYTHON), "servidor-mcp/servidor.py"],
                cwd=ROOT,
                env=env_mcp,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            assert mcp.stderr is not None
            threading.Thread(target=_drenar, args=(mcp.stderr, log_mcp), daemon=True).start()
            fim = time.time() + 20
            while time.time() < fim and not any("subindo servidor MCP" in linha for linha in log_mcp):
                if mcp.poll() is not None:
                    self.fail("servidor MCP encerrou na subida:\n" + "".join(log_mcp))
                time.sleep(0.1)
            else:
                if not any("subindo servidor MCP" in linha for linha in log_mcp):
                    self.fail("servidor MCP nao anunciou a subida:\n" + "".join(log_mcp))

            agente_proc = subprocess.Popen(
                [str(PYTHON), "agente/agente.py"],
                cwd=ROOT,
                env=env_agente,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            assert agente_proc.stderr is not None
            threading.Thread(target=_drenar, args=(agente_proc.stderr, log_agente), daemon=True).start()
            try:
                _esperar_url(f"http://127.0.0.1:{self.porta_agente}/.well-known/agent-card.json", agente_proc)
            except Exception:
                self.fail("agente nao subiu:\n" + "".join(log_agente) + "\n--- mcp ---\n" + "".join(log_mcp))

            url = f"http://127.0.0.1:{self.porta_agente}/a2a"
            livre = _enviar(
                url,
                f"reservar sala=sala-aquario inicio={DIA}T09:00:00-03:00 fim={DIA}T10:00:00-03:00 responsavel=Doc",
                traceparent=traceparent,
            )
            self.assertEqual(_estado(livre), "TASK_STATE_COMPLETED", livre)
            self.assertEqual(_artifact(livre)["politica"], _versao_do_arquivo())
            self.assertNotIn("requestState", json.dumps(livre))

            pausa = _enviar(
                url,
                f"reservar sala=sala-garagem inicio={DIA}T14:00:00-03:00 fim={DIA}T15:00:00-03:00 responsavel=Marty",
                traceparent=traceparent,
            )
            self.assertEqual(_estado(pausa), "TASK_STATE_INPUT_REQUIRED", pausa)
            task_id = pausa["result"]["task"]["id"]
            invalida = _enviar(url, "escolha=sala-aquario", task_id=task_id)
            self.assertEqual(_estado(invalida), "TASK_STATE_INPUT_REQUIRED", invalida)
            ok = _enviar(url, "escolha=sala-fusca", task_id=task_id, traceparent=traceparent)
            self.assertEqual(_estado(ok), "TASK_STATE_COMPLETED", ok)
            self.assertEqual(_artifact(ok)["sala"], "sala-fusca")
            self.assertEqual(_artifact(ok)["politica"], _versao_do_arquivo())

            outra = _enviar(
                url,
                f"reservar sala=sala-fusca inicio={DIA}T16:00:00-03:00 fim={DIA}T17:00:00-03:00 responsavel=George",
            )
            self.assertEqual(_estado(outra), "TASK_STATE_INPUT_REQUIRED", outra)
            recusa = _enviar(url, "escolha=recusar", task_id=outra["result"]["task"]["id"])
            self.assertEqual(_estado(recusa), "TASK_STATE_CANCELED", recusa)

            eventos = [LINHA_MCP.search(linha).groupdict() for linha in log_mcp if LINHA_MCP.search(linha)]
            metodos = [evento["metodo"] for evento in eventos]
            self.assertIn("tools/list", metodos, log_mcp)
            self.assertIn("tools/call", metodos, log_mcp)
            self.assertLess(metodos.index("tools/list"), metodos.index("tools/call"), eventos)
            self.assertTrue(
                any(evento["metodo"] == "resources/read" and trace_id in evento["trace"] for evento in eventos),
                eventos,
            )

            def calls(sala: str, inicio: str, fase: str) -> list[str]:
                return [
                    evento["id"]
                    for evento in eventos
                    if evento["metodo"] == "tools/call"
                    and evento["nome"] == "reservar_sala"
                    and evento["sala"] == sala
                    and evento["inicio"] == inicio
                    and evento["fase"] == fase
                ]

            inicio_garagem = f"{DIA}T14:00:00-03:00"
            iniciais = calls("sala-garagem", inicio_garagem, "inicial")
            retomadas = calls("sala-garagem", inicio_garagem, "retomada")
            self.assertEqual(len(iniciais), 1, eventos)
            self.assertEqual(len(retomadas), 1, eventos)
            self.assertNotEqual(iniciais[0], retomadas[0])
            self.assertTrue(all(trace_id in evento["trace"] for evento in eventos if evento["sala"] == "sala-garagem"), eventos)
        finally:
            _encerrar(agente_proc)
            _encerrar(mcp)


class RegressaoDaCapability(unittest.TestCase):
    """O carimbo MCP do agente anuncia só elicitation.form e mantém os headers."""

    def test_capability_e_somente_form_e_os_headers_continuam(self) -> None:
        from mcp.client.session import ClientSession, _make_modern_stamp
        from mcp.shared.inbound import MCP_METHOD_HEADER, MCP_NAME_HEADER, MCP_PROTOCOL_VERSION_HEADER
        from mcp_types import CLIENT_CAPABILITIES_META_KEY

        class _Dispatcher:
            on_stream_exception = "ja-definido"

        sessao = ClientSession(
            dispatcher=_Dispatcher(),
            elicitation_callback=agente._callback_proibido,
            client_info=agente.CLIENTE,
        )
        agente._restringir_elicitation_a_form(sessao)
        caps = sessao._build_capabilities("2026-07-28").model_dump(
            by_alias=True, mode="json", exclude_none=True
        )
        self.assertEqual(caps, {"elicitation": {"form": {}}})
        self.assertIs(sessao._elicitation_callback, agente._callback_proibido)

        stamp = _make_modern_stamp(
            "2026-07-28",
            {"name": "agente-central-de-salas", "version": "1.0.0"},
            caps,
            lambda _nome, _args: {},
        )
        pedidos = [
            ("tools/list", {}, None),
            ("resources/read", {"uri": "politica://uso"}, "politica://uso"),
            ("tools/call", {"name": "reservar_sala", "arguments": {}}, "reservar_sala"),
        ]
        for metodo, params, nome in pedidos:
            data = {"method": metodo, "params": dict(params)}
            opts: dict = {}
            stamp(data, opts)
            meta = data["params"]["_meta"]
            self.assertEqual(
                meta[CLIENT_CAPABILITIES_META_KEY],
                {"elicitation": {"form": {}}},
                metodo,
            )
            headers = opts["headers"]
            self.assertEqual(headers[MCP_PROTOCOL_VERSION_HEADER], "2026-07-28", metodo)
            self.assertEqual(headers[MCP_METHOD_HEADER], metodo)
            if nome is None:
                self.assertNotIn(MCP_NAME_HEADER, headers)
            else:
                self.assertEqual(headers[MCP_NAME_HEADER], nome, metodo)

    def test_callback_nao_responde_a_elicitation(self) -> None:
        with self.assertRaises(RuntimeError):
            asyncio_run = __import__("asyncio").run
            asyncio_run(agente._callback_proibido(None, None))


if __name__ == "__main__":
    unittest.main()
