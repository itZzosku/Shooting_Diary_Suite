"""Hand-outs: a check on the shooters' own entries. A range officer notes the rounds handed to a shooter from a
box before a stage and the rounds that came back after; the difference is what the shooter should log on the box's
QR form (and pay with its code) as usual. Nothing is logged from here: the officer page and the admins see, per
shooter, box and day, the rounds used by the hand-outs next to the rounds the shooter logged.

  handouts   one row per hand-out: box, ammo, name, rounds out; when returned: rounds back and who took them back;
             cancelled_at for one made by mistake (grp: an entry logged by an earlier version, kept)
"""
import time

from flask import jsonify

from . import (_body, _clean, _club_for, _err, _int, _items_for, _now, _user_names, box_cals, cbp, cdb, MAX_ROUNDS)

SCHEMA = """
CREATE TABLE IF NOT EXISTS handouts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    club_id INTEGER NOT NULL,
    box_id INTEGER NOT NULL,
    item_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    qty_out INTEGER NOT NULL,
    price REAL,
    date TEXT NOT NULL,
    out_at TEXT NOT NULL,
    out_by INTEGER,
    back_qty INTEGER,
    back_at TEXT,
    back_by INTEGER,
    grp TEXT,
    cancelled_at TEXT,
    cancelled_by INTEGER,
    client_id TEXT UNIQUE
);
CREATE INDEX IF NOT EXISTS handouts_club ON handouts(club_id, back_at);
"""


def init_db(conn):
    conn.executescript(SCHEMA)
    if "cancelled_by" not in {r[1] for r in conn.execute("PRAGMA table_info(handouts)")}:
        conn.execute("ALTER TABLE handouts ADD COLUMN cancelled_by INTEGER")


def _today():
    return time.strftime("%Y-%m-%d", time.localtime())


def _key(name):
    return " ".join(str(name or "").lower().split())


def _checks(conn, club_id, rows):
    """(date, box, name) → {used: rounds by returned hand-outs, logged: rounds the shooter logged that day in that box}."""
    out = {}
    for r in rows:
        k = (r["date"], r["box_id"], _key(r["name"]))
        c = out.setdefault(k, {"used": 0, "logged": None, "open": False})
        if r["cancelled_at"]:
            continue                                  # voided: not part of the check
        if r["back_at"]:
            c["used"] += r["qty_out"] - (r["back_qty"] or 0)
        else:
            c["open"] = True
    for (d, box, name), c in out.items():
        c["logged"] = sum(-m["qty"] for m in conn.execute(
            "SELECT name, qty FROM moves WHERE club_id=? AND kind='use' AND date=? AND box_id=? AND voided_at IS NULL "
            "AND COALESCE(note,'')<>'hand-out'", (club_id, d, box)) if _key(m["name"]) == name)
    return out


def _out(conn, rows):
    names = _user_names({r["out_by"] for r in rows} | {r["back_by"] for r in rows} | {r["cancelled_by"] for r in rows} - {None})
    out = []
    for r in rows:
        d = dict(r)
        d["out_by"], d["back_by"], d["cancelled_by"] = (names.get(r["out_by"]), names.get(r["back_by"]),
                                                        names.get(r["cancelled_by"]))
        if r["grp"]:
            m = conn.execute("SELECT ref, paid FROM moves WHERE grp=? LIMIT 1", (r["grp"],)).fetchone()
            d["ref"], d["paid"] = (m["ref"], bool(m["paid"])) if m else (None, False)
        out.append(d)
    if rows:
        checks = _checks(conn, rows[0]["club_id"], rows)
        for d in out:
            d["check"] = checks[(d["date"], d["box_id"], _key(d["name"]))]
    return out


@cbp.get("/api/c/<slug>/handouts")
def api_handouts(slug):
    """Open hand-outs (any day) and the returned ones of ?date= (default today), with the boxes and their ammo."""
    from flask import request
    from . import DATE_RE
    club, _u, _role = _club_for(slug, need="officer")
    conn = cdb()
    day = request.args.get("date") or _today()
    if not DATE_RE.match(day):
        day = _today()
    month = request.args.get("month") or ""
    if month:                                   # the admin page's log: every hand-out of a month (?box= one box)
        if not (len(month) == 7 and DATE_RE.match(month + "-01")):
            return _err("bad_month")
        box = request.args.get("box", type=int)
        rows = conn.execute("SELECT h.*, b.name AS box, i.calibre, i.name AS iname FROM handouts h "
                            "JOIN boxes b ON b.id=h.box_id JOIN items i ON i.id=h.item_id WHERE h.club_id=? AND "
                            "h.date LIKE ? AND (? IS NULL OR h.box_id=?) "
                            "ORDER BY h.date DESC, h.out_at DESC", (club["id"], month + "-%", box, box)).fetchall()
        return jsonify(handouts=_out(conn, rows), month=month)
    rows = conn.execute("SELECT h.*, b.name AS box, i.calibre, i.name AS iname FROM handouts h "
                        "JOIN boxes b ON b.id=h.box_id JOIN items i ON i.id=h.item_id WHERE h.club_id=? AND "
                        "h.cancelled_at IS NULL AND (h.back_at IS NULL OR h.date=?) ORDER BY h.out_at DESC",
                        (club["id"], day)).fetchall()
    days = [r["date"] for r in conn.execute("SELECT DISTINCT date FROM handouts WHERE club_id=? AND cancelled_at IS NULL "
                                            "ORDER BY date DESC LIMIT 60", (club["id"],))]
    boxes = []
    for b in conn.execute("SELECT * FROM boxes WHERE club_id=? AND NOT archived ORDER BY name COLLATE NOCASE",
                          (club["id"],)):
        items = _items_for(conn, club["id"], box_cals(b))
        if items:
            boxes.append({"id": b["id"], "name": b["name"], "items": items})
    return jsonify(handouts=_out(conn, rows), boxes=boxes, today=_today(), date=day, days=days,
                   club={"name": club["name"], "mobilepay": club["mobilepay"] or "", "pay_msg": club["pay_msg"] or ""})


