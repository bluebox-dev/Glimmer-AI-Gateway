"""Model library: storing models, running one on chosen GPUs, and the alias the gateway gets for it.
Nothing here touches systemd, a GPU or the network: the commands the library would run are captured."""
import json
import time
import types

import httpx
import pytest

from gateway import config as config_mod
from gateway import modelhub


@pytest.fixture
def hub(tmp_path):
    calls, units, images = [], {}, {}   # images: Docker images "on this machine" -> the architectures their vLLM knows

    def runner(cmd, timeout=30, **kw):
        calls.append(cmd)
        out = ""
        if cmd[0] == "systemd-run" and "--wait" in cmd and cmd[cmd.index("--pipe") + 1] == "/usr/bin/docker":
            job = cmd[cmd.index("--pipe") + 1:]
            if job[1:3] == ["image", "inspect"]:
                return types.SimpleNamespace(stdout=f"sha256:{abs(hash(job[-1]))}\n" if job[-1] in images else "", stderr="", returncode=0 if job[-1] in images else 1)
            if job[1] == "run":
                img = job[job.index("python3") + 1]
                return types.SimpleNamespace(stdout="ARCHS" + json.dumps(images[img]) + "\n", stderr="", returncode=0)
        if cmd[0] == "nvidia-smi":
            out = "0, NVIDIA A100, 81920, 0, 0, 30\n1, NVIDIA A100, 81920, 5, 0, 31\n2, NVIDIA A100, 81920, 40000, 90, 60\n3, NVIDIA A100, 81920, 79000, 50, 55\n"
        elif cmd[:2] == ["systemctl", "show"]:
            out = "Environment=CUDA_VISIBLE_DEVICES=3 X=1\nActiveState=active\n" if "Environment" in cmd else units.get(cmd[2], "Result=success\nActiveState=inactive\nSubState=dead\n")
        elif cmd[0] == "systemd-run" and "--wait" in cmd:          # a short job outside the sandbox: deleting a model folder, or writing a GPU drop-in
            if "rm" in cmd:
                assert cmd[cmd.index("rm"):cmd.index("rm") + 3] == ["rm", "-rf", "--"]
                import shutil
                shutil.rmtree(cmd[-1], ignore_errors=True)
            else:
                import subprocess
                job = cmd[cmd.index("--pipe") + 1:]
                assert job[:2] == ["/bin/sh", "-c"] and str(tmp_path) in job[4]
                subprocess.run(job, check=True)
        elif cmd[0] == "systemd-run":
            units[cmd[cmd.index("--unit") + 1]] = "Result=success\nActiveState=active\nSubState=running\n"
        elif cmd[:2] == ["systemctl", "stop"]:
            units.pop(cmd[2], None)
        elif cmd[0] == "curl":
            out = "200"
        return types.SimpleNamespace(stdout=out, stderr="", returncode=0)

    def fetch(url, token=None):
        if "missing" in url:
            e = OSError("not found"); e.code = 404  # noqa: E702
            raise e
        return {"siblings": [{"size": 700}, {"size": 300}], "tags": ["license:apache-2.0"]}
    cfg = {"database": str(tmp_path / "gateway.db"), "_base_models": ["glimmer"],
           "hub": {"dir": str(tmp_path / "hub"), "builtin_dir": str(tmp_path), "ports": [18100, 18110],
                   "builtin_units": ["glimmer-vllm"], "vllm_images": ["vllm/vllm-openai:qwen4"]}}  # a main model run by its own unit, one vLLM image
    h = modelhub.Hub(cfg, runner=runner, fetch=fetch)
    h.calls, h.units, h.tmp, h.images = calls, units, tmp_path, images
    return h


def stored(hub, name="acme--tiny", ctx=4096):
    d = hub.dir / name
    d.mkdir(parents=True)
    (d / "config.json").write_text(json.dumps({"max_position_embeddings": ctx, "architectures": ["TinyLM"]}))
    (d / "model.safetensors").write_bytes(b"x" * 1000)
    return d


def test_gpus_report_who_uses_each_card(hub):
    g = {x["index"]: x for x in hub.gpus()}
    assert not g[0]["busy"] and not g[1]["busy"]                                # free
    assert g[2]["busy"] and g[2]["used_by"] is None                             # memory in use by something the library does not know
    assert g[3]["busy"] and g[3]["used_by"] == {"name": "glimmer-vllm", "builtin": True}


def test_download_is_a_background_unit_and_settles_when_it_ends(hub):
    with pytest.raises(modelhub.HubError):
        hub.download("not a repo")
    with pytest.raises(modelhub.HubError, match="ไม่พบ"):
        hub.download("acme/missing")
    res = hub.download("https://huggingface.co/acme/tiny", token="hf_secret")
    assert res == {"name": "acme--tiny", "size": 1000, "license": "apache-2.0"}
    run = next(c for c in hub.calls if c[0] == "systemd-run")
    assert run[-5:] == [modelhub.DEFAULTS["hf"], "download", "acme/tiny", "--local-dir", str(hub.dir / "acme--tiny")] and "HF_TOKEN=hf_secret" in run
    assert "hf_secret" not in hub.notes.read_text()                                # the token is handed to the job, never stored
    assert not (hub.dir).exists()                                                  # the gateway itself writes nothing in the model folders
    row = next(m for m in hub.library() if m["name"] == "acme--tiny")
    assert row["state"] == "downloading" and row["download"]["total"] == 1000
    with pytest.raises(modelhub.HubError):
        hub.download("acme/tiny")                                                  # already on its way
    stored_dir = hub.dir / "acme--tiny"
    stored_dir.mkdir(parents=True)
    (stored_dir / "config.json").write_text("{}")
    hub.units["glimmer-dl-acme-tiny"] = "Result=success\nActiveState=active\nSubState=exited\n"
    row = next(m for m in hub.library() if m["name"] == "acme--tiny")
    assert row["state"] == "stored" and json.loads(hub.notes.read_text())["acme--tiny"]["complete"] is True
    hub.download("acme/other")
    hub.units["glimmer-dl-acme-other"] = "Result=exit-code\nActiveState=failed\nSubState=failed\n"
    assert next(m for m in hub.library() if m["name"] == "acme--other")["state"] == "failed"
    hub.cancel("acme--other")                                                      # a failed download is cleared from the list
    assert all(m["name"] != "acme--other" for m in hub.library())


