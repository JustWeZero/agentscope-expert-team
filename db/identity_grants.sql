-- Run as migration owner after creating the dedicated, unprivileged aet_identity role.
GRANT USAGE ON SCHEMA public TO aet_identity;
GRANT SELECT, INSERT ON organization, principal, workspace, identity_membership,
    local_account, login_session TO aet_identity;
GRANT UPDATE (scope_id) ON identity_membership TO aet_identity;
GRANT UPDATE (last_workspace_id) ON local_account TO aet_identity;
GRANT UPDATE (workspace_id), DELETE ON login_session TO aet_identity;
