"""API tests: the FastAPI app with the Claude session disabled (AGENTICCAD_NO_AGENT=1)."""
import json
import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


def wait_for(ws, kind, limit=40):
    """Receive until a message of `kind` arrives; fail fast on error messages instead of hanging."""
    for _ in range(limit):
        m = ws.receive_json()
        if m["type"] == kind:
            return m
        if m["type"] in ("error", "build_error", "cam_error"):
            raise AssertionError(f"got {m['type']}: {m.get('text', '')[:300]}")
    raise AssertionError(f"no {kind} message within {limit} messages")


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    ws = tmp_path_factory.mktemp("ws")
    os.environ["AGENTICCAD_WORKSPACE"] = str(ws)
    os.environ["AGENTICCAD_NO_AGENT"] = "1"
    os.environ["AGENTICCAD_STARTUP_SYNC"] = "1"           # build the first design before serving (the app does it in the background)
    import cad_kernel as ck
    # these tests exercise the two-body demo saved as a named design (an unsaved demo working copy is upgraded to a blank start)
    (ws / "designs").mkdir(exist_ok=True); (ws / "designs" / "demo.py").write_text(ck.DEFAULT_CODE)
    (ws / "model.py").write_text(ck.DEFAULT_CODE); (ws / "state.json").write_text('{"design": "demo"}')
    for m in ("server", "agent"):
        sys.modules.pop(m, None)
    import server
    with TestClient(server.app) as c:
        yield c


def test_index_and_initial_model(client):
    assert "AgenticCAD" in client.get("/").text
    with client.websocket_connect("/ws") as ws:
        first = ws.receive_json()
        assert first["type"] == "model" and len(first["mesh"]["bodies"]) == 2
    st = client.get("/api/startup").json()                                   # the splash screen's status
    assert st["done"] and not st["error"] and any("Building" in s["text"] for s in st["steps"])


def test_params_roundtrip_rebuilds(client):
    ps = client.get("/api/params").json()["params"]
    assert {p["name"] for p in ps} >= {"plate_l", "boss_h"}
    r = client.post("/api/params", json={"values": {"plate_l": 80}}).json()
    assert next(p["value"] for p in r["params"] if p["name"] == "plate_l") == 80
    with client.websocket_connect("/ws") as ws:
        m = ws.receive_json()
        assert abs(m["mesh"]["bboxMax"][0] - 40) < 1e-6


def test_measure_endpoint(client):
    with client.websocket_connect("/ws") as ws:
        mesh = ws.receive_json()["mesh"]
    top = next(f for f in mesh["faces"] if f["kind"] == "PLANE" and f["normal"] and f["normal"][2] > 0.99 and abs(f["center"][2] - 4) < 1e-6)
    bot = next(f for f in mesh["faces"] if f["kind"] == "PLANE" and f["normal"] and f["normal"][2] < -0.99)
    r = client.post("/api/measure", json={"faces": [top["id"], bot["id"]]}).json()
    assert r["relation"] == "parallel" and abs(r["plane_gap"] - 8) < 1e-6


def test_design_save_open_new(client):
    assert client.post("/api/design/save", json={"name": "t1"}).json()["name"] == "t1"
    d = client.get("/api/designs").json()
    assert d["current"] == "t1" and any(x["name"] == "t1" for x in d["designs"])
    assert client.post("/api/design/new").json()["ok"]
    assert client.get("/api/designs").json()["current"] is None
    assert client.post("/api/design/open", json={"name": "t1"}).json()["name"] == "t1"
    assert client.post("/api/design/open", json={"name": "nope"}).status_code == 400
    assert "result" in client.get("/api/design/download").text


def test_exports(client):
    step = client.get("/api/export/step")
    assert step.status_code == 200 and b"MANIFOLD_SOLID_BREP" in step.content
    fine = len(client.get("/api/export/stl?tol=0.005&ang=0.03").content)
    coarse = len(client.get("/api/export/stl?tol=0.2&ang=0.5").content)
    assert fine > 3 * coarse
    assert client.get("/api/export/step?body=Nope").status_code == 400


def test_run_code_over_websocket(client):
    with client.websocket_connect("/ws") as ws:
        ws.receive_json()                                   # model
        while ws.receive_json()["type"] != "status":
            pass
        ws.send_json({"type": "run_code", "code": "result = Box(5, 5, 5)"})
        msg = ws.receive_json()
        while msg["type"] != "model":
            msg = ws.receive_json()
        assert abs(msg["mesh"]["bboxMax"][0] - 2.5) < 1e-6 and msg["source"] == "user"
        ws.send_json({"type": "run_code", "code": "result = Box(5, 5,"})
        msg = ws.receive_json()
        while msg["type"] != "build_error":
            msg = ws.receive_json()
        assert "SyntaxError" in msg["text"]
        ws.send_json({"type": "undo"})
        msg = ws.receive_json()
        while msg["type"] != "model":
            msg = ws.receive_json()
        assert msg["source"] == "revert"


