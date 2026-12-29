-- Bargain hunter schema v1. The core tables know nothing about laptops:
-- evaluator-specific requirements and findings live in JSONB owned by the
-- evaluator plugin named on each saved search.

CREATE TABLE settings (
  key        text PRIMARY KEY,
  value      jsonb NOT NULL,
  updated_at timestamptz NOT NULL DEFAULT now()
);

-- Apprise URLs. A url of the form env:NAME is resolved from the process
-- environment at send time, so secrets can stay in the env file.
CREATE TABLE notification_channels (
  id         serial PRIMARY KEY,
  name       text NOT NULL UNIQUE,
  url        text NOT NULL,
  enabled    boolean NOT NULL DEFAULT true,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE saved_searches (
  id                  serial PRIMARY KEY,
  name                text NOT NULL UNIQUE,
  description         text NOT NULL DEFAULT '',
  source              text NOT NULL DEFAULT 'ebay',
  enabled             boolean NOT NULL DEFAULT true,
  keywords            text NOT NULL,
  exclude_keywords    text[] NOT NULL DEFAULT '{}',
  category_ids        text[] NOT NULL DEFAULT '{}',
  listing_types       text[] NOT NULL DEFAULT '{FIXED_PRICE,BEST_OFFER,AUCTION}',
  condition_ids       text[] NOT NULL DEFAULT '{}',
  max_delivered_price numeric(10,2),
  item_location_country text,
  seller_min_feedback_pct   numeric(5,1),
  seller_min_feedback_score integer,
  seller_exclude      text[] NOT NULL DEFAULT '{}',
  poll_interval_s     integer NOT NULL DEFAULT 300 CHECK (poll_interval_s >= 60),
  priority            smallint NOT NULL DEFAULT 2 CHECK (priority BETWEEN 1 AND 3),
  evaluator           text NOT NULL DEFAULT 'generic',
  requirements        jsonb NOT NULL DEFAULT '{}',
  notify_channel_ids  integer[] NOT NULL DEFAULT '{}',
  notify_min_tier     text NOT NULL DEFAULT 'strong'
                      CHECK (notify_min_tier IN ('exceptional','strong','review','none')),
  notify_min_score    integer NOT NULL DEFAULT 0,
  price_drop_alert_pct numeric(5,2) NOT NULL DEFAULT 10,
  expires_at          timestamptz,
  pause_after_matches integer,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now(),
  -- scheduler state
  next_run_at         timestamptz NOT NULL DEFAULT now(),
  last_run_at         timestamptz,
  last_success_at     timestamptz,
  last_error          text,
  consecutive_errors  integer NOT NULL DEFAULT 0,
  paused_reason       text
);

CREATE TABLE listings (
  id                  bigserial PRIMARY KEY,
  source              text NOT NULL,
  source_item_id      text NOT NULL,
  title               text NOT NULL,
  url                 text NOT NULL,
  image_url           text,
  image_urls          text[] NOT NULL DEFAULT '{}',
  condition           text,
  condition_id        text,
  condition_description text,
  description         text,
  aspects             jsonb NOT NULL DEFAULT '{}',
  category_ids        text[] NOT NULL DEFAULT '{}',
  buying_options      text[] NOT NULL DEFAULT '{}',
  currency            text NOT NULL DEFAULT 'USD',
  price               numeric(10,2),
  shipping_cost       numeric(10,2),
  shipping_known      boolean NOT NULL DEFAULT false,
  current_bid         numeric(10,2),
  bid_count           integer,
  seller_username     text,
  seller_feedback_pct numeric(5,1),
  seller_feedback_score integer,
  location_country    text,
  location_postal     text,
  location_city       text,
  item_created_at     timestamptz,
  item_end_at         timestamptz,
  status              text NOT NULL DEFAULT 'active'
                      CHECK (status IN ('active','ended','removed')),
  first_seen_at       timestamptz NOT NULL DEFAULT now(),
  last_seen_at        timestamptz NOT NULL DEFAULT now(),
  last_changed_at     timestamptz NOT NULL DEFAULT now(),
  revision            integer NOT NULL DEFAULT 1,
  details_fetched_at  timestamptz,
  raw                 jsonb,
  UNIQUE (source, source_item_id)
);
CREATE INDEX listings_first_seen ON listings (first_seen_at DESC);

CREATE TABLE listing_price_history (
  listing_id    bigint NOT NULL REFERENCES listings(id) ON DELETE CASCADE,
  observed_at   timestamptz NOT NULL DEFAULT now(),
  price         numeric(10,2),
  shipping_cost numeric(10,2),
  current_bid   numeric(10,2),
  PRIMARY KEY (listing_id, observed_at)
);

-- One row per (search, listing): the latest evaluation of that listing
-- against that search's requirements.
CREATE TABLE search_matches (
  search_id         integer NOT NULL REFERENCES saved_searches(id) ON DELETE CASCADE,
  listing_id        bigint NOT NULL REFERENCES listings(id) ON DELETE CASCADE,
  first_matched_at  timestamptz NOT NULL DEFAULT now(),
  evaluated_at      timestamptz NOT NULL DEFAULT now(),
  evaluated_revision integer NOT NULL,
  decision          text NOT NULL CHECK (decision IN ('match','review','reject')),
  tier              text CHECK (tier IN ('exceptional','strong','review')),
  score             integer,
  reject_reason     text,
  evaluation        jsonb NOT NULL DEFAULT '{}',
  feedback          text CHECK (feedback IN ('good','false_positive')),
  PRIMARY KEY (search_id, listing_id)
);
CREATE INDEX search_matches_feed ON search_matches (decision, evaluated_at DESC);

-- A notification is claimed (inserted) before it is sent, so a restart can
-- never send the same dedupe_key twice.
CREATE TABLE notifications (
  id            bigserial PRIMARY KEY,
  dedupe_key    text NOT NULL UNIQUE,
  search_id     integer REFERENCES saved_searches(id) ON DELETE SET NULL,
  listing_id    bigint REFERENCES listings(id) ON DELETE CASCADE,
  kind          text NOT NULL CHECK (kind IN ('initial','update','price_drop','test')),
  tier          text,
  title         text NOT NULL,
  body          text NOT NULL,
  channel_ids   integer[] NOT NULL DEFAULT '{}',
  status        text NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending','sent','failed','dashboard_only')),
  attempts      integer NOT NULL DEFAULT 0,
  error         text,
  created_at    timestamptz NOT NULL DEFAULT now(),
  sent_at       timestamptz,
  -- listing first_seen_at -> sent_at
  latency_ms    integer,
  read_at       timestamptz
);
CREATE INDEX notifications_pending ON notifications (status) WHERE status = 'pending';

CREATE TABLE listing_analysis (
  id          bigserial PRIMARY KEY,
  listing_id  bigint NOT NULL REFERENCES listings(id) ON DELETE CASCADE,
  search_id   integer REFERENCES saved_searches(id) ON DELETE CASCADE,
  kind        text NOT NULL CHECK (kind IN ('llm_text','llm_vision')),
  status      text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','done','failed','skipped')),
  model       text,
  input_revision integer NOT NULL,
  result      jsonb,
  error       text,
  created_at  timestamptz NOT NULL DEFAULT now(),
  finished_at timestamptz,
  UNIQUE (listing_id, search_id, kind, input_revision)
);

CREATE TABLE watchlist (
  listing_id   bigint PRIMARY KEY REFERENCES listings(id) ON DELETE CASCADE,
  added_at     timestamptz NOT NULL DEFAULT now(),
  note         text NOT NULL DEFAULT '',
  target_price numeric(10,2),
  last_refreshed_at timestamptz
);

CREATE TABLE outcomes (
  listing_id        bigint PRIMARY KEY REFERENCES listings(id) ON DELETE CASCADE,
  decision          text NOT NULL CHECK (decision IN ('purchased','rejected','missed')),
  purchase_price    numeric(10,2),
  extra_costs       numeric(10,2),
  arrival_condition text,
  booted            boolean,
  actual_ram_gb     integer,
  linux_ok          boolean,
  benchmark         text,
  idle_watts        numeric(6,1),
  load_watts        numeric(6,1),
  reliability_note  text,
  notes             text,
  created_at        timestamptz NOT NULL DEFAULT now(),
  updated_at        timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE api_usage (
  source text NOT NULL,
  day    date NOT NULL,
  calls  integer NOT NULL DEFAULT 0,
  PRIMARY KEY (source, day)
);

CREATE TABLE poll_runs (
  id          bigserial PRIMARY KEY,
  search_id   integer REFERENCES saved_searches(id) ON DELETE CASCADE,
  started_at  timestamptz NOT NULL DEFAULT now(),
  finished_at timestamptz,
  api_calls   integer NOT NULL DEFAULT 0,
  items_seen  integer NOT NULL DEFAULT 0,
  new_items   integer NOT NULL DEFAULT 0,
  changed_items integer NOT NULL DEFAULT 0,
  matches     integer NOT NULL DEFAULT 0,
  reviews     integer NOT NULL DEFAULT 0,
  rejects     integer NOT NULL DEFAULT 0,
  error       text
);
CREATE INDEX poll_runs_search ON poll_runs (search_id, started_at DESC);

-- Liveness of long-running loops (worker poller, notifier, analyser).
CREATE TABLE heartbeats (
  name text PRIMARY KEY,
  at   timestamptz NOT NULL DEFAULT now(),
  info jsonb NOT NULL DEFAULT '{}'
);

-- Source-wide pause after a rate-limit response (Retry-After).
CREATE TABLE source_state (
  source       text PRIMARY KEY,
  paused_until timestamptz,
  last_error   text,
  updated_at   timestamptz NOT NULL DEFAULT now()
);
