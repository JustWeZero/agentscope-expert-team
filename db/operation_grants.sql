-- Separate trusted intent issuer and post-deletion verifier.
GRANT USAGE ON SCHEMA public TO aet_acceptor,aet_verifier;
GRANT SELECT,UPDATE(scope_id) ON membership TO aet_acceptor;
GRANT SELECT ON resource,resource_version TO aet_acceptor;
GRANT SELECT(operation_id),INSERT(scope_id,task_id,business_key,request_hash,connection_id,
    connection_version,remote_identity_version,credential_version,query_ref) ON intent TO aet_acceptor;
GRANT EXECUTE ON FUNCTION clear_verification(bigint,bigint,bigint,integer,uuid,uuid,uuid) TO aet_verifier;

GRANT SELECT(scope_id,operation_id,connection_id,connection_version,remote_identity_version,credential_version,query_ref) ON verification TO aet_verifier;
GRANT SELECT ON a2a_verification TO aet_verifier;
