-- Listings a person chose to hide: out of the feed and never alerted again,
-- whatever any search decides. Unhiding deletes the row.
CREATE TABLE hidden_listings (
  listing_id  bigint PRIMARY KEY REFERENCES listings(id) ON DELETE CASCADE,
  hidden_at   timestamptz NOT NULL DEFAULT now()
);
