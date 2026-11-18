# REQ-594 phase 2, step 5, plan section 15: the program of the disposable task that makes the application's role
# and its database inside the new cluster. deploy/aws/setup-database-role.sh puts this text into the task; it is
# plain sh for the postgres image and is also run as it is by the tests (against a stand-in psql, and against a
# real PostgreSQL 16.13). Its steps are numbered as in the plan.
#   ADMIN_URL, NEXT_URL  the master's and the application's connection strings (injected by ECS; never printed)
#   ROLE_MODE            apply | check (check: read-only sessions, nothing is made or set)
#   ROLE_NAME, ROLE_DB   the role and the database (runrobin, testrobin)
#   ROLE_HOST            the cluster's writer endpoint as the operator's script read it from AWS
#   ROLE_WRITER          the writer's own name, as the server itself must give it
#   ROLE_TRIES, ROLE_PAUSE  how often the first connection is tried while the cluster resumes, and the pause
#   ROLE_CALL_S          the longest one call of the client may take, whatever the server does (150)
#   ROLE_DEADLINE        when the program ends itself (480), with or without an operator. The longest a run can
#                        take is this, plus the call that is running then, plus one more call when the program
#                        has to take its own grant away: 480 + 150 + 150 s
# The application's credential never reaches the server as text: the client hashes it before any statement names it
# (psql's \password), so no statement log can hold it, and it is on no command line.
# Every session carries a statement and a lock bound, every call of the client a bound of its own, and the program a
# deadline: a server that stalls, a held lock or a lost operator cannot keep the task, and the cluster, awake.
# Every line it prints begins with "ROLE "; the last one is "ROLE done rc=<n>". No credential and no address is
# printed: a failure is reported as one of a fixed list of causes, or with PostgreSQL's own message with any
# address replaced.
set -u
umask 077
d=$(mktemp -d) || { echo "ROLE done rc=1"; exit 1; }
say() { echo "ROLE $*"; }
granted=0
deadline=${ROLE_DEADLINE:-480}
main=$$
# The program's own end, whoever started it. The watcher takes its sleep with it when the program ends first, so
# nothing of a finished run stays behind on the machine that ran it.
( nap=; trap 'kill "$nap" 2>/dev/null; exit 0' TERM; sleep "$deadline" & nap=$!; wait "$nap" && kill -TERM "$main" ) >/dev/null 2>&1 &
watch=$!
# At every end: the watcher's sleep first (by its parent, where the system can), then the watcher.
trap 'pkill -TERM -P "$watch" 2>/dev/null; kill "$watch" 2>/dev/null; rm -rf "$d"' EXIT
stop() { say "STOPPED: $*"; say "done rc=1"; exit 1; }
clean() { sed -E 's/"[^" ]*\.amazonaws\.com"/"(the database)"/g; s/\(([0-9]{1,3}\.){3}[0-9]{1,3}\)/(address)/g; s#postgres(ql)?(\+[a-z0-9]+)?://[^ ]*#(address)#g' "$1" | head -n 5 | tr '\n' ' '; }

