-- The private dispatch process never receives this role's credentials.
GRANT aet_scheduler TO aet_runner;
GRANT SELECT (message,input_hash,effort) ON revision TO aet_runner;
GRANT SELECT, INSERT ON expert_output TO aet_runner;
GRANT SELECT ON turn_stats, preset_release TO aet_runner;

GRANT SELECT, INSERT ON context_summary TO aet_runner;
