#!/usr/bin/env bash
# cURL 7.76+ does all HTTP. Python 3 only handles JSON.
set -euo pipefail
base="${AET_BASE%/}/api/v1"
: "${AET_TOKEN:?set AET_TOKEN}"
py=${PYTHON:-python3}
api() {
  local path=$1
  shift
  printf 'Authorization: Bearer %s\n' "$AET_TOKEN" |
    curl -q --silent --show-error --fail --no-buffer --max-time 20 -H @- \
      -H 'X-Requested-With: aet-web' -H 'Content-Type: application/json' "$@" "$base/$path"
}
json() {
  "$py" -c "import json,sys; a=sys.argv[1:]; d=json.load(sys.stdin); $1" "${@:2}"
}
case "$1" in
  submit)
    target=$(echo '{}' | json 'print(json.dumps(dict(mode="supervisor",resource_id=a[0],version=int(a[1]))))' "$2" "$3")
    body=$(api chat/preview -d "$target" |
      json 'print(json.dumps(dict(**json.loads(a[0]),fingerprint=d["fingerprint"],command="submit",message=a[1])))' "$target" "$5")
    api tasks -H "Idempotency-Key: $4" -d "$body" ;;
  next)
    # End this sample after a short window even if the task is still active.
    frames=$(api "tasks/$2/stream" --max-time 3 -H "Last-Event-ID: $3" 2>/dev/null || {
      code=$?
      if [ "$code" != 28 ]; then exit "$code"; fi
    })
    printf '%s\n' "$frames" | "$py" -c '
import json,sys
event=next((json.loads(line[6:]) for line in sys.stdin if line.startswith("data: ")), {})
if event.get("previous") != sys.argv[1]: sys.exit(event.get("code", "no matching event"))
print(json.dumps(event))' "$3" ;;
  reply)
    body=$(api "tasks/$2" | json '
q=next(q for q in d["questions"] if q["question_id"] == a[0])
link={k:q[k] for k in ("root_id","revision_no","task_id","attempt_no","question_id","wait_version")}
print(json.dumps(dict(**link,command="reply",answer=a[1])))' "$3" "$5")
    api "tasks/$2/replies" -H "Idempotency-Key: $4" -d "$body" ;;
  read)
    view=$(api "tasks/$2")
    children=$(api "tasks/$2/graph" | json 'print(json.dumps([n for n in d["nodes"] if n["parent_id"] and n["root_id"]==a[0]]))' "$2")
    pin=$(printf '%s' "$view" | json 'p=d["final_result_ref"]; print("tasks/{root_id}/results/{ref}/{version}/content".format(**p) if p else "")')
    result=null
    if [ -n "$pin" ]; then
      result=$(api "$pin" | "$py" -c 'import json,sys; print(json.dumps(sys.stdin.read()))')
    fi
    printf '{"snapshot":%s,"children":%s,"result":%s}\n' "$view" "$children" "$result" ;;
  *) echo "submit | next | read | reply" >&2; exit 2 ;;
esac
