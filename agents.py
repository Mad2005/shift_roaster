"""LLM scheduling agent. Reads roster data through tools, reasons about trade-offs, and PROPOSES changes.
Nothing is written until a human clicks Approve in the UI (which calls the normal, rule-validated endpoints)."""
import os, json, pathlib


def _load_env():                                         # reads KEY=value lines from roster_app/.env (no extra package needed)
    f = pathlib.Path(__file__).with_name(".env")
    if f.exists():
        for line in f.read_text(encoding="utf-8-sig").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1); os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_env()

MODEL = os.getenv("ROSTER_MODEL", "gemini-2.5-flash")   # any Gemini model that supports function calling
SYSTEM = """You are the scheduling agent for a 24x7 production-support team. Today is {today}; the roster being viewed is {ym}.
Shifts: S1 (WFO), S2 (WFO), S3 (WFH). WO=week-off, PL/UL/CO=leave, GH=holiday. Each weekday every shift needs >=1 person.
On-call is ONE person per team per Mon-Sun week; a same-team backup covers only the absent day(s).
Hard rules: never leave a shift uncovered, never put someone on S1 right after S2/S3, never move someone if their own shift would become empty.
Soft goals: fair spread of S3, weekend on-call and backup days; avoid long streaks of S3; prefer same-team cover; avoid people already covering a lot.
Always ground answers in tool data (never guess who is on what). To change anything call propose_action - you cannot edit the roster
yourself, a human approves. Use preview_leave to see rule-engine options before recommending cover, then explain WHY your pick beats the others.
Be concise: short paragraphs or a few bullets, cite employee IDs and dates."""

TOOLS = [
 {"name": "get_roster", "description": "Shift codes per employee for the month (one code per day starting day 1) plus daily on-call per team.",
  "input_schema": {"type": "object", "properties": {"team": {"type": "string"}}}},
 {"name": "get_coverage", "description": "List of coverage gaps (days where a shift has nobody) for the month.", "input_schema": {"type": "object", "properties": {}}},
 {"name": "get_fairness", "description": "Per-employee counts for the month: S1/S2/S3/WO/leave days, on-call days, backup days.", "input_schema": {"type": "object", "properties": {}}},
 {"name": "preview_leave", "description": "DRY RUN: what happens if emp takes leave (PL/UL/CO) on date d - gaps, on-call backup and rule-valid cover candidates. Changes nothing.",
  "input_schema": {"type": "object", "properties": {"emp": {"type": "string"}, "d": {"type": "string", "description": "YYYY-MM-DD"}, "code": {"type": "string", "enum": ["PL", "UL", "CO"]}}, "required": ["emp", "d", "code"]}},
 {"name": "propose_action", "description": "Queue a change for human approval. kind=leave logs leave; kind=override sets emp's cell on date d to code (S1,S2,S3,WO,WFO,PL,UL,GH,CO or OC to make them on-call that day).",
  "input_schema": {"type": "object", "properties": {"kind": {"type": "string", "enum": ["leave", "override"]}, "emp": {"type": "string"}, "d": {"type": "string"},
   "code": {"type": "string"}, "reason": {"type": "string"}}, "required": ["kind", "emp", "d", "code", "reason"]}}]


def make_tools(core, ym, proposals):
    def call(name, a):
        if name == "get_roster":
            r = core["roster"](ym, a.get("team", ""))
            return {"first_day": r["dates"][0], "oncall": {t: {d: v["name"] + ("*" if v["backup"] else "") for d, v in x.items()} for t, x in r["oc"].items()},
                    "employees": [{"id": e["id"], "name": e["name"], "team": e["team"], "codes": " ".join(e["cells"])} for e in r["rows"]]}
        if name == "get_coverage":
            return core["coverage"](core["db"](), ym)[1]
        if name == "get_fairness":
            c = core["db"]()
            out = {r["id"]: {"name": r["name"], "team": r["team"]} for r in c.execute("select * from emp")}
            for r in c.execute("select emp,code,count(*) n from roster where d like ? group by emp,code", (ym + "%",)): out[r[0]][r[1]] = r[2]
            for r in c.execute("select emp,sum(emp=primary_emp) own,sum(emp!=primary_emp) bk from oncall where d like ? group by emp", (ym + "%",)): out[r[0]].update(oncall_days=r[1], backup_days=r[2])
            return out
        if name == "preview_leave":
            if a["code"] not in ("PL", "UL", "CO"): return {"error": "bad code"}
            return core["leave"](core["Leave"](emp=a["emp"], d=a["d"], code=a["code"], user="agent-preview"), dry=True)
        if name == "propose_action":
            if a["kind"] == "override" and a["code"] not in list(core["COLORS"]) + ["OC"]: return {"error": "invalid code"}
            proposals.append({k: a[k] for k in ("kind", "emp", "d", "code", "reason")})
            return "queued for human approval"
        return {"error": "unknown tool"}
    return call


def _schema(x):                                          # JSON-schema -> Gemini OpenAPI subset (uppercase types)
    if isinstance(x, dict):
        return {k: (v.upper() if k == "type" else _schema(v)) for k, v in x.items()}
    return x


def _declarations():
    out = []
    for t in TOOLS:
        d = {"name": t["name"], "description": t["description"]}
        if t["input_schema"].get("properties"): d["parameters"] = _schema(t["input_schema"])   # Gemini rejects empty OBJECT params
        out.append(d)
    return out


def run_agent(core, messages, ym, today):
    _load_env()                                          # picks up .env edits without needing a new terminal
    key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    if not key:
        return {"reply": "The AI agent isn't configured. Create a file named .env next to app.py containing:\nGEMINI_API_KEY=your-key\n(looked in: " + str(pathlib.Path(__file__).with_name(".env")) + "). No restart needed.", "proposals": []}
    import httpx
    proposals = []
    call = make_tools(core, ym, proposals)
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent"
    contents = [{"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]} for m in messages]
    for _ in range(8):                                   # bounded tool-use loop
        body = {"system_instruction": {"parts": [{"text": SYSTEM.format(today=today, ym=ym)}]}, "contents": contents,
                "tools": [{"functionDeclarations": _declarations()}], "generationConfig": {"maxOutputTokens": 1500}}
        try:
            r = httpx.post(url, headers={"x-goog-api-key": key}, json=body, timeout=60)
            r.raise_for_status(); cand = r.json()["candidates"][0]
        except Exception as e:
            return {"reply": f"Gemini request failed: {e}", "proposals": proposals}
        parts = (cand.get("content") or {}).get("parts", [])
        calls = [p["functionCall"] for p in parts if "functionCall" in p]
        if not calls:
            return {"reply": "".join(p.get("text", "") for p in parts) or "No answer.", "proposals": proposals}
        contents.append(cand["content"])                 # keep model turn verbatim (incl. any thought signatures)
        contents.append({"role": "user", "parts": [{"functionResponse": {"name": f["name"], "response": {"result": json.loads(json.dumps(call(f["name"], f.get("args", {})), default=str))}}} for f in calls]})
    return {"reply": "I stopped after too many steps - try a narrower question.", "proposals": proposals}