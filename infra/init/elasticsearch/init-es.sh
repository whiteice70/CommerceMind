#!/bin/bash
# Idempotent Elasticsearch account bootstrap.
# Creates role cm_search_role and user cm_search only when missing; never resets password.
set -euo pipefail

ADMIN=(-u "$ES_ADMIN_USER:$ES_ADMIN_PASSWORD")
ROLE="cm_search_role"

role_code="$(curl -sS -o /dev/null -w '%{http_code}' "${ADMIN[@]}" "$ES_URL/_security/role/$ROLE")"
if [ "$role_code" = "404" ]; then
  curl -fsS -X PUT "${ADMIN[@]}" -H 'Content-Type: application/json' \
    "$ES_URL/_security/role/$ROLE" --data-binary @- >/dev/null <<'JSON'
{
  "cluster": ["monitor"],
  "indices": [
    {
      "names": ["cm-*"],
      "privileges": ["read", "write", "create_index", "manage", "view_index_metadata"]
    }
  ]
}
JSON
  echo "Created role $ROLE."
elif [ "$role_code" = "200" ]; then
  echo "Role $ROLE already exists; left unchanged."
else
  echo "ERROR: unexpected HTTP $role_code checking role $ROLE" >&2
  exit 1
fi

user_code="$(curl -sS -o /dev/null -w '%{http_code}' "${ADMIN[@]}" "$ES_URL/_security/user/$ES_APP_USER")"
if [ "$user_code" = "404" ]; then
  printf '{"password":"%s","roles":["%s"],"full_name":"CommerceMind Search App"}' \
    "$ES_APP_PASSWORD" "$ROLE" | \
    curl -fsS -X PUT "${ADMIN[@]}" -H 'Content-Type: application/json' \
      "$ES_URL/_security/user/$ES_APP_USER" --data-binary @- >/dev/null
  echo "Created user $ES_APP_USER."
elif [ "$user_code" = "200" ]; then
  echo "User $ES_APP_USER already exists; password left unchanged."
else
  echo "ERROR: unexpected HTTP $user_code checking user $ES_APP_USER" >&2
  exit 1
fi

if ! curl -fsS -u "$ES_APP_USER:$ES_APP_PASSWORD" "$ES_URL/_security/_authenticate" >/dev/null 2>&1; then
  echo "ERROR: $ES_APP_USER cannot authenticate with ES_APP_PASSWORD." >&2
  echo "       Restore the original .env value if the user already existed; never recreate volumes." >&2
  exit 1
fi

echo "Elasticsearch initialization complete (idempotent; existing passwords preserved)."
