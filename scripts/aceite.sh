#!/usr/bin/env bash
# Roteiro manual de aceite. Exige os dois processos recem-iniciados.
# Usa curl e, se jq existir, jq. Sem jq, o Python 3 da biblioteca padrao le o JSON.
set -u

RAIZ="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$RAIZ"

BASE="${AGENTE_URL:-http://127.0.0.1:7300}"
TRACEPARENT="${TRACEPARENT:-00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01}"
FALHAS=0
DIR="$(mktemp -d)"
trap 'rm -rf "$DIR"' EXIT

if command -v jq >/dev/null 2>&1; then
  TEM_JQ=1
else
  TEM_JQ=0
fi

falha() {
  echo "FAIL $1: $2"
  FALHAS=$((FALHAS + 1))
}

ok() {
  echo "PASS $1"
}

py() {
  python3 -c "$1" "${@:2}"
}

enviar() {
  local id="$1" texto="$2" task_id="${3:-}" trace="${4:-}"
  local extra=""
  if [[ -n "$task_id" ]]; then
    extra=$(printf ', "taskId": "%s"' "$task_id")
  fi
  local corpo
  corpo=$(printf '{"jsonrpc":"2.0","id":"%s","method":"SendMessage","params":{"message":{"messageId":"msg-%s","role":"ROLE_USER","parts":[{"text":"%s"}]%s}}}' \
    "$id" "$id" "$texto" "$extra")
  local args=(-sS -D "$DIR/hdr-$id" -o "$DIR/body-$id" -H "Content-Type: application/json")
  if [[ -n "$trace" ]]; then
    args+=(-H "traceparent: $trace")
  fi
  if ! curl "${args[@]}" -d "$corpo" "$BASE/a2a"; then
    falha "$id" "curl falhou"
    return 1
  fi
  cat "$DIR/body-$id" >> "$DIR/todos.txt"
  printf '\n' >> "$DIR/todos.txt"
}

# 1. Agent Card
if ! curl -sS -D "$DIR/card.hdr" -o "$DIR/card.json" "$BASE/.well-known/agent-card.json"; then
  falha "01 card" "curl falhou"
else
  if [[ "$TEM_JQ" -eq 1 ]]; then
    binding=$(jq -r '.supportedInterfaces[] | select(.protocolBinding=="JSONRPC") | .protocolVersion' "$DIR/card.json" | head -1)
    skill=$(jq -r '.skills[].id' "$DIR/card.json")
  else
    binding=$(py 'import json,sys; c=json.load(open(sys.argv[1])); print(next(i["protocolVersion"] for i in c["supportedInterfaces"] if str(i.get("protocolBinding","")).upper().startswith("JSONRPC")))' "$DIR/card.json")
    skill=$(py 'import json,sys; c=json.load(open(sys.argv[1])); print(" ".join(s["id"] for s in c["skills"]))' "$DIR/card.json")
  fi
  if [[ "$binding" == 1.0* || "$binding" == "1.0" ]] && [[ "$skill" == *reservar-sala* ]]; then
    ok "01 agent card JSONRPC 1.0 e skill reservar-sala"
  else
    falha "01 agent card" "binding=$binding skill=$skill"
  fi
fi

