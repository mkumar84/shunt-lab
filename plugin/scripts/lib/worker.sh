#!/bin/bash
# Shared worker-model plumbing for shunt-lab's delegation scripts.
#
# Replaces the original plugin's Spotify Portal / AiKA transport with a
# direct call to the Anthropic Messages API, so the plugin runs anywhere an
# ANTHROPIC_API_KEY is available.
#
# A "mode" is a system prompt kept in plugin/modes/<name>.md. Every delegation
# is one shot: nothing is kept server-side and no history is replayed, because
# replaying a file corpus is the cost the plugin exists to avoid.
#
# The request body is written to a temp file and sent with --data-binary @file,
# so unlike the argv-based original there is no ARG_MAX ceiling. A payload cap
# still applies as a guard against blowing the worker model's context window.

SHUNT_LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SHUNT_PLUGIN_DIR="$(cd "$SHUNT_LIB_DIR/../.." && pwd)"
SHUNT_MODES_DIR="${SHUNT_MODES_DIR:-$SHUNT_PLUGIN_DIR/modes}"

SHUNT_MODEL="${SHUNT_MODEL:-claude-haiku-5-5}"
SHUNT_MAX_TOKENS="${SHUNT_MAX_TOKENS:-8000}"
SHUNT_TEMPERATURE="${SHUNT_TEMPERATURE:-0.2}"
SHUNT_API_URL="${SHUNT_API_URL:-https://api.anthropic.com/v1/messages}"
# ~600 KB of text is roughly 150K tokens: well inside the worker's window.
SHUNT_MAX_PAYLOAD_BYTES="${SHUNT_MAX_PAYLOAD_BYTES:-600000}"
SHUNT_TIMEOUT_SECONDS="${SHUNT_TIMEOUT_SECONDS:-180}"
# Optional: append one JSON line per delegation (model, tokens, latency).
SHUNT_USAGE_LOG="${SHUNT_USAGE_LOG:-}"

# mktemp with cleanup on script exit. Usage: shunt_tmpfile <varname>
SHUNT_TMPFILES=()
shunt_tmpfile() {
  local f
  f=$(mktemp) || return 1
  SHUNT_TMPFILES+=("$f")
  trap 'rm -f "${SHUNT_TMPFILES[@]}"' EXIT
  printf -v "$1" '%s' "$f"
}

shunt_preflight() {
  local missing=""
  command -v jq >/dev/null 2>&1 || missing=" jq"
  command -v curl >/dev/null 2>&1 || missing="$missing curl"
  if [ -n "$missing" ]; then
    echo "Error: missing required command(s):$missing" >&2
    return 1
  fi
  if [ -z "${ANTHROPIC_API_KEY:-}" ]; then
    echo "Error: ANTHROPIC_API_KEY is not set." >&2
    return 1
  fi
  return 0
}

# The HTTP call, isolated so the transport evals can stub it. A shunt_http
# already defined in the environment (an exported test stub) is kept.
#   $1 request body file   $2 response output file
# Prints the HTTP status code.
declare -F shunt_http >/dev/null || shunt_http() {
  curl -sS --max-time "$SHUNT_TIMEOUT_SECONDS" \
    -o "$2" -w '%{http_code}' \
    -H "x-api-key: ${ANTHROPIC_API_KEY}" \
    -H "anthropic-version: 2023-06-01" \
    -H "content-type: application/json" \
    --data-binary "@$1" \
    "$SHUNT_API_URL"
}

# Runs one turn against a mode and prints the answer.
#   $1 mode name (a file in $SHUNT_MODES_DIR)
#   $2 file holding the user message
shunt_invoke() {
  local mode_name="$1" message_file="$2"
  local mode_file body_file resp_file bytes status rc text started elapsed

  mode_file="$SHUNT_MODES_DIR/$mode_name.md"
  if [ ! -f "$mode_file" ]; then
    echo "Error: mode \"$mode_name\" not found at $mode_file" >&2
    return 1
  fi

  shunt_tmpfile body_file || return 1
  shunt_tmpfile resp_file || return 1

  jq -n \
    --arg model "$SHUNT_MODEL" \
    --argjson max_tokens "$SHUNT_MAX_TOKENS" \
    --argjson temperature "$SHUNT_TEMPERATURE" \
    --rawfile system "$mode_file" \
    --rawfile message "$message_file" \
    '{model: $model, max_tokens: $max_tokens, temperature: $temperature,
      system: $system, messages: [{role: "user", content: $message}]}' > "$body_file"

  bytes=$(wc -c < "$body_file" | tr -d ' ')
  if [ "$bytes" -gt "$SHUNT_MAX_PAYLOAD_BYTES" ]; then
    echo "Error: request is $bytes bytes, over the $SHUNT_MAX_PAYLOAD_BYTES byte limit." >&2
    echo "Send fewer or smaller files, or raise SHUNT_MAX_PAYLOAD_BYTES." >&2
    return 1
  fi

  started=$(date +%s)
  status=$(shunt_http "$body_file" "$resp_file")
  rc=$?
  elapsed=$(( $(date +%s) - started ))

  if [ "$rc" -ne 0 ]; then
    if [ "$rc" -eq 28 ]; then
      echo "Error: the worker call exceeded ${SHUNT_TIMEOUT_SECONDS}s. Raise SHUNT_TIMEOUT_SECONDS or split the work." >&2
    else
      echo "Error: request to $SHUNT_API_URL failed (curl exit $rc)." >&2
    fi
    return 1
  fi

  if ! jq -e . "$resp_file" >/dev/null 2>&1; then
    echo "Error: worker returned unparseable output (HTTP $status):" >&2
    head -c 500 "$resp_file" >&2; echo >&2
    return 1
  fi

  if [ "$status" != "200" ]; then
    echo "Error: worker call failed (HTTP $status): $(jq -r '.error.message // .error // "unknown error"' "$resp_file")" >&2
    return 1
  fi

  text=$(jq -r '[.content[]? | select(.type == "text") | .text] | join("")' "$resp_file")
  if [ -z "$text" ]; then
    echo "Error: worker returned no text." >&2
    return 1
  fi

  if [ "$(jq -r '.stop_reason // empty' "$resp_file")" = "max_tokens" ]; then
    echo "Warning: worker hit SHUNT_MAX_TOKENS ($SHUNT_MAX_TOKENS); the answer is truncated." >&2
  fi

  local in_tok out_tok
  in_tok=$(jq -r '.usage.input_tokens // 0' "$resp_file")
  out_tok=$(jq -r '.usage.output_tokens // 0' "$resp_file")
  echo "[shunt: $mode_name via $SHUNT_MODEL | worker in=$in_tok out=$out_tok tokens | ${elapsed}s]" >&2

  if [ -n "$SHUNT_USAGE_LOG" ]; then
    jq -cn --arg mode "$mode_name" --arg model "$SHUNT_MODEL" \
      --argjson in_tok "$in_tok" --argjson out_tok "$out_tok" \
      --argjson seconds "$elapsed" --arg ts "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
      '{ts: $ts, mode: $mode, model: $model, input_tokens: $in_tok, output_tokens: $out_tok, seconds: $seconds}' \
      >> "$SHUNT_USAGE_LOG"
  fi

  printf '%s\n' "$text"
}
