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

GRANT UPDATE (principal_id) ON principal TO aet_identity;
GRANT SELECT, INSERT, UPDATE (send_mode) ON account_preference TO aet_identity;
GRANT SELECT, INSERT (org_id,owner_id,name,body), UPDATE (name,body,version), DELETE
    ON prompt_template TO aet_identity;
GRANT INSERT (scope_id,channel,operation,resource_id,version,outcome)
    ON management_event TO aet_identity;
GRANT SELECT, INSERT (scope_id,provider,model,version,protocol,stream,temperature,
        max_output_tokens,effort,context_limit,route_ref,credential_version,sealed,base),
    UPDATE (status,verification_started,reason,report) ON model_release TO aet_identity;

-- P1-21 variable metadata and write-only credentials.
GRANT SELECT, INSERT (org_id,workspace_id,owner_id,name), UPDATE (version), DELETE
    ON runtime_variable TO aet_identity;
GRANT SELECT (variable_id,org_id,workspace_id,host),
    INSERT (variable_id,org_id,workspace_id,host,ciphertext), DELETE
    ON runtime_variable_grant TO aet_identity;

-- P1-22 personal package publication.
GRANT SELECT, INSERT (scope_id,name,draft),
    UPDATE (draft,revision,enabled,removed_at,active_version) ON capability_package TO aet_identity;
GRANT SELECT, INSERT ON capability_release TO aet_identity;
GRANT EXECUTE ON FUNCTION publish_capability_source(bigint,bigint,integer,text,bytea) TO aet_identity;
