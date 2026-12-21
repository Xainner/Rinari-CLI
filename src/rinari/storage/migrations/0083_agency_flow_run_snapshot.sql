-- A flow run keeps the flow as it was when it started (0.4.6). An edit of the
-- flow, by the owner or by the chief, never changes the steps, who does them
-- or who approves them in a run in progress. flow_json: {name, description,
-- steps} of that moment, as agency_flows keeps them.
-- Runs still running take their flow as it is now, approvals unchanged.
-- Finished runs keep NULL and go on reading the flow for their name.
-- NOTE: no semicolons in comments (the runner splits on them).
ALTER TABLE agency_flow_runs ADD COLUMN flow_json TEXT;

UPDATE agency_flow_runs
   SET flow_json = (
       SELECT json_object(
           'name', f.name, 'description', f.description, 'steps', json(f.steps_json)
       )
         FROM agency_flows f
        WHERE f.id = agency_flow_runs.flow_id
   )
 WHERE status = 'running';
