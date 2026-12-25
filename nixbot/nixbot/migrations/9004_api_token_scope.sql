-- Token scope: 'control' tokens act as their owner for reads and
-- control (every token before this column); 'read' tokens are refused
-- by every state-changing request (WebContext.refuse_read_only_writes).
ALTER TABLE api_tokens ADD COLUMN scope TEXT NOT NULL DEFAULT 'control'
    CHECK (scope IN ('read', 'control'));
