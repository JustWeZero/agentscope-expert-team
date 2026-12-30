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

GRANT SELECT,INSERT ON space_resource TO aet_identity;
GRANT SELECT, INSERT (org_id,workspace_id,asset_id,version,settings,content_hash,
    base,route_ref,credential_version), UPDATE (status,verification_started,report,reason)
    ON space_release TO aet_identity;
GRANT INSERT ON space_credential TO aet_identity;
GRANT SELECT ON space_reference TO aet_identity;
GRANT EXECUTE ON FUNCTION in_space(bigint,bigint,boolean),space_model_secret(bigint),
    space_model_impact(bigint),copy_space_model(bigint,bytea),
    attach_space_model(bigint,uuid,bytea) TO aet_identity;

GRANT SELECT, INSERT (scope_id,kind,is_default,create_key,create_hash), UPDATE (revision,is_default)
    ON agent_draft TO aet_identity;
GRANT SELECT, INSERT (scope_id,agent_id,revision,name,content) ON agent_draft_revision TO aet_identity;

-- P1-22 personal package publication.
GRANT SELECT, INSERT (scope_id,name,draft),
    UPDATE (draft,revision,enabled,removed_at,active_version) ON capability_package TO aet_identity;
GRANT SELECT, INSERT ON skill_archive TO aet_identity;
GRANT SELECT, INSERT ON capability_release TO aet_identity;
GRANT EXECUTE ON FUNCTION publish_capability_source(bigint,bigint,integer,text,bytea) TO aet_identity;
GRANT EXECUTE ON FUNCTION sync_public_capabilities() TO aet_identity;
GRANT EXECUTE ON FUNCTION trial_effective_definition(jsonb,text) TO aet_identity;
GRANT EXECUTE ON FUNCTION available_presets() TO aet_identity;
GRANT EXECUTE ON FUNCTION freeze_agent_binding(bigint,bigint,integer,jsonb,bytea,jsonb),
    disable_agent_binding(bigint,bigint,integer) TO aet_identity;
GRANT SELECT ON agent_mcp_operations,agent_publication_state TO aet_identity;
GRANT SELECT, INSERT (scope_id,agent_id,version,source_revision,name,resource_id),
      UPDATE (disabled_at) ON agent_publication TO aet_identity;

GRANT EXECUTE ON FUNCTION preset_operator(bigint) TO aet_identity;
GRANT SELECT,INSERT(org_id,source_scope,agent_id,version,all_spaces,include_future,workspace_ids),
      UPDATE(revoked_at) ON preset_policy TO aet_identity;
GRANT SELECT,INSERT,DELETE ON preset_restriction TO aet_identity;
GRANT SELECT ON preset_items,preset_dependencies,preset_grants,distributable TO aet_identity;
GRANT EXECUTE ON FUNCTION received_items() TO aet_identity;
GRANT EXECUTE ON FUNCTION bound_image_target(bigint,bigint,integer) TO aet_identity;
GRANT SELECT ON chat_target TO aet_identity;
GRANT SELECT ON model_disclosure TO aet_identity;
GRANT EXECUTE ON FUNCTION received_status() TO aet_identity;
GRANT USAGE ON SEQUENCE agent_draft_agent_id_seq, capability_package_package_id_seq TO aet_identity;
GRANT SELECT,INSERT,UPDATE(revision,name,is_default) ON space_agent TO aet_identity;
GRANT SELECT,INSERT ON space_agent_revision,space_candidate,space_agent_skill,space_agent_receipt TO aet_identity;
GRANT SELECT,INSERT,UPDATE(disabled_at) ON space_agent_publication,space_skill TO aet_identity;
GRANT SELECT,INSERT,UPDATE,DELETE ON space_agent_default TO aet_identity;
GRANT SELECT ON space_agent_items,space_skill_items,space_agent_reference TO aet_identity;
GRANT EXECUTE ON FUNCTION bind_space_definition(bigint,integer,bytea),read_space_skill(bigint,integer,text),
    pin_space_skill(bigint,integer,text),space_agent_impact(bigint,integer) TO aet_identity;

GRANT EXECUTE ON FUNCTION mcp_access(bigint,bigint,bigint,boolean) TO aet_identity;
GRANT SELECT(scope_id,org_id,workspace_id,principal_id,enabled,is_admin),UPDATE(scope_id) ON membership TO aet_identity;
GRANT SELECT,INSERT(credential_id,org_id,workspace_id,owner_id,endpoint,ca_digest,sealed,version)
    ON mcp_credential TO aet_identity;
GRANT USAGE ON SEQUENCE mcp_credential_credential_id_seq TO aet_identity;

GRANT SELECT,INSERT,UPDATE(name,revision,draft,report,tried),DELETE ON mcp_connection TO aet_identity;
GRANT SELECT,INSERT,UPDATE(disabled_at) ON mcp_publication TO aet_identity;
GRANT SELECT,INSERT,UPDATE(response) ON mcp_receipt TO aet_identity;
GRANT EXECUTE ON FUNCTION lock_mcp_publication(bigint,integer) TO aet_identity;
GRANT EXECUTE ON FUNCTION bind_mcp_expert(bigint,bigint,integer,bigint) TO aet_identity;
GRANT SELECT,INSERT ON mcp_package_pin TO aet_identity;
GRANT EXECUTE ON FUNCTION mcp_package_variable(bigint,text,text) TO aet_identity;
GRANT EXECUTE ON FUNCTION mcp_import_variable(bigint,text,text) TO aet_identity;
GRANT EXECUTE ON FUNCTION mcp_impact(bigint,integer) TO aet_identity;
GRANT EXECUTE ON FUNCTION bind_space_mcp(bigint,integer) TO aet_identity;
GRANT EXECUTE ON FUNCTION active_mcp_version(bigint,bigint,integer) TO aet_identity;
