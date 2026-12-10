alter table sessions add column current_snapshot_id varchar(36) references workspace_snapshots(id);
alter table runs add column result_snapshot_id varchar(36) references workspace_snapshots(id);

update sessions s set current_snapshot_id = (
    select snapshot_id from runs r where r.session_id=s.id and r.kind='task'
    and r.status='completed' and r.snapshot_id is not null order by r.created_at desc limit 1
);
