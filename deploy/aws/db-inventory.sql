-- REQ-594 phase 2 step 5, the inventory (deploy/aws/db-inventory.sh runs this in a read-only session).
-- Catalogs and counts only: no row of an application table, no statement text of another session.
-- A setting's value can hold anything, a connection string with its password included (a custom setting may be
-- any text). So a value is printed only when it cannot carry one: a setting whose type is a number, a switch or
-- one of a fixed list of words, or one of the names below, whose values are names of schemas, zones, locales
-- and libraries. Every other value reads "(value withheld)"; its name is still printed.
\set safe '\'search_path\',\'timezone\',\'log_timezone\',\'datestyle\',\'intervalstyle\',\'client_encoding\',\'server_encoding\',\'lc_messages\',\'lc_monetary\',\'lc_numeric\',\'lc_time\',\'default_text_search_config\',\'default_tablespace\',\'shared_preload_libraries\',\'rds.extensions\',\'rds.allowed_extensions\''
\echo SECTION identity
select current_database() as database, current_user as connected_as, current_setting('server_version') as version,
       pg_encoding_to_char(d.encoding) as encoding, d.datcollate as collate, d.datctype as ctype,
       pg_size_pretty(pg_database_size(d.datname)) as size, r.rolname as owner, coalesce(d.datacl::text, '') as acl
  from pg_database d join pg_roles r on r.oid = d.datdba where d.datname = current_database();
\echo SECTION databases
select datname, pg_size_pretty(pg_database_size(datname)) as size from pg_database where not datistemplate order by 1;
\echo SECTION schemas
select n.nspname as schema, r.rolname as owner, coalesce(n.nspacl::text, '') as acl
  from pg_namespace n join pg_roles r on r.oid = n.nspowner
 where n.nspname not like 'pg\_%' and n.nspname <> 'information_schema' order by 1;
\echo SECTION tables
select n.nspname as schema, c.relname as "table", r.rolname as owner, c.relkind as kind, c.relrowsecurity as row_security,
       pg_total_relation_size(c.oid) as bytes, coalesce(c.relacl::text, '') as acl
  from pg_class c join pg_namespace n on n.oid = c.relnamespace join pg_roles r on r.oid = c.relowner
 where c.relkind in ('r', 'p', 'v', 'm', 'f', 'S') and n.nspname not like 'pg\_%' and n.nspname <> 'information_schema'
 order by 1, 2;
\echo SECTION column-rights
select n.nspname as schema, c.relname as "table", a.attname as "column", a.attacl::text as acl
  from pg_attribute a join pg_class c on c.oid = a.attrelid join pg_namespace n on n.oid = c.relnamespace
 where a.attacl is not null and n.nspname not like 'pg\_%' and n.nspname <> 'information_schema' order by 1, 2, 3;
\echo SECTION row-counts
\echo table|rows
\t on
select format('select %L, count(*) from %I.%I', n.nspname || '.' || c.relname, n.nspname, c.relname)
  from pg_class c join pg_namespace n on n.oid = c.relnamespace
 where c.relkind in ('r', 'p') and n.nspname not like 'pg\_%' and n.nspname <> 'information_schema' order by 1
\gexec
\t off
\echo SECTION tables-without-a-primary-key
select n.nspname as schema, c.relname as "table" from pg_class c join pg_namespace n on n.oid = c.relnamespace
 where c.relkind in ('r', 'p') and n.nspname not like 'pg\_%' and n.nspname <> 'information_schema'
   and not exists (select 1 from pg_constraint k where k.conrelid = c.oid and k.contype = 'p') order by 1, 2;
\echo SECTION sequences
select schemaname as schema, sequencename as sequence, sequenceowner as owner, data_type, start_value, min_value,
       max_value, increment_by, cycle, last_value from pg_sequences order by 1, 2;
\echo SECTION sequences-is-called
\echo sequence|last_value|is_called
\t on
select format('select %L, last_value, is_called from %I.%I', schemaname || '.' || sequencename, schemaname, sequencename)
  from pg_sequences order by 1
\gexec
\t off
\echo SECTION sequences-owned-by
select s.relname as sequence, t.relname as "table", a.attname as "column"
  from pg_depend d join pg_class s on s.oid = d.objid and s.relkind = 'S'
  join pg_class t on t.oid = d.refobjid join pg_attribute a on a.attrelid = t.oid and a.attnum = d.refobjsubid
 where d.deptype in ('a', 'i') order by 1;
