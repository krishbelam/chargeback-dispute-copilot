# Documentation

New to the project? Read these in order.

| Document | What it gives you |
| --- | --- |
| [Guide](guide.md) | What chargebacks are, a mind map, the architecture, one dispute from click to draft, the workflow, safety, search and a code tour, with diagrams |
| [Runbook](runbook.md) | Start it, click through the UI, verify it with Claude, measure quality, read the logs, monitor, configure and fix problems |
| [Handbook page](handbook.html) | The guide and runbook as one searchable page with chapters and drawn diagrams. Download it and open it in a browser; press `/` to search |
| [Model tests](model-tests/README.md) | Realtime runs with OpenRouter and Groq models: results, limits and raw evidence per model |
| [Architecture](../ARCHITECTURE.md) | The design decisions, the security model and the known limits, for reviewers |
| [README](../README.md) | The short overview and the evaluation results |

## In this repository

| Resource | Where |
| --- | --- |
| Every setting with its default | [`.env.example`](../.env.example), [`src/copilot/config.py`](../src/copilot/config.py) |
| Common commands (`make setup`, `make test`, `make eval`) | [`Makefile`](../Makefile) |
| The prompts | [`src/copilot/agent/prompts.py`](../src/copilot/agent/prompts.py) |
| The playbook rules the model cites | [`playbooks/`](../playbooks/) |
| The evaluation cases and their known answers | [`src/copilot/scenarios.py`](../src/copilot/scenarios.py) |
| The evaluation runner | [`evals/run.py`](../evals/run.py) |
| Sample documents to upload | [`samples/`](../samples/) |
| Database schema | [`migrations/001_init.sql`](../migrations/001_init.sql) |
| Kubernetes manifests | [`deploy/k8s/copilot.yaml`](../deploy/k8s/copilot.yaml) |
| Grafana dashboard and Prometheus alerts | [`deploy/grafana/`](../deploy/grafana/), [`deploy/prometheus/`](../deploy/prometheus/) |
| API reference while it runs | <http://localhost:8000/docs> |

## Learn the building blocks

| Topic | Link |
| --- | --- |
| Claude API: tool use, structured outputs, prompt caching | <https://platform.claude.com/docs> |
| LangGraph: graphs, checkpoints, human-in-the-loop interrupts | <https://github.com/langchain-ai/langgraph> |
| Model Context Protocol | <https://modelcontextprotocol.io> |
| LiteLLM, to call local and other hosted models | <https://docs.litellm.ai> |
| pgvector: vector search in PostgreSQL | <https://github.com/pgvector/pgvector> |
| Reciprocal rank fusion, the original paper | <https://plg.uwaterloo.ca/~gvcormac/cormacksigir09-rrf.pdf> |
| Ragas: evaluating answers against their sources | <https://docs.ragas.io> |
| OWASP Top 10 for LLM applications, including prompt injection | <https://genai.owasp.org/llm-top-10/> |
| FastAPI | <https://fastapi.tiangolo.com> |
| psycopg 3 connection pools | <https://www.psycopg.org/psycopg3/docs/advanced/pool.html> |
| structlog, the logging library | <https://www.structlog.org> |
| OpenTelemetry for Python | <https://opentelemetry.io/docs/languages/python/> |
| Prometheus queries (PromQL) | <https://prometheus.io/docs/prometheus/latest/querying/basics/> |
| Langfuse, LLM tracing | <https://langfuse.com/docs> |
| Ollama, to run models locally | <https://ollama.com> |
