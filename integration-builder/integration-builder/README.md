# AI-Generated Integration Builder (prototype)

Point it at an app's API docs. It produces a reviewable plan, then a read-only Python integration
(API client, auth, users and usage retrieval, error handling, pagination, logging), checks it, and
rehearses it in a sandbox before anything touches production.

## Pipeline

| Step | Command | Uses a model | Output |
| --- | --- | --- | --- |
| 1. Plan | `python -m builder plan --docs <url> --app calendly` | Gemini (flash) | `plan.json` for a human to review |
| 2. Generate | `python -m builder generate --plan plan.json --out out/` | Gemini Pro writes, a second Gemini Pro call reviews | client, `run.py`, tests |
| 3. Check | `python -m builder check --plan plan.json --dir out/` | No | static checks + offline tests |
| 4. Sandbox | `python -m builder sandbox --allow <host> --env TOKEN=... run.py` | No | guarded run |

Steps 1 and 2 need `pip install requests` and `GEMINI_API_KEY`. Steps 3 and 4 need only `requests`.

## Try it without an API key

```
python -m unittest discover -s examples/calendly/generated      # 13 tests on the sample client
python -m unittest tests.test_validate                          # 11 tests on the checker and plan policy
python -m unittest tests.test_pipeline                          # 8 tests on the AI stages with a stubbed model
python -m unittest tests.test_llm         # 6 tests, Gemini request format
python -m builder check --plan examples/calendly/plan.json --dir examples/calendly/generated

python examples/calendly/mock_server.py 8765 &
python -m builder sandbox --env CALENDLY_TOKEN=sandbox-test-token --allow 127.0.0.1 --max-requests 50 \
  examples/calendly/generated/run.py --base-url http://127.0.0.1:8765
```

`examples/calendly/generated/` is the kind of output stage 2 should produce. It was written by hand
to the same rules the generator prompt states, so it is a reference, not a recorded model run.

## Safeguards in this prototype

- Docs fetched over https only, private addresses refused at every redirect (`builder/ingest.py`)
- Docs passed to the model as untrusted data; answers come back as forced tool calls (`builder/llm.py`)
- Plan policy: GET only, https base URL, every endpoint linked to a docs page (`builder/plan.py`)
- Static checker on generated code (`builder/validate.py`)
- Sandbox subprocess with CPU, memory and time limits, empty environment, and a request guard for
  GET only, host allowlist and request cap (`builder/sandbox.py`, `builder/guard_entry.py`)

The request guard is defense in depth. Production needs a container with an egress proxy, a secret
vault for tokens, and a human approval gate. See the safeguards doc.