def test_start_writes_a_unit_for_the_chosen_gpus_and_an_alias_for_the_gateway(hub):
    stored(hub)
    for bad in ({"gpus": [], "alias": "tiny"}, {"gpus": [2], "alias": "tiny"}, {"gpus": [3], "alias": "tiny"}, {"gpus": [9], "alias": "tiny"}, {"gpus": [0, 1, 2], "alias": "tiny"},
                {"gpus": [0], "alias": "glimmer"}, {"gpus": [0], "alias": "Bad Name"}, {"gpus": [0], "alias": "tiny", "extra_args": "--port=1"}, {"gpus": [0], "alias": "tiny", "extra_args": "; rm -rf /"}):
        with pytest.raises(modelhub.HubError):
            hub.start("acme--tiny", **bad)
    run = hub.start("acme--tiny", [1, 0], "tiny", context_length=2048, gpu_memory=0.8, extra_args="--dtype=half")
    launch = next(c for c in hub.calls if c[0] == "systemd-run" and "glimmer-model-acme-tiny" in c)
    unit = " ".join(launch)
    assert "CUDA_VISIBLE_DEVICES=0,1" in launch and "--tensor-parallel-size 2" in unit and "--max-model-len 2048" in unit and "--gpu-memory-utilization 0.8" in unit and "--dtype=half" in launch
    assert f"--port {run['port']}" in unit and "--host 127.0.0.1" in unit and "--ssl-keyfile" in launch and "Restart=on-failure" in launch
    env = hub.env_dir / "acme-tiny.env"
    assert env.read_text().startswith("VLLM_API_KEY=") and oct(env.stat().st_mode)[-3:] == "600" and "VLLM_API_KEY=" not in unit   # the key is in a private file only
    assert str(env).startswith(str(hub.tmp))                                       # ...inside the gateway's own data folder
    # the gateway picks the alias up from the managed file
    cfg = config_mod.with_library({"database": hub.database, "upstreams": {"local-vllm": {"base_url": "https://x"}}, "models": {"glimmer": {"upstream": "local-vllm"}}})
    assert cfg["models"]["tiny"]["upstream"] == "hub-acme-tiny" and cfg["models"]["tiny"]["target"] == "acme-tiny" and cfg["models"]["tiny"]["context_length"] == 2048
    assert cfg["upstreams"]["hub-acme-tiny"]["base_url"] == f"https://127.0.0.1:{run['port']}" and cfg["upstreams"]["hub-acme-tiny"]["api_key"]["source"] == "envfile"
    assert cfg["_base_models"] == ["glimmer"]
    row = next(m for m in hub.library() if m["name"] == "acme--tiny")
    assert row["state"] == "running" and row["run"]["phase"] == "ready" and row["run"]["gpus"] == [0, 1]
    assert {g["index"]: g["busy"] for g in hub.gpus()}[0] and hub.gpus()[0]["used_by"]["alias"] == "tiny"
    with pytest.raises(modelhub.HubError):
        hub.start("acme--tiny", [0], "tiny2")       # already running
    with pytest.raises(modelhub.HubError):
        hub.delete("acme--tiny")                    # stop it first
    stored(hub, "acme--second")
    with pytest.raises(modelhub.HubError):
        hub.start("acme--second", [0], "second")    # that card is taken now


def test_a_model_with_a_vision_encoder_takes_images(hub):
    stored(hub)
    d = stored(hub, "acme--seer")
    (d / "config.json").write_text(json.dumps({"architectures": ["TinyLM"], "text_config": {"max_position_embeddings": 4096}, "vision_config": {"depth": 2}}))
    hub.start("acme--tiny", [0], "tiny")
    hub.start("acme--seer", [1], "seer")
    models = hub._state()["models"]
    assert models["tiny"]["modalities"] == ["text"] and models["seer"]["modalities"] == ["text", "image"]


def test_the_name_apps_call_is_picked_by_itself_when_none_is_given(hub):
    stored(hub); stored(hub, "acme--Glimmer")  # noqa: E702
    rows = {m["name"]: m for m in hub.library()}
    assert rows["acme--tiny"]["auto_alias"] == "tiny" and rows["acme--Glimmer"]["auto_alias"] == "glimmer-2"   # config.yaml already has glimmer
    assert hub.start("acme--tiny", [0], "")["alias"] == "tiny"
    assert hub.start("acme--Glimmer", [1], "  ")["alias"] == "glimmer-2"
    assert "auto_alias" not in {m["name"]: m for m in hub.library()}["acme--tiny"]   # running models keep the name they got


def test_tool_and_thinking_parsers_are_chosen_from_the_chat_template(hub):
    stored(hub)
    d = hub.dir / "acme--tiny"
    assert hub._auto_args(d) == []                                                  # no template: nothing is guessed
    (d / "chat_template.jinja").write_text("{% if tools %}<tool_call>\n<function=x>{% endif %}<think>")
    assert hub._auto_args(d) == ["--enable-auto-tool-choice", "--tool-call-parser", "qwen3_xml", "--reasoning-parser", "deepseek_r1"]
    assert next(r for r in hub.library() if r["name"] == "acme--tiny")["auto_args"][2] == "qwen3_xml"
    # what the admin typed wins, and only the missing half is filled in
    assert hub._auto_args(d, ["--tool-call-parser=hermes"]) == ["--reasoning-parser", "deepseek_r1"]
    assert hub._auto_args(d, ["--reasoning-parser", "qwen3"]) == ["--enable-auto-tool-choice", "--tool-call-parser", "qwen3_xml"]
    hub.start("acme--tiny", [0], "", extra_args="--dtype=half")
    launch = next(c for c in hub.calls if c[0] == "systemd-run" and "glimmer-model-acme-tiny" in c)
    assert launch[-6:] == ["--dtype=half", "--enable-auto-tool-choice", "--tool-call-parser", "qwen3_xml", "--reasoning-parser", "deepseek_r1"]
    (d / "chat_template.jinja").unlink()
    (d / "tokenizer_config.json").write_text(json.dumps({"chat_template": [{"name": "default", "template": "[TOOL_CALLS] [THINK]"}]}))
    assert hub._auto_args(d) == ["--enable-auto-tool-choice", "--tool-call-parser", "mistral", "--reasoning-parser", "mistral"]
    (d / "tokenizer_config.json").write_text(json.dumps({"chat_template": '<tool_call>{"name": </tool_call>'}))
    assert hub._auto_args(d) == ["--enable-auto-tool-choice", "--tool-call-parser", "hermes"]