# --- step 1: both strings, before any connection -------------------------------------------------------------------
parts() {  # $1 a connection string, $2 a prefix: sets <prefix>_user, _phrase, _host, _port, _db; fails on any other shape
  rest=$1
  case "$rest" in postgresql+*://*|postgres+*://*|postgresql://*|postgres://*) rest=${rest#*://} ;; *) return 1 ;; esac
  case "$rest" in *\?*|*\#*|*' '*) return 1 ;; esac          # no option, nothing after the database's name
  case "$rest" in *@*/*) ;; *) return 1 ;; esac
  cred=${rest%@*}; place=${rest##*@}
  case "$cred" in *:*) ;; *) return 1 ;; esac
  case "$place" in *:*/*) ;; *) return 1 ;; esac
  hostport=${place%%/*}; base=${place#*/}
  case "$base" in ""|*/*) return 1 ;; esac
  eval "$2_user=\${cred%%:*}; $2_phrase=\${cred#*:}; $2_host=\${hostport%:*}; $2_port=\${hostport##*:}; $2_db=\$base"
}
plain() { case "$1" in ""|*[!A-Za-z0-9_-]*) return 1 ;; esac; }   # what the setup's generator makes: nothing to encode or quote
name_ok() { case "$1" in ""|[!a-z_]*|*[!a-z0-9_]*) return 1 ;; esac; }

MODE=${ROLE_MODE:-}
case "$MODE" in apply|check) ;; *) stop "the mode is neither apply nor check" ;; esac
name_ok "${ROLE_NAME:-}" && name_ok "${ROLE_DB:-}" || stop "the role's or the database's name is not a plain name"
[ -n "${ROLE_HOST:-}" ] && [ -n "${ROLE_WRITER:-}" ] || stop "the writer's endpoint or name was not given"
parts "${ADMIN_URL:-}" a || stop "the master's string is not a PostgreSQL address without options"
parts "${NEXT_URL:-}" n || stop "the application's string is not a PostgreSQL address without options"
unset ADMIN_URL NEXT_URL
[ "$a_host" = "$ROLE_HOST" ] && [ "$a_port" = 5432 ] || stop "the master's string does not name this cluster's writer endpoint and port"
[ "$n_host" = "$ROLE_HOST" ] && [ "$n_port" = 5432 ] || stop "the application's string does not name this cluster's writer endpoint and port"
[ "$n_user" = "$ROLE_NAME" ] || stop "the application's string names another user"
[ "$n_db" = "$ROLE_DB" ] || stop "the application's string names another database"
[ "$a_user" != "$ROLE_NAME" ] || stop "the master's string names the application's role"
plain "$a_phrase" && plain "$n_phrase" || stop "a string's credential has a character the setup's generator never makes"
say "strings: both name this cluster's writer endpoint, port 5432; the application's names ${ROLE_NAME} and ${ROLE_DB}; no option"

command -v timeout >/dev/null || stop "this image has no timeout program: no call could be bounded, so none is made"
export PGCONNECT_TIMEOUT=20 PGAPPNAME=testrobin-db-role PGSSLMODE=require
call_s=${ROLE_CALL_S:-150}
bounds="-c statement_timeout=120000 -c lock_timeout=5000"   # on every session, before its first statement
[ -z "${ROLE_NO_TLS:-}" ] || export PGSSLMODE=disable       # the tests' local server has no certificate
readonly_on="-c default_transaction_read_only=on $bounds"
as_master() { export PGHOST=$a_host PGPORT=$a_port PGUSER=$a_user PGPASSWORD=$a_phrase PGDATABASE=$1; }
as_app() { export PGHOST=$n_host PGPORT=$n_port PGUSER=$n_user PGPASSWORD=$n_phrase PGDATABASE=$n_db; }
# One statement or script from stdin, with the names as psql variables; its rows on stdout, its errors in $d/err.
# A call that does not end within its bound is ended (timeout's status 124) and reads as a failure of that call.
q() {
  timeout "$call_s" psql -X -w -q -A -t -F '|' -v ON_ERROR_STOP=1 -v r="$ROLE_NAME" -v d="$ROLE_DB" "$@" 2>"$d/err"
  rc=$?
  [ "$rc" != 124 ] || echo "no answer from the server within ${call_s} s" >"$d/err"
  return "$rc"
}
ask() { q "$@" || stop "a read failed: $(clean "$d/err")"; }

# --- step 2: the master's connection, through the cluster's resume ---------------------------------------------------
export PGOPTIONS="$bounds"
[ "$MODE" = check ] && export PGOPTIONS="$readonly_on"
# The deadline: the program says so, takes its own grant away if one is out, and ends. The shell acts on it once the
# client's running call has returned, which its own bound sees to.
on_deadline() {
  say "STOPPED: the task's own deadline of ${deadline} s was reached"
  if [ "$granted" = 1 ]; then
    as_master postgres
    if echo 'revoke :"r" from current_user;' | q; then say "the master's right to act as the role was taken away again"
    else say "the master's right to act as the role could NOT be taken away: the next run does it, and --check fails until then"; fi
  fi
  say "done rc=1"; exit 1
}
trap on_deadline TERM
as_master postgres
began=$(date +%s); try=0; tries=${ROLE_TRIES:-12}
while :; do
  try=$((try + 1))
  if echo "select 1" | q >/dev/null; then break; fi
  why="a cause not on the list"
  for known in "password authentication failed" "no pg_hba.conf entry" "timeout expired" "Connection refused" \
      "could not translate host name" "does not exist" "SSL" "too many connections" "the database system is starting up"; do
    if grep -q -F "$known" "$d/err"; then why=$known; break; fi
  done
  case "$why" in "password authentication failed"|"no pg_hba.conf entry"|"does not exist") stop "the master could not connect ($why)" ;; esac
  [ "$try" -lt "$tries" ] || stop "the master could not connect in ${try} tries ($why)"
  sleep "${ROLE_PAUSE:-5}"
done
say "connected as the master on try ${try}, $(( $(date +%s) - began )) s after the first"

# --- step 3: which server this is -----------------------------------------------------------------------------------
server() {  # prints the instance's own name; stops when the server is not Aurora or not this plan's writer
  got=$(echo "select aurora_db_instance_identifier()" | q) || stop "this server does not say which Aurora instance it is: $(clean "$d/err")"
  [ "$got" = "$ROLE_WRITER" ] || stop "this server is not this plan's writer (it names itself otherwise)"
}
server
say "server: the writer ${ROLE_WRITER}, as it names itself"

# --- step 4: what exists; nothing is changed yet ---------------------------------------------------------------------
found_role=$(ask <<'SQL'
select rolcanlogin::text || '|' || rolsuper::text || '|' || rolcreatedb::text || '|' || rolcreaterole::text || '|' ||
       rolreplication::text || '|' || rolbypassrls::text from pg_roles where rolname = :'r';
SQL
)
memberships=$(ask <<'SQL'
select count(*) from pg_auth_members m join pg_roles r on r.oid = m.member where r.rolname = :'r';
SQL
)
found_db=$(ask <<'SQL'
select pg_get_userbyid(datdba) || '|' || pg_encoding_to_char(encoding) || '|' || datcollate || '|' || datctype
  from pg_database where datname = :'d';
SQL
)
relations_sql="select count(*) from pg_class c join pg_namespace n on n.oid = c.relnamespace
 where n.nspname not in ('pg_catalog', 'information_schema') and n.nspname not like 'pg\_toast%' and n.nspname not like 'pg\_temp%';"
relations=-
want_db="${ROLE_NAME}|UTF8|en_US.UTF-8|en_US.UTF-8"
if [ -n "$found_db" ]; then
  as_master "$ROLE_DB"
  relations=$(echo "$relations_sql" | ask)
  as_master postgres
fi
say "found: role ${found_role:-absent}; its explicit memberships ${memberships}; database ${found_db:-absent}; relations in it ${relations}"
[ -n "$found_role" ] || [ -z "$found_db" ] || stop "the database exists while the role does not; nothing was changed"
if [ -n "$found_role" ]; then
  IFS='|' read -r f_login f_super f_createdb f_createrole f_repl f_bypass <<EOF
$found_role
EOF
  [ "$f_super" = false ] && [ "$f_repl" = false ] && [ "$f_bypass" = false ] \
    || stop "the role is a superuser, or has replication or the bypass of row security; nothing was changed"
  [ "$memberships" = 0 ] || stop "the role has ${memberships} explicit membership(s); nothing was changed"
fi
if [ -n "$found_db" ]; then
  [ "$found_db" = "$want_db" ] || stop "the database is not owned by the role with UTF8 and en_US.UTF-8; nothing was changed"
  [ "$relations" = 0 ] || stop "the database holds ${relations} relation(s); nothing was changed"
fi

if [ "$MODE" = check ]; then
  [ -n "$found_role" ] && [ -n "$found_db" ] || stop "not made yet: the role or its database is absent (run the setup without --check)"
fi
if [ "$MODE" = apply ]; then
  # --- step 5: the role, by the rights the cluster's master has (it is not a superuser) ------------------------------
  # The credential is set by psql's own \password: the client hashes it (as the server's password_encryption says)
  # and only the hash is in the statement. It is read from this shell's pipe, never from a command line. A role
  # that exists without a credential cannot log in, so making it first opens nothing.
  set_credential() {
    printf '%s\n%s\n' "$n_phrase" "$n_phrase" | timeout "$call_s" psql -X -w -q -v ON_ERROR_STOP=1 -c "\\password \"${ROLE_NAME}\"" >/dev/null 2>"$d/err"
    rc=$?
    [ "$rc" != 124 ] || echo "no answer from the server within ${call_s} s" >"$d/err"
    return "$rc"
  }
  if [ -z "$found_role" ]; then
    q <<'SQL' || stop "the role could not be made: $(clean "$d/err")"
create role :"r" login;
SQL
    set_credential || stop "the role was made and its credential could not be set (run this again): $(clean "$d/err")"
    say "role: made (login, the application's credential; every other attribute PostgreSQL's default)"
  else
    q <<'SQL' || stop "the role could not be set: $(clean "$d/err")"
alter role :"r" login nocreaterole nocreatedb;
SQL
    set_credential || stop "the role's credential could not be set: $(clean "$d/err")"
    say "role: set (login, no creating of roles or databases, the application's credential)"
  fi
  # --- step 6: the database; no transaction joins it to step 5 (step 7) ----------------------------------------------
  if [ -z "$found_db" ]; then
    create() { q <<'SQL'
create database :"d" owner :"r" template template0 encoding 'UTF8' lc_collate 'en_US.UTF-8' lc_ctype 'en_US.UTF-8';
SQL
    }
    if create; then
      say "database: made by the master as it is"
    elif grep -q -F 'must be able to SET ROLE' "$d/err"; then
      granted=1
      q <<'SQL' || stop "the master could not be given the right to act as the role: $(clean "$d/err")"
grant :"r" to current_user with set true, inherit false;
SQL
      made=0; create && made=1
      cp "$d/err" "$d/create.err"
      q <<'SQL' || stop "the master's right to act as the role could NOT be taken away again: $(clean "$d/err")"
revoke :"r" from current_user;
SQL
      granted=0
      [ "$made" = 1 ] || stop "the database could not be made: $(clean "$d/create.err")"
      say "database: made; the master was given the right to act as the role for that statement, and it was taken away again"
    else
      stop "the database could not be made: $(clean "$d/err")"
    fi
  else
    say "database: there already, as it should be, and empty"
  fi
  # Whatever an interrupted earlier run left: the master's own grant of the role to itself is taken away, every time
  # (PostgreSQL only notes it when there is none). The admin option it has as the role's creator is another's grant
  # and stays. Step 8 fails if any role may still act as the application's.
  q <<'SQL' || stop "the master's right to act as the role could NOT be taken away: $(clean "$d/err")"
set client_min_messages = error;
revoke :"r" from current_user;
SQL
fi

# --- step 8: the application's own connection, read-only, and everything read back ------------------------------------
export PGOPTIONS="$readonly_on"
as_app
echo "select 1" | q >/dev/null || stop "the application's role could not connect with its string: $(clean "$d/err")"
[ "$(echo 'show transaction_read_only' | ask)" = on ] || stop "the read-back's session is not read-only"
server
who=$(echo "select current_user || '|' || session_user || '|' || current_database()" | ask)
attributes=$(ask <<'SQL'
select rolcanlogin::text || '|' || rolsuper::text || '|' || rolcreatedb::text || '|' || rolcreaterole::text || '|' ||
       rolreplication::text || '|' || rolbypassrls::text from pg_roles where rolname = current_user;
SQL
)
explicit=$(echo "select count(*) from pg_auth_members m join pg_roles r on r.oid = m.member where r.rolname = current_user" | ask)
acting=$(echo "select count(*) from pg_auth_members m join pg_roles r on r.oid = m.roleid where r.rolname = current_user and (m.set_option or m.inherit_option)" | ask)
database=$(ask <<'SQL'
select pg_get_userbyid(datdba) || '|' || pg_encoding_to_char(encoding) || '|' || datcollate || '|' || datctype
  from pg_database where datname = current_database();
SQL
)
may=$(echo "select has_schema_privilege(current_user, 'public', 'CREATE')::text" | ask)
relations=$(echo "$relations_sql" | ask)
say "read back: server ${ROLE_WRITER}; user, session user and database ${who}"
say "read back: login, superuser, createdb, createrole, replication, bypassrls ${attributes}"
say "read back: explicit memberships ${explicit}; roles that may act as it ${acting}"
say "read back: database owner, encoding, collation, character type ${database}"
say "read back: may create in public ${may}; relations ${relations}"
bad=""
[ "$who" = "${ROLE_NAME}|${ROLE_NAME}|${ROLE_DB}" ] || bad="$bad who"
[ "$attributes" = "true|false|false|false|false|false" ] || bad="$bad attributes"
[ "$explicit" = 0 ] || bad="$bad memberships"
[ "$acting" = 0 ] || bad="$bad roles-that-may-act-as-it"
[ "$database" = "$want_db" ] || bad="$bad database"
[ "$may" = true ] || bad="$bad create-in-public"
[ "$relations" = 0 ] || bad="$bad relations"
[ -z "$bad" ] || stop "NOT as the plan says:${bad}"
say "as the plan says (section 14): the role, its database, and nothing more"
say "done rc=0"
exit 0
