#!/bin/bash
# 파일 하나를 받으면서 바로 1.9GB 씩 나눠 올림. 디스크에는 한 조각만 둠.
# 전부 올라가고 크기가 맞을 때만 "이름.ok"(크기, sha256, 조각 수)를 남김. 이것이 없으면 다음에 처음부터 다시 받음.
# 합치기: cat 이름.part-* > 이름
set -o pipefail
name=$1 url=$2
export name UPLOAD=${UPLOAD:-gh release upload packs --clobber}
want=$(curl -fsSIL --retry 3 -A skill-archive-collector/1.0 "$url" | tr -d '\r' | awk 'tolower($1)=="content-length:"{n=$2} END{print n}')
send='cat > "$name.$FILE" && $UPLOAD "$name.$FILE" >&2 && rm -f "$name.$FILE"'
curl -fsSL --speed-limit 50000 --speed-time 60 -A skill-archive-collector/1.0 "$url" |
  tee >(sha256sum | cut -d' ' -f1 > "$name.sha") >(wc -c > "$name.size") |
  split -b "${PART:-1900M}" --filter="$send" - part- || exit 1
sleep 1
got=$(cat "$name.size")
if [ -z "$want" ] || [ "$got" != "$want" ]; then echo "크기가 다름: 받은 $got, 원래 $want" >&2; exit 1; fi
echo "$got $(cat "$name.sha") $url" > "$name.ok"
$UPLOAD "$name.ok" >&2
