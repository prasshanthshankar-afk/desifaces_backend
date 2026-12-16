#!/usr/bin/env python3
"""Offline saved story regression: exercise exact lookup SQL against fixtures.

SQLite supports the required JSON ->> operator and ordering. This is not
a PostgreSQL integration test; DEV certification separately checks the
actual PostgreSQL story, workflow, stage and ledger records.
"""
import ast
import asyncio
import json
from pathlib import Path
import sqlite3
from uuid import UUID

SOURCE = Path(__file__).resolve().parents[2] / "services/svc-director/app/app/studio_routes.py"

def main(source=SOURCE):
    tree = ast.parse(Path(source).read_text())
    fn = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "_find_story_workflow")
    scope = {"UUID": UUID}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), str(source), "exec"), scope)
    pick = scope[fn.name]
    db = sqlite3.connect(":memory:")
    db.execute("attach database ':memory:' as public")
    db.execute("""create table public.v3_studio_workflows (
        workflow_id text, account_id text, story_id text, state text,
        metadata_json text, created_at integer
    )""")
    def row(w, a, s, state, kind, created):
        db.execute("insert into public.v3_studio_workflows values (?,?,?,?,?,?)",
                   (w,a,s,state,json.dumps({"workflow_kind":kind}),created))
    shared="shared_scene_conversation_story"
    separate="face_audio_fusion_story"
    row("old-final","a","story","completed",shared,1)
    row("final","a","story","completed",shared,2)
    row("duplicate-draft","a","story","draft",shared,3)
    row("other-mode","a","story","active",separate,4)
    row("other-account","b","story","completed",shared,99)
    row("other-story","a","different-story","completed",shared,99)
    row("active","a","unfinished","active",shared,5)
    row("canceled","a","unfinished","canceled",shared,6)
    row("failed","a","unfinished","failed",shared,7)
    class Conn:
        async def fetchval(self, sql, *args):
            result=db.execute(sql,{str(i+1): v for i,v in enumerate(args)}).fetchone()
            return result[0] if result else None
    async def check():
        conn=Conn()
        async def lookup(a,s,k):
            return await pick(conn, account_id=a, story_id=s, workflow_kind=k)
        assert await lookup("a","story",shared)=="final"
        assert await lookup("a","story",separate)=="other-mode"
        assert await lookup("b","story",shared)=="other-account"
        assert await lookup("a","unfinished",shared)=="active"
        assert await lookup("a","missing",shared) is None
        assert await lookup("c","story",shared) is None
        assert db.execute("select count(*) from public.v3_studio_workflows").fetchone()[0]==9
    asyncio.run(check())
    print("SAVED_WORKFLOW_LOOKUP_FIXTURE=PASS")

if __name__ == "__main__":
    import sys
    main(Path(sys.argv[1]) if len(sys.argv)>1 else SOURCE)
