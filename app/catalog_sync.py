"""Синхронизация на ценови листи от B2B магазини (фонова нишка от сайта или cron: `python catalog_sync.py`)."""
import sys
import time
from datetime import datetime

import catalog
import db
import mailer


def _status(sid, text, **extra):
    con = db.connect()
    with con:
        sets = {"last_status": text[:500], **extra}
        con.execute(f"UPDATE catalog_sources SET {', '.join(f'{k}=?' for k in sets)} WHERE id=?", [*sets.values(), sid])
    con.close()


def run(sid):
    import odoo_shop
    con = db.connect()
    s = con.execute("SELECT * FROM catalog_sources WHERE id=?", (sid,)).fetchone()
    con.close()
    if not s or s["kind"] != "odoo":
        return False
    s = dict(s)
    last = [0.0]

    def progress(msg):
        if time.time() - last[0] > 2:
            last[0] = time.time()
            _status(sid, msg, running_since=time.time())

    _status(sid, "Вход в B2B…", running_since=time.time())
    try:
        shop = odoo_shop.OdooShop(s["base_url"], s["login"] or "", mailer.decrypt(s["password_enc"] or ""), progress=progress)
        items = shop.sync(s["categories"])
        con = db.connect()
        with con:
            new, upd = catalog.upsert_items(con, s["company_id"], sid, items, deactivate_missing=True)
        con.close()
        msg = f"✓ {len(items)} артикула ({new} нови, {upd} обновени), {sum(1 for i in items if i['brand'])} с марка"
        _status(sid, msg, last_sync=datetime.now().isoformat(timespec="seconds"), last_count=len(items), running_since=None)
        return True
    except Exception as e:
        _status(sid, f"Грешка: {e}", running_since=None)
        return False


if __name__ == "__main__":
    db.init()
    con = db.connect()
    ids = [r["id"] for r in con.execute("SELECT id FROM catalog_sources WHERE kind='odoo' ORDER BY id")]
    con.close()
    ok = all([run(i) for i in ids])
    con = db.connect()
    for r in con.execute("SELECT name, last_status FROM catalog_sources WHERE kind='odoo'"):
        print(f"{r['name']}: {r['last_status']}")
    sys.exit(0 if ok else 1)
