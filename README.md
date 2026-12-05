# Shunt Lab

Spotify's [shunt](https://github.com/spotify/portal-ai-plugins/tree/main/plugins/shunt) plugin cuts Claude Code's token use by sending large file reads and boilerplate generation to a cheaper model. Its benchmarks report 82–94% savings.

The benchmarks measure what the plugin saves. They do not measure what it costs. Nobody checks whether the delegated answers are still right, and tokens are estimated as characters ÷ 4.

Shunt Lab does two things:

1. **Makes shunt run anywhere.** The original only works inside Spotify Portal (AiKA). This fork sends delegated work to Claude Haiku through the Anthropic API. Everything else stays as it was: hooks, skills, scripts.
2. **Measures the trade-off.** An A/B harness asks a 30-task question set about a pinned open-source codebase twice: once with full files and once through shunt. It records real API token usage, cost, latency and graded correctness. It can sweep the delegation threshold, so you can pick a cut-off based on evidence.

> Spotify showed it is cheaper. This measures when it is safe.

## Repo layout

```
plugin/                 the forked Claude Code plugin
  hooks/                block full reads of large files (unchanged logic)
  scripts/bulk-read     delegate Q&A over files to the worker model
  scripts/code-write    delegate boilerplate generation
  scripts/lib/worker.sh Anthropic API transport (replaces aika.sh)
  modes/*.md            worker system prompts
  evals/                offline hook + transport tests (52, no API key)
lab/
  tasks.json            30 tasks against psf/requests @ 76dfda3
  shunt_ab.py           A/B harness (stdlib only)
  verify_golden.py      checks the eval set itself, no API calls
  pricing.json          list prices used for cost estimates
results/                run outputs (records.jsonl, summary.json, summary.md)
```

## Install the plugin

```bash
claude plugin marketplace add mkumar84/shunt-lab
claude plugin install shunt-lab@shunt-lab
export ANTHROPIC_API_KEY=...      # used by the worker scripts
```

Settings (environment variables):

| Variable | Default | Purpose |
|---|---|---|
| `SHUNT_MIN_LINES` | `350` | Line count above which the Read hook redirects |
| `SHUNT_MODEL` | `claude-haiku-5-5` | Worker model |
| `SHUNT_MAX_TOKENS` | `8000` | Worker output cap (truncation is reported) |
| `SHUNT_MAX_PAYLOAD_BYTES` | `600000` | Request size guard (~150K tokens) |
| `SHUNT_TIMEOUT_SECONDS` | `180` | Per-call timeout |
| `SHUNT_USAGE_LOG` | unset | Append one JSON line per delegation (tokens, latency) |

The request body goes in a temp file rather than argv, so the original's ARG_MAX / 128 KiB limit is gone.

## Run the lab

```bash
git clone https://github.com/psf/requests /tmp/requests
git -C /tmp/requests checkout 76dfda3dbbe33933fa68700320ad889a3b97aa6a
pip install pytest urllib3 charset_normalizer idna certifi

bash plugin/evals/run.sh                                   # offline tests
python3 lab/verify_golden.py --target-dir /tmp/requests     # eval set sanity
python3 lab/shunt_ab.py --target-dir /tmp/requests --dry-run  # pipeline check, mock API

export ANTHROPIC_API_KEY=...
python3 lab/shunt_ab.py --target-dir /tmp/requests --thresholds 150,350,800 --reps 3
```

A full sweep is 30 tasks × 4 arms × reps. At list prices, one rep should cost well under US$5. Check `results/<run>/summary.md` after a single rep before running more.

## The eval set

| Category | Tasks | What it probes |
|---|---|---|
| single-file | 15 | Facts from one large file (constants, control flow, error messages) |
| cross-file | 5 | Facts that need two files together |
| precision | 5 | Exact line numbers: Claude Code's Read shows them, shunt's worker gets raw text |
| near-threshold | 1 | `auth.py` is 354 lines, just over the default 350 |
| small-file-control | 1 | Under every threshold, so it should match the baseline exactly |
| code-write | 3 | Generated pytest modules, graded by running them |

Q&A grading is deterministic: each task lists required facts as regex alternatives, and every one must appear. `verify_golden.py` confirms each check passes against a hand-written golden answer, fails on an evasive answer, and that line-number facts still hold in the target checkout.

## What the harness simplifies

- **Shunt arm:** the user's question goes to `bulk-read` word for word. In a live session Claude would phrase its own sub-question, so treat results as a lower bound on what a well-prompted delegation can do.
- **Code-write arm:** the main model's cost is counted as zero (Claude writes a one-line spec and the file lands on disk). The worker sees only the reference file, matching the plugin's design.
- **Baseline arm:** one direct prompt with the files, not a full agent loop. Both arms use the same main model and temperature 0.

## Licence

Apache 2.0. Fork of Spotify's shunt plugin; see `NOTICE` for what changed.
