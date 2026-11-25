#!/usr/bin/env bash
# Sobe o servidor MCP da Central de Salas (Streamable HTTP, porta 7301, /mcp).
#
# Pre-requisito: REQUEST_STATE_SECRET exportado com >= 32 bytes de aleatoriedade.
# Gere um assim (NUNCA versione o valor):
#   export REQUEST_STATE_SECRET=$(python -c "import secrets; print(secrets.token_hex(32))")
set -euo pipefail

RAIZ="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$RAIZ"

if [[ -z "${REQUEST_STATE_SECRET:-}" ]]; then
  echo "ERRO: REQUEST_STATE_SECRET nao definido." >&2
  echo "Gere e exporte um segredo antes de subir o servidor:" >&2
  echo '  export REQUEST_STATE_SECRET=$(python -c "import secrets; print(secrets.token_hex(32))")' >&2
  exit 1
fi

# Ativa o venv compartilhado se existir (criado com: python -m venv .venv).
if [[ -f ".venv/bin/activate" ]]; then
  # shellcheck disable=SC1091
  source .venv/bin/activate
fi

export MCP_HOST="${MCP_HOST:-127.0.0.1}"
export MCP_PORT="${MCP_PORT:-7301}"

exec python servidor-mcp/servidor.py
