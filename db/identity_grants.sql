-- Run as migration owner after creating the dedicated, unprivileged aet_identity role.
GRANT USAGE ON SCHEMA public TO aet_identity;
GRANT SELECT, INSERT ON organization, principal, workspace, identity_membership,
    local_account, login_session TO aet_identity;
GRANT UPDATE (scope_id) ON identity_membership TO aet_identity;
GRANT UPDATE (last_workspace_id) ON local_account TO aet_identity;
GRANT UPDATE (workspace_id), DELETE ON login_session TO aet_identity;

GRANT UPDATE (registration_mode) ON organization TO aet_identity;
GRANT SELECT, INSERT (token_hash, org_id, issued_by, email, role),
    UPDATE (redeemed_by) ON registration_invitation TO aet_identity;

GRANT UPDATE (enabled,is_admin) ON identity_membership TO aet_identity;
GRANT UPDATE (kind,archived_at) ON workspace TO aet_identity;
GRANT SELECT, INSERT (org_id,workspace_id,principal_id,issued_by), DELETE
    ON space_invitation TO aet_identity;
GRANT SELECT, INSERT, UPDATE (png) ON member_avatar TO aet_identity;
GRANT SELECT, INSERT (token_hash, org_id, principal_id, workspace_id, name, expires_at),
    UPDATE (revoked_at) ON personal_api_key TO aet_identity;
