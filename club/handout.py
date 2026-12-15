"""Hand-outs: a range officer hands a shooter club ammo from a box before a stage and takes the rest back after.
Only the difference is logged – one shooter's entry (kind use, own payment code, note "hand-out") written when the
ammo comes back, paid or not as the officer ticks. Until then the hand-out is open and the box's stock unchanged.

  handouts   one row per hand-out: box, ammo, name, rounds out (price taken when handed out); when returned:
             rounds back, who took them back and the log entry (grp); cancelled_at for one made by mistake
"""
import time

from flask import jsonify

from . import (_body, _clean, _club_for, _err, _grp, _int, _items_for, _now, _ref, _user_names, box_cals, cbp, cdb,
               MAX_ROUNDS)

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
    client_id TEXT UNIQUE
);
CREATE INDEX IF NOT EXISTS handouts_club ON handouts(club_id, back_at);
"""


def init_db(conn):
    conn.executescript(SCHEMA)


def _today():
    return time.strftime("%Y-%m-%d", time.localtime())


def _out(conn, rows):
    names = _user_names({r["out_by"] for r in rows} | {r["back_by"] for r in rows} - {None})
    out = []
    for r in rows:
        d = dict(r)
        d["out_by"], d["back_by"] = names.get(r["out_by"]), names.get(r["back_by"])
        if r["grp"]:
            m = conn.execute("SELECT ref, paid FROM moves WHERE grp=? LIMIT 1", (r["grp"],)).fetchone()
            d["ref"], d["paid"] = (m["ref"], bool(m["paid"])) if m else (None, False)
        out.append(d)
    return out


@cbp.get("/api/c/<slug>/handouts")
def api_handouts(slug):
    """Open hand-outs (any day) and today's returned ones, with the boxes and their ammo."""
    club, _u, _role = _club_for(slug, need="officer")
    conn = cdb()
    rows = conn.execute("SELECT h.*, b.name AS box, i.calibre, i.name AS iname FROM handouts h "
                        "JOIN boxes b ON b.id=h.box_id JOIN items i ON i.id=h.item_id WHERE h.club_id=? AND "
                        "h.cancelled_at IS NULL AND (h.back_at IS NULL OR h.date=?) ORDER BY h.out_at DESC",
                        (club["id"], _today())).fetchall()
    boxes = []
    for b in conn.execute("SELECT * FROM boxes WHERE club_id=? AND NOT archived ORDER BY name COLLATE NOCASE",
                          (club["id"],)):
        items = _items_for(conn, club["id"], box_cals(b))
        if items:
            boxes.append({"id": b["id"], "name": b["name"], "items": items})
    return jsonify(handouts=_out(conn, rows), boxes=boxes, today=_today(),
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
    """Take the rest back: {back, paid}. The rounds used (out − back) go to the log as the shooter's entry."""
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
    used, grp = h["qty_out"] - back, None
    if used:
        grp = _grp()
        conn.execute("INSERT INTO moves(club_id,grp,kind,box_id,item_id,qty,price,name,date,at,paid,ref,note,by_uid) "
                     "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (club["id"], grp, "use", h["box_id"], h["item_id"], -used, h["price"], h["name"], h["date"], _now(),
                      1 if b.get("paid") else 0, _ref(), "hand-out", u["id"]))
    conn.execute("UPDATE handouts SET back_qty=?, back_at=?, back_by=?, grp=? WHERE id=?", (back, _now(), u["id"], grp, hid))
    conn.commit()
    return jsonify(ok=True, handout=_out(conn, [_open(conn, club, hid)])[0])


@cbp.post("/api/c/<slug>/handouts/<int:hid>/cancel")
def api_handout_cancel(slug, hid):
    """A hand-out made by mistake (still open): gone, nothing logged."""
    club, _u, _role = _club_for(slug, need="officer")
    conn = cdb()
    h = _open(conn, club, hid)
    if not h:
        return _err("not_found", 404)
    if h["back_at"]:
        return _err("Already returned – void the entry in the log instead.")
    conn.execute("UPDATE handouts SET cancelled_at=? WHERE id=?", (_now(), hid))
    conn.commit()
    return jsonify(ok=True)