def test_extra_names_point_at_a_model_and_rest_while_it_is_stopped(hub):
    stored(hub)
    hub.start("acme--tiny", [0], "tiny")
    base = {"glimmer": {"upstream": "local-vllm", "target": "G", "context_length": 9}}
    cfg = lambda: config_mod.with_library({"database": hub.database, "upstreams": {"local-vllm": {}}, "models": dict(base)})  # noqa: E731
    models = cfg()["models"]
    for bad in (("Bad Name", "tiny"), ("x", "tiny"), ("tiny", "glimmer"), ("glimmer", "tiny"), ("tiny2", "nope")):
        with pytest.raises(modelhub.HubError):
            hub.add_alias(*bad, models)
    assert hub.add_alias("Qwen", "tiny", models, "boss") == {"name": "qwen", "target": "tiny"}
    assert hub.add_alias("gm", "glimmer", models) == {"name": "gm", "target": "glimmer"}
    c = cfg()
    assert c["models"]["qwen"] == {**c["models"]["tiny"], "alias_of": "tiny", "description": "ชื่อเรียกเพิ่มของ tiny"}
    assert c["models"]["gm"]["target"] == "G" and c["_aliases"]["qwen"] == {"target": "tiny", "active": True, "created_at": c["_aliases"]["qwen"]["created_at"], "by": "boss"}
    assert hub.add_alias("q2", "qwen", c["models"])["target"] == "tiny"          # a name for a name points at the model itself
    with pytest.raises(modelhub.HubError):
        hub.add_alias("qwen", "tiny", c["models"])                                # taken
    assert hub._auto_alias("acme--qwen", False, []) == "qwen-2"                  # the library does not take an added name either
    # stopping the model rests its names; starting it again brings them back
    hub.stop_unit(hub.forget("acme--tiny"))
    c = cfg()
    assert "qwen" not in c["models"] and c["_aliases"]["qwen"]["active"] is False and "gm" in c["models"]
    hub.start("acme--tiny", [0], "tiny")
    assert "qwen" in cfg()["models"]
    assert hub.remove_alias("qwen")["target"] == "tiny" and "qwen" not in cfg()["models"]
    with pytest.raises(modelhub.HubError):
        hub.remove_alias("glimmer")                                               # names in config.yaml are not removed here
    assert config_mod.allowed({"allowed_models": ["tiny"]}, "q2", cfg()["models"]["q2"])
    assert not config_mod.allowed({"allowed_models": ["glimmer"]}, "q2", cfg()["models"]["q2"])


def test_stop_removes_the_alias_first_and_then_the_unit(hub):
    stored(hub)
    hub.start("acme--tiny", [0], "tiny")
    h = hub.forget("acme--tiny")
    cfg = config_mod.with_library({"database": hub.database, "upstreams": {}, "models": {}})
    assert "tiny" not in cfg["models"] and not cfg["upstreams"]
    hub.stop_unit(h)
    assert not (hub.env_dir / "acme-tiny.env").exists() and ["systemctl", "stop", "glimmer-model-acme-tiny"] in hub.calls
    hub.delete("acme--tiny")
    assert not (hub.dir / "acme--tiny").exists()
    with pytest.raises(modelhub.HubError):
        hub.delete("../outside")


def test_a_broken_library_file_never_stops_the_gateway(tmp_path):
    db = str(tmp_path / "gateway.db")
    (tmp_path / "gateway-models.yaml").write_text("models: [this is not a mapping\n")
    cfg = config_mod.with_library({"database": db, "upstreams": {"a": {}}, "models": {"m": {"upstream": "a"}}})
    assert list(cfg["models"]) == ["m"]
    (tmp_path / "gateway-models.yaml").write_text("models: {m: {upstream: hub-x}, n: {upstream: nowhere}}\nupstreams: {hub-x: {base_url: 'https://127.0.0.1:1'}}\n")
    cfg = config_mod.with_library({"database": db, "upstreams": {"a": {}}, "models": {"m": {"upstream": "a"}}})
    assert cfg["models"]["m"] == {"upstream": "a"} and "n" not in cfg["models"]      # config.yaml wins; an alias without its upstream is dropped


@pytest.fixture(scope="module")
def admin(chaos):
    c = httpx.Client(base_url=chaos["base"], headers={"X-GW-Admin": "1"}, timeout=30)
    assert c.post("/admin/api/login", json={"password": "pytest-admin-pw"}).status_code == 200
    yield c
    c.close()


def test_the_console_can_read_the_library(admin):
    d = admin.get("/admin/api/hub").json()
    assert isinstance(d["gpus"], list) and isinstance(d["models"], list) and "dir" in d
    assert admin.post("/admin/api/hub/start", json={"name": "nope", "gpus": [0], "alias": "x1"}).status_code == 400
    assert admin.post("/admin/api/hub/bogus", json={}).status_code == 404