\echo SECTION large-objects
select count(*) as large_objects from pg_largeobject_metadata;
\echo SECTION extensions
select e.extname as extension, e.extversion as version, n.nspname as schema from pg_extension e
  join pg_namespace n on n.oid = e.extnamespace order by 1;
\echo SECTION roles
select rolname as role, rolsuper as super, rolcreaterole as createrole, rolcreatedb as createdb, rolcanlogin as login,
       rolreplication as replication, rolbypassrls as bypassrls, rolconnlimit as connlimit from pg_roles order by 1;
\echo SECTION role-memberships
select g.rolname as role, m.rolname as member, coalesce(b.rolname, '') as granted_by, a.admin_option, a.inherit_option,
       a.set_option
  from pg_auth_members a join pg_roles g on g.oid = a.roleid join pg_roles m on m.oid = a.member
  left join pg_roles b on b.oid = a.grantor order by 1, 2;
\echo SECTION default-privileges
select r.rolname as for_role, coalesce(n.nspname, '(all schemas)') as schema, d.defaclobjtype as kind, d.defaclacl::text as acl
  from pg_default_acl d join pg_roles r on r.oid = d.defaclrole left join pg_namespace n on n.oid = d.defaclnamespace order by 1, 2, 3;
\echo SECTION database-and-role-settings
select coalesce(d.datname, '(all databases)') as database, coalesce(r.rolname, '(all roles)') as role,
       split_part(c.item, '=', 1) as setting,
       case when lower(split_part(c.item, '=', 1)) in (:safe) then substr(c.item, strpos(c.item, '=') + 1)
            else '(value withheld)' end as value
  from pg_db_role_setting s cross join lateral unnest(s.setconfig) as c(item)
  left join pg_database d on d.oid = s.setdatabase left join pg_roles r on r.oid = s.setrole order by 1, 2, 3;
\echo SECTION settings-not-at-their-default
select name, case when vartype in ('bool', 'enum', 'integer', 'real') or lower(name) in (:safe) then setting
                  else '(value withheld)' end as setting, source
  from pg_settings where source not in ('default', 'override', 'client', 'session') order by 1;
\echo SECTION functions
select n.nspname as schema, p.proname as function, p.prokind as kind, r.rolname as owner, l.lanname as language,
       coalesce(p.proacl::text, '') as acl
  from pg_proc p join pg_namespace n on n.oid = p.pronamespace join pg_roles r on r.oid = p.proowner
  join pg_language l on l.oid = p.prolang
 where n.nspname not like 'pg\_%' and n.nspname <> 'information_schema' order by 1, 2;
\echo SECTION triggers
select n.nspname as schema, c.relname as "table", t.tgname as trigger from pg_trigger t join pg_class c on c.oid = t.tgrelid
  join pg_namespace n on n.oid = c.relnamespace where not t.tgisinternal order by 1, 2, 3;
\echo SECTION event-triggers
select evtname as event_trigger, evtevent as event, evtenabled as enabled from pg_event_trigger order by 1;
\echo SECTION row-security-policies
select schemaname as schema, tablename as "table", policyname as policy from pg_policies order by 1, 2, 3;
\echo SECTION types
select n.nspname as schema, t.typname as type, t.typtype as kind, r.rolname as owner, coalesce(t.typacl::text, '') as acl
  from pg_type t join pg_namespace n on n.oid = t.typnamespace join pg_roles r on r.oid = t.typowner
 where t.typtype in ('e', 'd', 'r') and n.nspname not like 'pg\_%' and n.nspname <> 'information_schema' order by 1, 2;
\echo SECTION constraints-and-indexes
select (select count(*) from pg_constraint k join pg_namespace n on n.oid = k.connamespace
         where n.nspname not like 'pg\_%' and n.nspname <> 'information_schema') as constraints,
       (select count(*) from pg_indexes where schemaname not like 'pg\_%' and schemaname <> 'information_schema') as indexes;
\echo SECTION replication
select current_setting('wal_level') as wal_level,
       (select count(*) from pg_replication_slots) as slots,
       (select count(*) from pg_publication) as publications,
       (select count(subname) from pg_subscription) as subscriptions;
\echo SECTION who-is-connected
select coalesce(usename::text, '(none)') as "user", coalesce(application_name, '') as application, backend_type,
       coalesce(state, '') as state, count(*) as sessions
  from pg_stat_activity group by 1, 2, 3, 4 order by 1, 2, 3, 4;
\echo SECTION migration-version
select version_num from alembic_version;
\echo SECTION end