# 2. Pausa sala-garagem 14:00
enviar "02" "reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 fim=2026-11-03T15:00:00-03:00 responsavel=Marty" "" "$TRACEPARENT" || true
LEITURA=$(py 'import json,sys
r=json.load(open(sys.argv[1]))
t=r["result"]["task"]
msg=" ".join(p.get("text","") for p in (t["status"].get("message") or {}).get("parts") or [])
print(t["status"]["state"])
print(t["id"])
print(msg)
' "$DIR/body-02")
ESTADO=$(printf '%s\n' "$LEITURA" | sed -n '1p')
TASK=$(printf '%s\n' "$LEITURA" | sed -n '2p')
MSG=$(printf '%s\n' "$LEITURA" | sed -n '3p')
echo "task id real: $TASK"
if [[ "$ESTADO" == "TASK_STATE_INPUT_REQUIRED" && "$MSG" == "alternativas: sala-fusca, sala-mirante" ]]; then
  ok "02 pausa com alternativas exatas"
else
  falha "02 pausa" "estado=$ESTADO msg=$MSG"
fi

# 3. Continua em sala-mirante e GetTask
enviar "03" "escolha=sala-mirante" "$TASK" "$TRACEPARENT" || true
py 'import json,sys
r=json.load(open(sys.argv[1]))
t=r["result"]["task"]
art=t["artifacts"][0]
dados=json.loads(art["parts"][0]["text"])
ok=t["status"]["state"]=="TASK_STATE_COMPLETED" and art["name"]=="reserva" and dados.get("sala")=="sala-mirante" and bool(dados.get("politica"))
print("OK" if ok else "RUIM")
print(t["status"]["state"])
print(art.get("name"))
print(dados.get("sala"))
print(dados.get("politica"))
' "$DIR/body-03" > "$DIR/passo3.txt"
if [[ "$(sed -n '1p' "$DIR/passo3.txt")" == "OK" ]]; then
  ok "03 continuacao concluida em sala-mirante politica=$(sed -n '5p' "$DIR/passo3.txt")"
else
  falha "03 continuacao" "$(tr '\n' ' ' < "$DIR/passo3.txt")"
fi

curl -sS -o "$DIR/get.json" -H "Content-Type: application/json" \
  -d "$(printf '{"jsonrpc":"2.0","id":"get","method":"GetTask","params":{"id":"%s"}}' "$TASK")" \
  "$BASE/a2a"
cat "$DIR/get.json" >> "$DIR/todos.txt"
GET_ESTADO=$(py 'import json,sys; t=json.load(open(sys.argv[1]))["result"]["task"]; print(t["status"]["state"])' "$DIR/get.json")
if [[ "$GET_ESTADO" == "TASK_STATE_COMPLETED" ]]; then
  ok "03b GetTask COMPLETED"
else
  falha "03b GetTask" "estado=$GET_ESTADO"
fi

# 4. Outro conflito e recusa
enviar "04" "reservar sala=sala-fusca inicio=2026-11-03T16:00:00-03:00 fim=2026-11-03T17:00:00-03:00 responsavel=George" || true
TASK4=$(py 'import json,sys; print(json.load(open(sys.argv[1]))["result"]["task"]["id"])' "$DIR/body-04")
echo "task id real da recusa: $TASK4"
enviar "04b" "escolha=recusar" "$TASK4" || true
EST4=$(py 'import json,sys; print(json.load(open(sys.argv[1]))["result"]["task"]["status"]["state"])' "$DIR/body-04b")
if [[ "$EST4" == "TASK_STATE_CANCELED" ]]; then
  ok "04 recusa em CANCELED"
else
  falha "04 recusa" "estado=$EST4"
fi

# 5. Escolha fora do enum mantem a pausa e repete a lista
enviar "05" "reservar sala=sala-garagem inicio=2026-11-03T14:30:00-03:00 fim=2026-11-03T15:30:00-03:00 responsavel=Biff" || true
py 'import json,sys
t=json.load(open(sys.argv[1]))["result"]["task"]
msg=" ".join(p.get("text","") for p in t["status"]["message"]["parts"])
print(t["status"]["state"])
print(t["id"])
print(msg)
' "$DIR/body-05" > "$DIR/passo5.txt"
TASK5=$(sed -n '2p' "$DIR/passo5.txt")
LISTA=$(sed -n '3p' "$DIR/passo5.txt")
echo "task id real da escolha invalida: $TASK5"
enviar "05b" "escolha=sala-aquario" "$TASK5" || true
py 'import json,sys
t=json.load(open(sys.argv[1]))["result"]["task"]
msg=" ".join(p.get("text","") for p in t["status"]["message"]["parts"])
print(t["status"]["state"])
print(msg)
' "$DIR/body-05b" > "$DIR/passo5b.txt"
if [[ "$(sed -n '1p' "$DIR/passo5.txt")" == "TASK_STATE_INPUT_REQUIRED" && "$(sed -n '1p' "$DIR/passo5b.txt")" == "TASK_STATE_INPUT_REQUIRED" && "$(sed -n '2p' "$DIR/passo5b.txt")" == "$LISTA" && "$LISTA" == alternativas:* ]]; then
  ok "05 escolha fora do enum mantem a pausa ($LISTA)"
else
  falha "05 escolha invalida" "antes=$(tr '\n' ' ' < "$DIR/passo5.txt") depois=$(tr '\n' ' ' < "$DIR/passo5b.txt")"
fi

# 6. Sala inexistente
enviar "06" "reservar sala=sala-inexistente inicio=2026-11-03T09:00:00-03:00 fim=2026-11-03T10:00:00-03:00 responsavel=Doc" || true
py 'import json,sys
t=json.load(open(sys.argv[1]))["result"]["task"]
hist=" ".join(p.get("text","") for m in t.get("history") or [] for p in m.get("parts") or [])
print(t["status"]["state"])
print(hist)
' "$DIR/body-06" > "$DIR/passo6.txt"
if [[ "$(sed -n '1p' "$DIR/passo6.txt")" == "TASK_STATE_FAILED" && "$(sed -n '2p' "$DIR/passo6.txt")" == *"Sala inexistente: sala-inexistente"* ]]; then
  ok "06 sala inexistente FAILED"
else
  falha "06 sala inexistente" "$(tr '\n' ' ' < "$DIR/passo6.txt")"
fi

# 7. Task terminal recusada
enviar "07" "escolha=sala-fusca" "$TASK" || true
if py 'import json,sys; r=json.load(open(sys.argv[1])); raise SystemExit(0 if r.get("error") else 1)' "$DIR/body-07"; then
  ok "07 task terminal recusada"
else
  falha "07 task terminal" "$(cat "$DIR/body-07")"
fi

# 8. requestState nao vaza
if grep -q "requestState" "$DIR/todos.txt"; then
  falha "08 requestState" "a string apareceu numa resposta A2A"
else
  ok "08 nenhuma resposta A2A contem requestState"
fi

if [[ "$FALHAS" -eq 0 ]]; then
  echo "resumo: todos os passos passaram"
  exit 0
fi
echo "resumo: $FALHAS passo(s) falharam"
exit 1