def test_the_main_model_can_get_a_second_copy_on_a_free_card_and_lose_it_again(hub):
    main = hub.tmp / "Main-30B"
    main.mkdir(); (main / "config.json").write_text(json.dumps({"max_position_embeddings": 8192}))  # noqa: E702
    unit = f"[Service]\nExecStart=/venv/bin/vllm serve {main} \\\n    --host 127.0.0.1 --port 8000 \\\n    --served-model-name Main-30B other/name \\\n    --enable-auto-tool-choice --tool-call-parser mine\nRestart=on-failure\n"
    real = hub.run
    hub.run = lambda cmd, timeout=30, **kw: types.SimpleNamespace(stdout=unit, stderr="", returncode=0) if cmd[:2] == ["systemctl", "cat"] else real(cmd, timeout=timeout, **kw)
    row = next(m for m in hub.library() if m["name"] == "Main-30B")
    assert row["builtin"] and row["state"] == "builtin" and "run" not in row
    assert row["main"]["port"] == 8000                               # the console finds the names apps call it by through its port
    assert row["auto_alias"] == "main-30b-2"                       # a copy never takes the main model's own folder name
    with pytest.raises(modelhub.HubError, match="ถูกใช้อยู่"):
        hub.start("Main-30B", [3], "main-2")                      # the card the main service holds stays its own
    with pytest.raises(modelhub.HubError, match="ไม่พบ"):
        hub.start("../etc", [0], "x-2")
    with pytest.raises(modelhub.HubError, match="ไม่พบ"):
        hub.start("hub", [0], "x-2")                              # the library folder itself is not a model
    run = hub.start("Main-30B", [0], "main-2")
    launch = next(c for c in hub.calls if c[0] == "systemd-run" and "glimmer-model-main-30b" in c)
    assert launch[launch.index("serve") + 1] == str(main) and "CUDA_VISIBLE_DEVICES=0" in launch
    assert launch[-3:] == ["--enable-auto-tool-choice", "--tool-call-parser", "mine"]        # the main service's own parsers, not its port or names
    assert launch.count("--port") == 1 and launch.count("--served-model-name") == 1 and "other/name" not in launch
    row = next(m for m in hub.library() if m["name"] == "Main-30B")
    assert row["state"] == "builtin" and row["run"]["alias"] == "main-2" and row["run"]["gpus"] == [0]
    assert hub.gpus()[0]["used_by"]["name"] == "Main-30B" and hub.gpus()[3]["used_by"]["builtin"]
    with pytest.raises(modelhub.HubError):
        hub.delete("Main-30B")                                    # it is never a library file to delete
    hub.stop_unit(hub.forget("Main-30B"))
    row = next(m for m in hub.library() if m["name"] == "Main-30B")
    assert "run" not in row and main.is_dir() and not hub.gpus()[0]["busy"] and run["unit"] not in hub.units   # off the card, still on disk
    assert hub.start("Main-30B", [0], "main-2", extra_args="--dtype=half")["args"] == ["--dtype=half"]       # options typed by the admin win


def test_the_main_model_can_be_taken_off_its_card_and_put_back(hub):
    main = hub.tmp / "Main-30B"
    main.mkdir(); (main / "config.json").write_text(json.dumps({"max_position_embeddings": 8192}))  # noqa: E702
    unit, state, real = f"[Service]\nExecStart=/venv/bin/vllm serve {main} \\\n    --port 8000\n", {"s": "active"}, hub.run

    def runner(cmd, timeout=30, **kw):
        if cmd[:2] == ["systemctl", "cat"]:
            return types.SimpleNamespace(stdout=unit, stderr="", returncode=0)
        if cmd[:2] == ["systemctl", "show"] and "Environment" in cmd:
            return types.SimpleNamespace(stdout=f"Environment=CUDA_VISIBLE_DEVICES=3 X=1\nActiveState={state['s']}\n", stderr="", returncode=0)
        if cmd[:2] == ["systemctl", "stop"] and cmd[2] == "glimmer-vllm":
            state["s"] = "inactive"
        if cmd[:2] == ["systemctl", "start"]:
            assert cmd == ["systemctl", "start", "--no-block", "glimmer-vllm"]
            state["s"] = "activating"
        return real(cmd, timeout=timeout, **kw)
    hub.run = runner
    assert hub.gpus()[3]["used_by"] == {"name": "glimmer-vllm", "builtin": True, "model": "Main-30B"}
    row = next(m for m in hub.library() if m["name"] == "Main-30B")
    assert row["main"] == {"unit": "glimmer-vllm", "gpus": [3], "state": "active", "model": "Main-30B", "port": 8000}
    with pytest.raises(modelhub.HubError, match="ไม่ใช่โมเดลหลัก"):
        hub.main_stop("acme--tiny")
    with pytest.raises(modelhub.HubError, match="ทำงานอยู่แล้ว"):
        hub.main_start("Main-30B")
    hub.main_stop("Main-30B")
    assert ["systemctl", "stop", "glimmer-vllm"] in hub.calls and hub.gpus()[3]["used_by"] is None and main.is_dir()
    assert next(m for m in hub.library() if m["name"] == "Main-30B")["main"]["state"] == "inactive"      # still listed, off the card
    with pytest.raises(modelhub.HubError, match="ไม่ได้ทำงาน"):
        hub.main_stop("Main-30B")
    with pytest.raises(modelhub.HubError, match="ถูกใช้อยู่"):
        hub.main_start("Main-30B")                                 # in this fixture card 3 still shows 79 GB in use by something
    hub.c["gpu_busy_mib"] = 10**6
    hub.main_start("Main-30B")
    assert hub.gpus()[3]["used_by"]["model"] == "Main-30B"