@cbp.post("/api/c/<slug>/handouts")
def api_handout(slug):
    """Hand out: {box, item, name, qty, client_id}."""
    club, u, _role = _club_for(slug, need="officer")
    b, conn = _body(), cdb()
    cid = _clean(b.get("client_id"), 40) or None
    if cid:
        prev = conn.execute("SELECT id FROM handouts WHERE client_id=?", (cid,)).fetchone()
        if prev:
            return jsonify(ok=True, id=prev["id"])
    try:
        box = conn.execute("SELECT * FROM boxes WHERE id=? AND club_id=? AND NOT archived",
                           (int(b.get("box")), club["id"])).fetchone()
        item = int(b.get("item"))
    except (TypeError, ValueError):
        box = None
    if not box:
        return _err("Pick the box.")
    it = next((i for i in _items_for(conn, club["id"], box_cals(box)) if i["id"] == item), None)
    if not it:
        return _err("Pick the ammo.")
    name = _clean(b.get("name"), 60)
    if len(name) < 2:
        return _err("Write the shooter's name.")
    try:
        q = _int(b.get("qty"), 1, MAX_ROUNDS)
    except (TypeError, ValueError):
        return _err(f"Rounds: a whole number from 1 to {MAX_ROUNDS}.")
    hid = conn.execute("INSERT INTO handouts(club_id,box_id,item_id,name,qty_out,price,date,out_at,out_by,client_id) "
                       "VALUES(?,?,?,?,?,?,?,?,?,?)", (club["id"], box["id"], it["id"], name, q, it["price"], _today(),
                                                       _now(), u["id"], cid)).lastrowid
    conn.commit()
    return jsonify(ok=True, id=hid)


def _open(conn, club, hid):
    return conn.execute("SELECT * FROM handouts WHERE id=? AND club_id=?", (hid, club["id"])).fetchone()


@cbp.post("/api/c/<slug>/handouts/<int:hid>/return")
def api_handout_return(slug, hid):
    """Take the rest back: {back}. Nothing is logged: the shooter logs the rounds used on the box form."""
    club, u, _role = _club_for(slug, need="officer")
    b, conn = _body(), cdb()
    h = _open(conn, club, hid)
    if not h or h["cancelled_at"]:
        return _err("not_found", 404)
    if h["back_at"]:                                  # sent twice: same answer
        return jsonify(ok=True, handout=_out(conn, [h])[0])
    try:
        back = _int(b.get("back") or 0, 0, h["qty_out"])
    except (TypeError, ValueError):
        return _err(f"Back: a whole number from 0 to {h['qty_out']}.")
    conn.execute("UPDATE handouts SET back_qty=?, back_at=?, back_by=? WHERE id=?", (back, _now(), u["id"], hid))
    conn.commit()
    return jsonify(ok=True, handout=_out(conn, [_open(conn, club, hid)])[0])


@cbp.post("/api/c/<slug>/handouts/<int:hid>/cancel")
def api_handout_cancel(slug, hid):
    """Void a hand-out: an officer one still out (made by mistake), an admin any (it stays, crossed out, and drops
    out of the checks). {restore: true} (admins) brings a voided one back."""
    from flask import request
    club, u, role = _club_for(slug, need="officer")
    b, conn = request.get_json(silent=True) or {}, cdb()
    h = _open(conn, club, hid)
    if not h:
        return _err("not_found", 404)
    if isinstance(b, dict) and b.get("restore"):
        if role != "admin":
            return _err("admin_only", 403)
        conn.execute("UPDATE handouts SET cancelled_at=NULL, cancelled_by=NULL WHERE id=?", (hid,))
    else:
        if h["back_at"] and role != "admin":
            return _err("Already returned – an admin can void it on the admin page.")
        if not h["cancelled_at"]:
            conn.execute("UPDATE handouts SET cancelled_at=?, cancelled_by=? WHERE id=?", (_now(), u["id"], hid))
    conn.commit()
    return jsonify(ok=True)