def test_library_and_drawings_api(client):
    client.post("/api/design/open", json={"name": "t1"})
    meta = client.post("/api/library/add", json={"name": "demo bracket", "body": None, "description": "d", "tags": []}).json()
    assert meta["kind"] == "script" and "plate_l" in meta["params"]
    parts = client.get("/api/library/parts").json()["parts"]
    assert any(p["name"] == "demo bracket" for p in parts)
    assert client.post("/api/library/insert", json={"name": "demo bracket", "params": {"plate_l": 30}}).json()["ok"]
    with client.websocket_connect("/ws") as ws:
        assert len(ws.receive_json()["mesh"]["bodies"]) == 4        # Bracket, Pin + 2 inserted (split)
    r = client.post("/api/drawings", json={"material": "Aluminium", "density": 2.7, "sheet": "A4"}).json()
    assert len(r["files"]) >= 2
    svg = client.get(f"/api/drawings/{r['design']}/{r['files'][0]['svg']}")
    assert svg.status_code == 200 and b"HOLE TABLE" in svg.content
    assert client.delete("/api/library/demo-bracket").json()["deleted"]


def test_cam_library_api(client):
    lib = client.get("/api/cam/library").json()
    assert len(lib["tools"]) >= 5 and len(lib["machines"]) >= 2
    t = {"number": 99, "name": "test 2 mm", "type": "flat", "diameter": 2, "flutes": 2, "flute_length": 8, "rpm": 12000,
         "feed": 500, "plunge": 150, "stepdown": 0.5, "stepover": 0.4}
    assert client.post("/api/cam/tool", json={"tool": t}).json()["number"] == 99
    assert client.post("/api/cam/tool", json={"tool": {"name": "no number"}}).status_code == 400
    assert client.delete("/api/cam/tool/99").json()["deleted"]


def test_cam_simulate_api(client):
    assert client.post("/api/cam/simulate", json={}).status_code in (200, 400)
    code = ("part = bodies['Bracket']\nstock = Stock.from_model(part, margin=2, top=1)\n"
            "setup = Setup(machines['Makera Z1'], stock)\nprogram = Program(setup)\n"
            "program.add(face(setup, tools[1], z_top=stock.top, z_bottom=stock.top - 1))\n")
    with client.websocket_connect("/ws") as ws:
        wait_for(ws, "model")
        ws.send_json({"type": "run_cam", "code": code})
        m = wait_for(ws, "cam")
        while not m.get("program"):                          # the first one is the on-connect state
            m = wait_for(ws, "cam")
        assert m["program"]["machine"] == "Makera Z1"
        ws.send_json({"type": "set_override", "key": "Face", "values": {"feed": 432}})
        m = wait_for(ws, "cam")
        assert m["program"]["ops"][0]["overrides"] == {"feed": 432} and m["code"].startswith("overrides({'Face'")
        ws.send_json({"type": "set_override", "key": "Face", "values": None})
        assert wait_for(ws, "cam")["program"]["ops"][0]["overrides"] == {}
    r = client.post("/api/cam/simulate", json={"ops": [0]}).json()
    assert r["mode"] == "zmap" and r["ops"] == [0] and r["frames"][0] == 0 and "removed" in r["summary"]
    f = client.get(f"/api/cam/sim/frame/{len(r['frames']) - 1}").json()
    assert f["upto"] == r["frames"][-1] and "zhi" in f["data"] and "gouge" in f["data"]
    assert client.post("/api/cam/simulate", json={"ops": [5]}).status_code == 400


def test_cam_feeds_for_unsaved_tool(client):
    t = {"type": "flat", "diameter": 3.175, "flutes": 2, "flute_length": 12}
    r = client.post("/api/cam/feeds", json={"tool": t, "material": "aluminium", "machine": "Makera Z1"})
    assert r.status_code == 200 and 0 < r.json()["rpm"] <= 13000 and r.json()["feed"] > 0
    assert client.post("/api/cam/feeds", json={"tool": t, "material": "kryptonite"}).status_code == 400


def test_render_save_and_motion_check_api(client):
    import base64
    png = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode()
    r = client.post("/api/render/save", json={"name": "my shot/../x", "ext": "png", "data": png}).json()
    assert r["file"].endswith(".png") and "/" not in r["file"]
    assert client.get(r["url"]).content.startswith(b"\x89PNG")
    assert client.post("/api/render/save", json={"name": "x", "ext": "exe", "data": png}).status_code == 400
    assert client.get("/api/render/file/..%2Fmodel.py").status_code == 404
    code = ('arm = Box(30, 6, 4)\npost = Pos(0, 12, 0) * Cylinder(3, 10)\nresult = {"Arm": arm, "Post": post}\n'
            'revolute("arm", ["Arm"], axis="Z", limits=(0, 180))\n')
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "run_code", "code": code})
        m = wait_for(ws, "model")
        while not (m["mesh"].get("motion")):
            m = wait_for(ws, "model")
        assert m["mesh"]["motion"]["drive"]["joint"] == "arm"
    r = client.post("/api/motion/check", json={"steps": 12}).json()
    assert [(h["a"], h["b"]) for h in r["collisions"]] == [("Arm", "Post")] and "COLLISIONS" in r["summary"]


