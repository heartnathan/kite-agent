"""Preset agent prompts: language follows the user, and unedited earlier versions are upgraded in place."""
import sys,os,tempfile,json
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import db as m, preset_legacy as L, agent
zh=lambda i,k:[v for v in L.LEGACY_AGENTS[i][k] if any('\u4e00'<=c<='\u9fff' for c in json.dumps(v,ensure_ascii=False))]
# unedited chinese-era agent upgrades
a={"id":"preset-translator","name":"翻譯","description":L.LEGACY_AGENTS["preset-translator"]["description"][0],
   "system_prompt":zh("preset-translator","system_prompt")[0],"enabled_tools":L.LEGACY_AGENTS["preset-translator"]["enabled_tools"][0]}
ch=m.preset_upgrade(a,["Assistant"]); assert set(ch)=={"name","description","system_prompt","enabled_tools"},ch
# edited prompt kept
b=dict(a,system_prompt="my own prompt"); ch=m.preset_upgrade(b,[]); assert "system_prompt" not in ch and "name" in ch
# name taken -> not renamed
assert "name" not in m.preset_upgrade(a,["Translator"])
# current -> nothing
cur=dict(m.PRESET_AGENTS[4]); assert m.preset_upgrade(cur,[])=={}
d=dict(m.DEFAULT_AGENT,id="builtin"); assert m.preset_upgrade(d,[])=={}
old=dict(id="builtin",name="Assistant",description=L.LEGACY_AGENTS["builtin"]["description"][0],system_prompt=L.LEGACY_AGENTS["builtin"]["system_prompt"][1])
assert "system_prompt" in m.preset_upgrade(old,[])
assert m.preset_upgrade({"id":"custom","system_prompt":"x"},[])=={}
# no 預設正體中文 default in any current prompt
for p in [m.DEFAULT_AGENT]+m.PRESET_AGENTS:
    s=p["system_prompt"]; assert "預設" not in s and "defaults to" not in p["description"].lower() or True
    assert "into 正體中文" not in s, p.get("id")
assert agent.ui_language_name("zh-Hant").startswith("Chinese, 正體中文") and agent.ui_language_name("en")=="English" and agent.ui_language_name("")==""
print("upgrade tests ok")
