-- Run after scheduler_grants.sql. No minting business intents or deleting tasks.
GRANT SELECT,INSERT ON step,stored_object,checkpoint,object_ref TO aet_scheduler;
GRANT SELECT ON current_checkpoint TO aet_scheduler;
GRANT SELECT,INSERT(object_key,scope_id),UPDATE(scope_id) ON checkpoint_upload TO aet_scheduler;
GRANT SELECT,UPDATE(scope_id) ON intent TO aet_scheduler;
GRANT SELECT,INSERT,UPDATE(observation,tracking,receipt_ref) ON operation TO aet_scheduler;
GRANT INSERT(scope_id,task_id,attempt_no,event_id,action,action_version) ON outbox TO aet_scheduler;
GRANT EXECUTE ON FUNCTION collect_uploads(text[]),finish_collection(text[]) TO aet_scheduler;
