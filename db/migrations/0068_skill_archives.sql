CREATE TABLE skill_archive (
    scope_id bigint,
    package_id bigint,
    digest digest256 NOT NULL,
    content bytea NOT NULL CHECK (octet_length(content) <= 34603008 AND sha256(content) = digest),
    PRIMARY KEY (scope_id, package_id, digest),
    FOREIGN KEY (scope_id, package_id) REFERENCES capability_package
);
ALTER TABLE skill_archive ENABLE ROW LEVEL SECURITY;
CREATE POLICY install_archive ON skill_archive FOR INSERT WITH CHECK (
    scope_id = nullif(current_setting('app.scope_id',true),'')::bigint
    AND EXISTS (
        SELECT FROM capability_package p
        WHERE (p.scope_id,p.package_id)=(skill_archive.scope_id,skill_archive.package_id)
          AND p.publisher_scope_id IS NULL AND p.removed_at IS NULL
          AND p.draft #>> '{skills,0,archive,digest}' = encode(skill_archive.digest,'hex')
    )
);
CREATE POLICY read_bound_archive ON skill_archive FOR SELECT USING (
    EXISTS (
        SELECT FROM capability_package p
        JOIN capability_release r
          ON (r.scope_id,r.package_id,r.version)=(p.scope_id,p.package_id,p.active_version)
        WHERE p.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
          AND coalesce(p.publisher_scope_id,p.scope_id)=skill_archive.scope_id
          AND p.package_id=skill_archive.package_id
          AND p.enabled AND p.removed_at IS NULL AND NOT r.drifted
          AND r.manifest #>> '{skills,0,archive,digest}' = encode(skill_archive.digest,'hex')
    )
);
