-- DropKeeper links: a DropKeeper wallet (TON address) belongs to a DropGram account. Safe to run more than once.
ALTER TABLE keeper_account_links DROP CONSTRAINT IF EXISTS keeper_account_links_pkey;
ALTER TABLE keeper_account_links ADD COLUMN IF NOT EXISTS keeper_address TEXT;
ALTER TABLE keeper_account_links ADD COLUMN IF NOT EXISTS public_key TEXT;
ALTER TABLE keeper_account_links ALTER COLUMN keeper_user_id DROP NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS keeper_account_links_user_addr ON keeper_account_links (user_id, keeper_address);
CREATE INDEX IF NOT EXISTS keeper_account_links_addr ON keeper_account_links (keeper_address);
