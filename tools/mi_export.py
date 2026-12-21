"""Възстановява Microinvest .bak (MS SQL Server) във временен SQL Server и изважда всички
таблици като CSV в един zip, който се качва в Импорт на приложението.
Пуска се от mi_export.sh в python контейнер; не се ползва самостоятелно."""
import csv
import datetime
import decimal
import io
import os
import sys
import time
import zipfile

import pymssql

HOST, PW = os.environ["HOST"], os.environ["PW"]
BAK = "/backup/db.bak"
OUT = "/work/microinvest_export.zip"
DB = "mi_import"


def connect(db="master"):
    return pymssql.connect(server=HOST, user="sa", password=PW, database=db, autocommit=True,
                           login_timeout=5, charset="UTF-8")


def wait_server():
    for i in range(90):
        try:
            connect().close()
            return
        except Exception:
            time.sleep(2)
    sys.exit("SQL Server не стартира за 3 минути (нужни са поне 2 GB свободна RAM).")


def drain(cur):
    while True:
        try:
            if not cur.nextset():
                break
        except Exception:
            break


def restore():
    con = connect()
    cur = con.cursor(as_dict=True)
    cur.execute(f"RESTORE HEADERONLY FROM DISK = N'{BAK}'")
    sets = cur.fetchall()
    drain(cur)
    if not sets:
        sys.exit("Файлът не е валиден SQL Server архив.")
    last = max(s["Position"] for s in sets if s.get("BackupType") in (1, None)) if any(
        s.get("BackupType") == 1 for s in sets) else sets[-1]["Position"]
    print(f"Архив: {sets[-1].get('DatabaseName')} от {sets[-1].get('BackupFinishDate')}, "
          f"SQL Server {sets[-1].get('SoftwareVersionMajor')}.{sets[-1].get('SoftwareVersionMinor')}")
    cur.execute(f"RESTORE FILELISTONLY FROM DISK = N'{BAK}' WITH FILE = {last}")
    files = cur.fetchall()
    drain(cur)
    moves = []
    for i, f in enumerate(files):
        ext = "ldf" if f["Type"] == "L" else ("ndf" if i else "mdf")
        moves.append(f"MOVE N'{f['LogicalName']}' TO N'/var/opt/mssql/data/{DB}_{i}.{ext}'")
    sql = f"RESTORE DATABASE [{DB}] FROM DISK = N'{BAK}' WITH FILE = {last}, REPLACE, RECOVERY, " + ", ".join(moves)
    print("Възстановяване...")
    cur.execute(sql)
    drain(cur)
    con.close()


def cell(v):
    if v is None:
        return ""
    if isinstance(v, datetime.datetime):
        return v.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(v, (datetime.date, datetime.time)):
        return v.isoformat()
    if isinstance(v, decimal.Decimal):
        return format(v.normalize(), "f") if v == v.to_integral() else str(v)
    if isinstance(v, (bytes, bytearray, memoryview)):
        return ""  # снимки/бинарни полета не са нужни
    if isinstance(v, bool):
        return "1" if v else "0"
    return str(v)


def export():
    con = connect(DB)
    cur = con.cursor()
    cur.execute("SELECT TABLE_SCHEMA, TABLE_NAME FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_TYPE='BASE TABLE' ORDER BY TABLE_NAME")
    tables = cur.fetchall()
    total = 0
    with zipfile.ZipFile(OUT, "w", zipfile.ZIP_DEFLATED) as z:
        for schema, name in tables:
            cur.execute(f"SELECT * FROM [{schema}].[{name}]")
            cols = [d[0] for d in cur.description]
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(cols)
            n = 0
            for row in cur:
                w.writerow([cell(v) for v in row])
                n += 1
            fname = name if schema == "dbo" else f"{schema}.{name}"
            z.writestr(f"{fname}.csv", buf.getvalue().encode("utf-8"))
            print(f"  {fname:<30} {n:>8} реда")
            total += n
    con.close()
    print(f"Готово: {len(tables)} таблици, {total} реда -> microinvest_export.zip")


if __name__ == "__main__":
    wait_server()
    restore()
    export()