def test_settings_and_status_api(client):
    import server
    s = client.get("/api/settings").json()
    assert "model" in s["settings"] and "gemini-4-neon" in s["models"]
    assert "providers" in s and "catalog" in s and "gemini" in s["catalog"]
    r = client.post("/api/settings", json={"settings": {"provider": "anthropic", "model": "claude-sonnet-4-6",
                                                        "api_keys": {"gemini": "test-key-123"}, "effort": "high", "max_turns": 30,
                                                        "mcp_servers": {"fs": {"type": "stdio", "command": "npx", "args": ["-y", "x"], "enabled": True}}}}).json()
    assert r["settings"]["provider"] == "anthropic" and r["settings"]["model"] == "claude-sonnet-4-6"
    assert r["settings"]["mcp_servers"]["fs"]["type"] == "stdio"
    assert r["settings"]["api_keys_set"]["gemini"] is True and "api_keys" not in r["settings"]
    assert client.post("/api/settings", json={"settings": {"effort": "turbo"}}).status_code == 400
    assert s["settings"]["camera_resolution"] == 15 and server.camera.framesize == 15       # 1600 x 1200 unless asked otherwise
    assert server.camera.may_resize() is False                                               # not connected: not idle
    assert client.post("/api/settings", json={"settings": {"camera_resolution": 12}}).status_code == 200 and server.camera.framesize == 12
    assert client.post("/api/settings", json={"settings": {"camera_resolution": 99}}).status_code == 400 and server.camera.framesize == 12
    client.post("/api/settings", json={"settings": {"camera_resolution": 15}})
    assert client.post("/api/settings", json={"settings": {"mcp_servers": {"bad": {"type": "http"}}}}).status_code == 400
    st = client.get("/api/agent/status").json()
    assert st["connected"] is False and st["model"] == "claude-sonnet-4-6" and st["provider"] == "anthropic"
    client.post("/api/settings", json={"settings": {"provider": "gemini", "model": "gemini-4-neon",
                                                    "api_keys": {"gemini": ""}, "effort": "", "max_turns": 60, "mcp_servers": {}}})


def test_sketch_over_websocket(client):
    client.post("/api/design/new")                       # fresh script: earlier tests may leave library refs behind
    plane = {"origin": [0, 0, 4], "x_dir": [1, 0, 0], "z_dir": [0, 0, 1], "label": "t"}
    items = [{"type": "rect", "cx": 0, "cy": 0, "w": 10, "h": 6, "angle": 0, "mode": "add"}]
    with client.websocket_connect("/ws") as ws:
        wait_for(ws, "status")
        ws.send_json({"type": "set_sketch", "name": "sk_t", "plane": plane, "items": items})
        msg = wait_for(ws, "model")
        assert [s["name"] for s in msg["mesh"]["sketches"]] == ["sk_t"] and msg["source"] == "sketch"
        assert client.get("/api/sketches").json()["sketches"][0]["items"] == items
        ws.send_json({"type": "delete_sketch", "name": "sk_t"})
        assert wait_for(ws, "model")["mesh"]["sketches"] == []


def test_version_endpoint(client):
    from version import __version__
    v = client.get("/api/version").json()
    assert v["version"] == __version__ and f"## [{__version__}]" in v["changelog"]


def test_setup_page_and_cli_probe(client):
    r = client.get("/setup")
    assert r.status_code == 200 and "Gemini 4 Neon" in r.text and "API key" in r.text
    r = client.get("/api/agent/cli")
    j = r.json()
    assert set(j) >= {"found", "provider", "model", "connected", "logged_in", "api_keys_set", "workspace"}
    assert j["provider"] == "gemini"


