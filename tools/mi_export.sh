#!/usr/bin/env bash
# Конвертира архив на Microinvest (MS SQL Server .bak, или .zip с .bak вътре) в microinvest_export.zip
# с CSV таблици за Импорт в приложението. Всичко временно (контейнери, мрежа, файлове) се изтрива накрая.
#
#   ./tools/mi_export.sh /път/до/архив.zip            -> ./microinvest_export.zip
#   ./tools/mi_export.sh /път/до/база.bak  изход.zip
#
# Нужни: docker, ~2 GB свободна RAM, интернет (за mcr.microsoft.com/mssql/server и python образите).
set -euo pipefail

SRC="${1:?Употреба: $0 архив.zip|база.bak [изход.zip]}"
OUT="$(realpath -m "${2:-microinvest_export.zip}")"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ID="mi-export-$$"
WORK="$(mktemp -d)"
PW="Mi$(head -c 12 /dev/urandom | od -An -tx1 | tr -d ' \n')!Aa1"

cleanup() {
  docker rm -f "$ID-sql" >/dev/null 2>&1 || true
  docker network rm "$ID" >/dev/null 2>&1 || true
  rm -rf "$WORK"
}
trap cleanup EXIT

mkdir -p "$WORK/backup"
case "${SRC,,}" in
  *.zip)
    unzip -q -o "$SRC" -d "$WORK/in"
    BAK="$(find "$WORK/in" -type f -iname '*.bak' | head -n1)"
    [ -n "$BAK" ] || { echo "В архива няма .bak файл."; exit 1; }
    mv "$BAK" "$WORK/backup/db.bak" ;;
  *.bak) cp "$SRC" "$WORK/backup/db.bak" ;;
  *) echo "Очаква се .zip или .bak"; exit 1 ;;
esac

if [ "$(head -c 4 "$WORK/backup/db.bak")" != "TAPE" ]; then
  echo "Внимание: файлът не изглежда като SQL Server архив (липсва MTF заглавие 'TAPE'). Продължавам все пак."
fi
chmod -R a+rwX "$WORK"

echo "Стартиране на временен SQL Server..."
docker network create "$ID" >/dev/null
docker run -d --name "$ID-sql" --network "$ID" \
  -e ACCEPT_EULA=Y -e MSSQL_SA_PASSWORD="$PW" -e MSSQL_PID=Developer \
  -v "$WORK/backup:/backup" \
  mcr.microsoft.com/mssql/server:2022-latest >/dev/null

docker run --rm --network "$ID" -e HOST="$ID-sql" -e PW="$PW" \
  -v "$WORK:/work" -v "$HERE/mi_export.py:/mi_export.py:ro" \
  python:3.12-slim sh -c "pip install -q --disable-pip-version-check --root-user-action=ignore pymssql && python -u /mi_export.py" \
  || { echo; echo "Грешка. Лог на SQL Server:"; docker logs --tail 30 "$ID-sql"; exit 1; }

cp "$WORK/microinvest_export.zip" "$OUT"
echo "Файл за импорт: $OUT"