def test_moving_the_main_model_keeps_its_name_and_rewrites_only_its_card(hub):
    main = hub.tmp / "Main-30B"
    main.mkdir(); (main / "config.json").write_text(json.dumps({"max_position_embeddings": 8192}))  # noqa: E702
    hub.c["unit_dir"] = str(hub.tmp / "units")
    st, real = {"s": "active", "cards": "3"}, hub.run
    hub.c["gpu_busy_mib"] = 30000   # card 3 (79 GB) is the main model itself, card 2 (40 GB) something else

    def runner(cmd, timeout=30, **kw):
        if cmd[:2] == ["systemctl", "cat"]:
            return types.SimpleNamespace(stdout=f"ExecStart=/venv/bin/vllm serve {main} --port 8000\n", stderr="", returncode=0)
        if cmd[:2] == ["systemctl", "show"] and "Environment" in cmd:
            drop = hub.tmp / "units/glimmer-vllm.service.d/50-gpu.conf"
            extra = " " + drop.read_text().split("Environment=")[1].strip() if drop.exists() else ""
            return types.SimpleNamespace(stdout=f"Environment=CUDA_VISIBLE_DEVICES=3 X=1{extra}\nActiveState={st['s']}\n", stderr="", returncode=0)
        if cmd[:2] == ["systemctl", "stop"] and cmd[2] == "glimmer-vllm":
            st["s"] = "inactive"
        if cmd[:2] == ["systemctl", "start"]:
            st["s"] = "activating"
        return real(cmd, timeout=timeout, **kw)
    hub.run = runner
    with pytest.raises(modelhub.HubError, match="ถูกใช้อยู่"):
        hub.move("Main-30B", [2], main=True)                                  # card 2 holds 40 GB of something else
    with pytest.raises(modelhub.HubError, match="เท่าเดิม"):
        hub.move("Main-30B", [0, 1], main=True)
    with pytest.raises(modelhub.HubError, match="ไม่ได้อยู่บนการ์ด"):
        hub.move("Main-30B", [0])                                  # without main=True it would be a library copy, and there is none
    res = hub.move("Main-30B", [0], main=True)
    assert res["from"] == [3] and res["gpus"] == [0]
    assert (hub.tmp / "units/glimmer-vllm.service.d/50-gpu.conf").read_text() == "[Service]\nEnvironment=CUDA_VISIBLE_DEVICES=0\n"
    i = hub.calls.index(["systemctl", "daemon-reload"])
    assert hub.calls[i + 1] == ["systemctl", "stop", "glimmer-vllm"] and ["systemctl", "start", "--no-block", "glimmer-vllm"] in hub.calls[i:]
    assert hub.mains()[0]["gpus"] == [0] and hub.gpus()[0]["used_by"]["model"] == "Main-30B"   # the drop-in wins over the unit's own line
    assert not any(c[0] == "systemd-run" and "--unit" in c for c in hub.calls)                  # no copy, no new name
    st["s"] = "inactive"
    with pytest.raises(modelhub.HubError, match="หยุดอยู่"):
        hub.start("Main-30B", [1], "main-2")                       # with the main service down a copy under a new name is refused
    hub.move("Main-30B", [1], main=True)                            # moving a stopped main model starts it on the new card
    assert st["s"] == "activating" and hub.mains()[0]["gpus"] == [1]


def test_moving_a_library_model_keeps_its_alias(hub):
    stored(hub)
    hub.start("acme--tiny", [0], "tiny")
    up = hub._state()["hub"]["acme--tiny"]["upstream"]
    first = hub._state()["upstreams"][up]["warmup_until"]
    assert time.time() + 800 < first <= time.time() + 901          # the gateway treats it as loading, not down, for a while
    hub._save({**hub._state(), "upstreams": {**hub._state()["upstreams"], up: {**hub._state()["upstreams"][up], "warmup_until": 1}}})
    res = hub.move("acme--tiny", [1])
    assert hub._state()["upstreams"][up]["warmup_until"] > time.time() + 800   # moved: loading again on the new card
    h = hub._state()["hub"]["acme--tiny"]
    assert res["from"] == [0] and h["gpus"] == [1] and h["alias"] == "tiny" and "CUDA_VISIBLE_DEVICES=1" in h["launch"] and "CUDA_VISIBLE_DEVICES=0" not in h["launch"]
    assert hub._state()["models"]["tiny"]["description"].endswith("GPU 1")
    assert ["systemctl", "stop", "glimmer-model-acme-tiny"] in hub.calls and hub.calls[-1] == h["launch"]
    with pytest.raises(modelhub.HubError, match="ถูกใช้อยู่"):
        hub.move("acme--tiny", [3])


def test_models_that_were_running_come_back_after_a_reboot(hub):
    stored(hub)
    hub.start("acme--tiny", [0], "tiny")
    assert hub.ensure() == []                                   # still running: nothing to do
    hub.units.clear(); n = len(hub.calls)                       # noqa: E702  the machine restarted: no units any more
    assert hub.ensure() == ["acme--tiny"]
    again = next(c for c in hub.calls[n:] if c[0] == "systemd-run")
    assert "CUDA_VISIBLE_DEVICES=0" in again and "glimmer-model-acme-tiny" in again
    assert hub.ensure() == []


