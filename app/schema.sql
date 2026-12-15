-- Every distinct event we received (its five validated fields) plus receipt time. Append-only.
-- event_id is the primary key: Postgres, not application code, decides what a duplicate is.
CREATE TABLE IF NOT EXISTS call_events (
    event_id    TEXT PRIMARY KEY CHECK (char_length(event_id) BETWEEN 1 AND 255),
    call_id     TEXT NOT NULL CHECK (char_length(call_id) BETWEEN 1 AND 255),
    status      TEXT NOT NULL
                CHECK (status IN ('initiated', 'ringing', 'in-progress', 'completed', 'failed')),
    occurred_at TIMESTAMPTZ NOT NULL,                        -- the provider's timestamp
    metadata    JSONB NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(metadata) = 'object'),
    received_at TIMESTAMPTZ NOT NULL DEFAULT now()           -- our clock; never used for ordering
);

CREATE INDEX IF NOT EXISTS call_events_call_id_idx ON call_events (call_id, occurred_at);

-- The current state of each call: a pointer to the event that wins the ordering rule,
-- with the values the rule compares copied next to it so updates need no join.
CREATE TABLE IF NOT EXISTS calls (
    call_id         TEXT PRIMARY KEY,
    status          TEXT NOT NULL,
    status_rank     SMALLINT NOT NULL CHECK (status_rank BETWEEN 1 AND 4),
    status_at       TIMESTAMPTZ NOT NULL,                    -- occurred_at of the winning event
    status_event_id TEXT NOT NULL REFERENCES call_events (event_id),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
