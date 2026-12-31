# Architecture

## Components

```mermaid
flowchart TB
    AN[Analyst] & AP[Approver] -->|API key| API
    subgraph API pod
        API[FastAPI: identity, limits, audit]
        WF[LangGraph workflow]
        VF[Verifier: plain Python]
        DOC[Document reader]
    end
    subgraph MCP pod
        TOK[Token check] --> RT[7 read-only tools]
        TOK --> WT[submit_response]
    end
    API --> WF
    WF --- VF
    API --> DOC
    WF <--> LLM[Claude, or any LiteLLM model]
    DOC <--> LLM
    WF -->|signed token for one dispute| TOK
    RT --> PG[(PostgreSQL + pgvector)]
    WT --> PG
    WF -->|checkpoints| PG
    API --> RD[(Redis: limits and locks)]
    RT -.->|query embedding| EMB[Amazon Titan V2]
    WF -.-> OBS[Langfuse, OpenTelemetry, Prometheus]
```

The API and the MCP server use one image but run separately. The MCP server never holds the LLM key.

## One analysis, step by step

```mermaid
sequenceDiagram
    autonumber
    actor A as Ana (analyst)
    participant API as API + service
    participant R as Redis
    participant W as Workflow
    participant L as LLM
    participant M as MCP server
    participant P as PostgreSQL
    A->>API: POST /v1/disputes/DSP-1004/analyze
    API->>R: rate limit, lock dispute
    API->>P: new run, audit entry
    API->>W: start run
    W->>L: case facts + read-only tool list
    L-->>W: tools to call
    W->>M: tool calls + signed token
    M->>P: this dispute's records
    M-->>W: records, card numbers masked
    W->>L: evidence + rules, write a draft
    W->>W: verify every claim
    W->>P: checkpoint, pause for review
    API-->>A: draft, awaiting review
```

Steps 5 to 9 repeat until the model has enough evidence or reaches the tool-call limit. The
[guide](docs/guide.md#one-dispute-from-click-to-draft) explains each step.

## Workflow

```mermaid
stateDiagram-v2
    [*] --> investigate
    investigate --> tools: tool calls
    tools --> investigate
    investigate --> draft: enough evidence, or limit reached
    draft --> verify
    verify --> draft: problems, up to 3 drafts
    verify --> review
    review --> draft: changes requested
    review --> submit: approved
    review --> [*]: dismissed
    submit --> review: sending failed
    submit --> [*]
```

**Workflow or agent?** Both. Choosing what to read differs from case to case, so the model does it.
Drafting, checking, approval and sending must always happen in the same order, so code controls them.

**Why is drafting a separate call?** The writer receives only the evidence and the playbook, not the
investigator's conversation. The request is shorter, and the verifier can compare the draft with exactly
the same evidence.

**What survives a restart?** Every step is saved in PostgreSQL. A review can happen days later and be
handled by another server. If a run crashes in the middle, its status is `interrupted` and the analyst
starts a new one.

## The verifier

`domain.py` checks each draft without an LLM:

| Check | Example of what it stops |
| --- | --- |
| Cited evidence and policies were really retrieved | A made-up record id |
| Dates, amounts and reference numbers appear in the cited record | "Delivered on 2026-02-11" when the record says the 10th |
| A contest cites the core record for its reason | Contesting "not received" with no delivery proof |
| A document belongs to this order | Proof of delivery for another parcel |
| Decision and content agree | Asking for more information without saying what |

It cannot judge meaning, such as whether a customer message really admits receipt. The evaluation, the
optional Ragas faithfulness score and the human reviewer cover that. The letter is built from checked
claims by a template, so the model's free text never leaves the company.

## An approval, step by step

```mermaid
sequenceDiagram
    participant A as Ana (analyst)
    participant API
    participant M as MCP server
    participant O as Omar (approver)
    A->>API: analyze DSP-1009
    API-->>A: draft, run 12, awaiting review
    A->>API: approve
    API-->>A: 403, needs an approver
    O->>API: approve run 12
    API->>API: latest run? no open issues? not Ana?
    API->>M: submit_response + token with a hash of the exact letter
    M->>M: signature, expiry, hash, deadline, two people
    M-->>O: SUB-00001
```

## Security model

Assume that a customer message or document can trick the model. Code outside the model enforces the rules.

| Risk | Control |
| --- | --- |
| The model sends a response by itself | It never sees the write tool, and the MCP server needs an approval token |
| Something else is sent than was approved | The token holds a hash of the exact arguments |
| Approving an outdated draft | The review names its run, and only the latest run is accepted |
| One person does everything | Checked in the API, in the submit function and by a database constraint |
| Reading another merchant's or customer's data | Each token names one tenant and one dispute. No tool accepts an id |
| Answering twice | One submission per dispute in the database. An identical retry returns the first result |
| Instructions hidden in evidence | Marked as untrusted, escaped, tested in the evaluation, and unable to cause an action |
| Card numbers in prompts or logs | Numbers that pass the Luhn check are masked before a model or the audit log sees them |
| Malicious uploads | Size, page and file signature checks. The original file is not stored |
| Runaway cost | Limits on tool calls, drafts, time, requests per user and tokens per tenant |

With a real model, the original PDF or image goes to the model provider before masking. Only the
extracted text is masked.

## Retrieval

1. Each `##` section of a playbook is one chunk, so a citation points at a readable rule.
2. A content hash means that only changed chunks are embedded again.
3. Vector search (HNSW, cosine) and full-text search each return up to 20 results.
4. Reciprocal rank fusion merges them by rank, so the two score scales need no tuning.

The playbook is small enough to fit in a prompt today. Retrieval is used because real playbooks grow per
network, region and product, and because it gives each decision a traceable source.

## Decisions

| Decision | Why | Cost |
| --- | --- | --- |
| LangGraph | Durable pause and resume for human review | A framework to keep up to date |
| MCP for tools | A separate trust boundary that other agents can reuse | One network hop per call |
| pgvector | One database to run, and hybrid search in one query | Less suited to very large collections |
| Verifier in code | Free, fast, and the same result every time | Checks values, not meaning |
| Synthetic evaluation cases | Known answers and no private data | Easier than real disputes |
| Full draft instead of streamed text | Checks run before a person sees it | Progress events replace streaming |

## Known limits

- Sending to a card network or payment provider is simulated.
- Disputes are loaded by the seed script. A real system needs a provider webhook.
- API keys are static configuration. Use OIDC for real users.
- The verifier checks dates only in the form 2026-02-10. The prompt asks for that form.
- Checkpoints and audit entries have no automatic retention limit.
- Tenant isolation is in the queries. PostgreSQL row-level security would add a second layer.
- `mcp` stays below 2.0 until the LangChain adapter supports it.