def test_recommendations_keep_only_what_this_machine_can_run(hub):
    import time
    day = lambda n: time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - n * 86400))  # noqa: E731

    def m(repo, params, arch="LlamaForCausalLM", tags=("conversational", "license:mit"), lib="transformers", gated=False, age=30, likes=100, downloads=1000):
        return {"id": repo, "library_name": lib, "tags": list(tags), "gated": gated, "downloads": downloads, "likes": likes, "createdAt": day(age),
                "safetensors": {"parameters": params}, "config": {"architectures": [arch]}}
    feed = [m("a/gguf-only", {"BF16": 8e9}, tags=("conversational", "gguf")),             # another runtime's format
            m("a/unknown-arch", {"BF16": 8e9}, arch="BrandNewForCausalLM"),              # the installed vLLM cannot serve it
            m("a/not-chat", {"BF16": 8e9}, tags=("license:mit",)),                       # no chat template
            m("a/draft", {"BF16": 1e9}, arch="DFlash2DraftModel"),                       # a helper, not a model to talk to
            m("z/remix", {"BF16": 8e9}, tags=("conversational", "base_model:finetune:a/small")),  # someone else's model reworked
            m("a/old", {"BF16": 8e9}, age=500, downloads=9e9),                           # older than a year, however popular
            m("a/too-big", {"BF16": 300e9}),                                             # 600 GB: more than all four cards hold
            m("a/small", {"BF16": 8e9}, age=40, downloads=5000),                         # 16 GB: one card
            m("a/two-cards", {"BF16": 50e9}, gated="manual", age=20, downloads=9000),    # 100 GB: two cards
            m("a/four-cards", {"BF16": 100e9}, age=10, downloads=100),                   # 200 GB: every card of the machine
            m("a/packed", {"U8": 20e9, "BF16": 1e9}, age=5, likes=3, downloads=7000),    # quantized: size counted by bytes; too few likes for "newest"
            m("a/own-code", {"BF16": 8e9}, tags=("conversational", "custom_code"), age=2, downloads=50)]  # its own code, but vLLM has the architecture built in
    asked = []
    hub.fetch = lambda url, token=None: asked.append(url) or feed
    hub._archs = lambda: ["LlamaForCausalLM", "DFlash2DraftModel"]
    (hub.dir / "a--small").mkdir(parents=True); (hub.dir / "a--small" / "config.json").write_text("{}")  # noqa: E702
    t = hub.top()
    assert len(asked) == 3 and t["checked"] and not t["error"] and t["cards"] == 4
    assert [x["repo"] for x in t["newest"]] == ["a/own-code", "a/four-cards", "a/two-cards", "a/small"] and [x["rank"] for x in t["newest"]] == [1, 2, 3, 4]
    assert [x["repo"] for x in t["popular"]] == ["a/two-cards", "a/packed", "a/small", "a/four-cards", "a/own-code"]
    by = {x["repo"]: x for x in t["popular"]}
    assert (by["a/small"]["gpus_needed"], by["a/small"]["fits_now"], by["a/small"]["state"], by["a/small"]["license"], by["a/small"]["params"]) == (1, True, "stored", "mit", 8e9)
    assert (by["a/two-cards"]["gpus_needed"], by["a/two-cards"]["gated"], by["a/two-cards"]["fits_now"]) == (2, True, True)
    assert (by["a/four-cards"]["gpus_needed"], by["a/four-cards"]["fits_now"]) == (4, False)   # possible on this machine, but not while other models hold cards
    assert (by["a/packed"]["bytes"], by["a/packed"]["quantized"], by["a/packed"]["params"], by["a/own-code"]["own_code"]) == (22e9, True, None, True)
    hub._archs = lambda: None                                                            # vLLM cannot be asked: models bringing their own code are left out
    assert "a/own-code" not in [x["repo"] for x in hub._candidates()["items"]]
    hub.fetch = lambda url, token=None: (_ for _ in ()).throw(OSError("offline"))
    assert len(hub.top()["popular"]) == 5                                                 # kept for a day: Hugging Face is not asked again
    cache = hub.data / "gateway-hub-top.json"
    old = json.loads(cache.read_text()); old["fetched_at"] -= 25 * 3600; cache.write_text(json.dumps(old))  # noqa: E702
    t = hub.top()
    assert len(t["popular"]) == 5 and "offline" in t["error"]                             # too old and unreachable: the last list, with the reason
    cache.unlink()
    assert hub.top() == {"newest": [], "popular": [], "fetched_at": None, "error": t["error"], "checked": False}


# ---- GGUF: one quant of a many-quant repository, served by llama.cpp ------------------------------------------------
def gguf_file(path, arch="qwen4exp", ctx=262144, name="Tiny"):
    """A minimal GGUF header: a few string/int keys and a vocabulary array the reader must skip."""
    import struct
    s = lambda t: struct.pack("<Q", len(t.encode())) + t.encode()  # noqa: E731
    kv = [s("general.architecture") + struct.pack("<I", 8) + s(arch),
          s("tokenizer.ggml.tokens") + struct.pack("<IIQ", 9, 8, 3) + s("a") + s("b") + s("c"),
          s("tokenizer.ggml.scores") + struct.pack("<IIQ", 9, 6, 3) + struct.pack("<3f", 0, 0, 0),
          s("general.name") + struct.pack("<I", 8) + s(name),
          s(f"{arch}.context_length") + struct.pack("<I", 4) + struct.pack("<I", ctx)]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"GGUF" + struct.pack("<IQQ", 3, 0, len(kv)) + b"".join(kv))


SIBS = [{"rfilename": "UD-Q4_K_XL/M-UD-Q4_K_XL-00001-of-00002.gguf", "size": 10}, {"rfilename": "UD-Q4_K_XL/M-UD-Q4_K_XL-00002-of-00002.gguf", "size": 90},
        {"rfilename": "BF16/M-BF16-00001-of-00002.gguf", "size": 500}, {"rfilename": "BF16/M-BF16-00002-of-00002.gguf", "size": 500},
        {"rfilename": "M-Q4_K_M.gguf", "size": 60}, {"rfilename": "mmproj-F16.gguf", "size": 5}, {"rfilename": "MTP/M-MTP-Q8_0.gguf", "size": 9}, {"rfilename": "imatrix_unsloth.gguf_file", "size": 7},
        {"rfilename": "README.md", "size": 1}]


