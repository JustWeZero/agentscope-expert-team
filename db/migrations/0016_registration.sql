ALTER TABLE organization ADD COLUMN registration_mode text NOT NULL DEFAULT 'closed'
    CHECK (registration_mode IN ('closed', 'invite_only', 'open'));
ALTER TABLE principal ADD COLUMN is_admin boolean NOT NULL DEFAULT false
    CHECK (NOT (is_owner AND is_admin));

CREATE TABLE registration_invitation (
    invitation_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    token_hash digest256 NOT NULL UNIQUE,
    org_id bigint NOT NULL,
    issued_by bigint NOT NULL,
    email text NOT NULL CHECK (email = lower(btrim(email)) AND length(email) BETWEEN 3 AND 254),
    role text NOT NULL CHECK (role IN ('member','admin')),
    issued_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    expires_at timestamptz NOT NULL DEFAULT statement_timestamp() + interval '24 hours',
    redeemed_by bigint,
    redeemed_at timestamptz,
    CHECK (expires_at = issued_at + interval '24 hours'),
    CHECK ((redeemed_by IS NULL) = (redeemed_at IS NULL)),
    CHECK (redeemed_at >= issued_at AND redeemed_at < expires_at),
    UNIQUE (org_id, redeemed_by),
    FOREIGN KEY (org_id, issued_by) REFERENCES principal,
    FOREIGN KEY (org_id, redeemed_by) REFERENCES local_account
);
CREATE TRIGGER fixed BEFORE UPDATE ON registration_invitation FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('redeemed_by','redeemed_at');

CREATE FUNCTION check_redemption() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.redeemed_by IS NOT NULL OR NOT EXISTS (
        SELECT FROM local_account a JOIN principal p USING(org_id, principal_id)
        WHERE (a.org_id, a.principal_id, a.email) = (NEW.org_id, NEW.redeemed_by, NEW.email)
            AND NOT p.is_owner AND p.is_admin = (NEW.role = 'admin')
    ) THEN
        RAISE EXCEPTION 'invalid redemption' USING ERRCODE = '23514';
    END IF;
    NEW.redeemed_at := clock_timestamp();
    RETURN NEW;
END $$;
CREATE TRIGGER redeem BEFORE UPDATE ON registration_invitation FOR EACH ROW
    EXECUTE FUNCTION check_redemption();
