"""Video or photo on a shot (2026-11-27, a shoot with both): Coverage Plans on the Mac, lists made on the owner's phone, what crew phones get, and the footage check leaving photo shots
to the photographer's tick. Temp folders and a temp SQLite file: no real data, no database, no API call. Run:
  cd premiere-plugin/e2e && ../../backend/.venv/bin/python shot_kinds_test.py"""
import asyncio
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
from app import on_set_db as db, on_set_manage as om, post_coverage as cov, post_shoot_log as sl  # noqa: E402

fails = 0


def check(name, cond, detail=""):
    global fails
    print(("PASS " if cond else "FAIL ") + name + (f"   [{str(detail)[:300]}]" if not cond and detail else ""))
    fails += 0 if cond else 1


tmp = Path(tempfile.mkdtemp(prefix="shot_kinds_"))
REAL_DATA, REAL_DB = sl.DATA, db.DB_PATH
sl.DATA = tmp / "data"
db.DB_PATH = tmp / "on_set.db"
try:
    # ---------------------------------------------------------------- the Mac's Coverage Plans
    plan = cov.new_plan("Store opening", "JD")
    pid = plan["id"]
    old = cov.add_item(pid, {"description": "Crowd outside", "moment": "Doors", "priority": "must"})
    check("a shot added without a type has none, as before", old["kind"] == "", old)
    first = cov.add_item(pid, {"description": "Ribbon cut", "moment": "Doors", "priority": "must", "kind": "both"})
    items = cov.load_plan(pid)["items"]
    cut = [i for i in items if i["description"] == "Ribbon cut"]
    check("adding as both makes two shots, one video and one photo", sorted(i["kind"] for i in cut) == ["photo", "video"] and len(items) == 3, cut)
    check("…with their own ids, so each gets its own tick", len({i["id"] for i in cut}) == 2 and first["kind"] == "video")
    try:
        cov.add_item(pid, {"description": "x", "kind": "drone"}); ok = False
    except sl.ShootLogError:
        ok = True
    check("an unknown type is refused", ok)
    try:
        cov.update_item(pid, old["id"], {"kind": "both"}); ok = False
    except sl.ShootLogError:
        ok = True
    check("'both' can't be set on an existing shot (the page adds a copy instead)", ok)
    cov.update_item(pid, old["id"], {"kind": "photo"})
    check("a shot's type can be changed", cov.load_plan(pid)["items"][0]["kind"] == "photo")
    cov.update_item(pid, old["id"], {"kind": ""})
    check("…and cleared", cov.load_plan(pid)["items"][0]["kind"] == "")

    phones = cov.on_set_items(cov.load_plan(pid))
    check("crew phones get the type on typed shots", [p.get("kind") for p in phones] == [None, "video", "photo"], phones)
    check("a shot with no type reaches phones exactly as before (no new field)", "kind" not in phones[0])
    legacy = {**cov.load_plan(pid), "items": [{k: v for k, v in i.items() if k != "kind"} for i in cov.load_plan(pid)["items"][:1]]}
    check("a plan saved before types existed still sends the same shot", "kind" not in cov.on_set_items(legacy)[0])

    to_check = cov.items_to_check(cov.load_plan(pid), recheck=False)
    check("the footage check skips photo shots (it reads video)", [i["description"] for i in to_check] == ["Crowd outside", "Ribbon cut"] and all(i["kind"] != "photo" for i in to_check))
    check("…on a recheck too", all(i.get("kind") != "photo" for i in cov.items_to_check(cov.load_plan(pid), recheck=True)))
    results = cov._results(cov.load_plan(pid), [])
    check("a photo shot says it's the photographer's tick", "photographer's tick" in results[2]["reason"] and results[2]["status"] == "unchecked", results[2])
    check("…and a video shot doesn't", "photographer" not in results[1]["reason"])

    # a list edited on the phone comes back to the Mac with its types
    back = [dict(p) for p in phones]
    back[0]["kind"] = "photo"
    cov.adopt_on_set_list(pid, {"name": "Store opening", "client": "JD", "items": back})
    check("types made on the phone come back to the Mac", [i["kind"] for i in cov.load_plan(pid)["items"]] == ["photo", "video", "photo"])

    pdf = cov.shot_list_pdf(pid) if hasattr(cov, "shot_list_pdf") else None
    check("the shot list PDF still builds with types", pdf is None or pdf[:4] == b"%PDF")

    # templates keep the type
    t = cov.save_template(pid, "Opening, both")
    kept = cov.load_template(t["id"])["items"]
    check("a saved template keeps each shot's type", [i["kind"] for i in kept] == ["photo", "video", "photo"], kept)

    # ---------------------------------------------------------------- the owner's phone
    async def phone():
        shoot = (date.today() + timedelta(days=1)).isoformat()
        await db.ensure_tables(None)
        await db.publish("c0000000000aa", db.new_token(), "Phone list", "", shoot, [], om._ON_SET["settings"], db.expiry_for(shoot, 2), None, source="phone")
        link = await om.add_item("c0000000000aa", {"description": "Old style shot", "moment": "Doors", "priority": "must"})
        check("a phone shot with no type has no type field (old lists look the same)", "kind" not in link["items"][0], link["items"][0])
        link = await om.add_item("c0000000000aa", {"description": "Speech", "moment": "Stage", "priority": "must", "kind": "both"})
        speech = [i for i in link["items"] if i["description"] == "Speech"]
        check("adding as both on the phone makes a video and a photo shot", sorted(i["kind"] for i in speech) == ["photo", "video"] and len({i["id"] for i in speech}) == 2, speech)
        link = await om.update_item("c0000000000aa", speech[0]["id"], {"kind": "photo"})
        check("the phone can change a type", next(i for i in link["items"] if i["id"] == speech[0]["id"])["kind"] == "photo")
        link = await om.update_item("c0000000000aa", speech[0]["id"], {"kind": ""})
        check("…and clear it", "kind" not in next(i for i in link["items"] if i["id"] == speech[0]["id"]))
        link = await om.update_item("c0000000000aa", speech[0]["id"], {"description": "Speech, wide"})
        check("editing other fields leaves the type alone", next(i for i in link["items"] if i["id"] == speech[1]["id"])["kind"] == "photo")
        for bad in ("both", "drone"):
            try:
                await om.update_item("c0000000000aa", speech[1]["id"], {"kind": bad}); ok = False
            except om.ListError:
                ok = True
            check(f"the phone refuses '{bad}' on an existing shot", ok)
        om.MAX_ITEMS, real_max = len(link["items"]) + 1, om.MAX_ITEMS
        try:
            await om.add_item("c0000000000aa", {"description": "One too many", "kind": "both"}); ok = False
        except om.ListError:
            ok = True
        om.MAX_ITEMS = real_max
        check("'both' respects the list's size limit (it needs room for two)", ok)
    asyncio.run(phone())
finally:
    sl.DATA, db.DB_PATH = REAL_DATA, REAL_DB

print(f"\nFAILS: {fails}")
sys.exit(1 if fails else 0)
