-- Every change made through the JSON API (the dashboard),
-- append-only. The dashboard's own forms are not recorded here.
CREATE TABLE api_actions (
  id      bigserial PRIMARY KEY,
  at      timestamptz NOT NULL DEFAULT now(),
  actor   text NOT NULL,
  action  text NOT NULL,
  target  text,
  detail  jsonb NOT NULL DEFAULT '{}',
  status  integer NOT NULL
);
CREATE INDEX api_actions_at ON api_actions (at DESC);