def test_gguf_repositories_offer_one_quant_at_a_time(hub):
    q = modelhub.gguf_quants(SIBS)
    assert {k: v["size"] for k, v in q.items()} == {"UD-Q4_K_XL": 100, "BF16": 1000, "Q4_K_M": 60}   # the projector and imatrix are not models
    hub.fetch = lambda url, token=None: {"siblings": SIBS, "tags": ["license:other", "gguf"]}
    info = hub.inspect("acme/M-GGUF")
    assert info["gguf"] and [x["name"] for x in info["quants"]] == ["BF16", "Q4_K_M", "UD-Q4_K_XL"] and info["size"] == 1182
    with pytest.raises(modelhub.HubError, match="เลือกขนาด"):
        hub.download("acme/M-GGUF")
    with pytest.raises(modelhub.HubError, match="ไม่มีขนาด"):
        hub.download("acme/M-GGUF", quant="Q9")
    res = hub.download("acme/M-GGUF", quant="UD-Q4_K_XL")
    assert res == {"name": "acme--M-GGUF--UD-Q4_K_XL", "size": 100, "license": "other", "quant": "UD-Q4_K_XL"}
    run = next(c for c in hub.calls if c[0] == "systemd-run")
    i = run.index("download")
    assert run[i:] == ["download", "acme/M-GGUF", "UD-Q4_K_XL/M-UD-Q4_K_XL-00001-of-00002.gguf", "UD-Q4_K_XL/M-UD-Q4_K_XL-00002-of-00002.gguf",
                       "--local-dir", str(hub.dir / "acme--M-GGUF--UD-Q4_K_XL")]     # only the chosen quant's files
    assert hub.download.__self__._meta(hub.dir / res["name"])["quant"] == "UD-Q4_K_XL"


def test_a_gguf_model_is_served_by_llama_cpp(hub):
    d = hub.dir / "acme--M-GGUF--UD-Q4_K_XL" / "UD-Q4_K_XL"
    gguf_file(d / "M-UD-Q4_K_XL-00001-of-00002.gguf")
    assert hub._model_info(d.parent)["servable"] is False                         # a shard is missing: not runnable yet
    (d / "M-UD-Q4_K_XL-00002-of-00002.gguf").write_bytes(b"x" * 100)
    info = hub._model_info(d.parent)
    assert info == {"servable": True, "format": "gguf", "gguf": "UD-Q4_K_XL/M-UD-Q4_K_XL-00001-of-00002.gguf", "context_length": 262144,
                    "architecture": "qwen4exp", "model_type": "qwen4exp"}
    hub._set_meta(d.parent.name, {"repo": "acme/M-GGUF", "quant": "UD-Q4_K_XL", "format": "gguf", "complete": True, "license": "other"})
    row = next(r for r in hub.library() if r["name"] == d.parent.name)
    assert row["state"] == "stored" and row["quant"] == "UD-Q4_K_XL" and row["auto_alias"] == "m-ud-q4_k_xl" and "auto_args" not in row
    with pytest.raises(modelhub.HubError, match="ไม่อนุญาต"):
        hub.start(d.parent.name, [0, 1], "", extra_args="--alias=x")
    h = hub.start(d.parent.name, [0], "")                                         # any number of cards; here one
    cmd = h["launch"][h["launch"].index(modelhub.DEFAULTS["llama_server"]):]
    assert cmd[:8] == [modelhub.DEFAULTS["llama_server"], "-m", str(d / "M-UD-Q4_K_XL-00001-of-00002.gguf"), "--host", "127.0.0.1", "--port", str(h["port"]), "--alias"]
    assert "--jinja" in cmd and cmd[cmd.index("-c") + 1] == str(131072 * modelhub.GGUF_SLOTS) and "--tensor-parallel-size" not in cmd
    assert h["engine"] == "llama.cpp" and h["context_length"] == 131072
    env = open(h["env_file"]).read()
    assert env.count("=") == 2 and "LLAMA_API_KEY=" in env and env.split("\n")[0].split("=", 1)[1] == env.split("\n")[1].split("=", 1)[1]
    st = hub._state()
    up = st["upstreams"][h["upstream"]]
    assert up["base_url"] == f"http://127.0.0.1:{h['port']}" and "ca_file" not in up and up["api_key"]["name"] == "VLLM_API_KEY"
    assert "UD-Q4_K_XL, llama.cpp" in st["models"][h["alias"]]["description"]
    assert hub.library()[-1]["run"]["engine"] == "llama.cpp"
    curl = [c for c in hub.calls if c[0] == "curl"][-1]
    assert curl[-1] == f"http://127.0.0.1:{h['port']}/health"


def test_a_model_vllm_cannot_run_is_refused_and_a_restart_loop_shows_as_failed(hub, monkeypatch):
    d = stored(hub, "acme--newarch")
    (d / "config.json").write_text(json.dumps({"architectures": ["BrandNewForCausalLM"], "max_position_embeddings": 4096}))
    vllm = hub.tmp / "vllm"; vllm.write_text(""); hub.c["vllm"] = str(vllm)
    asked = []
    monkeypatch.setattr(hub, "_ask_archs", lambda: asked.append(1) or ["TinyLM", "Qwen3ForCausalLM"])
    assert next(r for r in hub.library() if r["name"] == "acme--newarch").get("unsupported") is None   # not asked yet: the list never waits for vLLM
    with pytest.raises(modelhub.HubError, match="ยังไม่รองรับสถาปัตยกรรม BrandNewForCausalLM"):
        hub.start("acme--newarch", [0], "")
    assert not any(c[0] == "systemd-run" and "--unit" in c for c in hub.calls)                          # nothing was started
    assert next(r for r in hub.library() if r["name"] == "acme--newarch")["unsupported"] is True
    stored(hub)                                                                                         # TinyLM is supported
    h = hub.start("acme--tiny", [0], "")
    assert len(asked) == 1                                                                             # asked once, then kept
    hub.units[h["unit"]] = "Result=success\nActiveState=active\nSubState=running\nNRestarts=5\n"
    real = hub.run
    hub.run = lambda cmd, **kw: types.SimpleNamespace(stdout="000", stderr="", returncode=0) if cmd[0] == "curl" else real(cmd, **kw)
    run = next(r for r in hub.library() if r["name"] == "acme--tiny")["run"]
    assert run["phase"] == "failed" and run["restarts"] == 5                                            # dying over and over is not "loading"


