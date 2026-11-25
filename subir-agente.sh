#!/usr/bin/env bash
# Sobe o agente A2A da Central de Salas (JSON-RPC na porta 7300, /a2a; Agent Card
# em /.well-known/agent-card.json). O agente e host MCP por dentro: ele consome o
# servidor MCP indicado por MCP_URL, que precisa estar no ar.
set -euo pipefail

RAIZ="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$RAIZ"

# Ativa o venv compartilhado se existir (criado com: python -m venv .venv).
if [[ -f ".venv/bin/activate" ]]; then
  # shellcheck disable=SC1091
  source .venv/bin/activate
fi

export AGENT_HOST="${AGENT_HOST:-127.0.0.1}"
export AGENT_PORT="${AGENT_PORT:-7300}"
export MCP_URL="${MCP_URL:-http://127.0.0.1:7301/mcp}"
# URL anunciada no Agent Card (ajuste se publicar atras de proxy/outro host).
export AGENT_PUBLIC_URL="${AGENT_PUBLIC_URL:-http://${AGENT_HOST}:${AGENT_PORT}}"

exec python agente/agente.py