def test_drawing_and_print_settings_drive_the_buttons(client):
    """Ribbon ▸ Drawings posts an empty body: material and sheet come from Settings. The nested groups validate."""
    r = client.post("/api/settings", json={"settings": {"drawings": {"material": "Brass", "sheet": "A3"}, "print": {"layer_height": "0.28", "enable_support": True, "brim_type": "no_brim"}}}).json()
    assert r["settings"]["drawings"] == {"material": "Brass", "sheet": "A3"}
    assert r["settings"]["print"]["layer_height"] == 0.28 and r["settings"]["print"]["enable_support"] is True and r["settings"]["print"]["machine"] == ""
    assert client.post("/api/settings", json={"settings": {"drawings": {"sheet": "Letter"}}}).status_code == 400
    client.post("/api/design/new")
    assert client.post("/api/drawings", json={}).status_code == 400          # empty design: clean error, not an empty sheet list
    client.post("/api/design/open", json={"name": "demo"})
    d = client.post("/api/drawings", json={}).json()
    assert d["files"]
    import xml.etree.ElementTree as ET
    svg = client.get(f"/api/drawings/{d['design']}/{d['files'][0]['svg']}").text
    assert "Brass" in svg and ET.fromstring(svg).attrib["width"].startswith("420")     # A3 landscape is 420 mm wide
    client.post("/api/settings", json={"settings": {"drawings": {"material": "", "sheet": "A4"}}})


def test_units_setting_and_params_units(client):
    r = client.post("/api/settings", json={"settings": {"units": "in"}}).json()
    assert r["settings"]["units"] == "in" and r["settings"]["units_resolved"] == "in" and r["settings"]["units_auto"] in ("mm", "in")
    assert client.get("/api/params").json()["units"] == "in"
    assert client.post("/api/settings", json={"settings": {"units": "furlongs"}}).status_code == 400
    client.post("/api/design/open", json={"name": "demo"})
    d = client.post("/api/drawings", json={}).json()
    svg = client.get(f"/api/drawings/{d['design']}/{d['files'][0]['svg']}").text
    assert "in · third angle" in svg
    r = client.post("/api/settings", json={"settings": {"units": ""}}).json()
    assert r["settings"]["units"] == "" and r["settings"]["units_resolved"] == r["settings"]["units_auto"]


def test_tool_photo_upload_attach_and_serve(client):
    """Settings ▸ Tools ▸ Photo: a cropped JPEG is stored once, attached to a tool, and served to the page."""
    import base64
    jpg = bytes.fromhex("ffd8ffe000104a46494600010100000100010000ffdb004300") + b"\x08" * 64 + bytes.fromhex("ffd9")
    r = client.post("/api/cam/tool_photo", json={"data": "data:image/jpeg;base64," + base64.b64encode(jpg).decode()})
    name = r.json()["name"]
    assert r.status_code == 200 and name.endswith(".jpg")
    assert client.post("/api/cam/tool_photo", json={"data": base64.b64encode(jpg).decode()}).json()["name"] == name   # same picture, same file
    assert client.get(f"/api/cam/tool_photo/{name}").content == jpg
    assert client.post("/api/cam/tool_photo", json={"data": base64.b64encode(b"<script>").decode()}).status_code == 400
    assert client.get("/api/cam/tool_photo/..%2Fcam.py").status_code == 404
    assert client.get("/api/cam/tool_photo/0123456789abcdef.jpg").status_code == 404
    lib = client.get("/api/cam/library").json()
    t = dict(lib["tools"][0]); t.pop("shape", None); t["photo"] = name
    assert client.post("/api/cam/tool", json={"tool": t}).status_code == 200
    assert next(x for x in client.get("/api/cam/library").json()["tools"] if x["number"] == t["number"])["photo"] == name


def test_cam_program_moves_as_a_binary_frame(client):
    """A page that connects with ?bin=1 gets each program's moves as one binary frame just before the 'cam' event; a
    plain connection still gets the JSON lists."""
    import cam_kernel as cam
    code = ("part = bodies['Bracket']\nstock = Stock.from_model(part, margin=2, top=1)\n"
            "setup = Setup(machines['Makera Z1'], stock)\nprogram = Program(setup)\n"
            "program.add(face(setup, tools[1], z_top=stock.top, z_bottom=stock.top - 1))\n")
    with client.websocket_connect("/ws?bin=1") as ws:
        ws.send_json({"type": "run_cam", "code": code})
        prev, m = None, None
        for _ in range(60):
            r = ws.receive()
            if "bytes" in r and r["bytes"] is not None:
                prev = r["bytes"]; continue
            m = json.loads(r["text"])
            if m["type"] == "cam" and m.get("program") and m["source"] != "load":
                break
            if m["type"] in ("error", "cam_error"):
                raise AssertionError(m.get("text"))
            prev = None
        assert m and m["program"]["moves_blob"] and m["program"]["ops"][0]["moves"] is None
        assert prev is not None and prev[:4] == b"ACMV"
        back = cam.Program.moves_from_blob(prev)
        assert len(back) == 1 and len(back[0]) == m["program"]["ops"][0]["n_moves"] > 2
    with client.websocket_connect("/ws") as ws:
        m = wait_for(ws, "cam")
        assert m["program"] and not m["program"]["moves_blob"] and len(m["program"]["ops"][0]["moves"]) == len(back[0])