def test_a_model_only_a_docker_image_knows_runs_from_that_image(hub, monkeypatch):
    d = stored(hub, "Qwen--Qwen4-35B-A3B", ctx=1048576)
    (d / "config.json").write_text(json.dumps({"architectures": ["Qwen4MoeForConditionalGeneration"], "model_type": "qwen4_moe", "max_position_embeddings": 1048576}))
    (d / "tokenizer_config.json").write_text(json.dumps({"auto_map": {"AutoTokenizer": ["tokenization_qwen4.Qwen4Tokenizer", None]}}))
    vllm = hub.tmp / "vllm"; vllm.write_text(""); hub.c["vllm"] = str(vllm)
    monkeypatch.setattr(hub, "_ask_archs", lambda: ["TinyLM"])
    with pytest.raises(modelhub.HubError, match="ยังไม่รองรับ"):                 # no image on the machine: refused as before
        hub.start("Qwen--Qwen4-35B-A3B", [0, 1], "")
    hub.images["vllm/vllm-openai:qwen4"] = ["TinyLM", "Qwen4MoeForConditionalGeneration"]
    h = hub.start("Qwen--Qwen4-35B-A3B", [0, 1], "")
    L = h["launch"]
    assert h["engine"] == "docker" and h["image"] == "vllm/vllm-openai:qwen4" and h["context_length"] == 1048576 and h["launch"][h["launch"].index("--max-model-len") + 1] == "-1"
    i = L.index("/usr/bin/docker")
    assert L[i:i + 9] == ["/usr/bin/docker", "run", "--rm", "--name", h["unit"], "--gpus", '"device=0,1"', "--ipc=host", "-p"]
    assert L[i + 9] == f"127.0.0.1:{h['port']}:8000"                              # only on loopback
    assert f"{d}:/model:ro" in L and "--env-file" in L and "--served-model-name" in L and L[L.index("--tensor-parallel-size") + 1] == "2"
    assert f"ExecStopPost=/usr/bin/docker rm -f {h['unit']}" in L                 # no container is left holding the cards
    assert L[-6:] == ["--enable-auto-tool-choice", "--tool-call-parser", "qwen4", "--reasoning-parser", "qwen4", "--trust-remote-code"]
    up = hub._state()["upstreams"][h["upstream"]]
    assert up["base_url"] == f"https://127.0.0.1:{h['port']}" and up["ca_file"]
    row = next(r for r in hub.library() if r["name"] == "Qwen--Qwen4-35B-A3B")
    assert row["run"]["engine"] == "docker" and row["run"]["image"] == "vllm/vllm-openai:qwen4"
    hub.move("Qwen--Qwen4-35B-A3B", [0, 1])  # same cards: launch keeps its docker device list
    assert '"device=0,1"' in hub._state()["hub"]["Qwen--Qwen4-35B-A3B"]["launch"]
    asks = [c for c in hub.calls if "--entrypoint" in c]
    assert len(asks) == 1                                                         # the image was asked once, then kept by its ID
    hub.stop_unit(hub.forget("Qwen--Qwen4-35B-A3B"))
    row = next(r for r in hub.library() if r["name"] == "Qwen--Qwen4-35B-A3B")
    assert row["state"] == "stored" and row["image"] == "vllm/vllm-openai:qwen4" and not row.get("unsupported")


def test_a_recipe_kept_by_the_gateway_starts_one_model_from_its_own_image_and_files(hub):
    d = stored(hub, "acme--patched")
    (d / "recipe.json").write_text(json.dumps({"image": "evil/image"}))           # a file in the model folder is never read as a recipe
    patched = hub.tmp / "overlay.py"; patched.write_text("")
    img = "vllm/vllm-openai@sha256:" + "a" * 64
    with hub._lock():
        hub._set_meta("acme--patched", {"complete": True, "recipe": {"image": img, "label": "W5 A100", "mounts": [[str(patched), "/usr/lib/x.py"]],
                                                                       "env": {"OSC_FORCE_DENSE_MLA": "1"}, "args": ["--kv-cache-dtype", "fp8_e5m2"], "context_length": 131072}})
    row = next(r for r in hub.library() if r["name"] == "acme--patched")
    assert row["recipe"] == "W5 A100" and row["image"] == img and row["recipe_ctx"] == 131072 and not row.get("unsupported")
    h = hub.start("acme--patched", [0, 1], "patched")
    L = h["launch"]
    assert h["engine"] == "docker" and h["image"] == img and h["recipe"] == "W5 A100" and h["context_length"] == 131072
    assert f"{patched}:/usr/lib/x.py:ro" in L and "OSC_FORCE_DENSE_MLA=1" in L and L[L.index(img) - 1] == "OSC_FORCE_DENSE_MLA=1"
    assert L[-2:] == ["--kv-cache-dtype", "fp8_e5m2"] and f"127.0.0.1:{h['port']}:8000" in L
    assert "W5 A100" in hub._state()["models"]["patched"]["description"]
    hub.stop_unit(hub.forget("acme--patched"))
    for bad in ({"image": "x; rm -rf /"}, {"image": img, "mounts": [["/nope/missing", "/x"]]}, {"image": img, "mounts": [[str(patched), "/x:rw"]]},
                {"image": img, "args": ["--api-key", "k"]}, {"image": img, "env": {"lower": "1"}}):
        with hub._lock():
            hub._set_meta("acme--patched", {"complete": True, "recipe": bad})
        assert next(r for r in hub.library() if r["name"] == "acme--patched").get("unsupported")
        with pytest.raises(modelhub.HubError, match="สูตรเปิด"):
            hub.start("acme--patched", [0, 1], "patched")


def test_a_server_without_gpus_sees_an_empty_gpu_list(tmp_path):
    assert modelhub.run(["no-such-command-glimmer"]).returncode == 127      # e.g. nvidia-smi missing
    h = modelhub.Hub({"database": str(tmp_path / "gateway.db"), "hub": {"dir": str(tmp_path / "hub"), "builtin_dir": str(tmp_path)}},
                     runner=lambda cmd, timeout=30, **kw: modelhub.run(["no-such-command-glimmer"]))
    assert h.gpus() == []

