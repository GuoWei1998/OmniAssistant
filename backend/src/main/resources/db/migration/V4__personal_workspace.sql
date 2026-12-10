alter table workspaces add column is_personal boolean not null default false;
create unique index workspaces_personal_owner on workspaces(user_id) where is_personal and not archived;
