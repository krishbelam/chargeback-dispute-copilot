CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE disputes (
    tenant       text NOT NULL,
    id           text NOT NULL,
    order_id     text NOT NULL,
    reason       text NOT NULL CHECK (reason IN ('fraud', 'not_received', 'not_as_described',
                     'credit_not_processed', 'duplicate', 'subscription_cancelled')),
    amount       numeric(12, 2) NOT NULL CHECK (amount > 0),
    currency     char(3) NOT NULL,
    opened_on    date NOT NULL,
    respond_by   date NOT NULL,
    cardholder_claim text NOT NULL,
    PRIMARY KEY (tenant, id)
);

-- Everything the merchant knows about an order. Each row is one citable piece of evidence.
CREATE TABLE records (
    tenant     text NOT NULL,
    id         text NOT NULL,
    order_id   text NOT NULL,
    kind       text NOT NULL,
    data       jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant, id)
);
CREATE INDEX records_order_idx ON records (tenant, order_id, kind);

CREATE TABLE playbook_chunks (
    source_id     text PRIMARY KEY,
    title         text NOT NULL,
    content       text NOT NULL,
    content_hash  text NOT NULL,
    embedding_model text NOT NULL,
    embedding     vector(1024) NOT NULL,
    search        tsvector GENERATED ALWAYS AS (to_tsvector('english', title || ' ' || content)) STORED
);
CREATE INDEX playbook_embedding_idx ON playbook_chunks USING hnsw (embedding vector_cosine_ops);
CREATE INDEX playbook_search_idx ON playbook_chunks USING gin (search);

CREATE TABLE runs (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant      text NOT NULL,
    dispute_id  text NOT NULL,
    started_by  text NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (tenant, dispute_id) REFERENCES disputes (tenant, id)
);
CREATE INDEX runs_dispute_idx ON runs (tenant, dispute_id, id DESC);

CREATE TABLE submissions (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant       text NOT NULL,
    dispute_id   text NOT NULL,
    decision     text NOT NULL CHECK (decision IN ('contest', 'accept')),
    letter       text NOT NULL,
    evidence_ids text[] NOT NULL,
    content_hash text NOT NULL,
    prepared_by  text NOT NULL,
    approved_by  text NOT NULL CHECK (approved_by <> prepared_by),  -- two people, always
    created_at   timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant, dispute_id),  -- a dispute is answered once
    FOREIGN KEY (tenant, dispute_id) REFERENCES disputes (tenant, id)
);

CREATE TABLE audit_log (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant     text NOT NULL,
    actor      text NOT NULL,
    event      text NOT NULL,
    dispute_id text NOT NULL,
    detail     jsonb NOT NULL DEFAULT '{}',
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX audit_dispute_idx ON audit_log (tenant, dispute_id, id);
