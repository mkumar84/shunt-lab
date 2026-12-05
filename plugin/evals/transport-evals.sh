#!/bin/bash
# Transport evals for scripts/lib/worker.sh.
#
# Stubs the HTTP call, so these need no API key and spend no tokens.
# Prints one PASS/FAIL line per check plus a "## <pass> <fail>" trailer for run.sh.

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PLUGIN_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
WORKDIR="$(mktemp -d)"
CAPTURED="$WORKDIR/captured-body.json"

. "$PLUGIN_DIR/scripts/lib/worker.sh"

# Stub: record the request body, return a canned API response.
STUB_STATUS=200
STUB_BODY='{"content":[{"type":"text","text":"- first line\n- second line"}],"stop_reason":"end_turn","usage":{"input_tokens":1234,"output_tokens":56}}'
shunt_http() {
  cp "$1" "$CAPTURED"
  printf '%s' "$STUB_BODY" > "$2"
  printf '%s' "$STUB_STATUS"
}

PASSED=0
FAILED=0
check() {
  local name="$1" expected="$2" actual="$3"
  if [ "$expected" = "$actual" ]; then
    printf "  \033[32mPASS\033[0m  %-32s %s\n" "$name" "$4"
    PASSED=$((PASSED + 1))
  else
    printf "  \033[31mFAIL\033[0m  %-32s expected=[%s] got=[%s]\n" "$name" "$expected" "$actual"
    FAILED=$((FAILED + 1))
  fi
}
body_field() { jq -r "$1" "$CAPTURED" 2>/dev/null; }

message_file="$WORKDIR/message.txt"
printf 'line one\nline two\n' > "$message_file"

# ── Request shape ──
out=$(shunt_invoke bulk-reader "$message_file" 2>"$WORKDIR/err")
check "answer-text-extracted" "- first line
- second line" "$out" "joins text blocks from .content"
check "message-sent-verbatim" "line one
line two" "$(body_field '.messages[0].content')" "message survives the round trip"
check "single-turn" "1" "$(body_field '.messages | length')" "every delegation is one shot"
check "default-model" "claude-haiku-5-5" "$(body_field '.model')" "Haiku by default"
check "mode-prompt-as-system" "true" "$(body_field '.system | startswith("You are a precise code analyst")')" "mode file becomes the system prompt"
check "usage-reported" "1" "$(grep -c 'worker in=1234 out=56' "$WORKDIR/err")" "real token usage on stderr"

SHUNT_MODEL="claude-sonnet-5-5" shunt_invoke bulk-reader "$message_file" >/dev/null 2>&1
check "model-override" "claude-sonnet-5-5" "$(body_field '.model')" "SHUNT_MODEL swaps the worker"

# ── Usage log ──
SHUNT_USAGE_LOG="$WORKDIR/usage.jsonl" shunt_invoke code-writer "$message_file" >/dev/null 2>&1
check "usage-log-written" "code-writer 1234" "$(jq -r '"\(.mode) \(.input_tokens)"' "$WORKDIR/usage.jsonl" 2>/dev/null)" "one JSON line per delegation"

# ── Failure paths ──
shunt_invoke no-such-mode "$message_file" >/dev/null 2>&1
check "unknown-mode-fails" "1" "$?" "missing mode file is an error"

STUB_STATUS=401 STUB_BODY='{"type":"error","error":{"type":"authentication_error","message":"invalid x-api-key"}}'
err=$(shunt_invoke bulk-reader "$message_file" 2>&1 >/dev/null); rc=$?
check "http-error-fails" "1" "$rc" "non-200 is an error"
check "http-error-message" "1" "$(printf '%s' "$err" | grep -c 'invalid x-api-key')" "API error message surfaced"

STUB_STATUS=200 STUB_BODY='not json'
shunt_invoke bulk-reader "$message_file" >/dev/null 2>&1
check "garbled-output-fails" "1" "$?" "unparseable body is an error"

STUB_BODY='{"content":[],"usage":{"input_tokens":1,"output_tokens":0}}'
shunt_invoke bulk-reader "$message_file" >/dev/null 2>&1
check "empty-text-fails" "1" "$?" "no text is an error"

STUB_BODY='{"content":[{"type":"text","text":"partial"}],"stop_reason":"max_tokens","usage":{"input_tokens":1,"output_tokens":1}}'
err=$(shunt_invoke bulk-reader "$message_file" 2>&1 >/dev/null)
check "truncation-warned" "1" "$(printf '%s' "$err" | grep -c 'truncated')" "max_tokens stop is flagged"

STUB_BODY='{"content":[{"type":"text","text":"ok"}],"usage":{"input_tokens":1,"output_tokens":1}}'
head -c 2000 /dev/zero | tr '\0' 'x' > "$WORKDIR/big.txt"
SHUNT_MAX_PAYLOAD_BYTES=1000 shunt_invoke bulk-reader "$WORKDIR/big.txt" >/dev/null 2>&1
check "payload-cap-enforced" "1" "$?" "oversized request refused before sending"

# ── Scripts end to end (stub inherited via exported function) ──
export -f shunt_http; export CAPTURED STUB_STATUS STUB_BODY
printf 'class A: pass\n' > "$WORKDIR/a.py"
ANTHROPIC_API_KEY=test "$PLUGIN_DIR/scripts/bulk-read" --question "What is A?" --paths "$WORKDIR/a.py" >/dev/null 2>&1
check "bulk-read-wraps-files" "true" "$(body_field '.messages[0].content | contains("<file path=") and contains("Question: What is A?")')" "files wrapped in <file> tags"

STUB_BODY='{"content":[{"type":"text","text":"```python\nx = 1\n```"}],"usage":{"input_tokens":1,"output_tokens":1}}'
export STUB_BODY
ANTHROPIC_API_KEY=test "$PLUGIN_DIR/scripts/code-write" --spec "s" --reference "$WORKDIR/a.py" --target "$WORKDIR/out.py" 2>/dev/null
check "code-write-strips-fences" "x = 1" "$(cat "$WORKDIR/out.py" 2>/dev/null)" "markdown fences removed"

"$PLUGIN_DIR/scripts/code-write" --spec "s" >/dev/null 2>&1
check "code-write-needs-reference" "1" "$?" "--reference is required"

rm -rf "$WORKDIR"
echo "## $PASSED $FAILED"
